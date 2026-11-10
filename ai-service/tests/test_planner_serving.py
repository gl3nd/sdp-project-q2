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
