"""Ethernet inventory correlation and authorized SR-IOV mutations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._api_adapter_evidence import prove_empty
from hmcpctl._api_inventory import _check_identity, _inventory_entry
from hmcpctl._api_lifecycle import mutation_target
from hmcpctl._api_xml import created_document, observed_feed, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import _one
from hmcpctl.client.inventory import number
from hmcpctl.client.volume_group_inventory import _check_links
from hmcpctl.client.volume_group_inventory import _path as normalize_path
from hmcpctl.documents.adapters import (
    _MAC_ADDRESS,
    ClientNetworkAdapterSpec,
    _require_network_integer,
    build_client_network_adapter_document,
)
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError, HMCOperationError, HMCTLSFingerprintError
from hmcpctl.operations.lpar.ownership import MutationTarget, authorize_lpar_mutation
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
from hmcpctl.operations.virtualization import adapters, pcie
from hmcpctl.operations.virtualization.network import require_vlan_id
from hmcpctl.operations.virtualization.pcie import (
    InventorySelector,
    SriovLogicalPortChangeResult,
)


@dataclass(frozen=True)
class NetworkAdapterIdentity:
    uuid: str | None
    mac: str | None
    port_vlan_id: int | None
    slot_number: int | None
    virtual_switch_id: int | None


@dataclass(frozen=True)
class NetworkCreationVerification:
    status: Literal["verified", "mismatched", "unavailable"]
    checked_fields: tuple[str, ...]
    mismatched_fields: tuple[str, ...]
    unavailable_fields: tuple[str, ...]


@dataclass(frozen=True)
class AdapterResult:
    lpar_uuid: str
    resource: Mapping[str, object] | None
    change_location: ChangeLocation
    creation_verification: NetworkCreationVerification | None = None
    adapter: NetworkAdapterIdentity | None = None


_KIND = "ClientNetworkAdapter"
_TAG = "{" + UOM_NS + "}" + _KIND
_Row = dict[str, Any]


def _path(uuid: str) -> str:
    return f"/rest/api/uom/LogicalPartition/{uuid}/{_KIND}"


def check_adapter_owner(node: Element, target: MutationTarget) -> None:
    if (
        _one(node, UOM_NS, "LocalPartitionID") is not None
        and number(node, "LocalPartitionID") != target.number
    ):
        raise ValueError("Adapter belongs to another partition")


def _entry(
    element: Element | None,
    resource: Element,
    target: MutationTarget,
    request: str,
    *,
    acknowledgement: bool = False,
) -> _Row:
    check_adapter_owner(resource, target)
    row = _inventory_entry(element, resource, "AdapterUUID")
    if not isinstance(row.get("Resource"), dict):
        raise HMCError("Missing client adapter resource. Refresh inventory.")
    if acknowledgement and row["UUID"] is None:
        row["UUID"] = scalar(resource, "AdapterUUID") or scalar(
            resource, "Metadata/Atom/AtomID"
        )
    identity = adapters._network_identity(row)
    if not identity and (not acknowledgement or row["UUID"] is not None):
        raise HMCError("Missing client adapter identity. Refresh inventory.")
    _check_identity(row["Resource"], identity, "AdapterUUID")
    if element is not None:
        paths = (
            {
                normalize_path(_path(target.uuid) + "/" + identity),
                f"/rest/api/uom/{_KIND}/{identity}",
            }
            if identity
            else set()
        )
        _check_links(element, paths, request)
    return row


async def _inventory(
    hmc: HMCClient, target: MutationTarget, *, corroborate: bool = False
) -> list[_Row]:
    path = _path(target.uuid)
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"lpar_uuid": target.uuid},
        headers=hmc._uom_headers(_KIND),
    )
    entries = observed_feed(response, path, _TAG, require_body=not corroborate)
    if response.status_code == 204:
        await prove_empty(hmc, target, response, "eth")
    try:
        rows = [
            _entry(element, resource, target, str(response.request.url))
            for element, resource in entries
        ]
    except ValueError as exc:
        raise HMCError("Ambiguous network inventory. Refresh the partition.") from exc
    adapters._network_inventory_identities(rows)
    return rows


def _identity(row: _Row) -> NetworkAdapterIdentity:
    data = row["Resource"]
    mac = adapters._network_leaf(data.get("MACAddress"))
    return NetworkAdapterIdentity(
        adapters._network_identity(row),
        mac.upper() if mac and _MAC_ADDRESS.fullmatch(mac) else None,
        adapters._network_integer(data.get("PortVLANID"), 1, 4094),
        adapters._network_integer(data.get("VirtualSlotNumber"), 0, 65535),
        adapters._network_integer(data.get("VirtualSwitchID"), 0, 65535),
    )


async def network_identities(
    hmc: HMCClient, target: MutationTarget, *, corroborate: bool = False
) -> tuple[NetworkAdapterIdentity, ...]:
    rows = await _inventory(hmc, target, corroborate=corroborate)
    return tuple(_identity(row) for row in rows)


def _matches(identity: NetworkAdapterIdentity, spec: ClientNetworkAdapterSpec) -> bool:
    return all(
        expected is None or value == expected
        for value, expected in (
            (identity.port_vlan_id, spec.port_vlan_id),
            (identity.slot_number, spec.slot_number),
            (identity.virtual_switch_id, spec.virtual_switch_id),
            (identity.mac, spec.mac_address.upper() if spec.mac_address else None),
        )
    )


def _consistent(response: _Row | None, identity: NetworkAdapterIdentity) -> bool:
    if response is None:
        return True
    original = _identity(response)
    return all(
        key not in response["Resource"] or value is not None and value == current
        for key, value, current in (
            ("MACAddress", original.mac, identity.mac),
            ("PortVLANID", original.port_vlan_id, identity.port_vlan_id),
            ("VirtualSlotNumber", original.slot_number, identity.slot_number),
            ("VirtualSwitchID", original.virtual_switch_id, identity.virtual_switch_id),
        )
    )


async def _add(
    hmc: HMCClient, target: MutationTarget, spec: ClientNetworkAdapterSpec
) -> tuple[_Row | None, bool]:
    """Distinguish a missing acknowledgement body from conflicting identity."""
    try:
        response = await hmc._write_uom_response(
            "PUT",
            _path(target.uuid),
            build_client_network_adapter_document(spec),
            _KIND,
            False,
            {"parent_uuid": target.uuid},
            (200, 201, 202, 204),
        )
    except HMCError as error:
        refusal = adapters.classified_add_refusal(
            error, spec.vsi_manager_id is not None
        )
        if not refusal:
            raise
        raise HMCError(refusal, error.status_code, error.body) from error
    if response.status_code == 202:
        raise HMCOperationError(
            f"Asynchronous Ethernet add. Reconcile adapters on partition {target.uuid}."
        )
    try:
        observed = created_document(response, _TAG)
        if not observed:
            return None, True
        return _entry(
            *observed, target, str(response.request.url), acknowledgement=True
        ), True
    except (HMCError, ValueError):
        return None, False


async def _correlate(
    hmc: HMCClient,
    target: MutationTarget,
    spec: ClientNetworkAdapterSpec,
    baseline: set[str],
    response: _Row | None,
) -> _Row | None:
    try:
        rows = await _inventory(hmc, target)
        # A previously known UUID can still contradict the new adapter's slot.
        adapters._network_update_inventory(rows)
    except HMCTLSFingerprintError as error:
        error.add_note(
            f"Adapter add acknowledged for {target.uuid}. Reconcile inventory before retrying."
        )
        raise
    except (HMCError, ValueError):
        return None
    expected = adapters._network_identity(response)
    if expected is not None:
        expected = resource_uuid_key(expected)
    candidates = []
    for row in rows:
        identity = _identity(row)
        key = resource_uuid_key(identity.uuid)
        if key in baseline or expected and key != expected:
            continue
        if _matches(identity, spec) and _consistent(response, identity):
            candidates.append(row)
    return candidates[0] if len(candidates) == 1 else None


async def add_network_adapter(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    spec: ClientNetworkAdapterSpec,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> AdapterResult:
    """Submit once. Identify only a new adapter independently matching the request."""
    require_vlan_id("port_vlan_id", spec.port_vlan_id)
    _require_network_integer("slot_number", spec.slot_number, 1, 65535)
    _require_network_integer("virtual_switch_id", spec.virtual_switch_id, 0, 65535)
    spec = adapters._snapshot_creation_spec(spec)
    selected = {
        name: getattr(spec, name)
        for name in adapters._CREATION_VERIFIED_FIELDS
        if getattr(spec, name) is not None
    }
    target = await mutation_target(
        hmc, lpar_name_or_uuid, system_name_or_uuid, ownership_override
    )
    await authorize_lpar_mutation(
        hmc, target.system, target.name, ownership_override=ownership_override
    )
    baseline = adapters._network_inventory_identities(
        await _inventory(hmc, target, corroborate=True)
    )
    response, consistent = await _add(hmc, target, spec)
    row = (
        await _correlate(hmc, target, spec, baseline, response) if consistent else None
    )
    verification = None
    if selected:
        result = adapters._network_verification(
            selected, row["Resource"] if row else None
        )
        verification = NetworkCreationVerification(
            result["status"],
            tuple(result["checked_fields"]),
            tuple(result["mismatched_fields"]),
            tuple(result["unavailable_fields"]),
        )
    return AdapterResult(
        target.uuid,
        response or None,
        target.location,
        verification,
        _identity(row) if row else None,
    )


async def assign_sriov_logical_port(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    selector: InventorySelector,
    capacity_percent: Decimal,
    *,
    system_name_or_uuid: str,
    profile_name: str,
    ownership_override: bool = False,
) -> SriovLogicalPortChangeResult:
    """Assign one exact logical port and retain independent effective and profile observations."""
    target = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        require_system=True,
    )
    return await pcie.assign_sriov_logical_port(
        hmc,
        target,
        selector,
        capacity_percent,
        system_name_or_uuid=target.system_uuid,
        profile_name=profile_name,
        ownership_override=ownership_override,
    )


async def unassign_sriov_logical_port(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    selector: InventorySelector,
    *,
    system_name_or_uuid: str,
    profile_name: str,
    ownership_override: bool = False,
) -> SriovLogicalPortChangeResult:
    """Unassign an exact logical port from its inactive profile."""
    target = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        require_system=True,
    )
    return await pcie.unassign_sriov_logical_port(
        hmc,
        target,
        selector,
        system_name_or_uuid=target.system_uuid,
        profile_name=profile_name,
        ownership_override=ownership_override,
    )
