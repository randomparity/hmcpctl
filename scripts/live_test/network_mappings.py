"""Private ST9 storage evidence for execution and read-only recovery."""

import re
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_xml import _INVALID, _payload, _root, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client import inventory, mapping_inventory
from hmcpctl.client.client_factory import client_from_env
from hmcpctl.client.core import HMCClient
from hmcpctl.client.volume_group_lifecycle import _backings, parent_system
from hmcpctl.documents.storage import (
    MAPPING_NAME_FIELDS,
    checked_storage_selector,
    storage_mapping_id,
)
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.resources import storage_partition

BASELINE = "ST9 vSCSI mappings (baseline)"
AFTER = "ST9 vSCSI mappings (after delete)"
_NAME_FIELDS = MAPPING_NAME_FIELDS | {"LogicalUnit": "UnitName"}


def _number(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", value):
        raise ValueError("Unreadable partition number")
    return int(value)


_SCOPE_FIELDS = {
    "system",
    "client",
    "client_id",
    "server",
    "server_id",
    "vios",
    "mappings",
}
_TARGET_FIELDS = {"kind", "name", "address", "client_slot", "server_slot"}
_BACKING_FIELDS = {
    "UniqueDeviceID",
    "VolumeUniqueID",
    "MediaUDID",
    "UnitUDID",
    "LogicalUnitUDID",
    "UDID",
    "group",
}


def _exact(value: object) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Invalid mapping identity")
    return value


def _check_backing(target: dict) -> None:
    kind, name = target["kind"], target["name"]
    if kind == "empty optical":
        if name != "" or _BACKING_FIELDS.intersection(target):
            raise ValueError("Unexpected optical backing")
        return
    if kind not in (
        "VirtualDisk",
        "VirtualOpticalMedia",
        "PhysicalVolume",
        "LogicalUnit",
    ):
        raise ValueError("Unknown mapping kind")
    _exact(name)
    if kind == "PhysicalVolume" and "UniqueDeviceID" not in target:
        raise ValueError("Missing physical volume identity")
    if "group" in target and resource_uuid_key(target["group"]) != target["group"]:
        raise ValueError("Invalid group key")


def _check_target(target: object) -> dict:
    if not isinstance(target, dict) or not _TARGET_FIELDS <= target.keys():
        raise ValueError("Incomplete mapping target")
    _check_backing(target)
    extra = target.keys() - _TARGET_FIELDS
    if extra - _BACKING_FIELDS - {"adapter", "target"}:
        raise ValueError("Unknown mapping field")
    for field in extra:
        _exact(target[field])
    address = target["address"]
    if address is not None and (not isinstance(address, str) or not address.strip()):
        raise ValueError("Invalid mapping address")
    for field in ("client_slot", "server_slot"):
        slot = target[field]
        if slot is not None and (
            not _exact(slot).isascii() or not slot.isdecimal() or str(int(slot)) != slot
        ):
            raise ValueError("Invalid mapping slot")
    return target


def _check_mappings(mappings: dict) -> None:
    targets = []
    owners, identities = {}, {}
    for key, value in mappings.items():
        adapter, device = _exact(key).split("/")
        _exact(adapter)
        targets.append(_exact(device))
        target = _check_target(value)
        # This projection has one client and one VIOS. Each known slot or UDID
        # names one adapter, which can expose several different targets.
        for field in ("adapter", "server_slot", "client_slot"):
            identity = target.get(field)
            if identity is not None:
                mapping_inventory._claim(owners, (field, identity), adapter)
                mapping_inventory._claim(identities, (field, adapter), identity)
    inventory._duplicates(targets)


def _validated(data: object) -> dict:
    if (
        not isinstance(data, dict)
        or data.keys() != _SCOPE_FIELDS
        or not isinstance(data["mappings"], dict)
    ):
        raise ValueError("Incomplete ST9 mapping scope")
    resource_uuid_key(data["system"])
    server = resource_uuid_key(data["server"])
    if server != data["server"] or server == resource_uuid_key(data["client"]):
        raise ValueError("Invalid mapping participants")
    if _number(data["client_id"]) == _number(data["server_id"]):
        raise ValueError("Invalid mapping partition numbers")
    checked_storage_selector(_exact(data["vios"]), "VIOS")
    _check_mappings(data["mappings"])
    return data


def recorded(data: object) -> dict | None:
    """Only compare complete saved observations. A damaged row cannot prove drift."""
    try:
        return _validated(data)
    except ValueError:
        return None


def _detail(
    response: httpx.Response, vios: str | None, scope: str, local: int
) -> Element:
    payload = _payload(response, response.request.url.path)
    if not payload:
        raise ValueError("Missing VIOS detail")
    # The inventory projection discards the Atom envelope. Check for orphaned
    # client links there before accepting even an explicitly empty collection.
    root = _root(payload)
    inventory._placed(
        root,
        "AssociatedLogicalPartition",
        root.findall(
            ".//{*}VirtualIOServer/{*}VirtualSCSIMappings/"
            "{*}VirtualSCSIMapping/{*}AssociatedLogicalPartition"
        ),
    )
    [(node, entry)] = inventory._document_rows(
        response, "VirtualIOServer", payload, collection=False
    )
    if (
        parent_system(entry["Resource"]) != scope
        or inventory.number(node, "PartitionID") != local
        or (vios is not None and scalar(node, "PartitionName") != vios)
    ):
        raise ValueError("Conflicting grouped VIOS identity")
    return node


def _record_target(
    element: Element,
    mapping: dict[str, Any],
    result: dict[str, dict[str, object]],
    uuid: str,
) -> dict[str, object]:
    # Unloaded optical drives yield no backing, but still register a target.
    list(_backings([mapping], result, uuid))
    key = storage_mapping_id(mapping)
    if key is None:
        raise ValueError("Unidentified mapping")
    target = result[key]
    target["address"] = element.findtext("{*}TargetDevice/*/{*}LogicalUnitAddress")
    server = element.find("{*}ServerAdapter")
    client = element.find("{*}ClientAdapter")
    for role, adapter, peer in (("server", server, client), ("client", client, server)):
        slot = mapping_inventory._single_id(
            mapping_inventory._optional(adapter, "VirtualSlotNumber"),
            mapping_inventory._optional(peer, "RemoteSlotNumber"),
        )
        target[role + "_slot"] = None if slot is None else str(slot)
    return target


def _owned_rows(
    node: Element,
    request: str,
    uuid: str,
    *,
    scope: str,
    local: int,
    selected: str | None = None,
    remote: int | None = None,
) -> list[tuple[Element, dict[str, Any], str | None]]:
    """Check every row. Only an unfiltered read accepts an adapter with no mapping."""
    rows = mapping_inventory._rows(node)
    owners = mapping_inventory._check_ownership(rows, request, scope)
    server = resource_uuid_key(uuid)
    numbered: set[str | None] = set()
    for row in rows:
        owner = owners.get(row)
        if owner == server or (owner is None and selected is not None):
            raise ValueError("Missing or conflicting mapping client")
        _, client_id = mapping_inventory._adapters(row, local)
        if client_id is not None and (
            client_id == local or not 1 <= client_id <= 99_999
        ):
            raise ValueError("Conflicting or invalid mapping client number")
        if client_id is not None:
            numbered.add(owner)
        if row.find("{*}Storage/*[@href]") is not None:
            raise ValueError("Cannot verify linked backing")
    # Adapters with no mapping name their client only by number, so their slots
    # can be compared only with clients whose number is known.
    if selected is None and not numbered.issuperset(owners.values()):
        raise ValueError("Missing mapping client number")
    checked = mapping_inventory._checked_rows(
        rows,
        owners,
        uuid,
        local,
        selected=selected,
        partition_id=remote,
        optical_only=False,
    )
    return [
        (row, mapping, owners.get(row))
        for row, mapping in zip(rows, checked, strict=True)
    ]


def _snapshot(
    node: Element,
    request: str,
    uuid: str,
    *,
    scope: str,
    local: int,
    selected: str,
    remote: int,
) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for element, mapping, owner in _owned_rows(
        node, request, uuid, scope=scope, local=local, selected=selected, remote=remote
    ):
        if owner == selected:
            _record_target(element, mapping, result, uuid)
    return result


async def _grouped(hmc: HMCClient, uuid: str) -> httpx.Response:
    return await hmc._request_with_uuid_path_arguments(
        "GET",
        f"/rest/api/uom/VirtualIOServer/{uuid}?group=ViosSCSIMapping",
        uuid_path_arguments={"vios_uuid": uuid},
        headers=hmc._uom_headers("VirtualIOServer"),
    )


async def read(
    system: str, client: str, client_id: str, vios: str, server_id: str
) -> dict[str, Any]:
    """Require one identified owner per mapping, even outside the client filter."""
    scope, selected = resource_uuid_key(system), resource_uuid_key(client)
    remote, local = _number(client_id), _number(server_id)
    checked_storage_selector(vios, "VIOS")
    if remote == local:
        raise ValueError("Invalid serving VIOS selection")
    async with client_from_env() as hmc:
        uuid, parent, number = await storage_partition(hmc, vios, system, vios=True)
        server = resource_uuid_key(uuid)
        if resource_uuid_key(parent) != scope or number != local or server == selected:
            raise ValueError("Conflicting mapping server")
        response = await _grouped(hmc, uuid)
    try:
        node = _detail(response, vios, scope, local)
        mappings = _snapshot(
            node,
            str(response.request.url),
            uuid,
            scope=scope,
            local=local,
            selected=selected,
            remote=remote,
        )
        return _validated(
            {
                "system": system,
                "client": client,
                "client_id": client_id,
                "vios": vios,
                "server_id": server_id,
                "server": server,
                "mappings": mappings,
            }
        )
    except _INVALID as exc:
        raise HMCError("Incomplete ST9 mapping inventory") from exc


async def read_all(system: str, uuid: str, server_id: int) -> dict[str, Any]:
    """Return each client's disk mappings and the adapters that have none.

    The caller supplies the VIOS identity saved at the start of the run. The reply must
    match it, so this costs one GET.
    """
    scope, server = resource_uuid_key(system), resource_uuid_key(uuid)
    async with client_from_env() as hmc:
        response = await _grouped(hmc, uuid)
    try:
        node = _detail(response, None, scope, server_id)
        mappings: dict[str, dict[str, object]] = {}
        unmapped = []
        for element, mapping, client in _owned_rows(
            node, str(response.request.url), uuid, scope=scope, local=server_id
        ):
            if client is None:
                unmapped.append(mapping_inventory._unmapped(element))
                continue
            target = _record_target(element, mapping, mappings, uuid)
            # Parsing strips the name, so compare it with the text the HMC sent.
            field = _NAME_FIELDS.get(str(target["kind"]))
            if (
                field
                and element.findtext(f"{{*}}Storage/*/{{*}}{field}") != target["name"]
            ):
                raise ValueError("Inexact backing name")
            device = element.findtext("{*}TargetDevice/*/{*}TargetName")
            target.update(client=client, device=device)
    except _INVALID as exc:
        raise HMCError("Incomplete or conflicting VIOS mapping inventory") from exc
    return {
        "system": scope,
        "server": server,
        "server_id": server_id,
        "mappings": mappings,
        "unmapped": unmapped,
    }
