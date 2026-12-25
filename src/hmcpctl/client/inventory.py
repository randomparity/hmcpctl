"""Validate storage and switch observations before reducing or filtering them."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_xml import _INVALID, _entry, _payload, _root, flatten
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client.volume_group_inventory import (
    _ATOM,
    _METADATA_ATTRIBUTES,
    _UOM,
    _check_links,
    _entry_key,
    _guarded_feed,
    _one,
    _parent,
    _path,
    _resource,
    _scalar,
)
from hmcpctl.client.volume_group_lifecycle import group_system
from hmcpctl.documents.storage import (
    group_backing_identifiers,
    named_storage_children,
)
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import (
    _IGNORED_ATTRS,
    leaf_text,
    localname,
    require_element_content,
)


def _placed(root: Element, tag: str, expected: Iterable[Element]) -> None:
    if [node for node in root.iter() if localname(node.tag) == tag] != list(expected):
        raise ValueError(f"Misplaced {tag}")


def _children(parents: list[Element], tag: str) -> list[Element]:
    return [child for parent in parents for child in parent.findall(_UOM + tag)]


def _placement(root: Element, kind: str, nodes: list[Element]) -> None:
    """Include Atom metadata and siblings outside the selected content in the check."""
    if kind == "VolumeGroup":
        # A disk can link back to its group. _resource checks that link separately.
        expected = []
        for node in nodes:
            expected.append(node)
            expected.extend(
                node.findall(f"{_UOM}VirtualDisks/{_UOM}VirtualDisk/{_UOM}VolumeGroup")
            )
        _placed(root, kind, expected)
        paths = (
            "AssociatedManagedSystem",
            "AssociatedVirtualIOServer",
            "GroupName",
            "GroupCapacity",
            "FreeSpace",
            "VirtualDisks/VirtualDisk",
            "MediaRepositories/VirtualMediaRepository/OpticalMedia/VirtualOpticalMedia",
        )
    elif kind == "VirtualIOServer":
        _placed(root, kind, nodes)
        paths = ("VirtualSCSIMappings/VirtualSCSIMapping/Storage/VirtualOpticalMedia",)
    else:
        _placed(root, kind, nodes)
        paths = ("SwitchID", "SwitchName", "SwitchMode", "AssociatedManagedSystem")
    for path in paths:
        current = nodes
        for tag in path.split("/"):
            current = _children(current, tag)
            _placed(root, tag, current)


_EXACT_NAMES = {
    "GroupName",
    "DiskName",
    "MediaName",
    "AdapterName",
    "BackingDeviceName",
    "TargetName",
    "SwitchName",
    "RepositoryName",
}


def _check_content(root: Element) -> None:
    for node in root.iter():
        if node.tag == _ATOM + "link" and node.get("rel", "").casefold() in {
            "next",
            "prev",
            "previous",
        }:
            raise ValueError("Incomplete paginated inventory")
        if not node.tag.startswith(_UOM):
            continue
        if len(node):
            require_element_content(node)
        if node.tag == _UOM + "VirtualOpticalMedia":
            # Field scans stay linear only when media subtrees are disjoint.
            _placed(node, "VirtualOpticalMedia", [node])
            _placed(node, "Resource", [])
            for tag in ("MediaName", "Size", "MediaUDID", "MountType"):
                _placed(node, tag, node.findall(_UOM + tag))
        if (
            localname(node.tag) in _EXACT_NAMES
            and node.text != (node.text or "").strip()
        ):
            raise ValueError("Ambiguous inventory name")


def _switch(node: Element, requested: str, request: str) -> str:
    if any(not child.tag.startswith(_UOM) for child in node.iter()):
        raise ValueError("Unexpected VirtualSwitch namespace")
    atom = _one(_one(node, _UOM + "Metadata"), _UOM + "Atom")
    identity = _scalar(atom, _UOM + "AtomID")
    if not is_uuid(identity):
        raise ValueError("Invalid VirtualSwitch identity")
    for field in ("SwitchMode", "SwitchName"):
        if node.find(_UOM + field) is not None:
            _scalar(node, _UOM + field)
    _parent(
        node,
        "AssociatedManagedSystem",
        request,
        requested.removesuffix("/VirtualSwitch"),
    )
    return identity


def _entries(
    root: Element, kind: str, request: str, path: str, collection: bool
) -> list[tuple[Element | None, Element]]:
    if not collection and kind == "VolumeGroup" and root.tag == _UOM + kind:
        return [(None, root)]
    if not collection and root.tag == _ATOM + "entry":
        entries = [root]
    else:
        entries = _guarded_feed(root, kind)
        _check_links(root, {path}, request, required=not entries, plain=True)
        if not collection and len(entries) != 1:
            raise ValueError("Expected a single inventory entry")
    return [(entry, _entry(entry, {_UOM + kind})) for entry in entries]


def _observations(
    response: httpx.Response, kind: str, *, collection: bool
) -> list[tuple[Element, dict[str, Any]]]:
    payload = _payload(response, _path(response.request.url.path))
    if not payload:
        raise ValueError("Missing inventory document")
    return _document_rows(response, kind, payload, collection=collection)


def _document_rows(
    response: httpx.Response, kind: str, payload: bytes | str, *, collection: bool
) -> list[tuple[Element, dict[str, Any]]]:
    """Apply the same wire identity checks to a read or a returned write document."""
    request = str(response.request.url)
    path = _path(response.request.url.path)
    root = _root(payload)
    _check_content(root)
    entries = _entries(root, kind, request, path, collection)
    _placement(root, kind, [node for _, node in entries])
    seen = set()
    result = []
    for element, node in entries:
        raw = (
            _switch(node, path, request)
            if kind == "VirtualSwitch"
            else _resource(node, kind, request)
        )
        identity = resource_uuid_key(raw)
        if element is not None:
            if _entry_key(element) != identity:
                raise ValueError("Conflicting identity")
            _check_links(
                element,
                {f"{path}/{identity}" if collection else path},
                request,
                plain=True,
            )
        if identity in seen:
            raise ValueError("Duplicate identity")
        seen.add(identity)
        if not collection and path.rsplit("/", 1)[-1] != identity:
            raise ValueError("Unexpected detail identity")
        row = flatten(element, node)
        row["UUID"] = row["UUID"] or raw
        result.append((node, row))
    return result


def _duplicates(values: Iterable[object]) -> None:
    seen = set()
    for value in values:
        if value in seen:
            raise ValueError("Duplicate inventory identifier")
        seen.add(value)


def number(node: Element, field: str) -> int:
    value = _scalar(node, _UOM + field)
    if not value.isascii() or not value.isdecimal():
        raise ValueError(f"Invalid numeric {field}")
    return int(value)


def switches(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        entries = _observations(response, "VirtualSwitch", collection=True)
        _duplicates(number(node, "SwitchID") for node, _ in entries)
        return [row for _, row in entries]
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete VirtualSwitch inventory. Refresh the system."
        ) from error


def _disks(node: Element, resource: dict[str, Any]) -> dict[str, Mapping[str, Any]]:
    for field in ("GroupCapacity", "FreeSpace"):
        if node.find(_UOM + field) is not None:
            _scalar(node, _UOM + field)
    if "VirtualDisks" not in resource:
        return {}
    collection = _one(node, _UOM + "VirtualDisks")
    for disk in collection.findall(_UOM + "VirtualDisk"):
        if disk.find(_UOM + "DiskCapacity") is not None:
            _scalar(disk, _UOM + "DiskCapacity")
    return named_storage_children(resource["VirtualDisks"], "VirtualDisk", "DiskName")


def _unique_group_backings(resources: Iterable[Mapping[str, Any]]) -> None:
    _duplicates(
        (position, value)
        for resource in resources
        for position, value in enumerate(group_backing_identifiers(resource))
        if value is not None
    )


def groups(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        entries = _observations(response, "VolumeGroup", collection=True)
        _duplicates(_scalar(node, _UOM + "GroupName") for node, _ in entries)
        disks = [
            disk
            for node, row in entries
            for disk in _disks(node, row["Resource"]).values()
        ]
        _duplicates(leaf_text(disk["DiskName"]) for disk in disks)
        _duplicates(
            leaf_text(disk["UniqueDeviceID"])
            for disk in disks
            if "UniqueDeviceID" in disk
        )
        rows = [row for _, row in entries]
        group_system(rows, None)
        _unique_group_backings(row["Resource"] for row in rows)
        return rows
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete VolumeGroup inventory. Refresh the VIOS."
        ) from error


def _check_group_identity(listed: Mapping[str, Any], detail: Mapping[str, Any]) -> None:
    if leaf_text(listed.get("GroupName")) != leaf_text(detail.get("GroupName")):
        raise ValueError("Group name changed")
    for expected, observed in zip(
        group_backing_identifiers(listed),
        group_backing_identifiers(detail),
        strict=True,
    ):
        if expected is not None and observed is not None and observed != expected:
            raise ValueError("Group backing identity changed")


def _check_media_detail(
    listing: list[dict[str, Any]], row: dict[str, Any]
) -> Mapping[str, Any]:
    # Detail can reveal a backing ID that was missing from the selected listing.
    resources = []
    selected = None
    selected_key = resource_uuid_key(row["UUID"])
    for entry in listing:
        if resource_uuid_key(entry["UUID"]) == selected_key:
            selected = entry["Resource"]
        else:
            resources.append(entry["Resource"])
    if selected is None:
        raise ValueError("Group detail does not match any listed group")
    _check_group_identity(selected, row["Resource"])
    resources.append(row["Resource"])
    _unique_group_backings(resources)
    return selected


def _remember_identity(
    known: dict[str, str], system: str | None, resource: Mapping[str, Any]
) -> None:
    """Remember the first value of each identifier across sparse upload reads."""
    serial, device = group_backing_identifiers(resource)
    for field, value in (
        ("system", resource_uuid_key(system) if system is not None else None),
        ("GroupSerialID", serial),
        ("UniqueDeviceID", device),
    ):
        if value is None:
            continue
        if (
            not isinstance(value, str)
            or not value.strip()
            or known.setdefault(field, value) != value
        ):
            raise ValueError(f"Invalid or conflicting group {field}")


def upload_identity(
    response: httpx.Response, listing: list[dict[str, Any]], system: str | None
) -> dict[str, str] | None:
    """Seed one upload from a verified group, or report the repository absent."""
    if response.status_code in {204, 404} or (
        response.status_code == 200 and not response.content
    ):
        return None
    try:
        [(node, row)] = _observations(response, "VolumeGroup", collection=False)
        selected = _check_media_detail(listing, row)
        parent = group_system([row], system)
        if node.find(f"{_UOM}MediaRepositories/{_UOM}VirtualMediaRepository") is None:
            return None
        _one(_one(node, _UOM + "MediaRepositories"), _UOM + "VirtualMediaRepository")
        known: dict[str, str] = {}
        _remember_identity(known, system, selected)
        _remember_identity(known, parent, row["Resource"])
        return known
    except _INVALID as error:
        raise HMCError(
            "Invalid media repository identity. Refresh the volume group."
        ) from error


def media(
    response: httpx.Response,
    listing: list[dict[str, Any]] | None,
    system: str | None,
    upload: dict[str, str] | None,
) -> list[dict[str, Any]]:
    return media_document(response, listing, system, upload)[2]


def media_document(
    response: httpx.Response,
    listing: list[dict[str, Any]] | None,
    system: str | None,
    upload: dict[str, str] | None,
) -> tuple[Element, dict[str, Any], list[dict[str, Any]]]:
    """Keep the validated XML together with its projections for grouped writes."""
    try:
        [(node, row)] = _observations(response, "VolumeGroup", collection=False)
        parent = group_system([row], system)
        if listing is not None:
            _check_media_detail(listing, row)
        if upload is not None:
            _remember_identity(upload, parent, row["Resource"])
        repositories = _one(node, _UOM + "MediaRepositories")
        repo = _one(repositories, _UOM + "VirtualMediaRepository")
        _one(repo, _UOM + "OpticalMedia")
        resource = row["Resource"]
        libraries = named_storage_children(
            resource["MediaRepositories"], "VirtualMediaRepository", "RepositoryName"
        )
        (library,) = libraries.values()
        items = named_storage_children(
            library["OpticalMedia"], "VirtualOpticalMedia", "MediaName"
        )
        _duplicates(
            leaf_text(item["MediaUDID"])
            for item in items.values()
            if "MediaUDID" in item
        )
        return node, resource, [dict(image) for image in items.values()]
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete optical media inventory. Refresh the volume group."
        ) from error


_GROUP_ATTRIBUTES = _METADATA_ATTRIBUTES | _IGNORED_ATTRS | {"group", "href", "rel"}
_ROW_NAMES = {
    "PhysicalVolume": "VolumeName",
    "VirtualDisk": "DiskName",
    "VirtualMediaRepository": "RepositoryName",
    "VirtualOpticalMedia": "MediaName",
}
# The parent links are checked for contradiction. The rest is not group content.
_NOT_CONTENT = _GROUP_ATTRIBUTES | {
    "@attrs",
    "Metadata",
    "AssociatedManagedSystem",
    "AssociatedVirtualIOServer",
}


def _text(value: object) -> str:
    text = leaf_text(value)
    return text if isinstance(text, str) else ""


def _keyed(tag: str, value: Any) -> dict[Any, Any]:
    """The rows of one element, by name for the named kinds and else by position."""
    rows = value if isinstance(value, list) else [value]
    name = _ROW_NAMES.get(tag)
    return {_text(row[name]) if name else at: row for at, row in enumerate(rows)}


def _lost(listed: object, reply: object) -> str | None:
    """Name the first thing *listed* shows that *reply* does not, or None."""
    if _text(listed):
        return None if _text(reply) else "is empty"
    if not isinstance(listed, Mapping):
        return None
    shown = reply if isinstance(reply, Mapping) else {}
    for tag in listed:
        if tag in _NOT_CONTENT:
            continue
        kept = _keyed(tag, shown.get(tag, []))
        for key, row in _keyed(tag, listed[tag]).items():
            label = f"{tag} {key!r}" if tag in _ROW_NAMES else tag
            if key not in kept:
                return f"{label} is missing"
            if lost := _lost(row, kept[key]):
                return f"{label}: {lost}"
    return None


def _check_group_contents(node: Element, resource: Mapping[str, Any]) -> None:
    """Refuse a group document that is unreadable or contradicts itself."""
    for element in node.iter():
        if element.attrib.keys() - _GROUP_ATTRIBUTES:
            raise ValueError(f"{localname(element.tag)} has an unexpected attribute")
    # _check_content already refuses the other padded names.
    for name in node.iter(_UOM + "VolumeName"):
        if name.text != (name.text or "").strip():
            raise ValueError("Ambiguous inventory name")
    if not named_storage_children(
        resource.get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
    ):
        raise ValueError("it has no physical volume")
    named_storage_children(resource.get("VirtualDisks"), "VirtualDisk", "DiskName")
    repositories = named_storage_children(
        resource.get("MediaRepositories"), "VirtualMediaRepository", "RepositoryName"
    )
    if len(repositories) > 1:
        raise ValueError("it has more than one media repository")
    for repository in repositories.values():
        images = named_storage_children(
            repository.get("OpticalMedia"), "VirtualOpticalMedia", "MediaName"
        )
        _duplicates(
            _text(image["MediaUDID"])
            for image in images.values()
            if "MediaUDID" in image
        )


def editable_group(
    response: httpx.Response, listing: list[dict[str, Any]]
) -> tuple[Element, str | None]:
    """The group element of *response*, once it shows all that *listing* shows for it.

    A whole-group write drops what the document omits (ADR 0554). Also returns the
    system the reply names if no listed group names one, for the caller to verify.
    """
    group = response.request.url.path.rsplit("/", 1)[-1]
    try:
        [(node, row)] = _observations(response, "VolumeGroup", collection=False)
        _check_group_contents(node, row["Resource"])
        listed = _check_media_detail(listing, row)
        scope = group_system(listing, None)
        system = group_system([row], scope)
        if lost := _lost(listed, row["Resource"]):
            raise ValueError(
                f"the VIOS's group listing shows more than the group: {lost}"
            )
    except (*_INVALID, HMCError) as error:
        status = error.status_code if isinstance(error, HMCError) else None
        raise HMCError(
            f"Refusing to change volume group {group}: {error}. Nothing was written. "
            "Retry, or inspect the group on the VIOS.",
            409 if status in (None, 200) else status,
            error.body if isinstance(error, HMCError) else None,
        ) from error
    return node, system if scope is None else None
