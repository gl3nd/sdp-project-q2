"""The application contract for model-generated and typed requests."""

import json
from dataclasses import dataclass
from typing import Any, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationError,
    create_model,
    model_validator,
)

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
    #: How the planner's raw output became this plan: as returned, with
    #: inapplicable arguments dropped, or replaced by a clarification because it
    #: broke the contract. Recorded so invalid plans are never counted as outages.
    planner_status: Literal["ok", "repaired", "invalid"] = "ok"

    @model_validator(mode="after")
    def check_outcome(self) -> "RoutePlan":
        if bool(self.operations) != (self.outcome == "execute"):
            raise ValueError("Only an execute plan can contain operations.")
        return self

    def unique_operations(self) -> tuple[OperationRequest, ...]:
        return tuple(dict.fromkeys(self.operations))


def operation_plan(*operations: OperationRequest) -> RoutePlan:
    return RoutePlan(outcome="execute", operations=operations)


#: The arguments each operation accepts. Everything else is inapplicable.
OPERATION_FIELDS: dict[str, dict[str, tuple[Any, Any]]] = {name: {} for name in SPECS}
OPERATION_FIELDS["explain_alarm"] = {"alarm_code": (str, Field(pattern=r"^AL[0-9]{3}$"))}
OPERATION_FIELDS["diagnose_alarms"] = {
    "alarm_code": (str | None, Field(default=None, pattern=r"^AL[0-9]{3}$")),
}
for _name in ("list_orders", "list_open_orders", "list_quotes"):
    OPERATION_FIELDS[_name] = {"limit": (int | None, Field(default=None, ge=1, le=25))}
OPERATION_FIELDS["list_service_history"] = {
    "limit": (int | None, Field(default=None, ge=1, le=25)),
    "service_status": (Literal["open", "completed"] | None, None),
}


def _model_operation(name: str) -> type[BaseModel]:
    return create_model(
        "".join(part.title() for part in name.split("_")),
        __config__=ConfigDict(extra="forbid"),
        name=(Literal[name], ...),
        **OPERATION_FIELDS[name],
    )


_MODEL_OPERATIONS = tuple(_model_operation(name) for name in SPECS)


class PlannerOutput(BaseModel):
    """What the model is allowed to say. Narrower than :class:`RoutePlan`.

    There is no ``unavailable`` outcome and no version: those are the
    application's to decide. Each operation is its own variant listing only
    its own arguments, so a schema-constrained decoder cannot attach a limit
    to a telemetry read in the first place.
    """

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["execute", "clarify", "unsupported", "conversation"]
    operations: list[Union[_MODEL_OPERATIONS]] = Field(  # noqa: UP007 - a runtime tuple of variants
        default_factory=list, max_length=len(SPECS)
    )


def planner_schema() -> dict:
    return PlannerOutput.model_json_schema()


def plan_from_model_output(raw: str | dict) -> RoutePlan:
    """Turn model output into a plan, repairing what can be repaired.

    Inapplicable arguments are dropped when the rest of the plan still holds.
    Anything else that breaks the contract - an unknown operation, a missing
    alarm code, operations on a non-execute outcome, text that is not JSON -
    becomes a clarification marked ``invalid``. Never an outage.
    """
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return RoutePlan(outcome="clarify", planner_status="invalid")
    try:
        return _route_plan(PlannerOutput.model_validate(data), "ok")
    except ValidationError:
        pass
    repaired = _drop_inapplicable(data)
    if repaired is not None:
        try:
            return _route_plan(PlannerOutput.model_validate(repaired), "repaired")
        except ValidationError:
            pass
    return RoutePlan(outcome="clarify", planner_status="invalid")


def _route_plan(output: PlannerOutput, status: str) -> RoutePlan:
    try:
        return RoutePlan(
            outcome=output.outcome,
            operations=tuple(
                OperationRequest(**item.model_dump(exclude_none=True))
                for item in output.operations
            ),
            planner_status=status,
        )
    except ValidationError:
        return RoutePlan(outcome="clarify", planner_status="invalid")


def _drop_inapplicable(data: Any) -> dict | None:
    if not isinstance(data, dict) or not isinstance(data.get("operations", []), list):
        return None
    operations = []
    for item in data.get("operations", []):
        if not isinstance(item, dict) or item.get("name") not in SPECS:
            return None
        allowed = {"name", *OPERATION_FIELDS[item["name"]]}
        operations.append({key: value for key, value in item.items() if key in allowed})
    return {"outcome": data.get("outcome"), "operations": operations}
