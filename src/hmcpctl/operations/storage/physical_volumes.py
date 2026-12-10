"""Classify a VIOS's physical volumes as free, grouped, mapped or unknown (ADR 0402).

The listing reads only the guarded storage GETs the volume-group guards admit. A disk
is ``free`` only when that evidence proves it; anything it cannot prove is ``unknown``
with a reason, and inconsistent evidence fails the whole listing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from hmcpctl.client import volume_group_lifecycle
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.storage import (
    device_identity,
    named_storage_children,
    storage_items,
)
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import resolve_vios_uuid
from hmcpctl.xmlutil import leaf_text

__all__ = ["PhysicalVolume", "PhysicalVolumeState", "list_physical_volumes"]

PhysicalVolumeState = Literal["free", "volume_group", "mapped", "unknown"]

_STALE = (
    "the VIOS is not running with RMC active, so its storage inventory may be stale"
)
_SHARED_FLAGS = ("IsFibreChannelBacked", "IsISCSIBacked")


@dataclass(frozen=True)
class PhysicalVolume:
    """One VIOS physical volume, its classification, and the attributes it rests on."""

    name: str
    state: PhysicalVolumeState
    reason: str | None
    volume_group: str | None
    mapped_by: tuple[str, ...]
    unique_device_id: str
    capacity_mib: int | None
    volume_state: str | None
    available_for_usage: str | None
    reserve_policy: str | None
    reserve_policy_algorithm: str | None
    fibre_channel_backed: str | None
    iscsi_backed: str | None
    location_code: str | None


def _text(disk: Mapping[str, Any], key: str) -> str | None:
    value = leaf_text(disk.get(key))
    return value.strip() if isinstance(value, str) else None


def _capacity(disk: Mapping[str, Any]) -> int | None:
    value = _text(disk, "VolumeCapacity")
    return int(value) if value is not None and value.isdigit() else None


def _disk_named(
    disks: Mapping[str, Mapping[str, Any]], name: str, identity: str | None
) -> str | None:
    """Return the VIOS disk a name and optional device ID both select, if any."""
    by_identity = [
        disk_name
        for disk_name, disk in disks.items()
        if identity is not None and device_identity(disk) == identity
    ]
    if name in disks and by_identity not in ([], [name]):
        raise HMCError(
            f"physical volume {name!r} and its device ID select different VIOS disks"
        )
    if name in disks:
        return name
    return by_identity[0] if by_identity else None


def _group_owners(
    groups: list[dict[str, Any]], disks: Mapping[str, Mapping[str, Any]]
) -> dict[str, str]:
    owners: dict[str, str] = {}
    for entry in groups:
        resource = entry.get("Resource", entry)
        group = leaf_text(resource.get("GroupName"))
        if not isinstance(group, str) or not group.strip():
            raise HMCError("volume group inventory contains an incomplete group name")
        members = named_storage_children(
            resource.get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
        )
        if not members:
            raise HMCError(f"volume group {group!r} lists no physical volumes")
        for member_name, member in members.items():
            disk = _disk_named(disks, member_name, device_identity(member))
            if disk is None:
                raise HMCError(
                    f"volume group {group!r} member {member_name!r} is absent "
                    "from the VIOS physical inventory"
                )
            if owners.setdefault(disk, group) != group:
                raise HMCError(f"more than one volume group claims {disk!r}")
    return owners


def _mapped_by(
    view: Mapping[str, Any], vios_uuid: str, disks: Mapping[str, Mapping[str, Any]]
) -> dict[str, tuple[str, ...]]:
    mapped: dict[str, list[str]] = {}
    observations: dict[str, dict[str, object]] = {}
    rows = storage_items(
        view["Resource"].get("VirtualSCSIMappings"), "VirtualSCSIMapping"
    )
    for row in rows:
        for kind, name, backing, _ in volume_group_lifecycle._backings(
            [row], observations, vios_uuid
        ):
            if kind != "PhysicalVolume":
                continue
            identity = _text(backing, "UniqueDeviceID")
            disk = _disk_named(disks, name, identity)
            if disk is not None:
                adapter = str(leaf_text(row["ServerAdapter"]["AdapterName"]))
                mapped.setdefault(disk, []).append(adapter)
    return {disk: tuple(adapters) for disk, adapters in mapped.items()}


def _classify(
    disk: Mapping[str, Any], group: str | None, adapters: tuple[str, ...]
) -> tuple[PhysicalVolumeState, str | None]:
    available = _text(disk, "AvailableForUsage")
    if group is not None and adapters:
        return "unknown", "a volume group lists the disk and a mapping is backed by it"
    if group is not None or adapters:
        if available == "true":
            return (
                "unknown",
                "the VIOS reports the disk available although it is in use",
            )
        return ("volume_group", None) if group is not None else ("mapped", None)
    if available != "true":
        return "unknown", f"the VIOS reports AvailableForUsage {available!r}"
    shared = [flag for flag in _SHARED_FLAGS if _text(disk, flag) != "false"]
    if shared:
        return "unknown", (
            f"{', '.join(shared)} is not 'false'; another VIOS may use the disk"
        )
    return "free", None


def _row(
    name: str,
    disk: Mapping[str, Any],
    state: PhysicalVolumeState,
    reason: str | None,
    group: str | None = None,
    adapters: tuple[str, ...] = (),
) -> PhysicalVolume:
    return PhysicalVolume(
        name=name,
        state=state,
        reason=reason,
        volume_group=group,
        mapped_by=adapters,
        unique_device_id=device_identity(disk),
        capacity_mib=_capacity(disk),
        volume_state=_text(disk, "VolumeState"),
        available_for_usage=_text(disk, "AvailableForUsage"),
        reserve_policy=_text(disk, "ReservePolicy"),
        reserve_policy_algorithm=_text(disk, "ReservePolicyAlgorithm"),
        fibre_channel_backed=_text(disk, "IsFibreChannelBacked"),
        iscsi_backed=_text(disk, "IsISCSIBacked"),
        location_code=_text(disk, "LocationCode"),
    )


async def list_physical_volumes(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
) -> list[PhysicalVolume]:
    """List a VIOS's physical volumes, classifying each one (ADR 0402).

    Raises:
        ResourceNotFoundError: If the VIOS or managed-system selector cannot be resolved.
        HMCError: If a read fails or fails admission, a mapping is malformed, or a
            name and device ID select different VIOS disks.
    """
    vios_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
    )
    detail = await hmc._guarded_vios(vios_uuid)
    resource = detail["Resource"]
    disks = volume_group_lifecycle._physical_paths(resource, {})
    if (
        _text(resource, "PartitionState") != "running"
        or _text(resource, "ResourceMonitoringControlState") != "active"
    ):
        return [_row(name, disk, "unknown", _STALE) for name, disk in disks.items()]
    owners = _group_owners(await hmc._guarded_groups(vios_uuid), disks)
    view = await hmc._guarded_mapping_view(
        vios_uuid, volume_group_lifecycle.vios_identity(detail)
    )
    mapped = _mapped_by(view, vios_uuid, disks)
    rows = []
    for name, disk in disks.items():
        group, adapters = owners.get(name), mapped.get(name, ())
        rows.append(
            _row(name, disk, *_classify(disk, group, adapters), group, adapters)
        )
    return rows
