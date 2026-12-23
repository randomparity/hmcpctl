"""Check a network link while its source and original spelling are available."""

from __future__ import annotations

from typing import NamedTuple
from urllib.parse import unquote
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._resource_uuid import is_uuid
from hmcpctl.client._network_uri import Reference
from hmcpctl.client._response_text import _parameters
from hmcpctl.client.core import MEDIA_UOM
from hmcpctl.client.volume_group_inventory import _ATOM

_XML = {MEDIA_UOM, "text/xml", "application/xml", "application/atom+xml"}
_SWITCH = "VirtualSwitch"
_PARENT = {
    "VirtualNetwork": "ManagedSystem",
    "ClientNetworkAdapter": "LogicalPartition",
    _SWITCH: "ManagedSystem",
}
_OWNERS = set(_PARENT.values())
_RESOURCES = {*_PARENT, "ManagementConsole"}
_KINDS = _OWNERS | _RESOURCES


class Target(NamedTuple):
    kind: str | None
    member: str | None
    owner_kind: str | None = None
    owner: str | None = None


class Source(NamedTuple):
    node: str | Element
    context: Element | None
    placement: str
    relation: str
    media: str
    declared: str | None
    atom: str | None


class Observation(NamedTuple):
    source: Source
    reference: Reference
    target: Target | None


def relation(value: str) -> str:
    # Atom permits the registry URI (RFC 8288, A.2). Its path is case-sensitive.
    origin, path, name = value.partition("/assignments/relation/")
    if path and origin.casefold() == "http://www.iana.org":
        value = name
    return value.casefold()


def _declared_type(header: str) -> str | None:
    types = [value for key, value in _parameters(header) if key == "type"]
    if len(types) > 1:
        raise ValueError("Ambiguous network link type")
    return types[0] if types else None


def _source(node: str | Element, context: Element | None) -> Source:
    if isinstance(node, str):
        return Source(node, None, node, "", "", None, None)
    if node.tag == _ATOM + "link":
        placement = (
            "entry"
            if context is not None and context.tag == _ATOM + "entry"
            else "feed"
        )
    else:
        placement = "switch"
    rel = relation(node.get("rel", "alternate"))
    header = node.get("type")
    if header is None:
        return Source(node, context, placement, rel, "", None, None)
    media = header.partition(";")[0].strip().lower()
    declared = _declared_type(header)
    if media == "application/atom+xml":
        if declared not in {None, "entry", "feed"}:
            raise ValueError("Invalid network Atom representation")
        return Source(node, context, placement, rel, media, None, declared)
    return Source(node, context, placement, rel, media, declared, None)


def _expected(source: Source, family: str) -> str | None:
    if source.placement == "switch":
        if source.relation == "parent":
            raise ValueError("Conflicting switch relation")
        return _SWITCH
    if source.relation == "parent":
        return _PARENT[family]
    if source.relation in {"self", "edit", "alternate"} or isinstance(source.node, str):
        return family
    return source.declared


def _resource(path: list[str]) -> Target:
    match path:
        case [kind] if kind in _RESOURCES:
            return Target(kind, None)
        case [kind, member] if kind in _RESOURCES:
            return Target(kind, member)
    raise ValueError("Invalid network resource path")


def _qualified(path: list[str], expected: str | None) -> Target:
    match path:
        case [parent, owner]:
            return Target(parent, owner)
        case [parent, owner, member] if member not in _KINDS:
            return Target(expected, member, parent, owner)
        case [parent, owner, *tail] if tail:
            child = _resource(tail)
            return Target(child.kind, child.member, parent, owner)
    raise ValueError("Missing network owner")


def _html_page(source: Source) -> bool:
    return (
        source.relation == "alternate"
        and source.media == "text/html"
        and source.declared is None
        and source.placement != "switch"
    )


def _alias(parts: list[str], expected: str | None, source: Source) -> Target | None:
    if (
        expected is None
        and source.relation == "help"
        and source.media in {"application/xml", "text/xml"}
    ):
        return None
    if len(parts) == 1 and source.media in _XML:
        return Target(expected, parts[0])
    optional = _html_page(source) or (expected is None and source.atom is None)
    if optional and (len(parts) != 1 or not is_uuid(parts[0])):
        return None
    if len(parts) != 1:
        raise ValueError("Missing network target")
    return Target(expected, parts[0])


def _target(ref: Reference, source: Source, expected: str | None) -> Target | None:
    segments = ref.resolved.path.removeprefix("/").split("/")
    parts = [unquote(segment) for segment in segments[ref.inherited :]]
    if ref.supplied.scheme.lower() == "urn" and ref.supplied.path.lower().startswith(
        "uuid:"
    ):
        return Target(expected, unquote(ref.supplied.path[5:]))
    if not parts:
        return Target(segments[-1], None) if ref.raw else None
    if ref.inherited and segments[ref.inherited - 1] in _OWNERS:
        target = _qualified([segments[ref.inherited - 1], *parts], expected)
        return target._replace(owner_kind=None)
    for index, part in enumerate(parts):
        if part in _OWNERS:
            return _qualified(parts[index:], expected)
        if part in _RESOURCES:
            return _resource(parts[index:])
    return _alias(parts, expected, source)


def _check_kind(target: Target, source: Source, expected: str | None) -> None:
    for kind in (expected, source.declared):
        if kind is not None and (kind not in _KINDS or kind != target.kind):
            raise ValueError("Conflicting network resource kind")
    if target.owner is not None and target.kind in _OWNERS:
        raise ValueError("Qualified network parent")
    if (
        target.owner_kind
        and target.kind
        and _PARENT.get(target.kind) != target.owner_kind
    ):
        raise ValueError("Conflicting network owner kind")


def _check_shape(target: Target, source: Source, method: str) -> None:
    shape = "feed" if target.member is None else "entry"
    if source.atom and source.atom != shape:
        raise ValueError("Conflicting network representation")
    if source.placement == "feed" and source.relation == "self" and shape != "feed":
        raise ValueError("Invalid feed SELF")
    if shape == "feed" and _needs_member(source, method):
        raise ValueError("Missing network member")


def _needs_member(source: Source, method: str) -> bool:
    if source.placement == "switch":
        return True
    if source.placement == "location":
        return method == "PUT"
    return source.placement == "entry" and source.relation in {
        "self",
        "edit",
        "alternate",
    }


def observations(
    root: Element | None,
    references: list[tuple[str | Element, Reference]],
    family: str,
    method: str,
) -> list[Observation]:
    """Keep one checked observation per occurrence until projection."""
    entries = {}
    if root is not None:
        entries = {
            node: entry for entry in root.iter(_ATOM + "entry") for node in entry.iter()
        }
    result = []
    for node, ref in references:
        context = None if isinstance(node, str) else entries.get(node, root)
        source = _source(node, context)
        expected = _expected(source, family)
        target = _target(ref, source, expected)
        if target is not None:
            _check_kind(target, source, expected)
            _check_shape(target, source, method)
            for value in (target.owner, target.member):
                if value is not None and not is_uuid(value):
                    raise ValueError("Invalid network resource UUID")
        result.append(Observation(source, ref, target))
    return result
