"""Typed inventory observations for hmcpctl.api."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Literal
from urllib.parse import quote
from xml.etree.ElementTree import Element  # nosec B405 -- type annotation only

import httpx

from hmcpctl._api_xml import (
    created_document,
    flatten,
    observed_document,
    observed_entry,
    observed_feed,
    scalar,
)
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client._response_text import diagnostic
from hmcpctl.client.client_contracts import reject_over_long_path_value
from hmcpctl.client.client_profiles import (
    _profile_fields,
    _validate_parent,
    profile_path,
)
from hmcpctl.client.client_resolution import (
    require_absence_provable,
    require_operating_system,
    summary_for,
    system_operating,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import _one as optional_element
from hmcpctl.client.discovery import _scalar as optional_scalar
from hmcpctl.client.volume_group_inventory import (
    _ATOM,
    _UOM,
    _check_links,
    _path,
    _reference,
    _scalar,
)
from hmcpctl.client.volume_group_lifecycle import parent_system
from hmcpctl.discovery_limits import MAX_PARENT_DISCOVERY_SYSTEMS
from hmcpctl.documents import partition_profile
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.operations.inventory import capacity
from hmcpctl.operations.inventory.capacity import CapacitySummary
from hmcpctl.operations.lpar import boot_order, ownership
from hmcpctl.operations.lpar.profiles import core as profile_inventory
from hmcpctl.operations.partition_state import PARTITION_STATES, PartitionState
from hmcpctl.operations.systems import fleet
from hmcpctl.operations.systems.fleet import UnreadableSystem
from hmcpctl.resource_identity import (
    ResourceNotFoundError,
    guard_partition,
    optional_system_selector,
    resolve_system_uuid,
    summary_matching,
)
from hmcpctl.ssh import profiles, refcodes
from hmcpctl.ssh.install import validate_hmc_name
from hmcpctl.xmlutil import ATOM_NS, leaf_text, require_element_content

_SSH_OUTPUT_BYTES = 1 << 20


@dataclass(frozen=True)
class ResourceSnapshot:
    uuid: str | None
    name: str | None
    state: str | None
    raw: Mapping[str, object]
    system_uuid: str | None = None
    default_profile: PartitionProfileIdentity | None = None
    profile_source: Literal["ok", "unavailable", "not_applicable"] = "not_applicable"


@dataclass(frozen=True)
class PartitionProfileIdentity:
    uuid: str
    name: str
    lpar_uuid: str


@dataclass(frozen=True)
class ResourceListing:
    entries: tuple[ResourceSnapshot, ...]
    unreadable_systems: tuple[UnreadableSystem, ...]


@dataclass(frozen=True)
class OwnershipEntry:
    lpar_name: str | None
    lpar_uuid: str | None
    description: str | None
    owned: bool
    owner: str | None
    unparsed: bool
    caller_token: str | None = None
    system_uuid: str | None = None


@dataclass(frozen=True)
class OwnershipListing:
    entries: tuple[OwnershipEntry, ...]
    unreadable_systems: tuple[UnreadableSystem, ...]


@dataclass(frozen=True)
class RefcodeSource:
    notation: str
    applicability: str
    url: str
    pdf_pages: tuple[int, ...]


@dataclass(frozen=True)
class RefcodeObservation:
    lpar_name: str
    time_stamp: str
    refcode: str
    definition: str | None
    definition_source: RefcodeSource | None


@dataclass(frozen=True)
class LparState:
    value: str | None


@dataclass(frozen=True)
class LparDescription:
    value: str


@dataclass(frozen=True)
class BootOrder:
    lpar_uuid: str
    lpar_name: str | None
    pending_boot_string: str | None
    boot_device_list: str | None
    last_booted_device_string: str | None


def _text(value: object) -> str | None:
    text = leaf_text(value)
    return text if isinstance(text, str) and text.strip() else None


def _resource(entry: dict[str, Any]) -> dict[str, Any]:
    resource = entry.get("Resource")
    if not isinstance(resource, dict):
        raise HMCError("Malformed inventory resource. Refresh the selected resource.")
    return resource


def _inventory_entry(
    entry: Element | None, node: Element, field: str
) -> dict[str, Any]:
    """Validate supplied identity text before flattening strips padding."""
    try:
        if (
            entry is not None
            and (identifier := scalar(entry, "id", ATOM_NS)) is not None
        ):
            resource_uuid_key(identifier.removeprefix("urn:uuid:"))
        for path in ("Metadata/Atom/AtomID", field):
            if optional_element(node, UOM_NS, path) is not None:
                resource_uuid_key(scalar(node, path))
    except ValueError as error:
        raise HMCError("Conflicting inventory identity. Refresh inventory.") from error
    return flatten(entry, node)


def _check_identity(resource: dict[str, Any], uuid: str | None, field: str) -> None:
    metadata = resource.get("Metadata", {})
    atom = metadata.get("Atom") if isinstance(metadata, dict) else None
    if isinstance(metadata, list) or isinstance(atom, list):
        raise HMCError("Ambiguous resource metadata. Refresh inventory.")
    observed = []
    if isinstance(atom, dict) and "AtomID" in atom:
        observed.append(_text(atom["AtomID"]))
    if field in resource:
        observed.append(_text(resource[field]))
    try:
        conflict = any(
            resource_uuid_key(value) != resource_uuid_key(uuid) for value in observed
        )
    except ValueError as error:
        raise HMCError("Conflicting inventory identity. Refresh inventory.") from error
    if conflict:
        raise HMCError("Conflicting inventory identity. Refresh inventory.")


async def _system_document(
    hmc: HMCClient, uuid: str
) -> tuple[Element | None, Element] | None:
    path = f"/rest/api/uom/ManagedSystem/{uuid}"
    headers = hmc._uom_headers("ManagedSystem")
    response = await hmc._request_with_uuid_path_arguments(
        "GET", path, uuid_path_arguments={"system_uuid": uuid}, headers=headers
    )
    if response.status_code == 500 and "Nested path contains null property" in (
        diagnostic(response) or ""
    ):
        # ADR 0138 uses the alternate name endpoint for this failure only.
        try:
            name = await _system_name(hmc, uuid)
            reject_over_long_path_value("property_value", name)
        except ValueError as error:
            raise HMCError(
                "Cannot resolve a unique fallback system name.", 500
            ) from error
        path = (
            f"/rest/api/uom/ManagedSystem/search/(SystemName=={quote(name, safe='')})"
        )
        response = await hmc._request("GET", path, headers=headers)
        result = observed_document(response, path, {_UOM + "ManagedSystem"})
        if result is None or scalar(result[1], "SystemName") != name:
            raise HMCError(
                "Managed-system fallback did not confirm the selected name.", 500
            )
        return result
    return observed_document(response, path, {_UOM + "ManagedSystem"})


async def _system_snapshot(hmc: HMCClient, summary: object) -> ResourceSnapshot:
    entry = fleet.sparse_system_entry(summary)
    try:
        if isinstance(summary, dict) and fleet.unreadable_system(summary) is None:
            uuid = summary["UUID"]
            result = await _system_document(hmc, uuid)
            if result is None:
                raise HMCError(
                    f"Managed system {uuid} is operating but returned an empty detail "
                    "reply. Refresh inventory. If it repeats, check the system's HMC "
                    "connection."
                )
            element, node = result
            if element is not None:
                _check_links(
                    element,
                    {f"/rest/api/uom/ManagedSystem/{resource_uuid_key(uuid)}"},
                    hmc._rest_base_url,
                )
            entry = _managed_entry(element, node, uuid)
    except ValueError as error:
        raise HMCError(
            "Ambiguous managed-system response. Refresh inventory."
        ) from error
    resource = _resource(entry)
    observed = entry.get("UUID")
    return ResourceSnapshot(
        observed if isinstance(observed, str) and is_uuid(observed) else None,
        _text(resource.get("SystemName")),
        _text(resource.get("State")),
        entry,
    )


def _managed_entry(element: Element | None, node: Element, uuid: str) -> dict[str, Any]:
    for path in (
        "SystemName",
        "State",
        "SystemUUID",
        "Metadata/Atom/AtomID",
        "AssociatedSystemMemoryConfiguration/ConfigurableSystemMemory",
        "AssociatedSystemMemoryConfiguration/CurrentAvailableSystemMemory",
        "AssociatedSystemProcessorConfiguration/ConfigurableSystemProcessorUnits",
        "AssociatedSystemProcessorConfiguration/CurrentAvailableSystemProcessorUnits",
    ):
        scalar(node, path)
    entry = _inventory_entry(element, node, "SystemUUID")
    observed = (
        entry["UUID"]
        or scalar(node, "Metadata/Atom/AtomID")
        or scalar(node, "SystemUUID")
    )
    if (
        not observed
        or not is_uuid(observed)
        or resource_uuid_key(observed) != resource_uuid_key(uuid)
    ):
        raise HMCError(
            "Managed system differs from the selected summary. Refresh inventory."
        )
    _check_identity(_resource(entry), observed, "SystemUUID")
    return {**entry, "UUID": observed}


async def list_systems(
    hmc: HMCClient, state: str | None = None
) -> tuple[ResourceSnapshot, ...]:
    """List observed systems, including sparse entries for disconnected systems."""
    result = []
    for summary in await _summaries(hmc, expand=True):
        if state is None or (
            isinstance(summary, dict) and summary.get("State") == state
        ):
            result.append(await _system_snapshot(hmc, summary))
    return tuple(result)


async def get_system(
    hmc: HMCClient, system_name_or_uuid: str
) -> ResourceSnapshot | None:
    """Look up a managed system by exact name or UUID."""
    summary = _select_system_summary(await _summaries(hmc), system_name_or_uuid)
    if summary is None:
        return None
    row = await _system_snapshot(hmc, summary)
    if not is_uuid(system_name_or_uuid) and row.name != system_name_or_uuid:
        raise HMCError("Managed system name changed. Refresh inventory.")
    return row


async def _capacity(hmc: HMCClient, summary: dict[str, Any]) -> CapacitySummary:
    system = await _system_snapshot(hmc, summary)
    if not system_operating(system.state):
        raise HMCError("Capacity requires an operating system. Refresh inventory.")
    if not system.name or not system.uuid:
        raise HMCError("Capacity requires a named managed system. Refresh inventory.")
    entry = dict(system.raw)
    entry["Resource"] = {**_resource(entry), "SystemName": system.name}
    partitions = await _partitions(hmc, system.uuid, "LogicalPartition")
    if any(row.state is None for row, _ in partitions):
        raise HMCError("Cannot count running partitions without PartitionState.")
    states = [{"Resource": {"PartitionState": row.state}} for row, _ in partitions]
    return capacity.calculate_system_capacity(entry, states)


async def fetch_capacity_report(hmc: HMCClient) -> tuple[CapacitySummary, ...]:
    """Read current system capacity, including hypervisor and VIOS usage."""
    rows = []
    for summary in await _summaries(hmc, expand=True):
        if fleet.unreadable_system(summary) is None:
            rows.append(await _capacity(hmc, summary))
    if not rows:
        raise HMCError(
            "No managed system reported capacity. Check inventory before placement."
        )
    for row in rows:
        processors = (
            row.total_proc_units,
            row.assigned_proc_units,
            row.free_proc_units,
        )
        memory = (row.total_memory_mib, row.assigned_memory_mib, row.free_memory_mib)
        if (
            row.free_proc_units > row.total_proc_units
            or min(memory) < 0
            or any(not math.isfinite(n) or n < 0 for n in processors)
        ):
            raise ValueError(
                f"Invalid capacity for {row.system_uuid!r}. Inspect totals and availability."
            )
    return tuple(rows)


async def _summaries(hmc: HMCClient, *, expand: bool = False) -> list[Any]:
    rows = await hmc._system_summaries(require_complete=True)
    if expand and len(rows) > MAX_PARENT_DISCOVERY_SYSTEMS:
        raise HMCError(
            f"Received {len(rows)} system summaries, above the per-HMC limit "
            f"of {MAX_PARENT_DISCOVERY_SYSTEMS}. Check inventory or use get_system."
        )
    for row in rows:
        if isinstance(row, dict) and any(
            row.get(key) is not None and not isinstance(row[key], str)
            for key in ("UUID", "SystemName", "State", "StateDetail")
        ):
            raise HMCError("Invalid managed system summary fields. Refresh inventory.")
    ids = [
        resource_uuid_key(uuid)
        for row in rows
        if isinstance(row, dict)
        and isinstance(uuid := row.get("UUID"), str)
        and is_uuid(uuid)
    ]
    if len(ids) != len(set(ids)):
        raise HMCError(
            "Duplicate managed system identity. Refresh the complete inventory."
        )
    return rows


def _select_system_summary(rows: list[Any], selector: str) -> dict[str, Any] | None:
    # Identical placeholders cannot prove two rows describe the same system.
    if (
        not is_uuid(selector)
        and sum(
            1
            for row in rows
            if isinstance(row, dict) and row.get("SystemName") == selector
        )
        > 1
    ):
        raise ValueError(
            f"Ambiguous managed-system name {selector!r}. Use a valid UUID."
        )
    return summary_matching(rows, selector)


async def _system_uuid(hmc: HMCClient, selector: str) -> str:
    if not is_uuid(selector):
        summary = _select_system_summary(await _summaries(hmc), selector)
        if not summary or not is_uuid(summary["UUID"]):
            raise ResourceNotFoundError(
                "managed system",
                selector,
                f"No identified managed system named {selector!r}. Check list_systems.",
            )
        selector = summary["UUID"]
    return await resolve_system_uuid(hmc, selector)


def _requested_system_name(selector: str | None) -> str | None:
    value = optional_system_selector(selector)
    return None if value is None or is_uuid(value) else value


async def _system_name(
    hmc: HMCClient, selector: str, *, expected_name: str | None = None
) -> str:
    summaries = await _summaries(hmc)
    summary = _select_system_summary(summaries, selector)
    name = _text(summary.get("SystemName")) if summary else None
    if not name or is_uuid(name) or _select_system_summary(summaries, name) != summary:
        raise ResourceNotFoundError(
            "managed system",
            selector,
            f"No unique system name for {selector!r}. Check list_systems.",
        )
    if expected_name is not None and name != expected_name:
        raise HMCError(
            f"Managed system {selector} no longer matches {expected_name!r}. Refresh inventory."
        )
    return name


async def _scope(hmc: HMCClient, system: str | None) -> str | None:
    selector = optional_system_selector(system)
    return await _system_uuid(hmc, selector) if selector is not None else None


async def _systems(
    hmc: HMCClient, system: str | None
) -> tuple[list[str], list[UnreadableSystem] | None]:
    """Only an unscoped listing can report omissions while reading children."""
    resolved = await _scope(hmc, system)
    if resolved is not None:
        return [resolved], None
    systems = await _summaries(hmc)
    fleet._refuse_oversized(systems, "partitions")
    readable = []
    skipped = []
    for summary in systems:
        omission = fleet.unreadable_system(summary)
        if omission is None:
            readable.append(summary["UUID"])
        else:
            if omission.system_uuid and not is_uuid(omission.system_uuid):
                omission = replace(omission, system_uuid=None)
            skipped.append(omission)
    return readable, skipped


def _parent(
    resource: dict[str, Any], system: str | None, base_url: str, *, plain: bool = False
) -> str | None:
    if "AssociatedManagedSystem" not in resource:
        return system
    link = resource["AssociatedManagedSystem"]
    try:
        parent = parent_system(resource, plain=plain)
        path = _reference(link["href"], base_url, "", plain=plain)
    except ValueError as error:
        raise HMCError(
            "Invalid partition parent reference. Refresh inventory."
        ) from error
    if (
        path != f"/rest/api/uom/ManagedSystem/{parent}"
        or link.get("rel") != "related"
        or (system is not None and parent != resource_uuid_key(system))
    ):
        raise HMCError(
            "Partition parent differs from its requested system. Refresh inventory."
        )
    return parent


def _partition(
    hmc: HMCClient,
    entry: dict[str, Any],
    system: str | None,
    selector: str | None = None,
    *,
    plain: bool = False,
) -> ResourceSnapshot:
    """VIOS readers pass ``plain=True`` to refuse a damaged parent link."""
    uuid = _text(entry.get("UUID"))
    if uuid is not None and not is_uuid(uuid):
        raise HMCError("Invalid partition UUID. Refresh inventory.")
    if (
        selector is not None
        and is_uuid(selector)
        and (uuid is None or resource_uuid_key(uuid) != resource_uuid_key(selector))
    ):
        raise HMCError(
            "Partition does not match the requested UUID. Refresh inventory."
        )
    resource = _resource(entry)
    _check_identity(resource, uuid, "PartitionUUID")
    if (
        selector is not None
        and not is_uuid(selector)
        and _text(resource.get("PartitionName")) != selector
    ):
        raise HMCError("Partition name differs from the selector. Refresh inventory.")
    system = _parent(resource, system, hmc._rest_base_url, plain=plain)
    return ResourceSnapshot(
        uuid,
        _text(resource.get("PartitionName")),
        _text(resource.get("PartitionState")),
        entry,
        system,
    )


def _check_partition_resource(resource: Element) -> None:
    for field in ("PartitionUUID", "Metadata/Atom/AtomID"):
        optional_scalar(resource, UOM_NS, field)
    for path in (
        "PartitionName",
        "Description",
        "PartitionState",
        "BootListInformation/BootDeviceList",
        "BootListInformation/LastBootedDeviceString",
        "BootListInformation/PendingBootString",
    ):
        scalar(resource, path)
    parent = optional_element(resource, UOM_NS, "AssociatedManagedSystem")
    if parent is not None and (
        len(parent)
        or (parent.text or "").strip()
        or not parent.get("href")
        or parent.get("rel") != "related"
    ):
        raise ValueError("Invalid partition parent")


def _checked_links(
    element: Element, row: ResourceSnapshot, kind: str, request: str
) -> None:
    paths = set()
    if row.uuid:
        suffix = f"{kind}/{resource_uuid_key(row.uuid)}"
        paths.add(f"/rest/api/uom/{suffix}")
        if row.system_uuid:
            paths.add(
                f"/rest/api/uom/ManagedSystem/{resource_uuid_key(row.system_uuid)}/{suffix}"
            )
    try:
        _check_links(element, paths, request, plain=kind == "VirtualIOServer")
    except ValueError as error:
        raise HMCError(f"Invalid {kind} SELF reference. Refresh inventory.") from error


_Partition = tuple[ResourceSnapshot, Element]


async def _partition_documents(
    hmc: HMCClient,
    uuid: str | None,
    kind: str,
    *,
    name: str | None = None,
    require_body: bool = False,
) -> list[tuple[Element, Element]]:
    arguments = {}
    if uuid is not None:
        path = f"/rest/api/uom/ManagedSystem/{uuid}/{kind}"
        arguments["system_uuid"] = uuid
    elif name is not None:
        reject_over_long_path_value("property_value", name)
        path = f"/rest/api/uom/{kind}/search/(PartitionName=={quote(name, safe='')})"
    else:
        raise ValueError("Partition reads require a system or an exact name.")
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments=arguments,
        headers=hmc._uom_headers(kind),
    )
    return observed_feed(response, path, _UOM + kind, require_body=require_body)


async def _check_empty_feed(
    hmc: HMCClient, uuid: str, kind: str, omitted: list[UnreadableSystem] | None
) -> None:
    if omitted is None:
        await require_operating_system(partial(_summaries, hmc), uuid, kind)
        return
    # ADR 0197: quick/All can confirm a disconnect between the two reads.
    current = summary_for(await _summaries(hmc), uuid)
    omission = fleet.unreadable_system(current)
    if omission is None:
        return
    if omission.state is None:
        raise HMCError(
            f"Cannot confirm system {uuid} state for an empty {kind} feed. Refresh inventory."
        )
    omitted.append(omission)


async def _partitions(
    hmc: HMCClient,
    uuid: str | None,
    kind: str,
    *,
    name: str | None = None,
    omitted: list[UnreadableSystem] | None = None,
    require_body: bool = False,
) -> tuple[_Partition, ...]:
    entries = await _partition_documents(
        hmc, uuid, kind, name=name, require_body=require_body
    )
    if not entries:
        if uuid is not None:
            await _check_empty_feed(hmc, uuid, kind, omitted)
        elif name is not None:
            await require_absence_provable(partial(_summaries, hmc), kind, name)
    return _partition_rows(hmc, entries, uuid, name, kind)


def _partition_rows(
    hmc: HMCClient,
    entries: list[tuple[Element, Element]],
    uuid: str | None,
    name: str | None,
    kind: str,
) -> tuple[_Partition, ...]:
    rows = []
    for element, resource in entries:
        try:
            _check_partition_resource(resource)
        except ValueError as error:
            raise HMCError(
                "Ambiguous partition resource. Refresh inventory."
            ) from error
        entry = _inventory_entry(element, resource, "PartitionUUID")
        row = _partition(hmc, entry, uuid, name, plain=kind == "VirtualIOServer")
        _checked_links(element, row, kind, hmc._rest_base_url)
        rows.append((row, resource))
    ids = [resource_uuid_key(row.uuid) for row, _ in rows if row.uuid]
    if len(set(ids)) != len(ids):
        raise HMCError(f"Duplicate identity in {kind} inventory.")
    return tuple(rows)


async def _list_partitions(
    hmc: HMCClient, system: str | None, state: PartitionState | None, *, vios: bool
) -> ResourceListing:
    if state is not None and state not in PARTITION_STATES:
        raise ValueError(
            f"Invalid state {state!r}. Expected one of {sorted(PARTITION_STATES)}"
        )
    systems, omitted = await _systems(hmc, system)
    kind = "VirtualIOServer" if vios else "LogicalPartition"
    entries = []
    for uuid in systems:
        for snapshot, _ in await _partitions(hmc, uuid, kind, omitted=omitted):
            if state is not None and snapshot.state is None:
                raise HMCError(f"Cannot filter {kind} without PartitionState.")
            if state is None or snapshot.state == state:
                entries.append(snapshot)
    return ResourceListing(tuple(entries), tuple(omitted or ()))


async def list_lpars(
    hmc: HMCClient,
    system_name_or_uuid: str | None = None,
    state: PartitionState | None = None,
) -> ResourceListing:
    """List logical partitions and explicit fleet omissions."""
    return await _list_partitions(hmc, system_name_or_uuid, state, vios=False)


async def list_vios(
    hmc: HMCClient,
    system_name_or_uuid: str | None = None,
    state: PartitionState | None = None,
) -> ResourceListing:
    """List virtual I/O servers and explicit fleet omissions."""
    return await _list_partitions(hmc, system_name_or_uuid, state, vios=True)


def _profile_identity(
    hmc: HMCClient,
    entry: Element,
    node: Element,
    parent: str,
    system: str,
    *,
    require_parent: bool,
) -> str:
    identifier = _scalar(entry, _ATOM + "id")
    if scalar(entry, "id", ATOM_NS) != identifier:
        raise ValueError("Expected an exact profile identifier")
    uuid = identifier.removeprefix("urn:uuid:")
    identity = scalar(node, "Metadata/Atom/AtomID")
    if not is_uuid(uuid) or (
        identity is not None and resource_uuid_key(identity) != resource_uuid_key(uuid)
    ):
        raise ValueError("Conflicting profile identity")
    path = _path(profile_path("LogicalPartition", parent, uuid))
    scoped = path.replace("/uom/", f"/uom/ManagedSystem/{resource_uuid_key(system)}/")
    _check_links(entry, {path, scoped}, hmc._rest_base_url)
    association = optional_element(node, UOM_NS, "AssociatedPartition")
    if association is None and require_parent:
        raise ValueError("Missing contained profile parent")
    if association is not None:
        require_element_content(association)
        for link in association:
            require_element_content(link)
            if len(link):
                raise ValueError("Nested profile association")
        _validate_parent(
            hmc, node, "LogicalPartition", parent, system, origin=hmc._rest_base_url
        )
    return uuid


async def _profile_names(hmc: HMCClient, parent: str, system: str) -> dict[str, str]:
    profiles = await _contained_profiles(hmc, parent, system)
    return {name: record[0] for name, record in profiles.items()}


async def _contained_profiles(
    hmc: HMCClient, parent: str, system: str, *, require_body: bool = False
) -> dict[str, tuple[str, Element]]:
    path = profile_path("LogicalPartition", parent)
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"partition_uuid": parent},
        headers=hmc._uom_headers("LogicalPartitionProfile"),
    )
    tag = _UOM + "LogicalPartitionProfile"
    rows = observed_feed(response, path, tag, require_body=require_body)
    if len(rows) > profile_inventory._MAX_PROFILES:
        raise ValueError("Profile inventory exceeds its entry limit")
    ids = []
    for entry, node in rows:
        partition_profile._validate_profile_bounds(node)
        ids.append(
            _profile_identity(hmc, entry, node, parent, system, require_parent=False)
        )
    if len({resource_uuid_key(uuid) for uuid in ids}) != len(ids):
        raise ValueError("Duplicate profile UUID")
    # The shared inventory limit measures serialized rows, including vendor fields.
    profile_inventory._check_profile_envelope(
        [flatten(entry, node) for entry, node in rows]
    )
    names = {}
    size = 0
    for uuid, (_, node) in zip(ids, rows, strict=True):
        path = profile_path("LogicalPartition", parent, uuid)
        detail = await hmc._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments={"partition_uuid": parent, "profile_uuid": uuid},
            headers={"Accept": "*/*"},
        )
        atom, profile, length = observed_entry(
            detail,
            path,
            tag,
            max_bytes=min(
                partition_profile._MAX_PROFILE_BYTES,
                hmc.config.max_response_bytes - size,
            ),
        )
        size += length
        partition_profile._validate_profile_structure(profile)
        observed = _profile_identity(
            hmc, atom, profile, parent, system, require_parent=True
        )
        if resource_uuid_key(observed) != resource_uuid_key(uuid):
            raise ValueError("Conflicting contained profile")
        name, _ = _profile_fields(profile)
        if name in names:
            raise ValueError("Ambiguous profile inventory")
        if (
            scalar(node, "ProfileName") not in {None, name}
            or scalar(profile, "ProfileName") != name
        ):
            raise ValueError("Profile name differs between feed and detail")
        names[name] = (uuid, profile)
    return names


async def _profile_parent(hmc: HMCClient, uuid: str, system: str) -> bool:
    kind = "LogicalPartition"
    entries = await _partition_documents(hmc, system, kind)
    try:
        rows = _partition_rows(hmc, entries, system, None, kind)
    except HMCError:
        # Only local evidence is optional. Request and session errors must propagate.
        return False
    key = resource_uuid_key(uuid)
    return any(
        row.uuid is not None and resource_uuid_key(row.uuid) == key for row, _ in rows
    )


async def _profile(
    hmc: HMCClient, row: ResourceSnapshot, name: str | None
) -> PartitionProfileIdentity | None:
    if not name or not row.uuid or not row.system_uuid:
        return None
    try:
        if not await _profile_parent(
            hmc, row.uuid, await _system_uuid(hmc, row.system_uuid)
        ):
            return None
        names = await _profile_names(hmc, row.uuid, row.system_uuid)
    except ValueError:
        return None
    except HMCError as error:
        if error.status_code in {200, 204, 404}:
            return None
        raise
    if name in names:
        return PartitionProfileIdentity(names[name], name, row.uuid)
    return None


async def _select_partition(
    hmc: HMCClient,
    selector: str,
    system: str | None,
    *,
    unique_name: bool = False,
    kind: str = "LogicalPartition",
) -> _Partition | None:
    rows = await _partitions(
        hmc, system, kind, name=selector if system is None else None
    )
    if (unique_name or not is_uuid(selector)) and any(
        row.name is None for row, _ in rows
    ):
        raise HMCError(
            "Incomplete partition names. Refresh inventory before selecting a name."
        )
    if is_uuid(selector):
        key = resource_uuid_key(selector)
        matches = [
            item
            for item in rows
            if item[0].uuid is not None and resource_uuid_key(item[0].uuid) == key
        ]
        if not matches:
            raise ValueError(
                f"{kind} {selector!r} does not belong to system {system!r}."
            )
        selected = matches[0]
        if unique_name and sum(row.name == selected[0].name for row, _ in rows) != 1:
            raise HMCError("Cannot perform a named read for an ambiguous partition.")
        return selected
    named = [item for item in rows if item[0].name == selector]
    if len(named) > 1:
        raise ValueError(
            f"Ambiguous {kind} name {selector!r}. Specify a partition UUID."
        )
    return named[0] if named else None


async def _selection(
    hmc: HMCClient,
    selector: str,
    system: str | None,
    *,
    ssh: bool = False,
) -> tuple[str, str | None]:
    if is_uuid(selector) and system is None:
        uuid, name = selector, None
    else:
        item = await _select_partition(hmc, selector, system, unique_name=ssh)
        if not item or not item[0].uuid:
            raise ResourceNotFoundError(
                "LPAR",
                selector,
                f"No identified LogicalPartition named {selector!r}. Check partition inventory.",
            )
        uuid, name = item[0].uuid, item[0].name
    guard_partition(uuid)
    return uuid, name


async def _detail(
    hmc: HMCClient,
    selected: tuple[str, str | None],
    system: str | None,
    *,
    advanced: bool = False,
    pending: bool = False,
) -> tuple[ResourceSnapshot, Element] | None:
    uuid = selected[0]
    path = f"/rest/api/uom/LogicalPartition/{uuid}"
    if advanced:
        path += "?group=Advanced"
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"lpar_uuid": uuid},
        headers=hmc._uom_headers(
            "LogicalPartition", include_schema_version=not pending
        ),
    )
    return _partition_detail(hmc, selected, system, response, path)


def _partition_uuid(entry: dict[str, Any], resource: Element) -> str | None:
    return (
        entry["UUID"]
        or optional_scalar(resource, UOM_NS, "Metadata/Atom/AtomID")
        or optional_scalar(resource, UOM_NS, "PartitionUUID")
    )


def _partition_detail(
    hmc: HMCClient,
    selected: tuple[str, str | None],
    system: str | None,
    response: httpx.Response,
    path: str,
) -> tuple[ResourceSnapshot, Element] | None:
    uuid, name = selected
    tag = _UOM + "LogicalPartition"
    observed = (
        created_document(response, tag)
        if response.request.method == "POST"
        else observed_document(response, path, {tag})
    )
    if observed is None:
        return None
    element, resource = observed
    try:
        _check_partition_resource(resource)
        entry = _inventory_entry(element, resource, "PartitionUUID")
        observed_uuid = _partition_uuid(entry, resource)
    except ValueError as error:
        raise HMCError(
            "Ambiguous logical partition identity. Refresh inventory."
        ) from error
    row = _partition(hmc, {**entry, "UUID": observed_uuid}, system, uuid)
    if element is not None:
        _checked_links(element, row, "LogicalPartition", str(response.request.url))
    if name is not None and row.name != name:
        raise HMCError(
            "Partition name differs from scoped inventory. Refresh before retrying."
        )
    return replace(row, raw=entry), resource


async def get_lpar(
    hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str | None = None
) -> ResourceSnapshot | None:
    """Read a partition. A missing response body gives no proof of deletion."""
    system = await _scope(hmc, system_name_or_uuid)
    if is_uuid(lpar_name_or_uuid):
        selected = await _selection(hmc, lpar_name_or_uuid, system)
        detail = await _detail(hmc, selected, system)
    else:
        detail = await _select_partition(hmc, lpar_name_or_uuid, system)
        if detail is not None and detail[0].uuid:
            guard_partition(detail[0].uuid)
    if detail is None:
        return None
    row, node = detail
    try:
        name = scalar(node, "DefaultProfileName")
    except ValueError:
        name = None
    profile = await _profile(hmc, row, name)
    return replace(
        row, default_profile=profile, profile_source="ok" if profile else "unavailable"
    )


async def get_lpar_state(
    hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str | None = None
) -> LparState:
    """Return the observed partition state, including an empty property response."""
    system = await _scope(hmc, system_name_or_uuid)
    uuid, _ = await _selection(hmc, lpar_name_or_uuid, system)
    value = await hmc._read_quick_property(
        "LogicalPartition", uuid, "PartitionState", require_complete=True
    )
    return LparState(value)


def _caller(description: str | None) -> str | None:
    if not description:
        return None
    stamp = ownership._STAMP_PREFIX.search(description)
    token = ownership.parse_lpar_ownership_caller_token(description)
    if stamp and ownership.parse_lpar_ownership_caller_token(stamp.group()) == token:
        return token
    return None


def _ownership(partition: ResourceSnapshot, node: Element) -> OwnershipEntry:
    # XML flattening trims the description and loses the empty annotated value.
    description = node.find(_UOM + "Description")
    resource = {
        "PartitionName": partition.name,
        "Description": None if description is None else description.text or "",
    }
    fields = ownership.lpar_ownership_entry(
        {"UUID": partition.uuid, "Resource": resource}
    )
    return OwnershipEntry(
        **fields,
        caller_token=_caller(fields["description"]),
        system_uuid=partition.system_uuid,
    )


async def list_lpar_ownership(
    hmc: HMCClient, system_name_or_uuid: str | None = None
) -> OwnershipListing:
    """Report advisory ownership and unique caller tokens for observed partitions."""
    systems, omitted = await _systems(hmc, system_name_or_uuid)
    entries = []
    for uuid in systems:
        partitions = await _partitions(hmc, uuid, "LogicalPartition", omitted=omitted)
        entries.extend(_ownership(row, node) for row, node in partitions)
    return OwnershipListing(tuple(entries), tuple(omitted or ()))


async def _contained_names(hmc: HMCClient, system: str, lpar: str) -> tuple[str, str]:
    uuid = await _scope(hmc, system)
    if not uuid:
        raise ValueError("Supply system_name_or_uuid for a scoped partition read")
    selected = await _selection(hmc, lpar, uuid, ssh=True)
    detail = await _detail(hmc, selected, uuid)
    name = selected[1]
    if not detail or not name:
        raise ValueError(f"Missing name for partition {lpar!r}. Refresh inventory.")
    system_name = await _system_name(
        hmc, uuid, expected_name=_requested_system_name(system)
    )
    return system_name, name


async def get_lpar_description(
    hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str
) -> LparDescription:
    """Read the exact SSH description, including any ownership stamp."""
    names = await _contained_names(hmc, system_name_or_uuid, lpar_name_or_uuid)
    validate_hmc_name(names[0], "system_name")
    return LparDescription(
        await profiles.get_lpar_description(
            hmc.config, *names, max_output_bytes=_SSH_OUTPUT_BYTES
        )
    )


def _observation(row: dict[str, Any]) -> RefcodeObservation:
    source = row["definition_source"]
    if source:
        source = RefcodeSource(
            source["notation"],
            source["applicability"],
            source["url"],
            tuple(source["pdf_pages"]),
        )
    return RefcodeObservation(
        row["lpar_name"], row["time_stamp"], row["refcode"], row["definition"], source
    )


async def list_lpar_refcodes(
    hmc: HMCClient, lpar_name_or_uuid: str, count: int = 1, *, system_name_or_uuid: str
) -> tuple[RefcodeObservation, ...]:
    """Report newest-first reference codes and offline definition provenance."""
    names = await _contained_names(hmc, system_name_or_uuid, lpar_name_or_uuid)
    rows = await refcodes._list_lpar_refcodes(
        hmc.config, *names, count, max_output_bytes=_SSH_OUTPUT_BYTES
    )
    return tuple(_observation(row) for row in rows)


async def read_lpar_boot_order(
    hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str
) -> BootOrder:
    """Inspect pending, current and last-used boot information."""
    system = await _scope(hmc, system_name_or_uuid)
    if system is None:
        raise ValueError("system_name_or_uuid is required to read a boot order")
    selected = await _selection(hmc, lpar_name_or_uuid, system)
    current = await _detail(hmc, selected, system, advanced=True)
    if not current:
        raise ValueError(f"LPAR {selected[0]!r} not found")
    pending = await _detail(hmc, selected, system, advanced=True, pending=True)
    resource = _resource(dict(current[0].raw))
    if not pending or not isinstance(resource.get("BootListInformation", {}), dict):
        raise HMCError("Invalid boot observation. Refresh the partition.")
    result = boot_order._boot_result(
        selected[0], {**resource, "PartitionName": current[0].name}, pending[1]
    )
    return BootOrder(**result)
