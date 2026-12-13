"""Classify every grouped VIOS mapping before applying optical or client filters."""

from __future__ import annotations

from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- type annotations only

import httpx

from hmcpctl.client.inventory import _INVALID, _children, _observations, _placed, number
from hmcpctl.client.volume_group_inventory import (
    _METADATA_ATTRIBUTES,
    _UOM,
    _one,
    _reference,
    _scalar,
)
from hmcpctl.client.volume_group_lifecycle import _backings, parent_system
from hmcpctl.documents.storage import storage_mapping_id
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import is_uuid
from hmcpctl.xmlutil import element_to_dict, localname, require_element_content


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


def _adapters(row: Element, vios_id: int | None) -> int | None:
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
    _single_id(
        vios_id,
        _optional(server, "LocalPartitionID"),
        _optional(client, "RemoteLogicalPartitionID"),
    )
    _single_id(
        _optional(server, "VirtualSlotNumber"), _optional(client, "RemoteSlotNumber")
    )
    _single_id(
        _optional(server, "RemoteSlotNumber"), _optional(client, "VirtualSlotNumber")
    )
    return _single_id(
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
    path = _reference(link.get("href"), request, "")
    prefix = f"/rest/api/uom/ManagedSystem/{system}/LogicalPartition/"
    client = path.removeprefix(prefix)
    if not is_uuid(client):
        raise ValueError("Mapping outside VIOS system")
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


def _rows(node: Element) -> list[Element]:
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
    for field in (
        "Storage",
        "TargetDevice",
        "AssociatedLogicalPartition",
        "ClientAdapter",
        "ServerAdapter",
    ):
        _placed(collection, field, _children(rows, field))
    for row in rows:
        require_element_content(row)
        for field in ("Storage", "TargetDevice"):
            if row.find(_UOM + field) is not None:
                container = _one(row, _UOM + field)
                require_element_content(container)
                if len(container) != 1:
                    raise ValueError("Invalid mapping device")
    return rows


def _optical(
    response: httpx.Response,
    vios: str,
    scope: str | None,
    selected: str | None,
    partition_id: int | None,
    server_id: int | None,
) -> list[dict[str, Any]]:
    [(node, entry)] = _observations(response, "VirtualIOServer", collection=False)
    system = parent_system(entry["Resource"])
    if scope and scope.casefold() != system:
        raise ValueError("Conflicting VIOS parent")
    vios_id = _single_id(server_id, _optional(node, "PartitionID"))
    identities = set()
    clients: dict[int, str] = {}
    numbers: dict[str, int] = {}
    if selected is not None and partition_id is not None:
        clients[partition_id] = selected
        numbers[selected] = partition_id
    result = []
    for element in _rows(node):
        client_id = _adapters(element, vios_id)
        row = element_to_dict(element)
        if not isinstance(row, dict):
            raise HMCError("Invalid mapping. Refresh VIOS inventory.")
        backing = next(_backings([row], {}, vios), None)
        identity = storage_mapping_id(row)
        key = identity or _unmapped(element)
        if key in identities:
            raise ValueError("Duplicate mapping identity")
        identities.add(key)
        if identity is None:
            continue
        client = _client(element, str(response.request.url), system)
        if client_id is not None and (
            clients.setdefault(client_id, client) != client
            or numbers.setdefault(client, client_id) != client_id
        ):
            raise ValueError("Contradictory mapped client identity")
        if (
            backing
            and backing[0] == "VirtualOpticalMedia"
            and (not selected or client == selected)
        ):
            result.append(row)
    return result


def optical_mappings(
    response: httpx.Response,
    vios: str,
    scope: str | None,
    client: str | None,
    partition_id: int | None,
    server_id: int | None,
) -> list[dict[str, Any]]:
    try:
        return _optical(
            response,
            vios,
            scope,
            client.casefold() if client else None,
            partition_id,
            server_id,
        )
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete optical mappings. Refresh the VIOS."
        ) from error
