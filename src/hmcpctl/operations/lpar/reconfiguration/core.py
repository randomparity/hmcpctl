"""``hmc_reconfigure_lpar``'s planner, operation body and classifiers (ADRs 0314, 0322, 0325).

The planner turns one partition read and one profile read into a JSON plan that names
every change and where it lands (``live``, ``profile``, ``pending_activation``) before
anything is written. The body records that plan as an effect, then replays the writes
it names: the default profile, the partition's current configuration, the rename, disk
detaches and adds, client network adapter adds and removals; after verification a disk add
or any network change force-saves the default profile.
Messages name partitions and profiles by UUID and never echo a caller's selector
(``engine`` module note).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from decimal import Decimal
from typing import Any, Literal, NotRequired, TypedDict, TypeVar, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator

from hmcpctl._resource_uuid import ResourceUUID, is_uuid, resource_uuid_key
from hmcpctl.client.volume_group_lifecycle import group_system
from hmcpctl.documents.storage import entry_identity
from hmcpctl.errors import (
    HMCError,
    HMCTLSFingerprintError,
    HMCValidationError,
    LparUpdateError,
)
from hmcpctl.operations.lpar.configuration import checked_partition_resource
from hmcpctl.operations.lpar.memory.bounds import require_memory_within_selected_system
from hmcpctl.operations.lpar.profiles import persist as profile_persist
from hmcpctl.operations.lpar.profiles.core import (
    PartitionProfileRecord,
    read_partition_profile,
    update_partition_profile,
)
from hmcpctl.operations.lpar.provisioning.core import (
    PROFILE_JOB_MINIMUM,
)
from hmcpctl.operations.lpar.workflow_contract import DISK_LEDGER

from ....client.client_factory import open_client
from ....client.core import HMCClient
from ....documents.lpar import LparResources, partition_updates
from ....documents.partition_profile import ProfilePatch
from ....documents.storage import validate_virtual_disk
from ....resource_identity import resolve_system_uuid, resolve_vios_uuid
from ....xmlutil import console_version, escape_xml, leaf_text
from ...logical import engine, store
from ...logical.engine import (
    BodyResult,
    Classification,
    EffectNotApplied,
    OperationContext,
    OperationFailed,
)
from ...logical.models import EffectRecord
from ...storage.resources import (
    _mapping_href,
    storage_mapping,
    virtual_disk_names,
    volume_group,
)
from ...systems.fleet import read_system_entry
from ..ownership import resolve_and_authorize_lpar_mutation
from ..plan import mapped_storage_name
from ..profiles import write as profile_write
from . import network
from .media import (
    BOOT_KEY,
    BOOT_KIND,
    MEDIA_KEY,
    MEDIA_KIND,
    BootPlan,
    InstallerMedia,
    MediaPlan,
    MissingProvisionEvidence,
    boot_classifier,
    boot_write,
    mapping_client_key,
    media_classifier,
    media_write,
    observed,
    plan_boot,
    plan_media,
    recorded_media,
    require_detachable,
    resume_media_write,
    target_key,
)

__all__ = ["DiskAdd", "DiskDetach", "DiskPatch", "ReconfigurePatch"]

Resource = Literal["memory", "processors"]
ResourceTriple = tuple[int, int, int]
UnitsTriple = tuple[float, float, float]
_T = TypeVar("_T")


class ProfileView(TypedDict):
    dedicated: bool
    memory: ResourceTriple
    processors: ResourceTriple
    units: UnitsTriple | None


class ProcessorLimits(TypedDict, total=False):
    count_limit: float
    floor: float


class PartitionView(ProfileView, ProcessorLimits):
    name: str
    state: str
    rmc: str
    sync: str
    default_profile: str
    last_profile: str


class CurrentResourceWrite(TypedDict, total=False):
    min_memory: int
    desired_memory: int
    max_memory: int
    min_procs: int
    desired_procs: int
    max_procs: int
    min_vcpus: int
    desired_vcpus: int
    max_vcpus: int


class PlanBasis(TypedDict):
    name: str
    state: str
    rmc: str
    sync: str
    memory: list[int]
    processors: list[int]


class PlannedChanges(TypedDict):
    basis: PlanBasis
    profile_patch: dict[str, int]
    profile_before: dict[str, int]
    current: CurrentResourceWrite | None
    rename: dict[str, str] | None
    changes: list[dict[str, Any]]
    activation: str | None


class DiskAddPlan(TypedDict):
    vios_uuid: str
    vg_uuid: str
    name: str
    capacity_mib: int


class DiskDetachPlan(TypedDict):
    vios_uuid: str
    name: str
    mapping_id: str


class DiskPlan(TypedDict):
    add: list[DiskAddPlan]
    detach: list[DiskDetachPlan]


class ReconfigurationPlan(PlannedChanges):
    """The recorded plan; later legs may be absent in records from older releases."""

    system_uuid: str
    lpar_uuid: str
    profile_uuid: str | None
    profile_name: str | None
    profile_etag: str | None
    boot: NotRequired[BootPlan | None]
    media: NotRequired[MediaPlan | None]
    disks: NotRequired[DiskPlan | None]
    networks: NotRequired[network.NetworkPlan | None]
    save: NotRequired[str | None]


# ADR 0314 Decision 6: the specialists whose authority each patch field uses.
DELEGATED: Mapping[str, tuple[str, ...]] = {
    "name": ("hmc_modify_lpar", "hmc_rename_lpar"),
    "memory_mib": ("hmc_dlpar_mem", "hmc_update_partition_profile"),
    "processors": ("hmc_dlpar_proc", "hmc_update_partition_profile"),
    "boot": ("hmc_set_lpar_boot_order",),
    "installer_media": ("hmc_unmount_optical_media",),
}
# ADR 0322 Decision 6: the specialists a disk add or detach uses, authorized per VIOS.
DISK_ADD_TOOLS = (
    "hmc_create_virtual_disk",
    "hmc_map_storage_to_lpar",
    "hmc_save_current_partition_profile",
)
DISK_DETACH_TOOLS = ("hmc_detach_storage_mapping",)
# Persisted contract (ADR 0195 Consequences): never change while an operation can be open.
PLAN_KEY, PLAN_KIND = "plan", "lpar.reconfigure_plan"
PROFILE_KEY = "profile"
CURRENT_KEY, CURRENT_KIND = "current", "lpar.current_config"
RENAME_KEY, RENAME_KIND = "rename", "lpar.rename"
UNMAP_KIND, DISK_KIND, MAP_KIND = (
    "vios.storage_unmap",
    "vios.virtual_disk",
    "vios.storage_map",
)
SAVE_KEY = "profile_save"
MAX_DISKS = 4
SETTLE_SECONDS = 120
POLL_SECONDS = 5
_NOT_ACTIVATED = "not activated"
_SYNC_OFF = frozenset({"disabled", "suspended"})
_RESOURCES: tuple[Resource, Resource] = ("memory", "processors")
_FIELD = {"memory": "memory_mib", "processors": "processors"}
_LEVELS = ("min", "desired", "max")
Write = Callable[[], Awaitable[Mapping[str, Any]]]


class DiskAdd(BaseModel):
    """A virtual disk to create in a volume group and map to the partition."""

    model_config = ConfigDict(extra="forbid")
    vios_uuid: ResourceUUID = Field(description="UUID of the VIOS.")
    vg_uuid: ResourceUUID = Field(description="UUID of the volume group on that VIOS.")
    name: StrictStr = Field(
        min_length=1,
        description="New virtual disk name; a name the VIOS already has is refused, "
        "so no disk is ever resized.",
    )
    capacity_mib: StrictInt = Field(
        description="Size in MiB, a positive multiple of 1024."
    )

    @model_validator(mode="after")
    def _creatable(self) -> DiskAdd:
        if not self.name.strip():
            raise ValueError("disks.add name must not be blank")
        validate_virtual_disk(self.name, self.capacity_mib)
        return self


class DiskDetach(BaseModel):
    """A virtual disk whose one mapping to the partition is removed; the disk stays."""

    model_config = ConfigDict(extra="forbid")
    vios_uuid: ResourceUUID = Field(description="UUID of the VIOS.")
    name: StrictStr = Field(min_length=1, description="The mapped virtual disk's name.")


class DiskPatch(BaseModel):
    """Disks to add and to detach (ADR 0322 Decision 1)."""

    model_config = ConfigDict(extra="forbid")
    add: list[DiskAdd] = Field(
        default_factory=list,
        max_length=MAX_DISKS,
        description="Up to 4 disks to create, map, own and save into the default profile.",
    )
    detach: list[DiskDetach] = Field(
        default_factory=list,
        max_length=MAX_DISKS,
        description="Up to 4 disks whose one mapping to this partition is removed; "
        "the disks stay.",
    )

    @model_validator(mode="after")
    def _distinct(self) -> DiskPatch:
        if not self.add and not self.detach:
            raise ValueError("disks needs at least one add or detach")
        pairs = [
            (resource_uuid_key(d.vios_uuid), d.name) for d in (*self.add, *self.detach)
        ]
        if len(set(pairs)) != len(pairs):
            raise ValueError("disks names the same VIOS and disk name twice")
        return self


class ReconfigurePatch(BaseModel):
    """What to change; an omitted field is never read into a write (ADR 0314 Decision 1)."""

    model_config = ConfigDict(extra="forbid")
    # Bounded for the recorded plan; reconfigure_body still checks its encoded size.
    name: StrictStr | None = Field(
        default=None,
        max_length=256,
        description="New partition name; profile names never change.",
    )
    processors: StrictInt | None = Field(
        default=None,
        gt=0,
        description="Desired dedicated processors, or desired virtual processors in "
        "shared mode; processing units and the processor mode never change.",
    )
    memory_mib: StrictInt | None = Field(
        default=None, gt=0, description="Desired memory in MiB."
    )
    disks: DiskPatch | None = Field(
        default=None,
        description="Virtual disks to add (created, mapped, owned and saved into the "
        "default profile) and to detach (the mapping only).",
    )
    boot: Literal["root_disk"] | None = Field(
        default=None,
        description="Set the pending boot order to the root disk provision created; "
        "it applies at the next activation (ADR 0321).",
    )
    installer_media: Literal["detach"] | None = Field(
        default=None,
        description="Remove the mapping of the installer media provision mounted; the "
        "medium stays in the repository (ADR 0321).",
    )
    networks: network.NetworkPatch | None = Field(
        default=None,
        description="Client network adapters to add by VLAN and to remove by MAC; both "
        "are saved into the default profile (ADR 0325).",
    )

    @model_validator(mode="after")
    def _not_empty(self) -> ReconfigurePatch:
        fields = [getattr(self, field) for field in DELEGATED]
        if all(value is None for value in [*fields, self.disks, self.networks]):
            raise ValueError(
                "patch needs at least one of name, processors, memory_mib, boot, "
                "installer_media, disks, networks"
            )
        if self.name is not None and not self.name.strip():
            raise ValueError("patch.name must not be blank")
        saves = (self.disks is not None and self.disks.add) or self.networks is not None
        if saves and (self.boot or self.installer_media):
            # The installer legs skip the plan's state basis (ADR 0321 Decision 4), and
            # the save after them needs it, so the two are separate requests.
            raise ValueError(
                "disks.add and networks cannot share a patch with boot or "
                "installer_media; split the patch"
            )
        return self

    @property
    def writes_profile(self) -> bool:
        return self.processors is not None or self.memory_mib is not None

    @property
    def needs_window(self) -> bool:
        """A profile or VIOS write: the caller must assert the writer window."""
        return (
            self.writes_profile
            or self.installer_media is not None
            or self.disks is not None
            or self.networks is not None
        )


def delegated_tools(patch: ReconfigurePatch) -> tuple[str, ...]:
    """The specialists *patch* can use, in a stable order, each once."""
    names = [field for field in DELEGATED if getattr(patch, field) is not None]
    tools = [tool for field in names for tool in DELEGATED[field]]
    if patch.disks is not None:
        tools += DISK_ADD_TOOLS if patch.disks.add else ()
        tools += DISK_DETACH_TOOLS if patch.disks.detach else ()
    if patch.networks is not None:
        tools += network.ADD_TOOLS if patch.networks.add else ()
        tools += network.REMOVE_TOOLS if patch.networks.remove else ()
    return tuple(dict.fromkeys(tools))


def disk_vios_uuids(patch: ReconfigurePatch, tool: str) -> tuple[str, ...]:
    """The VIOSes disk specialist *tool* writes for *patch*; empty for any other tool."""
    if patch.disks is None:
        return ()
    items = (
        patch.disks.add
        if tool in DISK_ADD_TOOLS
        else patch.disks.detach
        if tool in DISK_DETACH_TOOLS
        else []
    )
    return tuple(dict.fromkeys(resource_uuid_key(item.vios_uuid) for item in items))


# ---------------------------------------------------------------------------
# Reading the partition and its profile
# ---------------------------------------------------------------------------


def _text(container: Mapping[str, Any], *path: str) -> str:
    value: Any = container
    for key in path:
        value = value.get(key) if isinstance(value, Mapping) else None
    value = leaf_text(value)
    return value.strip() if isinstance(value, str) else ""


def _number(container: Mapping[str, Any], *path: str) -> int:
    text = _text(container, *path)
    try:
        return int(text)
    except ValueError:
        raise ValueError(f"{path[-1]} is unavailable or not a whole number") from None


def _units(container: Mapping[str, Any], *path: str) -> float:
    try:
        return float(_text(container, *path))
    except ValueError:
        raise ValueError(f"{path[-1]} is unavailable or malformed") from None


def _dedicated(text: str) -> bool:
    if text not in {"true", "false"}:
        raise ValueError("the processor mode is unavailable or malformed")
    return text == "true"


def _triple(values: Iterable[_T]) -> tuple[_T, _T, _T]:
    """The minimum, desired/current and maximum values of one resource."""
    low, value, high = values
    return low, value, high


def partition_view(entry: Mapping[str, Any] | None) -> PartitionView:
    """The values the plan rests on: current ones if activated, pending ones if not."""
    resource = (entry or {}).get("Resource")
    if not isinstance(resource, Mapping):
        raise TypeError("the partition read carried no resource")
    state = _text(resource, "PartitionState").lower()
    active = state != _NOT_ACTIVATED
    memory = resource.get("PartitionMemoryConfiguration") or {}
    cpu = resource.get("PartitionProcessorConfiguration") or {}
    prefix = "Current" if active else ""
    dedicated = _dedicated(_text(cpu, f"{prefix}HasDedicatedProcessors").lower())
    if active:
        names = ("CurrentMinimumMemory", "CurrentMemory", "CurrentMaximumMemory")
        container = (
            "CurrentDedicatedProcessorConfiguration"
            if dedicated
            else "CurrentSharedProcessorConfiguration"
        )
        procs = (
            (
                "CurrentMinimumProcessors",
                "CurrentProcessors",
                "CurrentMaximumProcessors",
            )
            if dedicated
            else (
                "CurrentMinimumVirtualProcessors",
                "AllocatedVirtualProcessors",
                "CurrentMaximumVirtualProcessors",
            )
        )
        units = (
            "CurrentMinimumProcessingUnits",
            "CurrentProcessingUnits",
            "CurrentMaximumProcessingUnits",
        )
    else:
        names = ("MinimumMemory", "DesiredMemory", "MaximumMemory")
        container = (
            "DedicatedProcessorConfiguration"
            if dedicated
            else "SharedProcessorConfiguration"
        )
        word = "Processors" if dedicated else "VirtualProcessors"
        procs = tuple(f"{w}{word}" for w in ("Minimum", "Desired", "Maximum"))
        units = tuple(f"{w}ProcessingUnits" for w in ("Minimum", "Desired", "Maximum"))
    return {
        "name": _text(resource, "PartitionName"),
        "state": state,
        "rmc": _text(resource, "ResourceMonitoringControlState").lower(),
        "sync": _text(resource, "CurrentProfileSync").lower(),
        "default_profile": _text(resource, "DefaultProfileName"),
        "last_profile": _text(resource, "LastActivatedProfile"),
        "dedicated": dedicated,
        "memory": _triple(_number(memory, n) for n in names),
        "processors": _triple(_number(cpu, container, n) for n in procs),
        "units": None
        if dedicated
        else _triple(_units(cpu, container, n) for n in units),
    }


def profile_view(fields: Mapping[str, Any]) -> ProfileView:
    """The saved minimum, desired and maximum values of a profile read."""
    attrs = ("ProcessorAttributes",)
    dedicated = _dedicated(_text(fields, *attrs, "HasDedicatedProcessors").lower())
    container = (
        "DedicatedProcessorConfiguration"
        if dedicated
        else "SharedProcessorConfiguration"
    )
    word = "Processors" if dedicated else "VirtualProcessors"
    levels = ("Minimum", "Desired", "Maximum")
    return {
        "dedicated": dedicated,
        "memory": _triple(
            _number(fields, "ProfileMemory", f"{w}Memory") for w in levels
        ),
        "processors": _triple(
            _number(fields, *attrs, container, f"{w}{word}") for w in levels
        ),
        "units": None
        if dedicated
        else _triple(
            _units(fields, *attrs, container, f"{w}ProcessingUnits") for w in levels
        ),
    }


# ---------------------------------------------------------------------------
# Planning (ADR 0314 Decision 3)
# ---------------------------------------------------------------------------


def _widen(triple: ResourceTriple, value: int) -> ResourceTriple:
    return min(triple[0], value), value, max(triple[2], value)


def _check_units(
    units: UnitsTriple | None, vcpus: ResourceTriple, where: str, floor: float
) -> None:
    """Refuse shared units outside ``floor x VPs <= units <= VPs`` at any level."""
    if units is None:
        return
    least = Decimal(str(floor))
    for unit, count in zip(units, vcpus, strict=True):
        if not least * count <= Decimal(str(unit)) <= count:
            raise OperationFailed(
                f"the {where} processing units would leave the managed system's "
                "units-per-virtual-processor bounds at minimum, desired or maximum; "
                "change the units first"
            )


def _classify(
    resource: Resource,
    value: int,
    view: PartitionView,
    widened: bool,
    allow_disruption: bool,
) -> tuple[str, str | None]:
    if widened:
        return "pending_activation", "outside the profile's minimum or maximum"
    if view["state"] == _NOT_ACTIVATED:
        return "profile", None
    low, current, high = view[resource]
    reason = None
    if view["state"] != "running":
        reason = f"the partition is {view['state']!r}"
    elif view["rmc"] != "active":
        reason = "RMC is not active"
    elif not low <= value <= high:
        reason = "outside the running partition's minimum or maximum"
    elif value < current and not allow_disruption:
        reason = "a live removal needs allow_disruption=true"
    return ("pending_activation", reason) if reason else ("live", None)


def _suffix(resource: Resource, view: PartitionView) -> str:
    """The ``LparResources`` field suffix that writes *resource* in the partition's mode."""
    if resource == "memory":
        return "memory"
    return "procs" if view["dedicated"] else "vcpus"


def _profile_patch(
    resource: Resource, saved: ResourceTriple, new_saved: ResourceTriple
) -> tuple[dict[str, int], dict[str, int]]:
    """The profile fields to write for one resource, and their earlier values."""
    if new_saved == saved:
        return {}, {}
    kept = [
        (level, old, new)
        for level, old, new in zip(_LEVELS, saved, new_saved, strict=True)
        if old != new or level == "desired"
    ]
    patch = {f"{level}_{resource}": new for level, _, new in kept}
    before = {f"{level}_{resource}": old for level, old, _ in kept}
    return patch, before


def _current_write(
    resource: Resource, value: int, view: PartitionView, applied: str
) -> dict[str, int]:
    """The current-configuration fields to write for one resource, if any."""
    current = view[resource]
    suffix = _suffix(resource, view)
    if view["state"] == _NOT_ACTIVATED:
        pending = _widen(current, value)
        if resource == "processors":
            _check_units(view["units"], pending, "partition's", view.get("floor", 0))
        return {
            f"{level}_{suffix}": new
            for level, old, new in zip(_LEVELS, current, pending, strict=True)
            if old != new
        }
    if applied == "live" and value != current[1]:
        if resource == "processors":
            triple = (current[0], value, current[2])
            _check_units(view["units"], triple, "partition's", view.get("floor", 0))
        return {f"desired_{suffix}": value}
    return {}


def _resource_plan(
    resource: Resource,
    value: int,
    view: PartitionView,
    profile: ProfileView,
    allow_disruption: bool,
) -> tuple[dict[str, Any], dict[str, int], dict[str, int], dict[str, int]]:
    """One resource's change, profile patch, profile before-values and current write."""
    saved, current = profile[resource], view[resource]
    new_saved = _widen(saved, value)
    widened = new_saved != (saved[0], value, saved[2])
    if view["state"] == _NOT_ACTIVATED:
        pending = _widen(current, value)
        widened = widened or (pending[0], pending[2]) != (current[0], current[2])
    applied, reason = _classify(resource, value, view, widened, allow_disruption)
    patch, before = _profile_patch(resource, saved, new_saved)
    write = _current_write(resource, value, view, applied)
    if resource == "processors":
        limit = view.get("count_limit")
        if limit is not None and value > limit:
            raise OperationFailed(
                "processors exceeds the managed system's per-partition processor limit"
            )
        _check_units(profile["units"], new_saved, "profile's", view.get("floor", 0))
    change = {
        "field": _FIELD[resource],
        "before": {"profile": saved[1], "current": current[1]},
        "after": value,
        "applied": applied,
        "reason": reason,
    }
    return change, patch, before, write


def plan_changes(
    patch: ReconfigurePatch,
    view: PartitionView,
    profile: ProfileView | None,
    allow_disruption: bool,
    boot_write: bool = False,
) -> PlannedChanges:
    """Every change *patch* makes and where it lands, computed before any write.

    *boot_write* says a boot-string write is planned; it is a partition write, so the
    sync refusal counts it with the rename (ADR 0321 Decision 3).
    """
    if not view["state"]:
        raise OperationFailed("the partition state is unavailable; nothing was written")
    changes: list[dict[str, Any]] = []
    profile_patch: dict[str, int] = {}
    profile_before: dict[str, int] = {}
    current_write: dict[str, int] = {}
    for resource in _RESOURCES:
        value = getattr(patch, _FIELD[resource])
        if value is None:
            continue
        if profile is None:
            raise HMCValidationError(
                "Planning a resource change requires the partition profile"
            )
        if value == profile[resource][1] == view[resource][1] and (
            profile[resource][0] <= value <= profile[resource][2]
        ):
            continue
        change, saved, before, write = _resource_plan(
            resource, value, view, profile, allow_disruption
        )
        changes.append(change)
        profile_patch |= saved
        profile_before |= before
        current_write |= write
    rename = None
    if patch.name is not None and patch.name != view["name"]:
        rename = {"before": view["name"], "after": patch.name}
        changes.append(
            {
                "field": "name",
                "before": {"current": view["name"]},
                "after": patch.name,
                "applied": "live",
                "reason": None,
            }
        )
    pending = any(c["applied"] == "pending_activation" for c in changes)
    live_writes = (
        bool(rename)
        or boot_write
        or (bool(current_write) and view["state"] != _NOT_ACTIVATED)
    )
    if (
        view["state"] != _NOT_ACTIVATED
        and view["sync"] not in _SYNC_OFF
        and pending
        and live_writes
    ):
        raise OperationFailed(
            "profile sync is not disabled or suspended, so a live change or rename "
            "would copy the current configuration over the pending profile values. "
            "Set it with hmc_sync_lpar_profile mode=suspend, or split the patch"
        )
    return {
        "basis": basis(view),
        "profile_patch": profile_patch,
        "profile_before": profile_before,
        "current": cast(CurrentResourceWrite, current_write) or None,
        "rename": rename,
        "changes": changes,
        "activation": None,
    }


def basis(view: PartitionView) -> PlanBasis:
    """The persisted JSON basis, retaining resource arrays for earlier recorded plans."""
    return {
        "name": view["name"],
        "state": view["state"],
        "rmc": view["rmc"],
        "sync": view["sync"],
        "memory": list(view["memory"]),
        "processors": list(view["processors"]),
    }


def require_persistable(
    view: PartitionView, profile: ProfileView, changes: list[dict[str, Any]]
) -> None:
    """Refuse a force-save that would discard pending profile values (ADR 0322 Decision 4).

    The save copies the current configuration over the whole default profile, so a
    planned ``pending_activation`` change, or a desired value the profile already holds
    apart from the partition's, would be lost.
    """
    if any(change["applied"] == "pending_activation" for change in changes):
        raise OperationFailed(
            "a change that saves the current configuration over the default profile "
            "would discard this patch's pending_activation change; split the patch"
        )
    for resource in ("memory", "processors", "units"):
        saved, current = profile[resource], view[resource]
        if saved is not None and current is not None and saved[1] != current[1]:
            raise OperationFailed(
                f"the default profile's desired {resource} differs from the partition's; "
                "a change that saves the current configuration over it would discard "
                "the profile's value. Activate the profile first, or change the value"
            )


def _mapping_group_key(path: str, vios_uuid: str) -> str:
    parent, marker, group = path.rpartition("/VolumeGroup/")
    if not marker:
        raise HMCError("Incomplete virtual disk group link")
    if parent not in ("", "/rest/api/uom"):
        root, marker, server = parent.rpartition("/VirtualIOServer/")
        if (
            not marker
            or root not in ("", "/rest/api/uom")
            or resource_uuid_key(server) != resource_uuid_key(vios_uuid)
        ):
            raise HMCError("The virtual disk mapping names another VIOS")
    return resource_uuid_key(group)


def _check_mapping_links(
    disk: dict[str, Any], name: str, vios_uuid: str, vg_uuid: str | None
) -> None:
    """Detach has no planned group, but any supplied parent claims must still agree."""
    groups = {resource_uuid_key(vg_uuid)} if vg_uuid is not None else set()
    href = _mapping_href(disk)
    if "href" in disk or "href" in disk.get("@attrs", {}):
        path = urlsplit(href).path.rstrip("/")
        parent, marker, linked = path.rpartition("/VirtualDisk/")
        if not marker or linked != name:
            raise HMCError("Unreadable or conflicting virtual disk link")
        if parent not in ("", "/rest/api/uom"):
            groups.add(_mapping_group_key(parent, vios_uuid))
    if "VolumeGroup" in disk:
        node = disk["VolumeGroup"]
        if not isinstance(node, dict):
            raise HMCError("Unreadable virtual disk group link")
        path = urlsplit(_mapping_href(node)).path.rstrip("/")
        groups.add(_mapping_group_key(path, vios_uuid))
    if len(groups) > 1:
        raise HMCError("The virtual disk mapping names conflicting volume groups")


def _check_mapping_devices(resource: dict[str, Any], name: str) -> None:
    """Only child elements identify devices. Retain attributes on the devices themselves."""
    devices = resource.copy()
    for field in ("Storage", "TargetDevice"):
        container = resource.get(field)
        if isinstance(container, Mapping) and "@attrs" in container:
            devices[field] = {k: v for k, v in container.items() if k != "@attrs"}
    mapped_storage_name(devices, "VirtualDisk")
    # Shared pool units have no backing name in the public storage projection.
    unit = (devices.get("Storage") or {}).get("LogicalUnit")
    if unit and leaf_text(unit.get("UnitName")) == name:
        raise HMCError("A logical unit shares the planned disk name")


def _mapping_ids(
    entries: list[dict[str, Any]],
    name: str,
    lpar_uuid: str,
    *,
    vios_uuid: str,
    mapping_id: str | None = None,
    vg_uuid: str | None = None,
) -> list[str]:
    """Inspect the whole VIOS before trusting the presence or absence of a mapping."""
    wanted = resource_uuid_key(lpar_uuid)
    seen: set[str] = set()
    foreign = False
    ids = []
    for entry in entries:
        found = storage_mapping(entry)
        resource = entry.get("Resource", entry)
        _check_mapping_devices(resource, name)
        if found.id:
            if found.id in seen:
                raise HMCError("Duplicate storage mapping ID on the VIOS")
            seen.add(found.id)
        if found.backing_name != name:
            if mapping_id and found.id == mapping_id:
                raise HMCError("The recorded mapping now identifies another backing")
            continue
        if found.backing_kind != "VirtualDisk" or not found.id:
            raise HMCError("Cannot identify a unique virtual disk mapping")
        _check_mapping_links(
            resource["Storage"]["VirtualDisk"], name, vios_uuid, vg_uuid
        )
        client = mapping_client_key(resource)
        if client != wanted:
            foreign = True
            continue
        ids.append(found.id)
    if foreign and (ids or mapping_id is not None or vg_uuid is not None):
        raise HMCError("The virtual disk mapping belongs to a different client")
    if len(ids) > 1:
        raise HMCError("The virtual disk mapping is ambiguous or has changed")
    return ids


async def _require_disk_vios(hmc: HMCClient, vios_uuid: str, system_uuid: str) -> None:
    try:
        key = resource_uuid_key(vios_uuid)
        observed = await resolve_vios_uuid(
            hmc, vios_uuid, system_name_or_uuid=system_uuid
        )
        if resource_uuid_key(observed) != key:
            raise ValueError("VIOS resolution changed")
    except (HMCError, ValueError, LookupError) as exc:
        raise OperationFailed(
            f"VIOS {vios_uuid} is not on managed system {system_uuid}, or could not "
            f"be read ({type(exc).__name__})"
        ) from exc


async def _disk_plan(
    hmc: HMCClient,
    disks: DiskPatch,
    view: PartitionView,
    system_uuid: str,
    lpar_uuid: str,
    *,
    allow_disruption: bool,
) -> DiskPlan:
    """The disk writes *disks* needs, checked against live VIOS state (ADR 0322)."""
    active = view["state"] != _NOT_ACTIVATED
    if disks.add and active and (view["state"], view["rmc"]) != ("running", "active"):
        raise OperationFailed(
            f"LPAR {lpar_uuid} is {view['state']!r} with RMC {view['rmc']!r}; a disk add "
            "to an activated partition needs it running with RMC active"
        )
    if disks.detach and active and not allow_disruption:
        raise OperationFailed(
            f"a disk detach from activated LPAR {lpar_uuid} removes a disk the guest may "
            "be using; pass allow_disruption=true"
        )
    vioses: dict[str, str] = {}
    for disk in (*disks.add, *disks.detach):
        vioses.setdefault(resource_uuid_key(disk.vios_uuid), disk.vios_uuid)
    for vios_uuid in vioses.values():
        await _require_disk_vios(hmc, vios_uuid, system_uuid)
    claimed: dict[str, int] = {}
    try:
        adds = [
            await _planned_add(hmc, item, index, claimed, system_uuid)
            for index, item in enumerate(disks.add)
        ]
        detaches = [
            await _planned_detach(hmc, item, index, lpar_uuid)
            for index, item in enumerate(disks.detach)
        ]
    except OperationFailed:
        raise
    except (HMCError, ValueError, TypeError) as exc:
        raise OperationFailed(
            f"the VIOS storage a disk change names could not be read "
            f"({type(exc).__name__})"
        ) from exc
    if adds:
        await _require_profile_jobs(hmc)
    return {"add": adds, "detach": detaches}


def _matching_groups(
    groups: list[dict[str, Any]], system_uuid: str, key: str
) -> list[dict[str, Any]]:
    group_system(groups, system_uuid)
    return [
        g
        for g in groups
        if entry_identity(g, "VolumeGroup") == key
        and resource_uuid_key(g.get("UUID")) == key
    ]


async def _planned_add(
    hmc: HMCClient, item: DiskAdd, index: int, claimed: dict[str, int], system_uuid: str
) -> DiskAddPlan:
    """One add, checked; *claimed* sums the MiB earlier adds take from each group."""
    vios_uuid, vg_uuid = item.vios_uuid, item.vg_uuid
    key = resource_uuid_key(vg_uuid)
    groups = await hmc.list_volume_groups(vios_uuid)
    group = _matching_groups(groups, system_uuid, key)
    if len(group) != 1:
        raise OperationFailed(
            f"disks.add[{index}]: volume group {vg_uuid} is not on VIOS {vios_uuid}"
        )
    claimed[key] = claimed.get(key, 0) + item.capacity_mib
    free = volume_group(group[0]).free_space_gib
    if free is not None and free * 1024 < claimed[key]:
        raise OperationFailed(
            f"disks.add[{index}]: volume group {vg_uuid} has {free} GiB free, less than "
            "the patch's adds to it need"
        )
    if any(item.name in virtual_disk_names(group) for group in groups):
        raise OperationFailed(
            f"disks.add[{index}]: VIOS {vios_uuid} already has a virtual disk of that "
            "name; reconfigure never resizes a disk"
        )
    return {
        "vios_uuid": vios_uuid,
        "vg_uuid": vg_uuid,
        "name": item.name,
        "capacity_mib": item.capacity_mib,
    }


async def _planned_detach(
    hmc: HMCClient, item: DiskDetach, index: int, lpar_uuid: str
) -> DiskDetachPlan:
    vios_uuid = item.vios_uuid
    ids = _mapping_ids(
        await hmc.list_storage_mappings(vios_uuid),
        item.name,
        lpar_uuid,
        vios_uuid=vios_uuid,
    )
    if len(ids) != 1:
        raise OperationFailed(
            f"disks.detach[{index}]: VIOS {vios_uuid} has {len(ids)} identifiable "
            f"mappings of that virtual disk to LPAR {lpar_uuid}; exactly one is needed"
        )
    return {"vios_uuid": vios_uuid, "name": item.name, "mapping_id": ids[0]}


async def _require_profile_jobs(hmc: HMCClient) -> None:
    """A disk add's force-save needs #637's profile jobs (ADR 0313 Decision 10)."""
    console = await hmc.get_console_info()
    resource = console.get("Resource", {}) if isinstance(console, dict) else {}
    version = console_version(resource)
    if version is None or version < PROFILE_JOB_MINIMUM:
        raise OperationFailed(
            "a change that saves the partition's profile uses a profile job, which needs "
            "HMC 10.3.1060 or later; this console's level is "
            f"{'unreadable' if version is None else '.'.join(map(str, version))}"
        )


def _disk_changes(disks: DiskPlan, active: bool) -> list[dict[str, Any]]:
    applied = "live" if active else "profile"
    changes = [
        {
            "field": "disks.add",
            "before": None,
            "after": {
                **add,
                "vios_uuid": resource_uuid_key(add["vios_uuid"]),
                "vg_uuid": resource_uuid_key(add["vg_uuid"]),
            },
            "applied": applied,
            "reason": None,
        }
        for add in disks["add"]
    ]
    changes += [
        {
            "field": "disks.detach",
            "before": {
                "vios_uuid": resource_uuid_key(item["vios_uuid"]),
                "name": item["name"],
            },
            "after": None,
            "applied": applied,
            "reason": None,
        }
        for item in disks["detach"]
    ]
    return changes


# ---------------------------------------------------------------------------
# The operation body
# ---------------------------------------------------------------------------


async def _resolve(hmc: HMCClient, system: str, lpar: str) -> tuple[str, str]:
    """Resolve and authorize the target (ADR 0011); refusals carry no selector."""
    try:
        system_uuid = await resolve_system_uuid(hmc, system)
        system_key = resource_uuid_key(system_uuid)
        if is_uuid(system) and resource_uuid_key(system) != system_key:
            raise ValueError("Resolved another system")
        lpar_uuid = await resolve_and_authorize_lpar_mutation(
            hmc, lpar, ownership_override=False, system_name_or_uuid=system_uuid
        )
        partition_key = resource_uuid_key(lpar_uuid)
        if is_uuid(lpar) and resource_uuid_key(lpar) != partition_key:
            raise ValueError("Resolved another partition")
    except (HMCError, ValueError, LookupError, PermissionError) as exc:
        raise OperationFailed(
            "the partition could not be resolved on its managed system, or the ADR 0011 "
            f"ownership check refused it ({type(exc).__name__}); see "
            "hmc_list_lpar_ownership"
        ) from exc
    return system_uuid, lpar_uuid


async def _read_view(hmc: HMCClient, system_uuid: str, lpar_uuid: str) -> PartitionView:
    try:
        entry = await hmc.get_logical_partition(lpar_uuid)
        checked_partition_resource(entry, "LogicalPartition", lpar_uuid, system_uuid)
        return partition_view(entry)
    except (HMCError, ValueError, TypeError) as exc:
        raise OperationFailed(
            f"LPAR {lpar_uuid} could not be read ({type(exc).__name__})"
        ) from exc


async def _read_profile(
    hmc: HMCClient, system_uuid: str, lpar_uuid: str, name: str
) -> tuple[PartitionProfileRecord, ProfileView]:
    try:
        record = await read_partition_profile(
            hmc=hmc,
            system_name_or_uuid=system_uuid,
            lpar_name_or_uuid=lpar_uuid,
            profile_selector=name,
        )
        return record, profile_view(record.fields)
    except (HMCError, ValueError, TypeError) as exc:
        raise OperationFailed(
            f"the default profile of LPAR {lpar_uuid} could not be read "
            f"({type(exc).__name__})"
        ) from exc


async def _processor_limits(
    hmc: HMCClient, system_uuid: str, dedicated: bool
) -> ProcessorLimits:
    """The system's per-partition processor count and units-per-VP floor, when reported.

    The fields ``hmc_dlpar_proc`` checks (``operations/lpar/processors/current.py``); a sparse
    entry from a system that is not operating leaves them unchecked.
    """
    try:
        entry = await read_system_entry(hmc, system_uuid)
    except HMCError as exc:
        raise OperationFailed(
            f"managed system {system_uuid} could not be read ({type(exc).__name__})"
        ) from exc
    resource = (entry or {}).get("Resource") or {}
    config = resource.get("AssociatedSystemProcessorConfiguration") or {}
    fields: dict[Literal["count_limit", "floor"], str] = {
        "count_limit": "CurrentMaximumAllowedProcessorsPerPartition"
        if dedicated
        else "MaximumAllowedVirtualProcessorsPerPartition",
    }
    if not dedicated:
        fields["floor"] = "MinimumProcessorUnitsPerVirtualProcessor"
    limits: ProcessorLimits = {}
    for key, name in fields.items():
        try:
            limits[key] = float(_text(config, name))
        except ValueError:
            continue
    return limits


async def _default_profile(
    hmc: HMCClient, view: PartitionView, system_uuid: str, lpar_uuid: str
) -> tuple[PartitionProfileRecord, ProfileView]:
    """The profile a change must persist in (ADR 0314 Decision 2), and its view."""
    name = view["default_profile"]
    if not name:
        raise OperationFailed(f"LPAR {lpar_uuid} has no default profile")
    if view["last_profile"] and view["last_profile"] != name:
        raise OperationFailed(
            f"LPAR {lpar_uuid} last activated a profile other than its default; "
            "a change to one would not persist through activation of the other"
        )
    record, profile = await _read_profile(hmc, system_uuid, lpar_uuid, name)
    if profile["dedicated"] != view["dedicated"]:
        raise OperationFailed(
            f"LPAR {lpar_uuid}'s processor mode differs from its default profile's"
        )
    return record, profile


async def _make_plan(
    hmc: HMCClient,
    patch: ReconfigurePatch,
    allow_disruption: bool,
    system_uuid: str,
    lpar_uuid: str,
    *,
    authorized_media: InstallerMedia | None = None,
) -> ReconfigurationPlan:
    view = await _read_view(hmc, system_uuid, lpar_uuid)
    if patch.processors is not None:
        limits = await _processor_limits(hmc, system_uuid, view["dedicated"])
        if "count_limit" in limits:
            view["count_limit"] = limits["count_limit"]
        if "floor" in limits:
            view["floor"] = limits["floor"]
    if patch.name is not None:
        escape_xml(patch.name)
        others = await _other_names(hmc, system_uuid, lpar_uuid, view["name"])
        if patch.name != view["name"] and patch.name in others:
            raise OperationFailed(
                f"another partition on managed system {system_uuid} already has the new name"
            )
    profile = record = None
    if patch.writes_profile or patch.disks is not None or patch.networks is not None:
        record, profile = await _default_profile(hmc, view, system_uuid, lpar_uuid)
        if patch.memory_mib is not None:
            try:
                await require_memory_within_selected_system(
                    hmc, system_uuid, LparResources(desired_memory=patch.memory_mib)
                )
            except (HMCError, ValueError) as exc:
                raise OperationFailed(
                    f"memory_mib exceeds managed system {system_uuid}'s configurable "
                    f"memory, or that bound could not be read ({type(exc).__name__})"
                ) from exc
    boot = media = boot_change = media_change = None
    if patch.boot is not None:
        boot, boot_change = await plan_boot(hmc, system_uuid, lpar_uuid)
    if patch.installer_media is not None:
        require_detachable(view, lpar_uuid)
        media, media_change = await plan_media(
            hmc, system_uuid, lpar_uuid, authorized_media=authorized_media
        )
    plan = plan_changes(patch, view, profile, allow_disruption, boot is not None)
    plan["changes"] += [c for c in (boot_change, media_change) if c is not None]
    disks = None
    if patch.disks is not None:
        assert profile is not None
        disks = await _disk_plan(
            hmc,
            patch.disks,
            view,
            system_uuid,
            lpar_uuid,
            allow_disruption=allow_disruption,
        )
        if disks["add"]:
            require_persistable(view, profile, plan["changes"])
        plan["changes"] += _disk_changes(disks, view["state"] != _NOT_ACTIVATED)
    networks = None
    if patch.networks is not None:
        assert profile is not None
        networks = await _network_plan(
            hmc,
            patch.networks,
            view=view,
            profile=profile,
            changes=plan["changes"],
            system_uuid=system_uuid,
            lpar_uuid=lpar_uuid,
            allow_disruption=allow_disruption,
        )
    pending = any(c["applied"] == "pending_activation" for c in plan["changes"])
    return {
        **plan,
        "system_uuid": system_uuid,
        "lpar_uuid": lpar_uuid,
        "profile_uuid": None if record is None else record.uuid,
        "profile_name": None if record is None else record.name,
        "profile_etag": None if record is None else record.etag,
        "activation": record.name if record is not None and pending else None,
        "boot": boot,
        "media": media,
        "disks": disks,
        "networks": networks,
        "save": record.name
        if record is not None and ((disks and disks["add"]) or networks)
        else None,
    }


async def _network_plan(
    hmc: HMCClient,
    patch: network.NetworkPatch,
    *,
    view: PartitionView,
    profile: ProfileView,
    changes: list[dict[str, Any]],
    system_uuid: str,
    lpar_uuid: str,
    allow_disruption: bool,
) -> network.NetworkPlan:
    """The network writes, after the persistence guard every network change needs.

    Adds and removals alike end in the force-save (ADR 0325 Decision 4), so the guard
    and the console level apply to both; the plan's changes gain the network entries.
    """
    planned = await network.plan_networks(
        hmc,
        patch,
        view,
        system_uuid,
        lpar_uuid,
        allow_disruption=allow_disruption,
    )
    require_persistable(view, profile, changes)
    await _require_profile_jobs(hmc)
    changes += network.network_changes(planned, view["state"] != _NOT_ACTIVATED)
    return planned


async def _other_names(
    hmc: HMCClient, system_uuid: str, lpar_uuid: str, name: str
) -> list[str]:
    selected = resource_uuid_key(lpar_uuid)
    names = {selected: name}
    try:
        for entry in await hmc.list_logical_partitions(system_uuid):
            uuid = entry.get("UUID")
            key = resource_uuid_key(uuid)
            resource = checked_partition_resource(
                entry, "LogicalPartition", uuid, system_uuid
            )
            current = _text(resource, "PartitionName")
            if names.setdefault(key, current) != current:
                raise ValueError("Conflicting partition names")
    except (HMCError, ValueError) as exc:
        raise OperationFailed(
            f"the partition list could not be read ({type(exc).__name__})"
        ) from exc
    return [value for key, value in names.items() if key != selected]


def _profile_write(hmc: HMCClient, plan: ReconfigurationPlan) -> Write:
    profile_uuid = plan["profile_uuid"]
    if profile_uuid is None:
        raise OperationFailed(
            "recorded profile UUID is unavailable; inspect the operation"
        )

    async def write() -> Mapping[str, Any]:
        try:
            outcome = await update_partition_profile(
                hmc=hmc,
                system_name_or_uuid=plan["system_uuid"],
                lpar_name_or_uuid=plan["lpar_uuid"],
                profile_selector=profile_uuid,
                expected_etag=plan["profile_etag"] or "",
                patch=ProfilePatch.model_validate(plan["profile_patch"]),
                exclusive_writer_window=True,
            )
        except (HMCError, ValueError, TypeError, LookupError, PermissionError) as exc:
            raise EffectNotApplied(
                f"the profile write was refused before writing ({type(exc).__name__}); "
                "the profile may have changed since planning"
            ) from exc
        if outcome.execution == "rejected":
            raise EffectNotApplied(
                "the HMC refused the profile write: the profile changed since planning"
            )
        if outcome.execution == "completed" and outcome.requested_change == "verified":
            return {
                "profile_uuid": plan["profile_uuid"],
                "after_etag": outcome.after_etag,
                "preservation": outcome.preservation,
            }
        raise HMCError(
            f"the profile write ended execution={outcome.execution}, "
            f"requested_change={outcome.requested_change}; read the profile before resuming"
        )

    return write


def _partition_write(
    hmc: HMCClient, lpar_uuid: str, subject: str, **changes: Any
) -> Write:
    async def write() -> Mapping[str, Any]:
        try:
            await hmc.update_logical_partition(
                lpar_uuid, lambda lpar: partition_updates(lpar, **changes), subject
            )
        except HMCTLSFingerprintError:
            raise
        except LparUpdateError as exc:
            if exc.submission == "rejected":
                raise EffectNotApplied(
                    f"the HMC refused the write to {subject}: the partition changed "
                    "since it was read"
                ) from exc
            # The HMC's text can quote the submitted name, so only the shape is kept.
            raise HMCError(
                f"the write to {subject} ended {exc.submission} "
                f"(HTTP {exc.status_code}); inspect LPAR {lpar_uuid} before resuming",
                exc.status_code,
            ) from exc
        except (HMCError, ValueError, TypeError) as exc:
            # Raised by the read or the edit, before the single POST.
            raise EffectNotApplied(
                f"the write to {subject} was refused before submission "
                f"({type(exc).__name__})"
            ) from exc
        return {}

    return write


def _unmap_write(hmc: HMCClient, lpar_uuid: str, item: DiskDetachPlan) -> Write:
    vios_uuid, mapping_id = item["vios_uuid"], item["mapping_id"]

    async def write() -> Mapping[str, Any]:
        try:
            ids = _mapping_ids(
                await hmc.list_storage_mappings(vios_uuid),
                item["name"],
                lpar_uuid,
                vios_uuid=vios_uuid,
                mapping_id=mapping_id,
            )
        except (HMCError, ValueError, TypeError) as exc:
            raise EffectNotApplied(
                f"the mappings of VIOS {vios_uuid} could not be read "
                f"({type(exc).__name__})"
            ) from exc
        if ids != [mapping_id]:
            raise EffectNotApplied(
                f"mapping {mapping_id} on VIOS {vios_uuid} no longer maps the planned "
                f"disk to LPAR {lpar_uuid}; nothing was detached"
            )
        try:
            await hmc.delete_storage_mapping(vios_uuid, mapping_id, lpar_uuid)
        except ValueError as exc:
            # The ADR 0168 checks before the single POST refused it.
            raise EffectNotApplied(
                f"the detach of mapping {mapping_id} was refused before submission"
            ) from exc
        return {"vios_uuid": resource_uuid_key(vios_uuid), "mapping_id": mapping_id}

    return write


def _disk_write(hmc: HMCClient, add: DiskAddPlan) -> Write:
    async def write() -> Mapping[str, Any]:
        try:
            await hmc.create_virtual_disk(
                add["vios_uuid"], add["vg_uuid"], add["name"], add["capacity_mib"]
            )
        except ValueError as exc:
            raise EffectNotApplied(
                f"the disk create on VIOS {add['vios_uuid']} was refused before "
                "submission"
            ) from exc
        return {
            "vios_uuid": resource_uuid_key(add["vios_uuid"]),
            "vg_uuid": resource_uuid_key(add["vg_uuid"]),
            "disk_name": add["name"],
            "capacity_mib": add["capacity_mib"],
        }

    return write


def _map_write(hmc: HMCClient, lpar_uuid: str, add: DiskAddPlan) -> Write:
    async def write() -> Mapping[str, Any]:
        try:
            await hmc.map_storage_to_lpar(
                add["vios_uuid"], "VirtualDisk", add["name"], lpar_uuid, None
            )
        except ValueError as exc:
            raise EffectNotApplied(
                f"the mapping on VIOS {add['vios_uuid']} was refused before submission"
            ) from exc
        return {
            "vios_uuid": resource_uuid_key(add["vios_uuid"]),
            "storage_name": add["name"],
        }

    return write


def _ledger(ctx: OperationContext, plan: ReconfigurationPlan, index: int) -> None:
    """Own a disk this operation created (ADR 0322 Decision 2); a replay re-inserts."""
    disks = plan["disks"]
    assert disks is not None
    add = disks["add"][index]
    ctx.ledger_add(
        f"added_disk:{index}",
        DISK_LEDGER,
        plan["system_uuid"],
        plan["lpar_uuid"],
        {
            "vios_uuid": add["vios_uuid"],
            "vg_uuid": add["vg_uuid"],
            "disk_name": add["name"],
        },
    )


def _index(key: str) -> int:
    return int(key.rpartition(":")[2])


def _steps(plan: ReconfigurationPlan) -> list[tuple[str, str, str]]:
    """The writes the plan needs, in ADR 0314 Decision 4's then ADR 0322's order."""
    lpar_uuid = plan["lpar_uuid"]
    steps = []
    if plan["profile_patch"]:
        if plan["profile_uuid"] is None:
            raise OperationFailed(
                "recorded profile UUID is unavailable; inspect the operation"
            )
        target = profile_write.target(lpar_uuid, plan["profile_uuid"])
        steps.append((PROFILE_KEY, profile_write.KIND, target))
    if plan["current"]:
        steps.append((CURRENT_KEY, CURRENT_KIND, f"lpar:{lpar_uuid}"))
    if plan["rename"]:
        steps.append((RENAME_KEY, RENAME_KIND, f"lpar:{lpar_uuid}"))
    disks = plan.get("disks") or {"add": [], "detach": []}
    for index, item in enumerate(disks["detach"]):
        steps.append((f"unmap:{index}", UNMAP_KIND, f"vios:{item['vios_uuid']}"))
    for index, add in enumerate(disks["add"]):
        steps.append((f"disk:{index}", DISK_KIND, f"vios:{add['vios_uuid']}"))
        steps.append((f"map:{index}", MAP_KIND, f"lpar:{lpar_uuid}"))
    steps += network.steps(plan.get("networks"), plan["lpar_uuid"])
    if plan.get("boot"):
        steps.append((BOOT_KEY, BOOT_KIND, f"lpar:{lpar_uuid}"))
    if plan.get("media"):
        steps.append((MEDIA_KEY, MEDIA_KIND, f"lpar:{lpar_uuid}"))
    return steps


def _stale(
    ctx: OperationContext, plan: ReconfigurationPlan, view: PartitionView
) -> bool:
    """Whether the partition differs from the plan's basis in what no applied write moved.

    Once the plan's own ``current`` write is applied, the resources it changed are its
    result rather than the basis, and a DLPAR may still be settling, so they are left out;
    once its ``rename`` is applied, the name is likewise its result (the disk writes and
    the save follow it).
    """
    observed, expected = dict(basis(view)), dict(plan["basis"])
    moved = {CURRENT_KEY: _RESOURCES, RENAME_KEY: ("name",)}
    for key, fields in moved.items():
        applied = ctx.recorded(key)
        if applied is not None and applied.status == "applied":
            for field in fields:
                observed.pop(field)
                expected.pop(field)
    return observed != expected


def _write_for(hmc: HMCClient, plan: ReconfigurationPlan, key: str, kind: str) -> Write:
    """The write the plan's step *key* of *kind* performs."""
    lpar_uuid = plan["lpar_uuid"]
    if key == PROFILE_KEY:
        return _profile_write(hmc, plan)
    if key == CURRENT_KEY:
        assert plan["current"] is not None
        return _partition_write(
            hmc,
            lpar_uuid,
            "the current configuration",
            resources=LparResources(**plan["current"]),
        )
    if key == RENAME_KEY:
        assert plan["rename"] is not None
        return _partition_write(
            hmc, lpar_uuid, "the partition name", name=plan["rename"]["after"]
        )
    if kind in (network.ADD_KIND, network.REMOVE_KIND):
        return network.write_for(hmc, plan.get("networks"), lpar_uuid, key)
    disks = plan["disks"]
    assert disks is not None
    if kind == UNMAP_KIND:
        return _unmap_write(hmc, lpar_uuid, disks["detach"][_index(key)])
    if kind == DISK_KIND:
        return _disk_write(hmc, disks["add"][_index(key)])
    return _map_write(hmc, lpar_uuid, disks["add"][_index(key)])


async def _apply(
    ctx: OperationContext,
    hmc: HMCClient,
    plan: ReconfigurationPlan,
    wire: ReconfigurationPlan | None = None,
) -> None:
    wire = wire or plan
    lpar_uuid, system_uuid = wire["lpar_uuid"], wire["system_uuid"]
    for key, kind, target in _steps(plan):
        recorded = ctx.recorded(key)
        if recorded is not None and recorded.status == "applied":
            if kind == DISK_KIND:
                _ledger(ctx, plan, _index(key))
            continue
        if recorded is not None and (plan.get("media") or plan.get("disks")):
            target = recorded.target
        # ADR 0314 Decisions 6 and 7: target, owner and the plan's basis before every
        # write not yet applied. An installer changes state and RMC by itself, so the
        # boot and media writes skip the basis (ADR 0321 Decision 4).
        await _resolve(hmc, system_uuid, lpar_uuid)
        if key == MEDIA_KEY:
            require_detachable(await _read_view(hmc, system_uuid, lpar_uuid), lpar_uuid)
            write = (
                await resume_media_write(hmc, wire)
                if ctx.continuation == "resume"
                else media_write(hmc, wire)
            )
            await ctx.effect(key, kind, target, write)
            continue
        if key == BOOT_KEY:
            await ctx.effect(key, kind, target, boot_write(hmc, wire))
            continue
        if _stale(ctx, plan, await _read_view(hmc, system_uuid, lpar_uuid)):
            raise OperationFailed(
                f"LPAR {lpar_uuid} changed since the plan was made (state, RMC, profile "
                "sync, name or resources); this run wrote nothing, and the effects list "
                "shows what earlier runs applied. Start a new request"
            )
        if ctx.continuation == "resume" and kind in (DISK_KIND, MAP_KIND, UNMAP_KIND):
            disks = wire["disks"]
            assert disks is not None
            items = disks["detach"] if kind == UNMAP_KIND else disks["add"]
            await _require_disk_vios(hmc, items[_index(key)]["vios_uuid"], system_uuid)
        if kind == MAP_KIND and recorded is not None:
            add = _planned(ctx, recorded, "add")
            if _mapping_ids(
                await hmc.list_storage_mappings(add["vios_uuid"]),
                add["name"],
                lpar_uuid,
                vios_uuid=add["vios_uuid"],
                vg_uuid=add["vg_uuid"],
            ):
                raise OperationFailed(
                    "The disk is already mapped. Inspect the VIOS before resuming."
                )
        write = _write_for(hmc, wire, key, kind)
        await ctx.effect(key, kind, target, write)
        if kind == DISK_KIND:
            _ledger(ctx, plan, _index(key))


async def _persist(
    ctx: OperationContext, hmc: HMCClient, plan: ReconfigurationPlan
) -> None:
    """Force-save added disks and network changes into the default profile.

    ADR 0322 Decision 3; a network removal's freed slot must leave the profile, and a
    save with no add may leave it without a virtual adapter (ADR 0325 Decision 4).
    """
    recorded = ctx.recorded(SAVE_KEY)
    if recorded is not None and recorded.status == "applied":
        return
    lpar_uuid, system_uuid, name = plan["lpar_uuid"], plan["system_uuid"], plan["save"]
    assert name is not None
    if recorded is not None and recorded.status == "not_applied":

        async def reconcile_only() -> Mapping[str, Any]:
            try:
                verdict = await profile_persist.classify_saved_profile(
                    hmc,
                    lpar_uuid,
                    name,
                    removed_slots=network.removed_slots(plan.get("networks")),
                    require_adapter=_adds_adapter(plan),
                )
            except HMCTLSFingerprintError:
                raise
            except Exception as exc:
                raise profile_persist.SaveUnconfirmed(
                    "profile reconciliation is unconfirmed: "
                    + profile_persist.profile_failure_summary(exc)
                ) from exc
            if verdict.status != "applied":
                raise profile_persist.SaveUnconfirmed(
                    verdict.reason or "profile save remains unresolved"
                )
            return verdict.identity or {}

        await ctx.effect(
            SAVE_KEY,
            profile_persist.KIND,
            profile_persist.target(resource_uuid_key(lpar_uuid), name),
            reconcile_only,
        )
        return
    await _resolve(hmc, system_uuid, lpar_uuid)
    view = await _read_view(hmc, system_uuid, lpar_uuid)
    record, profile = await _default_profile(hmc, view, system_uuid, lpar_uuid)
    if record.name != name or _stale(ctx, plan, view):
        raise OperationFailed(
            f"LPAR {lpar_uuid}'s default profile or state changed since the plan was "
            "made; the current configuration was not saved into a profile"
        )
    require_persistable(view, profile, [])
    await ctx.effect(
        SAVE_KEY,
        profile_persist.KIND,
        profile_persist.target(resource_uuid_key(lpar_uuid), name),
        lambda: profile_persist.save_current_over(
            hmc,
            system_uuid,
            lpar_uuid,
            name,
            exclusive_writer_window=True,
            removed_slots=network.removed_slots(plan.get("networks")),
            require_adapter=_adds_adapter(plan),
        ),
    )


def _adds_adapter(plan: ReconfigurationPlan) -> bool:
    """Whether the plan adds a client adapter: a disk add's vSCSI, or a network add."""
    disks = plan.get("disks") or {"add": []}
    return bool(disks["add"]) or network.adds(plan.get("networks"))


def _readback_options(ctx: OperationContext) -> tuple[tuple[str, ...], bool]:
    """The save readback's options for the recorded plan (ADR 0325 Decision 4)."""
    plan = _plan_of(ctx)
    return network.removed_slots(plan.get("networks")), _adds_adapter(plan)


def _expected(plan: ReconfigurationPlan) -> tuple[dict[str, int], dict[str, int]]:
    """The (profile, current) values verification must read, by ``min/desired/max``."""
    index = {"min": 0, "desired": 1, "max": 2}
    profile = {
        f"{key.rsplit('_', 1)[1]}:{index[key.split('_', 1)[0]]}": value
        for key, value in plan["profile_patch"].items()
    }
    current: dict[str, int] = {}
    for key, value in cast(Mapping[str, int], plan["current"] or {}).items():
        level, kind = key.split("_", 1)
        resource = "memory" if kind == "memory" else "processors"
        current[f"{resource}:{index[level]}"] = value
    return profile, current


def _observed(view: ProfileView, keys: Mapping[str, int]) -> dict[str, int]:
    observed = {}
    for key in keys:
        resource, level = key.split(":")
        observed[key] = view[cast(Resource, resource)][int(level)]
    return observed


async def _verify(
    ctx: OperationContext, hmc: HMCClient, plan: ReconfigurationPlan
) -> BodyResult:
    """Poll until the profile and partition read what the plan wrote (Decision 7)."""
    want_profile, want_current = _expected(plan)
    lpar_uuid = plan["lpar_uuid"]
    system_uuid = plan["system_uuid"]
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        view = await _read_view(hmc, system_uuid, lpar_uuid)
        seen_profile: dict[str, int] = {}
        if want_profile:
            if plan["profile_name"] is None:
                raise OperationFailed(
                    "recorded profile name is unavailable; inspect the operation"
                )
            _, profile = await _read_profile(
                hmc, plan["system_uuid"], lpar_uuid, plan["profile_name"]
            )
            seen_profile = _observed(profile, want_profile)
        seen_current = _observed(view, want_current)
        renamed = plan["rename"] is None or view["name"] == plan["rename"]["after"]
        legs, seen_legs = await observed(hmc, plan)
        networked, seen_networks = await network.observed_networks(
            ctx, hmc, plan.get("networks"), lpar_uuid
        )
        seen_legs |= seen_networks
        done = (
            seen_profile == want_profile
            and seen_current == want_current
            and renamed
            and legs
            and networked
        )
        if done or time.monotonic() >= deadline:
            break
        await asyncio.sleep(POLL_SECONDS)
    result = _result(ctx, plan)
    result["observed"] = {
        "profile": seen_profile,
        "current": seen_current,
        "name": view["name"],
        **seen_legs,
    }
    return BodyResult("completed" if done else "needs_attention", result)


def _result(ctx: OperationContext, plan: ReconfigurationPlan) -> dict[str, Any]:
    warnings = []
    profile = ctx.recorded(PROFILE_KEY)
    identity = (profile.identity or {}) if profile is not None else {}
    if identity.get("preservation") == "drifted":
        warnings.append(
            "the profile write was applied with preservation drift: fields other than "
            "the requested ones differ from the earlier profile; inspect it"
        )
    detached = ctx.recorded(MEDIA_KEY)
    status = ((detached.identity or {}) if detached else {}).get("error_status")
    if status is not None:
        warnings.append(
            f"the HMC answered HTTP {status} to the detach after removing the mapping; "
            "check the partition for a leftover client vSCSI adapter"
        )
    if plan.get("media") and plan["basis"]["state"] != _NOT_ACTIVATED:
        warnings.append(
            "the installer media was detached from an activated partition: that "
            "assumes the install had finished"
        )
    pending = plan["activation"] is not None
    if pending and plan["basis"]["sync"] not in _SYNC_OFF:
        warnings.append(
            "profile sync is on: a later current-configuration change by another writer "
            "can overwrite the pending profile values (ADR 0201)"
        )
    warnings += _disk_warnings(ctx, plan)
    saved = ctx.recorded(SAVE_KEY)
    warnings += network.warnings(
        ctx,
        plan.get("networks"),
        plan["lpar_uuid"],
        saved is not None and saved.status == "applied",
        save_profile=plan.get("save"),
        save_attempted=saved is not None,
    )
    return {
        "system_uuid": resource_uuid_key(plan["system_uuid"]),
        "lpar_uuid": resource_uuid_key(plan["lpar_uuid"]),
        "profile_name": plan["profile_name"],
        "changes": plan["changes"],
        "activation": plan["activation"],
        "warnings": warnings,
    }


def _disk_warnings(ctx: OperationContext, plan: ReconfigurationPlan) -> list[str]:
    """Where added disks persist, and the recovery profiles the save kept (ADR 0322)."""
    if not plan.get("save"):
        return []
    saved = ctx.recorded(SAVE_KEY)
    if saved is not None and saved.status == "applied":
        kept = (saved.identity or {}).get("recovery_profiles") or []
        return [
            (
                f"the default profile {plan['save']} was overwritten with the current "
                "configuration; its earlier content is kept in recovery profile(s) "
                f"{', '.join(kept) or 'none reported'}. Delete them with "
                "hmc_delete_partition_profile when no longer needed"
            )
        ]
    adds = len((plan.get("disks") or {"add": []})["add"])
    if not any(_touched(ctx, f"disk:{index}") for index in range(adds)):
        return []
    consequence = (
        "a profile activation drops their client adapters while the disks stay owned"
    )
    if saved is not None:
        return [
            "the added disks are in the current configuration only: "
            + network.unconfirmed_save_guidance(plan["save"])
            + f"; until then {consequence}"
        ]
    return [
        (
            "the added disks are in the current configuration only: resume to save them "
            f"into profile {plan['save']}; abandon leaves them out of it, so {consequence}"
        )
    ]


async def installer_media_admission(
    request: engine.OperationRequest, continuation: str, system: str, lpar: str
) -> tuple[InstallerMedia | None, engine.Admission]:
    """Resolve executable detach, or authorize a strictly journal-only existing call."""
    record = engine.admission_record(request, continuation)
    if record is None:
        if continuation != "none" or request.original_operation_id is not None:
            raise OperationFailed("the operation no longer exists")
        async with open_client(request.connection, request.host) as hmc:
            try:
                partition = store.partition_key(*await _resolve(hmc, system, lpar))
            except OperationFailed:
                # A peer may have admitted this request and renamed the original LPAR.
                record = engine.admission_record(request, continuation)
                if record is None:
                    raise
            else:
                binding = InstallerMedia.from_ledger(*partition)
                await binding.verify_vios(hmc)
                return binding, engine.Admission(None, initial_effect=binding.effect())

    partition, original = recorded_media(record, plan_key=PLAN_KEY, plan_kind=PLAN_KIND)
    journal_only = continuation in ("none", "abandon") or record.state == "terminal"
    admission = engine.Admission(record.operation_id, journal_only=journal_only)
    if partition is None:
        if journal_only:
            return None, admission
        raise OperationFailed("the original installer-media binding is unavailable")
    try:
        current = InstallerMedia.from_ledger(*partition)
    except MissingProvisionEvidence:
        if journal_only:
            return original, admission
        raise
    if original is not None and current.identity_key() != original.identity_key():
        raise OperationFailed(
            "the provision ledger differs from the recorded installer media"
        )
    if not journal_only:
        if original is None:
            raise OperationFailed("the original installer-media binding is unavailable")
        async with open_client(request.connection, request.host) as hmc:
            if store.partition_key(
                *await _resolve(hmc, *partition)
            ) != store.partition_key(*partition):
                raise OperationFailed(
                    "the recorded partition no longer resolves on this HMC"
                )
            await current.verify_vios(hmc)
    return current, admission


def _check_media_binding(
    ctx: OperationContext, binding: InstallerMedia, plan: ReconfigurationPlan | None
) -> None:
    if ctx.partition is not None and store.partition_key(
        *ctx.partition
    ) != store.partition_key(*binding.partition):
        raise OperationFailed(
            "the operation guards a different installer-media partition"
        )
    if (
        InstallerMedia.from_ledger(*binding.partition).identity_key()
        != binding.identity_key()
    ):
        raise OperationFailed(
            "the provision ledger differs from the authorized installer media"
        )
    if plan is not None:
        binding.check_plan(plan)


def _check_step(plan: ReconfigurationPlan, effect: EffectRecord) -> None:
    for key, kind, target in _steps(plan):
        if (effect.key, effect.kind) == (key, kind) and target_key(
            effect.target
        ) == target_key(target):
            return
    raise HMCValidationError(
        "The effect key, kind or target differs from the recorded plan."
    )


def media_classifiers(
    binding: InstallerMedia | None,
) -> Mapping[str, engine.Classifier]:
    if binding is None:
        return RECONFIGURE_CLASSIFIERS

    def guarded(classifier: engine.Classifier) -> engine.Classifier:
        async def classify(
            ctx: OperationContext, effect: EffectRecord
        ) -> Classification:
            plan = None if effect.kind == PLAN_KIND else _plan_of(ctx)
            _check_media_binding(ctx, binding, plan)
            if plan is not None:
                _check_step(plan, effect)
            async with open_client(ctx.connection, ctx.host) as hmc:
                await binding.verify_vios(hmc)
            return await classifier(ctx, effect)

        return classify

    return {
        kind: guarded(classifier)
        for kind, classifier in RECONFIGURE_CLASSIFIERS.items()
    }


def _journal_plan(wire: ReconfigurationPlan) -> ReconfigurationPlan:
    """Keep canonical stored bindings separate from fresh request spellings."""
    saved = wire.copy()
    saved["system_uuid"], saved["lpar_uuid"] = store.partition_key(
        wire["system_uuid"], wire["lpar_uuid"]
    )
    if disks := wire.get("disks"):
        saved["disks"] = {
            "add": [
                {
                    **item,
                    "vios_uuid": resource_uuid_key(item["vios_uuid"]),
                    "vg_uuid": resource_uuid_key(item["vg_uuid"]),
                }
                for item in disks["add"]
            ],
            "detach": [
                {**item, "vios_uuid": resource_uuid_key(item["vios_uuid"])}
                for item in disks["detach"]
            ],
        }
    return saved


def reconfigure_body(
    patch: ReconfigurePatch,
    allow_disruption: bool,
    system: str,
    lpar: str,
    *,
    authorized_media: InstallerMedia | None = None,
) -> engine.Body:
    """The operation body for one ``hmc_reconfigure_lpar`` request."""

    async def body(ctx: OperationContext) -> BodyResult:
        recorded = ctx.recorded(PLAN_KEY)
        async with open_client(ctx.connection, ctx.host) as hmc:
            if authorized_media is not None:
                await authorized_media.verify_vios(hmc)
            if recorded is not None and recorded.status == "applied":
                plan = _plan_of(ctx)
                if plan.get("disks") or plan.get("media"):
                    for key, _, _ in _steps(plan):
                        if previous := ctx.recorded(key):
                            _check_step(plan, previous)
                wire = plan
            else:
                ctx.set_phase("validating")
                selectors = (system, lpar)
                if authorized_media is not None and ctx.continuation == "resume":
                    selectors = authorized_media.partition
                resolved = await _resolve(hmc, *selectors)
                system_uuid, lpar_uuid = store.partition_key(*resolved)
                if authorized_media is not None and store.partition_key(
                    system_uuid, lpar_uuid
                ) != store.partition_key(*authorized_media.partition):
                    raise OperationFailed(
                        "the resolved partition differs from the authorized installer media"
                    )
                ctx.guard(system_uuid, lpar_uuid)
                if authorized_media is not None:
                    _check_media_binding(ctx, authorized_media, None)
                wire = await _make_plan(
                    hmc,
                    patch,
                    allow_disruption,
                    *resolved,
                    authorized_media=authorized_media,
                )

                if not is_uuid(selectors[1]) and wire["basis"]["name"] != selectors[1]:
                    raise OperationFailed("Partition name changed during resolution")
                made = _journal_plan(wire)
                if authorized_media is not None:
                    authorized_media.check_plan(made)
                if len(json.dumps(made, sort_keys=True)) > store.MAX_IDENTITY_BYTES:
                    raise OperationFailed(
                        "the plan exceeds the operation store's effect identity bound; "
                        "use a shorter or ASCII partition name, or split the patch"
                    )

                async def record() -> Mapping[str, Any]:
                    return made

                plan = cast(
                    ReconfigurationPlan,
                    dict(
                        await ctx.effect(
                            PLAN_KEY, PLAN_KIND, f"lpar:{lpar_uuid}", record
                        )
                    ),
                )
            if authorized_media is not None:
                _check_media_binding(ctx, authorized_media, plan)
            ctx.set_phase("applying")
            try:
                await _apply(ctx, hmc, plan, wire)
                verified = await _verify(ctx, hmc, wire)
                if verified.outcome != "completed" or not plan.get("save"):
                    return verified
                await _persist(ctx, hmc, wire)
                result = _result(ctx, plan) | {"observed": verified.result["observed"]}
                return BodyResult("completed", result)
            except Exception as exc:
                if not any(_touched(ctx, key) for key, _, _ in _steps(plan)):
                    raise
                # Something already landed, so "failed" would hide it: pause, report
                # what the plan changed, and let resume retry and re-verify.
                result = _result(ctx, plan)
                result["warnings"].append(_failure_note(exc, plan["lpar_uuid"]))
                return BodyResult("needs_attention", result)

    return body


async def _classify_plan(
    _ctx: OperationContext, _effect: EffectRecord
) -> Classification:
    # Recording the plan writes nothing to the HMC, so an open one is recomputed.
    return Classification("not_applied")


def _failure_note(exc: Exception, lpar_uuid: str) -> str:
    """A warning naming the failure's type, never its text (``engine`` module note)."""
    if isinstance(
        exc, (OperationFailed, EffectNotApplied, profile_persist.SaveUnconfirmed)
    ):
        return f"{type(exc).__name__}: {exc}"[:512]
    return (
        f"{type(exc).__name__} while reconfiguring LPAR {lpar_uuid}; resume or abandon"
    )


def _touched(ctx: OperationContext, key: str) -> bool:
    """Whether the write under *key* landed or may have (applied or still open)."""
    recorded = ctx.recorded(key)
    return recorded is not None and recorded.status != "not_applied"


def _plan_of(ctx: OperationContext) -> ReconfigurationPlan:
    recorded = ctx.recorded(PLAN_KEY)
    if recorded is None or recorded.status != "applied":
        raise ValueError("the operation has no recorded plan")
    # This persisted boundary preserves the original keys, including absent later legs.
    plan = cast(ReconfigurationPlan, recorded.identity or {})
    if (plan.get("disks") or plan.get("media")) and (
        recorded.kind != PLAN_KIND
        or ctx.partition is None
        or store.partition_key(*ctx.partition)
        != store.partition_key(plan["system_uuid"], plan["lpar_uuid"])
        or target_key(recorded.target) != ("lpar", resource_uuid_key(plan["lpar_uuid"]))
    ):
        raise HMCValidationError("The recorded plan differs from the partition guard.")
    return plan


def _network_plan_of(ctx: OperationContext) -> tuple[str, network.NetworkPlan | None]:
    plan = _plan_of(ctx)
    return plan["lpar_uuid"], plan.get("networks")


def _profile_values(
    ctx: OperationContext, _effect: EffectRecord
) -> tuple[ProfilePatch, ProfilePatch]:
    plan = _plan_of(ctx)
    return ProfilePatch.model_validate(
        plan["profile_patch"]
    ), ProfilePatch.model_validate(plan["profile_before"])


async def _classify_rename(
    ctx: OperationContext, effect: EffectRecord
) -> Classification:
    rename = _plan_of(ctx)["rename"]
    if not isinstance(rename, Mapping) or any(
        not isinstance(rename.get(field), str) for field in ("before", "after")
    ):
        raise ValueError(
            "recorded rename plan is unavailable or malformed; inspect the operation"
        )
    _, _, lpar_uuid = effect.target.partition(":")
    async with open_client(ctx.connection, ctx.host) as hmc:
        entry = await hmc.get_logical_partition(lpar_uuid)
    name = _text((entry or {}).get("Resource") or {}, "PartitionName")
    if name == rename["after"]:
        return Classification("applied", {})
    if name == rename["before"]:
        return Classification("not_applied")
    return Classification(
        "needs_attention",
        reason=f"LPAR {lpar_uuid} has neither the old nor the new name; inspect it",
    )


def _planned(
    ctx: OperationContext, effect: EffectRecord, part: Literal["add", "detach"]
) -> dict[str, Any]:
    plan = _plan_of(ctx)
    disks = plan.get("disks")
    if disks is None:
        raise HMCValidationError(
            "classifying a disk effect requires a recorded disk leg"
        )
    _check_step(plan, effect)
    items = disks["add"] if part == "add" else disks["detach"]
    return dict(items[_index(effect.key)])


async def _classify_unmap(
    ctx: OperationContext, effect: EffectRecord
) -> Classification:
    item, plan = _planned(ctx, effect, "detach"), _plan_of(ctx)
    lpar_uuid = plan["lpar_uuid"]
    async with open_client(ctx.connection, ctx.host) as hmc:
        await _require_disk_vios(hmc, item["vios_uuid"], plan["system_uuid"])
        entries = await hmc.list_storage_mappings(item["vios_uuid"])
    if not item["mapping_id"]:
        raise HMCValidationError("Missing recorded mapping ID")
    ids = _mapping_ids(
        entries,
        item["name"],
        lpar_uuid,
        vios_uuid=item["vios_uuid"],
        mapping_id=item["mapping_id"],
    )
    if ids:
        if ids != [item["mapping_id"]]:
            raise HMCError("The recorded disk mapping changed")
        return Classification("not_applied")
    return Classification(
        "applied", {"vios_uuid": item["vios_uuid"], "mapping_id": item["mapping_id"]}
    )


async def _classify_disk(ctx: OperationContext, effect: EffectRecord) -> Classification:
    add, plan = _planned(ctx, effect, "add"), _plan_of(ctx)
    async with open_client(ctx.connection, ctx.host) as hmc:
        await _require_disk_vios(hmc, add["vios_uuid"], plan["system_uuid"])
        groups = await hmc.list_volume_groups(add["vios_uuid"])
    group = _matching_groups(
        groups, plan["system_uuid"], resource_uuid_key(add["vg_uuid"])
    )
    if len(group) != 1:
        return Classification(
            "needs_attention", reason="the volume group is unreadable"
        )
    if add["name"] not in virtual_disk_names(group[0]):
        return Classification("not_applied")
    identity = {
        "vios_uuid": add["vios_uuid"],
        "vg_uuid": add["vg_uuid"],
        "disk_name": add["name"],
    }
    if store.ledgered_elsewhere(
        DISK_LEDGER,
        plan["system_uuid"],
        identity,
        exclude_operation_id=ctx.operation_id,
    ):
        return Classification(
            "needs_attention", reason="the disk belongs to another operation"
        )
    return Classification("applied", {**identity, "capacity_mib": add["capacity_mib"]})


async def _classify_map(ctx: OperationContext, effect: EffectRecord) -> Classification:
    add, plan = _planned(ctx, effect, "add"), _plan_of(ctx)
    lpar_uuid = plan["lpar_uuid"]
    async with open_client(ctx.connection, ctx.host) as hmc:
        await _require_disk_vios(hmc, add["vios_uuid"], plan["system_uuid"])
        entries = await hmc.list_storage_mappings(add["vios_uuid"])
    if _mapping_ids(
        entries,
        add["name"],
        lpar_uuid,
        vios_uuid=add["vios_uuid"],
        vg_uuid=add["vg_uuid"],
    ):
        return Classification(
            "applied", {"vios_uuid": add["vios_uuid"], "storage_name": add["name"]}
        )
    return Classification("not_applied")


# lpar.current_config has none: a DLPAR write cannot be told from a concurrent
# change, so an open one always pauses for attention (H1 spec *Resume*).
RECONFIGURE_CLASSIFIERS: Mapping[str, engine.Classifier] = {
    PLAN_KIND: _classify_plan,
    profile_write.KIND: profile_write.profile_write_classifier(
        _profile_values, lambda connection, host: open_client(connection, host)
    ),
    RENAME_KIND: _classify_rename,
    UNMAP_KIND: _classify_unmap,
    DISK_KIND: _classify_disk,
    MAP_KIND: _classify_map,
    profile_persist.KIND: profile_persist.profile_save_classifier(
        lambda connection, host: open_client(connection, host), _readback_options
    ),
    network.ADD_KIND: network.add_classifier(
        _network_plan_of, lambda connection, host: open_client(connection, host)
    ),
    network.REMOVE_KIND: network.remove_classifier(
        _network_plan_of, lambda connection, host: open_client(connection, host)
    ),
    BOOT_KIND: boot_classifier(
        _plan_of, lambda connection, host: open_client(connection, host)
    ),
    MEDIA_KIND: media_classifier(
        _plan_of, lambda connection, host: open_client(connection, host)
    ),
}
