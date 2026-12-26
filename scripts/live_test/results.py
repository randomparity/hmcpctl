"""Result-shape helpers shared by live-test scenario families."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from copy import deepcopy
from typing import Any
from xml.etree.ElementTree import Element

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key


def entries(data: object) -> list[Mapping[str, object]]:
    """Normalize a tool result to mapping entries, discarding malformed values."""
    if isinstance(data, list):
        raw_entries = data
    elif isinstance(data, Mapping):
        raw_entries = data.get("entries", [])
    else:
        return []
    if not isinstance(raw_entries, list):
        return []
    return [entry for entry in raw_entries if isinstance(entry, Mapping)]


def resource(entry: Mapping[str, object]) -> Mapping[str, object]:
    """Return a nested Resource mapping, or retain the outer mapping."""
    nested = entry.get("Resource")
    return nested if isinstance(nested, Mapping) else entry


def field(data: object, name: str) -> object:
    """Read *name* from a normalized mapping result."""
    return data.get(name) if isinstance(data, Mapping) else None


def same_resource(found: object, expected: object) -> bool:
    """Whether both are UUIDs of one HMC resource; missing or malformed is no match."""
    try:
        return resource_uuid_key(found) == resource_uuid_key(expected)
    except ValueError:
        return False


def link_key(link: str) -> str:
    """A link for comparison only: its UUID path segments ignore letter case."""
    route, mark, query = link.partition("?")
    parts = (resource_uuid_key(s) if is_uuid(s) else s for s in route.split("/"))
    return "/".join(parts) + mark + query


def comparable_record(
    value: Any, fields: Collection[str], identity: bool = False
) -> Any:
    """Copy a parsed record for comparison only, ignoring letter case in UUIDs.

    Only text in or below the named *fields* is changed, UUID by UUID as in a link.
    """
    if isinstance(value, dict):
        return {
            k: comparable_record(v, fields, identity or k in fields)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [comparable_record(v, fields, identity) for v in value]
    return link_key(value) if identity and isinstance(value, str) else value


def comparable_xml(root: Element) -> Element:
    """Copy XML for comparison only, ignoring letter case in its identity UUIDs."""
    root = deepcopy(root)
    for node in root.iter():
        if "href" in node.attrib:
            node.set("href", link_key(node.attrib["href"]))
        if node.tag.endswith(("}AtomID", "}id")):
            prefix, colon, identity = (node.text or "").rpartition(":")
            if is_uuid(identity):
                node.text = prefix + colon + resource_uuid_key(identity)
    return root


def profile_link_uuid(link: object) -> str | None:
    """The UUID, as spelled, that ends an HMC partition-profile link."""
    if isinstance(link, Mapping) and "@attrs" in link:
        link = link["@attrs"]
    href = field(link, "href")
    if not isinstance(href, str):
        return None
    _, slash, identity = href.removesuffix("/").rpartition("/")
    return identity if slash and is_uuid(identity) else None
