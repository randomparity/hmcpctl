"""Checks for the ST9 FC-port and vFC group label inventories."""

from __future__ import annotations

import re

from hmcpctl._resource_uuid import resource_uuid_key
from live_test.network_rest import Owners

Rows = dict[str, dict[str, str]]
Inventory = tuple[Rows, Rows]
_PORT_FIELDS = {"name", "lpar_id", "port_name", "port_label", "port_phys_loc"}
_GROUP_FIELDS = {"name", "resource", "type", "vios", "vios_names", "vios_ids"}


def serving_owner(owners: Owners, mapping: dict, name: str, number: str) -> bool:
    """The mapping and selected REST inventories identify one serving VIOS."""
    if not re.fullmatch(r"[1-9][0-9]{0,4}", number):
        return False
    server = owners.servers.get(int(number))
    return (
        owners.server_names.get(int(number)) == name
        and mapping.get("vios") == name
        and mapping.get("server_id") == number
        and resource_uuid_key(mapping.get("server")) == server
        and mapping.get("client_id") == str(owners.number)
        and resource_uuid_key(mapping.get("client")) == owners.client
        and resource_uuid_key(mapping.get("system")) == resource_uuid_key(owners.system)
    )


def _plain(value: str) -> bool:
    return bool(value.strip()) and not re.search(r"[\x00-\x1f\x7f]", value)


def _rows(data: object, key: str, fields: set[str]) -> Rows:
    if not isinstance(data, list):
        raise TypeError("Unreadable label inventory")
    result: Rows = {}
    for row in data:
        if not isinstance(row, dict) or row.keys() - fields:
            raise ValueError("Unrecognized label columns")
        if not all(isinstance(value, str) for value in row.values()):
            raise ValueError("Non-text label field")
        name = row.get(key, "")
        if not _plain(name) or name.strip() != name or name in result:
            raise ValueError("Blank, ambiguous or repeated label key")
        result[name] = dict(row)
    return result


def ports(data: object, name: str, number: str) -> Rows:
    """Preserve the exact label, including an explicit empty original."""
    rows = _rows(data, "port_name", _PORT_FIELDS)
    locations = set()
    for port, row in rows.items():
        if row.get("name") != name or row.get("lpar_id") != number:
            raise ValueError("Disputed FC-port owner")
        if not re.fullmatch(r"fcs(?:0|[1-9][0-9]*)", port):
            raise ValueError("Ambiguous FC-port selector")
        if "port_label" not in row or (
            row["port_label"] and not _plain(row["port_label"])
        ):
            raise ValueError("Missing or unwritable original FC-port label")
        if "port_phys_loc" in row:
            location = row["port_phys_loc"]
            if not _plain(location) or location in locations:
                raise ValueError("Missing or repeated physical port location")
            locations.add(location)
    return rows


def _members(row: dict[str, str], known: dict[str, str]) -> list[str]:
    if "vios" in row:
        names = []
        for pair in row["vios"].split(","):
            name, _, number = pair.rpartition("/")
            if not name or known.get(name) != number:
                raise ValueError("Unknown vFC group member")
            names.append(name)
        if "vios_names" in row and row["vios_names"].split(",") != names:
            raise ValueError("Conflicting vFC member names")
        return names
    return row.get("vios_names", "").split(",")


def groups(data: object, owners: Owners) -> Rows:
    """Resolve each complete membership list against the scoped VIOS inventory."""
    rows = _rows(data, "name", _GROUP_FIELDS)
    known = {name: str(number) for number, name in owners.server_names.items()}
    for row in rows.values():
        if (
            row.get("resource", "vfc") != "vfc"
            or row.get("type", "include") != "include"
        ):
            raise ValueError("Unexpected vFC group properties")
        names = _members(row, known)
        if len(set(names)) != len(names) or any(name not in known for name in names):
            raise ValueError("Missing, repeated or unverified group member")
        if "vios_ids" in row and row["vios_ids"].split(",") != [
            known[n] for n in names
        ]:
            raise ValueError("Conflicting vFC member numbers")
    return rows


def confirm_groups(rows: Rows, listing: object, name: str) -> None:
    """Corroborate the filtered projection and both generated names."""
    current = _rows(listing, "name", {"name", "resource"})
    for key, row in current.items():
        if row.get("resource") not in {"vfc", "msp", "vnic", "vscsi"}:
            raise ValueError("Unrecognized group resource")
        if row["resource"] != "vfc" and key in {name, name + "-r"}:
            raise ValueError("Occupied group name")
    if {key for key, row in current.items() if row["resource"] == "vfc"} != rows.keys():
        raise ValueError("Disputed vFC group inventory")
