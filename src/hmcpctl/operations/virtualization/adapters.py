"""Presentation-neutral virtual-adapter operations."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.adapters import (
    ClientNetworkAdapterPatch,
    ClientNetworkAdapterSpec,
    validate_network_adapter_creation_fields,
)
from hmcpctl.errors import TLS_OBSERVATION_ABORTED, HMCError, HMCTLSFingerprintError
from hmcpctl.operations.lpar.ownership import (
    authorize_lpar_mutation,
    resolve_and_authorize_lpar_mutation,
)
from hmcpctl.operations.lpar.profiles.sync import (
    ChangeLocation,
    change_location_of,
    read_change_location,
)
from hmcpctl.ssh.ethernet import set_ethernet_adapter

from ...client.client_contracts import (
    STORAGE_ADAPTER_TYPES,
    AdapterType,
    StorageAdapterType,
    validate_adapter_type,
    validate_storage_adapter_type,
)
from ...resource_identity import (
    ResourceNotFoundError,
    is_uuid,
    resolve_lpar_uuid,
    resolve_system_uuid,
)
from ...ssh.transport import HMCCLIError
from ...xmlutil import leaf_text
from .network import require_vlan_id

__all__ = [
    "AdapterResult",
    "NetworkCreationVerification",
    "NetworkUpdatePreservation",
    "NetworkUpdateResult",
    "NetworkUpdateVerification",
    "add_network_adapter",
    "add_vfc_adapter",
    "add_vscsi_adapter",
    "delete_adapter",
    "get_adapter",
    "list_adapters",
    "update_network_adapter",
]


class NetworkCreationVerification(TypedDict):
    status: Literal["verified", "mismatched", "unavailable"]
    checked_fields: list[str]
    mismatched_fields: list[str]
    unavailable_fields: list[str]


_NETWORK_CREATION_ELEMENTS = {
    "addl_vlan_ids": "TaggedVLANIDs",
    "allowed_os_mac_addrs": "AllowedOperatingSystemMACAddresses",
    "qos_priority": "QualityOfServicePriority",
    "vsi_manager_id": "VirtualStationInterfaceManagerID",
    "vsi_type_id": "VirtualStationInterfaceTypeID",
    "vsi_type_version": "VirtualStationInterfaceTypeVersion",
}


@dataclass(frozen=True)
class AdapterResult:
    lpar_uuid: str
    resource: dict[str, Any] | None
    change_location: ChangeLocation
    creation_verification: NetworkCreationVerification | None = None


@dataclass(frozen=True)
class NetworkUpdateVerification:
    status: Literal["verified", "mismatched", "unavailable"]
    expected: dict[str, object]
    observed: dict[str, object]
    mismatched_fields: tuple[str, ...]
    unavailable_fields: tuple[str, ...]


@dataclass(frozen=True)
class NetworkUpdatePreservation:
    status: Literal["unchanged", "drifted", "unavailable"]
    scope: str
    changed_adapter_uuids: tuple[str, ...]


@dataclass(frozen=True)
class NetworkUpdateResult:
    system_uuid: str
    lpar_uuid: str
    adapter_uuid: str
    slot_number: int
    mutation_dispatched: bool
    submission: Literal["not_dispatched", "completed", "rejected", "unknown"]
    reason: Literal["already_satisfied"] | None
    refusal_code: str | None
    verification: NetworkUpdateVerification
    preservation: NetworkUpdatePreservation
    change_location: ChangeLocation
    errors: tuple[str, ...]


# HSCLB021 arrives wrapped in REST0126, so it is matched first (ADR 0315).
_ADD_REFUSALS = (
    (
        "HSCLB021",
        (
            "an RMC call the HMC made for this add failed (HSCLB021); its message names "
            "the partition it called. Check that partition's RMC state"
        ),
    ),
    (
        "REST0269",
        (
            "the partition has no applied current configuration (REST0269). Check its "
            "resource_config (lssyscfg -r lpar -F name,state,resource_config; 1 means "
            "applied; curr_profile alone does not prove it), then apply its profile once "
            "(chsyscfg -r lpar -m <system> -o apply -p <partition> -n <profile>) or "
            "activate it, and retry"
        ),
    ),
)
_VSI_ROUTE = (
    ". A complete VSI profile makes the HMC call the serving VIOS: check its VSI "
    "support, or omit vsi_manager_id, vsi_type_id and vsi_type_version"
)


def classified_add_refusal(error: HMCError, vsi_selected: bool) -> str | None:
    """Return safe guidance for a known add refusal (ADR 0315), or None."""
    if error.status_code != 500:
        return None
    for code, guidance in _ADD_REFUSALS:
        if code in (error.body or ""):
            if code == "HSCLB021" and vsi_selected:
                guidance += _VSI_ROUTE
            return (
                f"Client network adapter add refused: {guidance}. List the partition's "
                "adapters (hmc_list_adapters, or hmcpctl adapters list) to confirm the "
                "refused add left none"
            )
    return None


async def list_adapters(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    adapter_type: AdapterType,
    *,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List one adapter kind on a resolved LPAR.

    ClientNetworkAdapter requires complete inventory: an empty Atom feed returns
    [], while HTTP 204, blank responses, pagination and ambiguous entries raise
    HMCError. Other adapter kinds return [] for an empty successful response.

    Raises:
        ValueError: If ``adapter_type`` is unsupported or selector scope is invalid.
        HMCError: If lookup or listing fails, the response is malformed, or network
            inventory is unavailable or incomplete.
    """
    validate_adapter_type(adapter_type)
    lpar_uuid = await resolve_lpar_uuid(
        hmc, lpar_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    entries = await hmc.list_adapters(lpar_uuid, adapter_type)
    if adapter_type not in STORAGE_ADAPTER_TYPES:
        return entries
    storage_type = validate_storage_adapter_type(adapter_type)
    return [_with_paired_identity(entry, storage_type) for entry in entries]


# Remote-end fields per client storage type, as served on V10R3 (ADR 0374).
_REMOTE_FIELDS: dict[str, tuple[str, str]] = {
    "VirtualSCSIClientAdapter": ("RemoteLogicalPartitionID", "RemoteSlotNumber"),
    "VirtualFibreChannelClientAdapter": (
        "ConnectingPartitionID",
        "ConnectingVirtualSlotNumber",
    ),
}
_WWPN = re.compile(r"[0-9A-Fa-f]{16}")


def _small_integer(value: object) -> int | None:
    text = leaf_text(value)
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,5}", text.strip()):
        return None
    return int(text.strip())


def _link_uuid(value: object, resource_type: str) -> str | None:
    """The UUID ending an href whose preceding path segment is *resource_type*."""
    href = value.get("href") if isinstance(value, Mapping) else None
    if not isinstance(href, str):
        return None
    parts = urlsplit(href).path.rstrip("/").split("/")
    if len(parts) < 2 or parts[-2] != resource_type or not is_uuid(parts[-1]):
        return None
    return parts[-1]


def paired_identity(
    resource: Mapping[str, Any], adapter_type: StorageAdapterType
) -> dict[str, Any]:
    """Project a client storage adapter's remote end; unparseable values are None.

    ``remote_vios_uuid`` comes only from a ``ConnectingPartition`` link to a
    ``VirtualIOServer``. vFC adds ``wwpns``: the lowercased pair, or None unless
    ``WWPNs`` holds exactly two 16-hex tokens (ADR 0374).
    """
    id_field, slot_field = _REMOTE_FIELDS[adapter_type]
    identity: dict[str, Any] = {
        "remote_partition_id": _small_integer(resource.get(id_field)),
        "remote_slot": _small_integer(resource.get(slot_field)),
        "remote_vios_uuid": _link_uuid(
            resource.get("ConnectingPartition"), "VirtualIOServer"
        ),
    }
    if adapter_type == "VirtualFibreChannelClientAdapter":
        text = leaf_text(resource.get("WWPNs"))
        tokens = text.split() if isinstance(text, str) else []
        valid = len(tokens) == 2 and all(_WWPN.fullmatch(token) for token in tokens)
        identity["wwpns"] = [token.lower() for token in tokens] if valid else None
    return identity


def _with_paired_identity(
    entry: Mapping[str, Any], adapter_type: StorageAdapterType
) -> dict[str, Any]:
    resource = entry.get("Resource")
    resource = resource if isinstance(resource, Mapping) else {}
    return {**entry, "paired_identity": paired_identity(resource, adapter_type)}


async def get_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    adapter_type: StorageAdapterType,
    adapter_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Read one client storage adapter the partition owns, with its paired identity.

    Raises:
        ValueError: If ``adapter_type`` is not a client storage type or a UUID is
            invalid.
        ResourceNotFoundError: If the partition or the adapter does not exist.
        HMCError: If a read fails, or the HMC answers with a different, foreign or
            no adapter.
    """
    validate_storage_adapter_type(adapter_type)
    if not is_uuid(adapter_uuid):
        raise ValueError("adapter_uuid must be a UUID")
    lpar_uuid = await resolve_lpar_uuid(
        hmc, lpar_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    partition_id = await _partition_id(hmc, lpar_uuid)
    try:
        entry = await hmc.get_storage_adapter(lpar_uuid, adapter_type, adapter_uuid)
    except HMCError as error:
        if error.status_code == 404:
            raise ResourceNotFoundError(
                "adapter",
                adapter_uuid,
                f"No {adapter_type} {adapter_uuid} on partition {lpar_uuid}",
            ) from None
        raise
    resource = entry.get("Resource") if isinstance(entry, dict) else None
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("UUID"), str)
        or not is_uuid(entry["UUID"])
        or resource_uuid_key(entry["UUID"]) != resource_uuid_key(adapter_uuid)
        or not isinstance(resource, Mapping)
        or _small_integer(resource.get("LocalPartitionID")) != partition_id
    ):
        raise HMCError("adapter read returned a different, foreign or no resource")
    return _with_paired_identity(entry, adapter_type)


async def _partition_id(hmc: HMCClient, lpar_uuid: str) -> int:
    """The partition's native ID; a missing partition is ResourceNotFoundError."""
    try:
        entry = await hmc.get_logical_partition(lpar_uuid)
    except HMCError as error:
        if error.status_code != 404:
            raise
        entry = None
    resource = entry.get("Resource") if isinstance(entry, dict) else None
    if not isinstance(resource, Mapping):
        raise ResourceNotFoundError("partition", lpar_uuid, f"No partition {lpar_uuid}")
    partition_id = _small_integer(resource.get("PartitionID"))
    if partition_id is None:
        raise HMCError(f"partition {lpar_uuid} has no usable PartitionID")
    return partition_id


async def _require_remote_vios(
    hmc: HMCClient, lpar_uuid: str, vios_partition_id: int
) -> str:
    """Return the UUID of the one VIOS with this partition ID on the client's frame.

    Proves the remote is one local VIOS at check time, not that a server adapter
    exists at the paired slot (ADR 0374).

    Raises:
        ValueError: If the client's managed system is unavailable, or the ID
            matches no VIOS, or more than one, on it.
    """
    entry = await hmc.get_logical_partition(lpar_uuid)
    resource = entry.get("Resource") if isinstance(entry, dict) else None
    system_uuid = (
        _link_uuid(resource.get("AssociatedManagedSystem"), "ManagedSystem")
        if isinstance(resource, Mapping)
        else None
    )
    if system_uuid is None:
        raise ValueError("client partition's managed system is unavailable")
    matches = [
        vios
        for vios in await hmc.list_vios(system_uuid)
        if isinstance(vios.get("Resource"), Mapping)
        and _small_integer(vios["Resource"].get("PartitionID")) == vios_partition_id
    ]
    if len(matches) != 1:
        raise ValueError(
            f"partition ID {vios_partition_id} is not exactly one VIOS on the client "
            "partition's managed system; list VIOSes with hmc_list_vios"
        )
    return str(matches[0].get("UUID"))


_CREATION_VERIFIED_FIELDS = (
    "addl_vlan_ids",
    "allowed_os_mac_addrs",
    "qos_priority",
    "vsi_manager_id",
    "vsi_type_id",
    "vsi_type_version",
)


def _snapshot_creation_spec(spec: ClientNetworkAdapterSpec) -> ClientNetworkAdapterSpec:
    """Copy the spec's list fields so later caller mutation cannot change the write."""
    return replace(
        spec,
        addl_vlan_ids=_copied(spec.addl_vlan_ids),
        allowed_os_mac_addrs=(
            list(spec.allowed_os_mac_addrs)
            if isinstance(spec.allowed_os_mac_addrs, list)
            else spec.allowed_os_mac_addrs
        ),
    )


async def add_network_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    spec: ClientNetworkAdapterSpec,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> AdapterResult:
    """Authorize one creation and independently observe selected new stored fields.

    Raises:
        ValueError: Invalid selectors or PVID.
        PermissionError: Partition ownership authorization rejects the mutation.
        HMCError: Baseline identity is unavailable, submission fails, or TLS identity
            verification aborts readback. Post-submission TLS errors retain acknowledged
            adapter and partition identities in an exception note.
    """
    require_vlan_id("port_vlan_id", spec.port_vlan_id)
    spec = _snapshot_creation_spec(spec)
    selected = {
        name: getattr(spec, name)
        for name in _CREATION_VERIFIED_FIELDS
        if getattr(spec, name) is not None
    }
    lpar_uuid = await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    location = await read_change_location(hmc, lpar_uuid)
    baseline = (
        _network_inventory_identities(
            await hmc.list_adapters(lpar_uuid, "ClientNetworkAdapter")
        )
        if selected
        else set()
    )
    try:
        resource = await hmc.add_network_adapter(lpar_uuid, spec)
    except HMCError as error:
        refusal = classified_add_refusal(
            error, any(name.startswith("vsi_") for name in selected)
        )
        if refusal is None:
            raise
        raise HMCError(refusal, error.status_code, error.body) from error
    try:
        verification = (
            await _verify_network_creation(hmc, lpar_uuid, baseline, resource, selected)
            if selected
            else None
        )
    except HMCTLSFingerprintError as error:
        error.add_note(
            f"{TLS_OBSERVATION_ABORTED} Acknowledged adapter UUID: "
            f"{_network_identity(resource)}; partition UUID: {lpar_uuid}."
        )
        raise
    return AdapterResult(lpar_uuid, resource, location, verification)


def validate_network_update_target(
    lpar_name_or_uuid: str, adapter_uuid: str, system_name_or_uuid: str
) -> None:
    """Require system and partition selectors and a valid adapter UUID."""
    if (
        not isinstance(adapter_uuid, str)
        or not is_uuid(adapter_uuid)
        or any(
            not isinstance(value, str) or not value.strip()
            for value in (system_name_or_uuid, lpar_name_or_uuid)
        )
    ):
        raise ValueError(
            "network update requires system, partition and valid adapter UUID selectors"
        )


def _copied(values: list[int] | None) -> list[int] | None:
    return None if values is None else list(values)


async def update_network_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    adapter_uuid: str,
    patch: ClientNetworkAdapterPatch,
    *,
    system_name_or_uuid: str,
    exclusive_writer_window: bool,
    ownership_override: bool = False,
) -> NetworkUpdateResult:
    """Attempt one coordinated native update, independently observing its stored result.

    Raises:
        ValueError: Invalid fields, selectors or writer acknowledgement; unavailable
            or contradictory preflight facts; a changed baseline; or invalid native
            command inputs, before that command is dispatched.
        PermissionError: The selected partition is not authorized for mutation.
        HMCError: Resolution or preflight inventory fails before native submission.
            A fingerprint mismatch during this phase also propagates.
        asyncio.CancelledError: Cancellation propagates, including during submission
            or readback. A dispatched command may still have taken effect; reconcile
            the independent state before considering a retry.

    Returns:
        Independent submission, selected-field verification and unrelated-adapter
        preservation facts. Already-satisfied requests return not_dispatched.
        Native HMCCLIError/HMCError failures are captured as rejected or unknown
        submission with bounded diagnostics; selected readback failures become
        unavailable observations and errors. A post-submission fingerprint mismatch
        stops further readback and returns the safe TLS-abort diagnostic.

        A normal return, or submission=completed, does not establish verified change
        or preservation. Inspect mutation_dispatched, submission, verification.status,
        preservation.status and errors together. mutation_dispatched records the
        native attempt, not confirmed remote execution; preservation is bounded by
        preservation.scope. No automatic retry or rollback is performed; reconcile
        uncertain or drifted state before another attempt.
    """
    if exclusive_writer_window is not True or type(ownership_override) is not bool:
        raise ValueError(
            "network update requires exclusive_writer_window=true and boolean override"
        )
    validate_network_update_target(lpar_name_or_uuid, adapter_uuid, system_name_or_uuid)
    if not math.isfinite(hmc.config.ssh_timeout) or hmc.config.ssh_timeout <= 0:
        raise ValueError("network update requires a finite positive ssh_timeout")
    # Re-validates: the frozen patch still holds a mutable list a caller may have edited.
    patch = replace(patch, addl_vlan_ids=_copied(patch.addl_vlan_ids))
    selected = {
        name: value
        for name, value in asdict(patch).items()
        if value is not None and name not in ("vlan_action", "remove_vsi_profile")
    }
    if patch.addl_vlan_ids is not None:
        selected["vlan_action"] = patch.vlan_action
    if patch.remove_vsi_profile:
        selected["remove_vsi_profile"] = True
    target_key = resource_uuid_key(adapter_uuid)
    system_uuid = await resolve_system_uuid(hmc, system_name_or_uuid)
    system_name = await _network_update_system(hmc, system_uuid)
    lpar_uuid = await resolve_lpar_uuid(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid=system_uuid,
    )
    parent = await _network_update_parent(hmc, system_uuid, lpar_uuid)
    await authorize_lpar_mutation(
        hmc, system_name, parent[0], ownership_override=ownership_override
    )
    before = deepcopy(await hmc.list_adapters(lpar_uuid, "ClientNetworkAdapter"))
    inventory = _network_update_inventory(before)
    if target_key not in inventory:
        raise ValueError(
            "selected adapter UUID is absent from the contained client inventory"
        )
    expected, attributes = _network_update_expectation(inventory[target_key], selected)
    fresh_parent = await _network_update_parent(hmc, system_uuid, lpar_uuid)
    fresh = deepcopy(await hmc.list_adapters(lpar_uuid, "ClientNetworkAdapter"))
    if (
        await _network_update_system(hmc, system_uuid) != system_name
        or fresh_parent[:2] != parent[:2]
        or _network_update_inventory_projection(before)
        != _network_update_inventory_projection(fresh)
    ):
        raise ValueError(
            "network update baseline changed; inspect and establish a fresh writer window"
        )
    slot = _network_integer(inventory[target_key].get("VirtualSlotNumber"), 0, 65535)
    assert slot is not None  # The complete baseline inventory proved every slot.
    if not attributes:
        verification, preservation = _network_update_observation(
            before, fresh, adapter_uuid, expected
        )
        return NetworkUpdateResult(
            resource_uuid_key(system_uuid),
            resource_uuid_key(lpar_uuid),
            target_key,
            slot,
            False,
            "not_dispatched",
            "already_satisfied",
            None,
            verification,
            preservation,
            parent[2],
            (),
        )
    submission, code, errors = await _network_update_submission(
        hmc, system_name, parent[1], slot, attributes
    )
    try:
        verification, preservation, after_errors = await _network_update_after(
            hmc,
            system_uuid,
            lpar_uuid,
            parent[:2],
            before,
            adapter_uuid,
            expected,
        )
    except HMCTLSFingerprintError:
        verification, preservation = _network_update_observation(
            before, None, adapter_uuid, expected
        )
        after_errors = (TLS_OBSERVATION_ABORTED,)
    return NetworkUpdateResult(
        resource_uuid_key(system_uuid),
        resource_uuid_key(lpar_uuid),
        target_key,
        slot,
        True,
        submission,
        None,
        code,
        verification,
        preservation,
        parent[2],
        errors + after_errors,
    )


async def _network_update_system(hmc: HMCClient, system_uuid: str) -> str:
    summaries = await hmc.list_system_summaries()
    if (
        not isinstance(system_uuid, str)
        or not is_uuid(system_uuid)
        or not isinstance(summaries, list)
    ):
        raise ValueError("network update requires a complete native system-name index")
    identities: set[str] = set()
    names: list[str] = []
    selected = None
    for entry in summaries:
        identity = entry.get("UUID") if isinstance(entry, dict) else None
        name = entry.get("SystemName") if isinstance(entry, dict) else None
        if (
            not isinstance(identity, str)
            or not is_uuid(identity)
            or not isinstance(name, str)
            or not name.strip()
            or any(ord(character) < 32 or ord(character) == 127 for character in name)
        ):
            raise ValueError(
                "native system-name index contains unavailable identities or names"
            )
        if resource_uuid_key(identity) in identities:
            raise ValueError("native system-name index repeats a system UUID")
        identities.add(resource_uuid_key(identity))
        names.append(name)
        if resource_uuid_key(identity) == resource_uuid_key(system_uuid):
            selected = name
    if selected is None or names.count(selected) != 1:
        raise ValueError(
            "ambiguous native system name; use a uniquely named system before updating"
        )
    return selected


async def _network_update_parent(
    hmc: HMCClient,
    system_uuid: str,
    lpar_uuid: str,
) -> tuple[str, int, ChangeLocation]:
    await resolve_lpar_uuid(hmc, lpar_uuid, system_name_or_uuid=system_uuid)
    entry = await hmc.get_logical_partition(lpar_uuid)
    if not isinstance(entry, dict) or (
        not isinstance(entry.get("UUID"), str)
        or not is_uuid(entry["UUID"])
        or resource_uuid_key(entry["UUID"]) != resource_uuid_key(lpar_uuid)
        or entry.get("ResourceType") != "LogicalPartition"
        or not isinstance(entry.get("Resource"), dict)
    ):
        raise ValueError("network update partition identity is unavailable")
    resource = entry["Resource"]
    name = _network_leaf(resource.get("PartitionName"))
    identifier = _network_leaf(resource.get("PartitionID"))
    if not name or identifier is None or not re.fullmatch(r"[0-9]+", identifier):
        raise ValueError(
            "network update requires partition name and positive native ID"
        )
    try:
        native_id = int(identifier)
    except ValueError:
        raise ValueError("network update native partition ID is unavailable") from None
    if native_id <= 0 or _network_leaf(resource.get("PartitionState")) != "running":
        raise ValueError(
            "network update requires a running partition and positive native ID"
        )
    location = change_location_of(entry)
    return (
        name,
        native_id,
        ChangeLocation(location.current_profile_sync, "unknown", location.profile_name),
    )


def _network_update_inventory(
    entries: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    _network_inventory_identities(entries)
    inventory: dict[str, dict[str, Any]] = {}
    slots: set[int] = set()
    for entry in entries:
        resource = entry.get("Resource")
        if not isinstance(resource, dict):
            raise HMCError("network adapter resource is unavailable")
        slot = _network_integer(resource.get("VirtualSlotNumber"), 0, 65535)
        if slot is None or slot in slots:
            raise ValueError(
                "network adapter inventory requires unique observed virtual slots"
            )
        slots.add(slot)
        inventory[resource_uuid_key(entry["UUID"])] = resource
    return inventory


def _network_update_inventory_projection(
    entries: list[dict[str, Any]],
) -> dict[str, object]:
    return {
        identity: {key: value for key, value in resource.items() if key != "Metadata"}
        for identity, resource in _network_update_inventory(entries).items()
    }


def _network_update_vlans(resource: dict[str, Any]) -> list[int] | None:
    text = _network_leaf(resource.get("TaggedVLANIDs"))
    if text is None:
        return None
    values = [_network_integer(value, 1, 4094) for value in text.split()]
    if len(values) > 4094 or None in values or len(set(values)) != len(values):
        return None
    return sorted(value for value in values if value is not None)


def _network_update_value(name: str, resource: dict[str, Any]) -> object:
    if name == "tagged":
        text = _network_leaf(resource.get("TaggedVLANSupported"))
        return (
            True if text in ("true", "1") else False if text in ("false", "0") else None
        )
    if name == "addl_vlan_ids":
        return _network_update_vlans(resource)
    if name == "remove_vsi_profile":
        return {
            field: _network_observed_value(field, resource)
            for field in ("vsi_manager_id", "vsi_type_id", "vsi_type_version")
        }
    return _network_observed_value(name, resource)


def _network_update_expectation(
    resource: dict[str, Any],
    selected: dict[str, Any],
) -> tuple[dict[str, object], list[tuple[str, object]]]:
    expected: dict[str, object] = {}
    attributes: list[tuple[str, object]] = []
    for name in (
        "tagged",
        "qos_priority",
        "vsi_manager_id",
        "vsi_type_id",
        "vsi_type_version",
    ):
        if name in selected:
            expected[name] = selected[name]
            attributes.append(
                ("ieee_virtual_eth", int(selected[name]))
                if name == "tagged"
                else (name, selected[name])
            )
    if selected.get("remove_vsi_profile") is True:
        expected["remove_vsi_profile"] = True
        attributes.append(("vsi_manager_id", "none"))
    baseline = _network_update_vlans(resource)
    if "addl_vlan_ids" in selected:
        values, action = selected["addl_vlan_ids"], selected["vlan_action"]
        if (action != "replace" or not values) and baseline is None:
            raise ValueError("VLAN action requires a complete observed baseline list")
        result = (
            set(values)
            if action == "replace"
            else (
                set(baseline or []) | set(values)
                if action == "add"
                else set(baseline or []) - set(values)
            )
        )
        if len(result) > 20:
            raise ValueError("the resulting VLAN set must contain at most twenty IDs")
        tagging = selected.get("tagged", _network_update_value("tagged", resource))
        if result and tagging is not True:
            raise ValueError(
                "nonempty resulting VLANs require positively enabled tagging"
            )
        expected["addl_vlan_ids"] = sorted(result)
        if values:
            operator = {"replace": "", "add": "+", "remove": "-"}[action]
            attributes.append(("addl_vlan_ids" + operator, ",".join(map(str, values))))
        elif baseline:
            attributes.append(("addl_vlan_ids-", ",".join(map(str, baseline))))
        baseline = sorted(result)
    if selected.get("tagged") is False and (baseline is None or baseline):
        raise ValueError(
            "disabling tagging requires a positively empty resulting VLAN set"
        )
    return expected, attributes


def _network_update_observation(
    before: list[dict[str, Any]],
    after: list[dict[str, Any]] | None,
    adapter_uuid: str,
    expected: dict[str, object],
) -> tuple[NetworkUpdateVerification, NetworkUpdatePreservation]:
    scope = "parsed_adapter_resources_except_metadata_and_selected_fields"
    unavailable = NetworkUpdateVerification(
        "unavailable", expected, {}, (), tuple(expected)
    )
    if after is None:
        return unavailable, NetworkUpdatePreservation("unavailable", scope, ())
    try:
        _network_inventory_identities(after)
    except HMCError:
        return unavailable, NetworkUpdatePreservation("unavailable", scope, ())
    target_key = resource_uuid_key(adapter_uuid)
    old = {resource_uuid_key(entry["UUID"]): entry["Resource"] for entry in before}
    new = {resource_uuid_key(entry["UUID"]): entry.get("Resource") for entry in after}
    changed = set(old) ^ set(new)
    incomplete = False
    closure = {
        _NETWORK_CREATION_ELEMENTS[name]
        for name in expected
        if name in _NETWORK_CREATION_ELEMENTS
    }
    if "tagged" in expected:
        closure.add("TaggedVLANSupported")
    if "qos_priority" in expected:
        closure.add("QualityOfServicePriorityEnabled")
    if "remove_vsi_profile" in expected:
        closure.update(
            _NETWORK_CREATION_ELEMENTS[name]
            for name in ("vsi_manager_id", "vsi_type_id", "vsi_type_version")
        )
    for identity in set(old) & set(new):
        observed_resource = new[identity]
        if not isinstance(observed_resource, dict):
            incomplete = True
            continue
        excluded = {"Metadata"} | (closure if identity == target_key else set())
        left = {
            key: value for key, value in old[identity].items() if key not in excluded
        }
        right = {
            key: value
            for key, value in observed_resource.items()
            if key not in excluded
        }
        if left != right:
            changed.add(identity)
    preservation = NetworkUpdatePreservation(
        "drifted" if changed else "unavailable" if incomplete else "unchanged",
        scope,
        tuple(sorted(changed)),
    )
    target = new.get(target_key)
    if not isinstance(target, dict) or _network_integer(
        target.get("VirtualSlotNumber"), 0, 65535
    ) != _network_integer(old[target_key].get("VirtualSlotNumber"), 0, 65535):
        return unavailable, preservation
    observed = {name: _network_update_value(name, target) for name in expected}
    missing = tuple(
        name
        for name in expected
        if observed[name] is None or name == "remove_vsi_profile"
    )
    mismatched = tuple(
        name
        for name in expected
        if name not in missing and observed[name] != expected[name]
    )
    verification = NetworkUpdateVerification(
        "mismatched" if mismatched else "unavailable" if missing else "verified",
        expected,
        observed,
        mismatched,
        missing,
    )
    return verification, preservation


async def _network_update_submission(
    hmc: HMCClient,
    system_name: str,
    partition_id: int,
    slot: int,
    attributes: list[tuple[str, object]],
) -> tuple[Literal["completed", "rejected", "unknown"], str | None, tuple[str, ...]]:
    try:
        await set_ethernet_adapter(
            hmc.config, system_name, partition_id, slot, attributes
        )
    except HMCCLIError as error:
        if error.remote_nonzero_completed:
            return (
                "rejected",
                error.remote_refusal_code,
                ("native command returned nonzero; inspect readback before retrying",),
            )
        return (
            "unknown",
            None,
            ("native completion is unknown; inspect readback before retrying",),
        )
    except HMCError:
        return (
            "unknown",
            None,
            ("native completion is unknown; inspect readback before retrying",),
        )
    return "completed", None, ()


async def _network_update_after(
    hmc: HMCClient,
    system: str,
    lpar: str,
    parent: tuple[str, int],
    before: list[dict[str, Any]],
    identity: str,
    expected: dict[str, object],
) -> tuple[NetworkUpdateVerification, NetworkUpdatePreservation, tuple[str, ...]]:
    errors: tuple[str, ...] = ()
    try:
        after_parent = await _network_update_parent(hmc, system, lpar)
        parent_matches = after_parent[:2] == parent
    except HMCTLSFingerprintError:
        raise
    except (HMCError, ValueError):
        parent_matches = False
    try:
        after = await hmc.list_adapters(lpar, "ClientNetworkAdapter")
    except HMCTLSFingerprintError:
        raise
    except HMCError:
        after = None
        errors += ("adapter readback is unavailable",)
    verification, preservation = _network_update_observation(
        before, after, identity, expected
    )
    if not parent_matches:
        errors += (
            "partition identity changed or is unavailable in independent readback",
        )
        verification = NetworkUpdateVerification(
            "unavailable", expected, verification.observed, (), tuple(expected)
        )
        if preservation.status != "drifted":
            preservation = NetworkUpdatePreservation(
                "unavailable", preservation.scope, ()
            )
    return verification, preservation, errors


def _network_identity(entry: object) -> str | None:
    if (
        not isinstance(entry, dict)
        or entry.get("ResourceType") != "ClientNetworkAdapter"
    ):
        return None
    identity = entry.get("UUID")
    return (
        resource_uuid_key(identity)
        if isinstance(identity, str) and is_uuid(identity)
        else None
    )


def _network_inventory_identities(entries: list[dict[str, Any]]) -> set[str]:
    identities: set[str] = set()
    if not isinstance(entries, list):
        raise HMCError("Client network adapter inventory is unavailable")
    for entry in entries:
        identity = _network_identity(entry)
        if identity is None or identity in identities:
            raise HMCError(
                "Client network adapter inventory contains ambiguous identities"
            )
        identities.add(identity)
    return identities


def _network_leaf(value: object) -> str | None:
    if isinstance(value, dict) and (
        set(value) != {"@attrs", "text"} or not isinstance(value.get("@attrs"), dict)
    ):
        return None
    value = leaf_text(value)
    return value.strip() if isinstance(value, str) else None


def _network_integer(value: object, low: int, high: int) -> int | None:
    text = _network_leaf(value)
    if text is None or not re.fullmatch(r"[+-]?[0-9]+", text):
        return None
    try:
        number = int(text)
    except ValueError:
        return None
    return number if low <= number <= high else None


def _network_observed_value(name: str, resource: dict[str, Any]) -> object:
    element = _NETWORK_CREATION_ELEMENTS[name]
    if name == "addl_vlan_ids" and element not in resource:
        return []
    raw = resource.get(element)
    if name == "qos_priority":
        enabled = _network_leaf(resource.get("QualityOfServicePriorityEnabled"))
        if enabled in ("false", "0"):
            return "none"
        return _network_integer(raw, 0, 7) if enabled in ("true", "1") else None
    if name.startswith("vsi_"):
        return _network_integer(raw, -(2**31), 2**31 - 1)
    text = _network_leaf(raw)
    if text is None:
        return None
    if name == "addl_vlan_ids":
        values = [_network_integer(value, 1, 4094) for value in text.split()]
        return values if len(values) <= 20 and None not in values else None
    policy: Any = text.lower() if text in ("ALL", "NONE") else text.split()
    try:
        validate_network_adapter_creation_fields(
            tagged=True, allowed_os_mac_addrs=policy
        )
    except ValueError:
        return None
    return [value.upper() for value in policy] if isinstance(policy, list) else policy


async def _verify_network_creation(
    hmc: HMCClient,
    lpar_uuid: str,
    baseline: set[str],
    response: dict[str, Any] | None,
    selected: dict[str, Any],
) -> NetworkCreationVerification:
    result = _network_verification(selected, None)
    identity = _network_identity(response)
    if identity is None or identity in baseline:
        return result
    try:
        after = await hmc.list_adapters(lpar_uuid, "ClientNetworkAdapter")
        identities = _network_inventory_identities(after)
    except HMCTLSFingerprintError:
        raise
    except HMCError:
        return result
    if identity not in identities:
        return result
    observed = next(entry for entry in after if _network_identity(entry) == identity)
    resource = observed.get("Resource")
    if not isinstance(resource, dict):
        return result
    return _network_verification(selected, resource)


def _network_verification(
    selected: dict[str, Any], resource: dict[str, Any] | None
) -> NetworkCreationVerification:
    result: NetworkCreationVerification = {
        "status": "unavailable",
        "checked_fields": list(selected),
        "mismatched_fields": [],
        "unavailable_fields": list(selected),
    }
    if resource is None:
        return result
    result["unavailable_fields"] = []
    for name, expected in selected.items():
        value = _network_observed_value(name, resource)
        if name == "allowed_os_mac_addrs" and isinstance(expected, list):
            expected = [address.upper() for address in expected]
        if value is None:
            result["unavailable_fields"].append(name)
        elif value != expected:
            result["mismatched_fields"].append(name)
    result["status"] = (
        "mismatched"
        if result["mismatched_fields"]
        else "unavailable"
        if result["unavailable_fields"]
        else "verified"
    )
    return result


async def add_vscsi_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    vios_partition_id: int,
    vios_slot: int,
    *,
    system_name_or_uuid: str | None = None,
    slot_number: int | None = None,
    ownership_override: bool = False,
) -> AdapterResult:
    """Authorize the LPAR and add a virtual SCSI adapter.

    Raises:
        ResourceNotFoundError: If a supplied LPAR or managed-system selector cannot
            be resolved.
        PermissionError: If the LPAR ownership authorization rejects the mutation.
        ValueError: If selector scope cannot be verified.
        HMCError: If the HMC rejects the adapter request or it cannot be completed.
    """
    lpar_uuid = await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    await _require_remote_vios(hmc, lpar_uuid, vios_partition_id)
    location = await read_change_location(hmc, lpar_uuid)
    resource = await hmc.add_vscsi_adapter(
        lpar_uuid, vios_partition_id, vios_slot, slot_number
    )
    if isinstance(resource, dict):
        resource = _with_paired_identity(resource, "VirtualSCSIClientAdapter")
    return AdapterResult(lpar_uuid, resource, location)


async def add_vfc_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    vios_partition_id: int,
    vios_slot: int,
    *,
    system_name_or_uuid: str | None = None,
    slot_number: int | None = None,
    ownership_override: bool = False,
) -> AdapterResult:
    """Authorize the LPAR and add a virtual Fibre Channel adapter.

    Raises:
        ResourceNotFoundError: If a supplied LPAR or managed-system selector cannot
            be resolved.
        PermissionError: If the LPAR ownership authorization rejects the mutation.
        ValueError: If selector scope cannot be verified.
        HMCError: If the HMC rejects the adapter request or it cannot be completed.
    """
    lpar_uuid = await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    await _require_remote_vios(hmc, lpar_uuid, vios_partition_id)
    location = await read_change_location(hmc, lpar_uuid)
    resource = await hmc.add_vfc_adapter(
        lpar_uuid, vios_partition_id, vios_slot, slot_number
    )
    if isinstance(resource, dict):
        resource = _with_paired_identity(resource, "VirtualFibreChannelClientAdapter")
    return AdapterResult(lpar_uuid, resource, location)


async def delete_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    adapter_type: AdapterType,
    adapter_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> ChangeLocation:
    """Authorize the LPAR, delete one virtual adapter, and say where that lived.

    Raises:
        ValueError: If ``adapter_type`` is unsupported.
        ResourceNotFoundError: If a supplied LPAR or managed-system selector cannot
            be resolved.
        PermissionError: If the LPAR ownership authorization rejects the mutation.
        HMCError: If the HMC rejects the deletion or it cannot be completed.
    """
    validate_adapter_type(adapter_type)
    lpar_uuid = await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    location = await read_change_location(hmc, lpar_uuid)
    await hmc.delete_adapter(lpar_uuid, adapter_type, adapter_uuid)
    return location
