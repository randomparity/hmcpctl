"""Volume groups, disks and virtual SCSI mappings."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_storage import (
    PartitionSize,
    SizeGrowth,
    mapping_lpar_uuid,
    storage_mapping_id,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.operations.lpar.ownership import resolve_and_authorize_lpar_mutation
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation, read_change_location

from ...documents.storage import StorageKind, named_storage_children, storage_items
from ...errors import HMCError
from ...jobs import JobOutcome, job_identifier, job_outcome
from ...resource_identity import (
    is_uuid,
    resolve_lpar_uuid,
    resolve_system_name,
    resolve_vios_uuid,
)
from ...ssh.transport import run_hmc_command
from ...xmlutil import leaf_text

__all__ = [
    "DiskGrowthResult",
    "StorageMapping",
    "StorageMutationResult",
    "VolumeGroup",
    "create_virtual_disk",
    "create_volume_group",
    "delete_virtual_disk",
    "detach_storage_mapping",
    "extend_virtual_disk",
    "list_storage_mappings",
    "list_volume_groups",
    "map_storage",
]


@dataclass(frozen=True)
class StorageMutationResult:
    """Storage facts and diagnostic payload, without extra HMC requests."""

    raw: Any
    job: JobOutcome | None = None
    lpar_uuid: str | None = None
    change_location: ChangeLocation | None = None
    resource: Mapping[str, Any] | None = None

    @classmethod
    def from_raw(
        cls,
        raw: Any,
        *,
        lpar_uuid: str | None = None,
        change_location: ChangeLocation | None = None,
    ) -> StorageMutationResult:
        source = raw if isinstance(raw, dict) else None
        resource = source.get("Resource", source) if isinstance(source, dict) else None
        entry = (
            source
            if isinstance(source, dict) and "Resource" in source
            else {"Resource": resource}
        )
        is_job = isinstance(resource, dict) and (
            "JobID" in resource or "Status" in resource
        )
        job = job_outcome("", entry) if is_job and job_identifier(entry) else None
        return cls(
            raw,
            job,
            lpar_uuid,
            change_location,
            resource if isinstance(resource, Mapping) else None,
        )


@dataclass(frozen=True)
class VolumeGroup:
    """Stable inventory projection for one VIOS volume group."""

    uuid: str
    name: str
    capacity_gib: float | None
    free_space_gib: float | None
    free_space_diagnostic: str | None


@dataclass(frozen=True)
class StorageMapping:
    """Stable inventory projection for one virtual SCSI mapping.

    ``id`` is the ``<server adapter>/<target device>`` identity (ADR 0168), or None
    when the HMC reports too little to identify the mapping.
    """

    id: str | None
    lpar_uuid: str | None
    backing_kind: str | None
    backing_name: str | None


def _resource(entry: Mapping[str, Any], operation: str) -> Mapping[str, Any]:
    resource = entry.get("Resource", entry)
    if not isinstance(resource, Mapping):
        raise HMCError(f"{operation} returned a resource with an invalid shape")
    return resource


def _required_text(resource: Mapping[str, Any], field: str, operation: str) -> str:
    value = leaf_text(resource.get(field))
    if isinstance(value, str) and value:
        return value
    raise HMCError(f"{operation} returned no usable {field}")


#: A plain non-negative decimal, optionally with a fractional part. Deliberately
#: ASCII-only and narrower than `float()`: it admits neither a sign, exponent,
#: nor the `nan`/`inf` literals, none of which name a storage quantity.
#:
#: The widths are bounded because parsing an unbounded digit string goes wrong at
#: some length either way — `int()` raises past CPython's 4300-digit conversion
#: limit, `float()` saturates to an `inf` that `json.dumps` emits as invalid JSON.
#: 10**20 MiB exceeds any real storage quantity, so anything wider is malformed
#: input and takes the same `HMCError` as any other malformed value.
_DECIMAL_TEXT = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,10})?\Z")


def _optional_number(
    resource: Mapping[str, Any], field: str, operation: str
) -> float | None:
    """Read an optional storage quantity the HMC may report with a fraction.

    The HMC reports volume-group capacity as a decimal string, and on some
    hardware that string carries a fractional part, so a whole-number-only rule
    rejects a well-formed reply. An integral value is returned as `int` so
    rendered output gains no `.0` suffix.
    """
    value = leaf_text(resource.get(field))
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and _DECIMAL_TEXT.match(value):
        whole, _, fraction = value.partition(".")
        # Route any integral value through int() rather than float(), in either
        # spelling: int is exact across the admitted width, where float() starts
        # losing digits above 2**53 and would make "…93" and "…93.0" differ.
        if not fraction.strip("0"):
            return int(whole)
        return float(value)
    raise HMCError(f"{operation} returned an invalid {field}")


def volume_group(entry: Mapping[str, Any]) -> VolumeGroup:
    operation = "list_volume_groups"
    resource = _resource(entry, operation)
    uuid = entry.get("UUID")
    if not isinstance(uuid, str) or not uuid:
        raise HMCError(f"{operation} returned no usable UUID")
    capacity_gib = _optional_number(resource, "GroupCapacity", operation)
    free_space_gib = _optional_number(resource, "FreeSpace", operation)
    diagnostic = None
    if (
        capacity_gib is not None
        and free_space_gib is not None
        and free_space_gib > capacity_gib
    ):
        free_space_gib = None
        diagnostic = "free_space_exceeds_capacity"
    return VolumeGroup(
        uuid=uuid,
        name=_required_text(resource, "GroupName", operation),
        capacity_gib=capacity_gib,
        free_space_gib=free_space_gib,
        free_space_diagnostic=diagnostic,
    )


def storage_mapping(entry: Mapping[str, Any]) -> StorageMapping:
    operation = "list_storage_mappings"
    resource = _resource(entry, operation)
    mapping_id = storage_mapping_id(resource)
    lpar_uuid = mapping_lpar_uuid(resource)
    storage = resource.get("Storage")
    backing = storage if isinstance(storage, Mapping) else {}
    for kind in ("VirtualDisk", "PhysicalVolume", "VirtualOpticalMedia"):
        candidate = backing.get(kind)
        if isinstance(candidate, Mapping):
            name = (
                candidate.get("DiskName")
                or candidate.get("VolumeName")
                or candidate.get("MediaName")
            )
            return StorageMapping(
                mapping_id, lpar_uuid, kind, name if isinstance(name, str) else None
            )
    return StorageMapping(mapping_id, lpar_uuid, None, None)


def virtual_disk_names(group: Mapping[str, Any]) -> set[str]:
    """Only an observed disk inventory can establish that a disk is absent."""
    resource = _resource(group, "list_volume_groups")
    if "VirtualDisks" not in resource:
        raise HMCError(
            "VirtualDisks unavailable. Refresh the volume group before checking disk names."
        )
    return set(
        named_storage_children(resource["VirtualDisks"], "VirtualDisk", "DiskName")
    )


async def storage_partition(
    hmc: HMCClient, selector: str, system: str | None, *, vios: bool
) -> tuple[str, str | None, int | None]:
    """Keep a selected partition's scope and numeric identity for grouped reads."""
    from hmcpctl._api_inventory import _select_partition
    from hmcpctl.client.inventory import number
    from hmcpctl.client.volume_group_inventory import _UOM
    from hmcpctl.resource_identity import ResourceNotFoundError, guard_partition

    kind = "VirtualIOServer" if vios else "LogicalPartition"
    numeric = None
    if not selector.strip():
        raise ValueError(f"Provide a {kind} name or UUID.")
    if system is None and is_uuid(selector):
        uuid = selector
    else:
        item = await _select_partition(hmc, selector, system, kind=kind)
        if not item or not item[0].uuid:
            raise ResourceNotFoundError(
                kind,
                selector,
                f"No identified {kind} named {selector!r}. Check inventory.",
            )
        summary, node = item
        uuid, system = item[0].uuid, summary.system_uuid
        if node.find(_UOM + "PartitionID") is not None:
            try:
                numeric = number(node, "PartitionID")
            except ValueError as exc:
                raise HMCError(
                    "Invalid selected PartitionID. Refresh inventory."
                ) from exc
    if not vios:
        guard_partition(uuid)
    return uuid, system, numeric


async def media_vios(
    hmc: HMCClient, vios: str, system: str | None
) -> tuple[str, str | None]:
    """Resolve a media operation's VIOS without dropping the observed system."""
    from hmcpctl._api_inventory import _scope

    uuid, scope, _ = await storage_partition(
        hmc, vios, await _scope(hmc, system), vios=True
    )
    return uuid, scope


async def group_inventory(
    hmc: HMCClient, vios: str, system: str | None
) -> list[dict[str, Any]]:
    from hmcpctl._api_inventory import _scope
    from hmcpctl.client.inventory import group_system

    uuid, scope, _ = await storage_partition(
        hmc, vios, await _scope(hmc, system), vios=True
    )
    rows = await hmc.list_volume_groups(uuid)
    group_system(rows, scope)
    return rows


async def list_volume_groups(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
) -> list[VolumeGroup]:
    """List volume groups on a VIOS.

    Raises:
        ResourceNotFoundError: If the VIOS or optional managed-system selector cannot
            be resolved.
        HMCError: If the HMC request fails or returns an invalid resource shape.
    """
    entries = await group_inventory(hmc, vios_name_or_uuid, system_name_or_uuid)
    return [volume_group(entry) for entry in entries]


async def resolve_volume_group_uuid(hmc: HMCClient, vios_uuid: str, value: str) -> str:
    """Resolve one complete VG identity from the selected VIOS's inventory."""
    uuid, _, _ = await selected_group(hmc, vios_uuid, value)
    return uuid


async def selected_group(
    hmc: HMCClient, vios_uuid: str, value: str, scope: str | None = None
) -> tuple[str, list[dict[str, Any]], str | None]:
    from hmcpctl.client.inventory import group_system

    rows = await hmc.list_volume_groups(vios_uuid)
    system = group_system(rows, scope)
    uuid_selector = is_uuid(value)
    candidates = []
    matches = []
    incomplete = False
    for entry in rows:
        resource = entry.get("Resource", entry)
        name = (
            leaf_text(resource.get("GroupName"))
            if isinstance(resource, Mapping)
            else None
        )
        uuid = entry.get("UUID")
        if not isinstance(uuid, str):
            uuid = ""
        valid_uuid = is_uuid(uuid)
        candidates.append(f"{name!r} ({uuid!r})")
        if uuid_selector:
            incomplete |= not valid_uuid
            matched = valid_uuid and resource_uuid_key(uuid) == resource_uuid_key(value)
        else:
            incomplete |= not isinstance(name, str) or not name
            matched = name == value
        if matched:
            incomplete |= not valid_uuid
            matches.append(uuid)
    if incomplete or len(matches) != 1:
        if incomplete:
            reason = "incomplete identity"
        elif matches:
            reason = "ambiguous"
        else:
            reason = "not found"
        raise ValueError(
            f"VolumeGroup {value!r} on VIOS {vios_uuid!r}: {reason}. "
            f"Candidates: {', '.join(candidates) or 'none'}. "
            f"Inspect with storage list-vgs {vios_uuid}."
        )
    return matches[0], rows, system


async def create_volume_group(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    name: str,
    physical_volumes: list[str],
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Create a volume group from the selected physical volumes.

    Raises:
        ValueError: If a physical volume is not listed or not reported available by
            the VIOS, a volume group holds it, or it backs a virtual SCSI mapping on
            the VIOS (ADR 0405). Nothing is written.
        ResourceNotFoundError: If the VIOS or optional managed-system selector cannot
            be resolved.
        HMCError: If a guarded read fails or disagrees, or the HMC rejects the
            creation request or it cannot be completed.
    """
    return StorageMutationResult.from_raw(
        await hmc.create_volume_group(
            await resolve_vios_uuid(
                hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
            ),
            name,
            physical_volumes,
        )
    )


async def create_virtual_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    name: str,
    capacity_mib: int,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Create a virtual disk of ``capacity_mib`` in a volume group.

    ``vg_uuid`` accepts a volume-group name or UUID on the selected VIOS.

    Raises:
        ValueError: If the volume-group selector is missing or ambiguous, or
            its inventory contains incomplete identities.
        ResourceNotFoundError: If the VIOS or optional managed-system selector cannot
            be resolved.
        HMCError: If the HMC rejects the creation request or it cannot be completed.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    vg_uuid = await resolve_volume_group_uuid(hmc, vios_uuid, vg_uuid)
    return StorageMutationResult.from_raw(
        await hmc.create_virtual_disk(
            vios_uuid,
            vg_uuid,
            name,
            capacity_mib,
        )
    )


def _mapping_href(resource: dict[str, Any]) -> str:
    attrs = resource.get("@attrs", {})
    if not isinstance(attrs, dict):
        raise HMCError("Invalid mapped disk link attributes")
    if "href" in resource and "href" in attrs:
        raise ValueError("Mapped disk has conflicting link fields")
    href = attrs.get("href", resource.get("href", ""))
    if not isinstance(href, str) or (href and not href.isprintable()):
        raise ValueError("Invalid UUID link on mapped disk")
    return href


def _maps_disk(backing: dict[str, Any], vg_uuid: str, disk_name: str) -> bool:
    """V10R3 may supply only an inline DiskName (#936). Reconcile both forms."""
    link = _mapping_href(backing)
    head, separator, name = urlparse(link).path.rstrip("/").rpartition("/VirtualDisk/")
    inline = leaf_text(backing.get("DiskName"))
    if inline != disk_name and (not separator or name != disk_name):
        return False
    if (separator and name != disk_name) or (inline and inline != disk_name):
        raise ValueError("Mapped disk has conflicting names")

    groups = set()
    _, scoped, group = head.rpartition("/VolumeGroup/")
    if scoped:
        groups.add(resource_uuid_key(group))
    if "VolumeGroup" in backing:
        volume_group = backing["VolumeGroup"]
        if not isinstance(volume_group, dict):
            raise ValueError("Missing or repeated VolumeGroup link on mapped disk")
        prefix, _, ident = _mapping_href(volume_group).rstrip("/").rpartition("/")
        if not prefix.lower().endswith("/volumegroup"):
            raise ValueError("Invalid VolumeGroup UUID link on mapped disk")
        groups.add(resource_uuid_key(ident))
    if len(groups) > 1:
        raise ValueError("Mapped disk has conflicting VolumeGroup UUIDs")
    return not groups or resource_uuid_key(vg_uuid) in groups


def disk_mappings(
    mappings: list[dict[str, Any]], vg_uuid: str, disk_name: str
) -> list[dict[str, Any]]:
    """The VIOS mappings whose backing storage is the named virtual disk.

    The mappings are already scoped to one VIOS. A link must end in exactly
    *disk_name* (``lv1`` never matches ``lv10``) and any VolumeGroup it names
    must be *vg_uuid*.
    """
    found = []
    for mapping in mappings:
        storage = mapping.get("Storage")
        backing_storage = (
            storage.get("VirtualDisk") if isinstance(storage, dict) else None
        )
        if isinstance(backing_storage, dict) and _maps_disk(
            backing_storage, vg_uuid, disk_name
        ):
            found.append(mapping)
    return found


async def delete_virtual_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    disk_name: str,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Delete a Virtual Disk from a Volume Group.

    ``vg_uuid`` accepts a volume-group name or UUID on the selected VIOS.

    Validates that the disk is not mapped to any LPAR before deletion.

    Args:
        hmc: HMC client instance.
        system_name_or_uuid: Optional managed-system name or UUID used to scope
            a VIOS name.
        vios_name_or_uuid: VIOS partition name or UUID.
        vg_uuid: Volume Group name or UUID identifying the group containing the disk.
        disk_name: Name of the Virtual Disk to delete.

    Returns:
        A mutation result whose raw value is the parsed HMC response entry from
        the VolumeGroup update, or ``None`` when no resource entry is returned.

    Raises:
        ResourceNotFoundError: If the VIOS or optional managed-system selector
            cannot be resolved.
        ValueError: If the volume-group selector is missing or ambiguous, or
            its inventory contains incomplete identities.
        HMCError: If the disk is mapped to an LPAR or deletion fails.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    vg_uuid = await resolve_volume_group_uuid(hmc, vios_uuid, vg_uuid)
    mappings = await hmc.list_storage_mappings(vios_uuid)
    for mapping in disk_mappings(mappings, vg_uuid, disk_name):
        lpar = mapping.get("AssociatedLogicalPartition", {})
        lpar_name = lpar.get("PartitionName", lpar.get("href", "unknown"))
        raise HMCError(
            f"Cannot delete virtual disk {disk_name!r}: it is mapped to "
            f"LPAR {lpar_name!r}. Use detach_storage_mapping first to "
            "remove the mapping."
        )

    return StorageMutationResult.from_raw(
        await hmc.delete_virtual_disk(vios_uuid, vg_uuid, disk_name)
    )


async def map_storage(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    kind: StorageKind,
    storage_name: str,
    target: str | None = None,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Authorize an LPAR and map VIOS storage to it.

    Raises:
        ResourceNotFoundError: If a supplied VIOS, LPAR, or managed-system selector
            cannot be resolved.
        PermissionError: If the LPAR ownership authorization rejects the mutation.
        ValueError: If selector scope cannot be verified.
        HMCError: If the HMC rejects the mapping request or it cannot be completed.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    lpar_uuid = await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    location = await read_change_location(hmc, lpar_uuid)
    resource = await hmc.map_storage_to_lpar(
        vios_uuid, kind, storage_name, lpar_uuid, target
    )
    return StorageMutationResult.from_raw(
        resource,
        lpar_uuid=lpar_uuid,
        change_location=location,
    )


async def list_storage_mappings(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
) -> list[StorageMapping]:
    """List VirtualSCSIMappings on a VIOS, optionally scoped to an LPAR.

    Returns mappings with backing storage details and client LPAR information.
    Use lpar to scope mappings to a single partition by name or UUID.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    lpar_uuid = None
    if lpar_name_or_uuid:
        lpar_uuid = await resolve_lpar_uuid(
            hmc, lpar_name_or_uuid, system_name_or_uuid=system_name_or_uuid
        )
    return [
        storage_mapping(entry)
        for entry in await hmc.list_storage_mappings(vios_uuid, lpar_uuid)
    ]


async def detach_storage_mapping(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    mapping_id: str,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Authorize the mapped LPAR, then detach its VirtualSCSIMapping.

    ``mapping_id`` is the exact ``<server adapter>/<target device>`` identity
    (for example ``vhost0/vtscsi0``) returned by ``list_storage_mappings``.

    Raises:
        ResourceNotFoundError: If the VIOS or optional managed-system selector cannot
            be resolved.
        PermissionError: If the mapped LPAR ownership authorization rejects the
            mutation.
        ValueError: If the mapping or its client-LPAR identity cannot be verified.
        HMCError: If the HMC request fails.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    matches = [
        item
        for item in await hmc.list_storage_mappings(vios_uuid)
        if storage_mapping_id(item) == mapping_id
    ]
    if not matches:
        raise ValueError(
            f"Storage mapping {mapping_id!r} was not found on VIOS {vios_name_or_uuid!r}"
        )
    if len(matches) > 1:
        raise ValueError(
            f"Storage mapping {mapping_id!r} is ambiguous on VIOS {vios_name_or_uuid!r}"
        )
    lpar_uuid = mapping_lpar_uuid(matches[0])
    if lpar_uuid is None:
        raise ValueError(
            f"Storage mapping {mapping_id!r} does not identify its client LPAR"
        )
    await resolve_and_authorize_lpar_mutation(
        hmc,
        lpar_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    location = await read_change_location(hmc, lpar_uuid)
    await hmc.delete_storage_mapping(vios_uuid, mapping_id, lpar_uuid)
    return StorageMutationResult(None, change_location=location)


#: A volume-group name the VIOS ``lsvg`` command can take. It travels inside a
#: quoted ``viosvrcmd -c`` string, so only the AIX name characters are admitted,
#: and never a leading ``-`` that ``lsvg`` would read as a flag.
VG_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}")
_PARTITION_SIZE_FIELD = re.compile(r"PP SIZE:[^\n]*")
_PARTITION_SIZE = re.compile(r"PP SIZE:\s+([0-9]{1,7}) megabyte\(s\)(?:\s|$)")


def lsvg_command(system_name: str, vios_id: int, vg_name: str) -> str:
    """Return the read-only ``viosvrcmd`` that describes one volume group."""
    if type(vios_id) is not int or vios_id <= 0:
        raise ValueError(f"VIOS partition id {vios_id!r} must be a positive integer")
    if not isinstance(vg_name, str) or not VG_NAME.fullmatch(vg_name):
        raise ValueError(
            f"volume group name {vg_name!r} must be 1-15 letters, digits, '_', '.' "
            "or '-', not starting with '-'; the VIOS partition-size read cannot "
            "address it"
        )
    return (
        f"viosvrcmd -m {shlex.quote(system_name)} --id {vios_id} "
        f"-c {shlex.quote('lsvg ' + vg_name)}"
    )


def partition_size_mib(listing: str) -> int:
    """The physical-partition size, in MiB, from ``lsvg <vg>`` or ``lslv`` output.

    Exactly one ``PP SIZE:`` field must appear, in ``megabyte(s)``; another unit
    is refused rather than converted.
    """
    fields = _PARTITION_SIZE_FIELD.findall(listing)
    size = _PARTITION_SIZE.match(fields[0]) if len(fields) == 1 else None
    if size is None:
        raise HMCError(
            f"the VIOS listing carries {len(fields)} 'PP SIZE:' fields, not one in "
            "'<n> megabyte(s)'; the partition size cannot be read, so nothing was "
            "written"
        )
    return int(size.group(1))


async def _vios_native_identity(hmc: HMCClient, vios_uuid: str) -> tuple[str, int]:
    """The managed-system name and partition id ``viosvrcmd`` addresses the VIOS by."""
    entry = await hmc.get_vios(vios_uuid)
    resource = entry.get("Resource") if isinstance(entry, dict) else None
    resource = resource if isinstance(resource, dict) else {}
    native = leaf_text(resource.get("PartitionID"))
    link = resource.get("AssociatedManagedSystem")
    href = link.get("href") if isinstance(link, Mapping) else None
    _, marker, system_uuid = (
        urlparse(href).path.rpartition("/ManagedSystem/")
        if isinstance(href, str)
        else ("", "", "")
    )
    if (
        not isinstance(native, str)
        or not re.fullmatch(r"[1-9][0-9]*", native)
        or not marker
        or not is_uuid(system_uuid)
    ):
        raise HMCError(
            f"VIOS {vios_uuid} has no usable PartitionID or AssociatedManagedSystem "
            "link; nothing was submitted"
        )
    return await resolve_system_name(hmc, system_uuid), int(native)


#: ``lsvg`` prints about a kilobyte; anything far larger is not its answer.
_LSVG_OUTPUT_BYTES = 16_384


def _partition_size_reader(hmc: HMCClient, vios_uuid: str) -> PartitionSize:
    """Read a volume group's partition size with one read-only VIOS ``lsvg``."""

    async def read(vg_name: str) -> int:
        system_name, vios_id = await _vios_native_identity(hmc, vios_uuid)
        listing = await run_hmc_command(
            hmc.config,
            lsvg_command(system_name, vios_id, vg_name),
            max_output_bytes=_LSVG_OUTPUT_BYTES,
        )
        return partition_size_mib(listing)

    return read


@dataclass(frozen=True)
class DiskGrowthResult:
    """A grown virtual disk and the client partitions that must rescan to see it."""

    growth: SizeGrowth
    mapped_lpar_uuids: tuple[str, ...]

    @property
    def rescan_required(self) -> bool:
        return bool(self.mapped_lpar_uuids)


async def _authorize_disk_clients(
    hmc: HMCClient,
    vios_uuid: str,
    vg_uuid: str,
    disk_name: str,
    *,
    ownership_override: bool,
) -> tuple[str, ...]:
    """Authorize every client partition a mapping of the disk serves, fail-closed."""
    entry = await hmc._guarded_mapping_view(vios_uuid)
    rows = storage_items(
        entry["Resource"].get("VirtualSCSIMappings"), "VirtualSCSIMapping"
    )
    authorized: dict[str, str] = {}
    for mapping in disk_mappings(rows, vg_uuid, disk_name):
        lpar_uuid = mapping_lpar_uuid(mapping)
        if lpar_uuid is None:
            raise ValueError(
                f"Refusing to extend virtual disk {disk_name!r}: a mapping of it names "
                "no client partition, so its owner cannot be authorized. Nothing was "
                "written."
            )
        if not is_uuid(lpar_uuid):
            raise ValueError("Disk mapping has an invalid client partition UUID")
        client = await resolve_and_authorize_lpar_mutation(
            hmc, lpar_uuid, ownership_override=ownership_override
        )
        authorized.setdefault(resource_uuid_key(client), client)
    return tuple(authorized.values())


async def extend_virtual_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg: str,
    disk_name: str,
    size_gib: int,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> DiskGrowthResult:
    """Grow a virtual disk to ``size_gib`` whole GiB (ADR 0399).

    ``vg`` accepts a volume-group name or UUID on the selected VIOS. Each client
    partition a mapping of the disk serves must pass the ownership check first.
    The partition-size read runs ``lsvg`` on the VIOS over the HMC CLI.

    Raises:
        ResourceNotFoundError: If the VIOS or optional managed-system selector
            cannot be resolved.
        ValueError: If a selector or ``size_gib`` is invalid, or a mapping of the
            disk names no client partition.
        PermissionError: If a mapped client partition is not authorized.
        HMCError: If a refusal check fails, or the write fails or may have been
            applied.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    vg_uuid = await resolve_volume_group_uuid(hmc, vios_uuid, vg)
    clients = await _authorize_disk_clients(
        hmc, vios_uuid, vg_uuid, disk_name, ownership_override=ownership_override
    )
    growth = await hmc.extend_virtual_disk(
        vios_uuid,
        vg_uuid,
        disk_name,
        size_gib,
        partition_size=_partition_size_reader(hmc, vios_uuid),
    )
    return DiskGrowthResult(growth, clients)
