"""Identity checks for partition and GetNetworkBootDevices responses."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import partial
from itertools import chain
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element  # nosec B405: annotation only

from hmcpctl.client.client_contracts import (
    _reject_non_uuid_path_argument,
    _reject_over_long_path_value,
)
from hmcpctl.client.client_parse import _tag_parse_errors
from hmcpctl.documents.common import UOM_NS
from hmcpctl.jobs import canonical_job_path
from hmcpctl.resource_identity import is_uuid
from hmcpctl.xmlutil import ATOM_NS, WEB_NS, leaf_text, localname, parse_typed_entry

_OPERATION = "GetNetworkBootDevices"
# Allows an encoded console hostname, port, bounded JobID and per-read UUID.
_MAX_IDENTITY_HREF = 2048
_JOB_ID = re.compile(r"[A-Za-z0-9_-]+")
_PARTITION_SELF = re.compile(
    r"/rest/api/uom/(?:ManagedSystem/([^/]+)/)?LogicalPartition/([^/]+)"
)
# RFC 3986 authority without userinfo. urlsplit checks bracketed IP literals.
_AUTHORITY = re.compile(
    r"(?:\[[^\]]+\]|(?:[A-Za-z0-9._~!$&'()*+,;=-]|%[0-9a-fA-F]{2})+)(?::[0-9]+)?"
)
_parse_typed_entry = _tag_parse_errors(parse_typed_entry)


def _children(parent: Element, namespace: str, name: str) -> list[Element]:
    if (parent.text or "").strip() or any(
        (child.tail or "").strip() for child in parent
    ):
        raise ValueError(f"Expected an element container for {name}")
    if any(localname(key) == name for key in parent.attrib):
        raise ValueError(f"Expected {name} as an element")
    matches = [node for node in parent if localname(node.tag) == name]
    if any(node.tag != f"{{{namespace}}}{name}" for node in matches):
        raise ValueError(f"Incorrect namespace for {name}")
    return matches


def _one(parent: Element, namespace: str, path: str) -> Element | None:
    for name in path.split("/"):
        matches = _children(parent, namespace, name)
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError(f"Expected at most one {path}")
        parent = matches[0]
    return parent


def _scalar(parent: Element, namespace: str, path: str) -> str | None:
    node = _one(parent, namespace, path)
    if node is None:
        return None
    value = (node.text or "").strip()
    if len(node) or not value:
        raise ValueError(f"Expected a nonempty scalar {path}")
    return value


def _href(node: Element) -> str:
    if (
        len(node)
        or (node.text or "").strip()
        or any(localname(key) == "href" and key != "href" for key in node.attrib)
    ):
        raise ValueError("Expected an unambiguous identity href attribute")
    href = node.get("href", "")
    if len(href) > _MAX_IDENTITY_HREF:
        raise ValueError("Identity href exceeds the supported URL length")
    try:
        parts = urlsplit(href)
        port = parts.port
    except ValueError as error:
        raise ValueError("Invalid identity href authority") from error
    if parts.netloc and (
        not parts.hostname or port == 0 or not _AUTHORITY.fullmatch(parts.netloc)
    ):
        raise ValueError("Invalid identity href authority")
    if (
        not href
        or any(character.isspace() for character in href)
        or parts.query
        or parts.fragment
        or parts.username is not None
        or (parts.scheme, bool(parts.netloc)) not in {("", False), ("https", True)}
    ):
        raise ValueError("Invalid identity href")
    return parts.path


def _self_paths(entry: Element) -> list[str]:
    return [
        _href(link)
        for link in _children(entry, ATOM_NS, "link")
        if link.get("rel", "SELF").upper() == "SELF"
    ]


def _require_uuid(value: str | None, expected: str, label: str) -> None:
    if value is not None and (not is_uuid(value) or value.lower() != expected.lower()):
        raise ValueError(f"Unexpected {label} in response")


def _request_items(resource: Element, request: Element | None) -> list[Element]:
    """Validate the positions of echoed request fields before reading their values."""
    parameters = _one(request, WEB_NS, "JobParameters") if request is not None else None
    items = (
        _children(parameters, WEB_NS, "JobParameter") if parameters is not None else []
    )
    operation = (
        _one(request, WEB_NS, "RequestedOperation") if request is not None else None
    )
    item_set = set(items)
    owners = {
        "JobID": {resource},
        "TargetUuid": {resource},
        "RequestURL": {resource},
        "JobRequestInstance": {resource},
        "RequestedOperation": {request},
        "OperationName": {operation},
        "GroupName": {operation},
        "JobParameters": {request},
        "JobParameter": {parameters},
        "ParameterName": item_set,
        "ParameterValue": item_set,
    }
    # Inspect the response's direct children and all request fields, including any
    # misplaced wrappers. Results and progress have their own parameter representations.
    identity_trees = (
        child.iter()
        for child in resource
        if child.tag not in {f"{{{WEB_NS}}}Progress", f"{{{WEB_NS}}}Results"}
    )
    for parent in chain((resource,), chain.from_iterable(identity_trees)):
        if any(localname(key) in owners for key in parent.attrib):
            raise ValueError("Expected discovery request identity as an element")
        for child in parent:
            name = localname(child.tag)
            if name in owners and parent not in owners[name]:
                raise ValueError(f"Misplaced {name} in discovery request echo")
    return items


def _verify_partition_links(entry: Element, uuid: str) -> None:
    systems = set()
    for path in _self_paths(entry):
        link = _PARTITION_SELF.fullmatch(path)
        if link is None:
            raise ValueError("Unexpected partition SELF link")
        system, target = link.groups()
        _require_uuid(target, uuid, "partition SELF link")
        if system is not None:
            if not is_uuid(system):
                raise ValueError("Invalid managed system on partition SELF link")
            systems.add(system.lower())
    if len(systems) > 1:
        raise ValueError("Partition SELF links name different managed systems")


def _verify_partition(uuid: str, entry: Element, resource: Element) -> None:
    atom_id = _scalar(entry, ATOM_NS, "id")
    partition_uuid = _scalar(resource, UOM_NS, "PartitionUUID")
    if atom_id is None and partition_uuid is None:
        raise ValueError("Missing partition UUID")
    if atom_id is not None:
        _require_uuid(atom_id.removeprefix("urn:uuid:"), uuid, "Atom id")
    _require_uuid(partition_uuid, uuid, "PartitionUUID")
    _require_uuid(_scalar(resource, UOM_NS, "Metadata/Atom/AtomID"), uuid, "AtomID")
    _verify_partition_links(entry, uuid)
    for field in ("PartitionType", "PartitionState"):
        _scalar(resource, UOM_NS, field)


def verified_partition(xml: str, path: str, uuid: str) -> dict[str, Any]:
    return _parse_typed_entry(
        xml, path, f"{{{UOM_NS}}}LogicalPartition", partial(_verify_partition, uuid)
    )


@dataclass(frozen=True)
class DiscoveryJobIdentity:
    """Partition and profile used to construct the discovery request."""

    lpar_uuid: str
    profile_uuid: str

    def __post_init__(self) -> None:
        _reject_non_uuid_path_argument("lpar_uuid", self.lpar_uuid)
        _reject_non_uuid_path_argument("profile_uuid", self.profile_uuid)

    @property
    def path(self) -> str:
        return f"/rest/api/uom/LogicalPartition/{self.lpar_uuid}/do/{_OPERATION}"

    def parse(self, xml: str, path: str, job_id: str | None = None) -> dict[str, Any]:
        entry = _parse_typed_entry(
            xml, path, f"{{{WEB_NS}}}JobResponse", partial(self._verify, job_id)
        )
        # Keep the verified scalars usable even when firmware annotates them.
        resource = entry["Resource"]
        for field in ("JobID", "Status"):
            if field in resource:
                resource[field] = leaf_text(resource[field])
        return entry

    def _verify(self, job_id: str | None, entry: Element, resource: Element) -> None:
        atom_id = _scalar(entry, ATOM_NS, "id")
        if atom_id is not None and not is_uuid(atom_id.removeprefix("urn:uuid:")):
            raise ValueError("Expected a UUID for the job Atom id")
        observed = _scalar(resource, WEB_NS, "JobID")
        if observed is None or not _JOB_ID.fullmatch(observed):
            raise ValueError("Expected one valid JobID")
        _reject_over_long_path_value("JobID", observed)
        if job_id is not None and job_id != observed:
            raise ValueError("JobID differs from the submitted JobID")
        expected_link = f"/rest/api/uom/jobs/{observed}"
        for path in _self_paths(entry):
            if (
                path != f"nulljobs/{observed}"
                and canonical_job_path(path) != expected_link
            ):
                raise ValueError("Job SELF link differs from the JobID")
        # Polling consumes Status before returning an entry to its caller.
        _scalar(resource, WEB_NS, "Status")
        _require_uuid(
            _scalar(resource, WEB_NS, "TargetUuid"), self.lpar_uuid, "TargetUuid"
        )
        request_url = _one(resource, WEB_NS, "RequestURL")
        if request_url is not None:
            echo_path = _href(request_url).removeprefix("/rest/api/uom/")
            parts = echo_path.split("/")
            if (
                len(parts) != 4
                or parts[0] != "LogicalPartition"
                or parts[2:] != ["do", _OPERATION]
            ):
                raise ValueError("Unexpected RequestURL in response")
            _require_uuid(parts[1], self.lpar_uuid, "RequestURL")
        self._verify_request(resource)

    def _verify_request(self, resource: Element) -> None:
        request = _one(resource, WEB_NS, "JobRequestInstance")
        self._verify_profile(_request_items(resource, request))
        if request is None:
            return
        for field, expected in (
            ("OperationName", _OPERATION),
            ("GroupName", "LogicalPartition"),
        ):
            echo = _scalar(request, WEB_NS, f"RequestedOperation/{field}")
            if echo is not None and echo != expected:
                raise ValueError(f"Unexpected {field} in response")

    def _verify_profile(self, items: list[Element]) -> None:
        profiles = []
        for item in items:
            name = _scalar(item, WEB_NS, "ParameterName")
            if name is None:
                raise ValueError("Missing JobParameter ParameterName")
            if name == "LogicalPartitionProfileUUID":
                profiles.append(_scalar(item, WEB_NS, "ParameterValue"))
        if profiles:
            if len(profiles) != 1 or profiles[0] is None:
                raise ValueError("Expected one LogicalPartitionProfileUUID value")
            _require_uuid(profiles[0], self.profile_uuid, "LogicalPartitionProfileUUID")
