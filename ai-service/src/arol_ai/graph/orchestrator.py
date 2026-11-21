import json
import logging
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from time import perf_counter
from typing import Literal, NotRequired, TypedDict
from urllib.parse import unquote, urlparse

from langgraph.graph import END, START, StateGraph

from arol_ai.access import (
    ANONYMOUS,
    Domain,
    check_domain,
    check_tenancy,
)
from arol_ai.agents.maintenance import assess_maintenance, due_statuses
from arol_ai.config import get_settings, platform_now
from arol_ai.data.manifest_repository import ManifestMachineRepository
from arol_ai.data.repository import MachineContextRepository
from arol_ai.domain.models import (
    MachineContext,
)
from arol_ai.graph.edges import agents_for_intents, routing_reason
from arol_ai.graph.nodes import (
    _requires_grounded_safety_answer,
    action_planner_node,
    answer_node,
    business_agent_node,
    doc_agent_node,
    machine_label,
    supervisor_guard,
    supervisor_node,
    telemetry_agent_node,
    troubleshooting_agent_node,
)
from arol_ai.graph.operation_routing import legacy_plan
from arol_ai.graph.state import GraphState
from arol_ai.language import likely_english
from arol_ai.llm.providers import (
    LLMProvider,
    LLMProviderError,
    build_llm_provider,
    stream_synthesis,
)
from arol_ai.observability import metrics
from arol_ai.rag.ingestion import _manuals_dir
from arol_ai.service_tokens import mcp_scope
from arol_ai.tools.base import ToolCallRecord
from arol_ai.tools.registry import ToolRegistry, build_tool_registry
from arol_ai.workflows.executor import OperationResult, WorkflowExecutor
from arol_ai.workflows.operations import SPECS, RoutePlan
from arol_ai.workflows.planner import (
    WARM_UP_MESSAGE,
    DecisionPlanner,
    OllamaPlanner,
    Planner,
    PlannerUnavailable,
    model_loaded,
)

logger = logging.getLogger(__name__)

AgentNodeName = Literal["doc-agent", "telemetry-agent", "troubleshooting-agent", "business-agent"]
RouteName = Literal[
    "doc-agent",
    "telemetry-agent",
    "troubleshooting-agent",
    "business-agent",
    "action-planner",
]
AGENT_SEQUENCE: tuple[AgentNodeName, ...] = (
    "doc-agent",
    "telemetry-agent",
    "troubleshooting-agent",
    "business-agent",
)
WORKFLOW_NODES: tuple[str, ...] = (
    "supervisor",
    "load-context",
    "doc-agent",
    "telemetry-agent",
    "troubleshooting-agent",
    "business-agent",
    "action-planner",
    "answer",
)
RESPONSE_FIELDS: tuple[str, ...] = (
    "message",
    "agentTrace",
    "intents",
    "routingReason",
    "evidence",
    "toolCalls",
    "diagnosticSteps",
    "recommendedActions",
    "answerConfidence",
    "reviewRequired",
    "reviewReasons",
)


class WorkflowState(TypedDict):
    graph_state: GraphState
    context: MachineContext
    streaming: NotRequired[bool]
    results: NotRequired[tuple[OperationResult, ...]]


class Orchestrator:
    """LangGraph-backed runner for the AROL multi-agent workflow."""

    def __init__(
        self,
        repository: MachineContextRepository | None = None,
        tools: ToolRegistry | None = None,
        llm_provider: LLMProvider | None = None,
        planner: Planner | None = None,
    ) -> None:
        self.repository = repository or ManifestMachineRepository()
        self.tools = tools or build_tool_registry()
        settings = get_settings()
        self.llm_provider = llm_provider or build_llm_provider(settings)
        self.executor = WorkflowExecutor(self.repository)
        self.routing_mode = "workflow" if planner else settings.routing_mode
        if self.routing_mode not in {"legacy", "shadow", "workflow", "typed-only"}:
            raise ValueError("Invalid ROUTING_MODE.")
        self.planner = planner
        if self.planner is None and self.routing_mode in {"shadow", "workflow"}:
            self.planner = build_operation_planner(settings)
        self.graph = self._build_graph()
        self._planner_warm = False
        self._warming = threading.Lock()

    def warm_planner(self) -> bool:
        """Load the planner model with one throwaway request."""
        if self.planner is None:
            return False
        if not self._warming.acquire(blocking=False):
            return self._planner_warm
        try:
            self.planner.plan(WARM_UP_MESSAGE)
            self._planner_warm = True
        except PlannerUnavailable:
            self._planner_warm = False
        finally:
            self._warming.release()
        return self._planner_warm

    def planner_readiness(self) -> dict:
        """Readiness of chat routing. Only ``workflow`` mode depends on it."""
        if self.planner is None:
            return {"status": "ready", "mode": self.routing_mode, "required": False}
        base_url = getattr(self.planner, "base_url", None)
        loaded = model_loaded(base_url, self.planner.name) if base_url else None
        if loaded is None:
            loaded = self._planner_warm
        if not loaded:
            self._planner_warm = False
            threading.Thread(target=self.warm_planner, daemon=True).start()
        return {
            "status": "ready" if loaded else "unavailable",
            "mode": self.routing_mode,
            "planner": self.planner.name,
            "required": self.routing_mode == "workflow",
        }

    def complete_chat(self, request: dict) -> dict:
        state = self._run_graph(request)
        return state.to_response()

    def stream_chat(self, request: dict) -> Iterator[str]:
        for event, payload in self.stream_chat_events(request):
            yield _sse_event(event, payload)

    def stream_chat_events(self, request: dict) -> Iterator[tuple[str, dict]]:
        context = self.executor.identity(request["machineId"])
        if context.machine is None:
            raise ValueError("Machine not found.")

        workflow_state = self._initial_workflow_state(request, context=context, streaming=True)
        final_state = workflow_state["graph_state"]
        trace_emitted = False

        for update in self.graph.stream(workflow_state, stream_mode="updates"):
            if not isinstance(update, dict):
                continue
            for node_name, node_update in update.items():
                if not isinstance(node_update, dict):
                    continue
                graph_state = node_update.get("graph_state")
                if not isinstance(graph_state, GraphState):
                    continue
                final_state = graph_state
                if node_name == "supervisor":
                    yield (
                        "trace",
                        {
                            "agentTrace": final_state.agent_trace,
                            "intents": final_state.intents,
                            "routingReason": final_state.routing_reason,
                        },
                    )
                    trace_emitted = True
                yield (
                    "progress",
                    {
                        "stage": node_name,
                        "status": "completed",
                        "agentTrace": final_state.agent_trace,
                        "toolCallCount": len(final_state.tool_calls),
                    },
                )

        if not trace_emitted:
            yield (
                "trace",
                {
                    "agentTrace": final_state.agent_trace,
                    "intents": final_state.intents,
                    "routingReason": final_state.routing_reason,
                },
            )

        if final_state.answer_context is not None and _requires_grounded_safety_answer(final_state):
            draft = str(final_state.answer_context.get("draft") or "")
            final_state.answer = draft
            yield (
                "progress",
                {
                    "stage": "grounded-safety-answer",
                    "status": "completed",
                    "provider": "deterministic",
                },
            )
            if draft:
                yield ("token", {"delta": draft})
        elif final_state.answer_context is not None and self.routing_mode == "workflow":
            final_state.answer = str(final_state.answer_context.get("draft") or "")
            if final_state.answer:
                yield ("token", {"delta": final_state.answer})
        elif final_state.answer_context is not None:
            yield (
                "progress",
                {
                    "stage": "provider-synthesis",
                    "status": "started",
                    "provider": self.llm_provider.name,
                },
            )
            deltas: list[str] = []
            draft = str(final_state.answer_context.get("draft") or "")
            try:
                for delta in stream_synthesis(self.llm_provider, final_state.answer_context):
                    if not delta:
                        continue
                    deltas.append(delta)
                    yield ("token", {"delta": delta})
            except LLMProviderError:
                # The grounded draft is already composed, so a rewrite that fails
                # costs the answer's wording, not the answer. Once tokens have
                # been sent they cannot be retracted, so a mid-stream failure
                # keeps what was said and appends the rest of the draft.
                if not deltas and draft:
                    deltas.append(draft)
                    yield ("token", {"delta": draft})
                elif draft:
                    remainder = "\n\n" + draft
                    deltas.append(remainder)
                    yield ("token", {"delta": remainder})
            final_state.answer = "".join(deltas)
            yield (
                "progress",
                {
                    "stage": "provider-synthesis",
                    "status": "completed",
                    "provider": self.llm_provider.name,
                },
            )
        elif final_state.answer:
            yield ("token", {"delta": final_state.answer})

        yield ("done", final_state.to_response())

    def _run_graph(self, request: dict) -> GraphState:
        context = self.executor.identity(request["machineId"])
        if context.machine is None:
            raise ValueError("Machine not found.")

        initial_state = self._initial_workflow_state(request, context=context, streaming=False)
        final_state = self.graph.invoke(initial_state)

        return final_state["graph_state"]

    def _request_context(self, request: dict) -> MachineContext:
        identity = self.executor.identity(request["machineId"])
        if identity.machine is None:
            return identity
        state = self._initial_workflow_state(
            {"sessionId": "", **request}, context=identity, streaming=False
        )
        self._supervisor(state)
        return self._load_context(state)["context"]

    @staticmethod
    def _initial_workflow_state(
        request: dict,
        *,
        context: MachineContext,
        streaming: bool,
    ) -> WorkflowState:
        graph_state = GraphState(
            session_id=request["sessionId"],
            machine_id=request["machineId"],
            user_message=request["message"],
            messages=request.get("messages", []),
            # Defaults to the anonymous context, which can see nothing.
            # A caller that forgets to pass an identity gets refusals, not
            # someone else's data.
            access=request.get("access") or ANONYMOUS,
            # Front matter differs per manual across the corpus - 7, 5, 11, 0 -
            # so this is read per machine rather than assumed.
            printed_page_offset=getattr(context.manual, "printed_page_offset", 0) or 0,
        )
        # The tenant boundary is checked here as well as at the HTTP edge. The
        # gateway is the only caller today, but a check that lives solely in the
        # caller is a check the graph does not have: run the orchestrator
        # directly and another company's machine would answer.
        denial = check_tenancy(
            graph_state.access,
            getattr(context.machine, "company_id", None),
            machine_id=request["machineId"],
        )
        if denial is not None:
            graph_state.deny(denial)

        return {
            "graph_state": graph_state,
            "context": context,
            "streaming": streaming,
        }

    def _build_graph(self):
        workflow = StateGraph(WorkflowState)
        workflow.add_node("supervisor", self._supervisor)
        workflow.add_node("load-context", self._load_context)
        workflow.add_node("doc-agent", self._doc_agent)
        workflow.add_node("telemetry-agent", self._telemetry_agent)
        workflow.add_node("troubleshooting-agent", self._troubleshooting_agent)
        workflow.add_node("business-agent", self._business_agent)
        workflow.add_node("action-planner", self._action_planner)
        workflow.add_node("answer", self._answer)

        workflow.add_edge(START, "supervisor")
        workflow.add_edge("supervisor", "load-context")
        workflow.add_conditional_edges("load-context", _route_from_supervisor, _route_map())
        workflow.add_conditional_edges("doc-agent", _route_after_doc_agent, _route_map())
        workflow.add_conditional_edges(
            "telemetry-agent", _route_after_telemetry_agent, _route_map()
        )
        workflow.add_conditional_edges(
            "troubleshooting-agent",
            _route_after_troubleshooting_agent,
            _route_map(),
        )
        workflow.add_edge("business-agent", "action-planner")
        workflow.add_edge("action-planner", "answer")
        workflow.add_edge("answer", END)

        # No checkpointer: each turn supplies the whole state, and conversation
        # context and restart recovery live in the session store. A checkpointer
        # here only accumulated every step of every turn in process memory.
        return workflow.compile()

    def _supervisor(self, state: WorkflowState) -> dict:
        graph_state = state["graph_state"]
        if not supervisor_guard(graph_state):
            return {"graph_state": graph_state}

        # The planner never sees a safety-sensitive turn: the guard has already
        # refused what must be refused, and a restart question stays on the
        # keyword path whose answer is held to grounded evidence. Non-English
        # turns also stay there during the English-only pilot; the shadow log
        # records their share so the pilot can decide its language scope.
        english = likely_english(graph_state.operator_context)
        metrics.increment(
            "arol_routing_language_total", {"language": "english" if english else "other"}
        )
        keyword_path = (
            self.routing_mode in {"legacy", "shadow"}
            or graph_state.safety_sensitive
            or (self.routing_mode == "workflow" and not english)
        )
        if keyword_path:
            supervisor_node(graph_state, self.llm_provider)
            plan = legacy_plan(graph_state.operator_context, graph_state.intents)
            if self.routing_mode == "shadow" and not graph_state.safety_sensitive:
                self._model_plan(graph_state, shadow=True, english=english)
        else:
            plan = self._model_plan(graph_state)
            graph_state.routing_unavailable = plan.outcome == "unavailable"
            graph_state.intents = (
                list(dict.fromkeys(
                    intent for item in plan.unique_operations() for intent in SPECS[item.name].intents
                ))
                if plan.outcome == "execute"
                else ["conversation" if plan.outcome == "conversation" else "clarification"]
            )
            graph_state.agent_trace = agents_for_intents(graph_state.intents)
            graph_state.routing_reason = routing_reason(graph_state.intents, graph_state.agent_trace)
            if graph_state.routing_unavailable:
                graph_state.routing_reason = "Chat routing is unavailable."
            graph_state.routed_by_model = self.planner is not None

        graph_state.operations = [item.model_dump() for item in plan.unique_operations()]
        return {"graph_state": graph_state}

    def _model_plan(
        self, state: GraphState, *, shadow: bool = False, english: bool = True
    ) -> RoutePlan:
        if self.planner is None:
            return RoutePlan(outcome="unavailable")
        recent_turns = [
            item["content"] for item in state.messages
            if item.get("role") == "user" and isinstance(item.get("content"), str)
        ]
        if recent_turns and recent_turns[-1] == state.operator_context:
            recent_turns.pop()
        started = perf_counter()
        try:
            plan = self.planner.plan(state.operator_context, recent_turns[-2:])
            self._planner_warm = True
        except PlannerUnavailable:
            plan = RoutePlan(outcome="unavailable")
        elapsed = (perf_counter() - started) * 1000
        metrics.observe("arol_routing_ms", elapsed, {"mode": self.routing_mode})
        # Outages and invalid plans are different failures with different fixes:
        # one is the runtime, the other is the model. They are counted apart.
        status = "unavailable" if plan.outcome == "unavailable" else plan.planner_status
        metrics.increment("arol_routing_plans_total", {"mode": self.routing_mode, "status": status})
        logger.info(
            "workflow_plan",
            extra={
                "planner": self.planner.name,
                "plan_version": plan.version,
                "planner_status": status,
                "operations": [item.name for item in plan.unique_operations()],
                "outcome": plan.outcome,
                "routing_ms": elapsed,
                "shadow": shadow,
                "english": english,
            },
        )
        return plan

    def _load_context(self, state: WorkflowState) -> dict:
        graph_state = state["graph_state"]
        requests = graph_state.operations or []
        if not requests:
            return {"context": state["context"]}
        plan = RoutePlan.model_validate({"outcome": "execute", "operations": requests})
        for item in plan.unique_operations():
            denial = check_domain(
                graph_state.access, SPECS[item.name].domain, machine_id=graph_state.machine_id
            )
            if denial:
                graph_state.deny(denial)
        with mcp_scope(graph_state.access, graph_state.machine_id):
            context, results = self.executor.read_operations(
                state["context"], graph_state.access, plan
            )
        graph_state.resource_errors = context.business_errors
        graph_state.operation_results = [result.summary() for result in results]
        logger.info("workflow_results", extra={"results": graph_state.operation_results})
        return {"context": context, "graph_state": graph_state, "results": results}

    def _doc_agent(self, state: WorkflowState) -> dict:
        with mcp_scope(state["graph_state"].access, state["graph_state"].machine_id):
            graph_state = doc_agent_node(
                state["graph_state"],
                state["context"].manual,
                state["context"].telemetry,
                self.tools,
            )
        return {"graph_state": graph_state}

    def _telemetry_agent(self, state: WorkflowState) -> dict:
        with mcp_scope(state["graph_state"].access, state["graph_state"].machine_id):
            graph_state = telemetry_agent_node(
                state["graph_state"],
                state["context"].telemetry,
                self.tools,
            )
        return {"graph_state": graph_state}

    def _troubleshooting_agent(self, state: WorkflowState) -> dict:
        graph_state = troubleshooting_agent_node(
            state["graph_state"],
            state["context"].telemetry,
            self.tools,
        )
        return {"graph_state": graph_state}

    def _business_agent(self, state: WorkflowState) -> dict:
        graph_state = business_agent_node(
            state["graph_state"],
            state["context"].contract,
            state["context"].orders,
            state["context"].service_history,
            state["context"].business_errors,
            self.tools,
            quotes=state["context"].quotes,
        )
        context = state["context"]
        if (
            any(
                item["name"] == "assess_maintenance_due" for item in graph_state.operations or []
            )
            and graph_state.access.can_see(Domain.OPERATIONAL)
            and not graph_state.safety_blocked
            and not graph_state.tenancy_denied
            and context.manual
        ):
            try:
                # Read by the executor with the rest of the plan; nothing here
                # reaches a data source of its own.
                rows = context.telemetry_history or []
                directory = _manuals_dir(get_settings()).resolve()
                name = Path(unquote(urlparse(context.manual.url).path)).name
                path = (directory / name).resolve()
                if path.parent != directory:
                    raise ValueError("Invalid manual path")
                settings = get_settings()
                due, due_unavailable = due_statuses(
                    settings.maintenance_intervals_path, path,
                    context.operating_hours, list(context.task_completions),
                    now=platform_now(), stale_after=timedelta(seconds=settings.telemetry_stale_seconds),
                )
                bullets, evidence = assess_maintenance(
                    path, context.manual.url, rows, context.service_history,
                    due=due, due_unavailable=due_unavailable,
                )
                graph_state.maintenance_assessment = bullets
                graph_state.evidence.extend(evidence)
                graph_state.tool_calls.append(
                    ToolCallRecord.create(
                        name="maintenance.assess_due",
                        agent="business-agent",
                        status="ok",
                        input_summary="Machine manual intervals and hourly telemetry",
                        output_summary=f"Compared {len(evidence)} intervals with {len(rows)} hourly readings.",
                    )
                )
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                graph_state.maintenance_assessment = [
                    "Maintenance due status could not be calculated from the available manual and "
                    "telemetry. Please retry or consult the task log."
                ]
                graph_state.tool_calls.append(
                    ToolCallRecord.create(
                        name="maintenance.assess_due",
                        agent="business-agent",
                        status="error",
                        input_summary="Machine manual intervals and hourly telemetry",
                        output_summary=str(exc),
                    )
                )
        return {"graph_state": graph_state}

    def _action_planner(self, state: WorkflowState) -> dict:
        graph_state = action_planner_node(
            state["graph_state"],
            state["context"].telemetry,
            state["context"].contract,
        )
        return {"graph_state": graph_state}

    def _answer(self, state: WorkflowState) -> dict:
        graph_state = answer_node(
            state["graph_state"],
            _context_machine_label(state["context"]),
            state["context"].telemetry,
            state["context"].contract,
            None if state.get("streaming") or self.routing_mode == "workflow" else self.llm_provider,
            orders=state["context"].orders,
            service_history=state["context"].service_history,
            quotes=state["context"].quotes,
            results=state.get("results", ()),
        )
        return {"graph_state": graph_state}


def response_to_sse_events(response: dict) -> Iterator[str]:
    yield _sse_event(
        "trace",
        {
            "agentTrace": response["agentTrace"],
            "intents": response.get("intents", []),
            "routingReason": response.get("routingReason", ""),
        },
    )

    content = response["message"]["content"]
    if content:
        yield _sse_event("token", {"delta": content})

    yield _sse_event("done", response)


def complete_chat(request: dict) -> dict:
    return _DEFAULT_ORCHESTRATOR.complete_chat(request)


def stream_chat(request: dict) -> Iterator[str]:
    return _DEFAULT_ORCHESTRATOR.stream_chat(request)


def stream_chat_events(request: dict) -> Iterator[tuple[str, dict]]:
    return _DEFAULT_ORCHESTRATOR.stream_chat_events(request)


def sse_event(event: str, payload: dict) -> str:
    return _sse_event(event, payload)


def warm_planner() -> bool:
    return _DEFAULT_ORCHESTRATOR.warm_planner()


def planner_readiness() -> dict:
    return _DEFAULT_ORCHESTRATOR.planner_readiness()


def graph_definition(*, session_persistence: str = "in-memory") -> dict:
    return {
        "engine": "langgraph.StateGraph",
        "nodes": list(WORKFLOW_NODES),
        "edges": [
            {"from": "START", "to": "supervisor", "type": "direct"},
            {"from": "supervisor", "to": "load-context", "type": "direct"},
            {
                "from": "load-context",
                "to": [
                    "doc-agent",
                    "telemetry-agent",
                    "troubleshooting-agent",
                    "business-agent",
                    "action-planner",
                ],
                "type": "conditional",
            },
            {
                "from": "doc-agent",
                "to": [
                    "telemetry-agent",
                    "troubleshooting-agent",
                    "business-agent",
                    "action-planner",
                ],
                "type": "conditional",
            },
            {
                "from": "telemetry-agent",
                "to": ["troubleshooting-agent", "business-agent", "action-planner"],
                "type": "conditional",
            },
            {
                "from": "troubleshooting-agent",
                "to": ["business-agent", "action-planner"],
                "type": "conditional",
            },
            {"from": "business-agent", "to": "action-planner", "type": "direct"},
            {"from": "action-planner", "to": "answer", "type": "direct"},
            {"from": "answer", "to": "END", "type": "direct"},
        ],
        "agentSequence": list(AGENT_SEQUENCE),
        "checkpointing": {"type": "none", "stateSource": "sessionStore"},
        "sessionPersistence": {
            "type": session_persistence,
            "ownerField": "ownerSubject",
            "ttlField": "expiresAt",
        },
        "responseFields": list(RESPONSE_FIELDS),
    }


def _route_map() -> dict[RouteName, str]:
    return {
        "doc-agent": "doc-agent",
        "telemetry-agent": "telemetry-agent",
        "troubleshooting-agent": "troubleshooting-agent",
        "business-agent": "business-agent",
        "action-planner": "action-planner",
    }


def _route_from_supervisor(state: WorkflowState) -> RouteName:
    graph_state = state["graph_state"]
    if graph_state.safety_blocked:
        return "action-planner"

    return _next_route(graph_state, after=None)


def _route_after_doc_agent(state: WorkflowState) -> RouteName:
    return _next_route(state["graph_state"], after="doc-agent")


def _route_after_telemetry_agent(state: WorkflowState) -> RouteName:
    return _next_route(state["graph_state"], after="telemetry-agent")


def _route_after_troubleshooting_agent(state: WorkflowState) -> RouteName:
    return _next_route(state["graph_state"], after="troubleshooting-agent")


def _next_route(graph_state: GraphState, after: AgentNodeName | None) -> RouteName:
    start_index = 0 if after is None else AGENT_SEQUENCE.index(after) + 1

    for agent in AGENT_SEQUENCE[start_index:]:
        if agent in graph_state.agent_trace:
            return agent

    return "action-planner"


def build_operation_planner(settings) -> Planner:
    base_url = settings.routing_url or settings.ollama_base_url
    if settings.routing_provider == "decision":
        return DecisionPlanner(
            base_url, settings.routing_model, settings.routing_timeout_seconds,
            settings.routing_threshold, _routing_thresholds(settings.routing_thresholds_path),
        )
    if settings.routing_provider != "ollama":
        raise ValueError("Invalid ROUTING_PROVIDER.")
    return OllamaPlanner(base_url, settings.routing_model, settings.routing_timeout_seconds)


def _routing_thresholds(path: Path | None) -> dict[str, float]:
    """Per-operation thresholds from the tuning run: ``{"thresholds": {name: value}}``."""
    if path is None:
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    thresholds = payload.get("thresholds") if isinstance(payload, dict) else None
    if not isinstance(thresholds, dict):
        raise ValueError("ROUTING_THRESHOLDS_PATH must hold a 'thresholds' object.")
    return {str(name): float(value) for name, value in thresholds.items()}


def _context_machine_label(context: MachineContext) -> str:
    return machine_label(context.machine)


def _sse_event(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


_DEFAULT_ORCHESTRATOR = Orchestrator()
