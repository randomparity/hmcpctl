"""Typed storage observations for hmcpctl.api."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hmcpctl.client.client_storage import mapping_lpar_uuid
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.storage import named_storage_children, storage_mapping_id
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage import optical
from hmcpctl.operations.storage.optical import OpticalMedia, _optional_gib_as_mib
from hmcpctl.operations.storage.resources import group_inventory, volume_group
from hmcpctl.operations.virtualization import network
from hmcpctl.xmlutil import leaf_text


@dataclass(frozen=True)
class VirtualDiskIdentity:
    name: str
    unique_device_id: str | None
    capacity_mib: float | None


@dataclass(frozen=True)
class VolumeGroup:
    uuid: str
    name: str
    capacity_gib: float | None
    free_space_gib: float | None
    free_space_diagnostic: str | None
    disks: tuple[VirtualDiskIdentity, ...] | None = None


@dataclass(frozen=True)
class VirtualSwitch:
    uuid: str
    switch_id: int
    name: str | None
    mode: str | None


@dataclass(frozen=True)
class OpticalMapping:
    mapping_id: str
    lpar_uuid: str | None
    media_name: str | None
    target_device: str | None
    raw: Mapping[str, object]


def _text(value: object) -> str | None:
    text = leaf_text(value)
    return text if isinstance(text, str) and text.strip() else None


def _mib(row: Mapping[str, Any], field: str, operation: str) -> float | None:
    try:
        return _optional_gib_as_mib(row, field, operation)
    except HMCError as error:
        raise ValueError(str(error)) from error


def _disks(resource: Mapping[str, Any]) -> tuple[VirtualDiskIdentity, ...] | None:
    if "VirtualDisks" not in resource:
        return None
    disks = named_storage_children(resource["VirtualDisks"], "VirtualDisk", "DiskName")
    return tuple(
        VirtualDiskIdentity(
            name,
            _text(disk.get("UniqueDeviceID")),
            _mib(disk, "DiskCapacity", "list_volume_groups"),
        )
        for name, disk in disks.items()
    )


def _volume_group(entry: dict[str, Any]) -> VolumeGroup:
    # The guarded feed has already validated both identity fields.
    try:
        row = volume_group(entry)
    except HMCError as error:
        raise ValueError(str(error)) from error
    return VolumeGroup(
        row.uuid,
        row.name,
        row.capacity_gib,
        row.free_space_gib,
        row.free_space_diagnostic,
        _disks(entry["Resource"]),
    )


async def list_volume_groups(
    hmc: HMCClient, vios_name_or_uuid: str, *, system_name_or_uuid: str | None = None
) -> tuple[VolumeGroup, ...]:
    """List groups with verified disk collections or None when not collected."""
    rows = await group_inventory(hmc, vios_name_or_uuid, system_name_or_uuid)
    return tuple(_volume_group(row) for row in rows)


async def list_optical_media(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
) -> tuple[OpticalMedia, ...]:
    """List media by volume group name or UUID. Sizes are in MiB."""
    rows = await optical.media_inventory(
        hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid
    )
    try:
        return tuple(optical._optical_media(row) for row in rows)
    except HMCError as error:
        raise ValueError(str(error)) from error


async def list_virtual_switches(
    hmc: HMCClient, system_name_or_uuid: str
) -> tuple[VirtualSwitch, ...]:
    """Return virtual switches with unique numeric IDs and UUIDs within one system."""
    return tuple(
        VirtualSwitch(
            row["UUID"],
            int(str(leaf_text(row["Resource"]["SwitchID"]))),
            _text(row["Resource"].get("SwitchName")),
            _text(row["Resource"].get("SwitchMode")),
        )
        for row in await network.list_virtual_switches(hmc, system_name_or_uuid)
    )


async def list_optical_mappings(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
) -> tuple[OpticalMapping, ...]:
    """List loaded optical drives after validating the entire grouped VIOS."""
    rows = await optical.list_optical_mappings(
        hmc,
        vios_name_or_uuid,
        lpar_name_or_uuid,
        system_name_or_uuid=system_name_or_uuid,
    )
    result = []
    for row in rows:
        identifier = storage_mapping_id(row)
        if not identifier:
            raise HMCError("Missing optical mapping identity. Refresh VIOS inventory.")
        media = row["Storage"]["VirtualOpticalMedia"]
        result.append(
            OpticalMapping(
                identifier,
                mapping_lpar_uuid(row),
                _text(media["MediaName"]),
                identifier.split("/")[1],
                row,
            )
        )
    return tuple(result)
