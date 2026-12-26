"""Contained native saved-profile reads and fixed-route writes (ADR 0242)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # nosec B405 - serializes defusedxml-parsed content
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl._resource_uuid import (
    RESOURCE_UUID_FIELDS,
    is_uuid,
    resource_link_key,
    resource_uuid_key,
)
from hmcpctl.client._response_text import (
    _transport_codec,
    checked_text,
    observed_payload,
)
from hmcpctl.client.client_contracts import _reject_non_uuid_path_argument
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.partition_profile import (
    ATOM,
    UOM,
    N,
    _parse_profile_document,
    compare_profiles,
    one,
)
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import localname, parse_atom_entry

PartitionKind = Literal["LogicalPartition", "VirtualIOServer"]
_UUID_TAGS = {N + field for field in RESOURCE_UUID_FIELDS} | {f"{{{ATOM}}}id"}


@dataclass(frozen=True)
class PartitionIdentity:
    uuid: str
    name: str
    partition_id: int
    kind: PartitionKind


@dataclass(frozen=True)
class NativeProfile:
    uuid: str
    name: str
    setting_id: str
    etag: str | None
    element: ET.Element
    raw: str
    resource: dict[str, Any]


def profile_path(kind: PartitionKind, parent: str, uuid: str | None = None) -> str:
    if kind not in {"LogicalPartition", "VirtualIOServer"}:
        raise ValueError("partition_type must be LogicalPartition or VirtualIOServer")
    _reject_non_uuid_path_argument("partition_uuid", parent)
    path = f"/rest/api/uom/{kind}/{parent}/LogicalPartitionProfile"
    if uuid is not None:
        _reject_non_uuid_path_argument("profile_uuid", uuid)
        path += "/" + uuid
    return path


def _association_href(element: ET.Element) -> str:
    association = one(element, "AssociatedPartition")
    links = list(association)
    if links:
        if len(links) != 1 or links[0].tag != N + "link":
            raise ValueError("profile partition association is malformed")
        href = links[0].get("href")
        if association.get("href") not in {None, href}:
            raise ValueError("conflicting profile partition associations")
    else:
        href = association.get("href")
    if not href or not href.isprintable() or any(c.isspace() for c in href):
        raise ValueError("profile parent association is unavailable or malformed")
    return href


def _validate_parent(
    hmc: HMCClient,
    element: ET.Element,
    kind: PartitionKind,
    parent: str,
    system: str,
    *,
    origin: str | None = None,
) -> None:
    href = _association_href(element)
    endpoint = urlsplit(origin) if origin else None
    host = endpoint.hostname if endpoint else hmc.config.host
    port = (endpoint.port or 443) if endpoint else hmc.config.port
    parsed = urlsplit(href)
    parts = tuple(
        resource_uuid_key(part) if is_uuid(part) else part
        for part in parsed.path.split("/")
    )
    parent_key = resource_uuid_key(parent)
    system_key = resource_uuid_key(system)
    paths = {
        ("", "rest", "api", "uom", kind, parent_key),
        ("", "rest", "api", "uom", "ManagedSystem", system_key, kind, parent_key),
    }
    if (
        parsed.scheme != "https"
        or parsed.hostname != host
        or (443 if parsed.port is None else parsed.port) != port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parts not in paths
    ):
        raise ValueError("profile belongs to a different partition or HMC")


def _profile_text(response: httpx.Response, path: str) -> str:
    payload = observed_payload(response, path)
    if isinstance(payload, str):
        return payload
    # No BOM or HTTP charset. Only the XML declaration may override UTF-8.
    declaration = re.match(
        rb"""<\?xml\s[^?]*?\sencoding\s*=\s*["']([A-Za-z][A-Za-z0-9._-]*)["']""",
        payload,
    )
    try:
        codec = (
            _transport_codec(declaration[1].decode("ascii")) if declaration else "utf-8"
        )
        return checked_text(payload.decode(codec))
    except (LookupError, ValueError) as error:
        raise HMCError(
            f"Invalid encoding for GET {path}", response.status_code
        ) from error


def _profile_entry(root: ET.Element, profile: ET.Element) -> dict[str, Any]:
    ids = [node for node in root if localname(node.tag) == "id"]
    contents = [node for node in root if localname(node.tag) == "content"]
    if (
        len(ids) != 1
        or ids[0].tag != f"{{{ATOM}}}id"
        or len(ids[0])
        or len(contents) != 1
        or list(contents[0]) != [profile]
    ):
        raise ValueError("missing or ambiguous profile entry identity or content")
    entry_id = (ids[0].text or "").removeprefix("urn:uuid:")
    atom_id = one(profile, "Metadata/Atom/AtomID").text or ""
    if (
        not is_uuid(entry_id)
        or not is_uuid(atom_id)
        or resource_uuid_key(entry_id) != resource_uuid_key(atom_id)
    ):
        raise ValueError("profile readback identity differs between entry and AtomID")
    return parse_atom_entry(root)


async def read_native_profile(
    hmc: HMCClient,
    kind: PartitionKind,
    parent: str,
    uuid: str,
    system: str,
    *,
    validate_entry: Callable[[ET.Element], None] | None = None,
) -> NativeProfile:
    path = profile_path(kind, parent, uuid)
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"partition_uuid": parent, "profile_uuid": uuid},
        headers={"Accept": "*/*"},
    )
    if response.status_code != 200:
        raise HMCError("contained profile GET failed", response.status_code)
    raw = _profile_text(response, path)
    try:
        root, element = _parse_profile_document(raw)
    except ValueError as exc:
        # The document parser chains XML failures through ValueError; semantic
        # profile refusals must keep their separate validation contract.
        if not isinstance(exc.__cause__, (DET.ParseError, DefusedXmlException)):
            raise
        raise HMCError(f"Failed to parse GET {path} response: {exc}") from exc
    if validate_entry is not None:
        if "content-range" in response.headers or "link" in response.headers:
            raise ValueError("Incomplete profile readback")
        validate_entry(root)
    entry = _profile_entry(root, element)
    if resource_uuid_key(entry["UUID"]) != resource_uuid_key(uuid):
        raise ValueError(
            "profile readback identity differs from the contained selector"
        )
    _validate_parent(hmc, element, kind, parent, system)
    name_text, setting_text = _profile_fields(element)
    return NativeProfile(
        uuid,
        name_text,
        setting_text,
        response.headers.get("ETag"),
        element,
        raw,
        entry["Resource"],
    )


def _profile_fields(element: ET.Element) -> tuple[str, str]:
    name = one(element, "ProfileName")
    setting = one(element, "SettingID")
    name_text, setting_text = name.text or "", setting.text or ""
    if len(name) or len(setting) or not name_text.strip() or not setting_text.strip():
        raise ValueError("profile name or SettingID is unavailable/malformed")
    for key in ("AtomID", "AtomCreated"):
        field = one(element, "Metadata/Atom/" + key)
        if len(field) or not field.text:
            raise ValueError("profile root identity scalar is unavailable/malformed")
    return name_text, setting_text


def _fold_uuid_case(root: ET.Element) -> None:
    """Ignore letter case in the resource UUIDs of a tree that is only compared."""
    for node in root.iter():
        if "href" in node.attrib:
            node.set("href", resource_link_key(node.attrib["href"]))
        if node.tag in _UUID_TAGS:
            head, urn, uuid = (node.text or "").rpartition("urn:uuid:")
            if not head and is_uuid(uuid):
                node.text = urn + resource_uuid_key(uuid)


def require_fresh_profile(before: NativeProfile, after: NativeProfile) -> None:
    if (
        not before.etag
        or before.etag != after.etag
        or resource_uuid_key(before.uuid) != resource_uuid_key(after.uuid)
    ):
        raise ValueError("profile changed or has no ETag; refresh before retrying")
    left, right = DET.fromstring(before.raw), DET.fromstring(after.raw)
    # Only the direct outer entry publication time was observed to change on GET.
    for root in (left, right):
        _fold_uuid_case(root)
        if root.tag == "{" + ATOM + "}entry":
            publication = root.findall("{" + ATOM + "}published")
            if len(publication) > 1:
                raise ValueError("outer profile publication is ambiguous")
            for field in publication:
                if len(field):
                    raise ValueError("outer profile publication scalar is malformed")
                field.text = "<outer-publication>"
    comparison = compare_profiles(left, right)
    if not comparison.equal or not comparison.complete:
        raise ValueError("profile content/identity changed; refresh before retrying")


async def write_native_profile(
    hmc: HMCClient,
    kind: PartitionKind,
    parent: str,
    element: ET.Element,
    before: NativeProfile | None = None,
) -> int:
    path = profile_path(kind, parent, before.uuid if before else None)
    headers = {
        "Accept": "*/*",
        "Content-Type": "application/vnd.ibm.powervm.uom+xml; type=LogicalPartitionProfile",
    }
    if before:
        if not before.etag:
            raise ValueError("profile update requires an opaque ETag")
        headers["If-Match"] = before.etag
    ET.register_namespace("", UOM)
    ET.register_namespace("atom", ATOM)
    response = await hmc._request_with_uuid_path_arguments(
        "POST" if before else "PUT",
        path,
        uuid_path_arguments={
            "partition_uuid": parent,
            **({"profile_uuid": before.uuid} if before else {}),
        },
        content=ET.tostring(element, encoding="unicode"),
        headers=headers,
    )
    if response.status_code not in {200, 201, 202, 204}:
        raise HMCError(
            "native profile write failed; reconcile before retrying",
            response.status_code,
            response.text,
        )

    return response.status_code


async def delete_native_profile(
    hmc: HMCClient, kind: PartitionKind, parent: str, uuid: str
) -> int:
    """Delete a contained profile without collapsing accepted202 into terminal success."""
    path = profile_path(kind, parent, uuid)
    response = await hmc._request_with_uuid_path_arguments(
        "DELETE",
        path,
        uuid_path_arguments={"partition_uuid": parent, "profile_uuid": uuid},
        headers={"Accept": "*/*"},
    )
    if response.status_code not in {200, 202, 204}:
        raise HMCError(
            "native profile deletion failed; reconcile before retrying",
            response.status_code,
        )
    return response.status_code
