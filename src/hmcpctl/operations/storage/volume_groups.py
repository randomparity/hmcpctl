"""Resolve VIOS selectors and expose the verified volume-group lifecycle results."""

from __future__ import annotations

from urllib.parse import quote

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.volume_group_inventory import read_inventory
from hmcpctl.documents.storage import (
    check_volume_names,
    checked_storage_selector,
    checked_storage_system,
)
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import is_uuid, summary_matching

from ...client import volume_group_lifecycle
from ...client.core import HMCClient
from ...xmlutil import leaf_text
from .resources import StorageMutationResult

__all__ = ["delete_volume_group", "extend_volume_group", "reduce_volume_group"]


async def _target(
    hmc: HMCClient, selector: str, system_selector: str | None
) -> tuple[str, volume_group_lifecycle.VerifiedVIOS | None]:
    checked_storage_selector(selector, "VIOS")
    system = None
    system_name = None
    system_selector = checked_storage_system(system_selector)
    if system_selector is not None:
        if is_uuid(system_selector):
            system = system_selector
        else:
            system_name = system_selector
            summaries = []
            for row in await hmc._system_summaries(require_complete=True):
                if (
                    not isinstance(row, dict)
                    or not isinstance(row.get("SystemName"), str)
                    or not row["SystemName"].strip()
                    or not isinstance(row.get("UUID"), str)
                    or not is_uuid(row["UUID"])
                ):
                    raise HMCError(
                        "incomplete managed-system name or UUID in selector inventory"
                    )
                summaries.append({"SystemName": row["SystemName"], "UUID": row["UUID"]})
            match = summary_matching(summaries, system_selector)
            if match is None:
                raise ValueError(
                    f"No identified managed system matches {system_selector!r}"
                )
            system = match["UUID"]
            if any(
                resource_uuid_key(row["UUID"]) == resource_uuid_key(system)
                and row["SystemName"] != system_selector
                for row in summaries
            ):
                raise HMCError(
                    "managed-system inventory reports conflicting names for the selected UUID"
                )
    uuid_selector = is_uuid(selector)
    if uuid_selector and system is None:
        return selector, None
    if system is not None:
        inventory = await hmc._guarded_peers(system)
    else:
        path = f"/rest/api/uom/VirtualIOServer/search/(PartitionName=={quote(selector, safe='')})"
        inventory = await read_inventory(
            hmc, path, "VirtualIOServer", {}, collection=True
        )
    matches = []
    seen = set()
    for entry in inventory:
        identity = volume_group_lifecycle.vios_identity(entry)
        key = resource_uuid_key(identity[0])
        if key in seen:
            raise HMCError("duplicate VIOS UUID in selector inventory")
        seen.add(key)
        if (uuid_selector and key == resource_uuid_key(selector)) or (
            not uuid_selector and identity[1] == selector
        ):
            matches.append((identity, entry))
    if len(matches) != 1:
        raise ValueError(
            f"Requested VIOS {selector!r} has {len(matches)} matching resources; inspect VIOS inventory"
        )
    (key, name, owner), selected = matches[0]
    # vios_identity corroborates both fields but returns a comparison key.
    uuid = selected.get("UUID") or leaf_text(selected["Resource"]["PartitionUUID"])
    if not isinstance(uuid, str):
        raise HMCError("VIOS inventory has no usable UUID")
    detail = await hmc._guarded_vios(uuid)
    actual, actual_name, actual_owner = volume_group_lifecycle.vios_identity(detail)
    if (
        resource_uuid_key(actual) != resource_uuid_key(key)
        or actual_name != name
        or resource_uuid_key(actual_owner) != resource_uuid_key(owner)
        or (
            system is not None and resource_uuid_key(owner) != resource_uuid_key(system)
        )
    ):
        raise HMCError(
            "VIOS detail name or managed system conflicts with the authorized target"
        )
    return uuid, volume_group_lifecycle.VerifiedVIOS(
        detail,
        selected,
        inventory if system is not None else None,
        None if uuid_selector else selector,
        system_name,
    )


async def extend_volume_group(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg: str,
    physical_volumes: list[str],
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Add free physical volumes to a volume group and prove it by readback.

    Raises:
        ValueError: If the group is rootvg, a selector does not resolve, or a
            physical volume is not free.
        HMCError: If a read or the write fails, or the readback does not show
            exactly the added members.
    """
    checked_storage_selector(vg, "volume group")
    requested = check_volume_names(physical_volumes)
    vios_uuid, detail = await _target(hmc, vios_name_or_uuid, system_name_or_uuid)
    return StorageMutationResult.from_raw(
        await volume_group_lifecycle.extend_volume_group(
            hmc, vios_uuid, vg, requested, verified_vios=detail
        )
    )


async def reduce_volume_group(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg: str,
    physical_volume: str,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Remove one physical volume from an empty volume group and prove it.

    Raises:
        ValueError: If the group is rootvg, a selector does not resolve, or the
            group is not empty.
        HMCError: If the client refuses the member (absent or last), a read or
            the write fails, or the readback shows another membership.
    """
    checked_storage_selector(vg, "volume group")
    checked_storage_selector(physical_volume, "physical volume")
    vios_uuid, detail = await _target(hmc, vios_name_or_uuid, system_name_or_uuid)
    return StorageMutationResult.from_raw(
        await volume_group_lifecycle.reduce_volume_group(
            hmc, vios_uuid, vg, physical_volume, verified_vios=detail
        )
    )


async def delete_volume_group(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg: str,
    *,
    acknowledge_data_loss: bool = False,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Delete an empty, unmapped volume group and prove it is gone.

    Raises:
        ValueError: If the group is rootvg, consent is missing, a selector does
            not resolve, the group is not empty, or a member backs a mapping.
        HMCError: If a read or the DELETE fails, or the group is still listed.
    """
    checked_storage_selector(vg, "volume group")
    vios_uuid, detail = await _target(hmc, vios_name_or_uuid, system_name_or_uuid)
    return StorageMutationResult.from_raw(
        await volume_group_lifecycle.delete_volume_group(
            hmc,
            vios_uuid,
            vg,
            acknowledge_data_loss=acknowledge_data_loss,
            verified_vios=detail,
        )
    )
