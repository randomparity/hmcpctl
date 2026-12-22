"""Independent, bounded evidence for one sharing configuration submission."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # nosec B405 - client supplies defused XML
from decimal import Decimal, InvalidOperation
from functools import partial
from typing import Any, Literal, TypedDict, cast

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_contracts import PartitionDocumentParser
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.lpar import (
    LparResources,
    has_sharing_change,
    partition_updates,
    sharing_observation,
    validate_resource_inputs,
    validate_sharing_update,
)
from hmcpctl.errors import (
    MAX_ERROR_BODY_BYTES,
    HMCError,
    HMCTLSFingerprintError,
    LparUpdateError,
)
from hmcpctl.operations.lpar.processor_pool import PoolAssignment, assignment_readback
from hmcpctl.operations.lpar.profiles.sync import (
    ChangeLocation,
    change_location_of,
    resource_with_change_location,
)
from hmcpctl.xmlutil import element_to_dict

_PPC = "PartitionProcessorConfiguration"
_EXACT_PATHS = {f"{_PPC}/SharingMode", f"{_PPC}/HasDedicatedProcessors"}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")


class _OptionalSharingEvidence(TypedDict, total=False):
    pool_assignment: dict[str, object]


class _PartitionResourceWithLocation(TypedDict):
    UUID: str
    Resource: dict[str, Any]
    change_location: dict[str, object]


class SharingChangeResult(_PartitionResourceWithLocation, _OptionalSharingEvidence):
    completion_scope: Literal["current-configuration"]
    outcome: str
    workflow_completed: bool
    submission_status: str
    configuration_verification: str
    runtime_verification: str
    before: dict[str, object]
    after: dict[str, object] | None
    expected: dict[str, Any]
    submission_error: str | None
    read_error: str | None
    warnings: list[str]


async def prevalidate_sharing_change(
    hmc: HMCClient, uuid: str, resources: LparResources
) -> None:
    """Exercise the common mapper and actual XML editor before earlier writes."""
    validate_resource_inputs(resources)

    def updates(lpar: ET.Element) -> dict[str, str]:
        mapping = partition_updates(lpar, resources=resources)
        if has_sharing_change(resources):
            _observation(lpar, uuid, tuple(mapping))
        return mapping

    await hmc.validate_logical_partition_update(
        uuid, updates, "the partition resources"
    )


def _observation(lpar: ET.Element, uuid: str, paths: tuple[str, ...]) -> dict[str, Any]:
    observed = sharing_observation(lpar, paths)
    if resource_uuid_key(observed["uuid"]) != resource_uuid_key(uuid):
        raise ValueError(
            "Independent LogicalPartition UUID does not match selected UUID"
        )
    return observed


def _number(value: str | None) -> Decimal | None:
    if value is None or not _NUMBER.fullmatch(value):
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _equivalent(path: str, actual: str | None, expected: str | None) -> bool:
    if path in _EXACT_PATHS:
        return actual == expected
    left, right = _number(actual), _number(expected)
    return left is not None and right is not None and left == right


def _branch_checks(
    branch: dict[str, Any] | None, dedicated: bool, mode: str, weight: int | None
) -> list[bool | None]:
    if branch is None:
        return [None]
    checks: list[bool | None] = [
        branch["dedicated"] == dedicated,
        branch["mode"] == mode,
    ]
    if not dedicated and mode == "uncapped":
        checks.append(
            branch["weight"] == weight
            if branch["weight_status"] == "valid" and weight is not None
            else None
        )
    return checks


def _verification(checks: list[bool | None]) -> str:
    if False in checks:
        return "mismatched"
    return "unavailable" if None in checks else "matched"


def _verify(
    after: dict[str, Any], expected: dict[str, Any], dedicated: bool
) -> tuple[str, str]:
    checks: list[bool | None] = []
    for path, target in expected["configured"].items():
        actual = after["requested"][path]
        if actual is None or (path not in _EXACT_PATHS and _number(actual) is None):
            checks.append(None)
        else:
            checks.append(_equivalent(path, actual, target))
    configured = after["configured"]
    weight = expected["weight"]
    if (
        weight is None
        and configured is not None
        and configured["weight_status"] == "valid"
    ):
        weight = configured["weight"]
    mode = expected["effective_mode"]
    for branch in (configured, after["current"]):
        checks.extend(_branch_checks(branch, dedicated, mode, weight))
    return _verification(checks), _verification(
        _branch_checks(after["runtime"], dedicated, mode, weight)
    )


def _configuration_comparison(before: dict[str, Any], after: dict[str, Any]) -> str:
    checks: list[bool | None] = []
    for path, value in after["requested"].items():
        # Raw context or weight text cannot establish change without a valid branch.
        if path in _EXACT_PATHS or path == (
            f"{_PPC}/SharedProcessorConfiguration/UncappedWeight"
        ):
            continue
        previous = before["requested"][path]
        checks.append(
            _equivalent(path, value, previous)
            if _number(value) is not None and _number(previous) is not None
            else None
        )
    for name in ("configured", "current"):
        previous, observed = before[name], after[name]
        if previous is None:
            checks.append(None)
        else:
            checks.extend(
                _branch_checks(
                    observed,
                    previous["dedicated"],
                    previous["mode"],
                    previous["weight"],
                )
            )
    return _verification(checks)


def _bounded(value: Any, warnings: list[str]) -> Any:
    """Render diagnostic copies only after all comparisons use full evidence."""
    if isinstance(value, str):
        encoded = value.encode("utf-8")
        if len(encoded) <= MAX_ERROR_BODY_BYTES:
            return value
        warning = "Sharing diagnostic strings were truncated to the byte limit."
        if warning not in warnings:
            warnings.append(warning)
        marker = "...[truncated]"
        return (
            encoded[: MAX_ERROR_BODY_BYTES - len(marker)].decode(
                "utf-8", errors="ignore"
            )
            + marker
        )
    if isinstance(value, dict):
        return {key: _bounded(item, warnings) for key, item in value.items()}
    return value


def _location_and_warnings(
    entry: dict[str, Any],
    pool_evidence: dict[str, Any] | None,
    configuration: str,
    resources: LparResources,
) -> tuple[ChangeLocation, list[str]]:
    location = change_location_of(entry)
    warnings: list[str] = []
    if pool_evidence is not None:
        saved = pool_evidence["saved_profile"]
        only_pool = resources == LparResources(
            shared_processor_pool=resources.shared_processor_pool
        )
        if configuration == "matched" and saved == "mismatched":
            location = ChangeLocation(
                location.current_profile_sync,
                "current-configuration",
                location.profile_name,
            )
            warnings.append(
                "The saved profile was read independently and has a different processor pool."
            )
        elif configuration == "matched" and saved == "matched" and only_pool:
            location = ChangeLocation(
                location.current_profile_sync,
                "current-configuration-and-profile",
                location.profile_name,
            )
        else:
            location = ChangeLocation(
                location.current_profile_sync, "unknown", location.profile_name
            )
            warnings.append(
                "Persistence of all requested changes was not independently verified."
            )
    elif location.lives_in != "current-configuration-and-profile":
        warnings.append(location.summary())
    return location, warnings


async def apply_sharing_change(
    hmc: HMCClient,
    uuid: str,
    resources: LparResources,
    subject: str,
    *,
    pool: PoolAssignment | None = None,
    parse: PartitionDocumentParser | None = None,
) -> SharingChangeResult:
    """Submit once and verify configured and current state independently of its echo.

    The caller owns containment, ownership and any workflow preflight. Ordinary
    pre-submit refusals propagate. Only typed post-attempt errors become outcomes.
    """
    validate_resource_inputs(resources)
    before: dict[str, Any] = {}
    expected: dict[str, Any] = {}
    dedicated = False
    paths: tuple[str, ...] = ()

    def updates(lpar: ET.Element) -> dict[str, str]:
        nonlocal before, expected, dedicated, paths
        if pool is not None:
            pool.check_source(lpar, uuid)
        dedicated, mode = validate_sharing_update(lpar, resources)
        mapping = partition_updates(lpar, resources=resources)
        paths = tuple(mapping)
        before = _observation(lpar, uuid, paths)
        expected = {
            "configured": mapping,
            "effective_mode": mode,
            "weight": resources.uncapped_weight,
        }
        return mapping

    read = hmc.read_logical_partition_document
    update = hmc.update_logical_partition
    if parse is not None:
        read = partial(read, _parse=parse)
        update = partial(update, _parse=parse)
    submission, submission_error = "acknowledged", None
    try:
        if (
            pool is not None
            and pool.source.pool_id == pool.target.pool_id
            and resources == LparResources(shared_processor_pool=pool.target.pool_id)
        ):
            document, _ = await read(uuid)
            updates(document)
            submission = "not-needed"
        else:
            await update(uuid, updates, subject)
    except LparUpdateError as exc:
        submission, submission_error = exc.submission, str(exc)
    document = None
    after, read_error = None, None
    resource: dict[str, Any] = {}
    configuration, runtime = "unavailable", "unavailable"
    try:
        document, _ = await read(uuid)
        after = _observation(document, uuid, paths)
        configuration, runtime = _verify(after, expected, dedicated)
        projection = element_to_dict(document)
        if not isinstance(projection, dict):
            raise HMCError("Independent partition read has no configuration")
        resource = projection
    except HMCTLSFingerprintError:
        raise
    except (HMCError, ValueError) as exc:
        read_error = str(exc)
    pool_evidence = None
    if pool is not None:
        pool_evidence = await assignment_readback(
            hmc, pool, uuid, document if after is not None else None
        )
        checks = (
            configuration,
            *(pool_evidence[key] for key in ("configured", "current", "membership")),
        )
        configuration = (
            "mismatched"
            if "mismatched" in checks
            else "unavailable"
            if "unavailable" in checks
            else "matched"
        )
        requested_sharing = any(
            value is not None
            for value in (
                resources.sharing_mode,
                resources.uncapped,
                resources.uncapped_weight,
            )
        )
        if not requested_sharing or runtime != "mismatched":
            runtime = pool_evidence["running"]
    comparison = (
        _configuration_comparison(before, after) if after is not None else "unavailable"
    )
    outcome = "unverified"
    if configuration == "matched":
        outcome = "applied"
    elif comparison == "mismatched":
        outcome = "partial"
    elif comparison == "matched" and submission == "rejected":
        outcome = "rejected"
    entry = {"UUID": uuid, "Resource": resource}
    location, warnings = _location_and_warnings(
        entry, pool_evidence, configuration, resources
    )
    if after is None:
        warnings.append(
            "Independent partition read or identity unavailable; current Resource is unavailable."
        )
    if outcome == "applied" and submission not in ("acknowledged", "not-needed"):
        warnings.append(
            "Matching configuration after an uncertain or rejected submission does not establish causality."
        )
    if runtime != "matched":
        warnings.append(
            "Runtime verification is "
            + runtime
            + "; no guest execution proof is established."
        )
    if outcome != "applied":
        warnings.append(
            "Sharing configuration completion is not verified; later workflow steps must be skipped."
        )
    result: SharingChangeResult = {
        **cast(
            _PartitionResourceWithLocation,
            resource_with_change_location(entry, location),
        ),
        "completion_scope": "current-configuration",
        "outcome": outcome,
        "workflow_completed": configuration == "matched",
        "submission_status": submission,
        "configuration_verification": configuration,
        "runtime_verification": runtime,
        "before": _bounded(before, warnings),
        "after": _bounded(after, warnings),
        "expected": expected,
        "submission_error": _bounded(submission_error, warnings),
        "read_error": _bounded(read_error, warnings),
        "warnings": warnings,
    }
    if pool_evidence is not None:
        result["pool_assignment"] = pool_evidence
    result["warnings"] = [_bounded(warning, warnings) for warning in warnings]
    return result
