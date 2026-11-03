"""Compatibility routing for fixtures and the migration shadow run."""

from arol_ai.agents.maintenance import maintenance_due_requested
from arol_ai.alarm_codes import extract_alarm_code
from arol_ai.graph.edges import _without_negated_spans
from arol_ai.graph.nodes import business_data_requested
from arol_ai.workflows.operations import OperationName, RoutePlan, operation_plan
from arol_ai.workflows.planner import extract_operation


def legacy_plan(message: str, intents: list[str]) -> RoutePlan:
    scoped = _without_negated_spans(message.casefold())
    code = extract_alarm_code(scoped)
    names: list[OperationName] = []
    if "troubleshooting" in intents:
        names.append("diagnose_alarms")
    elif code and "telemetry" in intents:
        names.append("explain_alarm")
    else:
        if "documentation" in intents:
            names.append("search_manual")
        if "telemetry" in intents:
            names.append("get_telemetry")
    if "business" in intents:
        resources = business_data_requested(scoped)
        if resources["entitlement"]:
            names.append("get_service_entitlement")
        if resources["orders"]:
            names.append("list_orders")
        if resources["quotes"]:
            names.append("list_quotes")
        if resources["service_history"]:
            if maintenance_due_requested(scoped):
                names.append("assess_maintenance_due")
            else:
                names.append("list_service_history")
    if names:
        return operation_plan(*(extract_operation(name, scoped, code) for name in names))
    return RoutePlan(outcome="conversation" if "conversation" in intents else "unsupported")
