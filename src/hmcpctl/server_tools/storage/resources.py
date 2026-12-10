"""MCP tools for virtual storage, media repositories, and clusters/SSP."""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BeforeValidator, Field, StrictBool

from hmcpctl.documents.storage import (
    MAX_STORAGE_SELECTOR_LENGTH,
    MAX_VOLUME_GROUP_DISKS,
    check_volume_count,
    check_volume_group_target,
    check_volume_names,
    checked_storage_selector,
)
from hmcpctl.operations.lpar.profiles.sync import resource_with_change_location
from hmcpctl.operations.lpar.provisioning.core import (
    AttachDiskResult,
    ProvisionStorage,
    attach_disk_to_lpar,
)
from hmcpctl.operations.storage.iso_upload import upload_iso
from hmcpctl.operations.storage.optical import (
    create_media_repository,
    create_optical_media,
    delete_media_repository,
    delete_optical_media,
    get_media_repository,
    list_optical_mappings,
    list_optical_media,
    load_optical_media,
    mount_optical_media,
    resize_media_repository,
    unload_optical_media,
    unmount_optical_media,
)
from hmcpctl.operations.storage.physical_volumes import list_physical_volumes
from hmcpctl.operations.storage.resources import (
    create_virtual_disk,
    create_volume_group,
    delete_virtual_disk,
    detach_storage_mapping,
    extend_virtual_disk,
    list_storage_mappings,
    list_volume_groups,
    map_storage,
)
from hmcpctl.operations.storage.volume_groups import (
    delete_volume_group,
    extend_volume_group,
    reduce_volume_group,
)

from ..._app import (
    run_limited_collection,
    serialize_tool_result,
    with_client,
)
from ...client.core import HMCClient
from ...documents.storage import StorageKind
from ...jobs import (
    DeviceType,
    LuType,
    PollSchedule,
    validate_logical_unit_types,
)
from ...operations.storage.cluster import (
    create_logical_unit,
    delete_logical_unit,
)
from ...tool_registry import tool_module

tool, register_tools, tool_security = tool_module()


@tool(effect="read", operation="storage.list_volume_groups", target_kind="vios")
def hmc_list_volume_groups(
    vios_name_or_uuid: str,
    profile: str | None = None,
    limit: int | None = None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List Volume Groups on a VIOS.

    Each Volume Group shows capacity and free space (GiB), the physical volumes backing it
    and the virtual disks already carved out.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        profile: TOML profile name, or the environment-default HMC when omitted.
        limit: Maximum entries returned after the complete HMC feed is transferred
            and parsed; omitted returns all entries. This client-side cap does not
            reduce HMC work or network transfer.
    """

    return [
        serialize_tool_result(entry)
        for entry in run_limited_collection(
            lambda hmc: list_volume_groups(
                hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
            ),
            limit,
            profile=profile,
        )
    ]


@tool(effect="read", operation="storage.list_physical_volumes", target_kind="vios")
def hmc_list_physical_volumes(
    vios_name_or_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List a VIOS's physical volumes and say which are free (ADR 0402).

    Each disk carries ``state``: ``free``, ``volume_group``, ``mapped`` or ``unknown``.
    ``free`` means the VIOS is running with RMC active, no volume group lists the disk,
    no virtual SCSI mapping is backed by it, the VIOS reports it available, and it is
    neither Fibre Channel nor iSCSI backed. Anything the HMC data cannot prove is
    ``unknown`` with a ``reason``. Disks are not checked on other VIOSes, and Shared
    Storage Pool disks are out of scope. The listing is a snapshot: re-read it before
    choosing a disk for ``hmc_create_volume_group`` or ``hmc_extend_volume_group``.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return [
            serialize_tool_result(row)
            for row in await list_physical_volumes(
                hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
            )
        ]

    return with_client(operation, profile=profile)


@tool(effect="mutate", operation="storage.create_volume_group", target_kind="vios")
def hmc_create_volume_group(
    vios_name_or_uuid: str,
    name: str,
    physical_volumes: list[str],
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Create a Volume Group on a VIOS from one or more physical volumes.

    ``physical_volumes`` is a list of free PV device names (e.g. ['hdisk10']). Use
    ``hmc_list_physical_volumes`` to find disks whose state is ``free``. This
    pools the disks so virtual disks can be carved out for LPARs.

    Before any write, refuses a physical volume the VIOS does not list or report
    available, that a volume group holds, or that backs a virtual SCSI mapping on
    this VIOS. Other VIOSes are not read, so a Fibre Channel or iSCSI disk in use
    only on a peer VIOS passes this check.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        name: New volume-group name.
        physical_volumes: One or more unused VIOS physical-volume device names.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return (
            await create_volume_group(
                hmc,
                vios_name_or_uuid,
                name,
                physical_volumes,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(operation, profile=profile)


VolumeGroupDiskNames = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=MAX_STORAGE_SELECTOR_LENGTH)]],
    Field(min_length=1, max_length=MAX_VOLUME_GROUP_DISKS),
    BeforeValidator(check_volume_count),
]


@tool(effect="mutate", operation="storage.extend_volume_group", target_kind="vios")
def hmc_extend_volume_group(
    vios_name_or_uuid: str,
    vg: str,
    physical_volumes: VolumeGroupDiskNames,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Add free physical volumes to a Volume Group; concurrent changes can be lost.

    Refuses rootvg, and any physical volume the VIOS does not report available,
    that another volume group holds, or that backs a virtual SCSI mapping, before
    any write. Returns the volume group as read back after the change. This writes
    the whole VolumeGroup. From eligibility checks through readback, serialize writers to the
    same VIOS and every VIOS path to each shared device.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg: Volume-group name or UUID from ``hmc_list_volume_groups``.
        physical_volumes: Up to 64 distinct free physical-volume names, each at most 256 characters.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    check_volume_group_target(vios_name_or_uuid, vg, system_name_or_uuid)
    check_volume_names(physical_volumes)

    async def operation(hmc):
        return (
            await extend_volume_group(
                hmc,
                vios_name_or_uuid,
                vg,
                physical_volumes,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(operation, profile=profile)


@tool(effect="destructive", operation="storage.reduce_volume_group", target_kind="vios")
def hmc_reduce_volume_group(
    vios_name_or_uuid: str,
    vg: str,
    physical_volume: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Remove one physical volume from an empty Volume Group.

    Refuses rootvg, the group's last physical volume, and a group holding any
    virtual disk, media repository or allocated space (REST cannot show which
    physical volume holds a logical volume), before any write. Returns the volume
    group as read back after the change. This writes the whole VolumeGroup:
    from eligibility checks through readback, serialize writers to the same VIOS
    and every VIOS path to each shared device.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg: Volume-group name or UUID from ``hmc_list_volume_groups``.
        physical_volume: The member physical-volume device name to remove.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    check_volume_group_target(vios_name_or_uuid, vg, system_name_or_uuid)
    checked_storage_selector(physical_volume, "physical volume")

    async def operation(hmc):
        return (
            await reduce_volume_group(
                hmc,
                vios_name_or_uuid,
                vg,
                physical_volume,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(operation, profile=profile)


@tool(effect="destructive", operation="storage.delete_volume_group", target_kind="vios")
def hmc_delete_volume_group(
    vios_name_or_uuid: str,
    vg: str,
    acknowledge_data_loss: StrictBool = False,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> None:
    """Delete an empty, unmapped Volume Group; requires acknowledge_data_loss=True.

    Refuses rootvg, a group holding any virtual disk, media repository or
    allocated space, and a group whose physical volume backs a virtual SCSI
    mapping, before any write. Confirms by readback that the group is no longer
    listed. From eligibility checks through readback, serialize writers to the same VIOS
    and every VIOS path to each shared device.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg: Volume-group name or UUID from ``hmc_list_volume_groups``.
        acknowledge_data_loss: Explicit consent to destroying the group's metadata.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    check_volume_group_target(vios_name_or_uuid, vg, system_name_or_uuid)

    async def operation(hmc) -> None:
        await delete_volume_group(
            hmc,
            vios_name_or_uuid,
            vg,
            acknowledge_data_loss=acknowledge_data_loss,
            system_name_or_uuid=system_name_or_uuid,
        )

    return with_client(operation, profile=profile)


# Exhaustive (#1086): the LPAR, its optional system, and `vios_uuid` are declared
# selectors, and `vg_uuid`/`disk_name` are addressed inside that VIOS, which ADR
# 0039 treats as contained — the same surface as `hmc_create_virtual_disk` plus
# `hmc_map_storage_to_lpar`, both table-grantable.
@tool(effect="mutate", operation="storage.attach_disk", target_kind="lpar")
def hmc_attach_disk_to_lpar(
    lpar_name_or_uuid: str,
    vios_uuid: str,
    vg_uuid: str,
    disk_name: str,
    capacity_mib: int,
    dry_run: bool = False,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> AttachDiskResult:
    """Create and attach a virtual disk; concurrent VolumeGroup changes can be lost.

    Validates the LPAR and volume group before mutation. The execution order is
    create disk, then map it; the mapping makes the HMC create the vSCSI
    client/server adapter pair, so no adapter is added beforehand. Set
    dry_run=True to validate only. Expected HMC failures are returned per step;
    completed steps are ``ok`` and unattempted steps are ``skipped``. Returns
    ``change_location`` on a real run: the partition's ``CurrentProfileSync``
    and whether the mapping also reaches its current profile; null, with a
    warning, when the read fails.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        lpar_name_or_uuid: Target partition name or UUID.
        vios_uuid: UUID of the VIOS that owns the volume group.
        vg_uuid: Volume-group UUID from ``hmc_list_volume_groups``.
        disk_name: Name for the new virtual disk.
        capacity_mib: New disk capacity in mebibytes.
        dry_run: Validate all selectors and prerequisites without mutating the HMC.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    return with_client(
        lambda hmc: attach_disk_to_lpar(
            hmc,
            lpar_name_or_uuid,
            ProvisionStorage(vios_uuid, disk_name, vg_uuid=vg_uuid),
            capacity_mib=capacity_mib,
            dry_run=dry_run,
            ownership_override=ownership_override,
            system_name_or_uuid=system_name_or_uuid,
        ),
        profile=profile,
    )


@tool(effect="mutate", operation="storage.create_disk", target_kind="vios")
def hmc_create_virtual_disk(
    vios_name_or_uuid: str,
    vg_uuid: str,
    disk_name: str,
    capacity_mib: int,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Create a virtual disk (logical volume); concurrent VolumeGroup changes can be lost.

    The disk becomes backing storage that you
    then attach to an LPAR with hmc_map_storage_to_lpar (storage_kind
    'VirtualDisk'). Find vg_uuid with hmc_list_volume_groups.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID from ``hmc_list_volume_groups``.
        disk_name: Name for the new virtual disk.
        capacity_mib: New disk capacity in mebibytes.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return (
            await create_virtual_disk(
                hmc,
                vios_name_or_uuid,
                vg_uuid,
                disk_name,
                capacity_mib=capacity_mib,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(
        operation,
        profile=profile,
    )


@tool(effect="destructive", operation="storage.delete_disk", target_kind="vios")
def hmc_delete_virtual_disk(
    vios_name_or_uuid: str,
    vg_uuid: str,
    disk_name: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Delete a virtual disk (logical volume); concurrent VolumeGroup changes can be lost.

    Validates that the disk is not mapped to any LPAR before deletion.
    Raises an error if the disk is in use; otherwise deletes the disk.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID from ``hmc_list_volume_groups``.
        disk_name: Name of the Virtual Disk to delete.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return (
            await delete_virtual_disk(
                hmc,
                vios_name_or_uuid,
                vg_uuid,
                disk_name,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(
        operation,
        profile=profile,
    )


#: A target size in whole GiB, the unit of DiskCapacity and RepositorySize.
GrowthGib = Annotated[int, Field(ge=1, le=1_048_576)]


def _gib(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


@tool(effect="mutate", operation="storage.extend_disk", target_kind="vios")
def hmc_extend_virtual_disk(
    vios_name_or_uuid: str,
    vg: str,
    disk_name: str,
    size_gib: GrowthGib,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Grow a virtual disk to a target size in GiB; growth is permanent.

    ``size_gib`` is the new total size in whole GiB (not MiB as in
    hmc_create_virtual_disk, and not an increment). Refuses, before any write,
    a target not larger than the disk, larger than the group's free space, or not a
    whole number of the group's physical partitions; rootvg is refused. The
    partition size is read with a read-only ``lsvg`` on the VIOS, so the HMC CLI
    (SSH) must be configured. Each client partition a mapping of the disk serves
    must pass the ownership check; ``rescan_required`` then says its OS must rescan
    to see the new size. A failure after the write was sent reports that the growth
    may have been applied: read the size before acting. Nothing is retried.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        vg: Volume-group name or UUID from ``hmc_list_volume_groups``.
        disk_name: Name of the virtual disk to grow.
        size_gib: New total size in whole GiB, larger than the current size.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
    """

    check_volume_group_target(vios_name_or_uuid, vg, system_name_or_uuid)
    checked_storage_selector(disk_name, "disk name")

    async def operation(hmc: HMCClient) -> dict[str, Any]:
        result = await extend_virtual_disk(
            hmc,
            vios_name_or_uuid,
            vg,
            disk_name,
            size_gib,
            system_name_or_uuid=system_name_or_uuid,
            ownership_override=ownership_override,
        )
        return {
            "disk_name": result.growth.name,
            "previous_size_gib": _gib(result.growth.previous_gib),
            "size_gib": result.growth.size_gib,
            "rescan_required": result.rescan_required,
            "mapped_lpar_uuids": list(result.mapped_lpar_uuids),
        }

    return with_client(operation, profile=profile)


@tool(effect="mutate", operation="storage.map", target_kind="vios")
def hmc_map_storage_to_lpar(
    lpar_name_or_uuid: str,
    vios_name_or_uuid: str,
    storage_name: str,
    storage_kind: StorageKind = "VirtualDisk",
    target_device: str | None = None,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Map backing storage to an LPAR via a Virtual SCSI mapping on a VIOS.

    The HMC creates the vSCSI client/server adapter pair for the mapping, so
    do not add one first with hmc_add_vscsi_adapter; that adapter stays
    unpaired. The VIOS's existing mappings are preserved. The result's
    ``change_location`` says whether that adapter pair lives only in the
    partition's current configuration (a profile activation then drops it).
    ``storage_kind`` is 'VirtualDisk' (a logical volume created with
    hmc_create_virtual_disk) or 'PhysicalVolume' (a whole hdisk). storage_name
    is the DiskName / device name. target_device optionally pins the vtscsi
    device name on the VIOS.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        storage_name: Virtual-disk name or physical-volume device name.
        lpar_name_or_uuid: Target partition name or UUID from ``hmc_list_lpars``.
        storage_kind: ``VirtualDisk`` for a logical volume or ``PhysicalVolume``
            for a whole disk.
        target_device: Optional VIOS virtual-target-device name.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def mapping(hmc: HMCClient):
        result = await map_storage(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
            kind=storage_kind,
            storage_name=storage_name,
            target=target_device,
            ownership_override=ownership_override,
        )
        assert result.change_location is not None
        return {
            "lpar_uuid": result.lpar_uuid,
            "resource": result.raw,
            "change_location": asdict(result.change_location),
        }

    return with_client(mapping, profile=profile)


@tool(effect="mutate", operation="media.create_repository", target_kind="vios")
def hmc_create_media_repository(
    vios_name_or_uuid: str,
    vg_uuid: str,
    size_mib: int,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Create a media repository; concurrent VolumeGroup changes can be lost.

    The repository (named VMLibrary) holds file-backed ISO images; only one
    can exist per VIOS. size_mib is MiB; the HMC's RepositorySize is GiB, so
    size_mib must be a multiple of 1024 and is sent as size_mib / 1024.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID from ``hmc_list_volume_groups``.
        size_mib: Repository capacity in mebibytes, a multiple of 1024.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return (
            await create_media_repository(
                hmc,
                vios_name_or_uuid,
                vg_uuid,
                size_mib,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(
        operation,
        profile=profile,
    )


@tool(effect="mutate", operation="media.resize_repository", target_kind="vios")
def hmc_resize_media_repository(
    vios_name_or_uuid: str,
    vg: str,
    size_gib: GrowthGib,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Grow the media repository to a target size in GiB; growth is permanent.

    ``size_gib`` is the new total size in whole GiB (not MiB as in
    hmc_create_media_repository, and not an increment). Refuses, before any write,
    a target not larger than the repository, larger than the group's free space, or
    not a whole number of the group's physical partitions; rootvg is refused. The
    partition size is read with a read-only ``lsvg`` on the VIOS, so the HMC CLI (SSH) must be
    configured. The repository's media must read back unchanged. A failure after the
    write was sent reports that the growth may have been applied: read the size
    before acting. Nothing is retried.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        vg: Volume-group name or UUID holding the repository.
        size_gib: New total size in whole GiB, larger than the current size.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
    """

    check_volume_group_target(vios_name_or_uuid, vg, system_name_or_uuid)

    async def operation(hmc: HMCClient) -> dict[str, Any]:
        growth = await resize_media_repository(
            hmc,
            vios_name_or_uuid,
            vg,
            size_gib,
            system_name_or_uuid=system_name_or_uuid,
        )
        return {
            "repository_name": growth.name,
            "previous_size_gib": _gib(growth.previous_gib),
            "size_gib": growth.size_gib,
        }

    return with_client(operation, profile=profile)


@tool(effect="mutate", operation="media.create", target_kind="vios")
def hmc_create_optical_media(
    vios_name_or_uuid: str,
    vg_uuid: str,
    media_name: str,
    size_mib: int,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Create blank optical media; concurrent VolumeGroup changes can be lost.

    Only blank media can be created via the API; media_name is the file name
    (e.g. 'aix.iso'). size_mib is MiB; the HMC's media Size is GiB, so
    size_mib must be a multiple of 1024 and is sent as size_mib / 1024.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID containing the media repository.
        media_name: ISO container file name, such as ``aix.iso``.
        size_mib: Blank media capacity in mebibytes, a multiple of 1024.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def operation(hmc):
        return (
            await create_optical_media(
                hmc,
                vios_name_or_uuid,
                vg_uuid,
                media_name,
                size_mib,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(
        operation,
        profile=profile,
    )


@tool(effect="destructive", operation="media.delete_repository", target_kind="vios")
def hmc_delete_media_repository(
    vios_name_or_uuid: str,
    vg_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> str:
    """Delete a media repository; concurrent VolumeGroup changes can be lost.

    This is an immediate (synchronous) delete — it returns a confirmation
    string once the HMC has applied the change; there is no job to poll.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID containing the repository.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def delete_repository_and_confirm(hmc):
        await delete_media_repository(
            hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid=system_name_or_uuid
        )
        return f"Deleted media repository from VolumeGroup {vg_uuid}"

    return with_client(delete_repository_and_confirm, profile=profile)


@tool(effect="destructive", operation="media.delete", target_kind="vios")
def hmc_delete_optical_media(
    vios_name_or_uuid: str,
    vg_uuid: str,
    media_name: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> str:
    """Delete optical media (ISO image); concurrent VolumeGroup changes can be lost.

    Refuses deletion if the media is currently mounted to any LPAR. Unmount
    all references first.

    This writes the whole VolumeGroup. The HMC may ignore If-Match (observed
    on V10R3 M1060), so callers must serialize writers to the same VolumeGroup
    for the entire operation; the header does not guarantee concurrency safety.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID containing the repository.
        media_name: Name of the ISO image to delete.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def delete_media_and_confirm(hmc):
        await delete_optical_media(
            hmc,
            vios_name_or_uuid,
            vg_uuid,
            media_name,
            system_name_or_uuid=system_name_or_uuid,
        )
        return f"Deleted optical media '{media_name}' from VolumeGroup {vg_uuid}"

    return with_client(delete_media_and_confirm, profile=profile)


@tool(effect="read", operation="media.get_repository", target_kind="vios")
def hmc_get_media_repository(
    vios_name_or_uuid: str,
    vg_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Get the VolumeGroup Atom entry containing a Virtual Media Repository.

    The repository is nested at ``Resource.MediaRepositories.VirtualMediaRepository``.
    Its ``RepositorySize`` is in GiB; optional media entries are nested under
    ``OpticalMedia.VirtualOpticalMedia`` within the repository. Returns None when
    no repository-bearing VolumeGroup entry is available.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID containing the repository.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    return with_client(
        lambda hmc: get_media_repository(
            hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid=system_name_or_uuid
        ),
        profile=profile,
    )


@tool(effect="read", operation="media.list", target_kind="vios")
def hmc_list_optical_media(
    vios_name_or_uuid: str,
    vg_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List Virtual Optical Media in the Virtual Media Repository.

    Returns a list of optical media entries (ISO containers) with their
    name and size_mib (converted from the HMC's GiB Size).
    The repository must exist (VMLibrary on the specified Volume Group).

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume-group UUID containing the repository.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    return [
        serialize_tool_result(entry)
        for entry in with_client(
            lambda hmc: list_optical_media(
                hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid=system_name_or_uuid
            ),
            profile=profile,
        )
    ]


@tool(effect="read", operation="storage.list_mappings", target_kind="vios")
def hmc_list_storage_mappings(
    lpar_name_or_uuid: str | None = None,
    *,
    vios_name_or_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List VirtualSCSIMappings on a VIOS, optionally filtered by LPAR.

    Returns storage mappings with backing storage details (PhysicalVolume or
    VirtualDisk) and client LPAR information. Each mapping's ``id`` is its
    ``<server adapter>/<target device>`` identity (for example ``vhost0/vtscsi0``),
    or null when the HMC reports too little to identify it.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        lpar_name_or_uuid: Optional LPAR name or UUID to scope mappings to a
            single client LPAR.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    return [
        serialize_tool_result(entry)
        for entry in with_client(
            lambda hmc: list_storage_mappings(
                hmc,
                vios_name_or_uuid,
                lpar_name_or_uuid,
                system_name_or_uuid=system_name_or_uuid,
            ),
            profile=profile,
        )
    ]


@tool(effect="destructive", operation="storage.detach_mapping", target_kind="vios")
def hmc_detach_storage_mapping(
    vios_name_or_uuid: str,
    mapping_id: str,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
    profile: str | None = None,
) -> dict[str, Any]:
    """Detach a VirtualSCSIMapping by its inventory ID.

    Removes the mapping only; the backing storage (PhysicalVolume or
    VirtualDisk) is preserved. Returns ``mapping_id`` and ``change_location``:
    the client partition's CurrentProfileSync and where the removal lives.

    Args:
        system_name_or_uuid: Optional managed-system selector used to authorize the
            client LPAR; omit it to discover the owning system.
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        mapping_id: Exact ``id`` returned by ``hmc_list_storage_mappings``, for
            example ``vhost0/vtscsi0``.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def detach_mapping(hmc) -> dict[str, Any]:
        location = await detach_storage_mapping(
            hmc,
            vios_name_or_uuid,
            mapping_id,
            system_name_or_uuid=system_name_or_uuid,
            ownership_override=ownership_override,
        )
        assert location.change_location is not None
        return {
            "mapping_id": mapping_id,
            "change_location": asdict(location.change_location),
        }

    return with_client(detach_mapping, profile=profile)


@tool(effect="read", operation="cluster.list", target_kind="console")
def hmc_list_clusters(
    profile: str | None = None, limit: int | None = None
) -> list[dict[str, Any]]:
    """List Clusters (sets of VIOS nodes sharing a storage pool).

    Args:
        profile: TOML profile name, or the environment-default HMC when omitted.
        limit: Maximum entries returned after the complete HMC feed is transferred
            and parsed; omitted returns all entries. This client-side cap does not
            reduce HMC work or network transfer.
    """

    return run_limited_collection(
        lambda hmc: hmc.list_clusters(), limit, profile=profile
    )


@tool(effect="read", operation="cluster.list_pools", target_kind="console")
def hmc_list_shared_storage_pools(
    profile: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """List all Shared Storage Pools with capacity and logical-unit details.

    Args:
        profile: TOML profile name, or the environment-default HMC when omitted.
        limit: Maximum entries returned after the complete HMC feed is transferred
            and parsed; omitted returns all entries. This client-side cap does not
            reduce HMC work or network transfer.
    """

    return run_limited_collection(
        lambda hmc: hmc.list_shared_storage_pools(), limit, profile=profile
    )


@tool(effect="read", operation="cluster.get_pool", target_kind="shared_storage_pool")
def hmc_get_shared_storage_pool(
    ssp_uuid: str, profile: str | None = None
) -> dict[str, Any] | None:
    """Get one Shared Storage Pool by UUID, or None for an empty response.

    Args:
        ssp_uuid: Shared-storage-pool UUID from ``hmc_list_shared_storage_pools``.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    return with_client(
        lambda hmc: hmc.get_shared_storage_pool(ssp_uuid), profile=profile
    )


@tool(effect="mutate", operation="cluster.create_logical_unit", target_kind="cluster")
def hmc_create_logical_unit(
    cluster_uuid: str,
    lu_name: str,
    lu_size_gib: int,
    lu_type: LuType = "THIN",
    device_type: DeviceType = "VirtualIO_Disk",
    cloned_from: str | None = None,
    wait: bool = False,
    timeout_seconds: int = 300,
    poll_interval: int = 5,
    profile: str | None = None,
) -> dict[str, Any] | None:
    """Create a Logical Unit (file-backed disk) in a Cluster/SSP.

    Submits a CreateLogicalUnit job and returns it — poll hmc_get_job for
    status; the result holds the new LU's UDID in LUCreated. lu_size_gib is the
    requested logical-unit size in GiB. lu_type is THIN
    or THICK; device_type is VirtualIO_Disk or VirtualIO_Image. cloned_from is
    an optional source LU UDID to clone. Find cluster_uuid with
    hmc_list_clusters.

    Set wait=True to block until the job reaches a terminal state.

    Args:
        cluster_uuid: Cluster UUID from ``hmc_list_clusters``.
        lu_name: Name for the new logical unit.
        lu_size_gib: Logical-unit capacity in gibibytes.
        lu_type: ``THIN`` for sparse allocation or ``THICK`` for full allocation.
        device_type: ``VirtualIO_Disk`` or ``VirtualIO_Image``.
        cloned_from: Optional source logical-unit UDID to clone.
        wait: Wait for the submitted job to reach a terminal state.
        timeout_seconds: Maximum wait duration in seconds.
        poll_interval: Seconds between job-status requests while waiting.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    validate_logical_unit_types(lu_type, device_type)
    polling = PollSchedule.from_wait(wait, timeout_seconds, poll_interval)
    return with_client(
        lambda hmc: create_logical_unit(
            hmc,
            cluster_uuid,
            lu_name,
            lu_size_gib,
            lu_type,
            device_type,
            cloned_from=cloned_from,
            polling=polling,
        ),
        profile=profile,
    )


@tool(
    effect="destructive", operation="cluster.delete_logical_unit", target_kind="cluster"
)
def hmc_delete_logical_unit(
    cluster_uuid: str,
    lu_udid: str,
    wait: bool = False,
    timeout_seconds: int = 300,
    poll_interval: int = 5,
    profile: str | None = None,
) -> dict[str, Any] | None:
    """Delete a Logical Unit from a Cluster/SSP by its UDID.

    Submits a DeleteLogicalUnit job and returns it — poll hmc_get_job for
    status (an asynchronous delete, unlike the immediate delete tools).

    Set wait=True to block until the job reaches a terminal state.

    Args:
        cluster_uuid: Cluster UUID from ``hmc_list_clusters``.
        lu_udid: Logical-unit UDID to permanently delete.
        wait: Wait for the submitted job to reach a terminal state.
        timeout_seconds: Maximum wait duration in seconds.
        poll_interval: Seconds between job-status requests while waiting.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    polling = PollSchedule.from_wait(wait, timeout_seconds, poll_interval)
    return with_client(
        lambda hmc: delete_logical_unit(
            hmc,
            cluster_uuid,
            lu_udid,
            polling=polling,
        ),
        profile=profile,
    )


@tool(effect="mutate", operation="media.upload_iso", target_kind="vios")
def hmc_upload_iso(
    vios_name_or_uuid: str,  # VIOS name or UUID to target
    vg_uuid: str,  # Volume Group UUID containing the media repository
    media_name: str,  # Target name for the ISO in the repository
    iso_source: str,  # http(s) URL to download the ISO from
    profile: str | None = None,  # HMC profile name (uses default if omitted)
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Upload an ISO to a VIOS media repository via the HMC web File API.

    The ISO is downloaded from an http(s) URL, which is the only accepted source:
    a path on the MCP server's filesystem is refused. The download runs from the
    MCP server's network position, so the URL's host must be on the operator's
    allowlist (`HMC_ISO_URL_ALLOWLIST`); with no allowlist configured every URL
    is refused, and redirects are never followed. Computes the SHA-256 and size
    of the downloaded bytes before upload, refuses a volume group without a media
    repository and name collisions, reports success only once the repository lists
    the media, and releases the HMC upload handle on every outcome. Returns the result data,
    including the HMC repository's media entry.

    Args:
        vios_name_or_uuid: VIOS name or UUID to target.
        system_name_or_uuid: Optional managed system that scopes a VIOS name.
        vg_uuid: Volume Group UUID containing the media repository.
        media_name: Target name for the ISO in the repository.
        iso_source: http(s) URL to download the ISO from, served by a host on
            the operator's `HMC_ISO_URL_ALLOWLIST`. Local filesystem paths are
            not accepted, and the ISO must be served at this URL rather than
            redirected from it.
        profile: HMC profile name (uses default if omitted).

    Returns:
        Dict with upload status, media name, size, `source_sha256`, and `media`.
        `source_sha256` is the SHA-256 of the bytes downloaded from the source
        URL, computed locally and not read back from the VIOS. `media` is the
        HMC REST repository entry; its `MountType` is the HMC's own value and can
        differ from the access mode VIOS `lsrep` reports.

    Raises:
        HMCError: For HMC API errors during the upload, or when the repository
            does not list the media after it.
        ValueError: If iso_source is not an http(s) URL, if its host is not on
            the operator's allowlist, if the server answers with a redirect, if
            the download exceeds the size bound, or if the volume group holds no
            media repository.
        FileExistsError: If media_name already exists in the repository.
    """

    async def operation(hmc):
        return (
            await upload_iso(
                hmc,
                vios_name_or_uuid,
                vg_uuid,
                media_name,
                iso_source,
                system_name_or_uuid=system_name_or_uuid,
            )
        ).raw

    return with_client(
        operation,
        profile=profile,
    )


@tool(effect="read", operation="media.list_mappings", target_kind="vios")
def hmc_list_optical_mappings(
    lpar_name_or_uuid: str | None = None,
    limit: int | None = None,
    *,
    vios_name_or_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, Any]]:
    """List VirtualSCSIMappings for optical media on a VIOS, optionally filtered by LPAR.

    Returns only mappings that reference VirtualOpticalMedia backing, with media
    details and client LPAR information.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        lpar_name_or_uuid: Optional LPAR name or UUID to scope mappings to a
            single client LPAR.
        profile: TOML profile name, or the environment-default HMC when omitted.
        limit: Maximum entries returned after the complete HMC feed is transferred
            and parsed; omitted returns all entries.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def limited_optical_mappings(hmc):
        mappings = await list_optical_mappings(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
        )
        return mappings if limit is None else mappings[:limit]

    return with_client(limited_optical_mappings, profile=profile)


@tool(effect="mutate", operation="media.mount", target_kind="vios")
def hmc_mount_optical_media(
    lpar_name_or_uuid: str,
    vios_name_or_uuid: str,
    media_name: str,
    target_device: str | None = None,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Create a VirtualSCSIMapping for optical media (mount ISO to LPAR).

    Creates a read-only optical mapping from a VirtualOpticalMedia (ISO container)
    to a client LPAR. The media_name must exist in the VIOS media repository.
    Returns the mapping plus ``change_location``: the partition's
    CurrentProfileSync and whether the HMC-created client adapter lives only in
    the current configuration (a profile activation then drops it).

    A partition not activated since its profile changed refuses the mount with
    500 REST0269; activate or apply a profile once first. That refusal can still
    leave a VIOS server adapter with no mapping, so the error names the
    ``lshwres -r virtualio --rsubtype scsi`` listing that shows it.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        media_name: Name of the VirtualOpticalMedia (ISO) in the repository.
        lpar_name_or_uuid: LPAR name or UUID to mount the media to.
        target_device: Optional vtscsi target device name to pin the mapping.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def mount(hmc: HMCClient) -> dict[str, Any]:
        result = await mount_optical_media(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            media_name=media_name,
            target_device=target_device,
            ownership_override=ownership_override,
            system_name_or_uuid=system_name_or_uuid,
        )
        assert result.change_location is not None
        return resource_with_change_location(result.resource, result.change_location)

    return with_client(mount, profile=profile)


@tool(effect="destructive", operation="media.unmount", target_kind="vios")
def hmc_unmount_optical_media(
    lpar_name_or_uuid: str,
    vios_name_or_uuid: str,
    media_name: str,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> str:
    """Remove a VirtualSCSIMapping for optical media (unmount).

    Resolves exactly one LPAR-scoped optical inventory entry whose MediaName
    equals the supplied name, then removes that mapping by its UUID. Empty,
    missing, ambiguous, or malformed identities fail without rewriting the
    VIOS. The backing VirtualOpticalMedia (ISO container) is preserved and can
    be remounted later. To change the medium without detaching the mapping, use
    ``hmc_unload_optical_media`` and ``hmc_load_optical_media``; a mapping an
    unload emptied has no MediaName, so load a medium before unmounting it.
    The message ends with where the removal lives (CurrentProfileSync).

    The read-modify-write also rewrites the whole VirtualIOServer document from
    a GET snapshot, so another writer's change in that window is lost; ADR 0079
    requires callers to serialize concurrent VIOS mapping changes.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        lpar_name_or_uuid: LPAR name or UUID the media is mounted to.
        media_name: Exact ``MediaName`` of the VirtualOpticalMedia (ISO) to
            unmount, as reported by ``hmc_list_optical_mappings``. The mapping
            must exist exactly once for the selected LPAR.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def unmount_media_and_confirm(hmc: HMCClient):
        location = await unmount_optical_media(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            media_name=media_name,
            ownership_override=ownership_override,
            system_name_or_uuid=system_name_or_uuid,
        )
        assert location.change_location is not None
        return (
            f"Unmounted {media_name!r} from LPAR {lpar_name_or_uuid} on VIOS "
            f"{vios_name_or_uuid}. {location.change_location.summary()}"
        )

    return with_client(unmount_media_and_confirm, profile=profile)


@tool(effect="destructive", operation="media.load", target_kind="vios")
def hmc_load_optical_media(
    lpar_name_or_uuid: str,
    vios_name_or_uuid: str,
    media_name: str,
    target_device: str | None = None,
    release: bool = False,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Load a repository medium into an LPAR's existing virtual optical device.

    Runs the VIOS ``loadopt`` command through ``viosvrcmd``; the mapping stays.
    The device must belong to the LPAR's optical mapping on this VIOS, with or
    without a medium; when ``target_device`` is omitted the LPAR must have exactly
    one optical device there. The VIOS does not replace a loaded medium, so unload
    it first with ``hmc_unload_optical_media``. The VIOS must be running with an
    active RMC connection. Returns the action, VIOS and LPAR UUIDs, device,
    medium and ``release``. A refusal, or an answer whose completion is unknown,
    is an error; nothing is retried, so read the device with
    ``hmc_list_storage_mappings`` before retrying. ADR 0079 requires callers to
    serialize concurrent VIOS mapping changes.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        lpar_name_or_uuid: LPAR name or UUID whose optical device is loaded.
        media_name: Repository medium name ([A-Za-z0-9_.]{1,79}) from
            ``hmc_list_optical_media``.
        target_device: Optional virtual target device name ([A-Za-z0-9_]{1,15}),
            as ``hmc_list_storage_mappings`` reports it.
        release: Add ``-release`` to force the device free of a stale client
            reservation. Off by default; every use writes an ``optical-release``
            audit record before the command.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def load(hmc: HMCClient) -> dict[str, Any]:
        result = await load_optical_media(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            media_name=media_name,
            target_device=target_device,
            release=release,
            system_name_or_uuid=system_name_or_uuid,
            ownership_override=ownership_override,
        )
        return result.raw

    return with_client(load, profile=profile)


@tool(effect="destructive", operation="media.unload", target_kind="vios")
def hmc_unload_optical_media(
    lpar_name_or_uuid: str,
    vios_name_or_uuid: str,
    target_device: str | None = None,
    release: bool = False,
    ownership_override: bool = False,
    *,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any]:
    """Unload the medium from an LPAR's virtual optical device, keeping the mapping.

    Runs the VIOS ``unloadopt`` command through ``viosvrcmd``, selecting and
    checking the device as ``hmc_load_optical_media`` does. The backing medium
    stays in the repository. The emptied mapping is listed only by
    ``hmc_list_storage_mappings``: ``hmc_list_optical_mappings`` skips it, and
    ``hmc_unmount_optical_media`` cannot remove it until a medium is loaded
    again. A refusal, or an answer whose completion is unknown, is an error;
    nothing is retried.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID from ``hmc_list_vios``.
        lpar_name_or_uuid: LPAR name or UUID whose optical device is unloaded.
        target_device: Optional virtual target device name ([A-Za-z0-9_]{1,15}),
            as ``hmc_list_storage_mappings`` reports it.
        release: Add ``-release`` to force the device free of a stale client
            reservation. Off by default; every use writes an ``optical-release``
            audit record before the command.
        ownership_override: Bypass LPAR ownership rejection after operator approval.
        profile: TOML profile name, or the environment-default HMC when omitted.
        system_name_or_uuid: Optional SystemName or UUID that disambiguates the
            partition name; when omitted the name is searched fleet-wide.
    """

    async def unload(hmc: HMCClient) -> dict[str, Any]:
        result = await unload_optical_media(
            hmc,
            vios_name_or_uuid,
            lpar_name_or_uuid,
            target_device=target_device,
            release=release,
            system_name_or_uuid=system_name_or_uuid,
            ownership_override=ownership_override,
        )
        return result.raw

    return with_client(unload, profile=profile)
