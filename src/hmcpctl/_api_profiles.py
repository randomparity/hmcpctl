"""Save a fresh profile once and check its execution and resource evidence separately."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
from typing import Literal
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl import _api_inventory as inventory
from hmcpctl import _api_jobs
from hmcpctl._api_inventory import PartitionProfileIdentity
from hmcpctl._api_lifecycle import mutation_target
from hmcpctl._api_profile_evidence import compare
from hmcpctl._api_submission import (
    _identity,
    _job_path_key,
    acknowledgement,
    checked_job_href,
)
from hmcpctl._api_xml import flatten, observed_feed, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import _children, _href, _one
from hmcpctl.client.volume_group_inventory import _reference
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.partition_profile import profile_name
from hmcpctl.errors import TLS_IDENTITY_FAILURE, HMCError, HMCTLSFingerprintError
from hmcpctl.jobs import FAILED_JOB_STATUSES
from hmcpctl.operations import jobs
from hmcpctl.operations.lpar.ownership import MutationTarget, authorize_lpar_mutation
from hmcpctl.operations.lpar.profiles import core
from hmcpctl.xmlutil import ATOM_NS, localname

_ERROR_FIELDS = {"ErrorData", "errorData"}
_ENVELOPE_TAGS = {
    f"{{{ATOM_NS}}}{name}"
    for name in (
        "feed",
        "entry",
        "id",
        "title",
        "published",
        "updated",
        "link",
        "author",
        "name",
        "generator",
        "content",
    )
} | {f"{{{UOM_NS}}}etag"}
_ENVELOPE_ATTRIBUTES = {"href", "rel", "type"}


@dataclass(frozen=True)
class JobHandle:
    job_id: str
    job_href: str | None


@dataclass(frozen=True)
class ProfileSaveResult:
    system_uuid: str
    lpar_uuid: str
    profile_name: str
    profile: PartitionProfileIdentity | None
    job: JobHandle | None
    execution: Literal["submitted", "completed", "rejected", "unknown"]
    verification: Literal["verified", "mismatched", "unavailable", "not_checked"]
    checked_fields: tuple[str, ...]
    mismatched_fields: tuple[str, ...]
    unavailable_fields: tuple[str, ...]
    return_code: str | None = None
    diagnostics: tuple[str, ...] = ()


def _validate_handle(hmc: HMCClient, handle: JobHandle) -> None:
    if (
        not isinstance(handle, JobHandle)
        or not isinstance(handle.job_id, str)
        or not isinstance(handle.job_href, (str, type(None)))
    ):
        raise TypeError("Pass the JobHandle retained from this profile submission.")
    identifier = jobs._require_job_id(handle.job_id)
    if identifier != handle.job_id or len(identifier) > 256 or "%" in identifier:
        raise ValueError("Invalid profile JobID.")
    if handle.job_href is not None:
        if checked_job_href(hmc, handle.job_href) != identifier:
            raise ValueError("JobID and href differ. Check the original submission.")
        core._job_identity(
            hmc, {"Resource": {"JobID": identifier}, "link": handle.job_href}
        )
    _api_jobs._check_handle(hmc, identifier, handle.job_href)


def _check_binding(
    hmc: HMCClient,
    expected: ProfileSaveResult,
    entry: Element | None,
    resource: Element,
) -> None:
    ns = resource.tag[1:].split("}", 1)[0]
    ident, link = _identity(hmc, entry, scalar(resource, "JobID", ns))
    _validate_handle(hmc, JobHandle(ident, link))
    if expected.job and ident != expected.job.job_id:
        raise ValueError("The response identifies a different job.")
    _check_identity_fields(resource, ns, expected)
    url = _one(resource, ns, "RequestURL")
    if url is not None:
        href = url.get("href", "")
        path = _href(url)
        if href.startswith(("/", "https://")):
            path = _reference(href, hmc._rest_base_url, "")
        target = f"LogicalPartition/{expected.lpar_uuid}/do/SaveCurrentConfig"
        if _job_path_key(path.removeprefix("/rest/api/uom/")) != _job_path_key(target):
            raise ValueError("Different profile job URL")
    request = _one(resource, ns, "JobRequestInstance")
    _check_parameters(
        request if request is not None else resource, ns, expected.profile_name
    )
    _check_job_structure(resource, ns, request)
    if expected.job is not None:
        # Submission checks status only after it has retained the bound handle.
        _placed(resource, ns, "Status", resource)


def _check_identity_fields(
    resource: Element, ns: str, expected: ProfileSaveResult
) -> None:
    fields = {
        "TargetUuid": expected.lpar_uuid,
        "TargetUUID": expected.lpar_uuid,
        "PartitionUUID": expected.lpar_uuid,
        "ManagedSystemUUID": expected.system_uuid,
        "SystemUUID": expected.system_uuid,
    }
    for field, wanted in fields.items():
        _placed(resource, ns, field, resource)
        if _one(resource, ns, field) is not None and resource_uuid_key(
            scalar(resource, field, ns)
        ) != resource_uuid_key(wanted):
            raise ValueError("Different profile job target")


def _placed(
    root: Element, ns: str, field: str, *owners: Element | None
) -> set[Element]:
    actual = {node for node in root.iter() if localname(node.tag) == field}
    wanted = {
        child
        for owner in owners
        if owner is not None
        for child in _children(owner, ns, field)
    }
    if actual != wanted:
        raise ValueError("Misplaced profile job field")
    return actual


def _check_job_structure(resource: Element, ns: str, request: Element | None) -> None:
    for field in ("RequestURL", "JobID", "JobRequestInstance", "Results"):
        _placed(resource, ns, field, resource)
    echo = request if request is not None else resource
    for field in ("JobParameters", "RequestedOperation"):
        _placed(resource, ns, field, echo)
    operation = _one(echo, ns, "RequestedOperation")
    for field in ("OperationName", "GroupName"):
        _placed(resource, ns, field, operation)
    results = _one(resource, ns, "Results")
    parameters = _placed(
        resource, ns, "JobParameter", _one(echo, ns, "JobParameters"), results
    )
    for field in ("ParameterName", "ParameterValue"):
        _placed(resource, ns, field, *parameters)
    if results is not None:
        for item in _children(results, ns, "JobParameter"):
            value = _one(item, ns, "ParameterValue")
            if value is None:
                raise ValueError("Missing CLI result value")
            if not (scalar(item, "ParameterValue", ns) or "").strip():
                # Flattening a metadata-only leaf would discard its empty text.
                value.attrib.pop("ksv", None)


def _check_parameters(request: Element, ns: str, name: str) -> None:
    for field, expected in (
        ("OperationName", "SaveCurrentConfig"),
        ("GroupName", "LogicalPartition"),
    ):
        observed = scalar(request, "RequestedOperation/" + field, ns)
        if (
            _one(request, ns, "RequestedOperation/" + field) is not None
            and observed != expected
        ):
            raise ValueError("Different profile job operation")
    params = _one(request, ns, "JobParameters")
    if params is None:
        return
    items = _children(params, ns, "JobParameter")
    if (
        len(items) != 1
        or scalar(items[0], "ParameterName", ns) != "PartitionProfileName"
        or scalar(items[0], "ParameterValue", ns) != name
    ):
        raise ValueError("Different profile job parameters")


async def _version(hmc: HMCClient) -> None:
    path = "/rest/api/uom/ManagementConsole"
    response = await hmc._request(
        "GET", path, headers=hmc._uom_headers("ManagementConsole")
    )
    [(entry, node)] = observed_feed(response, path, f"{{{UOM_NS}}}ManagementConsole")
    for field in ("Version", "Release", "ServicePackName"):
        if not scalar(node, "VersionInfo/" + field):
            raise ValueError("Missing HMC version for SaveCurrentConfig")
    core._require_job_version(flatten(entry, node))


async def _authorize(hmc: HMCClient, lpar: str, system: str) -> MutationTarget:
    if not system.strip():
        raise ValueError("Supply the managed system containing this partition.")
    target = await mutation_target(hmc, lpar, system, False)
    await authorize_lpar_mutation(hmc, target.system, target.name)
    return target


async def _fresh(hmc: HMCClient, target: MutationTarget, name: str) -> None:
    if name in await inventory._contained_profiles(
        hmc, target.uuid, target.system_uuid, require_body=True
    ):
        raise ValueError(f"Profile {name!r} exists. Choose a fresh profile name.")


def _target_key(target: MutationTarget) -> MutationTarget:
    return replace(
        target,
        system_uuid=resource_uuid_key(target.system_uuid),
        uuid=resource_uuid_key(target.uuid),
    )


async def _submit(
    hmc: HMCClient, target: MutationTarget, result: ProfileSaveResult
) -> ProfileSaveResult:
    await _fresh(hmc, target, result.profile_name)
    refreshed = await _authorize(hmc, target.uuid, target.system_uuid)
    if _target_key(refreshed) != _target_key(target):
        raise ValueError("Partition identity changed. Reconcile before saving.")
    await _fresh(hmc, target, result.profile_name)
    path, document = core._profile_request(
        "LogicalPartition",
        target.uuid,
        "SaveCurrentConfig",
        {"PartitionProfileName": result.profile_name},
    )
    try:
        response = await hmc._submit_job_response(path, document)
        receipt = acknowledgement(
            hmc, response, check=partial(_check_binding, hmc, result)
        )
    except HMCTLSFingerprintError:
        return replace(result, diagnostics=(TLS_IDENTITY_FAILURE,))
    except (HMCError, TimeoutError):
        return replace(
            result,
            diagnostics=(
                "Save outcome unknown. Reconcile the profile before proceeding.",
            ),
        )
    job = receipt.job
    assert job
    handle = JobHandle(job.job_id, job.job_href)
    if receipt.unverified_status:
        return replace(
            result,
            job=handle,
            diagnostics=("Save status unverified. Reconcile the original job.",),
        )
    return replace(result, execution="submitted", job=handle)


def _contradicted(root: Element) -> bool:
    """Find an error in the job, or anything but feed metadata around it."""
    job: set[Element] = set()
    for node in root.iter():
        if node.tag in core._JOB_TAGS and node not in job:
            job.update(node.iter())
    return any(
        _ERROR_FIELDS.intersection(map(localname, (node.tag, *node.attrib)))
        if node in job
        else node.tag not in _ENVELOPE_TAGS or node.attrib.keys() - _ENVELOPE_ATTRIBUTES
        for node in root.iter()
    )


async def _execution(hmc: HMCClient, result: ProfileSaveResult) -> ProfileSaveResult:
    handle = result.job
    if handle is None:
        return result
    fresh = core._FreshSave(handle.job_id, result.lpar_uuid, result.profile_name)
    contradicted = False

    def inspect_root(root: Element) -> None:
        nonlocal contradicted
        contradicted = _contradicted(root)
        fresh.inspect_root(root)

    read = partial(
        _api_jobs._job_entry,
        hmc,
        check=partial(_check_binding, hmc, result),
        inspect_root=inspect_root,
    )
    job = await jobs._observe_job(
        read, handle.job_id, handle.job_href, partial(_api_jobs._job_observation, hmc)
    )
    if not job.found or not job.job or job.job_id != handle.job_id:
        return result
    if job.status in ("NOT_STARTED", "RUNNING"):
        return replace(
            result,
            execution="submitted",
            verification="not_checked",
            unavailable_fields=(),
        )
    if fresh.matched:
        return replace(result, return_code="0", unavailable_fields=("profile",))
    try:
        values = core._result_values(job.job)
    except (ValueError, TypeError):
        return result
    code = values["returnCode"]
    result = replace(result, return_code=code[:128])
    if (
        job.status in FAILED_JOB_STATUSES
        and code.isascii()
        and code.isdecimal()
        and code.strip("0")
    ):
        return replace(result, execution="rejected")
    if (
        job.status != "COMPLETED_OK"
        or code != "0"
        or values["result"]
        or values["detailedStatus"]
        or any(values.get(key) for key in _ERROR_FIELDS)
        or contradicted
    ):
        return result
    return replace(result, execution="completed", unavailable_fields=("profile",))


async def _verify(
    hmc: HMCClient, target: MutationTarget, result: ProfileSaveResult
) -> ProfileSaveResult:
    result = replace(result, verification="unavailable", unavailable_fields=("job",))
    try:
        result = await _execution(hmc, result)
        if result.execution in ("submitted", "rejected"):
            return result
        records = await inventory._contained_profiles(
            hmc, target.uuid, target.system_uuid
        )
        if result.profile_name not in records:
            return result
        uuid, node = records[result.profile_name]
        identity = PartitionProfileIdentity(uuid, result.profile_name, target.uuid)
        result = replace(result, profile=identity)
        if result.unavailable_fields != ("profile",):
            return result
        result = replace(
            result, execution="completed", unavailable_fields=("configuration",)
        )
        proof = await compare(hmc, target, node)
        return replace(
            result,
            checked_fields=tuple(proof.checked),
            mismatched_fields=tuple(proof.mismatch),
            unavailable_fields=tuple(proof.missing),
            verification="mismatched"
            if proof.mismatch
            else "unavailable"
            if proof.missing or not proof.checked
            else "verified",
        )
    except HMCTLSFingerprintError:
        return replace(result, execution="unknown", diagnostics=(TLS_IDENTITY_FAILURE,))
    except (HMCError, ValueError, TimeoutError):
        return replace(
            result,
            diagnostics=(
                "Incomplete profile evidence. Reconcile the original job and profile.",
            ),
        )


async def save_current_partition_profile(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    name: str,
    *,
    system_name_or_uuid: str,
    exclusive_writer_window: bool = False,
    phase: Literal["submit", "verify"] = "submit",
    job: JobHandle | None = None,
) -> ProfileSaveResult:
    """Submit one fresh save or verify persisted intent through bounded reads."""
    core._window(exclusive_writer_window)
    if phase not in ("submit", "verify") or phase == "submit" and job is not None:
        raise ValueError("Choose submit without a job or verify with the original job.")
    if not all(
        isinstance(value, str)
        for value in (lpar_name_or_uuid, system_name_or_uuid, name)
    ):
        raise TypeError("Provide string partition, system and profile selectors.")
    profile_name(name)
    if name.strip() != name:
        raise ValueError("Use an exact profile name without surrounding whitespace.")
    if job is not None:
        _validate_handle(hmc, job)
    await _version(hmc)
    target = await _authorize(hmc, lpar_name_or_uuid, system_name_or_uuid)
    result = ProfileSaveResult(
        target.system_uuid,
        target.uuid,
        name,
        None,
        job,
        "unknown",
        "not_checked",
        (),
        (),
        (),
    )
    return (
        await _submit(hmc, target, result)
        if phase == "submit"
        else await _verify(hmc, target, result)
    )
