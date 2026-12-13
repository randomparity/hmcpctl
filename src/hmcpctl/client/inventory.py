"""Validate storage and switch observations before reducing or filtering them."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl._api_xml import _INVALID, _entry, _payload, _root, flatten
from hmcpctl.client.volume_group_inventory import (
    _ATOM,
    _UOM,
    _check_links,
    _guarded_feed,
    _one,
    _path,
    _reference,
    _resource,
    _scalar,
)
from hmcpctl.documents.storage import named_storage_children
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import is_uuid
from hmcpctl.xmlutil import leaf_text, localname, require_element_content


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
        paths = ("SwitchID", "SwitchName", "SwitchMode")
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
        if (
            localname(node.tag) in _EXACT_NAMES
            and node.text != (node.text or "").strip()
        ):
            raise ValueError("Ambiguous inventory name")


def _switch(node: Element, requested: str, request: str) -> str:
    if any(not child.tag.startswith(_UOM) for child in node.iter()):
        raise ValueError("Unexpected VirtualSwitch namespace")
    atom = _one(_one(node, _UOM + "Metadata"), _UOM + "Atom")
    identity = _scalar(atom, _UOM + "AtomID").casefold()
    if not is_uuid(identity):
        raise ValueError("Invalid VirtualSwitch identity")
    for field in ("SwitchMode", "SwitchName"):
        if node.find(_UOM + field) is not None:
            _scalar(node, _UOM + field)
    if node.find(_UOM + "AssociatedManagedSystem") is not None:
        parent = _one(node, _UOM + "AssociatedManagedSystem")
        if (
            len(parent)
            or parent.get("rel") != "related"
            or _reference(parent.get("href"), request, "")
            != requested.removesuffix("/VirtualSwitch")
        ):
            raise ValueError("Conflicting switch parent")
    return identity


def _entries(
    root: Element, kind: str, request: str, path: str, collection: bool
) -> list[Element]:
    if not collection and root.tag == _ATOM + "entry":
        return [root]
    entries = _guarded_feed(root, kind)
    _check_links(root, {path}, request, required=not entries)
    if not collection and len(entries) != 1:
        raise ValueError("Expected a single inventory entry")
    return entries


def _observations(
    response: httpx.Response, kind: str, *, collection: bool
) -> list[tuple[Element, dict[str, Any]]]:
    request = str(response.request.url)
    path = _path(response.request.url.path)
    payload = _payload(response, path)
    if not payload:
        raise ValueError("Missing inventory document")
    root = _root(payload)
    _check_content(root)
    entries = _entries(root, kind, request, path, collection)
    nodes = [_entry(entry, {_UOM + kind}) for entry in entries]
    _placement(root, kind, nodes)
    seen = set()
    result = []
    for element, node in zip(entries, nodes, strict=True):
        identity = (
            _switch(node, path, request)
            if kind == "VirtualSwitch"
            else _resource(node, kind, request)
        )
        atom_id = _scalar(element, _ATOM + "id").removeprefix("urn:uuid:").casefold()
        if atom_id != identity or identity in seen:
            raise ValueError("Duplicate or conflicting identity")
        seen.add(identity)
        if not collection and path.rsplit("/", 1)[-1] != identity:
            raise ValueError("Unexpected detail identity")
        _check_links(element, {f"{path}/{identity}" if collection else path}, request)
        result.append((node, flatten(element, node)))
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


def _disks(node: Element, resource: dict[str, Any]) -> None:
    for field in ("GroupCapacity", "FreeSpace"):
        if node.find(_UOM + field) is not None:
            _scalar(node, _UOM + field)
    if "VirtualDisks" not in resource:
        return
    collection = _one(node, _UOM + "VirtualDisks")
    for disk in collection.findall(_UOM + "VirtualDisk"):
        if disk.find(_UOM + "DiskCapacity") is not None:
            _scalar(disk, _UOM + "DiskCapacity")
    disks = named_storage_children(resource["VirtualDisks"], "VirtualDisk", "DiskName")
    _duplicates(
        leaf_text(disk["UniqueDeviceID"])
        for disk in disks.values()
        if "UniqueDeviceID" in disk
    )


def groups(response: httpx.Response) -> list[dict[str, Any]]:
    try:
        entries = _observations(response, "VolumeGroup", collection=True)
        _duplicates(_scalar(node, _UOM + "GroupName") for node, _ in entries)
        for node, row in entries:
            _disks(node, row["Resource"])
        return [row for _, row in entries]
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete VolumeGroup inventory. Refresh the VIOS."
        ) from error


def media(response: httpx.Response, group_name: str | None) -> list[dict[str, Any]]:
    try:
        [(node, row)] = _observations(response, "VolumeGroup", collection=False)
        if group_name is not None and _scalar(node, _UOM + "GroupName") != group_name:
            raise ValueError("Group name changed")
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
        return [dict(image) for image in items.values()]
    except _INVALID as error:
        raise HMCError(
            "Invalid or incomplete optical media inventory. Refresh the volume group."
        ) from error
