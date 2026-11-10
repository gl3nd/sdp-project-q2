import json
from datetime import datetime, timedelta, timezone

import pytest

from arol_ai.access import AccessContext
from arol_ai.agents.maintenance import (
    OemInterval,
    OperatingHours,
    TaskCompletion,
    evaluate_interval,
)
from arol_ai.data.manifest_repository import ManifestMachineRepository
from arol_ai.domain.models import OrderRecord
from arol_ai.graph.orchestrator import Orchestrator
from arol_ai.workflows.operations import OperationRequest, RoutePlan, operation_plan
from arol_ai.workflows.planner import PlannerUnavailable


class Orders:
    def __init__(self):
        self.calls = []

    def orders(self, machine_id):
        self.calls.append(machine_id)
        return [OrderRecord("OPEN", status="Confirmed"), OrderRecord("CLOSED", status="Closed")]


class Planner:
    name = "scripted"

    def __init__(self, unavailable=False):
        self.calls = 0
        self.unavailable = unavailable

    def plan(self, message, recent_turns=()):
        self.calls += 1
        if self.unavailable:
            raise PlannerUnavailable("test timeout")
        return operation_plan(OperationRequest(name="list_open_orders"))


@pytest.mark.parametrize("streaming", [False, True])
def test_planned_order_read_and_filter_are_shared_by_chat_paths(streaming):
    orders = Orders()
    planner = Planner()
    chat = Orchestrator(
        repository=ManifestMachineRepository(business_connector=orders), planner=planner
    )
    request = {
        "sessionId": "test", "machineId": "MCH-0004", "message": "Any outstanding purchases?",
        "access": AccessContext(company_id="CMP-003", visibility="full"),
    }
    if streaming:
        events = list(chat.stream_chat_events(request))
        assert events[0][0] == "trace"
        assert events[-1][0] == "done"
        result = events[-1][1]
    else:
        result = chat.complete_chat(request)
    assert planner.calls == 1
    assert orders.calls == ["MCH-0004"]
    result_text = json.dumps(result)
    assert "OPEN" in result_text
    assert "CLOSED" not in result_text


@pytest.mark.parametrize(
    ("access", "unavailable", "planner_calls"),
    [
        (AccessContext(company_id="CMP-002", visibility="full"), False, 0),
        (AccessContext(company_id="CMP-003", visibility="technician"), False, 1),
        (AccessContext(company_id="CMP-003", visibility="full"), True, 1),
    ],
)
def test_out_of_scope_and_failed_plans_do_not_read_orders(access, unavailable, planner_calls):
    orders = Orders()
    planner = Planner(unavailable)
    chat = Orchestrator(
        repository=ManifestMachineRepository(business_connector=orders), planner=planner
    )
    response = chat.complete_chat({
        "sessionId": "test", "machineId": "MCH-0004", "message": "Any orders?", "access": access,
    })
    assert orders.calls == []
    assert planner.calls == planner_calls
    if unavailable:
        assert "temporarily unavailable" in response["message"]["content"]
    else:
        assert response["accessDenials"]


def test_operation_schema_rejects_model_supplied_identity():
    with pytest.raises(ValueError):
        RoutePlan.model_validate({
            "outcome": "execute",
            "operations": [{"name": "list_orders", "machineId": "other"}],
        })


def test_maintenance_requires_a_verified_current_counter_and_completion():
    now = datetime(2026, 11, 26, tzinfo=timezone.utc)
    interval = OemInterval(task_id="pump", manual_revision="2", interval_hours=40, page=94)
    current = OperatingHours(counter_id="a", hours=140, recorded_at=now)
    completion = TaskCompletion(
        task_id="pump", verified=True, counter_id="a", hours=100,
        recorded_at=now - timedelta(days=2),
    )
    kwargs = {"current_revision": "2", "now": now, "stale_after": timedelta(minutes=15)}
    assert evaluate_interval(interval, current, [completion], **kwargs) == "due"
    assert evaluate_interval(interval, current, [], **kwargs) == "unknown"
    stale = current.model_copy(update={"recorded_at": now - timedelta(hours=1)})
    assert evaluate_interval(interval, stale, [completion], **kwargs) == "unknown"
