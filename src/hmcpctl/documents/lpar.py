from __future__ import annotations

import math
import xml.etree.ElementTree as ET  # nosec B405 - reads an element the caller parsed with defusedxml
from dataclasses import dataclass, field, fields
from typing import Any, Literal, get_args
from uuid import UUID

from pydantic import ConfigDict, StrictBool, StrictInt, StrictStr

from ..errors import HMCError
from ..xmlutil import escapes_string_arguments, localname
from .common import UOM_NS, document_envelope
from .lpar_affinity_group import AffinityGroupID
from .lpar_creation_memory import LparCreationMemory
from .lpar_io import LparPhysicalIO, SriovLogicalPortAssignment
from .lpar_memory_layout import LparMemoryLayout
from .lpar_security_policy import LparSecurityPolicy
from .lpar_serial import VirtualSerialAdapter
from .lpar_start import LparStartSettings
from .lpar_vscsi import VirtualScsiClientAdapter
from .lpar_vtpm import LparVtpmSettings

# The one partition profile create_lpar_via_cli writes and the create path applies.
DEFAULT_PROFILE_NAME = "default_profile"

# The types a LogicalPartition create accepts. V10R3 answers a LogicalPartition PUT typed
# Virtual IO Server with 500 REST0140 (#1179); a VIOS is created through its own collection.
PARTITION_TYPES: tuple[PartitionType, ...] = ("AIX/Linux", "OS400")
_VIOS_PARTITION_TYPE = "Virtual IO Server"
# The creatable values of KeylockPosition.Enum in the V10R3 schema (#1161 P39).
KEYLOCK_POSITIONS = ("normal", "manual")
PartitionType = Literal["AIX/Linux", "OS400"]
Keylock = Literal["normal", "manual"]
SharingMode = Literal[
    "capped",
    "uncapped",
    "keep_idle_procs",
    "share_idle_procs",
    "share_idle_procs_active",
    "share_idle_procs_always",
]
SHARING_MODES = frozenset(get_args(SharingMode))
# LogicalPartitionProcessorSharingMode.Enum in the live V10R3 schema; "proces" is the HMC's own
# spelling (#1164).
_REST_SHARING_MODES: dict[str, str] = {
    "capped": "capped",
    "uncapped": "uncapped",
    "keep_idle_procs": "keep idle procs",
    "share_idle_procs": "sre idle proces",
    "share_idle_procs_active": "sre idle procs active",
    "share_idle_procs_always": "sre idle procs always",
}


def validate_partition_type(partition_type: str) -> PartitionType:
    """Return *partition_type* if a LogicalPartition create can make it, else refuse."""
    if partition_type == _VIOS_PARTITION_TYPE:
        raise ValueError(
            "partition_type 'Virtual IO Server' cannot be created as a LogicalPartition: "
            "the HMC refuses it (HTTP 500 REST0140). Create a Virtual I/O Server through "
            "the VIOS path instead (MCP tool hmc_create_vios, operations.vios.create_vios). "
            "Nothing was created."
        )
    if partition_type not in PARTITION_TYPES:
        raise ValueError(
            f"partition_type must be one of: {', '.join(PARTITION_TYPES)}; got "
            f"{partition_type!r}. Nothing was created."
        )
    return partition_type


def validate_keylock(keylock: str | None) -> None:
    """Refuse a create keylock outside the V10R3 ``KeylockPosition`` enumeration."""
    if keylock is not None and keylock not in KEYLOCK_POSITIONS:
        raise ValueError(
            f"keylock must be one of: {', '.join(KEYLOCK_POSITIONS)}; got {keylock!r}. "
            "Nothing was created."
        )


def lpar_envelope(body: str) -> str:
    return document_envelope("LogicalPartition", body)


@dataclass(frozen=True)
class LparSettings:
    """Optional partition settings; None preserves HMC defaults/current configuration.

    A running time_ref partition can govern hypervisor/service-processor time.
    These configure capabilities, not a guest clock or migration/restart readiness.
    """

    __pydantic_config__ = ConfigDict(extra="forbid")
    allow_perf_collection: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Allow performance data collection; omitted retains the HMC default/current value."
        },
    )
    lpar_avail_priority: StrictInt | None = field(
        default=None,
        metadata={
            "description": "Partition availability priority, integer 0–255; zero is explicit."
        },
    )
    time_ref: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Whether the partition is a time reference; a running reference can govern hypervisor/service-processor time."
        },
    )
    simplified_remote_restart_capable: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Allow remote restart without reserved storage on AIX/Linux or IBM i; does not prove restart readiness."
        },
    )
    migration_disabled: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Disable partition migration on AIX/Linux or IBM i; does not perform a migration."
        },
    )

    powervm_mgmt_capable: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Linux PowerVM management capability; selecting true or false declares Linux intent, not installed OS or NovaLink deployment. Omitted preserves the default/current value."
        },
    )
    kvm_capable: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Linux KVM eligibility configuration only; false is explicit, omitted preserves. Requires positive system capability and HMC >=10.3.1060.1. Enablement requires supported firmware, dedicated never-share CPUs and zero keystore/persistent memory. Creation adds fixed POWER10 in the same record; all updates require inactive state, and true additionally requires existing POWER10. CPUs are never rewritten."
        },
    )

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if value is None:
                continue
            if item.name == "lpar_avail_priority":
                if type(value) is not int or not 0 <= value <= 255:
                    raise ValueError(
                        "lpar_avail_priority must be an integer from 0 to 255"
                    )
            elif type(value) is not bool:
                raise ValueError(f"{item.name} must be a boolean")

    def pairs(self) -> list[tuple[str, object]]:
        """Supplied values in the documented 0/1 boolean grammar."""
        return [
            (item.name, int(value))
            for item in fields(self)
            if (value := getattr(self, item.name)) is not None
        ]


@dataclass(frozen=True)
class LparReportingSettings:
    """C02 reporting fields; None omits, False/zero/"none" are explicit.

    Work-group IDs have no numeric range in the cited command sections; HMC
    admission decides whether an otherwise well-formed integer is supported.
    """

    __pydantic_config__ = ConfigDict(extra="forbid")
    ipl_source: Literal["a", "b", "c", "d"] | None = field(
        default=None,
        metadata={
            "description": "IBM i IPL source a, b, c or d; partition update only. Omitted preserves the current value."
        },
    )
    os400_restricted_io_mode: StrictBool | None = field(
        default=None,
        metadata={
            "description": "IBM i restricted I/O mode; strict boolean for creation/update, omitted preserves defaults/current value."
        },
    )
    work_group_id: StrictInt | Literal["none"] | None = field(
        default=None,
        metadata={
            "description": "EWLM integer work-group ID or none for no EWLM; no numeric range is supplied by the cited contract. Zero is explicit; omitted preserves defaults/current value."
        },
    )
    electronic_err_reporting: StrictBool | None = field(
        default=None,
        metadata={
            "description": "IBM i electronic error reporting; strict boolean for creation/update, omitted preserves defaults/current value."
        },
    )
    redundant_err_path_reporting: StrictBool | None = field(
        default=None,
        metadata={
            "description": "Redundant error-path reporting; strict boolean, partition creation only. Refused on partition update; omitted retains the HMC default."
        },
    )

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if value is None:
                continue
            if item.name == "ipl_source":
                valid = type(value) is str and value in {"a", "b", "c", "d"}
            elif item.name == "work_group_id":
                valid = type(value) is int or (type(value) is str and value == "none")
            else:
                valid = type(value) is bool
            if not valid:
                raise ValueError(
                    f"Invalid {item.name}: use the documented typed reporting value"
                )

    def pairs(self) -> list[tuple[str, object]]:
        """Return supplied fields in command order, preserving sentinel and zero."""
        return [
            (item.name, int(value) if type(value) is bool else value)
            for item in fields(self)
            if (value := getattr(self, item.name)) is not None
        ]

    def requires_ibmi(self) -> bool:
        return any(
            getattr(self, name) is not None
            for name in (
                "ipl_source",
                "os400_restricted_io_mode",
                "electronic_err_reporting",
            )
        )

    def validate_context(
        self, context: Literal["create", "update"], partition_type: str | None = None
    ) -> None:
        unsupported = (
            "ipl_source" if context == "create" else "redundant_err_path_reporting"
        )
        if getattr(self, unsupported) is not None:
            raise ValueError(f"{unsupported} is not supported in partition {context}")
        if (
            partition_type is not None
            and self.requires_ibmi()
            and partition_type != "OS400"
        ):
            raise ValueError(
                "IPL source, restricted I/O and electronic reporting require IBM i (OS400)"
            )


@dataclass(frozen=True)
class LparResources:
    min_memory: int | None = field(
        default=None, metadata={"description": "Minimum memory in MiB."}
    )
    desired_memory: int | None = field(
        default=None, metadata={"description": "Desired memory in MiB."}
    )
    max_memory: int | None = field(
        default=None, metadata={"description": "Maximum memory in MiB."}
    )
    dedicated: bool | None = field(
        default=None,
        metadata={
            "description": "Whether processors are dedicated rather than shared. On a "
            "modify it must match the partition's current mode; a switch is refused."
        },
    )
    min_procs: float | None = field(
        default=None,
        metadata={
            "description": "Minimum whole CPUs when dedicated, or processing units when shared."
        },
    )
    desired_procs: float | None = field(
        default=None,
        metadata={
            "description": "Desired whole CPUs when dedicated, or processing units when shared."
        },
    )
    max_procs: float | None = field(
        default=None,
        metadata={
            "description": "Maximum whole CPUs when dedicated, or processing units when shared."
        },
    )
    min_vcpus: int | None = field(
        default=None,
        metadata={
            "description": "Minimum virtual processor count for a shared partition."
        },
    )
    desired_vcpus: int | None = field(
        default=None,
        metadata={
            "description": "Desired virtual processor count for a shared partition."
        },
    )
    max_vcpus: int | None = field(
        default=None,
        metadata={
            "description": "Maximum virtual processor count for a shared partition."
        },
    )
    sharing_mode: SharingMode | None = field(
        default=None, metadata={"description": "HMC processor sharing mode."}
    )
    uncapped: bool | None = field(
        default=None,
        metadata={
            "description": "Whether a shared partition may consume spare processing capacity."
        },
    )
    uncapped_weight: StrictInt | None = field(
        default=None,
        metadata={
            "description": "Uncapped sharing weight, strict integer 0–255; partition update only. Zero is explicit."
        },
    )
    shared_processor_pool: StrictInt | StrictStr | None = field(
        default=None,
        metadata={
            "description": "Target shared processor pool ID or exact name on the selected system. Update only."
        },
    )


def has_sharing_change(resources: LparResources) -> bool:
    return any(
        value is not None
        for value in (
            resources.sharing_mode,
            resources.uncapped,
            resources.uncapped_weight,
            resources.shared_processor_pool,
        )
    )


def validate_resource_inputs(resources: LparResources) -> None:
    """Validate caller values without needing a partition or a client."""
    for number in _RESOURCE_NUMBERS:
        value = getattr(resources, number)
        if value is not None and not (math.isfinite(value) and value >= 0):
            raise ValueError(
                f"{number}={value} must be a finite, non-negative number. Nothing was written."
            )
    _validate_sharing_mode(resources.sharing_mode)
    if resources.uncapped is not None and type(resources.uncapped) is not bool:
        raise ValueError("uncapped must be a boolean")
    selector = resources.shared_processor_pool
    if selector is not None and not (
        (type(selector) is int and selector >= 0)
        or (isinstance(selector, str) and selector)
    ):
        raise ValueError(
            "shared_processor_pool must be a nonnegative integer ID or a nonempty exact name"
        )
    weight = resources.uncapped_weight
    if weight is None:
        return
    if type(weight) is not int or not 0 <= weight <= 255:
        raise ValueError("uncapped_weight must be an integer from 0 to 255")
    if resources.sharing_mode is not None and resources.uncapped is not None:
        alias_mode = "uncapped" if resources.uncapped else "capped"
        if resources.sharing_mode != alias_mode:
            raise ValueError(
                "sharing_mode and uncapped must agree when uncapped_weight is supplied"
            )


def reject_update_only_processor_fields(resources: LparResources) -> None:
    if resources.shared_processor_pool is not None:
        raise ValueError(
            "shared_processor_pool is supported only for a partition update"
        )
    if resources.uncapped_weight is not None:
        raise ValueError("uncapped_weight is supported only for a partition update")


def _memory_config(resources: LparResources) -> str:
    fields = (
        ("DesiredMemory", resources.desired_memory),
        ("MaximumMemory", resources.max_memory),
        ("MinimumMemory", resources.min_memory),
    )
    if all(value is None for _, value in fields):
        return ""
    parts = [
        '  <PartitionMemoryConfiguration kb="CUD" kxe="false" schemaVersion="V1_0">',
        "    <Metadata><Atom/></Metadata>",
    ]
    parts.extend(
        f'    <{name} kb="CUD" kxe="false">{value}</{name}>'
        for name, value in fields
        if value is not None
    )
    return "\n".join([*parts, "  </PartitionMemoryConfiguration>"])


def _validate_sharing_mode(value: SharingMode | None) -> None:
    if value is not None and (not isinstance(value, str) or value not in SHARING_MODES):
        raise ValueError(
            f"sharing_mode must be one of: {', '.join(sorted(SHARING_MODES))}"
        )


def _render_units(value: float) -> str:
    return str(int(value) if isinstance(value, float) and value.is_integer() else value)


def _shared_sharing_mode(resources: LparResources) -> str | None:
    return (
        "uncapped"
        if resources.uncapped is True
        else resources.sharing_mode
        or ("capped" if resources.uncapped is False else None)
    )


def shared_vcpu_defaults(resources: LparResources) -> tuple[int, int, int]:
    """Return a shared create's (min, desired, max) vcpus after the mksyscfg defaults."""
    desired = resources.desired_vcpus or 1
    return resources.min_vcpus or 1, desired, resources.max_vcpus or max(desired, 2)


_SHARED_LEVELS = (
    ("min", "--min-procs", "--min-vcpus"),
    ("desired", "--procs", "--vcpus"),
    ("max", "--max-procs", "--max-vcpus"),
)


def shared_units_over_vcpus(resources: LparResources) -> str | None:
    """Describe explicit shared processing units that exceed their level's vcpus.

    A virtual processor uses at most 1.0 processing unit (#1034). Omitted vcpus
    count as :func:`shared_vcpu_defaults`; omitted units are not checked.
    """
    units = (resources.min_procs, resources.desired_procs, resources.max_procs)
    over = [
        f"{level}_procs={value} exceeds {level}_vcpus={vcpus} "
        f"(lower {procs_opt} or raise {vcpus_opt} on the CLI)"
        for (level, procs_opt, vcpus_opt), value, vcpus in zip(
            _SHARED_LEVELS, units, shared_vcpu_defaults(resources), strict=True
        )
        if value is not None and value > vcpus
    ]
    if not over:
        return None
    return (
        "a virtual processor uses at most 1.0 processing unit: "
        + "; ".join(over)
        + ". Omitted vcpus default to min 1, desired 1, max max(desired, 2)."
    )


def _dedicated_processor_body(resources: LparResources) -> list[str]:
    parts = [
        '    <DedicatedProcessorConfiguration kb="CUD" kxe="false" schemaVersion="V1_0">',
        "      <Metadata><Atom/></Metadata>",
    ]
    for name, value in (
        ("DesiredProcessors", resources.desired_procs),
        ("MaximumProcessors", resources.max_procs),
        ("MinimumProcessors", resources.min_procs),
    ):
        if value is not None:
            parts.append(f'      <{name} kb="CUD" kxe="false">{int(value)}</{name}>')
    parts.extend(
        (
            "    </DedicatedProcessorConfiguration>",
            '    <HasDedicatedProcessors kb="CUD" kxe="false">true</HasDedicatedProcessors>',
        )
    )
    if resources.sharing_mode:
        parts.append(
            '    <SharingMode kb="CUD" kxe="false">'
            f"{_REST_SHARING_MODES[resources.sharing_mode]}</SharingMode>"
        )
    return parts


def _shared_processor_body(resources: LparResources) -> list[str]:
    # The V10R3 create refuses a document that does not state the mode (REST0126 proc_mode).
    parts = [
        '    <HasDedicatedProcessors kb="CUD" kxe="false">false</HasDedicatedProcessors>',
        '    <SharedProcessorConfiguration kb="CUD" kxe="false" schemaVersion="V1_0">',
        "      <Metadata><Atom/></Metadata>",
    ]
    # The SharedProcessorConfiguration sequence of the V10R3 XSD; the create refuses an
    # out-of-order element (#1164).
    for name, value in (
        ("DesiredProcessingUnits", resources.desired_procs),
        ("DesiredVirtualProcessors", resources.desired_vcpus),
        ("MaximumProcessingUnits", resources.max_procs),
        ("MaximumVirtualProcessors", resources.max_vcpus),
        ("MinimumProcessingUnits", resources.min_procs),
        ("MinimumVirtualProcessors", resources.min_vcpus),
    ):
        if value is not None:
            parts.append(
                f'      <{name} kb="CUD" kxe="false">{_render_units(value)}</{name}>'
            )
    if resources.uncapped is False:
        parts.append('      <UncappedWeight kb="CUD" kxe="false">0</UncappedWeight>')
    parts.append("    </SharedProcessorConfiguration>")
    mode = _shared_sharing_mode(resources)
    if mode:
        parts.append(
            f'    <SharingMode kb="CUD" kxe="false">{_REST_SHARING_MODES[mode]}</SharingMode>'
        )
    return parts


def _processor_config(resources: LparResources) -> str:
    reject_update_only_processor_fields(resources)
    _validate_sharing_mode(resources.sharing_mode)
    if not any(
        value is not None
        for value in (
            resources.min_procs,
            resources.desired_procs,
            resources.max_procs,
            resources.min_vcpus,
            resources.desired_vcpus,
            resources.max_vcpus,
        )
    ):
        return ""
    if resources.dedicated is not True and (
        refusal := shared_units_over_vcpus(resources)
    ):
        raise ValueError(refusal)
    body = (
        _dedicated_processor_body
        if resources.dedicated is True
        else _shared_processor_body
    )
    return "\n".join(
        [
            '  <PartitionProcessorConfiguration kb="CUD" kxe="false" schemaVersion="V1_0">',
            "    <Metadata><Atom/></Metadata>",
            *body(resources),
            "  </PartitionProcessorConfiguration>",
        ]
    )


@escapes_string_arguments
def build_lpar_document(
    name: str,
    partition_type: PartitionType = "AIX/Linux",
    partition_id: int | None = None,
    resources: LparResources | None = None,
    keylock: Keylock | None = None,
    max_virtual_slots: int | None = None,
) -> str:
    """Build a LogicalPartition document to PUT (create).

    `name` is required; the rest are optional (the HMC supplies defaults).
    `resources` carries the memory/processor fields; None means no resource
    block is emitted. A modify goes through :func:`partition_updates` instead:
    V10R3 rejects a sparse LogicalPartition POST, and ``PartitionType`` is
    create-only.

    ``OperatingSystemType`` is never sent: the schema marks it read-only
    (``kb="ROR"``) and the HMC sets ``AIX/Linux`` itself (#1179). A Virtual
    I/O Server is built by :func:`build_vios_document`.
    keylock: initial keylock position — ``normal`` or ``manual``.
    max_virtual_slots: maximum number of virtual I/O slots.
    """
    validate_partition_type(partition_type)
    return lpar_envelope(
        _partition_body(
            name,
            partition_type,
            partition_id,
            resources,
            keylock,
            max_virtual_slots,
        )
    )


def _partition_body(
    name: str,
    partition_type: PartitionType | Literal["Virtual IO Server"],
    partition_id: int | None = None,
    resources: LparResources | None = None,
    keylock: Keylock | None = None,
    max_virtual_slots: int | None = None,
) -> str:
    """The children of a partition create document, in schema order."""
    validate_keylock(keylock)

    resources = resources or LparResources()

    # Children follow the BasePartition.Group sequence of the live V10R3 schema: the
    # HMC refuses an out-of-order element with REST0001 (#1164).
    body_parts = ["  <Metadata><Atom/></Metadata>"]
    if keylock is not None:
        body_parts.append(
            f'  <KeylockPosition kb="CUD" kxe="false">{keylock}</KeylockPosition>'
        )
    if partition_id is not None:
        body_parts.append(
            f'  <PartitionID kb="COD" kxe="false">{partition_id}</PartitionID>'
        )
    if max_virtual_slots is not None:
        body_parts.extend(
            (
                '  <PartitionIOConfiguration kb="CUD" kxe="false" schemaVersion="V1_0">',
                "    <Metadata><Atom/></Metadata>",
                (
                    f'    <MaximumVirtualIOSlots kb="CUD" kxe="false">{max_virtual_slots}'
                    "</MaximumVirtualIOSlots>"
                ),
                "  </PartitionIOConfiguration>",
            )
        )
    mem = _memory_config(resources)
    if mem:
        body_parts.append(mem)
    body_parts.append(f'  <PartitionName kb="CUR" kxe="false">{name}</PartitionName>')
    proc = _processor_config(resources)
    if proc:
        body_parts.append(proc)
    body_parts.append(
        f'  <PartitionType kb="COD" kxe="false">{partition_type}</PartitionType>'
    )

    return "\n".join(body_parts)


VIOS_DEFAULT_RESOURCES = LparResources(
    min_memory=512,
    desired_memory=4096,
    max_memory=8192,
    desired_vcpus=2,
    min_vcpus=1,
    max_vcpus=4,
    desired_procs=0.5,
    min_procs=0.1,
    max_procs=1.0,
    uncapped=True,
)


@escapes_string_arguments
def build_vios_document(
    name: str,
    resources: LparResources = VIOS_DEFAULT_RESOURCES,
    *,
    max_virtual_slots: int | None = None,
) -> str:
    """Build a VirtualIOServer document for creating a Virtual IO Server.

    Carries the same children as :func:`build_lpar_document` with
    partition_type='Virtual IO Server' and shared-processor defaults for VIOS
    provisioning, under a ``VirtualIOServer`` root: V10R3 refuses a VIOS sent as
    a LogicalPartition with 500 REST0140 (#1214).
    """
    return document_envelope(
        "VirtualIOServer",
        _partition_body(
            name,
            "Virtual IO Server",
            resources=resources,
            max_virtual_slots=max_virtual_slots,
        ),
    )


_PPC = "PartitionProcessorConfiguration"
_RESOURCE_NUMBERS = (
    "min_memory",
    "desired_memory",
    "max_memory",
    "min_procs",
    "desired_procs",
    "max_procs",
    "min_vcpus",
    "desired_vcpus",
    "max_vcpus",
)
_MODE_SWITCH_REFUSAL = (
    "Refusing to switch the partition between dedicated and shared processors: the "
    "partition read carries no configuration for the other mode, so nothing was written. "
    "Omit `dedicated`, or pass the partition's current mode."
)


def _dedicated_updates(resources: LparResources) -> dict[str, str]:
    if resources.uncapped is not None or any(
        value is not None
        for value in (resources.min_vcpus, resources.desired_vcpus, resources.max_vcpus)
    ):
        raise ValueError(
            "Virtual processor counts and capping apply only to a shared-processor "
            "partition; this partition has dedicated processors. Nothing was written."
        )
    fields = (
        ("DesiredProcessors", resources.desired_procs),
        ("MaximumProcessors", resources.max_procs),
        ("MinimumProcessors", resources.min_procs),
    )
    for name, value in fields:
        if value is not None and not float(value).is_integer():
            raise ValueError(
                f"A dedicated-processor partition takes whole CPUs; {name}={value} is not "
                "a whole number. Nothing was written."
            )
    config = f"{_PPC}/DedicatedProcessorConfiguration"
    return {
        f"{config}/{name}": str(int(value))
        for name, value in fields
        if value is not None
    }


def _shared_updates(resources: LparResources) -> dict[str, str]:
    config = f"{_PPC}/SharedProcessorConfiguration"
    units = (
        ("DesiredProcessingUnits", resources.desired_procs),
        ("MaximumProcessingUnits", resources.max_procs),
        ("MinimumProcessingUnits", resources.min_procs),
    )
    vcpus = (
        ("DesiredVirtualProcessors", resources.desired_vcpus),
        ("MaximumVirtualProcessors", resources.max_vcpus),
        ("MinimumVirtualProcessors", resources.min_vcpus),
    )
    updates = {
        f"{config}/{name}": _render_units(v) for name, v in units if v is not None
    }
    updates |= {f"{config}/{name}": str(v) for name, v in vcpus if v is not None}
    return updates


def exact_partition_path(lpar: ET.Element, path: str) -> ET.Element | None:
    node = lpar
    for part in path.split("/"):
        matches = [child for child in node if localname(child.tag) == part]
        if not matches:
            return None
        if len(matches) != 1 or matches[0].tag != f"{{{UOM_NS}}}{part}":
            raise HMCError(f"Ambiguous or wrong-namespace partition path {path}")
        node = matches[0]
    return node


def _sharing_scalar(lpar: ET.Element, path: str) -> str | None:
    """Read one exact UOM scalar; ambiguous structure is never a value."""
    if lpar.tag != f"{{{UOM_NS}}}LogicalPartition":
        raise ValueError("Expected a UOM LogicalPartition document")
    node = lpar
    for part in path.split("/"):
        matches = [child for child in node if child.tag.rsplit("}", 1)[-1] == part]
        if not matches:
            return None
        if len(matches) != 1 or matches[0].tag != f"{{{UOM_NS}}}{part}":
            raise ValueError(f"Ambiguous or wrong-namespace partition path {path}")
        node = matches[0]
    if len(node):
        raise ValueError(f"Expected a scalar partition path {path}")
    return node.text if node.text is not None else ""


def _sharing_context(lpar: ET.Element, prefix: str) -> tuple[bool, str]:
    flag_name = f"{prefix}HasDedicatedProcessors"
    flag = _sharing_scalar(lpar, f"{_PPC}/{flag_name}")
    if flag not in {"true", "false"}:
        raise ValueError(f"{flag_name} must be present and strictly true or false")
    dedicated = flag == "true"
    mode_name = f"{prefix}SharingMode"
    mode = _sharing_scalar(lpar, f"{_PPC}/{mode_name}")
    allowed = (
        set(_REST_SHARING_MODES.values()) - {"capped", "uncapped"}
        if dedicated
        else {"capped", "uncapped"}
    )
    if mode not in allowed:
        context = "dedicated" if dedicated else "shared"
        raise ValueError(
            f"{mode_name} is not a valid mode for the observed {context} processor context"
        )
    assert mode is not None
    return dedicated, mode


def _sharing_branch(lpar: ET.Element, prefix: str) -> dict[str, Any] | None:
    try:
        dedicated, mode = _sharing_context(lpar, prefix)
    except ValueError:
        return None
    path = (
        f"{_PPC}/CurrentSharedProcessorConfiguration/{prefix}UncappedWeight"
        if prefix
        else f"{_PPC}/SharedProcessorConfiguration/UncappedWeight"
    )
    raw = None
    try:
        raw = _sharing_scalar(lpar, path)
        status = "missing" if raw is None else "malformed"
        weight = None
        if raw is not None and raw.isascii() and raw.isdecimal() and int(raw) <= 255:
            weight, status = int(raw), "valid"
    except ValueError:
        weight, status = None, "malformed"
    if dedicated or mode == "capped":
        weight, status = None, "inapplicable"
    return {
        "dedicated": dedicated,
        "mode": mode,
        "weight": weight,
        "weight_status": status,
        "raw_weight": raw,
    }


def sharing_observation(
    lpar: ET.Element, paths: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Extract independent branches, preserving valid evidence beside unavailable fields.

    Identity ambiguity invalidates the document. Branch ambiguity is unavailable;
    a malformed applicable weight retains its status without inventing a value.
    The caller checks this document's UUID against the selected partition.
    """
    identity = _sharing_scalar(lpar, "Metadata/Atom/AtomID")
    if identity is None:
        raise ValueError("LogicalPartition has no UUID")
    try:
        UUID(identity)
    except ValueError as exc:
        raise ValueError("LogicalPartition has a malformed UUID") from exc
    requested = {}
    for path in paths:
        try:
            requested[path] = _sharing_scalar(lpar, path)
        except ValueError:
            requested[path] = None
    return {
        "uuid": identity,
        "configured": _sharing_branch(lpar, ""),
        "current": _sharing_branch(lpar, "Current"),
        "runtime": _sharing_branch(lpar, "Runtime"),
        "requested": requested,
    }


def validate_sharing_update(
    lpar: ET.Element, resources: LparResources
) -> tuple[bool, str | None]:
    """Return actual dedicated context and effective REST mode, not requested edits.

    Weight-only returns the existing uncapped mode. Quantity-only retains the
    legacy configured-flag/caller fallback and returns no sharing mode.
    """
    validate_resource_inputs(resources)
    if not has_sharing_change(resources):
        current = lpar.findtext(
            f"{{{UOM_NS}}}{_PPC}/{{{UOM_NS}}}HasDedicatedProcessors"
        )
        dedicated = (
            current == "true" if current is not None else bool(resources.dedicated)
        )
        mode = None
    else:
        dedicated, existing = _sharing_context(lpar, "")
        current_dedicated, current_mode = _sharing_context(lpar, "Current")
        if dedicated != current_dedicated:
            raise ValueError(
                "Configured and current dedicated processor flags disagree"
            )
        if existing != current_mode:
            raise ValueError("Configured and CurrentSharingMode disagree")
        mode = _shared_sharing_mode(resources)
        if dedicated:
            if resources.shared_processor_pool is not None:
                raise ValueError(
                    "Pool assignment requires a shared-processor partition"
                )
            if resources.uncapped is not None or resources.uncapped_weight is not None:
                raise ValueError(
                    "Capping and uncapped_weight apply only to a shared-processor partition"
                )
            if mode not in set(_REST_SHARING_MODES) - {"capped", "uncapped"}:
                raise ValueError(
                    "The requested sharing mode does not apply to dedicated processors"
                )
        elif mode is not None and mode not in {"capped", "uncapped"}:
            raise ValueError(
                "The requested sharing mode does not apply to shared processors"
            )
        mode = _REST_SHARING_MODES[mode] if mode is not None else existing
        if resources.uncapped_weight is not None and mode != "uncapped":
            raise ValueError(
                "uncapped_weight requires uncapped mode; request explicit uncapping"
            )
    if resources.dedicated is not None and resources.dedicated != dedicated:
        raise ValueError(_MODE_SWITCH_REFUSAL)
    return dedicated, mode


def _processor_updates(lpar: ET.Element, resources: LparResources) -> dict[str, str]:
    dedicated, _ = validate_sharing_update(lpar, resources)
    if dedicated:
        updates = _dedicated_updates(resources)
        mode = resources.sharing_mode
    else:
        updates = _shared_updates(resources)
        mode = _shared_sharing_mode(resources)
    if mode:
        updates[f"{_PPC}/SharingMode"] = _REST_SHARING_MODES[mode]
    if resources.uncapped_weight is not None:
        updates[f"{_PPC}/SharedProcessorConfiguration/UncappedWeight"] = str(
            resources.uncapped_weight
        )
    if resources.shared_processor_pool is not None:
        if type(resources.shared_processor_pool) is not int:
            raise ValueError(
                "Resolve the shared processor pool name before editing the partition"
            )
        updates[f"{_PPC}/SharedProcessorConfiguration/SharedProcessorPoolID"] = str(
            resources.shared_processor_pool
        )
    if updates:
        updates[f"{_PPC}/HasDedicatedProcessors"] = str(dedicated).lower()
    return updates


def partition_updates(
    lpar: ET.Element,
    *,
    name: str | None = None,
    resources: LparResources | None = None,
) -> dict[str, str]:
    """Map a rename or resource change to the partition elements it sets.

    Returns element text keyed by a slash path relative to *lpar*, the
    ``LogicalPartition`` element of a whole-partition read, for
    ``HMCClient.update_logical_partition``. Processor paths follow the
    partition's current mode (``HasDedicatedProcessors``); a requested
    ``dedicated`` value that differs from it raises ``ValueError``, because
    switching needs a configuration element the read does not carry.
    An explicit ``uncapped_weight`` writes only the configured shared weight;
    mode-only transitions leave any HMC weight side effect to observation.
    """
    resources = resources or LparResources()
    validate_resource_inputs(resources)
    memory = (
        ("DesiredMemory", resources.desired_memory),
        ("MaximumMemory", resources.max_memory),
        ("MinimumMemory", resources.min_memory),
    )
    updates = {} if name is None else {"PartitionName": name}
    updates |= {
        f"PartitionMemoryConfiguration/{field_name}": str(value)
        for field_name, value in memory
        if value is not None
    }
    return updates | _processor_updates(lpar, resources)


@dataclass(frozen=True, slots=True)
class PartitionCreationSpec:
    """Partition creation fields shared by LPAR, VIOS, and native mksyscfg paths."""

    name: str
    environment: Literal["AIX/Linux", "OS400", "Virtual IO Server"] = "AIX/Linux"
    resources: LparResources = field(default_factory=LparResources)
    partition_id: int | None = None
    max_virtual_slots: int | None = None
    profile_name: str | None = DEFAULT_PROFILE_NAME
    settings: LparSettings = field(default_factory=LparSettings)
    reporting_settings: LparReportingSettings = field(
        default_factory=LparReportingSettings
    )
    vtpm_settings: LparVtpmSettings = field(default_factory=LparVtpmSettings)
    security_policy: LparSecurityPolicy = field(default_factory=LparSecurityPolicy)
    physical_io: LparPhysicalIO = field(default_factory=LparPhysicalIO)
    creation_sriov: tuple[SriovLogicalPortAssignment, ...] = ()
    hardware_mem_encryption: bool | None = None
    hardware_mem_expansion: bool | None = None
    memory_layout: LparMemoryLayout = field(default_factory=LparMemoryLayout)
    virtual_serial_adapters: tuple[VirtualSerialAdapter, ...] = ()
    creation_memory: LparCreationMemory = field(default_factory=LparCreationMemory)
    affinity_group_id: AffinityGroupID | None = None
    start_settings: LparStartSettings = field(default_factory=LparStartSettings)
    virtual_scsi_adapters: tuple[VirtualScsiClientAdapter, ...] = ()
