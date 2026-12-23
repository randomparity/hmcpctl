"""Reconcile network member claims on one structurally validated reply."""

from __future__ import annotations

from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client._network_links import _SUBJECT, Observation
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
            # Link agreement has already checked all subject links for this entry.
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


def check_members(
    pairs: list[tuple[Element | None, Element]],
    links: list[Observation],
    method: str,
) -> None:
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
