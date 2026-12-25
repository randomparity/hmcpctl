"""Single-observation REST ownership checks for ST9's adapters and networks."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_contracts import validate_storage_adapter_type
from hmcpctl.documents.lpar import PARTITION_TYPES
from hmcpctl.operations.virtualization.adapters import paired_identity

SCSI = "VirtualSCSIClientAdapter"
FC = "VirtualFibreChannelClientAdapter"
REMOTE_FIELDS = {
    SCSI: ("RemoteLogicalPartitionID", "RemoteSlotNumber"),
    FC: ("ConnectingPartitionID", "ConnectingVirtualSlotNumber"),
}
SYSTEM = "ManagedSystem"
CLIENT = "LogicalPartition"
VIOS = "VirtualIOServer"
SWITCH = "VirtualSwitch"
NETWORK = "VirtualNetwork"
_COMMON = {
    "UUID",
    "uuid",
    "ResourceType",
    "SystemName",
    "SystemUUID",
    "ManagedSystemUUID",
    "AssociatedManagedSystem",
}
_ENTRY = _COMMON | {"link", "Resource"}
_STORAGE_ENTRY = _ENTRY | {"paired_identity"}
_RESOURCE = _COMMON | {"Metadata"}
_PARTITION = _RESOURCE | {
    "PartitionUUID",
    "PartitionType",
    "PartitionName",
    "PartitionID",
    "PartitionState",
}
_ADAPTER = _RESOURCE | {
    "AdapterUUID",
    "AdapterType",
    "PartitionUUID",
    "LocalPartitionID",
    "VirtualSlotNumber",
    "ConnectingPartition",
}
_RESOURCE_FIELDS = {
    SYSTEM: _RESOURCE,
    CLIENT: _PARTITION,
    VIOS: _PARTITION,
    SCSI: _ADAPTER | set(REMOTE_FIELDS[SCSI]),
    FC: _ADAPTER | {"WWPNs", *REMOTE_FIELDS[FC]},
}
_OWNER_FIELDS = _STORAGE_ENTRY.union(*_RESOURCE_FIELDS.values()) | {
    "PortVLANID",
    "Atom",
    "AtomID",
    "remote_partition_id",
    "remote_slot",
    "remote_vios_uuid",
    "wwpns",
    "text",
    "href",
    "value",
}


def _mapping(value: object) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    raise ValueError("Unreadable REST ownership fields")


def _attributes(wrapper: Mapping) -> None:
    attrs = _mapping(wrapper.get("@attrs", {}))
    if attrs.keys() & _OWNER_FIELDS or not all(
        isinstance(v, str) for v in attrs.values()
    ):
        raise ValueError("Invalid REST ownership attributes")


def _text(value: object) -> str:
    if isinstance(value, Mapping) and set(value) == {"text", "@attrs"}:
        _attributes(value)
        value = value["text"]
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Expected one exact REST ownership value")
    return value


def _number(value: object, *, slot: bool = False) -> int:
    text = _text(value)
    if not re.fullmatch(r"[0-9]{1,5}", text) or (not slot and int(text) == 0):
        raise ValueError("Invalid REST partition or slot number")
    return int(text)


def _same(value: object, expected: str) -> None:
    if resource_uuid_key(value) != resource_uuid_key(expected):
        raise ValueError("Conflicting REST resource identity")


def _path(href: object, kind: str, parents: tuple[tuple[str, str], ...]) -> str:
    if not isinstance(href, str) or re.search(r"[\s\\\x00-\x1f]", href):
        raise ValueError("Invalid REST ownership link")
    parsed = urlsplit(href)
    if parsed.scheme and (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
    ):
        raise ValueError("Invalid REST ownership URL")
    parts = parsed.path.removesuffix("/").split("/")
    if parts[:4] != ["", "rest", "api", "uom"] or parts[-2] != kind:
        raise ValueError("Unexpected REST ownership path")
    prefix = parts[4:-2]
    if len(prefix) % 2 or len(prefix) > len(parents) * 2:
        raise ValueError("Invalid REST parent chain")
    for index, (role, expected) in enumerate(reversed(parents), 1):
        if len(prefix) < 2 * index:
            break
        if prefix[-2 * index] != role:
            raise ValueError("Unexpected REST parent role")
        _same(prefix[-2 * index + 1], expected)
    return resource_uuid_key(parts[-1])


def _related(value: object, kind: str, parents: tuple[tuple[str, str], ...]) -> str:
    link = _mapping(value)
    if (
        link.keys() - {"href", "ksv", "rel"}
        or link.get("rel", "related") != "related"
        or not isinstance(link.get("ksv", ""), str)
    ):
        raise ValueError("Ambiguous REST ownership link")
    return _path(link.get("href"), kind, parents)


def switch_of(fields: Mapping, kind: str, system: str) -> tuple[int, str]:
    """The ID and UUID of the switch that one network or Ethernet adapter names."""
    if kind == NETWORK:
        number, link = fields.get("VswitchID"), fields.get("AssociatedSwitch")
    else:
        number = fields.get("VirtualSwitchID")
        link = _mapping(fields.get("AssociatedVirtualSwitch")).get("link")
    return _number(number, slot=True), _related(link, SWITCH, ((SYSTEM, system),))


def _at_position(value: object, allowed: set[str]) -> Mapping[str, Any]:
    """Check known claims here, leaving unrelated resource subtrees alone."""
    fields = _mapping(value)
    _attributes(fields)
    if fields.keys() & (_OWNER_FIELDS - allowed):
        raise ValueError("Misplaced REST ownership field")
    return fields


def _identity(entry: Mapping, resource: Mapping, kind: str) -> str:
    identity = entry.get("UUID")
    if not isinstance(identity, str) or not identity:
        raise ValueError("Missing REST resource UUID")
    resource_uuid_key(identity)
    if entry.get("ResourceType", kind) != kind:
        raise ValueError("Wrong REST resource kind")
    if "uuid" in entry:
        _same(entry["uuid"], identity)
    metadata = _at_position(resource.get("Metadata", {}), {"Atom"})
    raw_atom = metadata.get("Atom", {})
    atom = _at_position({} if raw_atom == "" else raw_atom, {"AtomID"})
    if "AtomID" in atom:
        _same(_text(atom["AtomID"]), identity)
    _resource_identity(resource, identity, kind)
    return identity


def _resource_identity(resource: Mapping, identity: str, kind: str) -> None:
    if "ResourceType" in resource and _text(resource["ResourceType"]) != kind:
        raise ValueError("Resource contradicts the REST entry kind")
    for field in ("UUID", "uuid"):
        if field in resource:
            _same(_text(resource[field]), identity)
    if kind in REMOTE_FIELDS and "AdapterUUID" in resource:
        _same(_text(resource["AdapterUUID"]), identity)
    if kind in (CLIENT, VIOS) and "PartitionUUID" in resource:
        _same(_text(resource["PartitionUUID"]), identity)


@dataclass(frozen=True)
class Owners:
    """Validated client and VIOS identities in one scoped REST inventory."""

    system_name: str
    system: str
    client: str
    number: int
    servers: dict[int, str]
    owner_ids: set[str]
    server_names: dict[int, str]


def _entry(
    data: object, kind: str, system_name: str, parents: tuple[tuple[str, str], ...]
):
    entry = _mapping(data)
    allowed = _STORAGE_ENTRY if kind in REMOTE_FIELDS else _ENTRY
    if "Resource" in entry:
        _at_position(entry, allowed)
        resource = _at_position(entry["Resource"], _RESOURCE_FIELDS[kind])
    else:
        resource = _at_position(entry, allowed | _RESOURCE_FIELDS[kind])
    identity = _identity(entry, resource, kind)
    if entry.get("link") is not None:
        _same(_path(entry["link"], kind, parents), identity)
    system = parents[0][1] if parents else identity
    _system_scope(resource, system_name, system)
    if resource is not entry:
        _system_scope(entry, system_name, system)
    return identity, resource


def _system_scope(fields: Mapping, system_name: str, system: str) -> None:
    if "SystemName" in fields and _text(fields["SystemName"]) != system_name:
        raise ValueError("Wrong REST system name")
    if "AssociatedManagedSystem" in fields:
        _same(_related(fields["AssociatedManagedSystem"], SYSTEM, ()), system)
    for key in ("SystemUUID", "ManagedSystemUUID"):
        if key in fields:
            _same(_text(fields[key]), system)


def system_identity(data: object, name: str) -> str:
    """Check the selected system and preserve its returned spelling."""
    return _entry(data, SYSTEM, name, ())[0]


def _partition(data: object, kind: str, name: str, system: str):
    identity, fields = _entry(data, kind, name, ((SYSTEM, system),))
    if "PartitionState" in fields:
        _text(fields["PartitionState"])
    roles = ("Virtual IO Server",) if kind == VIOS else PARTITION_TYPES
    if "PartitionType" in fields and _text(fields["PartitionType"]) not in roles:
        raise ValueError("Wrong REST partition role")
    if resource_uuid_key(identity) == resource_uuid_key(system):
        raise ValueError("Partition reuses the system identity")
    return identity, fields


def client_identity(
    data: object, system_name: str, system: str, client: str, number: str
) -> str:
    """Check the supplied fields of the possibly sparse partition probe."""
    identity, fields = _partition(data, CLIENT, system_name, system)
    if "PartitionName" in fields and _text(fields["PartitionName"]) != client:
        raise ValueError("Wrong REST client name")
    if "PartitionID" in fields and str(_number(fields["PartitionID"])) != number:
        raise ValueError("Wrong REST client number")
    _inactive(fields)
    return identity


def _inactive(fields: Mapping) -> None:
    if (
        "PartitionState" in fields
        and _text(fields["PartitionState"]) != "not activated"
    ):
        raise ValueError("Unexpected REST client state")


def _members(data: object) -> list:
    envelope = _at_position(data, set())
    rows = envelope.get("entries")
    if not isinstance(rows, list) or envelope.get("unreadable_systems") != []:
        raise ValueError("Incomplete REST partition inventory")
    return rows


def owners(
    system_name: str, system: str, client: str, lpars: object, vioses: object
) -> Owners:
    """Resolve the client after checking both complete, system-scoped lists."""
    identities = {resource_uuid_key(system)}
    names: set[str] = set()
    by_number: dict[int, str] = {}
    servers: dict[int, str] = {}
    server_names: dict[int, str] = {}
    selected = None
    for kind, data in ((CLIENT, lpars), (VIOS, vioses)):
        for row in _members(data):
            raw, fields = _partition(row, kind, system_name, system)
            identity = resource_uuid_key(raw)
            name = _text(fields.get("PartitionName"))
            number = _number(fields.get("PartitionID"))
            if identity in identities or name in names or number in by_number:
                raise ValueError("Duplicate REST partition identity")
            identities.add(identity)
            names.add(name)
            by_number[number] = identity
            if kind == VIOS:
                servers[number] = identity
                server_names[number] = name
            elif name == client:
                _inactive(fields)
                selected = number
    if selected is None:
        raise ValueError("REST client absent from scoped inventory")
    return Owners(
        system_name,
        system,
        by_number[selected],
        selected,
        servers,
        identities,
        server_names,
    )


def _local(fields: Mapping, scope: Owners | None) -> None:
    if "PartitionUUID" in fields:
        if scope is None:
            raise ValueError("Cannot verify a client without scoped owners")
        _same(_text(fields["PartitionUUID"]), scope.client)
    if "LocalPartitionID" in fields:
        local = _number(fields["LocalPartitionID"])
        if scope and local != scope.number:
            raise ValueError("Wrong REST adapter client")


def _remote(fields: Mapping, kind: str, scope: Owners | None) -> None:
    partition, slot = REMOTE_FIELDS[kind]
    number = _number(fields[partition]) if partition in fields else None
    if scope is not None and number is not None and number not in scope.servers:
        raise ValueError("Unknown REST VIOS number")
    if slot in fields:
        _number(fields[slot], slot=True)
    if "ConnectingPartition" in fields:
        if scope is None:
            raise ValueError("Cannot verify a peer without scoped owners")
        peer = _related(fields["ConnectingPartition"], VIOS, ((SYSTEM, scope.system),))
        possible = (
            scope.servers.values() if number is None else (scope.servers[number],)
        )
        if peer not in possible:
            raise ValueError("Wrong REST VIOS link")


def _projection(entry: Mapping, fields: Mapping, kind: str) -> None:
    if "WWPNs" in fields:
        _text(fields["WWPNs"])
    raw = paired_identity(fields, validate_storage_adapter_type(kind))
    if "WWPNs" in fields and (not raw["wwpns"] or len(set(raw["wwpns"])) != 2):
        raise ValueError("Invalid REST port pair")
    if "paired_identity" not in entry:
        return
    reported = _mapping(entry["paired_identity"])
    if reported.keys() != raw.keys():
        raise ValueError("Unexpected REST projection")
    for key, value in reported.items():
        if key == "remote_vios_uuid" and raw[key] is not None:
            _same(value, raw[key])
        elif type(value) is not type(raw[key]) or value != raw[key]:
            raise ValueError("REST projection contradicts resource")


def _adapter(entry: Mapping, kind: str, scope: Owners | None) -> tuple[str, dict]:
    parents = ((SYSTEM, scope.system), (CLIENT, scope.client)) if scope else ()
    identity, fields = _entry(entry, kind, scope.system_name if scope else "", parents)
    if scope and resource_uuid_key(identity) in scope.owner_ids:
        raise ValueError("Adapter reuses an owner UUID")
    if _text(fields.get("AdapterType", "Client")) != "Client":
        raise ValueError("Wrong REST adapter role")
    _local(fields, scope)
    _remote(fields, kind, scope)
    _projection(entry, fields, kind)
    normalized = dict(fields)
    for key in ("LocalPartitionID", *REMOTE_FIELDS[kind]):
        if key in fields:
            normalized[key] = _text(fields[key])
    normalized["VirtualSlotNumber"] = str(
        _number(fields.get("VirtualSlotNumber"), slot=True)
    )
    return identity, normalized


def adapters(
    data: object, kind: str, scope: Owners | None
) -> dict[str, Mapping[str, object]]:
    """Index complete validated lists by wire UUID only after rejecting aliases."""
    if not isinstance(data, list) or kind not in REMOTE_FIELDS:
        raise ValueError("Expected a paired REST adapter listing")
    seen: set[str] = set()
    slots: set[str] = set()
    result = {}
    for entry in data:
        identity, fields = _adapter(_mapping(entry), kind, scope)
        key = resource_uuid_key(identity)
        slot = fields["VirtualSlotNumber"]
        if key in seen or slot in slots:
            raise ValueError("Duplicate REST adapter identity or slot")
        slots.add(slot)
        seen.add(key)
        result[identity] = fields
    return result


def created(data: object, kind: str, scope: Owners) -> dict:
    """Require the kind and both remote fields for a successful creation."""
    entry = _mapping(data)
    identity, fields = _adapter(entry, kind, scope)
    if (
        "Resource" not in entry
        or entry.get("ResourceType") != kind
        or not set(REMOTE_FIELDS[kind]) <= fields.keys()
    ):
        raise ValueError("Incomplete REST adapter creation")
    return {"UUID": identity, "ResourceType": kind, "Resource": fields}
