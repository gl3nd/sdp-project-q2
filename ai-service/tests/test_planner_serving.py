import json

import pytest

from arol_ai.graph.orchestrator import Orchestrator
from arol_ai.workflows import planner as planner_module
from arol_ai.workflows.operations import OperationRequest, operation_plan
from arol_ai.workflows.planner import DecisionPlanner, OllamaPlanner, PlannerUnavailable


@pytest.fixture
def posted(monkeypatch):
    calls = []

    def fake_post(base_url, path, payload, timeout):
        calls.append((path, payload))
        if path == "/api/chat":
            plan = operation_plan(OperationRequest(name="get_telemetry"))
            return {"message": {"content": plan.model_dump_json()}}
        return {"answers": {name: {"noul": 0.0} for name in payload["questions"]}}

    monkeypatch.setattr(planner_module, "_post", fake_post)
    return calls


def test_planner_requests_keep_the_model_loaded(posted):
    OllamaPlanner("http://ollama", "qwen", 1.0).plan("Show telemetry")
    DecisionPlanner("http://ollama", "kev", 1.0).plan("Show telemetry")
    assert [payload["keep_alive"] for _, payload in posted] == [-1, -1]


class ScriptedPlanner:
    name = "scripted"
    base_url = None

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    def plan(self, message, recent_turns=()):
        self.calls += 1
        if self.fail:
            raise PlannerUnavailable("down")
        return operation_plan(OperationRequest(name="get_telemetry"))


def test_warm_up_marks_the_workflow_planner_ready():
    planner = ScriptedPlanner()
    chat = Orchestrator(planner=planner)
    assert chat.warm_planner() is True
    status = chat.planner_readiness()
    assert status == {
        "status": "ready", "mode": "workflow", "planner": "scripted", "required": True,
    }


def test_failed_warm_up_reports_routing_unavailable():
    chat = Orchestrator(planner=ScriptedPlanner(fail=True))
    assert chat.warm_planner() is False
    assert chat.planner_readiness()["status"] == "unavailable"


def test_readiness_trusts_ollama_over_the_warm_up_record(monkeypatch):
    planner = ScriptedPlanner()
    planner.base_url = "http://ollama"
    chat = Orchestrator(planner=planner)
    chat.warm_planner()
    monkeypatch.setattr("arol_ai.graph.orchestrator.model_loaded", lambda *_: False)
    assert chat.planner_readiness()["status"] == "unavailable"


def test_model_loaded_reads_ollama_process_list(monkeypatch):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _):
            return json.dumps({"models": [{"name": "qwen3.5:4b-q4_K_M"}]}).encode()

    monkeypatch.setattr(planner_module, "urlopen", lambda *_, **__: Response())
    assert planner_module.model_loaded("http://ollama", "qwen3.5:4b-q4_K_M") is True
    assert planner_module.model_loaded("http://ollama", "kev:4b-q4_K_M") is False


def _ollama_returning(monkeypatch, content):
    monkeypatch.setattr(
        planner_module, "_post", lambda *_: {"message": {"content": content}},
    )
    return OllamaPlanner("http://ollama", "qwen", 1.0)


def test_model_schema_has_no_unavailable_outcome_and_one_variant_per_operation():
    from arol_ai.workflows.operations import SPECS, planner_schema

    schema = planner_schema()
    assert "unavailable" not in schema["properties"]["outcome"]["enum"]
    assert "version" not in schema["properties"]
    variants = schema["properties"]["operations"]["items"]["anyOf"]
    assert len(variants) == len(SPECS)
    telemetry = schema["$defs"]["GetTelemetry"]
    assert set(telemetry["properties"]) == {"name"}
    assert telemetry["additionalProperties"] is False


def test_inapplicable_argument_is_dropped_not_an_outage(monkeypatch):
    planner = _ollama_returning(
        monkeypatch, '{"outcome":"execute","operations":[{"name":"get_telemetry","limit":3}]}'
    )
    plan = planner.plan("Show telemetry")
    assert plan.outcome == "execute"
    assert plan.planner_status == "repaired"
    assert plan.operations[0].limit is None


@pytest.mark.parametrize(
    "content",
    [
        '{"outcome":"execute","operations":[{"name":"explain_alarm"}]}',
        '{"outcome":"execute","operations":[{"name":"delete_orders"}]}',
        '{"outcome":"clarify","operations":[{"name":"get_telemetry"}]}',
        '{"outcome":"execute","operat',
    ],
)
def test_invalid_plan_asks_for_clarification(monkeypatch, content):
    plan = _ollama_returning(monkeypatch, content).plan("What does that alarm mean?")
    assert (plan.outcome, plan.planner_status) == ("clarify", "invalid")


def test_missing_content_is_still_an_outage(monkeypatch):
    monkeypatch.setattr(planner_module, "_post", lambda *_: {"error": "model not found"})
    with pytest.raises(PlannerUnavailable):
        OllamaPlanner("http://ollama", "qwen", 1.0).plan("Show telemetry")


def test_invalid_plan_is_answered_as_clarification_not_unavailability():
    class Invalid:
        name = "scripted"
        base_url = None

        def plan(self, message, recent_turns=()):
            from arol_ai.workflows.operations import RoutePlan

            return RoutePlan(outcome="clarify", planner_status="invalid")

    from arol_ai.access import AccessContext

    response = Orchestrator(planner=Invalid()).complete_chat({
        "sessionId": "invalid", "machineId": "MCH-0004", "message": "Show me that",
        "access": AccessContext(company_id="CMP-003", visibility="full"),
    })
    assert "temporarily unavailable" not in response["message"]["content"]
    assert response["intents"] == ["clarification"]


def test_decision_thresholds_are_per_operation(monkeypatch):
    scores = {"get_telemetry": 0.7, "list_orders": 0.7}

    def fake_post(base_url, path, payload, timeout):
        return {"answers": {name: {"noul": scores.get(name, 0.0)} for name in payload["questions"]}}

    monkeypatch.setattr(planner_module, "_post", fake_post)
    planner = DecisionPlanner("http://ollama", "kev", 1.0, 0.8, {"get_telemetry": 0.65})
    plan = planner.plan("Show telemetry")
    assert [item.name for item in plan.operations] == ["get_telemetry"]


@pytest.mark.parametrize("thresholds", [{"get_telemetry": 0.3}, {"delete_orders": 0.9}])
def test_decision_thresholds_are_validated(thresholds):
    with pytest.raises(ValueError):
        DecisionPlanner("http://ollama", "kev", 1.0, 0.8, thresholds)
