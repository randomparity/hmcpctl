"""Check one observed Atom resource before reducing XML to public raw data."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote_to_bytes, urlsplit
from xml.etree.ElementTree import Element  # nosec B405 -- type annotations only

import httpx
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl.client._response_text import observed_payload
from hmcpctl.client.core import MEDIA_UOM, MEDIA_WEB, _job_link_key, _typed_get_body
from hmcpctl.client.discovery import _one as _field
from hmcpctl.client.discovery import _scalar
from hmcpctl.client.volume_group_inventory import (
    _ATOM,
    _check_links,
    _guarded_feed,
    _one,
    _path,
)
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import (
    ATOM_NS,
    WEB_NS,
    _parse_observation,
    _typed_atom_entry,
    element_to_dict,
    localname,
    parse_atom_entry,
    require_element_content,
)


def scalar(resource: Element, path: str, namespace: str = UOM_NS) -> str | None:
    """Read exact leaf text without allowing attributes or children to impersonate it."""
    node = _field(resource, namespace, path)
    if node is None:
        return None
    if len(node) or any(localname(key) == "text" for key in node.attrib):
        raise ValueError(f"Expected a scalar {path}")
    if path in {
        "PartitionName",
        "SystemName",
        "ProfileName",
        "DefaultProfileName",
    } and (not node.text or node.text != node.text.strip()):
        raise ValueError(f"Expected an exact {path}")
    return node.text


def _payload(response: httpx.Response, path: str) -> bytes | str | None:
    body = _typed_get_body(response, path) if response.status_code != 204 else b""
    if "link" in response.headers or "content-range" in response.headers:
        raise HMCError(
            f"Incomplete GET {path} response. Refresh the observation.",
            response.status_code,
        )
    return observed_payload(response, path) if body else None


def _root(payload: bytes | str) -> Element:
    root = _parse_observation(payload)
    _check_xml_links(root)
    return root


def _check_xml_links(root: Element) -> None:
    for node in root.iter():
        if "{http://www.w3.org/XML/1998/namespace}base" in node.attrib:
            raise ValueError("Unexpected XML base")
        if any(
            localname(key) in {"href", "rel"} and key not in {"href", "rel"}
            for key in node.attrib
        ):
            raise ValueError("Qualified link attributes in response")


def _inline_type(value: str, resource: str) -> None:
    """Accept generic XML or a matching PowerVM declaration for the inline element."""
    media, *parameters = value.split(";", 3)
    expected = MEDIA_WEB if resource.startswith(f"{{{WEB_NS}}}") else MEDIA_UOM
    if media.strip().casefold() not in {expected, "application/xml", "text/xml"}:
        raise ValueError("Unexpected inline media type")
    seen: set[str] = set()
    for parameter in parameters:
        key, _, raw = parameter.partition("=")
        name = key.strip().casefold()
        token = raw.strip()
        if name not in {"type", "charset"} or name in seen:
            raise ValueError("Ambiguous inline media parameter")
        seen.add(name)
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        if not re.fullmatch(r"[a-zA-Z0-9._-]+", token):
            raise ValueError("Invalid inline media parameter")
        if name == "type" and token != localname(resource):
            raise ValueError("Conflicting inline resource type")


def _entry(entry: Element, tags: set[str]) -> Element:
    _typed_atom_entry(entry)
    _scalar(entry, ATOM_NS, "id")
    for link in entry.findall(_ATOM + "link"):
        rel = link.get("rel", "SELF")
        if rel != rel.strip() or len(link) or (link.text or "").strip():
            raise ValueError("Ambiguous Atom link")
    content = _one(entry, _ATOM + "content")
    if list(entry.iter(_ATOM + "content")) != [content]:
        raise ValueError("Misplaced Atom content")
    require_element_content(content)
    if len(content) != 1 or content[0].tag not in tags:
        raise ValueError("Expected a single typed resource")
    if any(
        localname(key) in {"type", "src"} and key != "type" for key in content.attrib
    ):
        raise ValueError("Expected unambiguous inline content")
    if "type" in content.attrib:
        _inline_type(content.attrib["type"], content[0].tag)
    return content[0]


def _feed_paths(root: Element, kind: str, path: str) -> set[str]:
    if kind not in {"Job", "JobResponse"}:
        return {_path(path.partition("?")[0])}
    # Admit equivalent spellings only after validating each original job target.
    # _check_links still verifies origin, projection and pagination for every link.
    expected = unquote_to_bytes(path)
    paths = set()
    for link in root.findall(_ATOM + "link"):
        if link.get("rel", "").casefold() in {"self", "first", "last"}:
            href = link.get("href", "")
            if (
                any(char in href for char in "\t\r\n")
                or _job_link_key(href, expected) != expected
            ):
                raise ValueError("Job feed refers to another target")
            paths.add(_path(urlsplit(href).path))
    return paths


def _feed(
    root: Element, tags: set[str], request: str, path: str
) -> list[tuple[Element, Element]]:
    kind = localname(min(tags))
    entries = _guarded_feed(root, kind)
    _check_links(
        root, _feed_paths(root, kind, path), request, plain=kind == "VirtualIOServer"
    )
    pairs = [(entry, _entry(entry, tags)) for entry in entries]
    if [node for node in root.iter() if node.tag in tags] != [
        element for _, element in pairs
    ]:
        raise ValueError("Misplaced or competing feed resource")
    return pairs


_INVALID = (
    DET.ParseError,
    DefusedXmlException,
    LookupError,
    ValueError,
    RecursionError,
)


def observed_feed(
    response: httpx.Response, path: str, tag: str, *, require_body: bool = False
) -> list[tuple[Element, Element]]:
    try:
        payload = _payload(response, path)
        if payload is None:
            if response.status_code == 204 and not require_body:
                return []
            raise ValueError("Missing feed")
        return _feed(_root(payload), {tag}, str(response.request.url), path)
    except _INVALID as exc:
        raise HMCError(
            f"Invalid or incomplete GET {path} feed.", response.status_code
        ) from exc


def _document_resource(root: Element, tags: set[str]) -> Element:
    resource = root if root.tag in tags else _entry(root, tags)
    if any(node.tag in tags and node is not resource for node in root.iter()):
        raise ValueError("Competing resources")
    return resource


def observed_entry(
    response: httpx.Response, path: str, tag: str, *, max_bytes: int
) -> tuple[Element, Element, int]:
    """Require a direct Atom entry and bound the XML input before expansion."""
    try:
        payload = _payload(response, path)
        if payload is None:
            raise ValueError("Missing Atom entry")
        size = len(payload.encode()) if isinstance(payload, str) else len(payload)
        if size > max_bytes:
            raise ValueError("Atom entry exceeds the remaining response bound")
        root = _root(payload)
        if root.tag != _ATOM + "entry":
            raise ValueError("Expected a direct Atom entry")
        return root, _document_resource(root, {tag}), size
    except _INVALID as exc:
        raise HMCError(
            f"Invalid or ambiguous GET {path} entry.", response.status_code
        ) from exc


def observed_document(
    response: httpx.Response,
    path: str,
    tags: set[str],
    *,
    inspect_root: Callable[[Element], None] | None = None,
) -> tuple[Element | None, Element] | None:
    try:
        payload = _payload(response, path)
        if payload is None:
            return None
        return _single_document(response, path, tags, payload, inspect_root)
    except _INVALID as exc:
        raise HMCError(
            f"Invalid or ambiguous GET {path} response.", response.status_code
        ) from exc


def created_document(
    response: httpx.Response,
    tag: str | set[str],
    *,
    inspect_root: Callable[[Element], None] | None = None,
) -> tuple[Element | None, Element] | None:
    """Check an entire successful write envelope before projecting an entry."""
    if "link" in response.headers or "content-range" in response.headers:
        raise ValueError("Incomplete creation response")
    if not response.content:
        return None
    path = response.request.url.path
    try:
        return _single_document(
            response,
            path,
            {tag} if isinstance(tag, str) else tag,
            observed_payload(response, path),
            inspect_root,
        )
    except _INVALID as exc:
        raise HMCError("Invalid or ambiguous creation response.") from exc


def _single_document(
    response: httpx.Response,
    path: str,
    tags: set[str],
    payload: bytes | str,
    inspect_root: Callable[[Element], None] | None = None,
) -> tuple[Element | None, Element] | None:
    root = _root(payload)
    if inspect_root is not None:
        inspect_root(root)
    if root.tag == _ATOM + "feed":
        rows = _feed(root, tags, str(response.request.url), path)
        if len(rows) > 1:
            raise ValueError("Competing entries")
        return rows[0] if rows else None
    entry = None if root.tag in tags else root
    return entry, _document_resource(root, tags)


def flatten(entry: Element | None, resource: Element) -> dict[str, Any]:
    try:
        if entry is not None:
            return parse_atom_entry(entry)
        return {
            "UUID": None,
            "title": None,
            "link": None,
            "ResourceType": localname(resource.tag),
            "Resource": element_to_dict(resource),
        }
    except RecursionError as exc:
        raise HMCError("Inventory document nesting is too deep.") from exc
