"""Identity checks for partition and GetNetworkBootDevices responses."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element  # nosec B405: annotation only

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client.client_contracts import (
    _reject_non_uuid_path_argument,
    reject_over_long_path_value,
)
from hmcpctl.client.client_parse import _tag_parse_errors
from hmcpctl.documents.common import UOM_NS
from hmcpctl.jobs import canonical_job_path
from hmcpctl.xmlutil import (
    ATOM_NS,
    WEB_NS,
    leaf_text,
    localname,
    parse_typed_entry,
    require_element_content,
)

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
    require_element_content(parent)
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
    value = node.text or ""
    if len(node) or not value.strip():
        raise ValueError(f"Expected a nonempty scalar {path}")
    if path in {
        "id",
        "PartitionUUID",
        "Metadata/Atom/AtomID",
        "TargetUuid",
        "ParameterValue",
    }:
        return value
    return value.strip()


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
    if value is not None and (
        not is_uuid(value) or resource_uuid_key(value) != resource_uuid_key(expected)
    ):
        raise ValueError(f"Unexpected {label} in response")


_WEB = f"{{{WEB_NS}}}"
_PROFILE = "LogicalPartitionProfileUUID"
# Each role is assigned only after its parent has acquired its own verified role.
_REQUEST_OWNERS = {
    "JobID": "JobResponse",
    "TargetUuid": "JobResponse",
    "RequestURL": "JobResponse",
    "JobRequestInstance": "JobResponse",
    "RequestedOperation": "JobRequestInstance",
    "JobParameters": "JobRequestInstance",
    "OperationName": "RequestedOperation",
    "GroupName": "RequestedOperation",
    "JobParameter": "JobParameters",
    "ParameterName": "JobParameter",
    "ParameterValue": "JobParameter",
}
_REQUEST_NAMES = {*_REQUEST_OWNERS, _PROFILE}


def _profile_alias(qname: str, owner: str | None) -> bool:
    """Only the WEB spelling or a collision at a parameter owner denotes the alias."""
    return localname(qname) == _PROFILE and (
        qname == _WEB + _PROFILE or owner in {"JobParameters", "JobParameter"}
    )


def _request_role(child: Element, parent_role: str | None) -> str | None:
    name = localname(child.tag)
    if _profile_alias(child.tag, parent_role):
        raise ValueError(f"Expected {_PROFILE} as a named JobParameter")
    owner = _REQUEST_OWNERS.get(name)
    if owner is None:
        return None
    if parent_role == owner:
        if child.tag != _WEB + name:
            raise ValueError(f"Incorrect namespace for {name}")
        return name
    if child.tag == _WEB + name:
        raise ValueError(f"Misplaced {name} in discovery request echo")
    return None


def _request_attribute(parent: Element, role: str | None, attr: str) -> bool:
    name = localname(attr)
    if name == _PROFILE and attr.startswith("{"):
        return _profile_alias(attr, role)
    return name in _REQUEST_NAMES and (
        role is not None
        or attr.startswith(_WEB)
        or (not attr.startswith("{") and parent.tag.startswith(_WEB))
    )


def _check_request_ownership(root: Element, resource: Element) -> None:
    pending: list[tuple[Element, str | None]] = [(root, None)]
    while pending:
        parent, role = pending.pop()
        for attr in parent.attrib:
            if _request_attribute(parent, role, attr):
                raise ValueError(f"Expected {localname(attr)} as an element")
        for child in parent:
            if child is resource:
                pending.append((child, "JobResponse"))
            elif parent is resource and child.tag in {
                _WEB + "Results",
                _WEB + "Progress",
            }:
                continue
            else:
                pending.append((child, _request_role(child, role)))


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
            systems.add(resource_uuid_key(system))
    if len(systems) > 1:
        raise ValueError("Partition SELF links name different managed systems")


def _verify_partition(
    uuid: str, _root: Element, entry: Element, resource: Element
) -> None:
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


def verified_partition(xml: bytes, path: str, uuid: str) -> dict[str, Any]:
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

    def parse(self, xml: bytes, path: str, job_id: str | None = None) -> dict[str, Any]:
        entry = _parse_typed_entry(
            xml, path, f"{{{WEB_NS}}}JobResponse", partial(self._verify, job_id)
        )
        # Keep the verified scalars usable even when firmware annotates them.
        resource = entry["Resource"]
        for field in ("JobID", "Status"):
            if field in resource:
                resource[field] = leaf_text(resource[field])
        return entry

    def _verify(
        self,
        job_id: str | None,
        root: Element,
        entry: Element,
        resource: Element,
    ) -> None:
        _check_request_ownership(root, resource)
        atom_id = _scalar(entry, ATOM_NS, "id")
        if atom_id is not None and not is_uuid(atom_id.removeprefix("urn:uuid:")):
            raise ValueError("Expected a UUID for the job Atom id")
        observed = _scalar(resource, WEB_NS, "JobID")
        if observed is None or not _JOB_ID.fullmatch(observed):
            raise ValueError("Expected one valid JobID")
        reject_over_long_path_value("JobID", observed)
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
        if request is None:
            return
        parameters = _one(request, WEB_NS, "JobParameters")
        if parameters is not None:
            self._verify_profile(_children(parameters, WEB_NS, "JobParameter"))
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
            if name == _PROFILE:
                profiles.append(_scalar(item, WEB_NS, "ParameterValue"))
        if profiles:
            if len(profiles) != 1 or profiles[0] is None:
                raise ValueError("Expected one LogicalPartitionProfileUUID value")
            _require_uuid(profiles[0], self.profile_uuid, "LogicalPartitionProfileUUID")
