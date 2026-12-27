"""``hmc_provision_lpar``'s operation body and effect classifiers (ADR 0313).

Each HMC write is a journaled effect, so a repeat never writes twice and an
interrupted write is classified by a live read before anything else is written.
A leg's step error keeps its exception text, bounded to 512 characters.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

from pydantic import TypeAdapter

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_factory import open_client
from hmcpctl.client.client_storage import mapping_lpar_uuid
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.lpar import LparResources, validate_partition_type
from hmcpctl.documents.partition_profile import ProfilePatch
from hmcpctl.errors import TLS_IDENTITY_FAILURE, HMCError, HMCTLSFingerprintError
from hmcpctl.jobs import JobOutcome, job_identifier
from hmcpctl.operations.affinity.ssh import set_minimum_affinity_policy
from hmcpctl.operations.inventory.composite import optional_int
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import (
    BodyResult,
    Classification,
    EffectNotApplied,
    OperationContext,
    OperationFailed,
)
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.lpar.activation import ACTIVATED_STATES
from hmcpctl.operations.lpar.assignments import (
    LparPcieAssignments,
    apply_validated_lpar_pcie_assignments,
    assignment_step_names,
)
from hmcpctl.operations.lpar.boot_order import read_lpar_boot_order, set_lpar_boot_order
from hmcpctl.operations.lpar.creation.core import (
    CreateAttempt,
    CreationEvidence,
    LparCreation,
    _create_and_stamp_lpar,
    _creation_followup,
)
from hmcpctl.operations.lpar.decommission.core import (
    checked_partition_resource,
    checked_storage_detail,
    inventory_sources,
    workflow_partitions,
)
from hmcpctl.operations.lpar.ownership import (
    MutationTarget,
    authorize_lpar_mutation,
    lpar_ownership_entry,
    parse_lpar_ownership_caller_token,
    stamp_created_lpar_ownership,
)
from hmcpctl.operations.lpar.profiles import write as profile_write
from hmcpctl.operations.lpar.profiles.core import (
    save_current_partition_profile,
    set_default_partition_profile,
)
from hmcpctl.operations.lpar.profiles.persist import profile_failure_summary
from hmcpctl.operations.lpar.provisioning.boot import (
    row_identity,
    wait_for_boot,
)
from hmcpctl.operations.lpar.provisioning.build import run_build_entry
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionRequest,
    ProvisionResult,
    ProvisionStorage,
    _add_network,
    _create_disk,
    _map_storage,
    _power_on,
    _preflight_provision_request,
    _read_change_location,
    _run_affinity_stage,
    _skip_steps,
    mac_colon_form,
    require_install_url,
    validate_provision_assignments,
    validate_provision_install,
    validate_provision_storage,
)
from hmcpctl.operations.lpar.provisioning.media import (
    UNVERIFIED,
    MediaBinding,
    MediaMismatch,
    bind_built,
    bind_prepared,
    client_slot,
    device_path,
    media_name_for,
    parse_result,
    repository_group,
    target_request,
)
from hmcpctl.operations.lpar.workflow_contract import (
    DISK_LEDGER,
    MEDIA_LEDGER,
    PARTITION_LEDGER,
    WorkflowStep,
)
from hmcpctl.operations.storage.iso_upload import upload_iso
from hmcpctl.operations.storage.optical import mount_optical_media
from hmcpctl.operations.storage.resources import virtual_disk_names
from hmcpctl.operations.virtualization.pcie import (
    PcieAssignmentUnavailableError,
    SriovLogicalPortCapabilityError,
)
from hmcpctl.resource_identity import is_uuid, resolve_system_uuid
from hmcpctl.ssh.affinity import MinimumAffinityPolicy
from hmcpctl.ssh.lpar import apply_lpar_profile_via_cli
from hmcpctl.ssh.refcodes import list_lpar_refcodes
from hmcpctl.ssh.selectors import resolve_ssh_names
from hmcpctl.ssh.transport import HMCCLIError
from hmcpctl.xmlutil import leaf_text, localname

ClientFactory = Callable[[str, str], AbstractAsyncContextManager[HMCClient]]
# Persisted contract (ADR 0313 Decision 3): never change while an operation can be open.
EFFECT_KINDS: Mapping[str, str] = {
    "create": "lpar.create",
    "stamp": "lpar.ownership_stamp",
    "affinity_policy": "lpar.minimum_affinity_policy",
    "network": "lpar.client_network_adapter",
    "disk": "vios.virtual_disk",
    "storage": "vios.storage_map",
    "assignments": "lpar.pcie_assignments",
    "profile": profile_write.KIND,
    # ADR 0318: the dedicated slots, written into the saved profile.
    "dedicated": "lpar.pcie_assignments",
    "default_profile": "lpar.default_profile",
    "power_on": "lpar.power_on",
    # ADR 0331: a run that does not power on applies its saved profile instead.
    "apply_saved": "lpar.profile_apply",
    # Installer media (ADR 0319); the build is built media's (ADR 0324).
    "build": "media.iso_build",
    "upload": "vios.optical_media_upload",
    "mount": "vios.optical_mapping",
    "boot_order": "lpar.boot_order",
    # The installer boot (ADR 0326); its power-on is the `power_on` effect above.
    "refcode_baseline": "lpar.refcode_baseline",
}
# The step each effect reports under in ProvisionResult.steps.
STEP_NAMES: Mapping[str, str] = {
    "create": "create",
    "stamp": "stamp",
    "affinity_policy": "minimum_affinity_policy",
    "network": "network",
    "disk": "create_disk",
    "storage": "storage",
    "assignments": "assignments",
    "profile": "save_profile",
    "dedicated": "dedicated",
    "default_profile": "default_profile",
    "power_on": "power_on",
    "apply_saved": "apply_saved_profile",
    "build": "build_media",
    "upload": "upload_media",
    "mount": "mount_media",
    "boot_order": "set_boot_order",
    "refcode_baseline": "refcode_baseline",
}
_RESULT = TypeAdapter(ProvisionResult)
_REQUEST = TypeAdapter(ProvisionRequest)


def json_value(value: Any) -> Any:
    """*value* as the JSON an operation's recorded arguments hold."""
    data = TypeAdapter(type(value)).dump_python(value, mode="json")
    if isinstance(value, LparResources) and value.shared_processor_pool is None:
        del data["shared_processor_pool"]
    return data


# A new operation's recorded arguments start from these (the tool's defaults).
DEFAULT_ARGUMENTS: Mapping[str, Any] = {
    "resources": json_value(
        LparResources(
            min_memory=256,
            desired_memory=4096,
            max_memory=8192,
            desired_vcpus=1,
            max_vcpus=2,
        )
    ),
    "partition_type": "AIX/Linux",
    "power_on": True,
}
# Legs whose result is reported as their per-assignment steps.
_ASSIGNMENT_KEYS = ("assignments", "dedicated")
_MEDIA_STEPS = ("bind_media", "upload_media", "mount_media")
_BOOT_STEPS = ("revalidate_boot", "refcode_baseline", "power_on", "wait_boot_started")
_REST0269_MOUNT = (
    "the HMC refused the installer media mapping because the partition has no applied "
    "current configuration (REST0269). A refused mapping create can leave a VIOS virtual "
    "SCSI server adapter with no target device; compare `lshwres -r virtualio --rsubtype "
    "scsi -m <managed-system> --level lpar --filter lpar_names=<vios-name> -F "
    "slot_num,remote_lpar_name,remote_slot_num` with the VIOS mappings, then decommission"
)
_LEG_ERRORS = (HMCError, HMCCLIError, ValueError, LookupError, EffectNotApplied)
_TLS_PROVISION_ABORTED = (
    "TLS certificate identity verification failed; provisioning stopped. Inspect "
    "known partition, profile and job state before retrying."
)
_LOOK_FIRST = (
    "the partition may still appear. Look for it on the HMC before provisioning again "
    "or resuming"
)
_CONFIRM_ABSENT = (
    "the outcome of the create is unknown and no partition of this name is listed; it may "
    "still appear. On the HMC, check that the managed system has no partition of this name "
    "and that no create is still running. Then resume with confirm_partition_absent=true "
    "(CLI: --confirm-partition-absent), or abandon"
)
_BUILD_INTERRUPTED = (
    "the build entry's run was interrupted and its result is unrecorded; hmcpctl "
    "does not run it twice: abandon, decommission the partition, remove any ISO it "
    "published, then provision again"
)


def request_from_arguments(
    arguments: Mapping[str, Any],
) -> tuple[str, ProvisionRequest]:
    """The system selector and validated request in an operation's JSON arguments."""
    fields = {
        key: value
        for key, value in arguments.items()
        if key
        not in (
            "system_name_or_uuid",
            "expected_plan_digest",
            "exclusive_writer_window",
        )
    }
    # Before the schema, so a VIOS type gets its pointer to hmc_create_vios.
    validate_partition_type(fields.get("partition_type", "AIX/Linux"))
    request = _REQUEST.validate_python(fields)
    validate_provision_assignments(request.assignments)
    validate_provision_storage(request.storage)
    validate_provision_install(request)
    return arguments["system_name_or_uuid"], request


def profile_name_for(operation_id: str) -> str:
    """The saved profile an operation's provision creates (ADR 0313 Decision 10)."""
    return f"hmcpctl_{operation_id[:12]}"


def expected_profile(request: ProvisionRequest) -> ProfilePatch:
    """The requested memory, processors and units the saved profile must hold."""
    resources = request.resources
    values: dict[str, Any] = {
        "min_memory": resources.min_memory,
        "desired_memory": resources.desired_memory,
        "max_memory": resources.max_memory,
    }
    if resources.dedicated:
        procs = resources.desired_procs
        if procs is not None and float(procs).is_integer():
            values["desired_processors"] = int(procs)
    else:
        values["desired_processors"] = resources.desired_vcpus
        if resources.desired_procs is not None:
            values["desired_units"] = float(resources.desired_procs)
    return ProfilePatch(**{k: v for k, v in values.items() if v is not None})


def _count(element: Any, *names: str) -> int:
    return sum(1 for node in element.iter() if localname(node.tag) in names)


def _vlan_adapter(element: Any, vlan: int) -> bool:
    for node in element.iter():
        if localname(node.tag) == "ProfileClientNetworkAdapter":
            for child in node:
                if localname(child.tag) == "PortVLANID" and (
                    child.text or ""
                ).strip() == str(vlan):
                    return True
    return False


def _vscsi_in_slot(element: Any, slot: int) -> bool:
    for node in element.iter():
        if localname(node.tag) == "ProfileVirtualSCSIClientAdapter":
            for child in node:
                if localname(child.tag) == "VirtualSlotNumber" and (
                    child.text or ""
                ).strip() == str(slot):
                    return True
    return False


def readback_problem(
    element: Any,
    request: ProvisionRequest,
    sriov: int,
    optical_slot: int | None = None,
) -> str | None:
    """Why the saved profile does not hold what provision built, or None when it does.

    With installer media mounted, the profile must carry the optical mapping's client
    adapter, or activating it would drop the media (ADR 0319).
    """
    if not profile_write.holds(element, expected_profile(request)):
        return "the saved profile's memory, processors or units differ from the request"
    if not _vlan_adapter(element, request.adapters.port_vlan_id):
        return "the saved profile has no client network adapter on the requested VLAN"
    if not _count(element, "ProfileVirtualSCSIClientAdapter"):
        return "the saved profile has no virtual SCSI client adapter"
    vnics = len(request.assignments.vnics)
    if _count(element, "ProfileVirtualNICDedicated", "ProfileVirtualNICShared") < vnics:
        return "the saved profile lacks a requested vNIC"
    if _count(element, "ProfileSRIOVEthernetLogicalPort") < sriov:
        return "the saved profile lacks a requested SR-IOV logical port"
    if optical_slot is not None and not _vscsi_in_slot(element, optical_slot):
        return (
            "the saved profile has no virtual SCSI client adapter in the installer "
            f"media's slot {optical_slot}"
        )
    return None


async def _partition_resource(hmc: HMCClient, lpar_uuid: str) -> Mapping[str, Any]:
    entry = await hmc.get_logical_partition(lpar_uuid)
    resource = (entry or {}).get("Resource") if isinstance(entry, dict) else None
    if not isinstance(resource, dict):
        raise HMCError(f"LPAR {lpar_uuid} could not be read")
    if (
        entry
        and "UUID" in entry
        and resource_uuid_key(entry["UUID"]) != resource_uuid_key(lpar_uuid)
    ):
        raise HMCError("Partition detail does not match the requested LPAR")
    return resource


def _state(resource: Mapping[str, Any]) -> str:
    return str(leaf_text(resource.get("PartitionState")) or "").strip().lower()


def _agent(hmc: HMCClient) -> str:
    # stamp_lpar_ownership's own default when no agent id is configured.
    return hmc.config.agent_id or "hmcpctl"


def _bound_target(
    ctx: OperationContext,
    request: ProvisionRequest,
    effect: EffectRecord,
    system: str | None = None,
) -> str | None:
    """Validate the typed journal target without changing its spelling."""
    if EFFECT_KINDS.get(effect.key) != effect.kind:
        return None
    label, _, target = effect.target.partition(":")
    if effect.key == "create":
        if system is None or (
            ctx.partition
            and resource_uuid_key(ctx.partition[0]) != resource_uuid_key(system)
        ):
            return None
        kind, expected = "system", system
    elif ctx.partition is None:
        return None
    elif effect.key in {"disk", "upload"}:
        kind, expected = "vios", request.storage.vios_uuid
    else:
        kind, expected = "lpar", ctx.partition[1]
        if effect.key == "profile":
            target = target.partition("/")[0]
            if effect.target != profile_write.target_by_name(
                target, profile_name_for(ctx.operation_id)
            ):
                return None
    if (
        label != kind
        or not is_uuid(target)
        or resource_uuid_key(target) != resource_uuid_key(expected)
    ):
        return None
    return target


def _receipt_matches(
    ctx: OperationContext, request: ProvisionRequest, effect: EffectRecord
) -> bool:
    """A successful receipt consumed on continuation must still describe the request."""
    data = effect.identity or {}
    storage = request.storage
    if effect.key == "create":
        lpar = data.get("lpar_uuid")
        return (
            data.get("name") == request.name
            and isinstance(lpar, str)
            and is_uuid(lpar)
            and (
                ctx.partition is None
                or resource_uuid_key(lpar) == resource_uuid_key(ctx.partition[1])
            )
        )
    if effect.key == "network":
        adapter = data.get("adapter_uuid")
        return (
            isinstance(adapter, str)
            and is_uuid(adapter)
            and (
                request.adapters.mac is None or data.get("mac") == request.adapters.mac
            )
        )
    if effect.key not in {"disk", "storage", "mount", "upload"}:
        return True
    if resource_uuid_key(data.get("vios_uuid")) != resource_uuid_key(storage.vios_uuid):
        return False
    if effect.key == "disk":
        return (
            resource_uuid_key(data.get("vg_uuid")) == resource_uuid_key(storage.vg_uuid)
            and data.get("disk_name") == storage.storage_name
        )
    if effect.key == "storage":
        return data.get("storage_name") == storage.storage_name
    if effect.key == "upload":
        resource_uuid_key(data.get("vg_uuid"))
    return data.get("media_name") == media_name_for(ctx.operation_id)


def _named(entries: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [
        e for e in entries if (e.get("Resource") or {}).get("PartitionName") == name
    ]


async def _stamp_state(
    hmc: HMCClient,
    system_uuid: str,
    lpar_uuid: str,
    request: ProvisionRequest,
    *,
    strict: bool,
) -> str:
    """``ours``, ``absent`` or ``foreign``, from the partition's description."""
    entries = await workflow_partitions(hmc, system_uuid, strict=strict)
    found = [
        e
        for e in entries
        if isinstance(value := e.get("UUID"), str)
        and is_uuid(value)
        and resource_uuid_key(value) == resource_uuid_key(lpar_uuid)
    ]
    if len(found) != 1:
        raise HMCError(f"LPAR {lpar_uuid} is not in its system's partition list")
    if _named(entries, request.name) != found:
        raise HMCError(
            "The guarded partition no longer has its unique provisioned name."
        )
    facts = lpar_ownership_entry(found[0])
    if facts["owner"] is None:
        return "absent"
    if facts["owner"] != _agent(hmc):
        return "foreign"
    description = facts["description"] or ""
    if request.caller_token is not None and (
        parse_lpar_ownership_caller_token(description) != request.caller_token
    ):
        return "absent"
    return "ours"


def _adapter_identity(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    uuid = entry.get("UUID")
    mac = mac_colon_form((entry.get("Resource") or {}).get("MACAddress"))
    if not isinstance(uuid, str) or not is_uuid(uuid) or mac is None:
        return None
    return {"adapter_uuid": resource_uuid_key(uuid), "mac": mac}


async def _uploaded_image_count(
    hmc: HMCClient, vios: str, group: str, name: str
) -> int:
    media = await hmc.list_optical_media(vios, group)
    return sum(leaf_text(m.get("MediaName")) == name for m in media)


async def _media_paths(
    hmc: HMCClient, vios_uuid: str, lpar_uuid: str, media_name: str
) -> list[str | None]:
    """Device paths of *lpar_uuid*'s optical mappings that hold *media_name*."""
    paths = []
    for mapping in await hmc.list_optical_mappings(vios_uuid, lpar_uuid):
        if _backing(mapping) == ("VirtualOpticalMedia", media_name):
            if resource_uuid_key(mapping_lpar_uuid(mapping)) != resource_uuid_key(
                lpar_uuid
            ):
                raise HMCError("Optical mapping belongs to a different partition.")
            paths.append(device_path(mapping))
    return paths


async def _mounted_at_recorded_path(
    hmc: HMCClient, ctx: OperationContext, vios: str, lpar: str, name: str
) -> bool:
    paths = await _media_paths(hmc, vios, lpar, name)
    return (
        len(paths) == 1
        and paths[0] is not None
        and paths[0] == _recorded_field(ctx, "mount", "device_path")
        and client_slot(paths[0]) == _recorded_field(ctx, "mount", "client_slot")
    )


def _mount_identity(vios_uuid: str, media_name: str, path: str) -> dict[str, Any]:
    return {
        "vios_uuid": resource_uuid_key(vios_uuid),
        "media_name": media_name,
        "client_slot": client_slot(path),
        "device_path": path,
    }


def _check_group_link(link: object, root: ProvisionStorage) -> None:
    from hmcpctl.client.volume_group_lifecycle import _scoped_group_link

    if (
        not isinstance(link, Mapping)
        or link.get("rel") != "related"
        or not isinstance(href := link.get("href"), str)
    ):
        raise HMCError("Cannot verify the root disk VolumeGroup link.")
    group = _scoped_group_link(href, root.vios_uuid)
    if root.vg_uuid is not None and group != resource_uuid_key(root.vg_uuid):
        raise HMCError("The mapped root disk belongs to another VolumeGroup.")


def _backing(
    row: Mapping[str, Any], root: ProvisionStorage | None = None
) -> tuple[str, str]:
    """Identify the one backing before comparing a provisioning mapping."""
    storage = row.get("Storage")
    if not isinstance(storage, Mapping) or len(storage) != 1:
        raise HMCError("Cannot verify a unique backing for a storage mapping.")
    kind, item = next(iter(storage.items()))
    field = {
        "VirtualDisk": "DiskName",
        "PhysicalVolume": "VolumeName",
        "VirtualOpticalMedia": "MediaName",
        "LogicalUnit": "UnitName",
    }.get(kind)
    name = leaf_text(item.get(field)) if field and isinstance(item, Mapping) else None
    if not isinstance(name, str) or not name:
        raise HMCError("Cannot verify the name of a storage mapping.")
    if (
        root is not None
        and kind == root.kind == "VirtualDisk"
        and name == root.storage_name
        and "VolumeGroup" in item
    ):
        _check_group_link(item["VolumeGroup"], root)
    return kind, name


def _empty_scsi_mapping(row: dict[str, Any], vios: str) -> bool:
    """Allow an unmapped server adapter or an unloaded optical drive."""
    from hmcpctl.client.volume_group_lifecycle import _backings

    return (
        row.get("Storage") in (None, "")
        and next(_backings([row], {}, vios), None) is None
    )


async def _worker_disk_present(
    hmc: HMCClient, vios: str, storage: ProvisionStorage
) -> bool | None:
    """None means the group or name is ambiguous. Mapping uses only the name."""
    wanted = resource_uuid_key(storage.vg_uuid)
    present = None
    for group in await hmc.list_volume_groups(vios):
        uuid = group.get("UUID")
        if not isinstance(uuid, str) or not is_uuid(uuid):
            return None
        found = storage.storage_name in virtual_disk_names(group)
        if resource_uuid_key(uuid) == wanted:
            if present is not None:
                return None
            present = found
        elif found:
            return None
    return present


async def _root_mappings(
    hmc: HMCClient, request: ProvisionRequest, lpar_uuid: str
) -> list[dict[str, Any]]:
    """The VIOS mappings of the request's root disk to *lpar_uuid*."""
    storage = request.storage
    matches = []
    for entry in await hmc.list_storage_mappings(storage.vios_uuid):
        row = entry.get("Resource", entry)
        if _empty_scsi_mapping(row, storage.vios_uuid):
            continue
        if _backing(row, storage) != (storage.kind, storage.storage_name):
            continue
        client = mapping_lpar_uuid(row)
        if client is None or not is_uuid(client):
            raise HMCError("Cannot verify the client of a root disk mapping.")
        if resource_uuid_key(client) == resource_uuid_key(lpar_uuid):
            matches.append(entry)
    if len(matches) > 1:
        raise HMCError("Multiple root disk mappings match the same client.")
    return matches


async def boot_devices(
    hmc: HMCClient, request: ProvisionRequest, lpar_uuid: str, optical_path: str
) -> list[str]:
    """Installer media first, then the root disk (ADR 0191 Decision 6)."""
    for entry in await _root_mappings(hmc, request, lpar_uuid):
        disk = device_path(entry)
        if disk is not None:
            return [optical_path, disk]
    raise HMCError(f"the root disk mapping of LPAR {lpar_uuid} lists no device path")


async def _applied_problem(
    hmc: HMCClient, request: ProvisionRequest, lpar_uuid: str, name: str
) -> str | None:
    """Why the saved profile *name* is not shown applied, or None (ADR 0331 Decision 3)."""
    resource = await _partition_resource(hmc, lpar_uuid)
    profiles = {
        leaf_text(resource.get(field))
        for field in ("LastActivatedProfile", "DefaultProfileName")
    }
    if profiles != {name}:
        return f"its default and last-activated profiles are not both {name}"
    if _state(resource) != "not activated":
        return f"it is {_state(resource) or 'in an unread state'}, not Not Activated"
    if not await _adapters_on_vlan(hmc, lpar_uuid, request.adapters.port_vlan_id):
        return "it lists no client network adapter on the requested VLAN"
    if not await _root_mappings(hmc, request, lpar_uuid):
        return "its root disk is no longer mapped to it"
    return None


async def _adapters_on_vlan(
    hmc: HMCClient, lpar_uuid: str, vlan: int
) -> list[dict[str, Any]]:
    adapters = await hmc.list_adapters(lpar_uuid, "ClientNetworkAdapter")
    return [
        a
        for a in adapters
        if str(leaf_text((a.get("Resource") or {}).get("PortVLANID"))) == str(vlan)
    ]


def _vios_mappings(resource: Mapping[str, Any], block: str, item: str) -> list[Any]:
    found = (resource.get(block) or {}) if isinstance(resource, Mapping) else {}
    items = found.get(item) if isinstance(found, Mapping) else None
    return [m for m in (items if isinstance(items, list) else [items]) if m]


async def _partition_disks(
    hmc: HMCClient,
    system_uuid: str,
    lpar_uuid: str,
    storage: ProvisionStorage,
) -> list[tuple[str, str, str | None]]:
    """VIOS, backing kind and name of each non-optical mapping for this partition."""
    disks: list[tuple[str, str, str | None]] = []
    for vios in await hmc.list_vios(system_uuid):
        server = resource_uuid_key(vios.get("UUID"))
        resource = vios.get("Resource") or {}
        for kind in ("VirtualSCSIMapping", "VirtualFibreChannelMapping"):
            for mapping in _vios_mappings(resource, f"{kind}s", kind):
                if kind == "VirtualSCSIMapping" and _empty_scsi_mapping(
                    mapping, server
                ):
                    continue
                client = mapping_lpar_uuid(mapping)
                if client is None or not is_uuid(client):
                    raise HMCError("Cannot verify the client of a boot mapping.")
                if resource_uuid_key(client) != resource_uuid_key(lpar_uuid):
                    continue
                if kind == "VirtualFibreChannelMapping":
                    disks.append((server, kind, None))
                else:
                    backing, name = _backing(mapping, storage)
                    if backing != "VirtualOpticalMedia":
                        disks.append((server, backing, name))
    return disks


async def _installer_storage(
    hmc: HMCClient,
    ctx: OperationContext,
    storage: ProvisionStorage,
    partition_id: int | None,
) -> bool:
    """Prove both the unique root and the recorded optical path in the same grouped views."""
    if ctx.partition is None:
        return False
    system, lpar = ctx.partition
    client_key = resource_uuid_key(lpar)
    vios = resource_uuid_key(storage.vios_uuid)
    name = media_name_for(ctx.operation_id)
    recorded_path = _recorded_field(ctx, "mount", "device_path")
    roots = []
    mounts = []
    path_claims = 0
    selected = []
    for server in await inventory_sources(hmc, system, strict=True):
        uuid = server.get("UUID")
        if not isinstance(uuid, str) or not is_uuid(uuid):
            return False
        detail = await checked_storage_detail(
            hmc, system, uuid, lpar, partition_id, require_clients=True
        )
        resource = detail["Resource"]
        channels = _vios_mappings(
            resource, "VirtualFibreChannelMappings", "VirtualFibreChannelMapping"
        )
        if any(
            resource_uuid_key(mapping_lpar_uuid(row)) == client_key for row in channels
        ):
            return False
        rows = _vios_mappings(resource, "VirtualSCSIMappings", "VirtualSCSIMapping")
        server_key = resource_uuid_key(uuid)
        if server_key == vios:
            selected = rows
        for row in rows:
            if _empty_scsi_mapping(row, server_key):
                continue
            if resource_uuid_key(mapping_lpar_uuid(row)) != client_key:
                continue
            path = device_path(row)
            if path and path == recorded_path:
                path_claims += 1
            backing, disk_name = _backing(row)
            if backing != "VirtualOpticalMedia":
                roots.append((server_key, backing, disk_name))
            elif not path:
                return False
            elif disk_name == name:
                mounts.append((server_key, path))
    if roots != [(vios, storage.kind, storage.storage_name)]:
        return False
    if path_claims != 1 or mounts != [(vios, recorded_path)]:
        return False
    recorded_server = _recorded_field(ctx, "mount", "vios_uuid")
    if not isinstance(recorded_server, str) or not is_uuid(recorded_server):
        return False
    if resource_uuid_key(recorded_server) != vios or any(
        _recorded_field(ctx, "mount", key) != value
        for key, value in _mount_identity(vios, name, recorded_path).items()
        if key != "vios_uuid"
    ):
        return False
    return await _checked_mapping(hmc, ctx, storage, lpar, rows=selected)


def _recorded_field(ctx: OperationContext, key: str, field: str) -> Any:
    effect = ctx.recorded(key)
    return ((effect.identity if effect else None) or {}).get(field)


async def _adapter_matches(
    hmc: HMCClient, ctx: OperationContext, request: ProvisionRequest, lpar_uuid: str
) -> bool:
    adapters = await _adapters_on_vlan(hmc, lpar_uuid, request.adapters.port_vlan_id)
    identity = _adapter_identity(adapters[0]) if len(adapters) == 1 else None
    return (
        identity is not None
        and identity["mac"] == _recorded_field(ctx, "network", "mac")
        and resource_uuid_key(identity["adapter_uuid"])
        == resource_uuid_key(_recorded_field(ctx, "network", "adapter_uuid"))
    )


async def boot_problem(
    hmc: HMCClient,
    ctx: OperationContext,
    request: ProvisionRequest,
    system_uuid: str,
    lpar_uuid: str,
) -> str | None:
    """Why the partition is no longer as the run left it before power-on, or None
    (ADR 0191 Decision 1, ADR 0326 Decision 2)."""
    if ctx.partition is None or store.partition_key(
        *ctx.partition
    ) != store.partition_key(system_uuid, lpar_uuid):
        return "the partition guard no longer matches"
    resource = (
        await checked_partition_resource(hmc, system_uuid, lpar_uuid, request.name)
        if ctx.inline
        else await _partition_resource(hmc, lpar_uuid)
    )
    state = _state(resource)
    if state != "not activated":
        return f"the partition is {state or 'in an unread state'}, not powered off"
    vios = request.storage.vios_uuid
    name = media_name_for(ctx.operation_id)
    try:
        group = await repository_group(hmc, vios, system_uuid)
    except ValueError:
        return "the media repository is no longer one volume group"
    if (
        resource_uuid_key(group)
        != resource_uuid_key(_recorded_field(ctx, "upload", "vg_uuid"))
        or await _uploaded_image_count(hmc, vios, group, name) != 1
    ):
        return "the installer media is no longer in the media repository"
    if not await _mounted_at_recorded_path(hmc, ctx, vios, lpar_uuid, name):
        return "the installer media is not mapped once at its recorded device path"
    observed = await read_lpar_boot_order(
        hmc, lpar_uuid, system_name_or_uuid=system_uuid
    )
    if observed["pending_boot_string"] != _recorded_field(
        ctx, "boot_order", "pending_boot_string"
    ):
        return "the pending boot order differs from the one this operation wrote"
    if not await _adapter_matches(hmc, ctx, request, lpar_uuid):
        return (
            "the client adapter on the VLAN no longer carries the MAC the media binds"
        )
    if ctx.inline:
        if not await _installer_storage(
            hmc, ctx, request.storage, optional_int(resource.get("PartitionID"))
        ):
            return "the installer root and media mappings are not verified"
    elif not await _worker_disk_present(hmc, vios, request.storage):
        return "the root disk is not uniquely identified in its volume group"
    elif await _partition_disks(hmc, system_uuid, lpar_uuid, request.storage) != [
        (resource_uuid_key(vios), request.storage.kind, request.storage.storage_name)
    ]:
        return "the owned root disk is no longer the partition's only disk"
    return None


async def check_storage_scope(
    hmc: HMCClient, system: str, storage: ProvisionStorage
) -> None:
    from hmcpctl._api_storage_mutations import _name, _server
    from hmcpctl.operations.storage.resources import selected_group

    _name(storage.storage_name)
    if not is_uuid(storage.vios_uuid):
        raise ValueError("Provide the VIOS UUID for provisioned storage.")
    server = await _server(hmc, storage.vios_uuid, system)
    if storage.vg_uuid:
        await selected_group(hmc, server.uuid, storage.vg_uuid, server.system)


class _Run:
    """One execution of the body: the steps so far and the writes still to make."""

    def __init__(
        self,
        ctx: OperationContext,
        hmc: HMCClient,
        system: str,
        request: ProvisionRequest,
        wait_seconds: int = 0,
    ) -> None:
        self.ctx, self.hmc, self.system, self.request = ctx, hmc, system, request
        # The boot wait ends when the call's own wait does (ADR 0326 Decision 5).
        self.wait_deadline = time.monotonic() + wait_seconds
        self.steps: list[WorkflowStep] = []
        self.warnings: list[str] = []
        self.change_location = None
        self.assignment_steps: tuple[WorkflowStep, ...] = ()
        self.optical_slot: int | None = None
        self.optical_path = ""
        self.ownership_stamped: bool | None = None

    def _result(
        self, lpar_uuid: str, completed: bool, unverified: tuple[str, ...] = ()
    ) -> dict[str, Any]:
        result = ProvisionResult(
            resource_created=True,
            workflow_completed=completed,
            lpar_uuid=lpar_uuid,
            dry_run=False,
            ownership_stamped=self.ownership_stamped,
            steps=tuple(self.steps),
            warnings=tuple(self.warnings),
            change_location=self.change_location,
            unverified=unverified,
        )
        return _RESULT.dump_python(result, mode="json")

    def _check_recorded(self, system: str) -> None:
        # The engine reclassifies open effects but can return applied receipts directly.
        for key in EFFECT_KINDS:
            effect = self.ctx.recorded(key)
            if effect is None:
                continue
            try:
                if _bound_target(self.ctx, self.request, effect, system) is None or (
                    effect.status == "applied"
                    and not _receipt_matches(self.ctx, self.request, effect)
                ):
                    raise engine.AwaitingEvidence()
            except ValueError as exc:
                raise engine.AwaitingEvidence() from exc

    def _replaying_setup(self) -> bool:
        # Once boot order has landed, boot_problem checks readiness and power-on.
        order = self.ctx.recorded("boot_order")
        return self.ctx.continuation != "none" and (
            order is None or order.status != "applied"
        )

    async def _check_replayed_devices(self, lpar_uuid: str) -> None:
        def applied(key: str) -> bool:
            effect = self.ctx.recorded(key)
            return effect is not None and effect.status == "applied"

        if applied("network") and not await _adapter_matches(
            self.hmc, self.ctx, self.request, lpar_uuid
        ):
            raise engine.AwaitingEvidence()
        # Inline storage already requires the stronger scoped mapping and disk proof.
        if self.ctx.inline:
            return
        storage = self.request.storage
        if applied("storage") and not await _root_mappings(
            self.hmc, self.request, lpar_uuid
        ):
            raise engine.AwaitingEvidence()
        if applied("disk") and not await _worker_disk_present(
            self.hmc, storage.vios_uuid, storage
        ):
            raise engine.AwaitingEvidence()

    def _target(self, key: str, target: str) -> str:
        recorded = self.ctx.recorded(key)
        return recorded.target if recorded else target

    async def execute(self) -> BodyResult:
        self.ctx.set_phase("validating")
        created = self.ctx.recorded("create")
        # The submitter validated a first run; a continuation before the partition
        # exists re-validates, since the name check refuses its own partition after.
        if self.ctx.continuation != "none" and (
            created is None or created.status != "applied"
        ):
            try:
                await _preflight_provision_request(self.hmc, self.system, self.request)
            except (PcieAssignmentUnavailableError, SriovLogicalPortCapabilityError):
                raise
            except (HMCError, HMCCLIError, ValueError, LookupError) as exc:
                raise OperationFailed(
                    f"a precondition no longer holds ({type(exc).__name__}); run "
                    "dry_run with the same arguments to see which"
                ) from exc
        system_uuid = await resolve_system_uuid(self.hmc, self.system)
        if self.ctx.continuation != "none":
            self._check_recorded(system_uuid)
        if self.ctx.inline and created is None:
            await check_storage_scope(self.hmc, system_uuid, self.request.storage)
        self.ctx.set_phase("creating")
        lpar_uuid = await self._create(system_uuid)
        identity = await self.ctx.effect(
            "stamp",
            EFFECT_KINDS["stamp"],
            self._target("stamp", f"lpar:{resource_uuid_key(lpar_uuid)}"),
            lambda: self._write_stamp(system_uuid, lpar_uuid),
        )
        if self.ctx.continuation != "none":
            state = await _stamp_state(
                self.hmc,
                system_uuid,
                lpar_uuid,
                self.request,
                strict=self.ctx.inline,
            )
            if state != "ours":
                raise HMCError("the original partition ownership is unconfirmed")
        self.steps.append(WorkflowStep("stamp", "ok", dict(identity)))
        self.ownership_stamped = True
        if self.ctx.inline and self.request.install and self.ctx.recorded("power_on"):
            # After activation only the original refcode baseline remains authoritative.
            profile_uuid = _recorded_field(self.ctx, "profile", "profile_uuid")
            if not profile_uuid or not self.ctx.recorded("refcode_baseline"):
                raise engine.AwaitingEvidence()
            return await self._boot(system_uuid, lpar_uuid, profile_uuid)
        if self._replaying_setup():
            await self._check_replayed_devices(lpar_uuid)
        completed = await self._legs(system_uuid, lpar_uuid)
        if completed and self.request.install is not None:
            completed = await self._media(system_uuid, lpar_uuid)
        profile_uuid = (
            await self._persist(system_uuid, lpar_uuid) if completed else None
        )
        completed = profile_uuid is not None
        if self.request.install is not None:
            return await self._ready(system_uuid, lpar_uuid, profile_uuid)
        if completed and self.request.power_on:
            completed = (
                await self._leg(
                    "power_on",
                    f"lpar:{resource_uuid_key(lpar_uuid)}",
                    lambda: self._write_power(lpar_uuid, profile_uuid),
                )
                is not None
            )
        elif completed:
            completed = (
                await self._leg(
                    "apply_saved",
                    f"lpar:{resource_uuid_key(lpar_uuid)}",
                    lambda: self._write_apply(system_uuid, lpar_uuid),
                )
                is not None
            )
        if completed:
            completed, warnings = await _run_affinity_stage(
                self.steps, self.hmc, self.request
            )
            self.warnings.extend(warnings)
        elif self.request.affinity_assessment is not None:
            _skip_steps(self.steps, ["affinity_assessment"])
        outcome = "configured" if completed else "needs_attention"
        return BodyResult(outcome, self._result(lpar_uuid, completed))

    def _skip_rest(self, *steps: str) -> None:
        if self.request.install is not None:
            tail = ["set_boot_order", *(_BOOT_STEPS if self._booting() else ())]
        else:
            tail = ["power_on" if self.request.power_on else "apply_saved_profile"]
        _skip_steps(self.steps, [*steps, *tail])

    async def _media(self, system_uuid: str, lpar_uuid: str) -> bool:
        """Bind, upload and mount the installer media before the save (ADR 0319)."""
        request = self.request
        install = request.install
        assert install is not None
        self.ctx.set_phase("media_bound")
        disk = self.ctx.recorded("disk")
        if disk is None or (disk.identity or {}).get("disk_name") != (
            request.storage.storage_name
        ):
            raise OperationFailed(
                "the media's root disk is not one this operation created"
            )
        if install.media.mode == "built":
            built = await self._leg(
                "build",
                f"lpar:{resource_uuid_key(lpar_uuid)}",
                lambda: self._write_build(lpar_uuid),
                definite=True,
            )
            if built is None:
                self._skip_rest(*_MEDIA_STEPS, *self._persist_steps())
                return False
            binding = MediaBinding(
                built["url"], built["iso_sha256"], built["iso_size"], built["mac"]
            )
        else:
            try:
                binding = bind_prepared(install, request.adapters.mac)
            except MediaMismatch as exc:
                raise OperationFailed(str(exc)) from exc
        network = self.ctx.recorded("network")
        if network is None or (network.identity or {}).get("mac") != binding.mac:
            raise OperationFailed(
                f"the adapter on LPAR {lpar_uuid} does not carry the MAC the media "
                "binds; nothing was uploaded"
            )
        name = media_name_for(self.ctx.operation_id)
        self.steps.append(
            WorkflowStep(
                "bind_media",
                "ok",
                {"media_name": name, "iso_sha256": binding.iso_sha256},
            )
        )
        vios = resource_uuid_key(request.storage.vios_uuid)
        rest = ("mount_media", *self._persist_steps())
        uploaded = await self._leg(
            "upload",
            f"vios:{vios}",
            lambda: self._write_upload(binding, name, system_uuid),
            definite=True,
        )
        if uploaded is None:
            self._skip_rest(*rest)
            return False
        replay = self._replaying_setup()
        if replay:
            try:
                group = await repository_group(
                    self.hmc, request.storage.vios_uuid, system_uuid
                )
            except ValueError as exc:
                raise engine.AwaitingEvidence() from exc
            if (
                resource_uuid_key(group) != resource_uuid_key(uploaded.get("vg_uuid"))
                or await _uploaded_image_count(
                    self.hmc, request.storage.vios_uuid, group, name
                )
                != 1
            ):
                raise engine.AwaitingEvidence()
        self.ctx.ledger_add(
            MEDIA_LEDGER,
            MEDIA_LEDGER,
            *store.partition_key(system_uuid, lpar_uuid),
            {"vios_uuid": vios, "media_name": name},
        )
        mounted = await self._leg(
            "mount",
            f"lpar:{resource_uuid_key(lpar_uuid)}",
            lambda: self._write_mount(lpar_uuid, name),
            definite=True,
        )
        if mounted is None:
            self._skip_rest(*self._persist_steps())
            return False
        if replay and not await _mounted_at_recorded_path(
            self.hmc, self.ctx, request.storage.vios_uuid, lpar_uuid, name
        ):
            raise engine.AwaitingEvidence()
        self.optical_slot = int(mounted["client_slot"])
        self.optical_path = str(mounted["device_path"])
        return True

    def _booting(self) -> bool:
        """Whether this run boots: immediate, `continuation: boot`, or a resume of a
        boot already begun (ADR 0326 Decision 1)."""
        return (
            self.request.boot == "immediate"
            or self.ctx.continuation == "boot"
            or self.ctx.recorded("refcode_baseline") is not None
        )

    async def _ready(
        self, system_uuid: str, lpar_uuid: str, profile_uuid: str | None
    ) -> BodyResult:
        """Write the boot order after the default profile (ADR 0319), then pause or boot."""
        order = self.ctx.recorded("boot_order")
        completed = profile_uuid is not None and (
            await self._leg(
                "boot_order",
                f"lpar:{resource_uuid_key(lpar_uuid)}",
                lambda: self._write_boot(lpar_uuid, self.optical_path),
            )
            is not None
        )
        if not completed:
            return BodyResult("needs_attention", self._result(lpar_uuid, False))
        if not self._booting():
            if (
                order is not None
                and order.status == "applied"
                and not await self._revalidate_boot(system_uuid, lpar_uuid)
            ):
                return self._attention(lpar_uuid)
            self.ctx.set_phase("ready_to_boot")
            return BodyResult(
                "ready_to_boot", self._result(lpar_uuid, True, UNVERIFIED)
            )
        assert profile_uuid is not None
        return await self._boot(system_uuid, lpar_uuid, profile_uuid)

    def _attention(self, lpar_uuid: str, *skipped: str) -> BodyResult:
        _skip_steps(self.steps, list(skipped))
        return BodyResult("needs_attention", self._result(lpar_uuid, False, UNVERIFIED))

    async def _revalidate_boot(self, system_uuid: str, lpar_uuid: str) -> bool:
        problem = await boot_problem(
            self.hmc, self.ctx, self.request, system_uuid, lpar_uuid
        )
        self.steps.append(
            WorkflowStep("revalidate_boot", "error" if problem else "ok", problem)
        )
        return problem is None

    async def _boot(
        self, system_uuid: str, lpar_uuid: str, profile_uuid: str
    ) -> BodyResult:
        """Revalidate, journal the baseline, power on once, then wait (ADR 0326)."""
        self.ctx.set_phase("booting")
        lpar = f"lpar:{resource_uuid_key(lpar_uuid)}"
        if self.ctx.recorded("power_on") is None and not await self._revalidate_boot(
            system_uuid, lpar_uuid
        ):
            return self._attention(lpar_uuid, *_BOOT_STEPS[1:])
        names = await resolve_ssh_names(self.hmc, system_uuid, lpar_uuid)
        baseline = await self._leg(
            "refcode_baseline", lpar, lambda: self._write_baseline(*names)
        )
        if baseline is None:
            return self._attention(lpar_uuid, *_BOOT_STEPS[2:])
        if (
            await self._leg(
                "power_on", lpar, lambda: self._write_power(lpar_uuid, profile_uuid)
            )
            is None
        ):
            return self._attention(lpar_uuid, _BOOT_STEPS[3])
        wait = await wait_for_boot(
            lambda count: list_lpar_refcodes(self.hmc.config, *names, count),
            baseline,
            max(0.0, self.wait_deadline - time.monotonic()),
        )
        if wait.started is not None:
            self.steps.append(WorkflowStep("wait_boot_started", "ok", wait.started))
            self.ctx.set_phase("boot_started")
            return BodyResult("boot_started", self._result(lpar_uuid, True, UNVERIFIED))
        detail = {
            "reason": wait.reason,
            "baseline": dict(baseline),
            "observed": wait.observed,
        }
        if self.ctx.inline:
            self.ctx.set_phase("observe_boot")
        self.steps.append(WorkflowStep("wait_boot_started", "error", detail))
        return BodyResult("needs_attention", self._result(lpar_uuid, False, UNVERIFIED))

    async def _persist(self, system_uuid: str, lpar_uuid: str) -> str | None:
        """Save, read back and default the profile; its UUID, or None to pause."""
        name = profile_name_for(self.ctx.operation_id)
        recorded = self.ctx.recorded("profile")
        write = (
            self._reconcile_profile
            if recorded is not None and recorded.status == "not_applied"
            else self._write_profile
        )
        identity = await self._leg(
            "profile",
            profile_write.target_by_name(resource_uuid_key(lpar_uuid), name),
            lambda: write(system_uuid, lpar_uuid, name),
        )
        if identity is None:
            self._skip_rest(
                "profile_readback", *self._dedicated_steps(), "default_profile"
            )
            return None
        profile = await profile_write.profile_by_name(
            self.hmc, lpar_uuid, system_uuid, name
        )
        saved = identity.get("profile_uuid")
        problem = (
            "the saved profile is missing or its identity changed"
            if profile is None
            or not isinstance(saved, str)
            or not is_uuid(saved)
            or not is_uuid(profile.uuid)
            or resource_uuid_key(profile.uuid) != resource_uuid_key(saved)
            else readback_problem(
                profile.element,
                self.request,
                len(self._assignments().sriov),
                self.optical_slot,
            )
        )
        if problem is not None:
            self.steps.append(WorkflowStep("profile_readback", "error", problem))
            self._skip_rest(*self._dedicated_steps(), "default_profile")
            return None
        self.steps.append(
            WorkflowStep("profile_readback", "ok", {"profile_name": name})
        )
        if self.request.assignments.dedicated:
            written = await self._leg(
                "dedicated",
                f"lpar:{resource_uuid_key(lpar_uuid)}",
                lambda: self._write_dedicated(name),
            )
            self._replace_assignment_step()
            if written is None:
                self._skip_rest("default_profile")
                return None
        if (
            await self._leg(
                "default_profile",
                f"lpar:{resource_uuid_key(lpar_uuid)}",
                lambda: self._write_default(lpar_uuid, name),
            )
            is None
        ):
            self._skip_rest()
            return None
        return str(identity["profile_uuid"])

    async def _create(self, system_uuid: str) -> str:
        identity = await self.ctx.effect(
            "create",
            EFFECT_KINDS["create"],
            self._target("create", f"system:{resource_uuid_key(system_uuid)}"),
            lambda: self._write_create(system_uuid),
        )
        lpar_uuid = identity["lpar_uuid"]
        scope = store.partition_key(system_uuid, lpar_uuid)
        self.ctx.guard(*scope)
        self.ctx.ledger_add(
            PARTITION_LEDGER,
            PARTITION_LEDGER,
            *scope,
            {"lpar_uuid": scope[1], "name": identity["name"]},
        )
        self.steps.append(
            WorkflowStep(
                "create", "ok", {"UUID": lpar_uuid, "PartitionName": identity["name"]}
            )
        )
        follow_ups = identity.get("follow_ups") or ()
        for name, status, text in follow_ups:
            self.steps.append(WorkflowStep(name, status, text))
        failed = [name for name, status, _ in follow_ups if status == "error"]
        if failed:
            raise OperationFailed(
                f"LPAR {lpar_uuid} was created, but its {', '.join(failed)} step "
                "reported an error; inspect it, then decommission or repair it",
                result=self._result(lpar_uuid, False),
            )
        if identity.get("resumed"):
            self.warnings.append(
                f"LPAR {lpar_uuid} was found by name after an interrupted create; a "
                "mksyscfg profile apply is unconfirmed"
            )
        return self.ctx.wire_partition_uuid or lpar_uuid

    async def _write_create(self, system_uuid: str) -> dict[str, Any]:
        request = self.request
        attempt = CreateAttempt()
        try:
            creation_request = LparCreation(
                request.name,
                request.partition_type,
                request.resources,
                caller_token=request.caller_token,
                apply_profile=True,
                physical_io=request.physical_io,
                creation_sriov=request.assignments.sriov
                if request.physical_io.requested
                else (),
            )
            if self.ctx.inline:
                from hmcpctl._api_lifecycle import _creation_lookup, _submit

                creation, observations = await _create_and_stamp_lpar(
                    self.hmc,
                    system_uuid,
                    creation_request,
                    evidence=CreationEvidence(_submit, _creation_lookup),
                )
            else:
                creation, observations = await _create_and_stamp_lpar(
                    self.hmc, self.system, creation_request, attempt=attempt
                )
        except HMCTLSFingerprintError:
            raise
        except Exception as exc:
            if self.ctx.inline:
                raise
            failure = await self._create_failure(system_uuid, attempt, exc)
            if failure is None:
                raise
            raise failure from exc
        uuid = (creation.lpar or {}).get("UUID")
        if not isinstance(uuid, str) or not is_uuid(uuid):
            problem = "the create returned no partition UUID"
            if self.ctx.inline:
                raise HMCError(problem)
            raise OperationFailed(f"{problem}; {_LOOK_FIRST}")
        self.ctx.wire_partition_uuid = uuid
        self.ownership_stamped = creation.ownership_stamped
        self.warnings.extend(creation.warnings)
        steps, _ = _creation_followup(creation_request, creation, observations)
        follow_ups = [
            # Text only, bounded: an identity is at most 4 KiB (store.MAX_IDENTITY_BYTES).
            [step.step, step.status, str(step.result)[:256] if step.result else None]
            for step in steps[1:]
        ]
        return {
            "lpar_uuid": resource_uuid_key(uuid),
            "name": request.name,
            "follow_ups": follow_ups,
        }

    async def _create_failure(
        self, system_uuid: str, attempt: CreateAttempt, exc: Exception
    ) -> Exception | None:
        """What a failed create ends as, or ``None`` when its partition is listed."""
        try:
            entries = await self.hmc.list_logical_partitions(system_uuid)
        except HMCTLSFingerprintError:
            raise
        except HMCError:
            if not attempt.may_exist:
                raise
            entries = []
        if _named(entries, self.request.name):
            return None
        if attempt.may_exist:
            return OperationFailed(
                f"the outcome of the create is unknown ({type(exc).__name__}); {_LOOK_FIRST}"
            )
        return EffectNotApplied(
            f"the HMC did not create the partition ({type(exc).__name__}); "
            "no partition of the requested name exists"
        )

    async def _write_stamp(self, system_uuid: str, lpar_uuid: str) -> dict[str, Any]:
        token = self.request.caller_token
        state = await _stamp_state(
            self.hmc,
            system_uuid,
            lpar_uuid,
            self.request,
            strict=self.ctx.inline,
        )
        if state == "foreign":
            raise HMCError(f"LPAR {lpar_uuid} carries another agent's ownership stamp")
        if state == "absent":
            await stamp_created_lpar_ownership(
                self.hmc,
                system_uuid,
                self.system,
                {"Resource": {"PartitionName": self.request.name}},
                caller_token=token,
            )
            state = await _stamp_state(
                self.hmc,
                system_uuid,
                lpar_uuid,
                self.request,
                strict=self.ctx.inline,
            )
        if state != "ours":
            raise EffectNotApplied(
                f"the ownership stamp did not land on LPAR {lpar_uuid}; a stamp is required"
            )
        return {"owner": _agent(self.hmc)}

    async def _leg(
        self,
        key: str,
        target: str,
        write: Callable[[], Awaitable[Mapping[str, Any]]],
        *,
        definite: bool = False,
    ) -> Mapping[str, Any] | None:
        """Run one effect; an error pauses the run, or with *definite* an
        ``EffectNotApplied`` propagates so the run ends ``failed``."""
        # A worker can pause after proving absence. That proof expires before a retry.
        recorded = self.ctx.recorded(key)
        if (
            not self.ctx.inline
            and key in {"network", "disk", "storage", "upload", "mount"}
            and recorded is not None
            and recorded.status == "not_applied"
            and await self.ctx._classify(recorded) is not None
        ):
            raise engine.AwaitingEvidence()
        # Only the steps this leg's own write produced may replace its summary step.
        self.assignment_steps = ()
        try:
            identity = await self.ctx.effect(
                key, EFFECT_KINDS[key], self._target(key, target), write
            )
        except OperationFailed:
            raise
        except _LEG_ERRORS as exc:
            if self.ctx.inline and isinstance(exc, store.OperationRefused):
                raise
            if definite and isinstance(exc, EffectNotApplied):
                raise
            # Bounded like an engine warning, so a verbose HMC error cannot push the
            # result past store.MAX_RESULT_BYTES.
            self.steps.append(
                WorkflowStep(
                    STEP_NAMES[key],
                    "error",
                    _TLS_PROVISION_ABORTED
                    if isinstance(exc, HMCTLSFingerprintError)
                    else f"{type(exc).__name__}: {exc}"[:512],
                )
            )
            return None
        self.steps.append(WorkflowStep(STEP_NAMES[key], "ok", dict(identity)))
        return identity

    async def _legs(self, system_uuid: str, lpar_uuid: str) -> bool:
        request, hmc, lpar = (
            self.request,
            self.hmc,
            f"lpar:{resource_uuid_key(lpar_uuid)}",
        )
        storage = request.storage
        legs: list[tuple[str, str, Callable[[], Awaitable[Mapping[str, Any]]]]] = []
        if request.minimum_affinity_policy is not None:
            policy = request.minimum_affinity_policy
            legs.append(("affinity_policy", lpar, lambda: self._write_policy(policy)))
        legs.append(("network", lpar, lambda: self._write_network(lpar_uuid)))
        if storage.capacity_mib is not None:
            legs.append(
                (
                    "disk",
                    f"vios:{resource_uuid_key(storage.vios_uuid)}",
                    lambda: self._write_disk(storage.capacity_mib or 0),
                )
            )
        legs.append(("storage", lpar, lambda: self._write_storage(lpar_uuid)))
        if assignment_step_names(self._assignments()):
            legs.append(("assignments", lpar, self._write_assignments))
        for index, (key, target, write) in enumerate(legs):
            identity = await self._leg(key, target, write)
            if key == "assignments":
                self._replace_assignment_step()
            if identity is None:
                self._skip_rest(
                    *(STEP_NAMES[k] for k, _, _ in legs[index + 1 :]),
                    *self._media_steps(),
                    *self._persist_steps(),
                )
                return False
            if key == "network":
                self.change_location, warnings = await _read_change_location(
                    hmc, lpar_uuid
                )
                self.warnings.extend(warnings)
            if key == "disk":
                self.ctx.ledger_add(
                    "root_disk",
                    DISK_LEDGER,
                    *store.partition_key(system_uuid, lpar_uuid),
                    {k: identity[k] for k in ("vios_uuid", "vg_uuid", "disk_name")},
                )
        return True

    def _assignments(self) -> LparPcieAssignments:
        """The current-configuration assignments; dedicated slots go to the saved
        profile instead (ADR 0318)."""
        assignments = dataclasses.replace(self.request.assignments, dedicated=())
        if self.request.physical_io.requested:
            # The create applied these with its physical I/O.
            return dataclasses.replace(assignments, sriov=())
        return assignments

    def _media_steps(self) -> tuple[str, ...]:
        install = self.request.install
        if install is None:
            return ()
        built = ("build_media",) if install.media.mode == "built" else ()
        return (*built, *_MEDIA_STEPS)

    def _persist_steps(self) -> list[str]:
        return [
            "save_profile",
            "profile_readback",
            *self._dedicated_steps(),
            "default_profile",
        ]

    def _dedicated_steps(self) -> list[str]:
        return assignment_step_names(
            LparPcieAssignments(self.request.assignments.dedicated)
        )

    def _replace_assignment_step(self) -> None:
        if self.assignment_steps and self.steps[-1].step in _ASSIGNMENT_KEYS:
            self.steps[-1:] = list(self.assignment_steps)

    async def _assignment_target(self) -> str | MutationTarget:
        if not self.ctx.inline:
            return self.request.name
        return await self._guarded_target()

    async def _guarded_target(self) -> MutationTarget:
        from hmcpctl._api_lifecycle import mutation_target

        if self.ctx.partition is None:
            raise HMCError("No guarded partition for provisioned hardware changes.")
        system, partition = self.ctx.partition
        target = await mutation_target(
            self.hmc,
            partition,
            self.system,
            False,
            require_system=True,
            resolved_system_uuid=system,
        )
        if target.name != self.request.name:
            raise HMCError("The guarded partition no longer has its provisioned name.")
        return target

    async def _write_policy(self, policy: MinimumAffinityPolicy) -> dict[str, Any]:
        await set_minimum_affinity_policy(
            self.hmc,
            await self._assignment_target(),
            policy,
            system_name_or_uuid=self.system,
        )
        return {}

    async def _write_network(self, lpar_uuid: str) -> dict[str, Any]:
        vlan = self.request.adapters.port_vlan_id
        created = await _add_network(
            self.hmc, lpar_uuid, vlan, self.request.adapters.mac
        )
        identity = _adapter_identity(created or {})
        if identity is None:
            found = await _adapters_on_vlan(self.hmc, lpar_uuid, vlan)
            identity = _adapter_identity(found[0]) if len(found) == 1 else None
        if identity is None:
            raise HMCError(f"the adapter added to LPAR {lpar_uuid} reported no MAC")
        return identity

    async def _write_disk(self, capacity_mib: int) -> dict[str, Any]:
        storage = self.request.storage
        evidence: dict[str, Any] = {}
        if self.ctx.inline:
            from hmcpctl._api_storage_mutations import _provision_disk
            from hmcpctl._api_workflows import _bind_disk_receipt

            if self.ctx.partition is None or not storage.vg_uuid:
                raise HMCError("Missing guarded partition or disk group.")
            proof: dict[str, Any] = {}
            try:
                device_id = await _provision_disk(
                    self.hmc,
                    storage.vios_uuid,
                    storage.vg_uuid,
                    storage.storage_name,
                    capacity_mib,
                    self.ctx.partition[0],
                    proof,
                )
            except engine.AwaitingEvidence as pause:
                _bind_disk_receipt(self.ctx, pause, proof)
                raise
            evidence = {"device_id": device_id, "disk_inventory": proof}
        else:
            await _create_disk(self.hmc, storage, capacity_mib)
        return {
            "vios_uuid": resource_uuid_key(storage.vios_uuid),
            "vg_uuid": resource_uuid_key(storage.vg_uuid),
            "disk_name": storage.storage_name,
            "capacity_mib": capacity_mib,
            **evidence,
        }

    async def _write_storage(self, lpar_uuid: str) -> dict[str, Any]:
        storage = self.request.storage
        if self.ctx.inline:
            await self._map_guarded(storage, lpar_uuid)
        else:
            await _map_storage(self.hmc, storage, lpar_uuid)
        return {
            "vios_uuid": resource_uuid_key(storage.vios_uuid),
            "storage_name": storage.storage_name,
        }

    async def _map_guarded(self, storage: ProvisionStorage, lpar: str) -> None:
        from hmcpctl import _api_storage_mutations as mutations

        mutations._name(storage.storage_name)
        owner = await self._guarded_target()
        if resource_uuid_key(owner.uuid) != resource_uuid_key(lpar):
            raise HMCError("Guarded partition differs from mapping client.")
        await authorize_lpar_mutation(
            self.hmc, owner.system, owner.name, ownership_override=False
        )
        server = await mutations._server(self.hmc, storage.vios_uuid, owner.system_uuid)
        if storage.kind == "VirtualDisk":
            _, device, _ = await _observed_disk(
                self.hmc, owner.system_uuid, storage, self.ctx
            )
            if storage.capacity_mib is not None and (
                not device or device != _recorded_field(self.ctx, "disk", "device_id")
            ):
                raise HMCError(
                    "Unverified provisioned disk. Reconcile its identity before mapping."
                )
        else:
            await mutations._require_backing(
                self.hmc, server, owner.system_uuid, storage.kind, storage.storage_name
            )
        await mutations._submit_mapping(
            self.hmc, server, owner, storage.kind, storage.storage_name, None
        )

    async def _write_build(self, lpar_uuid: str) -> dict[str, Any]:
        """Run the configured build entry once and bind its result (ADR 0324).

        The runner returns or raises only once its child has been reaped, so every
        error here is a build known not to have produced bound media.
        """
        install = self.request.install
        assert install is not None
        try:
            command = self.hmc.config.iso_build_command
            if command is None:
                raise ValueError(
                    "HMC_ISO_BUILD_ENTRY is no longer configured on the server"
                )
            network = self.ctx.recorded("network")
            mac = (network.identity or {}).get("mac") if network else None
            if not isinstance(mac, str):
                raise TypeError(f"no adapter MAC is recorded for LPAR {lpar_uuid}")
            request = target_request(
                install, self.request.name, mac, self.ctx.operation_id
            )
            result = parse_result(await run_build_entry(command, request))
            binding = bind_built(
                install,
                result,
                mac,
                self.ctx.operation_id,
                self.hmc.config.iso_url_allowlist_entries,
            )
        except Exception as exc:  # every outcome here is definite (ADR 0324 D3)
            raise EffectNotApplied(
                f"the installer media was not built: {type(exc).__name__}: {exc}"
            ) from exc
        return {
            "url": binding.url,
            "iso_sha256": binding.iso_sha256,
            "iso_size": binding.iso_size,
            "manifest_sha256": result["manifest_sha256"],
            "mac": binding.mac,
        }

    async def _write_upload(
        self, binding: MediaBinding, name: str, system_uuid: str
    ) -> dict[str, Any]:
        storage = self.request.storage
        try:
            require_install_url(self.hmc, binding.url)
            group = await repository_group(self.hmc, storage.vios_uuid, system_uuid)
            await upload_iso(
                self.hmc,
                storage.vios_uuid,
                group,
                name,
                binding.url,
                system_name_or_uuid=self.system,
                expected_sha256=binding.iso_sha256,
                expected_size=binding.iso_size,
            )
        except ValueError as exc:
            # Every ValueError here is raised before the web File exists.
            raise EffectNotApplied(
                f"the installer media was not uploaded: {exc}"
            ) from exc
        return {
            "vios_uuid": resource_uuid_key(storage.vios_uuid),
            "vg_uuid": resource_uuid_key(group),
            "media_name": name,
        }

    async def _write_mount(self, lpar_uuid: str, name: str) -> dict[str, Any]:
        vios = self.request.storage.vios_uuid
        try:
            await mount_optical_media(
                self.hmc,
                vios,
                lpar_uuid,
                system_name_or_uuid=self.system,
                media_name=name,
            )
        except HMCTLSFingerprintError:
            raise
        except HMCError as exc:
            if "REST0269" in f"{exc} {exc.body or ''}":
                raise EffectNotApplied(_REST0269_MOUNT) from exc
            raise
        paths = await _media_paths(self.hmc, vios, lpar_uuid, name)
        if len(paths) != 1 or paths[0] is None:
            raise HMCError(
                f"the installer media mapping of LPAR {lpar_uuid} is not listed once "
                "with a device path"
            )
        return _mount_identity(vios, name, paths[0])

    async def _write_baseline(self, system_name: str, lpar_name: str) -> dict[str, Any]:
        """The newest reference code before power-on; a failed read changed nothing."""
        try:
            rows = await list_lpar_refcodes(self.hmc.config, system_name, lpar_name, 1)
        except (HMCCLIError, ValueError, TypeError) as exc:
            raise EffectNotApplied(
                f"the refcode baseline was not read: {type(exc).__name__}: {exc}"
            ) from exc
        return row_identity(rows[0] if rows else None)

    async def _write_boot(self, lpar_uuid: str, optical: str) -> dict[str, Any]:
        devices = await boot_devices(self.hmc, self.request, lpar_uuid, optical)
        await set_lpar_boot_order(
            self.hmc, lpar_uuid, devices, system_name_or_uuid=self.system
        )
        return {"pending_boot_string": " ".join(devices)}

    async def _write_assignments(self) -> dict[str, Any]:
        result = await apply_validated_lpar_pcie_assignments(
            self.hmc, self.system, await self._assignment_target(), self._assignments()
        )
        self.assignment_steps = result.steps
        if not result.workflow_completed:
            failed = [s.step for s in result.steps if s.status == "error"]
            raise HMCError(f"assignment steps reported errors: {', '.join(failed)}")
        return {"steps": [[s.step, s.status] for s in result.steps]}

    async def _write_dedicated(self, profile_name: str) -> dict[str, Any]:
        """Write each requested slot into the saved profile (ADR 0318)."""
        dedicated = tuple(
            dataclasses.replace(item, profile_name=profile_name)
            for item in self.request.assignments.dedicated
        )
        result = await apply_validated_lpar_pcie_assignments(
            self.hmc,
            self.system,
            await self._assignment_target(),
            LparPcieAssignments(dedicated),
        )
        self.assignment_steps = result.steps
        if not result.workflow_completed:
            failed = [s.step for s in result.steps if s.status == "error"]
            raise HMCError(f"dedicated slot steps reported errors: {', '.join(failed)}")
        return {"steps": [[s.step, s.status] for s in result.steps]}

    async def _reconcile_profile(
        self, system_uuid: str, lpar_uuid: str, name: str
    ) -> dict[str, Any]:
        """Reclassify an older not_applied row without submitting another save."""
        try:
            verdict = await profile_write.classify_named_profile(
                self.hmc, lpar_uuid, system_uuid, name, expected_profile(self.request)
            )
        except HMCTLSFingerprintError:
            raise
        except Exception as exc:
            raise HMCError(
                "profile reconciliation is unconfirmed: " + profile_failure_summary(exc)
            ) from exc
        if verdict.status != "applied":
            raise HMCError(verdict.reason or "profile save remains unresolved")
        return dict(verdict.identity or {})

    async def _write_profile(
        self, system_uuid: str, lpar_uuid: str, name: str
    ) -> dict[str, Any]:
        # #637's helper can misread a landed save (#1867), so the profile itself decides
        # (operator decision D1, 2026-11-03), including after the helper raised.
        failure: Exception | None = None
        outcome = None
        try:
            outcome = await save_current_partition_profile(
                hmc=self.hmc,
                system_name_or_uuid=self.system,
                lpar_name_or_uuid=lpar_uuid,
                name=name,
                exclusive_writer_window=True,
            )
        except HMCTLSFingerprintError:
            raise
        except Exception as exc:
            if self.ctx.inline and not isinstance(exc, HMCError):
                raise
            failure = exc
        if outcome is not None and TLS_IDENTITY_FAILURE in outcome.diagnostics:
            raise HMCTLSFingerprintError(_TLS_PROVISION_ABORTED)
        try:
            profile = await profile_write.profile_by_name(
                self.hmc, lpar_uuid, system_uuid, name
            )
        except HMCTLSFingerprintError:
            raise
        except Exception as exc:
            raise HMCError(
                "profile readback is unconfirmed: " + profile_failure_summary(exc)
            ) from exc
        if profile is None:
            if (
                outcome is not None
                and outcome.execution == "rejected"
                and outcome.job is None
            ):
                raise EffectNotApplied("the profile save was definitively rejected")
            reason = (
                ": " + profile_failure_summary(failure) if failure is not None else ""
            )
            raise HMCError(
                f"the saved profile of LPAR {lpar_uuid} is unconfirmed{reason}; "
                "reconcile the original save/job before retrying"
            ) from failure
        return {"profile_uuid": profile.uuid, "profile_name": name}

    async def _write_default(self, lpar_uuid: str, name: str) -> dict[str, Any]:
        outcome = await set_default_partition_profile(
            hmc=self.hmc,
            system_name_or_uuid=self.system,
            lpar_name_or_uuid=lpar_uuid,
            profile_selector=name,
            exclusive_writer_window=True,
        )
        if TLS_IDENTITY_FAILURE in outcome.diagnostics:
            raise HMCTLSFingerprintError(_TLS_PROVISION_ABORTED)
        if (outcome.execution, outcome.requested_change) == ("completed", "verified"):
            return {"profile_name": name}
        resource = await _partition_resource(self.hmc, lpar_uuid)
        if leaf_text(resource.get("DefaultProfileName")) == name:
            return {"profile_name": name}
        raise HMCError(
            f"the default profile of LPAR {lpar_uuid} is unconfirmed ({outcome.execution})"
        )

    async def _write_apply(self, system_uuid: str, lpar_uuid: str) -> dict[str, Any]:
        """Apply the saved profile without activation, then prove it (ADR 0331).

        A partition never activated keeps its creation profile as last activated, and
        ``hmc_reconfigure_lpar`` refuses a last-activated profile other than the
        default (ADR 0314 Decision 2).
        """
        name = profile_name_for(self.ctx.operation_id)
        resource = await _partition_resource(self.hmc, lpar_uuid)
        state = _state(resource)
        if state != "not activated":
            raise EffectNotApplied(
                f"LPAR {lpar_uuid} is {state or 'in an unread state'}, not Not "
                "Activated: its saved profile was not applied"
            )
        system_name, _ = await resolve_ssh_names(self.hmc, system_uuid, None)
        lpar_name = str(leaf_text(resource.get("PartitionName")) or "")
        if not system_name or not lpar_name:
            raise EffectNotApplied(
                f"LPAR {lpar_uuid} or its system has no name to apply by"
            )
        try:
            await apply_lpar_profile_via_cli(
                self.hmc.config, system_name, lpar_name, profile_name=name
            )
        except HMCCLIError as exc:
            if exc.remote_nonzero_completed:
                exc.args = (
                    (
                        "HMC refused the saved-profile apply; resuming deliberately retries "
                        "the same apply if the partition remains Not Activated with a "
                        "different last-activated profile. Inspect the refusal before "
                        f"resuming. {exc}"
                    ),
                )
            raise
        problem = await _applied_problem(self.hmc, self.request, lpar_uuid, name)
        if problem is not None:
            raise HMCError(f"after the apply of {name}, LPAR {lpar_uuid}: {problem}")
        return {"profile_name": name}

    async def _write_power(self, lpar_uuid: str, profile_uuid: str) -> dict[str, Any]:
        result = await _power_on(
            self.hmc,
            self.system,
            lpar_uuid,
            self.request.affinity_assessment,
            partition_profile_uuid=profile_uuid,
            warnings=self.warnings,
        )
        if isinstance(result, JobOutcome):
            if result.timed_out or result.error is not None:
                raise HMCError(
                    f"PowerOn job {result.job_id} did not succeed"
                    f"{' before its timeout' if result.timed_out else ''}"
                )
            return {"job_id": result.job_id}
        return {"job_id": job_identifier(result) if result else None}


def provision_body(
    system: str,
    request: ProvisionRequest,
    client_factory: ClientFactory = open_client,
    *,
    wait_seconds: int = 0,
) -> engine.Body:
    """The operation body for one ``hmc_provision_lpar`` call; a boot waits for
    refcodes up to *wait_seconds*, the call's own (ADR 0326 Decision 5)."""

    async def body(ctx: OperationContext) -> BodyResult:
        async with client_factory(ctx.connection, ctx.host) as hmc:
            return await _Run(ctx, hmc, system, request, wait_seconds).execute()

    return body


async def _observed_disk(
    hmc: HMCClient,
    system: str,
    storage: ProvisionStorage,
    ctx: OperationContext,
    effect: EffectRecord | None = None,
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Bind an unconfirmed disk to one observed name, group, size and device."""
    from hmcpctl._api_storage_mutations import _collection, _disk_snapshot
    from hmcpctl.operations.storage.resources import group_inventory

    groups = await group_inventory(hmc, storage.vios_uuid, system)
    matches = [
        (resource_uuid_key(row["UUID"]), disk)
        for row in groups
        for disk in _collection(row)
        if disk.name == storage.storage_name
    ]
    if len(matches) != 1:
        raise HMCError("cannot identify one matching root disk")
    group, disk = matches[0]
    if storage.vg_uuid and group != resource_uuid_key(storage.vg_uuid):
        raise HMCError("root disk belongs to a different group")
    if storage.capacity_mib is not None and disk.capacity_mib != storage.capacity_mib:
        raise HMCError("root disk capacity differs from the request")
    updated = None
    if storage.capacity_mib is not None:
        effect = effect or ctx.recorded("disk")
        if effect is None:
            raise HMCError("Missing disk effect. Reconcile the journal.")
        evidence = effect.identity or {}
        updated = _disk_snapshot(
            groups, group, created=disk.name, proof=evidence.get("disk_inventory")
        )
        if effect.status == "applied":
            if evidence.get("device_id") != disk.unique_device_id:
                raise HMCError(
                    "Provisioned disk identity changed. Reconcile the group."
                )
            ctx._retain_evidence(effect, "disk_inventory", updated)
    return group, disk.unique_device_id, updated


async def _checked_mapping(
    hmc: HMCClient,
    ctx: OperationContext,
    storage: ProvisionStorage,
    lpar: str,
    *,
    rows: Sequence[dict[str, Any]] | None = None,
) -> bool:
    from hmcpctl._api_storage_mutations import scoped_mappings
    from hmcpctl.client.client_storage import mapping_lpar_uuid
    from hmcpctl.client.volume_group_lifecycle import _backings

    if ctx.partition is None or resource_uuid_key(
        ctx.partition[1]
    ) != resource_uuid_key(lpar):
        return False
    system = ctx.partition[0]
    vios = storage.vios_uuid
    if rows is None:
        rows = await scoped_mappings(hmc, vios, system=system)
    matches = [
        (row, claim)
        for row in rows
        for kind, name, _, claim in _backings([row], {}, vios)
        if kind == storage.kind and name == storage.storage_name
    ]
    if (
        len(matches) != 1
        or not (client := mapping_lpar_uuid(matches[0][0]))
        or resource_uuid_key(client) != resource_uuid_key(lpar)
    ):
        return False
    if storage.kind == "VirtualDisk":
        group, device, _ = await _observed_disk(hmc, system, storage, ctx)
        prior = _recorded_field(ctx, "disk", "device_id")
        if prior is not None and device != prior:
            return False
        claim = matches[0][1]
        if (
            not isinstance(linked := claim.get("group"), str)
            or not is_uuid(linked)
            or resource_uuid_key(linked) != group
            or claim.get("UniqueDeviceID") != device
        ):
            return False
    return True


def _confirmed_disk(
    effect: EffectRecord, storage: ProvisionStorage, device: str
) -> bool:
    evidence = effect.identity or {}
    if effect.status in ("applied", "intended"):
        return evidence.get("device_id") == device
    # The caller's job check requires a successful completion for a disk creation.
    prefix = "/rest/api/uom/VirtualIOServer/"
    path = str(evidence.get("submitted_path"))
    server, _, group = path.removeprefix(prefix).partition("/VolumeGroup/")
    return (
        bool(evidence.get("job_id"))
        and path == f"{prefix}{server}/VolumeGroup/{group}"
        and is_uuid(server)
        and is_uuid(group)
        and storage.vg_uuid is not None
        and resource_uuid_key(server) == resource_uuid_key(storage.vios_uuid)
        and resource_uuid_key(group) == resource_uuid_key(storage.vg_uuid)
    )


def provision_classifiers(
    request: ProvisionRequest,
    client_factory: ClientFactory = open_client,
    *,
    partition_absent: bool = False,
) -> Mapping[str, engine.Classifier]:
    """The live checks for provision's effects (ADR 0313 Decision 3).

    *partition_absent* is the caller's statement, for this call only, that an open
    create left no partition (ADR 0559).
    """

    async def create(ctx: OperationContext, effect: EffectRecord) -> Classification:
        async with client_factory(ctx.connection, ctx.host) as hmc:
            system = await resolve_system_uuid(
                hmc, ctx.arguments["system_name_or_uuid"]
            )
            system_uuid = _bound_target(ctx, request, effect, system)
            if system_uuid is None:
                return Classification("needs_attention")
            found = _named(await hmc.list_logical_partitions(system_uuid), request.name)
            if not found:
                if not partition_absent:
                    return Classification("needs_attention", reason=_CONFIRM_ABSENT)
                return Classification("not_applied", this_run_only=True)
            if len(found) > 1:
                return Classification(
                    "needs_attention", reason="several partitions match"
                )
            observed = found[0].get("UUID")
            partition_key = (
                resource_uuid_key(observed)
                if isinstance(observed, str) and is_uuid(observed)
                else None
            )
            if ctx.partition and resource_uuid_key(ctx.partition[1]) != partition_key:
                return Classification("needs_attention")
            owner = lpar_ownership_entry(found[0])["owner"]
            agent = _agent(hmc)
        if request.physical_io.requested:
            reason = f"LPAR {partition_key} exists; its physical I/O follow-up cannot be verified"
        elif owner not in (None, agent):
            reason = f"LPAR {partition_key} carries another agent's ownership stamp"
        elif not partition_key or store.ledgered_elsewhere(
            PARTITION_LEDGER,
            system_uuid,
            {"lpar_uuid": partition_key},
            exclude_operation_id=ctx.operation_id,
        ):
            reason = f"LPAR {partition_key or '?'} belongs to another operation"
        else:
            ctx.wire_partition_uuid = observed
            identity = {
                "lpar_uuid": partition_key,
                "name": request.name,
                "resumed": True,
            }
            return Classification("applied", identity)
        return Classification(
            "needs_attention", reason=f"{reason}; inspect, then abandon"
        )

    async def stamp(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar = _bound_target(ctx, request, effect)
        if ctx.partition is None or lpar is None:
            return Classification("needs_attention", reason="no guarded partition")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            state = await _stamp_state(
                hmc,
                ctx.partition[0],
                lpar,
                request,
                strict=ctx.inline,
            )
            agent = _agent(hmc)
        if state == "ours":
            return Classification("applied", {"owner": agent})
        if state == "absent":
            return Classification("not_applied")
        return Classification(
            "needs_attention", reason="another agent's stamp is present"
        )

    async def network(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar = _bound_target(ctx, request, effect)
        if lpar is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            found = await _adapters_on_vlan(hmc, lpar, request.adapters.port_vlan_id)
        if not found:
            return Classification("not_applied")
        identity = _adapter_identity(found[0]) if len(found) == 1 else None
        if identity is None:
            return Classification(
                "needs_attention",
                reason="the VLAN's adapters are ambiguous or lack a MAC",
            )
        pinned = request.adapters.mac
        if pinned is not None and identity["mac"] != pinned:
            return Classification(
                "needs_attention", reason="the adapter's MAC is not adapters.mac"
            )
        return Classification("applied", identity)

    async def disk(ctx: OperationContext, effect: EffectRecord) -> Classification:
        storage = request.storage
        server = _bound_target(ctx, request, effect)
        if server is None:
            return Classification("needs_attention")
        group_key = resource_uuid_key(storage.vg_uuid)
        device = None
        proof = None
        async with client_factory(ctx.connection, ctx.host) as hmc:
            if ctx.inline:
                if ctx.partition is None:
                    return Classification("needs_attention")
                _, device, proof = await _observed_disk(
                    hmc, ctx.partition[0], storage, ctx, effect
                )
                if not device or not _confirmed_disk(effect, storage, device):
                    return Classification("needs_attention")
            else:
                present = await _worker_disk_present(hmc, server, storage)
                if present is None:
                    return Classification(
                        "needs_attention", reason="the volume group is unreadable"
                    )
                if not present:
                    return Classification("not_applied")
        identity: dict[str, Any] = {
            "vios_uuid": resource_uuid_key(storage.vios_uuid),
            "vg_uuid": group_key,
            "disk_name": storage.storage_name,
        }
        system_uuid = ctx.partition[0] if ctx.partition else ""
        if not system_uuid or store.ledgered_elsewhere(
            DISK_LEDGER, system_uuid, identity, exclude_operation_id=ctx.operation_id
        ):
            return Classification(
                "needs_attention", reason="the disk belongs to another operation"
            )
        if device is not None:
            identity["device_id"] = device
            identity["disk_inventory"] = proof
        return Classification(
            "applied", {**identity, "capacity_mib": storage.capacity_mib}
        )

    async def mapping(ctx: OperationContext, effect: EffectRecord) -> Classification:
        storage = request.storage
        lpar = _bound_target(ctx, request, effect)
        if lpar is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            mapped = (
                await _checked_mapping(hmc, ctx, storage, lpar)
                if ctx.inline
                else bool(await _root_mappings(hmc, request, lpar))
            )
        if mapped:
            identity = {
                "vios_uuid": resource_uuid_key(storage.vios_uuid),
                "storage_name": storage.storage_name,
            }
            return Classification("applied", identity)
        return Classification("not_applied")

    async def power_on(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar = _bound_target(ctx, request, effect)
        if lpar is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            resource = await _partition_resource(hmc, lpar)
        state = _state(resource)
        if state not in ACTIVATED_STATES:
            return Classification(
                "needs_attention",
                reason="a power-on job may still be queued, so it is not resubmitted",
            )
        if leaf_text(resource.get("LastActivatedProfile")) != profile_name_for(
            ctx.operation_id
        ):
            return Classification(
                "needs_attention",
                reason="the partition is active from another profile; inspect, then abandon",
            )
        return Classification("applied", {"job_id": None})

    async def apply_saved(
        ctx: OperationContext, effect: EffectRecord
    ) -> Classification:
        name, lpar_uuid = (
            profile_name_for(ctx.operation_id),
            _bound_target(ctx, request, effect),
        )
        if lpar_uuid is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            resource = await _partition_resource(hmc, lpar_uuid)
            if leaf_text(resource.get("LastActivatedProfile")) == name:
                problem = await _applied_problem(hmc, request, lpar_uuid, name)
                if problem is None:
                    return Classification("applied", {"profile_name": name})
                return Classification(
                    "needs_attention", reason=f"after the apply, {problem}"
                )
        state = _state(resource)
        if state != "not activated":
            return Classification(
                "needs_attention",
                reason=f"the partition is {state or 'in an unread state'} and its saved "
                "profile is not last-activated; inspect, then abandon",
            )
        return Classification("not_applied")

    async def default_profile(
        ctx: OperationContext, effect: EffectRecord
    ) -> Classification:
        name = profile_name_for(ctx.operation_id)
        lpar = _bound_target(ctx, request, effect)
        if lpar is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            resource = await _partition_resource(hmc, lpar)
        if leaf_text(resource.get("DefaultProfileName")) == name:
            return Classification("applied", {"profile_name": name})
        return Classification("not_applied")

    async def build(_ctx: OperationContext, _effect: EffectRecord) -> Classification:
        return Classification("needs_attention", reason=_BUILD_INTERRUPTED)

    async def upload(ctx: OperationContext, effect: EffectRecord) -> Classification:
        vios, name = request.storage.vios_uuid, media_name_for(ctx.operation_id)
        if _bound_target(ctx, request, effect) is None or ctx.partition is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            try:
                group = await repository_group(hmc, vios, ctx.partition[0])
            except ValueError:
                return Classification(
                    "needs_attention", reason="the media repository is not one group"
                )
            count = await _uploaded_image_count(hmc, vios, group, name)
        if count > 1:
            return Classification("needs_attention")
        if count:
            identity = {
                "vios_uuid": resource_uuid_key(vios),
                "vg_uuid": resource_uuid_key(group),
                "media_name": name,
            }
            return Classification("applied", identity)
        return Classification("not_applied")

    async def mount(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar = _bound_target(ctx, request, effect)
        if lpar is None:
            return Classification("needs_attention")
        vios, name = request.storage.vios_uuid, media_name_for(ctx.operation_id)
        async with client_factory(ctx.connection, ctx.host) as hmc:
            paths = await _media_paths(hmc, vios, lpar, name)
        if not paths:
            return Classification("not_applied")
        if len(paths) > 1 or paths[0] is None:
            return Classification(
                "needs_attention",
                reason="the media's mappings are several or list no device path",
            )
        return Classification("applied", _mount_identity(vios, name, paths[0]))

    async def baseline(ctx: OperationContext, effect: EffectRecord) -> Classification:
        # An unsettled read may be repeated only before PowerOn intent (ADR 0326 D3).
        if _bound_target(ctx, request, effect) is None:
            return Classification("needs_attention")
        if not ctx.inline:
            return Classification("not_applied")
        if ctx.recorded("power_on") is not None:
            return Classification("needs_attention")
        return Classification("not_applied", retry_read=True)

    async def boot_order(ctx: OperationContext, effect: EffectRecord) -> Classification:
        mount = ctx.recorded("mount")
        optical = (mount.identity or {}).get("device_path") if mount else None
        if not optical or ctx.partition is None:
            return Classification(
                "needs_attention", reason="no mounted media is recorded"
            )
        lpar_uuid = _bound_target(ctx, request, effect)
        if lpar_uuid is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            devices = await boot_devices(hmc, request, lpar_uuid, str(optical))
            observed = await read_lpar_boot_order(
                hmc, lpar_uuid, system_name_or_uuid=ctx.partition[0]
            )
        wanted = " ".join(devices)
        if observed["pending_boot_string"] == wanted:
            return Classification("applied", {"pending_boot_string": wanted})
        return Classification("not_applied")

    expected = expected_profile(request)
    check_profile = profile_write.profile_write_classifier(
        lambda _ctx, _effect: (expected, expected), client_factory
    )

    async def profile(ctx: OperationContext, effect: EffectRecord) -> Classification:
        if _bound_target(ctx, request, effect) is None:
            return Classification("needs_attention")
        return await check_profile(ctx, effect)

    return {
        EFFECT_KINDS["create"]: create,
        EFFECT_KINDS["stamp"]: stamp,
        EFFECT_KINDS["network"]: network,
        EFFECT_KINDS["disk"]: disk,
        EFFECT_KINDS["storage"]: mapping,
        EFFECT_KINDS["profile"]: profile,
        EFFECT_KINDS["default_profile"]: default_profile,
        EFFECT_KINDS["power_on"]: power_on,
        EFFECT_KINDS["apply_saved"]: apply_saved,
        EFFECT_KINDS["build"]: build,
        EFFECT_KINDS["upload"]: upload,
        EFFECT_KINDS["mount"]: mount,
        EFFECT_KINDS["boot_order"]: boot_order,
        EFFECT_KINDS["refcode_baseline"]: baseline,
    }


def _agrees(result: ProvisionResult, record: OperationRecord) -> bool:
    """Whether *result*'s steps match the journal: a pause the body did not return
    (a failed run, or a reconcile pause after progress) keeps an older result."""
    steps = {step.step: step for step in reversed(result.steps)}
    for effect in record.effects:
        step = steps.get(STEP_NAMES.get(effect.key, effect.key))
        if effect.key in _ASSIGNMENT_KEYS and step is None:
            continue  # reported as its per-assignment steps
        if step is None or (step.status == "ok") != (effect.status == "applied"):
            return False
    return True


def result_from_record(record: OperationRecord) -> ProvisionResult:
    """The tool result: the body's own result where it agrees with the journal, else
    one rebuilt from the effects (ADR 0313 Decision 2)."""
    finished = ("configured", "ready_to_boot", "boot_started")
    if record.result and record.outcome in (*finished, "needs_attention", "failed"):
        result = _RESULT.validate_python(record.result)
        if record.outcome in finished or (
            not result.workflow_completed and _agrees(result, record)
        ):
            # A pause the engine added (an open effect, a classifier's reason) is why
            # the operation stopped, so it joins the body's own warnings.
            warnings = tuple(dict.fromkeys((*result.warnings, *record.warnings)))
            return dataclasses.replace(result, warnings=warnings, operation=record)
    effects = {effect.key: effect for effect in record.effects}

    def applied(key: str) -> bool | None:
        effect = effects.get(key)
        if effect is None or effect.status == "not_applied":
            return False
        return True if effect.status == "applied" else None

    create = effects.get("create")
    lpar_uuid = ((create.identity or {}).get("lpar_uuid") if create else None) or (
        record.partition_uuid
    )
    return ProvisionResult(
        resource_created=applied("create"),
        workflow_completed=False,
        lpar_uuid=lpar_uuid,
        dry_run=False,
        ownership_stamped=applied("stamp") if "stamp" in effects else None,
        steps=tuple(
            WorkflowStep(
                STEP_NAMES.get(effect.key, effect.key),
                "ok" if effect.status == "applied" else "error",
                effect.identity,
            )
            for effect in record.effects
            # A write still in flight has no outcome to report yet.
            if record.state != "running" or effect.status in ("applied", "not_applied")
        ),
        warnings=record.warnings,
        operation=record,
    )
