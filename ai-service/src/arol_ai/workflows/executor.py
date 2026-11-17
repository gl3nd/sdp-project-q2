"""Resolve and read only the resources required by authorized operations."""

from dataclasses import dataclass, replace
from typing import Any, Literal

from arol_ai.access import AccessContext, Domain, check_tenancy
from arol_ai.data.manifest_repository import ManifestMachineRepository
from arol_ai.data.repository import MachineContextRepository
from arol_ai.domain.models import MachineContext
from arol_ai.workflows.operations import SPECS, OperationRequest, RoutePlan

RESOURCE_DOMAINS = {
    "entitlement": Domain.COMMERCIAL,
    "orders": Domain.COMMERCIAL,
    "quotes": Domain.COMMERCIAL,
    "service_history": Domain.OPERATIONAL,
}
TELEMETRY_OPERATIONS = frozenset({"get_telemetry", "diagnose_alarms"})
#: Hourly rows read for a maintenance assessment: sixty days.
MAINTENANCE_HISTORY_ROWS = 1440
_COMPLETED = frozenset({"closed", "completed", "resolved"})

ResultStatus = Literal["ok", "empty", "denied", "unavailable", "delegated"]


@dataclass(frozen=True)
class OperationResult:
    """What one planned operation read, with its own filters applied.

    ``delegated`` marks an operation whose evidence is retrieved by an agent
    (manual search, alarm explanation) rather than read here.
    """

    operation: OperationRequest
    status: ResultStatus
    resource: str | None = None
    records: tuple[Any, ...] = ()

    def summary(self) -> dict:
        return {
            "operation": self.operation.model_dump(exclude_none=True),
            "status": self.status,
            "resource": self.resource,
            "recordCount": len(self.records),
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
        return self.read_operations(identity, access, plan)[0]

    def read_operations(
        self, identity: MachineContext, access: AccessContext, plan: RoutePlan
    ) -> tuple[MachineContext, tuple[OperationResult, ...]]:
        """Read every resource once, then filter it per operation.

        The returned context carries the union of what the operations asked
        for, so agents and evidence see exactly that and nothing more. Each
        result carries its own operation's records.
        """
        operations = plan.unique_operations()
        if identity.machine is None or check_tenancy(access, identity.machine.company_id):
            empty = MachineContext(machine=identity.machine, manual=None, telemetry=None, contract=None)
            return empty, tuple(OperationResult(item, "denied") for item in operations)

        allowed = tuple(item for item in operations if _visible(access, item))
        resources = {key for item in allowed for key in SPECS[item.name].resources}
        telemetry = any(item.name in TELEMETRY_OPERATIONS for item in allowed)
        history = any(item.name == "assess_maintenance_due" for item in allowed)
        context = identity
        if isinstance(self.repository, ManifestMachineRepository) and (
            resources or telemetry or history
        ):
            context = self.repository.get_machine_context(
                identity.machine.id,
                include_business=bool(resources),
                business_resources=resources,
                include_telemetry=telemetry,
                include_telemetry_history=MAINTENANCE_HISTORY_ROWS if history else 0,
                parallel=True,
            )

        contract = context.contract if "entitlement" in resources else None
        if contract and not access.can_see(Domain.OPERATIONAL):
            contract = replace(
                contract, open_ticket_count=None, ticket_count=None, last_scheduled_maintenance=None
            )
        fetched = {
            "orders": context.orders if "orders" in resources else [],
            "service_history": context.service_history if "service_history" in resources else [],
            "quotes": context.quotes if "quotes" in resources else [],
            "entitlement": [contract] if contract else [],
            "telemetry": [context.telemetry] if telemetry and context.telemetry else [],
        }
        results = tuple(
            _result(item, access, fetched, context.business_errors) for item in operations
        )

        # A resource an operation reads only as supporting data - quotes behind
        # delivery and cost, every ticket behind a maintenance assessment - is
        # not filtered by any operation, so it is carried whole.
        unfiltered = {
            key for item in allowed for key in SPECS[item.name].resources
            if key != _primary_resource(item)
        } | ({"service_history"} if history else set())

        def union(resource: str) -> list:
            if resource in unfiltered:
                return list(fetched[resource])
            chosen = {
                id(record) for result in results if result.resource == resource
                for record in result.records
            }
            return [record for record in fetched[resource] if id(record) in chosen]

        merged = replace(
            context,
            telemetry=context.telemetry if telemetry else None,
            contract=contract,
            orders=union("orders"),
            service_history=union("service_history"),
            quotes=union("quotes"),
            telemetry_history=context.telemetry_history if history else None,
            operating_hours=context.operating_hours if history else None,
            task_completions=context.task_completions if history else [],
        )
        return merged, results


def _visible(access: AccessContext, operation: OperationRequest) -> bool:
    spec = SPECS[operation.name]
    return access.can_see(spec.domain) and all(
        access.can_see(RESOURCE_DOMAINS[key]) for key in spec.resources
    )


def _result(
    operation: OperationRequest,
    access: AccessContext,
    fetched: dict[str, list],
    errors: dict[str, str],
) -> OperationResult:
    spec = SPECS[operation.name]
    resource = _primary_resource(operation)
    if not _visible(access, operation):
        return OperationResult(operation, "denied", resource)
    if resource is None:
        return OperationResult(operation, "delegated")
    if any(key in errors for key in spec.resources):
        return OperationResult(operation, "unavailable", resource)
    records = _filtered(operation, fetched[resource])
    return OperationResult(operation, "ok" if records else "empty", resource, tuple(records))


def _primary_resource(operation: OperationRequest) -> str | None:
    if operation.name in TELEMETRY_OPERATIONS:
        return "telemetry"
    resources = SPECS[operation.name].resources
    if not resources:
        return None
    # Delivery and cost is answered from the service record first.
    return resources[0]


def _filtered(operation: OperationRequest, records: list) -> list:
    if operation.name == "list_open_orders":
        records = [order for order in records if order.is_open]
    if operation.name == "list_service_history" and operation.service_status:
        records = [
            item for item in records
            if (operation.service_status == "open" and item.is_open)
            or (
                operation.service_status == "completed"
                and (item.status or "").casefold() in _COMPLETED
            )
        ]
    if operation.limit is not None:
        date = {
            "list_orders": "order_date", "list_open_orders": "order_date",
            "list_service_history": "created_date", "list_quotes": "created_at",
        }[operation.name]
        records = sorted(
            records, key=lambda item: getattr(item, date) or "", reverse=True
        )[: operation.limit]
    return list(records)
