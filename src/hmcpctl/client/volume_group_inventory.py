"""Strict, scoped inventory reads used before destructive storage changes."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import Element  # nosec B405

from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import (
    ATOM_NS,
    _complete_feed_elements,
    _flatten_feed,
    element_to_dict,
    localname,
    parse_atom_entry,
    require_element_content,
)

if TYPE_CHECKING:
    from hmcpctl.client.client_contracts import StorageClient


_ATOM = f"{{{ATOM_NS}}}"
_UOM = f"{{{UOM_NS}}}"
_METADATA_ATTRIBUTES = {"kb", "kxe", "schemaVersion", "ksv"}
_STORAGE_COLLECTIONS = {
    "PhysicalVolumes",
    "VirtualDisks",
    "MediaRepositories",
    "OpticalMedia",
    "VirtualSCSIMappings",
    "StoragePools",
}


def _path(value: str) -> str:
    return "/".join(
        resource_uuid_key(part) if is_uuid(part) else part for part in value.split("/")
    )


def is_plain_link(text: str) -> bool:
    """Whether a raw link has no whitespace and no other non-printable character.

    ``urlsplit`` deletes tabs and newlines, so check a link before parsing it.
    """
    return text.isprintable() and " " not in text


def _reference(
    href: str | None, request: str, query: str, *, plain: bool = True
) -> str:
    """Return the path of a link to the request's origin.

    Only readers of links outside volume groups and their VIOS pass ``plain=False``.
    """
    if not href or not href.startswith(("/", "https://")):
        raise ValueError("missing or unsupported storage URI reference")
    if plain and not is_plain_link(href):
        raise ValueError("storage link has whitespace or a control character")
    actual = urlsplit(urljoin(request, href))
    expected = urlsplit(request)
    if (
        actual.scheme != "https"
        or actual.username is not None
        or actual.password is not None
        or actual.hostname != expected.hostname
        or (443 if actual.port is None else actual.port)
        != (443 if expected.port is None else expected.port)
        or actual.query != query
        or actual.fragment
    ):
        raise ValueError("storage link origin or projection differs from the request")
    return _path(actual.path)


def _check_links(
    element: Element,
    paths: set[str],
    request: str,
    *,
    required: bool = False,
    plain: bool = False,
) -> None:
    """Compare SELF and page links. Volume group and VIOS readers pass ``plain=True``."""
    query = urlsplit(request).query
    atom_links = [child for child in element if localname(child.tag) == "link"]
    if any(link.tag != _ATOM + "link" or not link.get("rel") for link in atom_links):
        raise ValueError("storage link has an unverified namespace or relation")
    links = [link for link in atom_links if link.get("rel", "").casefold() == "self"]
    if element.tag == _ATOM + "feed":
        for link in atom_links:
            relation = link.attrib["rel"]
            if (
                relation != relation.strip()
                or len(link)
                or (link.text or "").strip(" \t\r\n")
            ):
                raise ValueError("storage collection has an unreadable Atom link")
            if relation.casefold() in {"first", "last"} and (
                _reference(link.get("href"), request, query, plain=plain) not in paths
            ):
                raise ValueError("storage collection links to another page")
    if required and not links:
        raise ValueError("empty storage collection has no identifying SELF link")
    if any(
        _reference(link.get("href"), request, query, plain=plain) not in paths
        for link in links
    ):
        raise ValueError("storage SELF link differs from the requested resource")


def _one(element: Element, tag: str) -> Element:
    children = element.findall(tag)
    if len(children) != 1:
        raise ValueError(f"missing or ambiguous {localname(tag)} identity")
    return children[0]


def _scalar(element: Element, tag: str) -> str:
    node = _one(element, tag)
    if (
        len(node)
        or not (node.text or "").strip()
        or node.attrib.keys() - _METADATA_ATTRIBUTES
    ):
        raise ValueError(f"unverified {localname(tag)} scalar identity")
    if tag in {_UOM + "AtomID", _UOM + "PartitionUUID"}:
        return node.text or ""
    return (node.text or "").strip()


def _entry_key(element: Element) -> str:
    # Atom envelope whitespace is accepted on ST42 receipts. Only the envelope
    # can carry a URN prefix. Validate the UUID inside it without further trimming.
    value = _scalar(element, _ATOM + "id")
    return resource_uuid_key(value.removeprefix("urn:uuid:"))


def _parent(node: Element, tag: str, request: str, path: str) -> None:
    if node.find(_UOM + tag) is None:
        return
    parent = _one(node, _UOM + tag)
    if (
        len(parent)
        or (parent.text or "").strip()
        or _parent_link(parent.attrib, tag, request) != path
    ):
        raise ValueError(f"Conflicting {tag} parent")


def _parent_link(link: object, tag: str, request: str) -> str:
    if (
        not isinstance(link, Mapping)
        or link.get("rel") != "related"
        or link.keys() - (_METADATA_ATTRIBUTES | {"href", "rel"})
        or not isinstance(link.get("href"), str | None)
    ):
        raise ValueError(f"Conflicting {tag} parent")
    return _reference(link.get("href"), request, "")


def _check_associations(node: Element, kind: str, request: str, identity: str) -> None:
    for association in node.iter():
        if association.tag in {
            _UOM + "AssociatedManagedSystem",
            _UOM + "VolumeGroup",
            _UOM + "link",
        }:
            if association is node:
                continue
            if (
                len(association)
                or (association.text or "").strip()
                or association.get("rel") != "related"
                or association.attrib.keys() - (_METADATA_ATTRIBUTES | {"href", "rel"})
            ):
                raise ValueError(
                    "storage ownership association has invalid content or identity attributes"
                )
            _reference(association.get("href"), request, "")
    if kind == "VolumeGroup":
        owner = _path(urlsplit(request).path).partition("/VolumeGroup")[0]
        _parent(node, "AssociatedVirtualIOServer", request, owner)
        group_path = f"{owner}/VolumeGroup/{identity}"
        for disk in node.findall(_UOM + "VirtualDisks/" + _UOM + "VirtualDisk"):
            if disk.find(_UOM + "VolumeGroup") is not None:
                link = _one(disk, _UOM + "VolumeGroup")
                if _reference(link.get("href"), request, "") != group_path:
                    raise ValueError(
                        "virtual disk association differs from the containing group"
                    )


def _mapping_identities(node: Element) -> None:
    for mapping in node.findall(
        _UOM + "VirtualSCSIMappings/" + _UOM + "VirtualSCSIMapping"
    ):
        for adapter in mapping.findall(_UOM + "ServerAdapter"):
            _scalar(adapter, _UOM + "AdapterName")
            for field in ("BackingDeviceName", "UniqueDeviceID"):
                if adapter.find(_UOM + field) is not None:
                    _scalar(adapter, _UOM + field)
        for target in mapping.findall(_UOM + "TargetDevice/*"):
            _scalar(target, _UOM + "TargetName")
            if target.find(_UOM + "UniqueDeviceID") is not None:
                _scalar(target, _UOM + "UniqueDeviceID")


def _child_identities(node: Element) -> None:
    fields = {
        "VirtualDisk": ("DiskName", "UniqueDeviceID"),
        "VirtualOpticalMedia": ("MediaName", "MediaUDID", "Size", "MountType"),
        "VirtualMediaRepository": ("RepositoryName", "RepositorySize"),
        "LogicalUnit": ("UnitName", "UniqueDeviceID"),
    }
    for child in node.iter():
        tag = localname(child.tag)
        if tag in _STORAGE_COLLECTIONS:
            require_element_content(child)
        names = fields.get(tag)
        if names is not None:
            name, *optional = names
            _scalar(child, _UOM + name)
            for field in optional:
                if child.find(_UOM + field) is not None:
                    _scalar(child, _UOM + field)


def _resource(node: Element, kind: str, request: str) -> str:
    if node.tag != _UOM + kind or any(
        not child.tag.startswith(_UOM) for child in node.iter()
    ):
        raise ValueError(f"{kind} contains an unexpected namespace")
    atom = _one(_one(node, _UOM + "Metadata"), _UOM + "Atom")
    identity = _scalar(atom, _UOM + "AtomID")
    if not is_uuid(identity):
        raise ValueError(f"{kind} has an invalid resource identity")
    key = resource_uuid_key(identity)
    if kind == "VirtualIOServer":
        if resource_uuid_key(_scalar(node, _UOM + "PartitionUUID")) != key:
            raise ValueError("VIOS has conflicting identity")
        if _scalar(node, _UOM + "PartitionType") != "Virtual IO Server":
            raise ValueError("VIOS partition type differs from the selected resource")
        _scalar(node, _UOM + "PartitionName")
        _one(node, _UOM + "AssociatedManagedSystem")
        if node.find(_UOM + "SystemName") is not None:
            _scalar(node, _UOM + "SystemName")
        _mapping_identities(node)
    else:
        _scalar(node, _UOM + "GroupName")
        for name in ("GroupSerialID", "UniqueDeviceID"):
            if node.find(_UOM + name) is not None:
                _scalar(node, _UOM + name)
    _child_identities(node)
    for member in node.iter(_UOM + "PhysicalVolume"):
        for field in ("VolumeName", "UniqueDeviceID"):
            _scalar(member, _UOM + field)
        for field in (
            "VolumeUniqueID",
            "ReservePolicy",
            "ReservePolicyAlgorithm",
            "AvailableForUsage",
            "IsFibreChannelBacked",
            "IsISCSIBacked",
        ):
            if member.find(_UOM + field) is not None:
                _scalar(member, _UOM + field)
    _check_associations(node, kind, request, key)
    return identity


def _check_requested_identity(identity: str, request: str) -> None:
    requested = urlsplit(request).path.rsplit("/", 1)[-1]
    if resource_uuid_key(requested) != resource_uuid_key(identity):
        raise ValueError("resource identity differs from the requested detail")


def _guarded_feed(root: Element, kind: str) -> list[Element]:
    """Admit the complete Atom envelope before relying on a collection observation."""
    require_element_content(root)
    elements = _complete_feed_elements(root, kind)
    envelope_tags = {_ATOM + "feed", _ATOM + "content", _UOM + kind}
    if list(root.iter(_ATOM + "entry")) != elements or any(
        descendant.tag in envelope_tags
        for child in root
        if child.tag != _ATOM + "entry"
        for descendant in child.iter()
    ):
        raise ValueError("storage collection contains misplaced entries or content")
    totals = [child for child in root if localname(child.tag) == "totalResults"]
    if len(totals) > 1 or any(len(total) for total in totals):
        raise ValueError("storage collection has an ambiguous result count")
    offsets = [child for child in root if localname(child.tag) == "startIndex"]
    if offsets and (
        len(offsets) != 1 or len(offsets[0]) or (offsets[0].text or "").strip() != "1"
    ):
        raise ValueError(
            "storage collection has an incomplete or ambiguous result offset"
        )
    return elements


def parsed_inventory(
    body: bytes, request: str, kind: str, *, collection: bool = False
) -> list[tuple[Element, dict[str, Any]]]:
    """Return the exact typed resources and their admitted inventory entries."""
    try:
        root = DET.fromstring(body)
        if any(
            "{http://www.w3.org/XML/1998/namespace}base" in node.attrib
            for node in root.iter()
        ):
            raise ValueError("inherited storage URI base is unverified")
        requested = _path(urlsplit(request).path)
        if not collection and root.tag == _UOM + kind:
            identity = _resource(root, kind, request)
            _check_requested_identity(identity, request)
            return [
                (
                    root,
                    {
                        "UUID": identity,
                        "ResourceType": kind,
                        "Resource": element_to_dict(root),
                    },
                )
            ]
        if root.tag == _ATOM + "entry" and not collection:
            elements = [root]
            rows = [parse_atom_entry(root)]
        else:
            elements = _guarded_feed(root, kind)
            rows = _flatten_feed(elements, kind)
            _check_links(root, {requested}, request, required=not rows, plain=True)
        if not collection and len(rows) != 1:
            raise ValueError(f"{kind} detail needs exactly one entry")
        result = []
        for element, row in zip(elements, rows, strict=True):
            require_element_content(element)
            bodies = [child for child in element if localname(child.tag) == "content"]
            ids = [child for child in element if localname(child.tag) == "id"]
            if (
                len(bodies) != 1
                or bodies[0].tag != _ATOM + "content"
                or len(bodies[0]) != 1
                or len(ids) != 1
                or ids[0].tag != _ATOM + "id"
            ):
                raise ValueError(f"{kind} contains ambiguous content or Atom identity")
            require_element_content(bodies[0])
            node = bodies[0][0]
            media = bodies[0].get("type")
            if media and not _content_type(media, kind):
                raise ValueError(f"{kind} has a conflicting Atom content type")
            identity = resource_uuid_key(_resource(node, kind, request))
            if not collection:
                _check_requested_identity(identity, request)
            if _entry_key(element) != identity:
                raise ValueError(f"{kind} has conflicting identity")
            paths = {f"{requested}/{identity}"} if collection else {requested}
            if kind == "VirtualIOServer":
                direct = f"/rest/api/uom/VirtualIOServer/{identity}"
                paths.update({direct, f"{direct}/{identity}"})
            _check_links(element, paths, request, plain=True)
            result.append((node, row))
        return result
    except (
        DET.ParseError,
        DefusedXmlException,
        ValueError,
        LookupError,
        RecursionError,
    ) as exc:
        raise HMCError(f"Cannot verify {kind} inventory: {exc}") from exc


def _content_type(value: str, kind: str) -> bool:
    from email.message import Message

    header = Message()
    header["Content-Type"] = value
    types = [v for k, v in (header.get_params() or [])[1:] if k.casefold() == "type"]
    return (
        header.get_content_type() == "application/vnd.ibm.powervm.uom+xml"
        and types == [kind]
    )


async def read_inventory(
    hmc: StorageClient,
    path: str,
    kind: str,
    ids: Mapping[str, str],
    *,
    collection: bool = False,
) -> list[dict[str, Any]]:
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments=ids,
        headers=hmc._uom_headers(kind, include_schema_version=kind != "VolumeGroup"),
    )
    if response.status_code != 200 or not response.content:
        raise HMCError(
            f"Cannot verify {kind} inventory at {path}", response.status_code
        )
    if "link" in response.headers or "content-range" in response.headers:
        raise HMCError(f"Cannot verify incomplete {kind} inventory at {path}")
    return [
        row
        for _, row in parsed_inventory(
            response.content, str(response.request.url), kind, collection=collection
        )
    ]
