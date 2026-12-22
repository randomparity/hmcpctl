"""Admission and independent readbacks for a partition pool assignment."""

from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405 - the client supplies defused XML
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.lpar import (
    LparResources,
    sharing_observation,
    validate_sharing_update,
)
from hmcpctl.documents.lpar_processors import bounded_processor_number
from hmcpctl.documents.partition_profile import one
from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCValidationError
from hmcpctl.operations.lpar.profiles.core import read_selected_native_profile
from hmcpctl.operations.systems.processor_pool_update import (
    assignment_limit,
    capacity_evidence,
)
from hmcpctl.operations.systems.processor_pools import (
    SharedProcessorPool,
    read_selected_pool,
)

_PROCESSORS = "PartitionProcessorConfiguration"
_CONFIG = f"{_PROCESSORS}/SharedProcessorConfiguration"
_CURRENT = f"{_PROCESSORS}/CurrentSharedProcessorConfiguration"
_CONFIG_ID = f"{_CONFIG}/SharedProcessorPoolID"
_CURRENT_ID = f"{_CURRENT}/CurrentSharedProcessorPoolID"
_UNITS = f"{_CURRENT}/CurrentProcessingUnits"
_DESIRED = f"{_CONFIG}/DesiredProcessingUnits"


class InsufficientPoolCapacityError(HMCValidationError):
    """The observed capacity of one configured target cannot admit this partition."""


@dataclass(frozen=True)
class PoolSource:
    pool_id: int
    units: Decimal
    desired: Decimal


def pool_source(document: ET.Element, uuid: str) -> PoolSource:
    observed = sharing_observation(
        document, (_CONFIG_ID, _CURRENT_ID, _UNITS, _DESIRED)
    )
    if resource_uuid_key(observed["uuid"]) != resource_uuid_key(uuid):
        raise ValueError("Pool assignment read a different partition identity")
    fields = observed["requested"]
    configured = int(bounded_processor_number(fields[_CONFIG_ID], whole=True))
    current = int(bounded_processor_number(fields[_CURRENT_ID], whole=True))
    if configured != current:
        raise ValueError("Configured and current shared processor pool IDs disagree")
    return PoolSource(
        current,
        Decimal(bounded_processor_number(fields[_UNITS])),
        Decimal(bounded_processor_number(fields[_DESIRED])),
    )


@dataclass(frozen=True)
class PoolAssignment:
    system: str
    target: SharedProcessorPool
    source: PoolSource

    def check_source(self, document: ET.Element, uuid: str) -> None:
        if pool_source(document, uuid) != self.source:
            raise ValueError(
                "Partition pool or entitlement changed after admission; reread the partition"
            )


async def prepare_pool_assignment(
    hmc: HMCClient, system: str | None, uuid: str, resources: LparResources
) -> PoolAssignment:
    selector = resources.shared_processor_pool
    if selector is None or not system:
        raise ValueError(
            "Supply system_name_or_uuid and a target shared processor pool"
        )
    system, target, slots = await read_selected_pool(hmc, system, selector)
    if not target.configured:
        raise ValueError(
            "Target shared processor pool is unconfigured; select a configured pool"
        )
    doc, _ = await hmc.read_logical_partition_document(uuid)
    validate_sharing_update(doc, resources)
    source = pool_source(doc, uuid)
    if not any(slot.pool_id == source.pool_id and slot.configured for slot in slots):
        raise ValueError("The partition's source pool is missing or unconfigured")
    same = source.pool_id == target.pool_id
    evidence = await capacity_evidence(
        hmc,
        system,
        target.pool_id,
        target.assigned_partition_uuids,
        selected_partition=uuid,
    )
    limit = await assignment_limit(hmc, system, target)
    if evidence.selected_entitlement != (source.units if same else None):
        raise ValueError(
            "Pool membership or entitlement differs between the partition and capacity inventory"
        )
    others = evidence.entitlement - (evidence.selected_entitlement or Decimal(0))
    desired = (
        source.desired
        if resources.desired_procs is None
        else Decimal(bounded_processor_number(resources.desired_procs))
    )
    if limit - others < max(source.units, desired):
        raise InsufficientPoolCapacityError(
            "Target pool has insufficient capacity for the partition entitlement"
        )
    return PoolAssignment(system, target, source)


def _match(value: object, required: int) -> str:
    try:
        pool_id = bounded_processor_number(value, whole=True)
    except ValueError:
        return "unavailable"
    return "matched" if pool_id == required else "mismatched"


async def assignment_readback(
    hmc: HMCClient, assignment: PoolAssignment, uuid: str, document: ET.Element | None
) -> dict[str, Any]:
    """Verify each observation separately across the pool, partition and saved profile."""
    target = assignment.target
    fields = (
        sharing_observation(
            document, (_CONFIG_ID, _CURRENT_ID, "LastActivatedProfile")
        )["requested"]
        if document is not None
        else {}
    )
    profile_name = fields.get("LastActivatedProfile")
    saved = membership = "unavailable"
    try:
        system, actual, _ = await read_selected_pool(
            hmc, assignment.system, target.pool_id
        )
        if (resource_uuid_key(system), resource_uuid_key(actual.uuid)) != (
            resource_uuid_key(assignment.system),
            resource_uuid_key(target.uuid),
        ):
            membership = "mismatched"
        elif actual.assigned_partition_uuids is not None:
            members = {
                resource_uuid_key(member) for member in actual.assigned_partition_uuids
            }
            membership = (
                "matched" if resource_uuid_key(uuid) in members else "mismatched"
            )
    except HMCTLSFingerprintError:
        raise
    except (HMCError, ValueError, LookupError):
        membership = "unavailable"
    if isinstance(profile_name, str) and profile_name:
        try:
            profile = await read_selected_native_profile(
                hmc, uuid, profile_name, system_name_or_uuid=assignment.system
            )
            value = one(
                profile.element,
                "ProcessorAttributes/SharedProcessorConfiguration/SharedProcessorPoolID",
            )
            saved = _match(value.text if len(value) == 0 else None, target.pool_id)
        except HMCTLSFingerprintError:
            raise
        except (HMCError, ValueError, TypeError, LookupError):
            saved = "unavailable"
    return {
        "target_pool_id": target.pool_id,
        "configured": _match(fields.get(_CONFIG_ID), target.pool_id),
        "current": _match(fields.get(_CURRENT_ID), target.pool_id),
        "membership": membership,
        "saved_profile": saved,
        "running": "unavailable",
    }
