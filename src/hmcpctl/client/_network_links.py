"""Check network links while their sources and original spellings are available."""

from __future__ import annotations

from typing import NamedTuple, TypeVar
from urllib.parse import unquote
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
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


_Key = TypeVar("_Key")
_Alias = tuple[str | None, str | None, str]
_Owners = dict[tuple[str, str], str]
_SUBJECT = {"self", "edit", "alternate"}


def _agree(values: dict[_Key, str], key: _Key, value: str | None) -> None:
    if value is not None and values.setdefault(key, value) != value:
        raise ValueError("Contradictory network links")


def _parents(links: list[Observation]) -> dict[Element | None, str]:
    parents: dict[Element | None, str] = {}
    collections: dict[Element | None, str] = {}
    for source, _, target in links:
        if target is None:
            continue
        if source.relation == "parent":
            _agree(parents, source.context, resource_uuid_key(target.member))
        elif (
            source.placement == "feed"
            and source.relation in _SUBJECT
            and target.member is None
            and target.owner is not None
        ):
            _agree(collections, source.context, resource_uuid_key(target.owner))
    for context, owner in collections.items():
        if parents.get(context, owner) != owner:
            raise ValueError("Conflicting feed owner")
    return parents


def _check_aliases(
    aliases: list[tuple[Source, _Alias]],
    assignments: dict[_Alias, str],
    kinds: dict[str, set[str]],
    owners: _Owners,
) -> dict[Source, str]:
    roles: dict[Source, str] = {}
    # An inferred owner must agree but cannot disambiguate the next alias.
    inferred: _Owners = {}
    for source, alias in aliases:
        parent, owner, member = alias
        if member not in kinds:
            continue
        options = kinds[member]
        if owner is not None:
            assigned = assignments.get(alias)
            candidates = {assigned} if assigned is not None else options
            options = {
                kind
                for kind in candidates
                if kind in _PARENT
                and (parent is None or parent == _PARENT[kind])
                and owners.get((kind, member), owner) == owner
            }
        if len(options) != 1:
            raise ValueError("Ambiguous network link")
        roles[source] = next(iter(options))
        _agree(inferred, (roles[source], member), owner)
    return roles


def _shorthand(ref: Reference, kind: str) -> bool:
    # A named path has its kind directly before the checked member segment.
    prefix = ref.resolved.path.rpartition("/")[0]
    return unquote(prefix.rpartition("/")[2]) != kind


def check_agreement(
    links: list[Observation],
    family: str,
    *,
    fields: dict[str, set[str]] | None = None,
) -> dict[Source, str]:
    """Return inferred roles without replacing the original link evidence."""
    parents = _parents(links)
    entries: dict[Element | None, str] = {}
    owners: _Owners = {}
    kinds: dict[str, set[str]] = {}
    assignments: dict[_Alias, str] = {}
    aliases: list[tuple[Source, _Alias]] = []
    for source, ref, target in links:
        if target is None or target.member is None:
            continue
        member = resource_uuid_key(target.member)
        owner = resource_uuid_key(target.owner) if target.owner is not None else None
        alias = (target.owner_kind, owner, member)
        kind = target.kind
        if kind is None:
            aliases.append((source, alias))
            continue
        kinds.setdefault(member, set()).add(kind)
        if _shorthand(ref, kind):
            _agree(assignments, alias, kind)
        _agree(owners, (kind, member), owner)
        if kind == family and source.relation in _SUBJECT:
            if source.placement == "entry":
                _agree(entries, source.context, member)
            _agree(owners, (kind, member), parents.get(source.context))
    # Fields fill gaps only. An existing link decision must survive a shared UUID.
    for key, fallback in (fields or {}).items():
        kinds.setdefault(key, fallback)
    return _check_aliases(aliases, assignments, kinds, owners)
