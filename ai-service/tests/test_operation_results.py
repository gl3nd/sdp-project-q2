"""Each planned operation gets its own result, filters and limit."""

import pytest

from arol_ai.access import AccessContext
from arol_ai.connectors.business import BusinessConnectorError
from arol_ai.data.manifest_repository import ManifestMachineRepository
from arol_ai.domain.models import OrderRecord, ServiceHistoryRecord
from arol_ai.graph.orchestrator import Orchestrator
from arol_ai.workflows.executor import WorkflowExecutor
from arol_ai.workflows.operations import OperationRequest, operation_plan

FULL = AccessContext(company_id="CMP-003", visibility="full")
TECHNICIAN = AccessContext(company_id="CMP-003", visibility="technician")
MACHINE = "MCH-0004"

ORDERS = [
    OrderRecord("ORD-OPEN-OLD", status="Confirmed", order_date="2026-01-10"),
    OrderRecord("ORD-CLOSED-1", status="Closed", order_date="2026-06-01"),
    OrderRecord("ORD-CLOSED-2", status="Closed", order_date="2026-05-01"),
    OrderRecord("ORD-CLOSED-3", status="Closed", order_date="2026-04-01"),
    OrderRecord("ORD-CLOSED-4", status="Closed", order_date="2026-03-01"),
]
TICKETS = [
    ServiceHistoryRecord("TCK-OPEN", MACHINE, ticket_type="Corrective", status="Open",
                         created_date="2026-07-01"),
    ServiceHistoryRecord("TCK-DONE", MACHINE, ticket_type="Scheduled maintenance",
                         status="Closed", created_date="2026-06-01"),
]


class Business:
    def __init__(self, failing=()):
        self.failing = set(failing)
        self.calls = []

    def _serve(self, resource, value):
        self.calls.append(resource)
        if resource in self.failing:
            raise BusinessConnectorError(resource)
        return value

    def orders(self, machine_id):
        return self._serve("orders", list(ORDERS))

    def service_history(self, machine_id):
        return self._serve("service_history", list(TICKETS))

    def service_contract(self, machine_id):
        return self._serve("entitlement", None)

    def quotes(self, company_id):
        return self._serve("quotes", [])


class Telemetry:
    def __init__(self):
        self.history_calls = []

    def latest_snapshot(self, machine_id):
        return None

    def history(self, machine_id, limit):
        self.history_calls.append((machine_id, limit))
        return [{"timestamp": "2026-08-01T00:00:00Z", "uptimePercentage": 90}]


def _executor(business=None, telemetry=None):
    repository = ManifestMachineRepository(
        business_connector=business or Business(), telemetry_connector=telemetry or Telemetry()
    )
    return WorkflowExecutor(repository), repository


def _read(*operations, access=FULL, business=None, telemetry=None):
    executor, _ = _executor(business, telemetry)
    identity = executor.identity(MACHINE)
    return executor.read_operations(identity, access, operation_plan(*operations))


def test_last_three_orders_and_all_open_orders_are_two_results():
    context, results = _read(
        OperationRequest(name="list_orders", limit=3), OperationRequest(name="list_open_orders")
    )
    latest, open_orders = results
    assert [order.order_id for order in latest.records] == [
        "ORD-CLOSED-1", "ORD-CLOSED-2", "ORD-CLOSED-3",
    ]
    assert [order.order_id for order in open_orders.records] == ["ORD-OPEN-OLD"]
    # The context carries what was asked for and nothing else.
    assert {order.order_id for order in context.orders} == {
        "ORD-CLOSED-1", "ORD-CLOSED-2", "ORD-CLOSED-3", "ORD-OPEN-OLD",
    }


def test_chat_answers_each_order_operation_in_its_own_section():
    class Planner:
        name = "scripted"
        base_url = None

        def plan(self, message, recent_turns=()):
            return operation_plan(
                OperationRequest(name="list_orders", limit=3),
                OperationRequest(name="list_open_orders"),
            )

    repository = ManifestMachineRepository(
        business_connector=Business(), telemetry_connector=Telemetry()
    )
    response = Orchestrator(repository=repository, planner=Planner()).complete_chat({
        "sessionId": "orders", "machineId": MACHINE,
        "message": "Show the last 3 orders and every open order", "access": FULL,
    })
    content = response["message"]["content"]
    assert "Orders (latest 3)" in content
    assert "Open orders" in content
    assert "ORD-OPEN-OLD" in content
    assert "ORD-CLOSED-4" not in content


def test_completed_history_and_maintenance_due_keep_their_own_views():
    telemetry = Telemetry()
    context, results = _read(
        OperationRequest(name="list_service_history", service_status="completed"),
        OperationRequest(name="assess_maintenance_due"),
        telemetry=telemetry,
    )
    completed, maintenance = results
    assert [ticket.ticket_id for ticket in completed.records] == ["TCK-DONE"]
    assert {ticket.ticket_id for ticket in maintenance.records} == {"TCK-OPEN", "TCK-DONE"}
    # The assessment needs every ticket, so the context is not narrowed.
    assert len(context.service_history) == 2
    # And the hourly history is read by the executor, with the rest of the plan.
    assert telemetry.history_calls == [(MACHINE, 1440)]
    assert context.telemetry_history


def test_allowed_and_denied_domains_in_one_turn():
    business = Business()
    _, results = _read(
        OperationRequest(name="list_service_history"),
        OperationRequest(name="list_orders"),
        access=TECHNICIAN,
        business=business,
    )
    history, orders = results
    assert (history.status, orders.status) == ("ok", "denied")
    assert "orders" not in business.calls


def test_partial_outage_is_unavailable_not_empty():
    _, results = _read(
        OperationRequest(name="list_orders"),
        OperationRequest(name="list_service_history"),
        business=Business(failing={"orders"}),
    )
    orders, history = results
    assert orders.status == "unavailable"
    assert history.status == "ok"


def test_empty_is_distinguished_from_unavailable():
    _, results = _read(OperationRequest(name="list_quotes"))
    assert results[0].status == "empty"


def test_manual_operations_are_delegated_to_retrieval():
    _, results = _read(OperationRequest(name="search_manual"))
    assert results[0].status == "delegated"


def test_other_tenant_denies_every_operation_without_reads():
    business = Business()
    _, results = _read(
        OperationRequest(name="list_orders"),
        access=AccessContext(company_id="CMP-001", visibility="full"),
        business=business,
    )
    assert [result.status for result in results] == ["denied"]
    assert business.calls == []


@pytest.mark.parametrize("visibility", ["commercial"])
def test_maintenance_history_is_not_read_without_operational_access(visibility):
    telemetry = Telemetry()
    _, results = _read(
        OperationRequest(name="assess_maintenance_due"),
        access=AccessContext(company_id="CMP-003", visibility=visibility),
        telemetry=telemetry,
    )
    assert results[0].status == "denied"
    assert telemetry.history_calls == []
