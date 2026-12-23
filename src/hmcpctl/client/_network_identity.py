"""Reconcile network member claims on one structurally validated reply."""

from __future__ import annotations

from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client._network_links import (
    _SUBJECT,
    _SWITCH,
    Observation,
    Source,
    Target,
    _agree,
    check_agreement,
)
from hmcpctl.client.volume_group_inventory import _ATOM, _UOM


def _claims(
    links: list[Observation],
) -> tuple[dict[Element | None, str], set[str]]:
    subjects: dict[Element | None, str] = {}
    headers: set[str] = set()
    locations: set[str] = set()
    for source, _, target in links:
        if isinstance(source.node, str):
            if source.node in headers:
                raise ValueError("Repeated network location header")
            headers.add(source.node)
            if target is not None and target.member is not None:
                locations.add(resource_uuid_key(target.member))
        elif (
            source.placement == "entry"
            and source.relation in _SUBJECT
            and target is not None
        ):
            subjects[source.context] = resource_uuid_key(target.member)
    return subjects, locations


def _member_key(
    entry: Element | None, resource: Element, subject: str | None
) -> str | None:
    identifier = entry.findtext(_ATOM + "id") if entry is not None else None
    if identifier is not None:
        identifier = identifier.removeprefix("urn:uuid:")
    fields = (
        identifier,
        resource.findtext(f"{_UOM}Metadata/{_UOM}Atom/{_UOM}AtomID"),
        resource.findtext(_UOM + "AdapterUUID"),
    )
    keys = {resource_uuid_key(value) for value in fields if value is not None}
    if subject is not None:
        keys.add(subject)
    if len(keys) > 1:
        raise ValueError("Conflicting network member identities")
    return next(iter(keys), None)


def _member_keys(
    pairs: list[tuple[Element | None, Element]],
    links: list[Observation],
    method: str,
) -> set[str]:
    """Require agreement across fields, checked links and location headers."""
    subjects, locations = _claims(links)
    members: set[str] = set()
    for entry, resource in pairs:
        key = _member_key(entry, resource, subjects.get(entry))
        if key is not None:
            if key in members:
                raise ValueError("Repeated network inventory member")
            members.add(key)
    if len(locations) > 1:
        raise ValueError("Conflicting network location headers")
    if (method == "GET" or members) and not locations.issubset(members):
        raise ValueError("Network location does not match the returned members")
    return members | locations


def _number(value: str) -> str:
    if not value.isascii() or not value.isdecimal():
        raise ValueError("Invalid network identifier")
    return value.lstrip("0") or "0"


def _switch_fields(resource: Element) -> dict[str, str]:
    fields = {}
    for name in ("VswitchID", "VirtualSwitchID", "VirtualSwitchName", "VSwitch"):
        value = resource.findtext(_UOM + name)
        if value is None:
            continue
        if name.endswith("ID"):
            fields["number"] = _number(value)
        elif name == "VirtualSwitchName" and (not value or value.strip() != value):
            raise ValueError("Ambiguous switch name")
        else:
            fields[name] = value
    return fields


def _join_switch(
    groups: dict[tuple[str, str], dict[str, str]], fields: dict[str, str]
) -> None:
    # A partial row can join two previously disjoint descriptions.
    merged = fields.copy()
    for pair in fields.items():
        for name, value in groups.get(pair, {}).items():
            if merged.setdefault(name, value) != value:
                raise ValueError("Conflicting switch descriptions")
    for pair in merged.items():
        if pair[0] != "VSwitch":
            groups[pair] = merged


def _scope(source: Source, target: Target, members: set[str], owner: str) -> None:
    if source.relation == "parent":
        if resource_uuid_key(target.member) != owner:
            raise ValueError("Conflicting network parent")
    elif target.owner is not None:
        if target.member is None:
            subject = source.relation in _SUBJECT or isinstance(source.node, str)
        else:
            subject = resource_uuid_key(target.member) in members
        if subject and resource_uuid_key(target.owner) != owner:
            raise ValueError("Conflicting resource owner")


def _switches(
    links: list[Observation],
    roles: dict[Source, str],
    members: set[str],
    family: str,
    owner: str,
    *,
    sent: str | None,
) -> dict[Element | None, str]:
    systems = {owner} if family == "VirtualNetwork" else set()
    by_row: dict[Element | None, str] = {}
    switch_owners: list[tuple[str, str]] = []
    for source, _, target in links:
        if target is None:
            continue
        role = roles.get(source, target.kind)
        if role == family or source.relation == "parent":
            _scope(source, target, members, owner)
        elif role == _SWITCH and target.member is not None:
            key = resource_uuid_key(target.member)
            if source.placement != "feed":
                _agree(by_row, source.context, key)
            if target.owner is not None:
                switch_owners.append((key, resource_uuid_key(target.owner)))
    selected = set(by_row.values())
    systems.update(
        system for key, system in switch_owners if key in selected or key == sent
    )
    if len(systems) > 1:
        raise ValueError("Conflicting network switch owners")
    return by_row


def check_identity(
    pairs: list[tuple[Element | None, Element]],
    links: list[Observation],
    family: str,
    method: str,
    owner: str,
    *,
    switch_number: int | None,
    switch_uuid: str | None,
) -> None:
    """Check the response against this call before converting rows."""
    members = _member_keys(pairs, links, method)
    fields = {key: {family} for key in members}
    sent = resource_uuid_key(switch_uuid) if switch_uuid is not None else None
    if sent is not None:
        fields.setdefault(sent, set()).add(_SWITCH)
    roles = check_agreement(links, family, fields=fields)
    switches = _switches(
        links, roles, members, family, resource_uuid_key(owner), sent=sent
    )
    partitions: set[str] = set()
    groups: dict[tuple[str, str], dict[str, str]] = {}
    for entry, resource in pairs:
        local = resource.findtext(_UOM + "LocalPartitionID")
        if local is not None:
            partitions.add(_number(local))
        claims = _switch_fields(resource)
        key = switches.get(entry if entry is not None else resource)
        _agree(claims, "uuid", key)
        _agree(claims, "uuid", sent)
        if switch_number is not None:
            _agree(claims, "number", str(switch_number))
        _join_switch(groups, claims)
    if len(partitions) > 1:
        raise ValueError("Conflicting network partition numbers")
