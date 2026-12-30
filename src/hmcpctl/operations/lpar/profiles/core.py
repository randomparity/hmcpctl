"""Contained saved-profile lifecycle with verified recovery and honest outcomes."""

from __future__ import annotations

import asyncio
import json
import secrets
import shlex
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Literal, cast
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl._api_submission import (
    _JOB_TAGS,
    _job_element,
    _submission_field,
    job_binding,
)
from hmcpctl._api_xml import (
    _check_xml_links,
    _document_resource,
    created_document,
    flatten,
    observed_document,
    observed_feed,
    scalar,
)
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_profiles import (
    NativeProfile,
    PartitionKind,
    _validate_parent,
    delete_native_profile,
    profile_path,
    read_native_profile,
    require_fresh_profile,
    write_native_profile,
)
from hmcpctl.client.core import MEDIA_WEB, HMCClient, _job_request_path, _poll_job_entry
from hmcpctl.client.discovery import _children, _href, _one
from hmcpctl.client.volume_group_inventory import _check_links, _path
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.partition_profile import (
    ProfileDifference,
    ProfilePatch,
    apply_profile_patch,
    clone_profile_document,
    compare_profiles,
    one,
    profile_name,
)
from hmcpctl.errors import TLS_IDENTITY_FAILURE, HMCError, HMCTLSFingerprintError
from hmcpctl.jobs import (
    DEFAULT_POLLING,
    TERMINAL_JOB_STATUSES,
    JobOutcome,
    PollSchedule,
    build_job_request,
    canonical_job_path,
    job_identifier,
    job_outcome,
    wait_for_submitted_job,
)
from hmcpctl.operations.lpar.ownership import authorize_lpar_ownership_description
from hmcpctl.resource_identity import (
    guard_partition,
    is_uuid,
    resolve_system_uuid,
    system_name_from_uuid,
)
from hmcpctl.ssh.transport import run_hmc_command
from hmcpctl.xmlutil import (
    ATOM_NS,
    WEB_NS,
    console_version,
    leaf_text,
    localname,
    require_element_content,
)

__all__ = [
    "Execution",
    "PartitionProfileInventory",
    "PartitionProfileOutcome",
    "PartitionProfileRecord",
    "Preservation",
    "ProfileOverwrite",
    "RecoveryProfile",
    "Requested",
    "delete_partition_profile",
    "list_partition_profiles",
    "read_partition_profile",
    "save_current_partition_profile",
    "set_default_partition_profile",
    "update_partition_profile",
]

Execution = Literal["completed", "rejected", "unknown"]
Requested = Literal["verified", "mismatched", "unverified"]
Preservation = Literal["verified", "drifted", "unverified", "not-applicable"]
LIMIT = 5 * 1024 * 1024
_MAX_PROFILES = 1024


@dataclass(frozen=True, slots=True)
class ProfileOverwrite:
    """Force-save preconditions for replacing an existing profile.

    ``consented`` is the caller's explicit overwrite consent; an unconsented value
    carries preconditions so the operation rejects them after the inventory read.
    """

    expected_etag: str | None = None
    recovery_profile_selector: str | None = None
    consented: bool = True


def profile_overwrite(
    overwrite: bool, expected_etag: str | None, recovery_profile_selector: str | None
) -> ProfileOverwrite | None:
    """Fold the flat CLI/MCP overwrite flags into the operation's precondition."""
    if not isinstance(overwrite, bool):
        raise TypeError("overwrite must be boolean")
    if not overwrite and expected_etag is None and recovery_profile_selector is None:
        return None
    return ProfileOverwrite(expected_etag, recovery_profile_selector, overwrite)


@dataclass(frozen=True)
class PartitionProfileRecord:
    uuid: str
    name: str
    setting_id: str
    etag: str | None
    fields: dict[str, Any]


@dataclass(frozen=True)
class PartitionProfileInventory:
    system_uuid: str
    partition_uuid: str
    partition_type: PartitionKind
    profiles: tuple[PartitionProfileRecord, ...]


@dataclass(frozen=True)
class RecoveryProfile:
    uuid: str | None
    name: str


@dataclass(frozen=True)
class PartitionProfileOutcome:
    action: Literal["update", "save", "default", "delete"]
    system_uuid: str
    partition_uuid: str
    partition_type: PartitionKind
    profile_name: str
    profile_uuid: str | None
    execution: Execution = "unknown"
    requested_change: Requested = "unverified"
    preservation: Preservation = "unverified"
    before_etag: str | None = None
    after_etag: str | None = None
    comparison_complete: bool = False
    details_truncated: bool = False
    differences: tuple[ProfileDifference, ...] = ()
    recovery_profile: RecoveryProfile | None = None
    recovery_verified: bool = False
    job: JobOutcome | None = None
    return_code: str | None = None
    diagnostics: tuple[str, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class _Target:
    system: str
    cli: str
    uuid: str
    name: str
    kind: PartitionKind
    resource: dict[str, Any]


def _text(value: object) -> str:
    value = leaf_text(value)
    if not isinstance(value, str):
        raise TypeError("partition/profile scalar is unavailable or malformed")
    return value


def _window(value: bool) -> None:
    if value is not True:
        raise PermissionError(
            "assert exclusive_writer_window=true after coordinating partition,profile and system-profile writers"
        )


async def _target(
    hmc: HMCClient,
    system: str,
    partition: str,
    kind: PartitionKind,
    mutate: bool = False,
    override: bool = False,
) -> _Target:
    if kind not in {"LogicalPartition", "VirtualIOServer"} or not isinstance(
        override, bool
    ):
        raise ValueError("valid partition_type and boolean ownership_override required")
    system = await resolve_system_uuid(hmc, system)
    cli = await system_name_from_uuid(hmc, system)
    if cli is None:
        raise ValueError("managed system has no unique CLI name")
    feed = await (
        hmc.list_logical_partitions(system)
        if kind == "LogicalPartition"
        else hmc.list_vios(system)
    )
    if not isinstance(feed, list) or len(json.dumps(feed).encode()) > LIMIT:
        raise ValueError("partition containment feed is malformed or oversized")
    if any(
        not isinstance(entry, dict)
        or not isinstance(entry.get("UUID"), str)
        or not is_uuid(entry["UUID"])
        for entry in feed
    ):
        raise ValueError("partition containment feed has a missing or malformed UUID")
    matches = [
        e
        for e in feed
        if (
            is_uuid(partition)
            and resource_uuid_key(e["UUID"]) == resource_uuid_key(partition)
        )
        or (
            not is_uuid(partition)
            and _text(e.get("Resource", {}).get("PartitionName")) == partition
        )
    ]
    if len(matches) != 1:
        raise ValueError("partition is missing,ambiguous or outside the managed system")
    uuid = matches[0]["UUID"]
    if kind == "LogicalPartition":
        guard_partition(uuid)
    entry = await hmc.get_uom(kind, uuid)
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("UUID"), str)
        or not is_uuid(entry["UUID"])
        or resource_uuid_key(entry["UUID"]) != resource_uuid_key(uuid)
        or not isinstance(entry.get("Resource"), dict)
    ):
        raise ValueError("contained partition readback is unavailable or foreign")
    resource = deepcopy(entry["Resource"])
    name = profile_name(_text(resource.get("PartitionName")))
    listed_name = (matches[0].get("Resource") or {}).get("PartitionName")
    if listed_name is not None and _text(listed_name) != name:
        raise ValueError(
            "partition detail name differs from the authorized selection in the feed"
        )
    if mutate:
        description = _text(resource.get("Description"))
        authorize_lpar_ownership_description(
            hmc,
            cli,
            name,
            description,
            operation="lpar-mutation",
            ownership_override=override,
        )
        _partition_snapshot(resource)
    return _Target(system, cli, uuid, name, kind, resource)


def _association_key(href: str) -> str:
    # Only UUID path segments may change spelling. Preserve the original authority.
    prefix, sep, path = href.partition("/rest/api/uom/")
    return prefix + sep + _path(path)


def _partition_snapshot(resource: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {
        key: _text(resource.get(key))
        for key in (
            "PartitionName",
            "PartitionID",
            "Description",
            "DefaultProfileName",
            "LastActivatedProfile",
            "CurrentProfileSync",
        )
    }
    if any(
        not snapshot[k].strip()
        for k in (
            "PartitionName",
            "PartitionID",
            "DefaultProfileName",
            "LastActivatedProfile",
            "CurrentProfileSync",
        )
    ):
        raise ValueError("partition current/default/sync identity is unavailable")
    association = deepcopy(resource.get("AssociatedPartitionProfile"))
    if isinstance(association, dict):
        for item in (association, association.get("link")):
            if isinstance(item, dict) and isinstance(href := item.get("href"), str):
                item["href"] = _association_key(href)
    snapshot["AssociatedPartitionProfile"] = association
    return snapshot


async def _refresh(hmc: HMCClient, target: _Target, override: bool) -> _Target:
    current = await _target(
        hmc, target.system, target.uuid, target.kind, True, override
    )
    if _partition_snapshot(current.resource) != _partition_snapshot(target.resource):
        raise ValueError(
            "partition ownership/current/default/sync snapshot changed; refresh before retrying"
        )
    return current


def _check_profile_envelope(feed: list[dict[str, Any]]) -> None:
    if (
        not isinstance(feed, list)
        or len(feed) > _MAX_PROFILES
        or len(json.dumps(feed).encode()) > LIMIT
    ):
        raise ValueError("profile inventory exceeds its complete bounded envelope")


def _profile_ids(feed: list[dict[str, Any]]) -> list[str]:
    _check_profile_envelope(feed)
    ids = [e.get("UUID") for e in feed]
    if any(not isinstance(v, str) or not is_uuid(v) for v in ids) or len(
        {resource_uuid_key(v) for v in ids}
    ) != len(ids):
        raise ValueError("profile feed has missing/duplicate identities")
    return cast(list[str], ids)


def _check_fresh_profile_entry(
    hmc: HMCClient, partition: str, system: str, uuid: str, entry: Element
) -> None:
    """Verify the same identity on original readback and retained recovery XML."""
    _check_xml_links(entry)
    profile = _document_resource(entry, {f"{{{UOM_NS}}}LogicalPartitionProfile"})
    _check_profile_identity_fields(profile, uuid)
    outer = (scalar(entry, "id", ATOM_NS) or "").removeprefix("urn:uuid:")
    direct = set(entry)
    if (
        not is_uuid(outer)
        or resource_uuid_key(outer) != resource_uuid_key(uuid)
        or any(
            node not in direct
            for field in ("id", "link")
            for node in entry.iter(f"{{{ATOM_NS}}}{field}")
        )
    ):
        raise ValueError("Profile entry has conflicting identity")
    detail = _path(profile_path("LogicalPartition", partition, uuid))
    scoped = detail.replace("/uom/", f"/uom/ManagedSystem/{resource_uuid_key(system)}/")
    _check_links(entry, {detail, scoped}, hmc._rest_base_url)


def _check_profile_atom_id(profile: Element, uuid: str) -> None:
    inner = scalar(profile, "Metadata/Atom/AtomID")
    if (
        not inner
        or not is_uuid(inner)
        or resource_uuid_key(inner) != resource_uuid_key(uuid)
    ):
        raise ValueError("Profile entry has conflicting identity")


def _check_profile_identity_fields(profile: Element, uuid: str) -> None:
    scalar(profile, "ProfileName")
    if _one(profile, UOM_NS, "Metadata/Atom/AtomID") is not None:
        _check_profile_atom_id(profile, uuid)
    association = _one(profile, UOM_NS, "AssociatedPartition")
    if association is not None:
        require_element_content(association)
        for link in association:
            require_element_content(link)
            if len(link):
                raise ValueError("Nested profile association")


async def _fresh_profile_feed(
    hmc: HMCClient, target: _Target
) -> list[tuple[str, str | None]]:
    path = profile_path(target.kind, target.uuid)
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"partition_uuid": target.uuid},
        headers=hmc._uom_headers("LogicalPartitionProfile"),
    )
    rows = observed_feed(
        response, path, f"{{{UOM_NS}}}LogicalPartitionProfile", require_body=True
    )
    if len(rows) > _MAX_PROFILES:
        raise ValueError("Profile inventory exceeds its entry limit")
    ids = _profile_ids([flatten(atom, profile) for atom, profile in rows])
    names = []
    for uuid, (atom, profile) in zip(ids, rows, strict=True):
        _check_fresh_profile_entry(hmc, target.uuid, target.system, uuid, atom)
        if _one(profile, UOM_NS, "AssociatedPartition") is not None:
            _validate_parent(hmc, profile, target.kind, target.uuid, target.system)
        names.append((uuid, scalar(profile, "ProfileName")))
    return names


async def _inventory(
    hmc: HMCClient, target: _Target, *, fresh_readback: bool = False
) -> tuple[NativeProfile, ...]:
    if fresh_readback:
        names = await _fresh_profile_feed(hmc, target)
    else:
        feed = await hmc.list_child(target.kind, target.uuid, "LogicalPartitionProfile")
        names = [(ident, None) for ident in _profile_ids(feed)]
    records = []
    size = 0
    for uuid, name in names:
        validate = None
        if fresh_readback:
            validate = partial(
                _check_fresh_profile_entry, hmc, target.uuid, target.system, uuid
            )
        record = await read_native_profile(
            hmc, target.kind, target.uuid, uuid, target.system, validate_entry=validate
        )
        if not fresh_readback:
            _check_profile_atom_id(record.element, uuid)
        if name is not None and name != record.name:
            raise ValueError("Profile name differs between feed and detail")
        size += len(record.raw.encode())
        if size > hmc.config.max_response_bytes:
            raise ValueError("complete profile inventory exceeds response bound")
        records.append(record)
    if len({r.name for r in records}) != len(records):
        raise ValueError("profile names are ambiguous")
    return tuple(records)


def _choose(records: tuple[NativeProfile, ...], selector: str) -> NativeProfile:
    profile_name(selector)
    matches = [
        r
        for r in records
        if (
            resource_uuid_key(r.uuid) == resource_uuid_key(selector)
            if is_uuid(selector)
            else r.name == selector
        )
    ]
    if len(matches) != 1:
        raise ValueError(
            "profile selector is missing or ambiguous inside this partition"
        )
    return matches[0]


def _record(profile: NativeProfile) -> PartitionProfileRecord:
    return PartitionProfileRecord(
        profile.uuid, profile.name, profile.setting_id, profile.etag, profile.resource
    )


async def list_partition_profiles(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
) -> PartitionProfileInventory:
    """List complete bounded saved profiles, including contained names/opaque ETags."""
    target = await _target(hmc, system_name_or_uuid, lpar_name_or_uuid, partition_type)
    return PartitionProfileInventory(
        target.system,
        target.uuid,
        target.kind,
        tuple(_record(r) for r in await _inventory(hmc, target)),
    )


async def read_selected_native_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    profile_selector: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
) -> NativeProfile:
    """Resolve one exact profile name/UUID within its owning partition."""
    target = await _target(hmc, system_name_or_uuid, lpar_name_or_uuid, partition_type)
    return _choose(await _inventory(hmc, target), profile_selector)


async def read_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    profile_selector: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
) -> PartitionProfileRecord:
    """Resolve one exact profile name/UUID within its owning partition."""
    native = await read_selected_native_profile(
        hmc,
        lpar_name_or_uuid,
        profile_selector,
        system_name_or_uuid=system_name_or_uuid,
        partition_type=partition_type,
    )
    return _record(native)


def _outcome(action, target, profile: NativeProfile | None, name: str | None = None):
    actual_name = name if name is not None else profile.name if profile else None
    if actual_name is None:
        raise ValueError("profile outcome requires a selected name")
    return PartitionProfileOutcome(
        action,
        target.system,
        target.uuid,
        target.kind,
        actual_name,
        profile.uuid if profile else None,
        before_etag=profile.etag if profile else None,
    )


def _etag(profile: NativeProfile, expected: str | None) -> None:
    if not expected or expected != profile.etag:
        raise ValueError("expected_etag must match a fresh contained profile ETag")


def _same_identity(before: NativeProfile, after: NativeProfile) -> bool:
    return (
        resource_uuid_key(before.uuid) == resource_uuid_key(after.uuid)
        and resource_uuid_key(one(before.element, "Metadata/Atom/AtomID").text)
        == resource_uuid_key(one(after.element, "Metadata/Atom/AtomID").text)
        and before.setting_id == after.setting_id
        and all(
            one(before.element, path).text == one(after.element, path).text
            for path in (
                "Metadata/Atom/AtomCreated",
                "ProfileType",
            )
        )
    )


async def update_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    profile_selector: str,
    expected_etag: str,
    patch: ProfilePatch,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
    exclusive_writer_window: bool = False,
    ownership_override: bool = False,
) -> PartitionProfileOutcome:
    """Typed whole-profile If-Match update; applied changes and preservation stay separate."""
    _window(exclusive_writer_window)
    target = await _target(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        partition_type,
        True,
        ownership_override,
    )
    records = await _inventory(hmc, target)
    before = _choose(records, profile_selector)
    _etag(before, expected_etag)
    expected = apply_profile_patch(before.element, patch)
    new_name = one(expected, "ProfileName").text
    if any(
        resource_uuid_key(r.uuid) != resource_uuid_key(before.uuid)
        and r.name == new_name
        for r in records
    ):
        raise ValueError("profile rename collides with another contained profile")
    await _refresh(hmc, target, ownership_override)
    fresh = await read_native_profile(
        hmc, target.kind, target.uuid, before.uuid, target.system
    )
    require_fresh_profile(before, fresh)
    outcome = _outcome("update", target, before)
    try:
        status = await write_native_profile(
            hmc, target.kind, target.uuid, expected, before
        )
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except HMCError as error:
        return replace(
            outcome,
            execution="rejected" if error.status_code == 412 else "unknown",
            error=str(error)[:2048],
        )
    outcome = replace(outcome, execution="unknown" if status == 202 else "completed")
    try:
        after = await read_native_profile(
            hmc, target.kind, target.uuid, before.uuid, target.system
        )
        from hmcpctl.documents.partition_profile import requested_profile_values

        requested = _same_identity(before, after) and requested_profile_values(
            expected, patch
        ) == requested_profile_values(after.element, patch)
        comparison = compare_profiles(expected, after.element, ignore_uuid_case=True)
        return replace(
            outcome,
            profile_name=after.name,
            after_etag=after.etag,
            requested_change="verified" if requested else "mismatched",
            preservation="verified"
            if comparison.equal
            else "drifted"
            if comparison.complete
            else "unverified",
            comparison_complete=comparison.complete,
            details_truncated=comparison.details_truncated,
            differences=comparison.differences,
            diagnostics=(
                "applied with preservation drift;requested change verified but full preservation not verified;reconcile before another write",
            )
            if outcome.execution == "completed"
            and requested
            and comparison.complete
            and not comparison.equal
            else (),
        )
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except (HMCError, ValueError, TypeError) as error:
        return replace(outcome, error=str(error)[:2048])


def _job_hostname(host: str) -> str:
    # Match urlsplit's lowercase DNS names without folding an IPv6 scope ID.
    if not host.isascii() or ":" in host or "%" in host:
        return host
    return host.lower()


def _job_identity(
    hmc: HMCClient, entry: dict | None, expected: str | None = None
) -> str:
    if not isinstance(entry, dict):
        raise TypeError("profile job identity unavailable")
    ident = job_identifier(entry)
    if (
        not ident
        or len(ident) > 256
        or any(c.isspace() or c in "/?#%" for c in ident)
        or (expected and ident != expected)
    ):
        raise ValueError("profile job identity missing,malformed or changed")
    link = entry.get("link")
    if link:
        u = urlsplit(link)
        if (
            u.scheme
            and (
                u.scheme != "https"
                or u.hostname != _job_hostname(hmc.config.host)
                or (u.port or 443) != hmc.config.port
            )
            or u.username
            or u.password
            or u.query
            or u.fragment
            or canonical_job_path(u.path) != f"/rest/api/uom/jobs/{ident}"
        ):
            raise ValueError(
                "profile job polling link differs from submitted identity/HMC"
            )
    return ident


def _save_fields(node: Element, *names: str) -> dict[str, Element]:
    require_element_content(node)
    fields = {localname(child.tag): child for child in node}
    if len(fields) != len(node) or fields.keys() - {"Metadata"} != set(names):
        raise ValueError("Ambiguous profile job fields")
    metadata = fields.get("Metadata")
    if metadata is not None:
        _check_metadata(metadata)
    return fields


def _check_metadata(metadata: Element) -> None:
    require_element_content(metadata)
    if len(metadata) != 1 or localname(metadata[0].tag) != "Atom" or len(metadata[0]):
        raise ValueError("Ambiguous profile job metadata")
    require_element_content(metadata[0])


def _check_save_request_url(node: Element, partition: str) -> None:
    _href(node)
    match node.attrib["href"].split("/"):
        case ["LogicalPartition", observed, "do", "SaveCurrentConfig"]:
            if resource_uuid_key(observed) == resource_uuid_key(partition):
                return
    raise ValueError("Different fresh save request URL")


def _matches_save_xml(resource: Element, ident: str, partition: str, name: str) -> bool:
    if resource.tag != f"{{{WEB_NS}}}JobResponse":
        return False
    for node in resource.iter():
        attrs = {"kb", "kxe", "schemaVersion"}
        if localname(node.tag) == "RequestURL":
            attrs.update({"href", "rel", "title"})
        if not node.tag.startswith(f"{{{WEB_NS}}}") or node.attrib.keys() - attrs:
            return False
    optional = {"TimeStarted", "TimeCompleted", "Progress"}
    present = optional.intersection(localname(node.tag) for node in resource)
    job = _save_fields(
        resource,
        "JobID",
        "TargetUuid",
        "RequestURL",
        "Status",
        "JobRequestInstance",
        "Results",
        *present,
    )
    if "Progress" in present:
        _check_save_progress(job["Progress"])
    request = _save_fields(
        job["JobRequestInstance"], "RequestedOperation", "JobParameters"
    )
    operation = _save_fields(
        request["RequestedOperation"], "OperationName", "GroupName"
    )
    parameters = _save_fields(request["JobParameters"], "JobParameter")
    profile = _save_fields(
        parameters["JobParameter"], "ParameterName", "ParameterValue"
    )
    results = _save_fields(job["Results"], "JobParameter")
    code = _save_fields(results["JobParameter"], "ParameterName", "ParameterValue")
    fields = {
        job["JobID"]: ident,
        job["Status"]: "COMPLETED_OK",
        operation["OperationName"]: "SaveCurrentConfig",
        operation["GroupName"]: "LogicalPartition",
        profile["ParameterName"]: "PartitionProfileName",
        profile["ParameterValue"]: name,
        code["ParameterName"]: "returnCode",
        code["ParameterValue"]: "0",
    }
    _check_save_request_url(job["RequestURL"], partition)
    target = job["TargetUuid"]
    return (
        not len(target)
        and resource_uuid_key(target.text) == resource_uuid_key(partition)
        and job["RequestURL"].get("rel") == "via"
        and all(not len(job[k]) for k in present - {"Progress"})
        and all(not len(node) and node.text == value for node, value in fields.items())
    )


def _check_save_progress(node: Element) -> None:
    progress = _save_fields(node, "CompletedTasks", "LinearProgress")
    tasks = progress["CompletedTasks"]
    require_element_content(tasks)
    if len(progress["LinearProgress"]):
        raise ValueError("Ambiguous profile job progress")
    if len(tasks.findall(f"{{{WEB_NS}}}Metadata")) > 1:
        raise ValueError("Repeated profile job metadata")
    for item in tasks:
        if localname(item.tag) == "Metadata":
            _check_metadata(item)
            continue
        if localname(item.tag) != "NLSMessage":
            raise ValueError("Unexpected profile job progress")
        message = _save_fields(item, "UntranslatedMessage", "MessageKey")
        if len(message["UntranslatedMessage"]) or len(message["MessageKey"]):
            raise ValueError("Ambiguous profile job message")


def _clean_envelope(root: Element, ident: str) -> bool:
    atom = f"{{{ATOM_NS}}}"
    shape = ("id", "title", "published", "link", "link", "link", "author", "content")
    if root.attrib or [node.tag for node in root] != [atom + key for key in shape]:
        return False
    if any(node.attrib or len(node) for node in root[:3]):
        return False
    links = root[3:6]
    if any(len(link) or link.attrib.keys() != {"href", "rel"} for link in links):
        return False
    author = root[6]
    require_element_content(author)
    return (
        [link.get("rel") for link in links] == ["SELF", "SELF", "MANAGEMENT_CONSOLE"]
        and links[0].get("href") == f"nulljobs/{ident}"
        and canonical_job_path(_href(links[1])) == f"/rest/api/uom/jobs/{ident}"
        and not author.attrib
        and len(author) == 1
        and author[0].tag == atom + "name"
        and not author[0].attrib
        and not len(author[0])
        and root[7].attrib.keys() == {"type"}
    )


def _clean_prior_root(root: Element) -> bool:
    """Keep job evidence inside the single selected resource, including on submission."""
    if root.tag in _JOB_TAGS:
        return True
    atom = f"{{{ATOM_NS}}}"
    if root.tag != atom + "entry" or root.attrib:
        return False
    allowed = {
        atom + "id": set(),
        atom + "title": set(),
        atom + "published": set(),
        atom + "updated": set(),
        atom + "link": {"href", "rel"},
        atom + "author": set(),
        atom + "name": set(),
        atom + "content": {"type"},
    }
    for child in root:
        nodes = (child,) if child.tag == atom + "content" else child.iter()
        if any(
            node.tag not in allowed or node.attrib.keys() - allowed[node.tag]
            for node in nodes
        ):
            return False
    return True


@dataclass
class _FreshSave:
    ident: str
    partition: str
    name: str
    matched: bool = False
    correlated: bool = False
    consistent: bool = True
    binding: Callable[[Element | None, Element], None] | None = None

    def inspect_root(self, root: Element) -> None:
        self.matched = self.correlated = False
        self.consistent = self.consistent and _clean_prior_root(root)
        atom = f"{{{ATOM_NS}}}"
        entry = root.find(atom + "entry") if root.tag == atom + "feed" else root
        if entry is None:
            return
        content = entry.find(atom + "content")
        resource = content[0] if content is not None and len(content) == 1 else entry
        namespace = resource.tag[1:].partition("}")[0]
        if namespace not in (WEB_NS, UOM_NS):
            return
        try:
            self.correlated = (
                scalar(resource, "JobID", namespace) == self.ident
                and scalar(resource, "Status", namespace) in TERMINAL_JOB_STATUSES
                and sum(localname(n.tag) in {"Status", "JobID"} for n in root.iter())
                == 2
            )
            self.matched = (
                self.correlated
                and self.consistent
                and root.tag == atom + "entry"
                and content is not None
                and _clean_envelope(root, self.ident)
                and _matches_save_xml(resource, self.ident, self.partition, self.name)
            )
        except ValueError:
            self.matched = False

    def check_request_echo(self, resource: Element, ns: str) -> None:
        # Generic bindings allow equivalent URLs and parameter subsets. This save needs exact echoes.
        url = _job_element(resource, ns, "RequestURL")
        if url is not None:
            _check_save_request_url(url, self.partition)
        request = _job_element(resource, ns, "JobRequestInstance")
        prefix = "JobRequestInstance/" if request is not None else ""
        parameters = _job_element(resource, ns, prefix + "JobParameters")
        results = _job_element(resource, ns, "Results")
        allowed = _prior_result_parameters(results, ns)
        if parameters is not None:
            item = _save_fields(parameters, "JobParameter")["JobParameter"]
            _save_fields(item, "ParameterName", "ParameterValue")
            if (
                scalar(item, "ParameterName", ns) != "PartitionProfileName"
                or scalar(item, "ParameterValue", ns) != self.name
            ):
                raise ValueError("Different fresh save profile name")
            allowed.add(item)
        fields = {child for parameter in allowed for child in parameter}
        if any(
            (localname(node.tag) == "JobParameter" and node not in allowed)
            or (
                localname(node.tag) in {"ParameterName", "ParameterValue"}
                and node not in fields
            )
            for node in resource.iter()
        ):
            raise ValueError("Misplaced fresh save job parameter")

    def observe_prior(
        self, hmc: HMCClient, entry: Element | None, resource: Element
    ) -> None:
        if self.binding is None:
            return
        ns = resource.tag[1:].partition("}")[0]
        try:
            envelope = resource if entry is None else entry
            direct = set(entry) if entry is not None else set()
            self.check_links(hmc, entry)
            self.binding(entry, resource)
            self.check_request_echo(resource, ns)
            if (
                _submission_field(resource, ns, "JobID") != self.ident
                or _submission_field(resource, ns, "Status")
                not in (None, "NOT_STARTED", "RUNNING", "COMPLETED_OK")
                or any(
                    localname(node.tag) in {"ErrorData", "errorData"}
                    or any(
                        localname(key) in {"ErrorData", "errorData"}
                        for key in node.attrib
                    )
                    or (localname(node.tag) == "link" and node not in direct)
                    for node in envelope.iter()
                )
            ):
                self.consistent = False
        except (TypeError, ValueError):
            self.consistent = False

    def check_links(self, hmc: HMCClient, entry: Element | None) -> None:
        if entry is None:
            return
        for link in _children(entry, ATOM_NS, "link"):
            if link.get("rel", "SELF").casefold() == "self":
                _href(link)
                href = link.get("href")
                if href != f"nulljobs/{self.ident}":
                    _job_identity(
                        hmc, {"Resource": {"JobID": self.ident}, "link": href}
                    )

    async def read(self, hmc: HMCClient) -> dict[str, Any] | None:
        self.matched = self.correlated = False
        path = _job_request_path(self.ident, None)
        response = await hmc._request(
            "GET", path, headers=hmc._web_headers({"Accept": MEDIA_WEB})
        )
        document = observed_document(
            response, path, _JOB_TAGS, inspect_root=self.inspect_root
        )
        if document is None:
            return None
        entry, resource = document
        if self.correlated:
            self.check_links(hmc, entry)
        else:
            self.observe_prior(hmc, entry, resource)
        return flatten(entry, resource)


def _prior_result_parameters(results: Element | None, ns: str) -> set[Element]:
    if results is None:
        return set()
    items = _children(results, ns, "JobParameter")
    metadata = _children(results, ns, "Metadata")
    if len(metadata) > 1 or len(results) != len(metadata) + len(items):
        raise ValueError("Fresh save acknowledgement has unexpected results")
    if metadata:
        _check_metadata(metadata[0])
    values = {}
    for item in items:
        _save_fields(item, "ParameterName", "ParameterValue")
        name = scalar(item, "ParameterName", ns)
        if not name or name in values:
            raise ValueError("Ambiguous fresh save result name")
        values[name] = scalar(item, "ParameterValue", ns)
    if values and (
        values.get("returnCode") != "0"
        or values.get("detailedStatus")
        or values.keys()
        not in ({"returnCode"}, {"returnCode", "result", "detailedStatus"})
    ):
        raise ValueError("Fresh save acknowledgement has inconsistent results")
    return set(items)


def _result_values(entry: dict | None) -> dict[str, str]:
    if not isinstance(entry, dict):
        raise TypeError("profile job results unavailable")
    resource = entry.get("Resource")
    if not isinstance(resource, dict) or not isinstance(resource.get("Results"), dict):
        raise TypeError("profile job result structure is unavailable")
    parameters = resource["Results"].get("JobParameter")
    parameters = [parameters] if isinstance(parameters, dict) else parameters
    if not isinstance(parameters, list) or len(json.dumps(parameters).encode()) > LIMIT:
        raise ValueError("profile job result parameters malformed/oversized")
    values = {}
    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise TypeError("profile job parameter is malformed")
        name = _text(parameter.get("ParameterName"))
        if not name or name in values:
            raise ValueError("profile job result parameter duplicated/missing")
        value = parameter.get("ParameterValue")
        values[name] = "" if value is None else _text(value)
    if not all(k in values for k in ("returnCode", "result", "detailedStatus")):
        raise ValueError("profile job lacks CLI returnCode/result/detailedStatus")
    return values


def _safe_job(ident: str, status: str | None) -> JobOutcome:
    safe = job_outcome(ident, {"Resource": {"JobID": ident, "Status": status}})
    return replace(safe, job=None)


def _tls_aborted_outcome(outcome: PartitionProfileOutcome) -> PartitionProfileOutcome:
    return replace(
        outcome,
        diagnostics=(*outcome.diagnostics, TLS_IDENTITY_FAILURE),
        error="TLS certificate identity verification failed; profile work stopped. "
        "Reconcile known profile and job state before retrying.",
    )


def _profile_request(
    kind: str, uuid: str, operation: str, parameters: dict[str, str]
) -> tuple[str, str]:
    if operation not in {"ChangeDefaultProfileName", "SaveCurrentConfig"}:
        raise ValueError("unsupported partition-profile job operation")
    return f"/rest/api/uom/{kind}/{uuid}/do/{operation}", build_job_request(
        operation, kind, parameters
    )


async def _profile_job(
    hmc: HMCClient,
    target: _Target,
    operation: str,
    parameters: dict[str, str],
    outcome: PartitionProfileOutcome,
    polling: PollSchedule,
) -> PartitionProfileOutcome:
    path, document = _profile_request(target.kind, target.uuid, operation, parameters)
    observed = None
    try:
        fresh = None
        if (
            operation == "SaveCurrentConfig"
            and target.kind == "LogicalPartition"
            and parameters == {"PartitionProfileName": outcome.profile_name}
        ):
            response = await hmc._submit_job_response(path, document)
            roots: list[Element] = []
            acknowledgement = created_document(
                response, _JOB_TAGS, inspect_root=roots.append
            )
            if acknowledgement is None:
                raise ValueError("Missing profile job acknowledgement")
            atom, resource = acknowledgement
            submitted = flatten(atom, resource)
            ident = _job_identity(hmc, submitted)
            fresh = _FreshSave(
                ident,
                target.uuid,
                outcome.profile_name,
                consistent=_clean_prior_root(roots[0]),
                binding=job_binding(
                    hmc,
                    response.request.url,
                    parameters=parameters,
                    system=target.system,
                ),
            )
            fresh.observe_prior(hmc, atom, resource)
        else:
            submitted = await hmc.submit_job(path, document)
            ident = _job_identity(hmc, submitted)
        observed = _safe_job(ident, job_outcome(ident, submitted).status)
        if fresh:
            terminal = await _poll_job_entry(
                partial(fresh.read, hmc), polling.timeout_seconds, polling.poll_interval
            )
        else:
            terminal = await wait_for_submitted_job(hmc, submitted, polling)
        _job_identity(hmc, terminal, ident)
        normalized = replace(job_outcome(ident, terminal), job=None)
        terminal_resource = cast(dict[str, Any], terminal)["Resource"]
        if (
            normalized.status in TERMINAL_JOB_STATUSES
            and isinstance(terminal_resource, dict)
            and terminal_resource.get("JobID") == ident
            and (fresh is None or fresh.correlated)
        ):
            observed = _safe_job(ident, normalized.status)
        if fresh and fresh.matched:
            return replace(outcome, job=observed, return_code="0")
        values = _result_values(terminal)
        diagnostics = tuple(
            values[k][:2048] for k in ("result", "detailedStatus") if values[k]
        )
        success = (
            normalized.status == "COMPLETED_OK"
            and values["returnCode"] == "0"
            and not values["detailedStatus"]
            and not any(
                values.get(k) or terminal_resource.get(k)
                for k in ("ErrorData", "errorData")
            )
        )
        return replace(
            outcome,
            execution="completed" if success else "unknown",
            job=normalized,
            return_code=values["returnCode"],
            diagnostics=diagnostics,
            error=None
            if success
            else "profile job did not establish definite CLI success; reconcile before retrying",
        )
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(replace(outcome, job=observed))
    except (HMCError, ValueError, TypeError, KeyError, TimeoutError) as error:
        return replace(outcome, job=observed, error=str(error)[:2048])


async def _job_version(hmc: HMCClient) -> None:
    _require_job_version(await hmc.get_console_info())


def _require_job_version(console: dict[str, Any] | None) -> None:
    version = (
        console_version(console.get("Resource", {}))
        if isinstance(console, dict)
        else None
    )
    if version is None or version < (10, 3, 1060):
        raise ValueError("partition profile jobs require proven HMC 10.3.1060 or later")


async def set_default_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    profile_selector: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
    exclusive_writer_window: bool = False,
    ownership_override: bool = False,
    polling_factory: Callable[[], PollSchedule] | None = None,
) -> PartitionProfileOutcome:
    """Select one contained default profile with strict native job/readback facts."""
    _window(exclusive_writer_window)
    polling = polling_factory() if polling_factory else DEFAULT_POLLING
    await _job_version(hmc)
    target = await _target(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        partition_type,
        True,
        ownership_override,
    )
    before = _choose(await _inventory(hmc, target), profile_selector)
    await _refresh(hmc, target, ownership_override)
    require_fresh_profile(
        before,
        await read_native_profile(
            hmc, target.kind, target.uuid, before.uuid, target.system
        ),
    )
    outcome = await _profile_job(
        hmc,
        target,
        "ChangeDefaultProfileName",
        {"DefaultProfileName": before.name},
        _outcome("default", target, before),
        polling,
    )
    if outcome.execution != "completed":
        return outcome
    try:
        after = await _target(hmc, target.system, target.uuid, target.kind)
        record = await read_native_profile(
            hmc, target.kind, target.uuid, before.uuid, target.system
        )
        comparison = compare_profiles(
            before.element, record.element, ignore_uuid_case=True
        )
        return replace(
            outcome,
            requested_change="verified"
            if _text(after.resource.get("DefaultProfileName")) == before.name
            else "mismatched",
            preservation="verified"
            if comparison.equal
            else "drifted"
            if comparison.complete
            else "unverified",
            comparison_complete=comparison.complete,
            details_truncated=comparison.details_truncated,
            differences=comparison.differences,
            after_etag=record.etag,
        )
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except (HMCError, ValueError, TypeError) as error:
        return replace(outcome, error=str(error)[:2048])


async def _unchanged_original(
    hmc: HMCClient, target: _Target, before: NativeProfile, override: bool
) -> None:
    await _refresh(hmc, target, override)
    require_fresh_profile(
        before,
        await read_native_profile(
            hmc, target.kind, target.uuid, before.uuid, target.system
        ),
    )


async def _recovery(
    hmc: HMCClient,
    target: _Target,
    before: NativeProfile,
    records: tuple[NativeProfile, ...],
    selector: str | None,
    outcome: PartitionProfileOutcome,
    override: bool,
) -> PartitionProfileOutcome:
    if selector is not None:
        recovery = _choose(records, selector)
        if resource_uuid_key(recovery.uuid) == resource_uuid_key(before.uuid):
            raise ValueError("recovery profile cannot be the overwrite destination")
        outcome = replace(
            outcome, recovery_profile=RecoveryProfile(recovery.uuid, recovery.name)
        )
        name = recovery.name
        document = None
    else:
        # 24 characters: the HMC refuses profile names past 31 (HSCL059F, #1868).
        name = "hmcprec-" + secrets.token_hex(8)
        if any(r.name == name for r in records):
            raise ValueError("recovery name collided; nothing was written")
        document = clone_profile_document(before.element, name)
        await _unchanged_original(hmc, target, before, override)
        outcome = replace(outcome, recovery_profile=RecoveryProfile(None, name))
    try:
        if document is not None:
            status = await write_native_profile(hmc, target.kind, target.uuid, document)
            recovery = _choose(await _inventory(hmc, target), name)
            outcome = replace(
                outcome, recovery_profile=RecoveryProfile(recovery.uuid, name)
            )
            if status == 202:
                return replace(
                    outcome,
                    error="recovery copy accepted asynchronously; overwrite not submitted; retain and reconcile before force-save",
                )
        comparison = compare_profiles(
            before.element, recovery.element, recovery=True, ignore_uuid_case=True
        )
        if recovery.name != name or not comparison.equal or not comparison.complete:
            return replace(
                outcome,
                error="recovery copy differs; overwrite not submitted;retain copy for reconciliation",
                differences=comparison.differences,
                comparison_complete=comparison.complete,
                details_truncated=comparison.details_truncated,
            )
        await _unchanged_original(hmc, target, before, override)
        fresh_copy = await read_native_profile(
            hmc, target.kind, target.uuid, recovery.uuid, target.system
        )
        require_fresh_profile(recovery, fresh_copy)
        return replace(
            outcome,
            recovery_verified=True,
            preservation="verified",
            comparison_complete=True,
        )
    except asyncio.CancelledError as error:
        error.add_note(
            "Do not retry blindly; recovery profile may be retained: " + name
        )
        raise
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except (HMCError, ValueError, TypeError) as error:
        return replace(
            outcome,
            error="recovery step failed; overwrite not submitted; reconcile recovery profile "
            + name
            + " if present: "
            + str(error)[:1800],
        )


def _saved_profile(
    outcome: PartitionProfileOutcome,
    before: NativeProfile | None,
    after: NativeProfile,
    previous: set[str],
) -> PartitionProfileOutcome:
    if before is None and (
        after.name != outcome.profile_name or resource_uuid_key(after.uuid) in previous
    ):
        raise ValueError(
            "Save readback did not establish the requested profile identity"
        )
    if before and not _same_identity(before, after):
        return replace(
            outcome,
            error="overwrite destination identity changed; retain verified recovery",
        )
    return replace(
        outcome,
        execution="completed",
        profile_uuid=after.uuid,
        after_etag=after.etag,
        requested_change="verified",
        preservation="verified" if outcome.recovery_verified else "not-applicable",
    )


async def save_current_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    name: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
    overwrite: ProfileOverwrite | None = None,
    exclusive_writer_window: bool = False,
    ownership_override: bool = False,
    polling_factory: Callable[[], PollSchedule] | None = None,
) -> PartitionProfileOutcome:
    """Save current configuration; force-save only after a retained on-HMC copy verifies."""
    _window(exclusive_writer_window)
    profile_name(name)
    if overwrite is not None and not isinstance(overwrite, ProfileOverwrite):
        raise TypeError("overwrite must be a ProfileOverwrite or None")
    polling = polling_factory() if polling_factory else DEFAULT_POLLING
    await _job_version(hmc)
    target = await _target(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        partition_type,
        True,
        ownership_override,
    )
    records = await _inventory(hmc, target)
    before = next((r for r in records if r.name == name), None)
    if before is not None:
        if overwrite is None or not overwrite.consented:
            raise ValueError(
                "existing profile requires explicit overwrite=true and expected_etag"
            )
        _etag(before, overwrite.expected_etag)
        if one(before.element, "ProfileType").text != "REG_LPAR_PROFILE_TYPE":
            raise ValueError(
                "full-system or unknown profile type cannot be force-saved"
            )
    elif overwrite is not None and (
        overwrite.expected_etag is not None
        or overwrite.recovery_profile_selector is not None
    ):
        raise ValueError("overwrite preconditions cannot target a nonexistent profile")
    outcome = _outcome("save", target, before, name)
    previous: set[str] = set()
    try:
        if before is not None:
            outcome = await _recovery(
                hmc,
                target,
                before,
                records,
                overwrite.recovery_profile_selector if overwrite else None,
                outcome,
                ownership_override,
            )
            if not outcome.recovery_verified:
                return outcome
            await _unchanged_original(hmc, target, before, ownership_override)
        else:
            await _refresh(hmc, target, ownership_override)
            current = await _inventory(hmc, target)
            previous = {resource_uuid_key(r.uuid) for r in (*records, *current)}
            if any(r.name == name for r in current):
                raise ValueError(
                    "new profile name appeared before save; overwrite not submitted"
                )
        parameters = {"PartitionProfileName": name}
        if before is not None:
            parameters["force"] = "true"
        outcome = await _profile_job(
            hmc,
            target,
            "SaveCurrentConfig",
            parameters,
            outcome,
            polling,
        )
        if outcome.error is not None or outcome.return_code != "0":
            return outcome
        readback = await _inventory(
            hmc, target, fresh_readback=outcome.execution != "completed"
        )
        after = _choose(readback, name)
        return _saved_profile(outcome, before, after, previous)
    except asyncio.CancelledError as error:
        if outcome.recovery_profile:
            error.add_note(
                "Do not retry blindly; recovery profile retained: "
                + outcome.recovery_profile.name
            )
        raise
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except (HMCError, ValueError, TypeError) as error:
        return replace(outcome, error=str(error)[:2048])


async def _empty_system_profiles(hmc: HMCClient, target: _Target) -> None:
    raw = await run_hmc_command(
        hmc.config,
        f"lssyscfg -r sysprof -m {shlex.quote(target.cli)} -F name:lpar_ids:profile_names --header",
        include_stderr=True,
    )
    if (
        not isinstance(raw, str)
        or len(raw.encode()) > LIMIT
        or raw.strip() != "No results were found."
    ):
        raise ValueError(
            "delete requires the canonical empty unfiltered system-profile inventory; retain profile for operator-managed membership reconciliation"
        )


def _delete_eligible(
    hmc: HMCClient,
    target: _Target,
    profile: NativeProfile,
    records: tuple[NativeProfile, ...],
) -> None:
    resource = target.resource
    if (
        len(records) <= 1
        or profile.name
        in {
            _text(resource.get("DefaultProfileName")),
            _text(resource.get("LastActivatedProfile")),
        }
        or _text(resource.get("CurrentProfileSync")) not in {"Disabled", "Suspended"}
    ):
        raise ValueError(
            "profile is current,default,last or synchronized; deletion refused"
        )
    if one(profile.element, "ProfileType").text != "REG_LPAR_PROFILE_TYPE":
        raise ValueError("full-system/unknown profile type is retained")
    association = resource.get("AssociatedPartitionProfile")
    if association is not None:
        if not isinstance(association, dict):
            raise ValueError("associated active profile link is malformed")
        href = association.get("href")
        if "link" in association:
            links = association["link"]
            nested = links.get("href") if isinstance(links, dict) else None
            if not isinstance(nested, str) or (
                href is not None
                and (
                    not isinstance(href, str)
                    or _association_key(href) != _association_key(nested)
                )
            ):
                raise ValueError("associated active profile link is ambiguous")
            href = nested
        if (
            not isinstance(href, str)
            or not href.isprintable()
            or any(c.isspace() for c in href)
        ):
            raise ValueError("associated active profile identity unavailable")
        u = urlsplit(href)
        parent, _, active = u.path.rpartition("/")
        detail = profile_path(target.kind, target.uuid)
        scoped = detail.replace("/uom/", f"/uom/ManagedSystem/{target.system}/")
        if (
            u.scheme != "https"
            or u.hostname != hmc.config.host
            or (443 if u.port is None else u.port) != hmc.config.port
            or u.username is not None
            or u.password is not None
            or "?" in href
            or "#" in href
            or _path(parent) not in {_path(detail), _path(scoped)}
            or not is_uuid(active)
        ):
            raise ValueError("associated active profile link is foreign or malformed")
        if resource_uuid_key(active) == resource_uuid_key(profile.uuid):
            raise ValueError("associated active profile is protected from deletion")


async def delete_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    profile_selector: str,
    expected_etag: str,
    *,
    system_name_or_uuid: str,
    partition_type: PartitionKind = "LogicalPartition",
    exclusive_writer_window: bool = False,
    ownership_override: bool = False,
) -> PartitionProfileOutcome:
    """Delete only an unprotected contained profile with empty system-profile membership."""
    _window(exclusive_writer_window)
    target = await _target(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        partition_type,
        True,
        ownership_override,
    )
    records = await _inventory(hmc, target)
    before = _choose(records, profile_selector)
    _etag(before, expected_etag)
    _delete_eligible(hmc, target, before, records)
    await _empty_system_profiles(hmc, target)
    await _refresh(hmc, target, ownership_override)
    fresh = await _inventory(hmc, target)
    originals = {resource_uuid_key(r.uuid): r for r in records}
    refreshed = {resource_uuid_key(r.uuid): r for r in fresh}
    if originals.keys() != refreshed.keys():
        raise ValueError("profile namespace changed before delete")
    for key, original in originals.items():
        require_fresh_profile(original, refreshed[key])
    selected = resource_uuid_key(before.uuid)
    _delete_eligible(hmc, target, refreshed[selected], fresh)
    await _empty_system_profiles(hmc, target)
    outcome = _outcome("delete", target, before)
    try:
        status = await delete_native_profile(hmc, target.kind, target.uuid, before.uuid)
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except HMCError as error:
        return replace(outcome, error=str(error)[:2048])
    outcome = replace(
        outcome,
        execution="unknown" if status == 202 else "completed",
        error="delete accepted asynchronously;absence readback is provisional"
        if status == 202
        else None,
    )
    try:
        after = await _inventory(hmc, target)
        remaining = {resource_uuid_key(r.uuid): r for r in after}
        if remaining.keys() != originals.keys() - {selected}:
            return replace(
                outcome,
                requested_change="mismatched",
                error="delete readback differs; reconcile before retrying",
            )
        for key, record in remaining.items():
            require_fresh_profile(originals[key], record)
        return replace(
            outcome,
            requested_change="verified",
            preservation="verified",
            comparison_complete=True,
        )
    except HMCTLSFingerprintError:
        return _tls_aborted_outcome(outcome)
    except (HMCError, ValueError, TypeError) as error:
        return replace(outcome, error=str(error)[:2048])
