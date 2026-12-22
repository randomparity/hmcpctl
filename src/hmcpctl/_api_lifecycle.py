"""Owned lifecycle edits using the caller's client and observed UUIDs."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

import httpx

from hmcpctl import _api_inventory as inventory
from hmcpctl._api_inventory import LparDescription, PartitionProfileIdentity
from hmcpctl._api_xml import created_document
from hmcpctl.client.core import HMCClient
from hmcpctl.client.mapping_inventory import _optional
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.lpar import LparResources
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.operations.lpar import core, dlpar, ownership
from hmcpctl.operations.lpar.assignments import LparPcieAssignments
from hmcpctl.operations.lpar.creation.core import CreationEvidence, LparCreation
from hmcpctl.operations.lpar.creation.workflow import _create_lpar
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation, change_location_of
from hmcpctl.operations.lpar.workflow_contract import WorkflowStep

VerificationStatus = Literal["matched", "mismatched", "unavailable"]


@dataclass(frozen=True)
class ProcessorPoolObservation:
    target_pool_id: int
    configured: VerificationStatus
    current: VerificationStatus
    membership: VerificationStatus
    saved_profile: VerificationStatus
    running: VerificationStatus


@dataclass(frozen=True)
class ProcessorSharingObservation:
    completion_scope: Literal["current-configuration"]
    outcome: Literal["applied", "partial", "rejected", "unverified"]
    workflow_completed: bool
    submission_status: Literal["acknowledged", "rejected", "unknown", "not-needed"]
    configuration_verification: VerificationStatus
    runtime_verification: VerificationStatus
    before: Mapping[str, object]
    after: Mapping[str, object] | None
    expected: Mapping[str, object]
    submission_error: str | None
    read_error: str | None
    warnings: tuple[str, ...]
    pool_assignment: ProcessorPoolObservation | None = None


@dataclass(frozen=True)
class ResourceChange:
    resource: Mapping[str, object] | None
    change_location: ChangeLocation
    warnings: tuple[str, ...]
    sharing: ProcessorSharingObservation | None = None


@dataclass(frozen=True)
class LparPcieWorkflowResult:
    resource_created: bool
    workflow_completed: bool
    lpar: Mapping[str, object] | None
    ownership_stamped: bool | None
    steps: tuple[WorkflowStep, ...]
    warnings: tuple[str, ...]
    lpar_uuid: str | None = None
    default_profile: PartitionProfileIdentity | None = None
    profile_source: Literal["ok", "unavailable", "not_applicable"] = "not_applicable"


@dataclass(frozen=True)
class DeletedLpar:
    lpar_uuid: str


async def mutation_target(
    hmc: HMCClient,
    partition: str,
    system: str | None,
    override: bool,
    *,
    require_system: bool = False,
    resolved_system_uuid: str | None = None,
) -> ownership.MutationTarget:
    """Bind SSH authorization and mutation to the same contained identity."""
    ownership.check_override(override)
    if require_system and (not isinstance(system, str) or not system.strip()):
        raise ValueError("Supply system_name_or_uuid for this partition mutation.")
    parent = await inventory._scope(hmc, resolved_system_uuid or system)
    expected_system_name = inventory._requested_system_name(system)
    requested_name = None
    if not parent:
        uuid, requested_name = await inventory._selection(hmc, partition, None)
        if requested_name is None:
            # Selection alone cannot prove that a bare UUID exists (ADR 0094).
            direct = await inventory._detail(hmc, (uuid, None), None)
            if not direct or not direct[0].name:
                raise HMCError(
                    f"Unconfirmed partition {uuid}. Refresh inventory before discovery."
                )
        parent, expected_system_name = await ownership._discover_owning_system(
            hmc, uuid, partition, raise_on_session_expiry=True
        )
        partition = uuid
    selected = await inventory._selection(hmc, partition, parent, ssh=True)
    if requested_name is not None and selected[1] != requested_name:
        raise HMCError(
            f"Partition {partition} no longer matches {requested_name!r}. Refresh inventory."
        )
    detail = await inventory._detail(hmc, selected, parent)
    if not detail or not selected[1]:
        raise HMCError("No verified partition identity. Refresh scoped inventory.")
    number = _optional(detail[1], "PartitionID")

    def parse_document(response: httpx.Response, path: str) -> Element:
        observed = inventory._partition_detail(hmc, selected, parent, response, path)
        if observed is None or _optional(observed[1], "PartitionID") != number:
            raise HMCError(
                "Advanced partition identity differs. Refresh scoped inventory."
            )
        return observed[1]

    return ownership.MutationTarget(
        parent,
        selected[0],
        await inventory._system_name(hmc, parent, expected_name=expected_system_name),
        selected[1],
        number,
        detail[0].state,
        change_location_of(dict(detail[0].raw)),
        parse_document,
    )


async def _creation_lookup(
    hmc: HMCClient, system: str, name: str
) -> dict[str, Any] | None:
    """Creation names are literal, even when they look like a UUID."""
    rows = await inventory._partitions(
        hmc, system, "LogicalPartition", require_body=True
    )
    if any(not row.name for row, _ in rows):
        raise HMCError("Incomplete partition names. Refresh inventory before creation.")
    matches = [row for row, _ in rows if row.name == name]
    if not matches:
        return None
    if len(matches) != 1 or not matches[0].uuid:
        raise HMCError(
            f"Cannot identify a unique partition named {name!r}. Reconcile inventory."
        )
    entry = dict(matches[0].raw)
    entry["Resource"] = {**inventory._resource(entry), "PartitionName": name}
    return entry


async def _submit(
    hmc: HMCClient, system: str, document: str, name: str
) -> dict[str, Any] | None:
    path = f"/rest/api/uom/ManagedSystem/{system}/LogicalPartition"
    response = await hmc._write_uom_response(
        "PUT",
        path,
        document,
        "LogicalPartition",
        False,
        {"system_uuid": system},
        (200, 201, 202, 204),
    )
    if response.status_code == 202:
        raise HMCOperationError(
            f"Asynchronous partition creation. Reconcile {name!r} on system {system}."
        )
    try:
        observed = created_document(response, "{" + UOM_NS + "}LogicalPartition")
        if observed is None:
            return None
        element, resource = observed
        inventory._check_partition_resource(resource)
        entry = inventory._inventory_entry(element, resource, "PartitionUUID")
        entry["UUID"] = inventory._partition_uuid(entry, resource)
        row = inventory._partition(hmc, entry, system)
        if element is not None:
            inventory._checked_links(
                element, row, "LogicalPartition", str(response.request.url)
            )
        if not row.uuid or row.name != name:
            return None
        entry["Resource"]["PartitionName"] = row.name
        return entry
    except (ValueError, HMCError):
        return None


async def create_lpar(
    hmc: HMCClient,
    system_name_or_uuid: str,
    creation: LparCreation,
    assignments: LparPcieAssignments,
) -> LparPcieWorkflowResult:
    """Allocate once, retaining original REST identity independently of follow-ups."""
    evidence = CreationEvidence(_submit, _creation_lookup)
    system = await inventory._system_uuid(hmc, system_name_or_uuid)
    result = await _create_lpar(hmc, system, creation, assignments, evidence=evidence)
    warnings = result.warnings
    profile = None
    if not evidence.uuid:
        warnings = (
            *warnings,
            "Original creation UUID unavailable. Reconcile inventory and ownership before proceeding.",
        )
    elif not evidence.tls_aborted:
        try:
            row = await inventory.get_lpar(
                hmc, evidence.uuid, system_name_or_uuid=system
            )
            if row and row.name == creation.name:
                profile = row.default_profile
        except (ValueError, HMCError):
            warnings = (
                *warnings,
                "Could not read the original partition's default profile.",
            )
    return LparPcieWorkflowResult(
        result.resource_created,
        result.workflow_completed,
        result.lpar,
        result.ownership_stamped,
        result.steps,
        warnings,
        evidence.uuid,
        profile,
        "ok" if profile else "unavailable",
    )


async def set_lpar_ownership_description(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    description: str,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
) -> LparDescription:
    """Write a full handover or preserve the current owner and caller prefix."""
    target = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        require_system=True,
    )
    written, _ = await ownership._write_ownership_description(
        hmc,
        target,
        description,
        system_name_or_uuid=target.system_uuid,
        ownership_override=ownership_override,
    )
    return LparDescription(written)


async def delete_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
) -> DeletedLpar:
    """Return a deletion acknowledgement. Verify absence with an unscoped UUID read."""
    target = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        require_system=True,
    )
    return DeletedLpar(
        await core.delete_lpar(
            hmc,
            target,
            system_name_or_uuid=target.system_uuid,
            ownership_override=ownership_override,
        )
    )


def _change(result: dict[str, Any] | None) -> ResourceChange:
    assert result is not None
    sharing = None
    warnings = tuple(result.get("warnings", ()))
    if "completion_scope" in result:
        pool = result.get("pool_assignment")
        sharing = ProcessorSharingObservation(
            result["completion_scope"],
            result["outcome"],
            result["workflow_completed"],
            result["submission_status"],
            result["configuration_verification"],
            result["runtime_verification"],
            result["before"],
            result["after"],
            result["expected"],
            result["submission_error"],
            result["read_error"],
            warnings,
            ProcessorPoolObservation(**pool) if pool else None,
        )
    return ResourceChange(
        result.get("Resource"),
        ChangeLocation(**result["change_location"]),
        warnings,
        sharing,
    )


async def set_lpar_processors(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    resources: LparResources,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> ResourceChange:
    """Keep configuration, runtime and saved-profile evidence distinct."""
    dlpar._require_fields(resources, dlpar._PROCESSOR_FIELDS, "processor")
    target = await mutation_target(
        hmc, lpar_name_or_uuid, system_name_or_uuid, ownership_override
    )
    return _change(
        await dlpar.set_lpar_processors(
            hmc,
            target,
            resources,
            system_name_or_uuid=target.system_uuid,
            ownership_override=ownership_override,
        )
    )


async def set_lpar_memory(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    resources: LparResources,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> ResourceChange:
    """Change memory under the observed ETag and report profile-sync context."""
    dlpar._require_fields(resources, dlpar._MEMORY_FIELDS, "memory")
    target = await mutation_target(
        hmc, lpar_name_or_uuid, system_name_or_uuid, ownership_override
    )
    return _change(
        await dlpar.set_lpar_memory(
            hmc,
            target,
            resources,
            system_name_or_uuid=target.system_uuid,
            ownership_override=ownership_override,
        )
    )
