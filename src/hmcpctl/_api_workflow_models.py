"""Frozen workflow projections shared by execution and observation."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar

from hmcpctl._api_profiles import JobHandle
from hmcpctl.client.client_contracts import AdapterType
from hmcpctl.operations.logical.models import OperationRecord
from hmcpctl.operations.lpar.decommission import core
from hmcpctl.operations.lpar.provisioning.media import InstallRoute
from hmcpctl.operations.lpar.workflow_contract import WorkflowStep

T = TypeVar("T")


@dataclass(frozen=True)
class StorageReference:
    vios_uuid: str
    type: str
    uuid: str | None
    backing_device: str | None
    mapping_id: str | None = None
    client_uuid: str | None = None
    server_adapter: str | None = None
    target_device: str | None = None


@dataclass(frozen=True)
class HandoffAdapter:
    mac: str | None
    port_vlan_id: str | None
    slot: str | None


@dataclass(frozen=True)
class DeclaredNetwork:
    address: str | None
    routes: tuple[InstallRoute, ...] | None
    dns: tuple[str, ...] | None


@dataclass(frozen=True)
class MappingEvidence:
    vios_uuid: str
    vios_name: str | None
    type: str | None
    uuid: str | None
    mapping_id: str | None
    client_uuid: str | None
    server_adapter: str | None
    target_device: str | None
    backing_device: str | None
    missing_identity: tuple[str, ...] | None
    relationship: Literal["target", "unknown"]
    disposition: Literal["detached", "failed", "planned detach", "retained", "unproven"]
    backing_storage: Literal["retained"]
    reason: str


@dataclass(frozen=True)
class OwnedStorageItem:
    kind: Literal["virtual_disk", "installer_media"]
    vios_uuid: str | None = None
    vg_uuid: str | None = None
    disk_name: str | None = None
    media_name: str | None = None
    reason: str | None = None
    target: str | None = None
    ledger_identity: Mapping[str, object] | None = None


@dataclass(frozen=True)
class DecommissionStorage:
    deleted: tuple[OwnedStorageItem, ...]
    retained: tuple[OwnedStorageItem, ...]
    pending: tuple[OwnedStorageItem, ...]


@dataclass(frozen=True)
class LogicalResult(Generic[T]):
    record: OperationRecord | None
    result: T | None
    pending_jobs: tuple[JobHandle, ...]
    next_action: Literal["complete", "poll_jobs", "observe_boot", "boot", "operator"]


@dataclass(frozen=True)
class DecommissionAdapterRecord:
    type: AdapterType
    uuid: str


@dataclass(frozen=True)
class DecommissionBlastRadius:
    lpar_uuid: str
    lpar_name: str
    partition_id: int | None
    state: str | None
    owner: str | None
    adapters: tuple[DecommissionAdapterRecord, ...]
    storage_mappings: tuple[StorageReference, ...]
    unresolved_storage_mapping_count: int
    unavailable_storage_source_count: int
    mapping_evidence: tuple[MappingEvidence, ...] | None = None


@dataclass(frozen=True)
class DecommissionResult:
    resource_deleted: bool
    workflow_completed: bool
    lpar_uuid: str
    dry_run: bool
    steps: tuple[WorkflowStep, ...]
    warnings: tuple[str, ...]
    blast_radius: DecommissionBlastRadius
    operation: OperationRecord | None = None
    storage: DecommissionStorage | None = None


def _known(value: str | None) -> str | None:
    return None if value == "unknown" else value


def reference(row: Mapping[str, str]) -> StorageReference:
    return StorageReference(
        row["vios_uuid"],
        row["type"],
        _known(row.get("uuid")),
        _known(row.get("backing_device")),
        _known(row.get("mapping_id")),
        _known(row.get("client_uuid")),
        _known(row.get("server_adapter")),
        _known(row.get("target_device")),
    )


def _evidence(row: dict[str, Any]) -> MappingEvidence:
    missing = _known(row.get("missing_identity"))
    return MappingEvidence(
        row["vios_uuid"],
        _known(row.get("vios_name")),
        _known(row.get("type")),
        _known(row.get("uuid")),
        _known(row.get("mapping_id")),
        _known(row.get("client_uuid")),
        _known(row.get("server_adapter")),
        _known(row.get("target_device")),
        _known(row.get("backing_device")),
        None
        if not missing
        else ()
        if missing == "none"
        else tuple(missing.split(", ")),
        row["relationship"],
        row["disposition"],
        row["backing_storage"],
        row["reason"],
    )


def _items(rows: tuple[dict[str, Any], ...]) -> tuple[OwnedStorageItem, ...]:
    return tuple(
        OwnedStorageItem(
            row["kind"],
            row.get("vios_uuid"),
            row.get("vg_uuid"),
            row.get("disk_name"),
            row.get("media_name"),
            row.get("reason"),
            row.get("target"),
            row.get("ledger_identity"),
        )
        for row in rows
    )


def decommission_result(result: core.DecommissionResult) -> DecommissionResult:
    storage = result.storage
    radius = result.blast_radius
    details = radius.get("mapping_evidence")
    mappings = radius["storage_mappings"]
    if details is not None:
        mappings = tuple(row for row in details if row["relationship"] == "target")
    return DecommissionResult(
        result.resource_deleted,
        result.workflow_completed,
        result.lpar_uuid,
        result.dry_run,
        result.steps,
        result.warnings,
        DecommissionBlastRadius(
            radius["lpar_uuid"],
            radius["lpar_name"],
            radius["partition_id"],
            radius["state"],
            radius["owner"],
            tuple(DecommissionAdapterRecord(**item) for item in radius["adapters"]),
            tuple(reference(row) for row in mappings),
            radius["unresolved_storage_mapping_count"],
            radius["unavailable_storage_source_count"],
            None if details is None else tuple(_evidence(row) for row in details),
        ),
        result.operation,
        None
        if storage is None
        else DecommissionStorage(
            _items(storage["deleted"]),
            _items(storage["retained"]),
            _items(storage["pending"]),
        ),
    )
