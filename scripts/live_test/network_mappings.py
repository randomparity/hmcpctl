"""Private ST9 storage evidence for execution and read-only recovery."""

import re
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_xml import _INVALID, _payload, _root, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client import inventory, mapping_inventory
from hmcpctl.client.client_factory import client_from_env
from hmcpctl.client.volume_group_lifecycle import _backings, parent_system
from hmcpctl.documents.storage import checked_storage_selector, storage_mapping_id
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.resources import storage_partition

BASELINE = "ST9 vSCSI mappings (baseline)"
AFTER = "ST9 vSCSI mappings (after delete)"


def _number(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", value):
        raise ValueError("Unreadable partition number")
    return int(value)


def _saved_target(key: str, target: object) -> bool:
    if not isinstance(target, dict) or not re.fullmatch(r"[^/]+/[^/]+", key):
        return False
    kind, name = target["kind"], target["name"]
    if kind not in (
        "VirtualDisk",
        "VirtualOpticalMedia",
        "PhysicalVolume",
        "LogicalUnit",
        "empty optical",
    ):
        return False
    if not isinstance(name, str) or (name == "") != (kind == "empty optical"):
        return False
    for slot in (target["client_slot"], target["server_slot"]):
        if slot is not None and (
            not isinstance(slot, str) or not re.fullmatch(r"[0-9]+", slot)
        ):
            return False
    if "group" in target:
        resource_uuid_key(target["group"])
    return "address" in target and all(
        (field in ("address", "client_slot", "server_slot") and value is None)
        or (field == "name" and value == "")
        or (isinstance(value, str) and bool(value.strip()))
        for field, value in target.items()
    )


def recorded(data: object) -> dict | None:
    """Only compare complete saved observations. A damaged row cannot prove drift."""
    if not isinstance(data, dict) or not isinstance(data.get("mappings"), dict):
        return None
    try:
        resource_uuid_key(data["system"])
        if resource_uuid_key(data["client"]) == resource_uuid_key(data["server"]):
            return None
        if _number(data["client_id"]) == _number(data["server_id"]):
            return None
        checked_storage_selector(data["vios"], "VIOS")
        if not all(
            _saved_target(key, target) for key, target in data["mappings"].items()
        ):
            return None
    except (KeyError, ValueError):
        return None
    return data


def _detail(response: httpx.Response, vios: str, scope: str, local: int) -> Element:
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
        or scalar(node, "PartitionName") != vios
    ):
        raise ValueError("Conflicting grouped VIOS identity")
    return node


def _record_target(
    element: Element,
    mapping: dict[str, Any],
    result: dict[str, dict[str, object]],
    uuid: str,
) -> None:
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
    rows = mapping_inventory._rows(node)
    owners = mapping_inventory._check_ownership(rows, request, scope)
    server = resource_uuid_key(uuid)
    for row in rows:
        if row not in owners or owners[row] == server:
            raise ValueError("Missing or conflicting mapping client")
        _, client_id = mapping_inventory._adapters(row, local)
        if client_id is not None and (
            client_id == local or not 1 <= client_id <= 99_999
        ):
            raise ValueError("Conflicting or invalid mapping client number")
        if row.find("{*}Storage/*[@href]") is not None:
            raise ValueError("Cannot verify linked backing")
    checked = mapping_inventory._checked_rows(
        rows,
        owners,
        uuid,
        local,
        selected=selected,
        partition_id=remote,
        optical_only=False,
    )
    result: dict[str, dict[str, object]] = {}
    for element, mapping in zip(rows, checked, strict=True):
        if owners[element] == selected:
            _record_target(element, mapping, result, uuid)
    return result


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
        response = await hmc._request_with_uuid_path_arguments(
            "GET",
            f"/rest/api/uom/VirtualIOServer/{uuid}?group=ViosSCSIMapping",
            uuid_path_arguments={"vios_uuid": uuid},
            headers=hmc._uom_headers("VirtualIOServer"),
        )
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
    except _INVALID as exc:
        raise HMCError("Incomplete ST9 mapping inventory") from exc
    return {
        "system": system,
        "client": client,
        "client_id": client_id,
        "vios": vios,
        "server_id": server_id,
        "server": server,
        "mappings": mappings,
    }
