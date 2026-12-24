"""Classify every grouped VIOS mapping before applying optical or client filters."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element  # nosec B405 -- type annotations only

import httpx

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client.client_storage import lpar_uuid_from_href
from hmcpctl.client.inventory import (
    _INVALID,
    _children,
    _duplicates,
    _observations,
    _placed,
    number,
)
from hmcpctl.client.volume_group_inventory import (
    _METADATA_ATTRIBUTES,
    _UOM,
    _one,
    _path,
    _reference,
    _scalar,
)
from hmcpctl.client.volume_group_lifecycle import _backings, parent_system
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import element_to_dict, localname, require_element_content

# Taken to mean "any" partition or slot. Constructed data: no capture shows it (#2466).
_ANY = 65535


def _single_id(*values: int | None) -> int | None:
    known = {value for value in values if value is not None}
    if len(known) > 1:
        raise ValueError("Conflicting adapter or partition IDs")
    return next(iter(known), None)


def _optional(node: Element | None, field: str) -> int | None:
    return (
        number(node, field)
        if node is not None and node.find(_UOM + field) is not None
        else None
    )


def _adapters(row: Element, vios_id: int | None) -> tuple[int | None, int | None]:
    server = _one(row, _UOM + "ServerAdapter")
    client = row.find(_UOM + "ClientAdapter")
    if client is not None:
        _one(row, _UOM + "ClientAdapter")
    for node, role in ((server, "Server"), (client, "Client")):
        if (
            node is not None
            and node.find(_UOM + "AdapterType") is not None
            and _scalar(node, _UOM + "AdapterType") != role
        ):
            raise ValueError("Conflicting adapter type")
    vios_id = _single_id(
        vios_id,
        _optional(server, "LocalPartitionID"),
        _optional(client, "RemoteLogicalPartitionID"),
    )
    return vios_id, _single_id(
        _optional(server, "RemoteLogicalPartitionID"),
        _optional(client, "LocalPartitionID"),
    )


def _client(row: Element, request: str, system: str) -> str:
    link = _one(row, _UOM + "AssociatedLogicalPartition")
    if (
        len(link)
        or (link.text or "").strip()
        or link.get("rel") != "related"
        or link.attrib.keys() - (_METADATA_ATTRIBUTES | {"rel", "href"})
    ):
        raise ValueError("Invalid mapping client link")
    href = link.get("href", "")
    path = _reference(href, request, "")
    prefix = f"/rest/api/uom/ManagedSystem/{system}/LogicalPartition/"
    client = path.removeprefix(prefix)
    if (
        not is_uuid(client)
        or path != _path(urlsplit(href).path)
        or resource_uuid_key(lpar_uuid_from_href(href)) != client
    ):
        raise ValueError("Invalid or conflicting mapping client identity")
    return client


def _unmapped(row: Element) -> str:
    if any(localname(child.tag) not in {"Metadata", "ServerAdapter"} for child in row):
        raise ValueError("Incomplete mapping")
    adapter = _one(row, _UOM + "ServerAdapter")
    for field in ("VirtualSlotNumber", "RemoteLogicalPartitionID", "RemoteSlotNumber"):
        number(adapter, field)
    name = _scalar(adapter, _UOM + "AdapterName")
    if "/" in name:
        raise ValueError("Invalid adapter name")
    return name


def _mapping_evidence(collection: Element, rows: list[Element]) -> None:
    for field in (
        "Storage",
        "TargetDevice",
        "AssociatedLogicalPartition",
        "ClientAdapter",
        "ServerAdapter",
    ):
        _placed(collection, field, _children(rows, field))
    adapters = [
        adapter
        for row in rows
        for adapter in row
        if localname(adapter.tag) in {"ClientAdapter", "ServerAdapter"}
    ]
    for field in (
        "VirtualSlotNumber",
        "RemoteSlotNumber",
        "LocalPartitionID",
        "RemoteLogicalPartitionID",
    ):
        _placed(collection, field, _children(adapters, field))
    servers = _children(rows, "ServerAdapter")
    _placed(collection, "BackingDeviceName", _children(servers, "BackingDeviceName"))
    _placed(collection, "AdapterName", _children(adapters, "AdapterName"))
    targets = [
        device for target in _children(rows, "TargetDevice") for device in target
    ]
    _placed(collection, "TargetName", _children(targets, "TargetName"))
    _placed(collection, "LogicalUnitAddress", _children(targets, "LogicalUnitAddress"))
    for target in targets:
        if target.find(_UOM + "LogicalUnitAddress") is not None:
            _scalar(target, _UOM + "LogicalUnitAddress")
    storage = _children(rows, "Storage")
    for kind, field in (
        ("VirtualOpticalMedia", "MediaName"),
        ("VirtualDisk", "DiskName"),
        ("PhysicalVolume", "VolumeName"),
        ("LogicalUnit", "UnitName"),
    ):
        _placed(collection, field, _children(_children(storage, kind), field))


def _collection_rows(node: Element) -> list[Element]:
    collection = _one(node, _UOM + "VirtualSCSIMappings")
    if collection.get(
        "group", "ViosSCSIMapping"
    ) != "ViosSCSIMapping" or collection.attrib.keys() - (
        _METADATA_ATTRIBUTES | {"group"}
    ):
        raise ValueError("Unexpected mapping projection")
    if any(
        localname(child.tag) not in {"Metadata", "VirtualSCSIMapping"}
        for child in collection
    ):
        raise ValueError("Unexpected mapping member")
    rows = collection.findall(_UOM + "VirtualSCSIMapping")
    _mapping_evidence(collection, rows)
    return rows


def _rows(node: Element) -> list[Element]:
    rows = _collection_rows(node)
    for row in rows:
        require_element_content(row)
        for field in ("Storage", "TargetDevice"):
            if row.find(_UOM + field) is not None:
                container = _one(row, _UOM + field)
                require_element_content(container)
                if len(container) != 1:
                    raise ValueError("Invalid mapping device")
    return rows


def _claim(owners: dict, key: object, owner: object) -> None:
    if owners.setdefault(key, owner) != owner:
        raise ValueError("Contradictory mapping ownership")


def _check_ownership(
    rows: list[Element], request: str, system: str
) -> dict[Element, str]:
    """One VIOS adapter serves one client but can expose several different targets."""
    targets: list[str] = []
    owners: dict[str, str | None] = {}
    devices: dict[str, str] = {}
    identifiers: dict[str, str] = {}
    clients = {}
    for row in rows:
        adapter = _one(row, _UOM + "ServerAdapter")
        name = _scalar(adapter, _UOM + "AdapterName")
        if adapter.find(_UOM + "UniqueDeviceID") is not None:
            device = _scalar(adapter, _UOM + "UniqueDeviceID")
            _claim(devices, device, name)
            _claim(identifiers, name, device)
        if row.find(_UOM + "TargetDevice") is None:
            if _unmapped(row) in owners:
                raise ValueError("Repeated unmapped server adapter")
            owners[name] = None
            continue
        client = _client(row, request, system)
        _claim(owners, name, client)
        clients[row] = client
        target = _scalar(_one(row, _UOM + "TargetDevice")[0], _UOM + "TargetName")
        targets.append(target)
    _duplicates(targets)
    return clients


def _check_slots(
    rows: list[Element], clients: dict[Element, str], numbers: dict[str, int]
) -> None:
    """Claim both ends of each adapter using all known partition numbers."""
    servers: dict[int, str] = {}
    remotes: dict[tuple[int | str, int], str | None] = {}
    server_slots: dict[str, int] = {}
    client_slots: dict[str, int] = {}
    for row in rows:
        server = _one(row, _UOM + "ServerAdapter")
        client = row.find(_UOM + "ClientAdapter")
        name = _scalar(server, _UOM + "AdapterName")
        slot = _single_id(
            _optional(server, "VirtualSlotNumber"),
            _optional(client, "RemoteSlotNumber"),
        )
        remote = _single_id(
            _optional(server, "RemoteSlotNumber"),
            _optional(client, "VirtualSlotNumber"),
        )
        if slot is not None:
            _claim(servers, slot, name)
            _claim(server_slots, name, slot)
        if remote is not None:
            partition = (
                numbers.get(clients[row], clients[row])
                if row in clients
                else number(server, "RemoteLogicalPartitionID")
            )
            open_to_any = row not in clients and partition == remote == _ANY
            _claim(remotes, (partition, remote), None if open_to_any else name)
            _claim(client_slots, name, remote)


def _checked_rows(
    rows: list[Element],
    owners: dict[Element, str],
    vios: str,
    vios_id: int | None,
    *,
    selected: str | None,
    optical_only: bool = True,
    partition_id: int | None,
) -> list[dict[str, Any]]:
    clients: dict[int, str] = {}
    numbers: dict[str, int] = {}
    if selected is not None and partition_id is not None:
        clients[partition_id] = selected
        numbers[selected] = partition_id
    for element in rows:
        vios_id, client_id = _adapters(element, vios_id)
        if client_id is not None and element in owners:
            client = owners[element]
            _claim(clients, client_id, client)
            _claim(numbers, client, client_id)
    _check_slots(rows, owners, numbers)

    result = []
    for element in rows:
        row = element_to_dict(element)
        if not isinstance(row, dict):
            raise HMCError("Invalid mapping. Refresh VIOS inventory.")
        backing = next(_backings([row], {}, vios), None)
        if not optical_only or (
            backing
            and backing[0] == "VirtualOpticalMedia"
            and (not selected or owners[element] == selected)
        ):
            result.append(row)
    return result


def optical_mappings(
    response: httpx.Response,
    vios: str,
    *,
    scope: str | None,
    client: str | None,
    partition_id: int | None,
    server_id: int | None,
    server_name: str | None,
) -> list[dict[str, Any]]:
    try:
        [(node, entry)] = _observations(response, "VirtualIOServer", collection=False)
        system = parent_system(entry["Resource"])
        if scope and resource_uuid_key(scope) != system:
            raise ValueError("Conflicting VIOS parent")
        if (
            server_name is not None
            and _scalar(node, _UOM + "PartitionName") != server_name
        ):
            raise ValueError("Conflicting VIOS name")
        vios_id = _single_id(server_id, _optional(node, "PartitionID"))
        rows = _rows(node)
        owners = _check_ownership(rows, str(response.request.url), system)
        return _checked_rows(
            rows,
            owners,
            vios,
            vios_id,
            selected=resource_uuid_key(client) if client else None,
            partition_id=partition_id,
        )
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete optical mappings. Refresh the VIOS."
        ) from error
