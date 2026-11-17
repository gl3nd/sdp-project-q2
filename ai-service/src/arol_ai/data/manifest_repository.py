from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from arol_ai.config import Settings, get_settings
from arol_ai.connectors.business import (
    BusinessConnector,
    BusinessConnectorError,
    build_business_connector,
)
from arol_ai.connectors.telemetry import TelemetryConnector, build_telemetry_connector
from arol_ai.domain.models import (
    Machine,
    MachineContext,
    Manual,
    ManualReference,
    TelemetrySnapshot,
)
from arol_ai.rag.ingestion import _manuals_dir, load_manifest
from arol_ai.rag.models import ManualManifestEntry


class ManifestMachineRepository:
    """Machine context repository backed by real manual metadata and optional services."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        telemetry_connector: TelemetryConnector | None = None,
        business_connector: BusinessConnector | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.manuals_dir = _manuals_dir(self.settings)
        self.telemetry = telemetry_connector or build_telemetry_connector(self.settings)
        self.business = business_connector or build_business_connector(self.settings)

    def get_machine_context(
        self,
        machine_id: str,
        *,
        require_business: bool = False,
        include_business: bool = True,
        include_telemetry: bool = True,
        business_resources: set[str] | None = None,
        parallel: bool = False,
        include_telemetry_history: int = 0,
    ) -> MachineContext:
        entry = self._find_entry(machine_id)

        if entry is None:
            return MachineContext(
                machine=None,
                manual=None,
                telemetry=None,
                contract=None,
            )

        requested = (
            {"entitlement", "orders", "service_history", "quotes"}
            if business_resources is None else business_resources
        )
        loaders = {}
        if include_telemetry:
            loaders["telemetry"] = lambda: self.telemetry.latest_snapshot(machine_id)
        if include_telemetry_history:
            loaders["telemetry_history"] = lambda: getattr(
                self.telemetry, "history", lambda *_: None
            )(machine_id, include_telemetry_history)
            # Optional feeds: a connector without them reports none, and due
            # status stays unknown for want of them.
            loaders["operating_hours"] = lambda: getattr(
                self.telemetry, "operating_hours", lambda _: None
            )(machine_id)
            loaders["task_completions"] = lambda: getattr(
                self.business, "task_completions", lambda _: []
            )(machine_id)
        if include_business:
            if "entitlement" in requested:
                loaders["entitlement"] = lambda: self.business.service_contract(machine_id)
            if "orders" in requested:
                loaders["orders"] = lambda: getattr(self.business, "orders", lambda _: [])(machine_id)
            if "service_history" in requested:
                loaders["service_history"] = lambda: getattr(
                    self.business, "service_history", lambda _: []
                )(machine_id)
            if "quotes" in requested and entry.company_id:
                loaders["quotes"] = lambda: getattr(
                    self.business, "quotes", lambda _: []
                )(entry.company_id)

        if parallel and len(loaders) > 1:
            with ThreadPoolExecutor(max_workers=len(loaders)) as pool:
                futures = {
                    key: pool.submit(copy_context().run, self._read, key, load)
                    for key, load in loaders.items()
                }
                results = {key: future.result() for key, future in futures.items()}
        else:
            results = {key: self._read(key, load) for key, load in loaders.items()}

        data = {key: value for key, (value, error) in results.items() if error is None}
        business_errors = {
            key: error for key, (_, error) in results.items() if error is not None
        }
        if require_business and business_errors:
            raise BusinessConnectorError("A required business resource is unavailable.")
        telemetry = data.get("telemetry")
        return MachineContext(
            machine=self._machine(
                machine_id=machine_id,
                entry=entry,
                telemetry=telemetry,
            ),
            manual=self._manual(entry),
            telemetry=telemetry,
            contract=data.get("entitlement"),
            orders=data.get("orders", []),
            service_history=data.get("service_history", []),
            quotes=data.get("quotes", []),
            telemetry_history=data.get("telemetry_history"),
            operating_hours=data.get("operating_hours"),
            task_completions=data.get("task_completions") or [],
            business_error="Some business data is temporarily unavailable." if business_errors else None,
            business_errors=business_errors,
        )

    @staticmethod
    def _read(resource, load):
        try:
            return load(), None
        except BusinessConnectorError:
            label = {
                "entitlement": "Service entitlement",
                "orders": "Order",
                "service_history": "Service history",
                "quotes": "Quotation",
            }[resource]
            return None, f"{label} data is temporarily unavailable."

    def list_machine_ids(self) -> list[str]:
        return sorted(entry.machine_id for entry in load_manifest(self.manuals_dir))

    def _find_entry(self, machine_id: str) -> ManualManifestEntry | None:
        return next(
            (entry for entry in load_manifest(self.manuals_dir) if entry.machine_id == machine_id),
            None,
        )

    def _related_entries(self, machine_id: str) -> list[ManualManifestEntry]:
        return [
            entry
            for entry in load_manifest(self.manuals_dir)
            if machine_id in entry.related_machine_ids
        ]

    def _manual(self, entry: ManualManifestEntry | None) -> Manual | None:
        if entry is None:
            return None

        related_entries = self._related_entries(entry.machine_id)

        return Manual(
            machine_id=entry.machine_id,
            title=entry.title,
            version=entry.version,
            language=entry.language,
            url=entry.source_uri,
            printed_page_offset=entry.printed_page_offset,
            related_manuals=[
                ManualReference(
                    machine_id=related.machine_id,
                    title=related.title,
                    version=related.version,
                    language=related.language,
                    url=related.source_uri,
                )
                for related in _dedupe_entries(related_entries)
            ],
        )

    @staticmethod
    def _machine(
        *,
        machine_id: str,
        entry: ManualManifestEntry | None,
        telemetry: TelemetrySnapshot | None,
    ) -> Machine:
        return Machine(
            id=machine_id,
            company_id=entry.company_id if entry else None,
            serial_number=entry.serial_number if entry else "Unavailable",
            model=entry.machine_model if entry else "Unavailable",
            plant=entry.plant if entry else "Unavailable",
            # A machine with no reading is offline as far as the console is
            # concerned; the manifest carries no status of its own.
            status=telemetry.health if telemetry else "offline",
            last_telemetry_at=telemetry.timestamp if telemetry else None,
        )


def _dedupe_entries(entries: list[ManualManifestEntry]) -> list[ManualManifestEntry]:
    deduped: list[ManualManifestEntry] = []
    seen: set[str] = set()
    for entry in entries:
        if entry.machine_id in seen:
            continue
        seen.add(entry.machine_id)
        deduped.append(entry)

    return deduped
