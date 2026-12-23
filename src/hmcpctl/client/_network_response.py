"""Validate network XML before lossy projection of an HMC reply."""

from __future__ import annotations

from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_xml import _INVALID, _entry, _root, flatten
from hmcpctl.client._network_identity import check_identity
from hmcpctl.client._network_links import _SUBJECT, Observation, observations, relation
from hmcpctl.client._network_uri import Reference, reference
from hmcpctl.client._response_text import _parameters, observed_payload
from hmcpctl.client.core import MEDIA_UOM, _typed_get_body
from hmcpctl.client.volume_group_inventory import _ATOM, _UOM, _guarded_feed, _one
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import localname, require_element_content

_NETWORK = "VirtualNetwork"
_SEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
_METADATA = {"kb", "kxe", "ksv", "kbo", "kb-cur", "lsb", "schemaVersion", "group"}
_COMMON = {"DeviceName", "VirtualSwitchName"}
_FIELDS = {
    _NETWORK: _COMMON
    | {
        "NetworkName",
        "NetworkVLANID",
        "VswitchID",
        "TaggedNetwork",
        "VSwitch",
    },
    "ClientNetworkAdapter": _COMMON
    | {
        "AdapterID",
        "VirtualSlotNumber",
        "AllowedOperatingSystemMACAddresses",
        "MACAddress",
        "PortVLANID",
        "QualityOfServicePriority",
        "QualityOfServicePriorityEnabled",
        "TaggedVLANIDs",
        "TaggedVLANSupported",
        "VirtualStationInterfaceManagerID",
        "VirtualStationInterfaceTypeID",
        "VirtualStationInterfaceTypeVersion",
        "VirtualSwitchID",
        "LocalPartitionID",
        "DynamicReconfigurationConnectorName",
        "LocationCode",
        "RequiredAdapter",
        "VariedOn",
        "HCNID",
        "AdapterUUID",
    },
}
_REFERENCES = {
    _NETWORK: {"AssociatedSwitch"},
    "ClientNetworkAdapter": {"AssociatedVirtualSwitch"},
}
_LINK_ATTRS = {"rel", "href", "type", "title", "hreflang", "length"}
_ATOM_FIELDS = {
    "id",
    "title",
    "updated",
    "author",
    "link",
    "category",
    "contributor",
    "rights",
}
_COUNT_TAGS = {
    ns + field
    for ns in (_SEARCH, _ATOM)
    for field in ("totalResults", "startIndex", "itemsPerPage")
}


def _media_parameters(header: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for key, value in _parameters(header):
        if key in params or key not in {"type", "charset"}:
            raise ValueError("Ambiguous media declaration")
        params[key] = value
    return params


def _framing(response: httpx.Response) -> None:
    if "link" in response.headers or "content-range" in response.headers:
        raise ValueError("Partial response")
    length = response.headers.get("content-length")
    if length is not None:
        length = length.strip(" \t")
        if not length.isascii() or not length.isdecimal():
            raise ValueError("Invalid length")
        if (length.lstrip("0") or "0") != str(len(response.content)):
            raise ValueError("Inconsistent length")
    if response.status_code == 204 and {
        "transfer-encoding",
        "warning",
        "content-encoding",
    }.intersection(response.headers):
        raise ValueError("Ambiguous absence")


def _headers(response: httpx.Response, root: Element | None, kind: str) -> None:
    _framing(response)
    header = response.headers.get("content-type")
    if header is None:
        return
    media = header.partition(";")[0].strip().lower()
    params = _media_parameters(header)
    if media == "application/atom+xml":
        if root is None or root.tag not in {_ATOM + "entry", _ATOM + "feed"}:
            raise ValueError("Expected Atom envelope")
        kind = localname(root.tag)
    elif media == "text/plain" and "type" not in params:
        return
    elif media not in {MEDIA_UOM, "application/xml", "text/xml"}:
        raise ValueError("Unsupported media type")
    if params.get("type", kind) != kind:
        raise ValueError("Conflicting response type")


def _attributes(node: Element, allowed: set[str]) -> None:
    if node.attrib.keys() - allowed:
        raise ValueError("Unexpected attributes")


def _leaf(node: Element, allowed: set[str]) -> None:
    _attributes(node, allowed)
    if len(node):
        raise ValueError("Nested resource in a field")
    name = localname(node.tag)
    if (
        name in {"id", "AtomID", "AdapterUUID"}
        and not (node.text or "").strip().removeprefix("urn:uuid:").strip()
    ):
        raise ValueError("Empty supplied identity")


def _unique_children(parent: Element) -> None:
    require_element_content(parent)
    if len({child.tag for child in parent}) != len(parent):
        raise ValueError("Duplicate field")


def _metadata(node: Element) -> None:
    _attributes(node, _METADATA)
    _unique_children(node)
    for atom in node:
        if atom.tag != _UOM + "Atom":
            raise ValueError("Unexpected metadata")
        _leaves(atom, {_UOM + "AtomID", _UOM + "AtomCreated"}, _METADATA)


def _link(node: Element, allowed: set[str]) -> None:
    _leaf(node, allowed)
    require_element_content(node)
    rel = node.get("rel", "SELF")
    if len(rel.split()) != 1 or rel != rel.strip() or not node.get("href", "").strip():
        raise ValueError("Invalid link")
    if relation(rel) in {
        "next",
        "previous",
        "prev",
        "first",
        "last",
        "prev-archive",
        "next-archive",
        "current",
    }:
        raise ValueError("Paginated response")


def _resource(node: Element, kind: str) -> None:
    _attributes(node, _METADATA)
    _unique_children(node)
    for child in node:
        name = localname(child.tag)
        if child.tag != _UOM + name:
            raise ValueError("Wrong field namespace")
        if name == "Metadata":
            _metadata(child)
        elif name in _FIELDS[kind]:
            _leaf(child, _METADATA)
        elif name in _REFERENCES[kind]:
            _association(child)
        else:
            raise ValueError("Unexpected resource field")


def _association(node: Element) -> None:
    if node.tag == _UOM + "AssociatedVirtualSwitch":
        if len(node) != 1:
            raise ValueError("Expected one switch link")
        _attributes(node, _METADATA)
        require_element_content(node)
        node = _one(node, _UOM + "link")
    _link(node, _METADATA | _LINK_ATTRS)


def _leaves(node: Element, names: set[str], attrs: set[str]) -> None:
    _attributes(node, attrs)
    _unique_children(node)
    for child in node:
        if child.tag not in names:
            raise ValueError("Unexpected metadata field")
        _leaf(child, attrs)


def _atom_field(node: Element, kind: str, feed: bool) -> None:
    name = localname(node.tag)
    if name == "link":
        _link(node, _LINK_ATTRS)
    elif name in {"author", "contributor"}:
        _leaves(node, {_ATOM + field for field in ("name", "uri", "email")}, set())
    elif name == "category":
        _leaf(node, {"term", "scheme", "label"})
        term = node.get("term")
        declares_resource = not feed or term in _FIELDS or node.get("scheme") == UOM_NS
        if not term or (declares_resource and term != kind):
            raise ValueError("Conflicting category")
    elif name == "title":
        _leaf(node, {"type"})
        if (
            node.get("type", "text") != "text"
            or (node.text or "").partition(":")[0] != kind
        ):
            raise ValueError("Conflicting title")
    else:
        _leaf(node, set())


def _other_field(child: Element, count: int | None) -> None:
    name = localname(child.tag)
    if count is not None and child.tag in _COUNT_TAGS:
        _leaf(child, set())
        if name == "itemsPerPage":
            size = (child.text or "").strip()
            if not size.isascii() or not size.isdecimal() or int(size) < count:
                raise ValueError("Truncated page")
    elif count is None and child.tag == _ATOM + "content":
        _attributes(child, {"type"})
    elif count is None and child.tag == _UOM + "etag":
        _leaf(child, _METADATA)
    else:
        raise ValueError("Unexpected envelope field")


def _envelope(parent: Element, kind: str, count: int | None) -> None:
    _attributes(parent, set())
    feed = count is not None
    allowed = _ATOM_FIELDS | (
        {"generator", "subtitle", "icon", "logo"} if feed else {"published", "summary"}
    )
    seen = set()
    for child in parent:
        if feed and child.tag == _ATOM + "entry":
            continue
        name = localname(child.tag)
        if name in seen and child.tag != _ATOM + "link":
            raise ValueError("Ambiguous envelope")
        seen.add(name)
        if child.tag == _ATOM + name and name in allowed:
            _atom_field(child, kind, feed)
        else:
            _other_field(child, count)


def _validate(
    response: httpx.Response, root: Element | None, kind: str
) -> list[tuple[Element | None, Element]]:
    _headers(response, root, kind)
    if root is None:
        return []
    if response.status_code == 204:
        raise ValueError("Body on HTTP 204")
    writing = response.request.method == "PUT"
    if writing and root.tag == _UOM + kind:
        _resource(root, kind)
        return [(None, root)]
    return _entries(root, kind, writing)


def _entries(
    root: Element, kind: str, writing: bool
) -> list[tuple[Element | None, Element]]:
    if writing and root.tag == _ATOM + "entry":
        entries = [root]
    else:
        entries = _guarded_feed(root, kind)
        _envelope(root, kind, len(entries))
        if writing and len(entries) > 1:
            raise ValueError("Multiple created resources")
    pairs = []
    for entry in entries:
        resource = _entry(entry, {_UOM + kind})
        if not writing:
            _one(entry, _ATOM + "id")
        _envelope(entry, kind, None)
        _resource(resource, kind)
        pairs.append((entry, resource))
    return pairs


def _references(
    response: httpx.Response, root: Element | None
) -> list[tuple[str | Element, Reference]]:
    base = response.request.url
    found: list[tuple[str | Element, Reference]] = []
    for name, value in response.headers.multi_items():
        if name == "content-location" and "#" in value:
            raise ValueError("Fragment in network Content-Location")
        if name in {"location", "content-location"}:
            found.append((name, reference(value, base)))
    if root is not None:
        for node in root.iter():
            if node.tag in {_ATOM + "link", _UOM + "AssociatedSwitch", _UOM + "link"}:
                found.append((node, reference(node.attrib["href"], base)))
    return found


def _checked(
    response: httpx.Response,
    kind: str,
    owner: str,
    *,
    allow_empty: bool = False,
    switch_number: int | None = None,
    switch_uuid: str | None = None,
) -> tuple[list[tuple[Element | None, Element]], list[Observation]]:
    """Validate one reply before either projection."""
    path = response.request.url.path
    method = response.request.method
    if method == "GET":
        if response.status_code != 204:
            _typed_get_body(response, path)
        if not response.content and not (response.status_code == 204 and allow_empty):
            raise HMCError(f"GET {path} inventory is unavailable")
    try:
        root = _root(observed_payload(response, path)) if response.content else None
        pairs = _validate(response, root, kind)
        links = observations(root, _references(response, root), kind, method)
        check_identity(
            pairs,
            links,
            kind,
            method,
            owner,
            switch_number=switch_number,
            switch_uuid=switch_uuid,
        )
    except (*_INVALID, HMCError) as exc:
        # The shared observation decoder labels errors as GET even on creation.
        cause = exc.__cause__ if isinstance(exc, HMCError) else exc
        raise HMCError(
            f"Unsupported or incomplete {method} {path} response. "
            "Check for an unambiguous network document before proceeding.",
            response.status_code,
        ) from cause
    return pairs, links


def rows(
    response: httpx.Response, kind: str, owner: str, *, allow_empty: bool = False
) -> list[dict[str, Any]]:
    """Project an inventory only after checking the entire reply."""
    pairs, _ = _checked(response, kind, owner, allow_empty=allow_empty)
    return [flatten(entry, resource) for entry, resource in pairs]


def _linked_member(links: list[Observation]) -> str | None:
    for source, _, target in links:
        if target is None or target.member is None:
            continue
        if isinstance(source.node, str) or (
            source.placement == "entry" and source.relation in _SUBJECT
        ):
            return target.member
    return None


def _field_member(entry: Element | None, resource: Element) -> str | None:
    identifier = entry.findtext(_ATOM + "id") if entry is not None else None
    if identifier is not None:
        return identifier.removeprefix("urn:uuid:")
    return resource.findtext(
        f"{_UOM}Metadata/{_UOM}Atom/{_UOM}AtomID"
    ) or resource.findtext(_UOM + "AdapterUUID")


def creation(
    response: httpx.Response,
    kind: str,
    owner: str,
    *,
    switch_number: int | None,
    switch_uuid: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Keep one supplied spelling after agreement, including header-only PUTs."""
    pairs, links = _checked(
        response, kind, owner, switch_number=switch_number, switch_uuid=switch_uuid
    )
    member = _linked_member(links)
    if not pairs:
        return None, member
    entry, resource = pairs[0]
    member = member or _field_member(entry, resource)
    return flatten(entry, resource), member
