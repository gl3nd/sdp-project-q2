"""The application contract for model-generated and typed requests."""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from arol_ai.access import Domain

OperationName = Literal[
    "search_manual", "explain_alarm", "get_telemetry", "diagnose_alarms",
    "list_service_history", "assess_maintenance_due", "list_quotes",
    "compare_quote_revisions", "get_delivery_and_cost", "list_orders",
    "list_open_orders", "get_spare_parts_order_info", "get_maintenance_safety",
    "get_service_entitlement",
]


@dataclass(frozen=True)
class OperationSpec:
    description: str
    domain: Domain
    intents: tuple[str, ...]
    resources: tuple[str, ...] = ()


SPECS: dict[OperationName, OperationSpec] = {
    "search_manual": OperationSpec(
        "Find instructions or specifications in this machine's manual.",
        Domain.COMMON, ("documentation",),
    ),
    "explain_alarm": OperationSpec(
        "Explain an explicitly named alarm code and its cited manual guidance.",
        Domain.COMMON, ("documentation", "telemetry"),
    ),
    "get_telemetry": OperationSpec(
        "Read current machine status, measurements or active alarms.",
        Domain.OPERATIONAL, ("telemetry",),
    ),
    "diagnose_alarms": OperationSpec(
        "Investigate recurring alarms or a stopped machine and provide grounded checks.",
        Domain.COMMON, ("documentation", "telemetry", "troubleshooting"),
    ),
    "list_service_history": OperationSpec(
        "Find service records, completed work or outstanding maintenance tickets.",
        Domain.OPERATIONAL, ("business",), ("service_history",),
    ),
    "assess_maintenance_due": OperationSpec(
        "Assess periodic maintenance due and report the last scheduled service if available.",
        Domain.OPERATIONAL, ("business",), ("service_history",),
    ),
    "list_quotes": OperationSpec(
        "Find quotations issued to this customer.",
        Domain.COMMERCIAL, ("business",), ("quotes",),
    ),
    "compare_quote_revisions": OperationSpec(
        "Explain the latest quotation revision and how it changed.",
        Domain.COMMERCIAL, ("business",), ("quotes",),
    ),
    "get_delivery_and_cost": OperationSpec(
        "Find the delivery date or acquisition cost of this machine.",
        Domain.COMMERCIAL, ("business",), ("entitlement", "quotes"),
    ),
    "list_orders": OperationSpec(
        "List orders associated with this machine.",
        Domain.COMMERCIAL, ("business",), ("orders",),
    ),
    "list_open_orders": OperationSpec(
        "List outstanding orders associated with this machine.",
        Domain.COMMERCIAL, ("business",), ("orders",),
    ),
    "get_spare_parts_order_info": OperationSpec(
        "Explain how to order spare parts using existing records. This is a read.",
        Domain.COMMERCIAL, ("business",), ("orders",),
    ),
    "get_maintenance_safety": OperationSpec(
        "Find OEM safety procedures to read before maintenance.",
        Domain.COMMON, ("documentation",),
    ),
    "get_service_entitlement": OperationSpec(
        "Find warranty, service coverage, contract or SLA information.",
        Domain.COMMERCIAL, ("business",), ("entitlement",),
    ),
}


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: OperationName
    alarm_code: str | None = Field(default=None, pattern=r"^AL[0-9]{3}$")
    limit: StrictInt | None = Field(default=None, ge=1, le=25)
    service_status: Literal["open", "completed"] | None = None

    @model_validator(mode="after")
    def check_arguments(self) -> "OperationRequest":
        if self.name == "explain_alarm" and self.alarm_code is None:
            raise ValueError("An alarm code is required.")
        if self.alarm_code and self.name not in {"explain_alarm", "diagnose_alarms"}:
            raise ValueError("Alarm code is not applicable to this operation.")
        if self.service_status and self.name != "list_service_history":
            raise ValueError("Service status is only valid for service history.")
        if self.limit is not None and self.name not in {
            "list_orders", "list_open_orders", "list_service_history", "list_quotes",
        }:
            raise ValueError("Limit is not applicable to this operation.")
        return self


class RoutePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    outcome: Literal["execute", "clarify", "unsupported", "conversation", "unavailable"]
    operations: tuple[OperationRequest, ...] = Field(default=(), max_length=len(SPECS))

    @model_validator(mode="after")
    def check_outcome(self) -> "RoutePlan":
        if bool(self.operations) != (self.outcome == "execute"):
            raise ValueError("Only an execute plan can contain operations.")
        return self

    def unique_operations(self) -> tuple[OperationRequest, ...]:
        return tuple(dict.fromkeys(self.operations))


def operation_plan(*operations: OperationRequest) -> RoutePlan:
    return RoutePlan(outcome="execute", operations=operations)
