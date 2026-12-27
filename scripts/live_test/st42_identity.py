"""Observe the released ST42 disk or disk pair through native inventories and the VIOS CLI."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client import volume_group_lifecycle
from hmcpctl.client.volume_group_lifecycle import vios_identity
from hmcpctl.documents.storage import (
    device_identity,
    entry_identity,
    named_storage_children,
    volume_group_state,
)
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.volume_groups import _target
from hmcpctl.resource_identity import is_uuid
from hmcpctl.xmlutil import leaf_text

from .arms.storage import vios_command
from .arms.storage_volume_group import _PV, configured_scratch, physical_volumes

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
PVID = re.compile(r"[0-9a-fA-F]{16}")
COMMANDS = (
    "lspv -field pvname pvid vgname -fmt :",
    "lspv -free -field pvname pvid size -fmt :",
    "lsvg",
)


@dataclass(frozen=True)
class Release:
    system: str
    vios: str
    disk: str
    pvid: str
    group: str

    def __post_init__(self):
        if not all(
            isinstance(value, str)
            for value in (self.system, self.vios, self.disk, self.pvid, self.group)
        ):
            raise TypeError("ST42 release values must be strings")
        if (
            any(
                not _NAME.fullmatch(name) or is_uuid(name)
                for name in (self.system, self.vios)
            )
            or not configured_scratch(self.disk, self.group)
            or not PVID.fullmatch(self.pvid)
            or int(self.pvid, 16) == 0
        ):
            raise ValueError(
                "ST42 requires named system/VIOS, released hdisk and PVID, and run-only group"
            )
        object.__setattr__(self, "pvid", self.pvid.lower())


@dataclass(frozen=True)
class Second:
    """The second released disk of the opt-in two-disk membership run."""

    disk: str
    pvid: str

    def __post_init__(self):
        if not isinstance(self.disk, str) or not isinstance(self.pvid, str):
            raise TypeError("ST42 second-disk values must be strings")
        if (
            not _PV.fullmatch(self.disk)
            or not PVID.fullmatch(self.pvid)
            or int(self.pvid, 16) == 0
        ):
            raise ValueError("ST42 second disk requires a released hdisk and PVID")
        object.__setattr__(self, "pvid", self.pvid.lower())

    def check_distinct(self, release):
        if self.disk == release.disk or self.pvid == release.pvid:
            raise ValueError(
                "ST42 second disk repeats the first released disk name or PVID"
            )
        return self


@dataclass(frozen=True)
class Target:
    system_uuid: str
    vios_uuid: str
    partition_id: int


@dataclass(frozen=True)
class Group:
    name: str
    uuid: str
    disk: str
    native_ids: tuple[str, str]
    backing: tuple[object, object]
    second: tuple[str, tuple[str, str]] | None = None

    @property
    def members(self):
        pinned = {self.disk: tuple(self.native_ids)}
        if self.second is not None:
            pinned[self.second[0]] = tuple(self.second[1])
        return pinned

    def extended(self, second, ids):
        return replace(self, second=(second.disk, ids))

    def reduced(self):
        return replace(self, second=None)

    def verify(self, entry):
        state = volume_group_state(entry, self.uuid, "ST42 pinned group")
        members = self.members
        if (
            state.name != self.name
            or state.pvs != members.keys()
            or not state.empty
            or any(
                state.pv_identities[alias][:2] != ids for alias, ids in members.items()
            )
            or any(
                pin is not None and pin != observed
                for pin, observed in zip(
                    self.backing, state.group_identifiers, strict=True
                )
            )
        ):
            raise ValueError(
                "ST42 group identity, membership or occupancy differs from its verified receipt"
            )
        return state


def partition_id(value):
    number = leaf_text(value)
    if not isinstance(number, str) or not re.fullmatch("[1-9][0-9]*", number):
        raise ValueError("ST42 VIOS partition number is unreadable")
    return int(number)


async def cli_read(call, command):
    status, data = await call("hmc_run_command", cmd=command)
    if status != "PASS" or not isinstance(data, str):
        raise ValueError("ST42 independent CLI inventory is unreadable")
    return data


def _cli_vios(text):
    peers, names, numbers, ids = {}, set(), set(), set()
    for line in text.splitlines():
        fields = line.split(",")
        if len(fields) != 4:
            raise ValueError("ST42 CLI partition inventory is incomplete")
        name, number, kind, uid = fields
        number = partition_id(number)
        if (
            not name
            or not is_uuid(uid)
            or name in names
            or number in numbers
            or (key := resource_uuid_key(uid)) in ids
        ):
            raise ValueError("ST42 CLI partition identity is ambiguous")
        names.add(name)
        numbers.add(number)
        ids.add(key)
        if kind == "vioserver":
            peers[key] = (name, number)
    return peers


async def _resolve(call, release, native):
    selected, verified = await _target(native, release.vios, release.system)
    if verified is None or verified.peers is None or verified.selection is None:
        raise ValueError("ST42 could not resolve a scoped VIOS and its peers")
    uid = resource_uuid_key(selected)
    owner, name, system = vios_identity(verified.detail)
    if (
        owner != uid
        or name != release.vios
        or len(verified.peers) > volume_group_lifecycle.MAX_INSPECTED_VIOS
    ):
        raise ValueError("ST42 native target differs from released VIOS")
    peers = _cli_vios(
        await cli_read(
            call, f"lssyscfg -r lpar -m {release.system} -F name,lpar_id,lpar_env,uuid"
        )
    )
    if set(peers) != {vios_identity(row)[0] for row in verified.peers}:
        raise ValueError("ST42 CLI and native scoped VIOS sets disagree")
    for row in [*verified.peers, verified.detail]:
        peer, peer_name, peer_system = vios_identity(row)
        resource = row["Resource"]
        if (
            peer_system != system
            or peers[peer][0] != peer_name
            or (
                "SystemName" in resource
                and leaf_text(resource["SystemName"]) != release.system
            )
            or (
                "PartitionID" in resource
                and partition_id(resource["PartitionID"]) != peers[peer][1]
            )
        ):
            raise ValueError("ST42 CLI and native VIOS identity disagree")
    for row in (verified.selection, verified.detail):
        if partition_id(row["Resource"].get("PartitionID")) != peers[uid][1]:
            raise ValueError("ST42 released VIOS partition number is unconfirmed")
    native.peers = peers
    return Target(system, uid, peers[uid][1]), verified


def _disk_table(raw, *, free=False):
    rows = physical_volumes(raw, free=free)
    if rows is None:
        raise ValueError("ST42 physical-volume table is unreadable")
    return {name: (pvid.lower(), value) for name, (pvid, value) in rows.items()}


@dataclass(frozen=True)
class Snapshot:
    target: Target
    inventory: dict
    free: dict
    groups: dict
    native_ids: tuple[str, str]
    neighbors: tuple = ()
    second_ids: tuple[str, str] | None = None

    def with_group(self, release, uid, second=None):
        """Derive the expected snapshot while the run group holds A, or A and *second*."""
        owned = {release.disk: (release.pvid, release.group)}
        neighbors = self.neighbors
        if second is not None:
            if self.second_ids is None:
                raise ValueError("ST42 baseline lacks the second disk's identity")
            owned[second.disk] = (second.pvid, release.group)
            neighbors = tuple(
                sorted((*neighbors, (uid, second.disk, *self.second_ids)))
            )
        return replace(
            self,
            inventory=self.inventory | owned,
            free={name: row for name, row in self.free.items() if name not in owned},
            groups=self.groups | {release.group: uid},
            neighbors=neighbors,
        )


def _group_inventory(entries, release, native_ids, group):
    groups, assignments, owners, selected = {}, {}, [], None
    neighbors = []
    pinned = None if group is None else resource_uuid_key(group.uuid)
    for entry in entries:
        uid = entry_identity(entry, "VolumeGroup")
        state = volume_group_state(entry, uid, "ST42 group inventory")
        if state.name in groups or uid in groups.values():
            raise ValueError("ST42 local group inventory is ambiguous")
        groups[state.name] = uid
        if group and uid == pinned:
            selected = group.verify(entry)
        for alias, identities in state.pv_identities.items():
            if alias in assignments:
                raise ValueError(
                    "ST42 native disk has conflicting local group assignments"
                )
            assignments[alias] = state.name
            if alias != release.disk:
                neighbors.append((uid, alias, *identities[:2]))
            if alias == release.disk or identities[0] == native_ids[0]:
                if alias != release.disk or identities[:2] != native_ids:
                    raise ValueError("ST42 group advertises conflicting disk identity")
                owners.append(uid)
    if group is None:
        if owners or release.group in groups:
            raise ValueError(
                "ST42 native disk already has a group owner or scratch name is occupied"
            )
    elif owners != [pinned] or groups.get(release.group) != pinned:
        raise ValueError("ST42 released disk lacks its single pinned native owner")
    if selected is not None:
        volume_group_lifecycle._check_other_backings(
            entries, group.uuid, selected, "ST42 pinned group"
        )
    return groups, assignments, selected, tuple(sorted(neighbors))


def _native_disk(paths, disk, owned):
    pv = paths.get(disk)
    if pv is None or leaf_text(pv.get("AvailableForUsage")) != (
        "false" if owned else "true"
    ):
        raise ValueError("ST42 native disk availability contradicts required ownership")
    device, volume = device_identity(pv), leaf_text(pv.get("VolumeUniqueID"))
    if not isinstance(volume, str) or not volume.strip():
        raise ValueError("ST42 released disk lacks its native volume identity")
    return device, volume


def _second_holders(neighbors, second, ids):
    return [row for row in neighbors if row[1] == second.disk or row[2] == ids[0]]


async def observe(call, release, native, *, group=None, second=None):
    """Observe the released disks free/restored or held by the pinned group; never write.

    With *second*, disk B is bound too: free unless the pinned group lists it.
    """
    extended = group is not None and group.second is not None
    if extended and (second is None or group.second[0] != second.disk):
        raise ValueError("ST42 pinned group names an unconfigured second disk")
    target, verified = await _resolve(call, release, native)
    paths = named_storage_children(
        verified.detail["Resource"].get("PhysicalVolumes"),
        "PhysicalVolume",
        "VolumeName",
    )
    device, volume = _native_disk(paths, release.disk, group is not None)
    second_ids = None if second is None else _native_disk(paths, second.disk, extended)
    if second_ids is not None and second_ids[0] == device:
        raise ValueError("ST42 released disks share a native device identity")
    entries = await native._guarded_groups(target.vios_uuid)
    groups, assignments, selected, neighbors = _group_inventory(
        entries, release, (device, volume), group
    )
    if (
        group
        and group.verify(await native._guarded_group(target.vios_uuid, group.uuid))
        != selected
    ):
        raise ValueError("ST42 pinned group listing and detail disagree")
    checks = [(release.disk, device, volume, group is None)]
    if second is not None and second_ids is not None:
        expected = (
            [(group.uuid, second.disk, *second_ids)] if group and extended else []
        )
        if _second_holders(neighbors, second, second_ids) != expected:
            raise ValueError("ST42 second disk has an unexpected native group owner")
        checks.append((second.disk, *second_ids, not extended))
    native.disk_ids = (device, volume)
    native.second_ids = second_ids
    for row in [*verified.peers, verified.detail]:
        native.check_vios(row)
    for disk, disk_device, disk_volume, candidate in checks:
        member_ids = await volume_group_lifecycle._verify_devices(
            native,
            verified,
            group.uuid if group else "",
            entries,
            {disk: disk_device},
            extending=candidate,
        )
        if member_ids.get(disk) != disk_volume:
            raise HMCError(
                "ST42 native VIOS views disagree on the released volume identity"
            )
    raw = [
        await cli_read(call, vios_command(release.system, target.partition_id, cmd))
        for cmd in COMMANDS
    ]
    inventory, free = _disk_table(raw[0]), _disk_table(raw[1], free=True)
    names = raw[2].splitlines()
    if (
        not names
        or len(names) != len(set(names))
        or set(names) != set(groups)
        or {alias: owner for alias, (_, owner) in inventory.items() if owner != "None"}
        != assignments
        or any(
            inventory.get(name) != (pvid, "None") for name, (pvid, _) in free.items()
        )
        or [alias for alias, (pvid, _) in inventory.items() if pvid == release.pvid]
        != [release.disk]
        or inventory.get(release.disk)
        != (release.pvid, release.group if group else "None")
        or (release.disk in free) != (group is None)
        or (second is not None and not _cli_second(inventory, free, second, group))
    ):
        raise ValueError(
            "ST42 released CLI disk identity, owner or group inventories disagree"
        )
    return Snapshot(
        target, inventory, free, groups, (device, volume), neighbors, second_ids
    )


def _cli_second(inventory, free, second, group):
    owner = group.name if group is not None and group.second else "None"
    return (
        [alias for alias, (pvid, _) in inventory.items() if pvid == second.pvid]
        == [second.disk]
        and inventory.get(second.disk) == (second.pvid, owner)
        and (second.disk in free) == (owner == "None")
    )
