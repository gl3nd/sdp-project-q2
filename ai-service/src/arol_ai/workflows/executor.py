"""Resolve and read only the resources required by authorized operations."""

from dataclasses import replace

from arol_ai.access import AccessContext, Domain, check_tenancy
from arol_ai.data.manifest_repository import ManifestMachineRepository
from arol_ai.data.repository import MachineContextRepository
from arol_ai.domain.models import MachineContext
from arol_ai.workflows.operations import SPECS, RoutePlan

RESOURCE_DOMAINS = {
    "entitlement": Domain.COMMERCIAL,
    "orders": Domain.COMMERCIAL,
    "quotes": Domain.COMMERCIAL,
    "service_history": Domain.OPERATIONAL,
}


class WorkflowExecutor:
    def __init__(self, repository: MachineContextRepository) -> None:
        self.repository = repository

    def identity(self, machine_id: str) -> MachineContext:
        if isinstance(self.repository, ManifestMachineRepository):
            return self.repository.get_machine_context(
                machine_id, include_business=False, include_telemetry=False
            )
        return self.repository.get_machine_context(machine_id)

    def read(
        self, identity: MachineContext, access: AccessContext, plan: RoutePlan
    ) -> MachineContext:
        if identity.machine is None or check_tenancy(access, identity.machine.company_id):
            return MachineContext(machine=identity.machine, manual=None, telemetry=None, contract=None)

        operations = tuple(
            item for item in plan.unique_operations() if access.can_see(SPECS[item.name].domain)
        )
        resources = {
            key for item in operations for key in SPECS[item.name].resources
            if access.can_see(RESOURCE_DOMAINS[key])
        }
        telemetry = access.can_see(Domain.OPERATIONAL) and any(
            item.name in {"get_telemetry", "diagnose_alarms"} for item in operations
        )
        context = identity
        if isinstance(self.repository, ManifestMachineRepository) and (resources or telemetry):
            context = self.repository.get_machine_context(
                identity.machine.id,
                include_business=bool(resources),
                business_resources=resources,
                include_telemetry=telemetry,
                parallel=True,
            )
        order_requests = [item for item in operations if "orders" in SPECS[item.name].resources]
        orders = context.orders if "orders" in resources else []
        if order_requests and all(item.name == "list_open_orders" for item in order_requests):
            orders = [order for order in orders if order.is_open]
        order_limit = _limit(order_requests)
        if order_limit is not None:
            orders = sorted(orders, key=lambda item: item.order_date or "", reverse=True)[:order_limit]

        history_requests = [item for item in operations if item.name == "list_service_history"]
        history = context.service_history if "service_history" in resources else []
        if (
            history_requests and all(item.service_status for item in history_requests)
            and not any(item.name == "assess_maintenance_due" for item in operations)
        ):
            statuses = {item.service_status for item in history_requests}
            history = [
                item for item in history
                if ("open" in statuses and item.is_open)
                or ("completed" in statuses and (item.status or "").casefold() in {
                    "closed", "completed", "resolved",
                })
            ]
        history_limit = _limit(history_requests)
        if history_limit is not None and not any(
            item.name == "assess_maintenance_due" for item in operations
        ):
            history = sorted(
                history, key=lambda item: item.created_date or "", reverse=True
            )[:history_limit]

        contract = context.contract if "entitlement" in resources else None
        if contract and not access.can_see(Domain.OPERATIONAL):
            contract = replace(
                contract, open_ticket_count=None, ticket_count=None, last_scheduled_maintenance=None
            )
        quotes = context.quotes if "quotes" in resources else []
        quote_limit = _limit([item for item in operations if "quotes" in SPECS[item.name].resources])
        if quote_limit is not None:
            quotes = sorted(quotes, key=lambda item: item.created_at or "", reverse=True)[:quote_limit]
        return replace(
            context, telemetry=context.telemetry if telemetry else None,
            contract=contract, orders=orders, service_history=history, quotes=quotes,
        )


def _limit(requests) -> int | None:
    limits = [request.limit for request in requests]
    if not limits or None in limits:
        return None
    return max(limit for limit in limits if limit is not None)
