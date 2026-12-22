"""The LPAR plan behind ``hmc_plan_lpar`` (ADR 0198).

Reads what provisioning would need, through the delegated reads ADR 0198 names,
and reports whether a request fits, which targets it would use and what it would
change. It writes nothing and reserves nothing. The contract is
``docs/workflow/specs/2026-10-02-lpar-plan-design.md``.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.volume_group_lifecycle import group_system
from hmcpctl.documents.storage import (
    _TARGET_DEVICE_ELEMENTS,
    entry_identity,
    storage_items,
)
from hmcpctl.operations.lpar.configuration import checked_partition_resource
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionRequest,
    ProvisionStorage,
    check_vlan_exists,
    validate_provision_assignments,
)
from hmcpctl.operations.lpar.provisioning.media import (
    Boot,
    LparInstall,
    check_built_name,
    check_install,
    check_mac,
)
from hmcpctl.operations.storage.iso_upload import require_allowlisted_iso_url
from hmcpctl.operations.storage.resources import (
    VolumeGroup,
    virtual_disk_names,
    volume_group,
)

from ...documents.lpar import (
    LparResources,
    PartitionType,
    reject_update_only_processor_fields,
    shared_units_over_vcpus,
    validate_partition_type,
)
from ...documents.storage import STORAGE_KINDS, StorageKind, validate_virtual_disk
from ...errors import HMCError, HMCTLSFingerprintError, HMCTransportError
from ...resource_identity import is_uuid, summary_matching
from ...ssh.affinity import MinimumAffinityPolicy, validate_minimum_affinity_policy
from ...ssh.lpar import DEFAULT_PROFILE_NAME, validate_caller_token
from ...xmlutil import leaf_text
from ..affinity.rest import ProvisionAffinityAssessment, validate_affinity_request
from ..inventory.capacity import system_capacity
from ..systems.fleet import system_entry
from .assignments import LparPcieAssignments

if TYPE_CHECKING:
    from hmcpctl.client.core import HMCClient

__all__ = [
    "BlockerCode",
    "ChangeKind",
    "IntendedChange",
    "LparPlan",
    "Placement",
    "PlanAdapters",
    "PlanAdmit",
    "PlanBlocker",
    "PlanCandidate",
    "PlanRequest",
    "PlanResource",
    "PlanStorage",
    "PlanSystem",
    "PlanTargets",
    "plan_lpar",
]


MAX_SELECTORS = 16


@dataclass(frozen=True)
class PlanAdapters:
    """The client virtual Ethernet adapter provisioning would add."""

    port_vlan_id: int = field(
        metadata={"description": "VLAN identifier, 1 to 4094, for the adapter."}
    )
    mac: str | None = field(
        default=None,
        metadata={
            "description": "Adapter MAC in lower-case colon form; prepared media only."
        },
    )


@dataclass(frozen=True)
class PlanStorage:
    """The VIOS-backed storage provisioning would map."""

    storage_name: str = field(
        metadata={"description": "Virtual-disk or physical-volume name to map."}
    )
    kind: StorageKind = field(
        default="VirtualDisk", metadata={"description": "Storage resource kind."}
    )
    vios_uuid: str | None = field(
        default=None,
        metadata={"description": "VIOS UUID to use; omit to let the plan choose."},
    )
    vg_uuid: str | None = field(
        default=None,
        metadata={"description": "Volume-group UUID to use; requires vios_uuid."},
    )
    capacity_mib: int | None = field(
        default=None,
        metadata={
            "description": "Create a new virtual disk of this size; omit to map "
            "existing storage."
        },
    )

    @classmethod
    def from_provision(cls, storage: ProvisionStorage) -> PlanStorage:
        """Build by keyword; the two classes order their fields differently."""
        return cls(
            storage_name=storage.storage_name,
            kind=storage.kind,
            vios_uuid=storage.vios_uuid,
            vg_uuid=storage.vg_uuid,
            capacity_mib=storage.capacity_mib,
        )


@dataclass(frozen=True)
class Placement:
    """Choose the system: from these selectors, or from the whole connection."""

    systems: tuple[str, ...] | None = field(
        default=None,
        metadata={
            "description": "1 to 16 system names or UUIDs; omit to enumerate up to 16."
        },
    )


@dataclass(frozen=True)
class PlanRequest:
    """Provisioning's inputs, less what only an execution has (spec, *Inputs*)."""

    name: str
    adapters: PlanAdapters
    storage: PlanStorage
    resources: LparResources
    partition_type: PartitionType = "AIX/Linux"
    system_name_or_uuid: str | None = None
    placement: Placement | None = None
    assignments: LparPcieAssignments = LparPcieAssignments()
    caller_token: str | None = None
    minimum_affinity_policy: MinimumAffinityPolicy | None = None
    affinity_assessment: ProvisionAffinityAssessment | None = None
    power_on: bool | None = None
    boot: Boot = "immediate"
    install: LparInstall | None = None
    exclusive_writer_window: bool = False


def _blank(value: str | None) -> str | None:
    # ADR 0094: a client may send an unset optional string as "".
    return None if value is None or not value.strip() else value


def _normalized(request: PlanRequest) -> PlanRequest:
    return dataclasses.replace(
        request,
        system_name_or_uuid=_blank(request.system_name_or_uuid),
        adapters=dataclasses.replace(
            request.adapters, mac=_blank(request.adapters.mac)
        ),
        storage=dataclasses.replace(
            request.storage,
            vios_uuid=_blank(request.storage.vios_uuid),
            vg_uuid=_blank(request.storage.vg_uuid),
        ),
    )


def _check_selectors(request: PlanRequest) -> None:
    if (request.system_name_or_uuid is None) == (request.placement is None):
        raise ValueError("pass exactly one of system_name_or_uuid and placement")
    systems = request.placement.systems if request.placement else None
    if systems is not None and not (
        1 <= len(systems) <= MAX_SELECTORS
        and all(isinstance(value, str) and value.strip() for value in systems)
    ):
        raise ValueError(
            f"placement.systems: pass 1 to {MAX_SELECTORS} non-empty names or "
            "UUIDs, or omit it to enumerate the connection's systems"
        )


def _check_storage(storage: PlanStorage) -> None:
    if not storage.storage_name:
        raise ValueError("storage.storage_name: must not be empty")
    if storage.kind not in STORAGE_KINDS:
        raise ValueError(f"storage.kind: must be one of {sorted(STORAGE_KINDS)}")
    for label, value in (
        ("vios_uuid", storage.vios_uuid),
        ("vg_uuid", storage.vg_uuid),
    ):
        if value is not None and not is_uuid(value):
            raise ValueError(f"storage.{label}: must be a UUID")
    if storage.vg_uuid is not None and storage.vios_uuid is None:
        raise ValueError(
            "storage.vg_uuid: requires storage.vios_uuid, because a volume group "
            "belongs to one VIOS"
        )
    if storage.capacity_mib is not None:
        _check_new_disk(storage, storage.capacity_mib)


def _check_new_disk(storage: PlanStorage, capacity_mib: int) -> None:
    if storage.kind != "VirtualDisk":
        raise ValueError(
            "storage.capacity_mib: creates a VirtualDisk; kind must be VirtualDisk"
        )
    try:
        validate_virtual_disk(storage.storage_name, capacity_mib)
    except ValueError as exc:
        raise ValueError(f"storage.capacity_mib: {exc}") from None


def _check_affinity(request: PlanRequest) -> None:
    policy = request.minimum_affinity_policy
    if policy is not None:
        validate_minimum_affinity_policy(policy)
    assessment = request.affinity_assessment
    if assessment is None:
        return
    if (
        request.system_name_or_uuid is None
        or assessment.system_name_or_uuid != request.system_name_or_uuid
        or assessment.lpar_name != request.name
    ):
        raise ValueError(
            "affinity_assessment: its system and LPAR identities must equal "
            "system_name_or_uuid and name, so it requires system_name_or_uuid"
        )
    validate_affinity_request(
        assessment, policy.min_affinity_score if policy is not None else None
    )


def _check_install(request: PlanRequest) -> None:
    install = request.install
    if install is None:
        if request.boot != "immediate":
            raise ValueError("boot: deferred applies only with install")
        return
    if request.storage.capacity_mib is None:
        raise ValueError(
            "storage.capacity_mib: install needs a new disk (ADR 0191 Decision 6)"
        )
    if request.power_on:
        raise ValueError("power_on: with install, boot governs power-on; omit power_on")
    check_install(install)
    check_built_name(request.name, install)


def provision_plan(system: str, request: ProvisionRequest, window: bool) -> PlanRequest:
    """Translate provision inputs for the pre-admission digest comparison (ADR 0313)."""
    if request.physical_io.requested:
        raise ValueError(
            "expected_plan_digest cannot cover physical_io, which hmc_plan_lpar does not plan"
        )
    storage = request.storage
    return check_request(
        PlanRequest(
            name=request.name,
            adapters=PlanAdapters(request.adapters.port_vlan_id, request.adapters.mac),
            storage=PlanStorage.from_provision(storage),
            resources=request.resources,
            partition_type=request.partition_type,
            system_name_or_uuid=system,
            assignments=request.assignments,
            caller_token=request.caller_token,
            minimum_affinity_policy=request.minimum_affinity_policy,
            affinity_assessment=request.affinity_assessment,
            power_on=None if request.install is not None else request.power_on,
            boot=request.boot,
            install=request.install,
            exclusive_writer_window=window,
        )
    )


def check_request(request: PlanRequest) -> PlanRequest:
    """Return *request* with blank selectors as ``None``; raise naming the first bad input.

    Messages never echo a key, URL or producer-result content.
    """
    reject_update_only_processor_fields(request.resources)
    request = _normalized(request)
    if not request.name:
        raise ValueError("name: must not be empty")
    _check_selectors(request)
    validate_partition_type(request.partition_type)
    if request.resources.dedicated is not True and (
        refusal := shared_units_over_vcpus(request.resources)
    ):
        raise ValueError(f"resources: {refusal}")
    if not 1 <= request.adapters.port_vlan_id <= 4094:
        raise ValueError("adapters.port_vlan_id: must be 1 to 4094")
    _check_storage(request.storage)
    if request.caller_token is not None:
        validate_caller_token(request.caller_token)
    _check_affinity(request)
    if request.boot not in ("immediate", "deferred"):
        raise ValueError("boot: must be immediate or deferred")
    _check_install(request)
    check_mac(request.adapters.mac, request.install)
    try:
        validate_provision_assignments(request.assignments)
    except ValueError:
        raise ValueError(
            f"assignments.dedicated.profile_name: must be {DEFAULT_PROFILE_NAME!r}"
        ) from None
    return request


DIGEST_FORMAT = "hmc-lpar-plan-v1"


@dataclass(frozen=True)
class PlanSystem:
    """The managed system a plan targets. ``id`` is ``<connection>/<uuid>``."""

    id: str
    uuid: str
    name: str | None


@dataclass(frozen=True)
class PlanResource:
    """A VIOS or volume group a plan targets."""

    uuid: str
    name: str | None


@dataclass(frozen=True)
class PlanTargets:
    """The resolved targets: the system, and the VIOS and volume group when known."""

    system: PlanSystem
    vios: PlanResource | None
    volume_group: PlanResource | None


def _canonical(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"plan_digest cannot encode {type(value).__name__}")


def plan_digest(request: PlanRequest, targets: PlanTargets, connection: str) -> str:
    """SHA-256 over the canonical request and resolved targets (#1225 recomputes it)."""
    system = resource_uuid_key(targets.system.uuid)
    vios = resource_uuid_key(targets.vios.uuid) if targets.vios else None
    group = (
        resource_uuid_key(targets.volume_group.uuid) if targets.volume_group else None
    )
    body = asdict(_normalized(request))
    del body["placement"]
    if request.resources.shared_processor_pool is None:
        del body["resources"]["shared_processor_pool"]
    body["system_name_or_uuid"] = system
    body["storage"]["vios_uuid"] = vios
    body["storage"]["vg_uuid"] = group
    # Fields whose meaning depends on another are hashed as what they mean, so two
    # requests that plan the same provisioning share one digest.
    if request.install is None:
        body["power_on"] = request.power_on is not False
        body["exclusive_writer_window"] = False
    else:
        body["power_on"] = None
    if body["affinity_assessment"] is not None:
        body["affinity_assessment"]["system_name_or_uuid"] = system
    document = {
        "format": DIGEST_FORMAT,
        "connection": connection,
        "request": body,
        "targets": {"system": system, "vios": vios, "volume_group": group},
    }
    text = json.dumps(
        document,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=_canonical,
    )
    return hashlib.sha256(text.encode()).hexdigest()


SYSTEMS_TOOL = "hmc_list_systems"
PARTITIONS_TOOL = "hmc_list_lpars"
CAPACITY_TOOL = "hmc_capacity_report"
NETWORKS_TOOL = "hmc_list_virtual_networks"
VIOS_TOOL = "hmc_list_vios"
VOLUME_GROUPS_TOOL = "hmc_list_volume_groups"
STORAGE_DETAIL_TOOL = "hmc_get_vios_storage_detail"
PLAN_TOOLS = (
    SYSTEMS_TOOL,
    PARTITIONS_TOOL,
    CAPACITY_TOOL,
    NETWORKS_TOOL,
    VIOS_TOOL,
    VOLUME_GROUPS_TOOL,
    STORAGE_DETAIL_TOOL,
)
"""ADR 0198's row: the tools whose data planning reads."""

CANDIDATES_LIMIT = 16
MAX_BLOCKERS = 16
MAX_AMBIGUOUS_PAIRS = 5
_MAX_DETAIL = 500

PlanAdmit = Callable[[str, str | None, str | None], str | None]
"""Asks whether a delegated tool may run, as ``(tool, system, vios)``.

``system`` is the caller's selector text when the caller named the system and the
UUID when placement enumerated it; ``vios`` is a VIOS UUID; both are ``None`` for a
console tool. Returns ``None`` when admitted, otherwise the denial text.
"""

BlockerCode = Literal[
    "denied",
    "unavailable",
    "system_not_operating",
    "insufficient_memory",
    "insufficient_processors",
    "name_exists",
    "vlan_missing",
    "vios_not_running",
    "storage_unplaceable",
    "ambiguous",
    "storage_mapped",
    "exclusive_writer_window_required",
    "url_not_allowlisted",
    "build_entry_unconfigured",
    "no_candidate",
]
ChangeKind = Literal[
    "create_partition",
    "stamp_ownership",
    "set_minimum_affinity_policy",
    "add_network_adapter",
    "add_vscsi_adapter",
    "create_virtual_disk",
    "map_storage",
    "assign_pcie",
    "write_profile",
    "apply_profile",
    "power_on",
    "assess_affinity",
    "bind_media",
    "upload_media",
    "mount_media",
    "set_boot_order",
]


@dataclass(frozen=True)
class PlanBlocker:
    """Why a candidate or the request cannot be provisioned as asked."""

    code: BlockerCode
    check: str
    target: str | None
    tool: str | None
    detail: str


@dataclass(frozen=True)
class PlanCandidate:
    """One evaluated system; ``targets`` is ``None`` when its selector did not resolve."""

    targets: PlanTargets | None
    selector: str | None
    free_memory_mib: int | None
    free_proc_units: float | None
    blockers: list[PlanBlocker]
    blockers_truncated: bool


@dataclass(frozen=True)
class IntendedChange:
    """One change provisioning would make on the selected targets."""

    order: int
    kind: ChangeKind
    target: str
    detail: str


@dataclass(frozen=True)
class LparPlan:
    """What provisioning this request would need, use and change. Nothing is reserved.

    ``plan_digest`` is set only when a candidate is selected and the request has no
    blocker of its own.
    """

    connection: str
    plan_digest: str | None
    selected: PlanTargets | None
    blockers: list[PlanBlocker]
    candidates: list[PlanCandidate]
    candidates_limit: int
    candidates_truncated: bool
    intended_changes: list[IntendedChange]
    unverified: list[str]


def required_tools(request: PlanRequest) -> tuple[str, ...]:
    """The row tools *request* needs: no enumeration, no storage detail for a new disk."""
    enumerates = request.placement is not None and request.placement.systems is None
    return tuple(
        tool
        for tool in PLAN_TOOLS
        if (tool != SYSTEMS_TOOL or enumerates)
        and (tool != STORAGE_DETAIL_TOOL or request.storage.capacity_mib is None)
    )


def _blocker(
    code: BlockerCode,
    check: str,
    detail: str,
    *,
    target: str | None = None,
    tool: str | None = None,
) -> PlanBlocker:
    return PlanBlocker(code, check, target, tool, detail[:_MAX_DETAIL])


def _text(value: object) -> str | None:
    text = leaf_text(value)
    return text if isinstance(text, str) else None


def mapped_storage_name(row: object, kind: StorageKind) -> str | None:
    """The exact name for this backing kind, or None for unrelated mappings."""
    if not isinstance(row, Mapping):
        raise HMCError("Unreadable storage mapping")
    storage = row.get("Storage")
    server = row.get("ServerAdapter")
    backing = server.get("BackingDeviceName") if isinstance(server, Mapping) else None
    target = row.get("TargetDevice")
    empty = (
        not target
        or isinstance(target, Mapping)
        and set(target) == {"VirtualOpticalTargetDevice"}
    )
    if storage in (None, "") and not backing and isinstance(server, Mapping) and empty:
        return None
    if not isinstance(storage, Mapping) or len(storage) != 1:
        raise HMCError("Missing or ambiguous mapping storage")
    actual, device = next(iter(storage.items()))
    field = {
        "VirtualDisk": "DiskName",
        "PhysicalVolume": "VolumeName",
        "VirtualOpticalMedia": "MediaName",
        "LogicalUnit": "UnitName",
    }.get(actual)
    if field is None or not isinstance(device, Mapping):
        raise HMCError("Unidentified mapping storage")
    expected = _TARGET_DEVICE_ELEMENTS.get(
        actual, "SharedStoragePoolLogicalUnitVirtualTargetDevice"
    )
    if "TargetDevice" in row and (
        not isinstance(target, Mapping) or set(target) != {expected}
    ):
        raise HMCError("Mapping target differs from backing kind")
    name = _text(device.get(field))
    if not name or backing is not None and _text(backing) != name:
        raise HMCError("Missing or contradictory storage name")
    return name if actual == kind else None


@dataclass(frozen=True)
class _Candidate:
    selector: str | None
    uuid: str
    entry: dict[str, Any]


@dataclass(frozen=True)
class _Pair:
    vios: PlanResource
    group: PlanResource | None


def _ambiguous(pairs: list[_Pair]) -> PlanBlocker:
    shown = ", ".join(
        f"{pair.vios.uuid}/{pair.group.uuid if pair.group else '-'}"
        for pair in pairs[:MAX_AMBIGUOUS_PAIRS]
    )
    more = len(pairs) - MAX_AMBIGUOUS_PAIRS
    text = (
        f"{len(pairs)} VIOS/volume-group pairs qualify; name one with "
        f"storage.vios_uuid and storage.vg_uuid: {shown}"
        + (f", and {more} more" if more > 0 else "")
    )
    return _blocker("ambiguous", "storage", text)


class _Stalled(Exception):
    """The HMC stopped answering; later reads are not attempted."""


_FAILED = object()


@dataclass
class _Evaluator:
    """Runs the spec's checks on one candidate at a time, sharing the capacity grant."""

    hmc: HMCClient
    admit: PlanAdmit
    request: PlanRequest
    connection: str
    enumerated: bool
    stalled: str | None = None
    capacity_asked: bool = False
    capacity_denial: str | None = None

    def _admitted(
        self,
        tool: str,
        system: str | None,
        vios: str | None,
        blockers: list[PlanBlocker],
        check: str,
    ) -> bool:
        denial = self.admit(tool, system, vios)
        if denial is not None:
            target = vios or system
            blockers.append(_blocker("denied", check, denial, target=target, tool=tool))
        return denial is None

    async def _read(
        self,
        tool: str,
        target: str,
        blockers: list[PlanBlocker],
        check: str,
        call: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Await *call*; an HMC failure becomes an ``unavailable`` blocker."""
        try:
            return await call()
        except HMCTransportError as exc:
            self.stalled = f"the HMC stopped answering: {exc}"
            blockers.append(
                _blocker("unavailable", check, self.stalled, target=target, tool=tool)
            )
            raise _Stalled from exc
        except HMCTLSFingerprintError:
            raise
        except HMCError as exc:
            text = f"{tool} failed for {target}: {exc}"
            blockers.append(
                _blocker("unavailable", check, text, target=target, tool=tool)
            )
            return _FAILED

    def _capacity(
        self, candidate: _Candidate, blockers: list[PlanBlocker]
    ) -> tuple[int | None, float | None]:
        if not self.capacity_asked:
            self.capacity_denial = self.admit(CAPACITY_TOOL, None, None)
            self.capacity_asked = True
        if self.capacity_denial is not None:
            blockers.append(
                _blocker("denied", "capacity", self.capacity_denial, tool=CAPACITY_TOOL)
            )
            return None, None
        try:
            figures = system_capacity(candidate.entry)
        except ValueError as exc:
            blockers.append(
                _blocker(
                    "unavailable",
                    "capacity",
                    str(exc),
                    target=candidate.uuid,
                    tool=CAPACITY_TOOL,
                )
            )
            return None, None
        resources = self.request.resources
        if (
            resources.desired_memory is not None
            and resources.desired_memory > figures.free_memory_mib
        ):
            text = (
                f"desired_memory {resources.desired_memory} MiB exceeds "
                f"{figures.free_memory_mib} MiB free"
            )
            blockers.append(_blocker("insufficient_memory", "capacity", text))
        if (
            resources.desired_procs is not None
            and resources.desired_procs > figures.free_proc_units
        ):
            text = (
                f"desired_procs {resources.desired_procs} exceeds "
                f"{figures.free_proc_units} free processor units"
            )
            blockers.append(_blocker("insufficient_processors", "capacity", text))
        return figures.free_memory_mib, figures.free_proc_units

    async def _check_name_available(
        self, candidate: _Candidate, blockers: list[PlanBlocker]
    ) -> None:
        if self.enumerated and not self._admitted(
            PARTITIONS_TOOL, candidate.uuid, None, blockers, "name"
        ):
            return
        entries = await self._read(
            PARTITIONS_TOOL,
            candidate.uuid,
            blockers,
            "name",
            lambda: self.hmc.list_logical_partitions(candidate.uuid),
        )
        if entries is _FAILED:
            return
        names = {
            _text((entry.get("Resource") or {}).get("PartitionName"))
            for entry in entries
        }
        if self.request.name in names:
            text = f"a partition named {self.request.name!r} exists on this system"
            blockers.append(
                _blocker("name_exists", "name", text, target=candidate.uuid)
            )

    async def _check_vlan_exists(
        self, candidate: _Candidate, spelling: str, blockers: list[PlanBlocker]
    ) -> None:
        if not self._admitted(NETWORKS_TOOL, spelling, None, blockers, "vlan"):
            return

        async def missing() -> str | None:
            try:
                await check_vlan_exists(
                    self.hmc, candidate.uuid, self.request.adapters.port_vlan_id
                )
            except ValueError as exc:
                return str(exc)
            return None

        found = await self._read(
            NETWORKS_TOOL, candidate.uuid, blockers, "vlan", missing
        )
        if isinstance(found, str):
            blockers.append(
                _blocker("vlan_missing", "vlan", found, target=candidate.uuid)
            )

    async def _vioses(
        self, candidate: _Candidate, spelling: str, blockers: list[PlanBlocker]
    ) -> list[PlanResource] | None:
        """The candidate VIOSes: the named one, or every running one."""
        if not self._admitted(VIOS_TOOL, spelling, None, blockers, "storage"):
            return None
        entries = await self._read(
            VIOS_TOOL,
            candidate.uuid,
            blockers,
            "storage",
            lambda: self.hmc.list_vios(candidate.uuid),
        )
        if entries is _FAILED:
            return None
        named = self.request.storage.vios_uuid
        running = []
        seen: set[str] = set()
        try:
            for entry in entries:
                uuid = entry.get("UUID")
                key = resource_uuid_key(uuid)
                resource = checked_partition_resource(
                    entry, "VirtualIOServer", uuid, candidate.uuid
                )
                if key in seen:
                    raise ValueError("Duplicate VIOS identity")
                seen.add(key)
                if named is not None and key != resource_uuid_key(named):
                    continue
                if _text(resource.get("PartitionState")) == "running":
                    running.append(
                        PlanResource(uuid, _text(resource.get("PartitionName")))
                    )
        except ValueError:
            blockers.append(
                _blocker(
                    "unavailable",
                    "storage",
                    "Cannot verify VIOS identities",
                    target=candidate.uuid,
                    tool=VIOS_TOOL,
                )
            )
            return None
        if not running:
            text = (
                f"VIOS {named} is not running on this system"
                if named is not None
                else "no VIOS on this system is running"
            )
            blockers.append(
                _blocker("vios_not_running", "storage", text, target=candidate.uuid)
            )
            return None
        return running

    async def _groups(
        self,
        vios: PlanResource,
        spelling: str,
        blockers: list[PlanBlocker],
        system_uuid: str,
    ) -> list[tuple[VolumeGroup, set[str]]] | None:
        if not self._admitted(
            VOLUME_GROUPS_TOOL, spelling, vios.uuid, blockers, "storage"
        ):
            return None
        entries = await self._read(
            VOLUME_GROUPS_TOOL,
            vios.uuid,
            blockers,
            "storage",
            lambda: self.hmc.list_volume_groups(vios.uuid),
        )
        if entries is _FAILED:
            return None
        try:
            group_system(entries, system_uuid)
            identities = {entry_identity(row, "VolumeGroup") for row in entries}
            if len(identities) != len(entries):
                raise HMCError("Duplicate volume group identity")
            return [
                (volume_group(entry), virtual_disk_names(entry)) for entry in entries
            ]
        except HMCError as exc:
            text = f"{VOLUME_GROUPS_TOOL} returned an unreadable group: {exc}"
            blockers.append(
                _blocker(
                    "unavailable",
                    "storage",
                    text,
                    target=vios.uuid,
                    tool=VOLUME_GROUPS_TOOL,
                )
            )
            return None

    def _qualifying(
        self,
        vios: PlanResource,
        groups: list[tuple[VolumeGroup, set[str]]],
        reasons: list[str],
    ) -> list[_Pair]:
        storage = self.request.storage
        label = vios.name or vios.uuid
        considered = [
            (group, names)
            for group, names in groups
            if storage.vg_uuid is None
            or resource_uuid_key(group.uuid) == resource_uuid_key(storage.vg_uuid)
        ]
        if storage.capacity_mib is None:
            pairs = [
                _Pair(vios, PlanResource(group.uuid, group.name))
                for group, names in considered
                if storage.storage_name in names
            ]
            if not pairs:
                reasons.append(
                    f"{label}: no volume group holds {storage.storage_name!r}"
                )
            return pairs
        if any(storage.storage_name in names for _, names in groups):
            reasons.append(
                f"{label}: a virtual disk named {storage.storage_name!r} exists"
            )
            return []
        pairs = []
        for group, _ in considered:
            free = group.free_space_gib
            if free is None or group.free_space_diagnostic is not None:
                reasons.append(f"{label}/{group.name}: FreeSpace is unreadable")
            elif free * 1024 < storage.capacity_mib:
                reasons.append(f"{label}/{group.name}: {free} GiB free")
            else:
                pairs.append(_Pair(vios, PlanResource(group.uuid, group.name)))
        return pairs

    async def _pairs(
        self,
        vioses: list[PlanResource],
        spelling: str,
        blockers: list[PlanBlocker],
        system_uuid: str,
    ) -> tuple[list[_Pair], list[str]] | None:
        """Every qualifying pair and the reasons others did not; ``None`` if one VIOS
        went unread, since an unread VIOS could make the choice ambiguous."""
        pairs: list[_Pair] = []
        reasons: list[str] = []
        complete = True
        for vios in vioses:
            groups = await self._groups(vios, spelling, blockers, system_uuid)
            if groups is None:
                complete = False
                continue
            pairs.extend(self._qualifying(vios, groups, reasons))
        return (pairs, reasons) if complete else None

    async def _resolve_storage_placement(
        self, candidate: _Candidate, spelling: str, blockers: list[PlanBlocker]
    ) -> _Pair | None:
        """Resolve exactly one (VIOS, volume group) pair, or add the blocker."""
        vioses = await self._vioses(candidate, spelling, blockers)
        if vioses is None:
            return None
        storage = self.request.storage
        if storage.kind == "PhysicalVolume":
            if storage.vios_uuid is None:
                text = "existing PhysicalVolume storage needs storage.vios_uuid"
                blockers.append(_blocker("storage_unplaceable", "storage", text))
                return None
            return _Pair(vioses[0], None)
        found = await self._pairs(vioses, spelling, blockers, candidate.uuid)
        if found is None:
            return None
        pairs, reasons = found
        if not pairs:
            text = "; ".join(reasons) or "no volume group qualifies"
            blockers.append(_blocker("storage_unplaceable", "storage", text))
            return None
        if len(pairs) > 1:
            blockers.append(_ambiguous(pairs))
            return None
        return pairs[0]

    async def _check_storage_unmapped(
        self, pair: _Pair, spelling: str, blockers: list[PlanBlocker], system_uuid: str
    ) -> None:
        vios = pair.vios.uuid
        if not self._admitted(STORAGE_DETAIL_TOOL, spelling, vios, blockers, "mapping"):
            return
        detail = await self._read(
            STORAGE_DETAIL_TOOL,
            vios,
            blockers,
            "mapping",
            lambda: self.hmc.get_vios_storage_detail(vios),
        )
        if detail is _FAILED:
            return
        try:
            resource = checked_partition_resource(
                detail, "VirtualIOServer", vios, system_uuid
            )
            if (
                pair.vios.name is not None
                and "PartitionName" in resource
                and _text(resource["PartitionName"]) != pair.vios.name
            ):
                raise HMCError("VIOS name changed")
            collection = resource.get("VirtualSCSIMappings")
            if collection is None:
                raise HMCError("Missing storage mappings")
            storage = self.request.storage
            mapped = any(
                mapped_storage_name(row, storage.kind) == storage.storage_name
                for row in storage_items(collection, "VirtualSCSIMapping")
            )
        except (HMCError, ValueError):
            blockers.append(
                _blocker(
                    "unavailable",
                    "mapping",
                    "Cannot verify VIOS storage identity",
                    target=vios,
                    tool=STORAGE_DETAIL_TOOL,
                )
            )
            return
        if mapped:
            text = f"{storage.storage_name!r} is already mapped on VIOS {vios}"
            blockers.append(_blocker("storage_mapped", "mapping", text, target=vios))

    async def evaluate(self, candidate: _Candidate) -> PlanCandidate:
        resource = candidate.entry.get("Resource") or {}
        system = PlanSystem(
            f"{self.connection}/{candidate.uuid}",
            candidate.uuid,
            _text(resource.get("SystemName")),
        )
        blockers: list[PlanBlocker] = []
        free: tuple[int | None, float | None] = (None, None)
        pair: _Pair | None = None
        state = _text(resource.get("State"))
        if self.stalled is not None:
            blockers.append(
                _blocker("unavailable", "system", self.stalled, target=system.uuid)
            )
        elif state != "operating":
            text = f"system state is {state!r}, not 'operating'"
            blockers.append(
                _blocker("system_not_operating", "system", text, target=system.uuid)
            )
        else:
            free = self._capacity(candidate, blockers)
            pair = await self._checks(candidate, blockers)
        targets = PlanTargets(
            system, pair.vios if pair else None, pair.group if pair else None
        )
        return PlanCandidate(
            targets=targets,
            selector=candidate.selector,
            free_memory_mib=free[0],
            free_proc_units=free[1],
            blockers=blockers[:MAX_BLOCKERS],
            blockers_truncated=len(blockers) > MAX_BLOCKERS,
        )

    async def _checks(
        self, candidate: _Candidate, blockers: list[PlanBlocker]
    ) -> _Pair | None:
        spelling = candidate.selector or candidate.uuid
        try:
            await self._check_name_available(candidate, blockers)
            await self._check_vlan_exists(candidate, spelling, blockers)
            pair = await self._resolve_storage_placement(candidate, spelling, blockers)
            if pair is not None and self.request.storage.capacity_mib is None:
                await self._check_storage_unmapped(
                    pair, spelling, blockers, candidate.uuid
                )
        except _Stalled:
            return None
        return pair


def _unresolved(selector: str, blocker: PlanBlocker) -> PlanCandidate:
    return PlanCandidate(None, selector, None, None, [blocker], False)


async def _candidate(
    hmc: HMCClient, selector: str | None, summary: dict[str, Any]
) -> _Candidate:
    uuid = summary["UUID"]
    key = resource_uuid_key(uuid)
    entry = await system_entry(hmc, summary)
    resource = entry.get("Resource")
    if (
        not isinstance(resource, dict)
        or resource_uuid_key(entry.get("UUID")) != key
        or entry_identity(entry, "ManagedSystem") != key
        or "SystemUUID" in resource
        and resource_uuid_key(leaf_text(resource["SystemUUID"])) != key
        or summary.get("SystemName") is not None
        and _text(resource.get("SystemName")) != summary["SystemName"]
    ):
        raise HMCError("Managed system detail conflicts with its summary")
    return _Candidate(selector, uuid, entry)


async def _resolve(
    hmc: HMCClient, admit: PlanAdmit, selectors: Sequence[str]
) -> tuple[list[_Candidate], list[PlanCandidate], str | None]:
    """Admit each distinct selector and resolve aliases from the same summary feed."""
    candidates: list[_Candidate] = []
    seen: set[str] = set()
    unresolved: list[PlanCandidate] = []
    summaries = None
    stalled: str | None = None
    for selector in dict.fromkeys(selectors):
        denial = admit(PARTITIONS_TOOL, selector, None)
        if denial is not None:
            blocker = _blocker(
                "denied", "system", denial, target=selector, tool=PARTITIONS_TOOL
            )
            unresolved.append(_unresolved(selector, blocker))
            continue
        try:
            if stalled is not None:
                raise HMCError(stalled)
            if summaries is None:
                summaries = await hmc.list_system_summaries()
            summary = summary_matching(summaries, selector)
            if summary is None:
                raise ValueError(f"no managed system matches {selector!r}")
            key = resource_uuid_key(summary.get("UUID"))
            if key not in seen:
                seen.add(key)
                candidates.append(await _candidate(hmc, selector, summary))
        except HMCTLSFingerprintError:
            raise
        except (HMCError, ValueError) as exc:
            if isinstance(exc, HMCTransportError):
                stalled = f"the HMC stopped answering: {exc}"
            text = f"managed system {selector!r} is unavailable: {exc}"
            blocker = _blocker(
                "unavailable", "system", text, target=selector, tool=PARTITIONS_TOOL
            )
            unresolved.append(_unresolved(selector, blocker))
    return candidates, unresolved, stalled


async def _enumerate(
    hmc: HMCClient, admit: PlanAdmit
) -> tuple[list[_Candidate], PlanBlocker | None, bool]:
    denial = admit(SYSTEMS_TOOL, None, None)
    if denial is not None:
        return [], _blocker("denied", "system", denial, tool=SYSTEMS_TOOL), False
    # quick/All, then each kept candidate's entry: the ManagedSystem feed times
    # out while a system has no connection (#1501).
    try:
        rows = await hmc.list_system_summaries()
        summaries = {
            resource_uuid_key(row["UUID"])
            for row in rows
            if isinstance(row, dict) and row.get("UUID")
        }
        candidates = []
        for key in sorted(summaries)[:CANDIDATES_LIMIT]:
            summary = summary_matching(rows, key)
            if summary is None:
                raise HMCError("Managed system summary is unavailable")
            candidates.append(await _candidate(hmc, None, summary))
    except HMCTLSFingerprintError:
        raise
    except (HMCError, ValueError) as exc:
        text = f"managed systems are unavailable: {exc}"
        return [], _blocker("unavailable", "system", text, tool=SYSTEMS_TOOL), False
    return candidates, None, len(summaries) > CANDIDATES_LIMIT


def _request_blockers(hmc: HMCClient, request: PlanRequest) -> list[PlanBlocker]:
    blockers: list[PlanBlocker] = []
    install = request.install
    if install is not None and not request.exclusive_writer_window:
        blockers.append(
            _blocker(
                "exclusive_writer_window_required",
                "writer_window",
                "install shares VIOS state; pass exclusive_writer_window=true once no "
                "other writer changes these VIOSes",
            )
        )
    if install is not None and install.media.url is not None:
        try:
            require_allowlisted_iso_url(
                install.media.url, hmc.config.iso_url_allowlist_entries
            )
        except (ValueError, HMCError):
            blockers.append(
                _blocker(
                    "url_not_allowlisted",
                    "prepared_url",
                    "the prepared media URL's host is not in HMC_ISO_URL_ALLOWLIST",
                )
            )
    if (
        install is not None
        and install.media.mode == "built"
        and (
            hmc.config.iso_build_command is None
            or not hmc.config.iso_url_allowlist_entries
        )
    ):
        blockers.append(
            _blocker(
                "build_entry_unconfigured",
                "build_entry",
                "built media needs HMC_ISO_BUILD_ENTRY, HMC_ISO_BUILD_ARGUMENTS and a "
                "non-empty HMC_ISO_URL_ALLOWLIST on the server (ADR 0324)",
            )
        )
    return blockers


def _assignment_counts(assignments: LparPcieAssignments) -> dict[str, int]:
    return {
        item.name: len(getattr(assignments, item.name))
        for item in dataclasses.fields(assignments)
    }


def _intended_changes(
    request: PlanRequest, targets: PlanTargets
) -> list[IntendedChange]:
    system = targets.system.id
    vios = targets.vios.uuid if targets.vios else system
    group = targets.volume_group.uuid if targets.volume_group else vios
    storage = request.storage
    steps: list[tuple[ChangeKind, str, str]] = [
        ("create_partition", system, f"create {request.name!r}"),
        ("stamp_ownership", system, "stamp hmcpctl ownership in the description"),
    ]
    if request.minimum_affinity_policy is not None:
        steps.append(
            ("set_minimum_affinity_policy", system, "set the minimum-affinity policy")
        )
    steps.append(
        (
            "add_network_adapter",
            system,
            f"add a client adapter on VLAN {request.adapters.port_vlan_id}",
        )
    )
    steps.append(("add_vscsi_adapter", vios, "add a client/server vSCSI adapter pair"))
    if storage.capacity_mib is not None:
        steps.append(
            (
                "create_virtual_disk",
                group,
                f"create {storage.storage_name!r}, {storage.capacity_mib} MiB",
            )
        )
    steps.append(("map_storage", vios, f"map {storage.kind} {storage.storage_name!r}"))
    counts = _assignment_counts(request.assignments)
    dedicated = counts.pop("dedicated")
    if any(counts.values()):
        detail = ", ".join(f"{count} {name}" for name, count in counts.items() if count)
        steps.append(("assign_pcie", system, f"apply {detail}, in order"))
    if request.install is not None:
        # Mounted before the save, so the saved profile keeps the media (ADR 0319).
        steps.extend(
            [
                ("bind_media", vios, _bind_detail(request.install)),
                ("upload_media", vios, "upload the installer media"),
                ("mount_media", vios, "mount the installer media"),
            ]
        )
    steps.append(
        ("write_profile", system, "write and read back the partition profile (#637)")
    )
    if dedicated:
        steps.append(
            ("assign_pcie", system, f"apply {dedicated} dedicated to the saved profile")
        )
    if request.install is not None:
        steps.extend(
            [
                ("set_boot_order", system, "boot installer media first"),
                ("power_on", system, _power_detail(request.boot)),
            ]
        )
    elif request.power_on is not False:
        steps.append(("power_on", system, "power on the partition"))
    else:
        # ADR 0331: so the saved profile is also the last-activated one.
        steps.append(
            ("apply_profile", system, "apply the saved profile without activation")
        )
    if request.affinity_assessment is not None:
        steps.append(("assess_affinity", system, "assess affinity after activation"))
    return [
        IntendedChange(order, kind, target, detail)
        for order, (kind, target, detail) in enumerate(steps, start=1)
    ]


def _bind_detail(install: LparInstall) -> str:
    if install.media.mode == "built":
        return "run the configured build entry, then bind its result"
    return "bind prepared media"


def _power_detail(boot: Boot) -> str:
    if boot == "deferred":
        return "boot: deferred stops before this step; continuation boot runs it"
    return "power on to the installer, then poll reference codes"


_UNVERIFIED_INSTALL = (
    (
        "the native envelope: POWER9 or POWER10, HMC V10R3 M1060 or V11R2, and the "
        "VIOS level (ADR 0194)"
    ),
    "the media binding and producer result (#1227), and the built-media build entry",
    "that the VIOS copy matches the upload",
    "that the guest can reach the installer source",
    (
        "that the installer runs: boot_started means only that partition firmware passed "
        "control to the boot image (ADR 0328)"
    ),
)


def _unverified(request: PlanRequest) -> list[str]:
    resources = request.resources
    statements = [
        "capacity is observed, not reserved, and may change before provisioning",
        (
            "that no partition on a non-candidate system of the connection has the "
            "name; provision refuses a name used on any system"
        ),
    ]
    if resources.desired_memory is None or resources.desired_procs is None:
        statements.append(
            "the HMC's default for an omitted desired memory or processor figure"
        )
    if request.storage.kind == "PhysicalVolume":
        statements.append("the physical volume's existence")
    if any(_assignment_counts(request.assignments).values()):
        statements.append(
            "PCIe, SR-IOV and vNIC prevalidation, which provision runs over SSH"
        )
    if request.minimum_affinity_policy is not None:
        statements.append(
            "the system's support for the minimum-affinity policy, which provision "
            "checks over SSH"
        )
    if request.install is not None:
        statements.extend(_UNVERIFIED_INSTALL)
    return statements


def _rank(candidate: PlanCandidate) -> tuple[Any, ...]:
    """``find_placement``'s key, tightest fit first, unknown capacity last."""
    targets = candidate.targets
    return (
        candidate.free_memory_mib is None,
        candidate.free_memory_mib or 0,
        candidate.free_proc_units or 0.0,
        (targets.system.name if targets else None) or "",
        targets.system.uuid if targets else "",
    )


async def plan_lpar(
    hmc: HMCClient, *, connection: str, admit: PlanAdmit, request: PlanRequest
) -> LparPlan:
    """Plan *request* on one connection without writing or reserving anything."""
    request = check_request(request)
    blockers = _request_blockers(hmc, request)
    truncated = False
    stalled: str | None = None
    unresolved: list[PlanCandidate] = []
    placement = request.placement
    if placement is not None and placement.systems is None:
        found, refused, truncated = await _enumerate(hmc, admit)
        if refused is not None:
            blockers.insert(0, refused)
    else:
        selectors = (
            placement.systems
            if placement is not None and placement.systems is not None
            else (request.system_name_or_uuid or "",)
        )
        found, unresolved, stalled = await _resolve(hmc, admit, selectors)
    evaluator = _Evaluator(
        hmc,
        admit,
        request,
        connection,
        enumerated=placement is not None and placement.systems is None,
        stalled=stalled,
    )
    evaluated = [await evaluator.evaluate(candidate) for candidate in found]
    candidates = sorted(evaluated, key=_rank) + unresolved
    chosen = next((c for c in candidates if c.targets and not c.blockers), None)
    selected = chosen.targets if chosen else None
    if selected is None:
        blockers.append(
            _blocker("no_candidate", "placement", "no evaluated system is unblocked")
        )
    digest = (
        plan_digest(request, selected, connection)
        if selected is not None and not blockers
        else None
    )
    return LparPlan(
        connection=connection,
        plan_digest=digest,
        selected=selected,
        blockers=blockers,
        candidates=candidates,
        candidates_limit=CANDIDATES_LIMIT,
        candidates_truncated=truncated,
        intended_changes=_intended_changes(request, selected) if selected else [],
        unverified=_unverified(request),
    )
