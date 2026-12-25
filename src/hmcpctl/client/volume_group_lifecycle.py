"""Guarded volume-group extend, reduce and delete (ADR 0379).

The client writers own the structural checks on the document they post. This
module owns the policy guards that need other reads (rootvg, consent, free
physical volumes, an empty group, mapped members) and the readback that proves
the change. Every guard fails closed on a field it cannot read.

The HMC does not enforce If-Match on VolumeGroup writes (ADR 0328): callers must
serialize writers to one VIOS's storage for the whole operation.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from .._resource_uuid import is_uuid, resource_uuid_key
from ..documents.storage import (
    VolumeGroupState,
    check_volume_names,
    checked_storage_selector,
    device_identity,
    entry_identity,
    group_backing_identifiers,
    named_storage_children,
    refuse_system_group,
    require_empty_group,
    select_volume_group,
    storage_items,
    storage_mapping_id,
    unlisted_root_disk,
    verify_physical_disk_identities,
    volume_group_state,
)
from ..errors import HMCError, HMCTLSFingerprintError
from ..xmlutil import leaf_text
from .client_contracts import VolumeGroupLifecycleClient
from .volume_group_inventory import is_plain_link


class VolumeGroupPreparationError(HMCError):
    """A read or local check failed before the VolumeGroup POST was sent."""

    def __init__(self, original: HMCError) -> None:
        super().__init__("VolumeGroup preparation failed before POST")
        self.args = original.args
        self.status_code = original.status_code
        self.body = original.body


@dataclass(frozen=True)
class VerifiedVIOS:
    detail: dict[str, Any]
    selection: dict[str, Any] | None = None
    peers: list[dict[str, Any]] | None = None
    selected_name: str | None = None
    system_name: str | None = None


MAX_INSPECTED_VIOS = 64


def _identified_target(device: object) -> bool:
    if not isinstance(device, Mapping):
        return False
    name = leaf_text(device.get("TargetName"))
    identity = leaf_text(device.get("UniqueDeviceID", name))
    return (
        isinstance(name, str)
        and bool(name.strip())
        and isinstance(identity, str)
        and bool(identity.strip())
    )


def _record_mapping(
    observations: dict[str, dict[str, object]],
    mapping: Mapping[str, Any],
    kind: str,
    name: str,
    backing: Mapping[str, Any],
    target: Mapping[str, Any],
    vios: str,
) -> dict[str, object]:
    mapping_id = storage_mapping_id(mapping)
    if mapping_id is None:
        raise HMCError("storage mapping has no valid adapter and target identity")
    claim: dict[str, object] = {"kind": kind, "name": name}
    for field in (
        "UniqueDeviceID",
        "VolumeUniqueID",
        "MediaUDID",
        "UnitUDID",
        "LogicalUnitUDID",
        "UDID",
    ):
        if field in backing:
            identity = leaf_text(backing[field])
            if not isinstance(identity, str) or not identity.strip():
                raise HMCError("storage mapping has an unreadable backing identity")
            claim[field] = identity
    adapter = mapping["ServerAdapter"]
    for label, element in (("adapter", adapter), ("target", target)):
        if "UniqueDeviceID" in element:
            claim[label] = leaf_text(element["UniqueDeviceID"])
    if "VolumeGroup" in backing:
        link = backing["VolumeGroup"]
        if (
            not isinstance(link, Mapping)
            or not isinstance(link.get("href"), str)
            or link.get("rel") != "related"
        ):
            raise HMCError("storage mapping has an unverified group association")
        claim["group"] = _scoped_group_link(link["href"], vios)
    known = observations.setdefault(mapping_id, {})
    if any(key in known and known[key] != value for key, value in claim.items()):
        raise HMCError(
            f"VIOS mapping {mapping_id!r} reports conflicting storage identities"
        )
    known.update(claim)
    return known


def _backings(
    mappings: list[dict[str, Any]],
    observations: dict[str, dict[str, object]],
    vios: str,
) -> Iterator[tuple[str, str, Mapping[str, Any], dict[str, object]]]:
    for mapping in mappings:
        if not isinstance(mapping, Mapping):
            raise HMCError("VIOS mapping collection has an unreadable entry")
        storage = mapping.get("Storage")
        adapter = mapping.get("ServerAdapter")
        target = mapping.get("TargetDevice")
        if (
            not isinstance(adapter, Mapping)
            or not isinstance(leaf_text(adapter.get("AdapterName")), str)
            or not leaf_text(adapter["AdapterName"])
        ):
            raise HMCError(
                "storage mapping has no identifiable server adapter for its backing storage"
            )
        backing_name = leaf_text(adapter.get("BackingDeviceName"))
        if storage in (None, "") and not backing_name:
            if target in (None, ""):
                continue
            if (
                isinstance(target, Mapping)
                and set(target) == {"VirtualOpticalTargetDevice"}
                and _identified_target(target["VirtualOpticalTargetDevice"])
            ):
                _record_mapping(
                    observations,
                    mapping,
                    "empty optical",
                    "",
                    {},
                    target["VirtualOpticalTargetDevice"],
                    vios,
                )
                continue
        if not isinstance(storage, Mapping) or len(storage) != 1:
            raise HMCError("storage mapping has missing or ambiguous backing storage")
        kind, backing = next(iter(storage.items()))
        fields = {
            "PhysicalVolume": ("VolumeName", "PhysicalVolumeVirtualTargetDevice"),
            "VirtualDisk": ("DiskName", "LogicalVolumeVirtualTargetDevice"),
            "VirtualOpticalMedia": ("MediaName", "VirtualOpticalTargetDevice"),
            "LogicalUnit": (
                "UnitName",
                "SharedStoragePoolLogicalUnitVirtualTargetDevice",
            ),
        }
        if kind not in fields or not isinstance(backing, Mapping):
            raise HMCError("storage mapping has unidentified backing storage")
        field, target_kind = fields[kind]
        name = leaf_text(backing.get(field))
        if not isinstance(name, str) or not name or backing_name != name:
            raise HMCError(
                "storage mapping has missing or conflicting backing identities"
            )
        if not isinstance(target, Mapping) or set(target) != {target_kind}:
            raise HMCError("storage mapping has missing or conflicting target kind")
        if not _identified_target(target[target_kind]):
            raise HMCError("storage mapping has no single identified target device")
        known = _record_mapping(
            observations, mapping, kind, name, backing, target[target_kind], vios
        )
        yield kind, name, backing, known


def _group_members(listing: list[dict[str, Any]]) -> dict[str, Mapping[str, Any]]:
    members: dict[str, Mapping[str, Any]] = {}
    identities: set[str] = set()
    for entry in listing:
        resource = entry.get("Resource", entry)
        group = leaf_text(resource.get("GroupName"))
        if not isinstance(group, str) or not group.strip():
            raise HMCError("volume group inventory contains an incomplete group name")
        pvs = named_storage_children(
            resource.get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
        )
        if not pvs:
            raise HMCError(
                "volume group inventory has incomplete physical-volume membership"
            )
        for name, pv in pvs.items():
            if (
                "AvailableForUsage" in pv
                and leaf_text(pv["AvailableForUsage"]) != "false"
            ):
                raise HMCError("owned physical volume reports conflicting availability")
            identity = device_identity(pv)
            if name in members or identity in identities:
                raise HMCError(
                    "volume group inventory contains conflicting physical-volume ownership; inspect rootvg and the selected group"
                )
            members[name] = pv
            identities.add(identity)
    return members


def _parent_reference(resource: Mapping[str, Any], *, plain: bool = True) -> str:
    parent = resource.get("AssociatedManagedSystem")
    link = parent.get("href") if isinstance(parent, Mapping) else None
    readable = isinstance(link, str) and (not plain or is_plain_link(link))
    path = urlsplit(link).path if readable else ""
    prefix, separator, system_uuid = path.rpartition("/ManagedSystem/")
    if not separator or prefix != "/rest/api/uom" or not is_uuid(system_uuid):
        raise HMCError("the managed system for the VIOS inventory is unverified")
    return system_uuid


def parent_system(resource: Mapping[str, Any], *, plain: bool = True) -> str:
    """Only readers of partition links pass ``plain=False``."""
    system_uuid = _parent_reference(resource, plain=plain)
    return resource_uuid_key(system_uuid)


def group_system(rows: list[dict[str, Any]], scope: str | None) -> str | None:
    """Carry any observed system through group selection and the detail read."""
    for row in rows:
        resource = row.get("Resource")
        if isinstance(resource, Mapping) and "AssociatedManagedSystem" in resource:
            system = parent_system(resource)
            if scope is not None and (
                not is_uuid(scope) or system != resource_uuid_key(scope)
            ):
                raise HMCError("Conflicting VolumeGroup parent. Refresh the VIOS.")
            scope = system
    return scope


def vios_identity(entry: Mapping[str, Any]) -> tuple[str, str, str]:
    uuid = entry_identity(entry, "VirtualIOServer")
    resource = entry["Resource"]
    name = leaf_text(resource.get("PartitionName"))
    if (
        leaf_text(resource.get("PartitionType")) != "Virtual IO Server"
        or not leaf_text(resource.get("PartitionUUID"))
        or not isinstance(name, str)
        or not name.strip()
    ):
        raise HMCError(
            "VIOS inventory has an incomplete partition name or PartitionUUID"
        )
    return uuid, name, parent_system(resource)


def _scoped_group_link(href: str, vios: str) -> str:
    parts = urlsplit(href).path.split("/") if is_plain_link(href) else []
    if (
        len(parts) != 8
        or parts[:5] != ["", "rest", "api", "uom", "VirtualIOServer"]
        or not is_uuid(parts[5])
        or not is_uuid(vios)
        or resource_uuid_key(parts[5]) != resource_uuid_key(vios)
        or parts[6] != "VolumeGroup"
        or not is_uuid(parts[7])
    ):
        raise HMCError(
            "VIOS StoragePools or virtual disk contains a conflicting VolumeGroup link"
        )
    return resource_uuid_key(parts[7])


def _reconcile_groups(
    vios_uuid: str, resource: Mapping[str, Any], listing: list[dict[str, Any]]
) -> None:
    observed = _inventory_ids(listing)
    if "StoragePools" not in resource:
        return
    advertised: set[str] = set()
    for link in storage_items(resource["StoragePools"], "link"):
        if (
            not isinstance(link, Mapping)
            or link.get("rel") != "related"
            or not isinstance(link.get("href"), str)
        ):
            raise HMCError("VIOS StoragePools contains an unreadable link")
        group_key = _scoped_group_link(link["href"], vios_uuid)
        if group_key in advertised:
            raise HMCError("VIOS StoragePools contains a duplicate VolumeGroup link")
        advertised.add(group_key)
    if observed != advertised:
        raise HMCError("VIOS StoragePools and VolumeGroup inventory disagree")


def _physical_paths(
    resource: Mapping[str, Any], groups: Mapping[str, Mapping[str, Any]]
) -> dict[str, Mapping[str, Any]]:
    if "PhysicalVolumes" not in resource:
        raise HMCError("incomplete VIOS physical-volume inventory")
    pvs = named_storage_children(
        resource["PhysicalVolumes"], "PhysicalVolume", "VolumeName"
    )
    ids = [device_identity(pv) for pv in pvs.values()]
    if len(ids) != len(set(ids)):
        raise HMCError("VIOS physical inventory has conflicting device aliases")
    for name, member in groups.items():
        if (
            name not in pvs
            or device_identity(pvs[name]) != device_identity(member)
            or (
                "VolumeUniqueID" in member
                and "VolumeUniqueID" in pvs[name]
                and leaf_text(member["VolumeUniqueID"])
                != leaf_text(pvs[name]["VolumeUniqueID"])
            )
        ):
            raise HMCError(
                f"VolumeGroup member {name!r} differs from the VIOS physical inventory"
            )
    return pvs


def _repository(row: Mapping[str, Any]) -> tuple[object, ...]:
    media = named_storage_children(
        row.get("OpticalMedia"), "VirtualOpticalMedia", "MediaName"
    )
    return (
        leaf_text(row.get("RepositoryName")),
        leaf_text(row.get("RepositorySize")),
        tuple(
            sorted(
                (
                    name,
                    leaf_text(m.get("MediaUDID")),
                    leaf_text(m.get("Size")),
                    leaf_text(m.get("MountType")),
                )
                for name, m in media.items()
            )
        ),
    )


def _owners(
    groups: list[dict[str, Any]], views: list[Mapping[str, Any]]
) -> tuple[dict[str, VolumeGroupState], str | None]:
    states = {
        entry_identity(g, "VolumeGroup"): volume_group_state(
            g, entry_identity(g, "VolumeGroup"), "volume group ownership"
        )
        for g in groups
    }
    owners = [
        (uuid, repo) for uuid, sg in states.items() for repo in sg.repositories.values()
    ]
    if len(owners) > 1:
        raise HMCError("VIOS groups report multiple repository owners")
    expected = [_repository(repo) for _, repo in owners]
    for view in views:
        if "MediaRepositories" in view:
            reported = named_storage_children(
                view["MediaRepositories"], "VirtualMediaRepository", "RepositoryName"
            )
            if [_repository(row) for row in reported.values()] != expected:
                raise HMCError(
                    "VIOS and group inventories disagree about repository ownership"
                )
    return states, owners[0][0] if owners else None


def _backing_owner(
    kind: str,
    name: str,
    backing: Mapping[str, Any],
    vios: str,
    groups: Mapping[str, VolumeGroupState],
    repository_owner: str | None,
    entries: list[dict[str, Any]],
) -> str:
    if kind == "VirtualOpticalMedia":
        if repository_owner is not None:
            for repo in groups[repository_owner].repositories.values():
                media = named_storage_children(
                    repo.get("OpticalMedia"), "VirtualOpticalMedia", "MediaName"
                )
                if name in media and _same_advertised_id(
                    backing, media[name], "MediaUDID"
                ):
                    return repository_owner
    else:
        link = backing.get("VolumeGroup")
        owners = [
            group_key
            for group_key, group in groups.items()
            if name in group.disks
            and _same_advertised_id(backing, group.disks[name], "UniqueDeviceID")
        ]
        if link is not None:
            href = link.get("href") if isinstance(link, Mapping) else None
            if (
                not isinstance(href, str)
                or not isinstance(link, Mapping)
                or link.get("rel") != "related"
            ):
                raise HMCError(
                    "virtual disk mapping has an unverified group association"
                )
            linked = _scoped_group_link(href, vios)
            if unlisted_root_disk(linked, entries, backing):
                return linked
            owners = [key for key in owners if key == linked]
        if len(owners) == 1:
            owner = owners[0]
            disk = groups[owner].disks[name]
            if "UniqueDeviceID" in disk:
                identity = device_identity(disk)
                if any(
                    "UniqueDeviceID" in other and device_identity(other) == identity
                    for key, group in groups.items()
                    if key != owner
                    for other in group.disks.values()
                ):
                    raise HMCError(
                        "mapped virtual disk identity has conflicting volume group owners"
                    )
            return owner
    raise HMCError(f"cannot attribute mapped {kind} {name!r} to one volume group")


def _same_advertised_id(
    left: Mapping[str, Any], right: Mapping[str, Any], key: str
) -> bool:
    advertised = leaf_text(left.get(key))
    return key not in left or (
        isinstance(advertised, str)
        and bool(advertised)
        and advertised == leaf_text(right.get(key))
    )


def _reconcile_physical_claims(
    known: dict[str, object], disk: Mapping[str, Any], *, candidate: bool = False
) -> None:
    keys = ("ReservePolicy", "ReservePolicyAlgorithm")
    if candidate:
        keys += ("IsFibreChannelBacked", "IsISCSIBacked")
    for key in keys:
        if key in disk:
            value = leaf_text(disk[key])
            if known.setdefault(key, value) != value:
                raise HMCError(
                    f"physical inventories disagree on {key} for {leaf_text(disk.get('VolumeName'))!r}"
                )


def _record_secondary_id(
    known: dict[str, object], name: str, disk: Mapping[str, Any]
) -> None:
    if "VolumeUniqueID" in disk:
        secondary = leaf_text(disk["VolumeUniqueID"])
        if known.setdefault(name, secondary) != secondary:
            raise HMCError(
                f"physical inventories disagree on VolumeUniqueID for {name!r}"
            )


def _physical_mapping_identity(
    name: str,
    backing: Mapping[str, Any],
    paths: dict[str, str],
    names_by_id: dict[str, str],
    secondary_ids: dict[str, object],
) -> str:
    identity = device_identity(backing)
    if (
        paths.setdefault(name, identity) != identity
        or names_by_id.setdefault(identity, name) != name
    ):
        raise HMCError(
            f"mapped physical volume {name!r} conflicts with its VIOS device identity"
        )
    _record_secondary_id(secondary_ids, name, backing)
    return identity


def _inspect_consumers(
    vios: str,
    views: list[Mapping[str, Any]],
    groups: list[dict[str, Any]],
    affected: Mapping[str, str],
    selected_group: str,
    *,
    local: bool,
    extending: bool,
) -> dict[str, object]:
    members = _group_members(groups)
    referenced = set(affected.values())
    states, repo_owner = _owners(groups, views)
    aliases = set(affected) if local else set()
    observed: dict[str, str] | None = None
    scalar_claims: dict[str, dict[str, object]] = {}
    secondary_ids: dict[str, object] = {}
    for name, disk in members.items():
        _record_secondary_id(secondary_ids, name, disk)
    for view in views:
        _reconcile_groups(vios, view, groups)
        if "PhysicalVolumes" in view:
            pvs = _physical_paths(view, members)
            for name in members:
                if leaf_text(pvs[name].get("AvailableForUsage")) != "false":
                    raise HMCError(
                        f"VIOS physical inventory does not confirm group member {name!r} is in use"
                    )
            identities = {name: device_identity(pv) for name, pv in pvs.items()}
            if observed is not None and identities != observed:
                raise HMCError(
                    "VIOS physical inventories disagree about disk names and identities"
                )
            observed = identities
            for name, disk in pvs.items():
                _record_secondary_id(secondary_ids, name, disk)
            paths = {
                name: ident for name, ident in identities.items() if ident in referenced
            }
            if local and paths != affected:
                raise HMCError(
                    "local disk name and device identity differ in system inventory"
                )
            if any(
                leaf_text(pvs[n].get("AvailableForUsage"))
                != ("false" if local and n in members else "true")
                for n in paths
            ):
                raise HMCError("a selected disk path is occupied or cannot be verified")
            for name in paths:
                known = scalar_claims.setdefault(name, {})
                if local and name in members:
                    _reconcile_physical_claims(known, members[name])
                _reconcile_physical_claims(
                    known,
                    pvs[name],
                    candidate=local and extending and name not in members,
                )
            aliases.update(paths)
    physical_paths = observed if observed is not None else {}
    physical_names = {identity: name for name, identity in physical_paths.items()}
    mappings: dict[str, dict[str, object]] = {}
    for view in views:
        if "VirtualSCSIMappings" not in view:
            continue
        rows = storage_items(view["VirtualSCSIMappings"], "VirtualSCSIMapping")
        for kind, name, backing, known_mapping in _backings(rows, mappings, vios):
            if kind == "PhysicalVolume":
                identity = _physical_mapping_identity(
                    name, backing, physical_paths, physical_names, secondary_ids
                )
                if identity in referenced or name in aliases:
                    if not local:
                        raise HMCError("another VIOS uses the selected disk")
                    raise ValueError(
                        "selected physical volumes back virtual SCSI mappings; a selected disk backs a virtual SCSI mapping"
                    )
            elif kind in {
                "VirtualDisk",
                "VirtualOpticalMedia",
            }:
                owner = _backing_owner(
                    kind, name, backing, vios, states, repo_owner, groups
                )
                if known_mapping.setdefault("group", owner) != owner:
                    raise HMCError(
                        "VIOS mapping observations resolve to conflicting volume group owners"
                    )
                if local and not extending and owner == selected_group:
                    raise HMCError("selected volume group still owns mapped storage")
    if not local and referenced.intersection(
        device_identity(pv) for pv in members.values()
    ):
        raise HMCError("another VIOS uses the selected disk")

    return secondary_ids


async def _verify_devices(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    target: VerifiedVIOS,
    vg_uuid: str,
    groups: list[dict[str, Any]],
    affected: dict[str, str],
    *,
    extending: bool,
    vios_uuid: str | None = None,
) -> dict[str, object]:
    identity = vios_identity(target.detail)
    if vios_uuid is None:
        vios_uuid = target.detail["UUID"]
    if identity[0] != resource_uuid_key(vios_uuid):
        raise HMCError("VIOS detail conflicts with the selected VIOS")
    entries = (
        target.peers
        if target.peers is not None
        else await hmc._guarded_peers(_parent_reference(target.detail["Resource"]))
    )
    if len(entries) > MAX_INSPECTED_VIOS:
        raise HMCError(
            f"cannot inspect more than {MAX_INSPECTED_VIOS} VIOS entries per mutation"
        )
    peers = {}
    for entry in entries:
        key = vios_identity(entry)
        if key[0] in peers or key[2] != identity[2]:
            raise HMCError("duplicate or conflicting VIOS in managed-system inventory")
        peers[key[0]] = (key, entry)
    if identity[0] not in peers or peers[identity[0]][0] != identity:
        raise HMCError(
            "selected VIOS absent or contradictory in the managed-system inventory"
        )
    if target.selected_name is not None and [
        uuid for uuid, (key, _) in peers.items() if key[1] == target.selected_name
    ] != [identity[0]]:
        raise HMCError(
            "selected VIOS name is ambiguous in the managed-system inventory"
        )
    # ST42 checks ungrouped candidates before it has a group to select.
    selected_key = resource_uuid_key(vg_uuid) if vg_uuid else ""
    local_ids: dict[str, object] = {}
    for peer_key, (key, peer) in peers.items():
        local = peer_key == identity[0]
        uuid = vios_uuid if local else peer["UUID"]
        views = [peer["Resource"]]
        if "PhysicalVolumes" not in views[0]:
            raise HMCError("incomplete VIOS physical-volume inventory")
        if local:
            views.append(target.detail["Resource"])
            if target.selection is not None:
                views.append(target.selection["Resource"])
        listing = groups if local else await hmc._guarded_groups(uuid)
        group_system(listing, key[2])
        mappings = await hmc._guarded_mapping_view(uuid, key)
        views.append(mappings["Resource"])
        if target.system_name is not None and any(
            "SystemName" in view and leaf_text(view["SystemName"]) != target.system_name
            for view in views
        ):
            raise HMCError(
                "VIOS system name conflicts with the selected managed system"
            )
        volume_ids = _inspect_consumers(
            uuid,
            views,
            listing,
            affected,
            selected_key,
            local=local,
            extending=extending,
        )
        if local:
            local_ids = volume_ids
    return local_ids


def _free_devices(
    requested: list[str],
    listing: list[dict[str, Any]],
    vios: Mapping[str, Any],
    *,
    verb: str,
    state: VolumeGroupState | None = None,
) -> dict[str, str]:
    resource = vios["Resource"]
    pvs = named_storage_children(
        resource.get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
    )
    grouped = _group_members(listing)
    selected: dict[str, str] = {}
    for name in requested:
        if state is not None and name in state.pvs:
            raise ValueError(
                f"Refusing to extend: {name!r} is already a member of {state.name!r}."
            )
        pv = pvs.get(name)
        if pv is None:
            raise ValueError(f"VIOS inventory does not list {name!r}")
        if leaf_text(pv.get("AvailableForUsage")) != "true":
            raise ValueError(
                f"Refusing to {verb}: VIOS does not report {name!r} available"
            )
        identity = device_identity(pv)
        if name in grouped or any(
            device_identity(member) == identity for member in grouped.values()
        ):
            raise ValueError(f"Refusing to {verb}: another volume group holds {name!r}")
        if identity in selected.values():
            raise HMCError("requested disks have a duplicate device identity")
        if any(
            leaf_text(pv.get(key)) not in ("true", "false")
            for key in ("IsFibreChannelBacked", "IsISCSIBacked")
        ):
            raise HMCError(
                "cannot determine whether the selected physical volume is shared"
            )
        selected[name] = identity
    return selected


def _refuse_mapped(
    view: Mapping[str, Any], vios_uuid: str, selected: Mapping[str, str]
) -> None:
    observations: dict[str, dict[str, object]] = {}
    rows = storage_items(
        view["Resource"].get("VirtualSCSIMappings"), "VirtualSCSIMapping"
    )
    for row in rows:
        for kind, name, backing, _ in _backings([row], observations, vios_uuid):
            if kind != "PhysicalVolume":
                continue
            identity = device_identity(backing)
            for requested, requested_id in selected.items():
                if name == requested or identity == requested_id:
                    adapter = leaf_text(row["ServerAdapter"]["AdapterName"])
                    raise ValueError(
                        f"Refusing to create: {requested!r} backs a virtual SCSI "
                        f"mapping on adapter {adapter!r}"
                    )


async def check_create_disks(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    physical_volumes: list[str],
) -> str:
    """Refuse in-use disks before create and return the VIOS system key for readback.

    Raises:
        ValueError: If a disk is unlisted, not reported available, held by a volume
            group, or backs a virtual SCSI mapping on the VIOS.
        HMCError: If a guarded read fails, a shared flag is unreadable, two requested
            disks share a device identity, or the VIOS inventories disagree.
    """
    vios = await hmc._guarded_vios(vios_uuid)
    identity = vios_identity(vios)
    listing = await hmc._guarded_groups(vios_uuid)
    group_system(listing, identity[2])
    selected = _free_devices(physical_volumes, listing, vios, verb="create")
    mappings = await hmc._guarded_mapping_view(vios_uuid, identity)
    _refuse_mapped(mappings, vios_uuid, selected)
    _inspect_consumers(
        vios_uuid,
        [vios["Resource"], mappings["Resource"]],
        listing,
        selected,
        "",
        local=True,
        extending=True,
    )
    return identity[2]


async def _write_then_read(
    operation: str,
    write: Callable[[], Awaitable[object]],
    read: Callable[[], Awaitable[str]],
) -> None:
    """Run *write*; on a failure that may have applied, report what a readback shows."""
    try:
        await write()
    except (HMCTLSFingerprintError, VolumeGroupPreparationError):
        raise
    except HMCError as exc:
        # 412 means nothing was written; anything else (a transport error included)
        # may have applied, so read before reporting.
        if exc.status_code == 412:
            raise
        try:
            observation = await _observe(read)
        except HMCTLSFingerprintError as pin:
            raise HMCTLSFingerprintError(f"{operation} failed ({exc}); {pin}") from pin
        raise HMCError(
            f"{operation} failed ({exc}); {observation}. The change may be partial; "
            "inspect the group before retrying.",
            exc.status_code,
            exc.body,
        ) from exc


async def _observe(read: Callable[[], Awaitable[str]]) -> str:
    try:
        return f"readback shows {await read()}"
    except HMCTLSFingerprintError as exc:
        raise HMCTLSFingerprintError(
            f"{exc}; state unverified after the write. Inspect the group before retrying."
        ) from exc
    except HMCError as exc:
        return f"state unverified (readback failed: {exc})"


def _describe(state: VolumeGroupState) -> str:
    return (
        f"physical volumes {sorted(state.pvs)[:64]}, virtual disks {sorted(state.disks)[:8]}, "
        f"repositories {sorted(state.repositories)[:8]}"
    )


async def _membership_change(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    vg_uuid: str,
    operation: str,
    before: VolumeGroupState,
    expected: dict[str, str],
    volume_ids: Mapping[str, object],
    write: Callable[[], Awaitable[object]],
) -> dict[str, Any] | None:
    async def verified() -> dict[str, Any]:
        entry = await hmc._guarded_group(vios_uuid, vg_uuid)
        after = volume_group_state(entry, vg_uuid, operation)
        group_system([entry], before.verified_system)
        identity_error = None
        try:
            verify_physical_disk_identities(entry, expected)
        except HMCError as exc:
            identity_error = exc
        changed = [
            name
            for name in expected.keys() & after.pvs
            if (identity_error and after.pv_identities[name][0] != expected[name])
            or (
                name in volume_ids
                and after.pv_identities[name][1] is not None
                and after.pv_identities[name][1] != volume_ids[name]
            )
            or (
                name in before.pvs
                and after.pv_identities[name] != before.pv_identities[name]
            )
        ]

        def changed_names(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
            return sorted(
                key for key in old.keys() | new.keys() if old.get(key) != new.get(key)
            )[:8]

        if (
            identity_error is not None
            or changed
            or after.group_identifiers != before.group_identifiers
            or after.name != before.name
            or after.child_collections != before.child_collections
            or after.disks != before.disks
            or (operation == "reduce_volume_group" and not after.empty)
            or after.repositories != before.repositories
        ):
            name_change = (
                f" expected group name {before.name!r}, observed {after.name!r};"
                if before.name != after.name
                else ""
            )
            raise HMCError(
                f"{operation} readback shows {_describe(after)};{name_change} changed disk identities "
                f"{sorted(changed)[:8]}; expected physical volumes {sorted(expected)[:64]} "
                f"with disks and repositories unchanged; changed virtual disks {changed_names(before.disks, after.disks)}, "
                f"changed repositories {changed_names(before.repositories, after.repositories)}, "
                f"lost collections {sorted(before.child_collections - after.child_collections)}, "
                f"added collections {sorted(after.child_collections - before.child_collections)}, "
                f"group backing identity changed {after.group_identifiers != before.group_identifiers}; "
                f"free {after.free} of {after.capacity} GiB. The change may be partial; inspect the group before retrying."
            ) from identity_error
        return entry

    async def describe() -> str:
        return _describe(volume_group_state(await verified(), vg_uuid, operation))

    await _write_then_read(operation, write, describe)
    try:
        return await verified()
    except HMCTLSFingerprintError as exc:
        raise HMCTLSFingerprintError(
            f"{exc}; state unverified after the write. Inspect the group before retrying."
        ) from exc
    except HMCError as exc:
        raise HMCError(
            f"{operation}: state unverified after the write ({exc}); inspect the group before retrying."
        ) from exc


def _inventory_ids(entries: list[dict[str, Any]]) -> frozenset[str]:
    ids: set[str] = set()
    for entry in entries:
        group_key = entry_identity(entry, "VolumeGroup")
        if group_key in ids:
            raise HMCError("VolumeGroup inventory contains a duplicate UUID")
        ids.add(group_key)
    return frozenset(ids)


def _check_other_backings(
    entries: list[dict[str, Any]],
    selected_uuid: str,
    state: VolumeGroupState,
    operation: str,
) -> None:
    selected_key = resource_uuid_key(selected_uuid)
    for entry in entries:
        if entry_identity(entry, "VolumeGroup") == selected_key:
            continue
        resource = entry.get("Resource", entry)
        if leaf_text(resource.get("GroupName")) == state.name or any(
            selected is not None and selected == other
            for selected, other in zip(
                state.group_identifiers,
                group_backing_identifiers(resource),
                strict=True,
            )
        ):
            raise HMCError(
                f"{operation}: another UUID identifies the selected group backing"
            )


async def _resolve(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    vg: str,
    operation: str,
    vios: Mapping[str, Any],
) -> tuple[str, VolumeGroupState, list[dict[str, Any]]]:
    system = parent_system(vios["Resource"])
    listing = await hmc._guarded_groups(vios_uuid)
    group_system(listing, system)
    _group_members(listing)
    _reconcile_groups(vios_uuid, vios["Resource"], listing)
    selected = select_volume_group(listing, vios_uuid, vg)
    vg_uuid = selected["UUID"]
    expected_name = leaf_text(selected.get("Resource", selected).get("GroupName"))
    if expected_name == "rootvg":
        raise ValueError(
            "Refusing to change rootvg: it holds the VIOS's own system volumes."
        )
    detail = await hmc._guarded_group(vios_uuid, vg_uuid)
    state = volume_group_state(detail, vg_uuid, operation)
    group_system([detail], system)
    refuse_system_group(state)
    if volume_group_state(selected, vg_uuid, operation) != state:
        raise HMCError(
            f"{operation}: group listing and detail disagree on the selected group"
        )
    _check_other_backings(listing, vg_uuid, state, operation)
    _physical_paths(vios["Resource"], _group_members(listing))
    return vg_uuid, replace(state, verified_system=system), listing


async def extend_volume_group(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    vg: str,
    physical_volumes: list[str],
    *,
    verified_vios: VerifiedVIOS | None = None,
) -> dict[str, Any] | None:
    """Add free physical volumes to a volume group and prove it by readback.

    Raises:
        ValueError: If the group is rootvg, a selector does not resolve, or a
            physical volume is not free.
        HMCError: If a read or the write fails, or the readback does not show
            exactly the added members.
    """
    operation = "extend_volume_group"
    requested = check_volume_names(physical_volumes)
    checked_storage_selector(vg, "volume group")
    target = verified_vios or VerifiedVIOS(await hmc._guarded_vios(vios_uuid))
    vios = target.detail
    vg_uuid, before, listing = await _resolve(hmc, vios_uuid, vg, operation, vios)
    added = _free_devices(requested, listing, vios, verb="extend", state=before)
    expected = {name: ids[0] for name, ids in before.pv_identities.items()} | added
    volume_ids = await _verify_devices(
        hmc, target, vg_uuid, listing, expected, vios_uuid=vios_uuid, extending=True
    )
    return await _membership_change(
        hmc,
        vios_uuid,
        vg_uuid,
        operation,
        before,
        expected,
        volume_ids,
        lambda: hmc._extend_volume_group(
            vios_uuid, vg_uuid, list(added), expected=before
        ),
    )


async def reduce_volume_group(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    vg: str,
    physical_volume: str,
    *,
    verified_vios: VerifiedVIOS | None = None,
) -> dict[str, Any] | None:
    """Remove one physical volume from an empty volume group and prove it.

    Raises:
        ValueError: If the group is rootvg, a selector does not resolve, or the
            group is not empty.
        HMCError: If the client refuses the member (absent or last), a read or
            the write fails, or the readback shows another membership.
    """
    operation = "reduce_volume_group"
    checked_storage_selector(physical_volume, "physical volume")
    checked_storage_selector(vg, "volume group")
    target = verified_vios or VerifiedVIOS(await hmc._guarded_vios(vios_uuid))
    vios = target.detail
    vg_uuid, before, listing = await _resolve(hmc, vios_uuid, vg, operation, vios)
    require_empty_group(before, "reduce")
    if physical_volume not in before.pvs:
        raise HMCError(f"Volume group has no member named {physical_volume!r}", 404)
    if len(before.pvs) == 1:
        raise ValueError(
            f"Refusing to reduce: {physical_volume!r} is the last physical volume of the volume group."
        )
    selected = {name: ids[0] for name, ids in before.pv_identities.items()}
    volume_ids = await _verify_devices(
        hmc, target, vg_uuid, listing, selected, vios_uuid=vios_uuid, extending=False
    )
    return await _membership_change(
        hmc,
        vios_uuid,
        vg_uuid,
        operation,
        before,
        {
            name: ids[0]
            for name, ids in before.pv_identities.items()
            if name != physical_volume
        },
        volume_ids,
        lambda: hmc._reduce_volume_group(
            vios_uuid, vg_uuid, physical_volume, expected=before
        ),
    )


async def delete_volume_group(
    hmc: VolumeGroupLifecycleClient[VolumeGroupState],
    vios_uuid: str,
    vg: str,
    *,
    acknowledge_data_loss: bool = False,
    verified_vios: VerifiedVIOS | None = None,
) -> dict[str, Any] | None:
    """Delete an empty, unmapped volume group and prove it is gone.

    Raises:
        ValueError: If the group is rootvg, consent is missing, a selector does
            not resolve, the group is not empty, or a member backs a mapping.
        HMCError: If a read or the DELETE fails, or the group is still listed.
    """
    operation = "delete_volume_group"
    checked_storage_selector(vg, "volume group")
    target = verified_vios or VerifiedVIOS(await hmc._guarded_vios(vios_uuid))
    vios = target.detail
    vg_uuid, state, listing = await _resolve(hmc, vios_uuid, vg, operation, vios)
    known = _inventory_ids(listing)
    if acknowledge_data_loss is not True:
        raise ValueError(
            f"Deleting volume group {state.name!r} destroys its volume-group metadata; "
            "set acknowledge_data_loss=True to confirm."
        )
    require_empty_group(state, "delete")
    await _verify_devices(
        hmc,
        target,
        vg_uuid,
        listing,
        {n: ids[0] for n, ids in state.pv_identities.items()},
        vios_uuid=vios_uuid,
        extending=False,
    )

    async def listed() -> str:
        entries = await hmc._guarded_groups(vios_uuid)
        group_system(entries, state.verified_system)
        observed = _inventory_ids(entries)
        selected_key = resource_uuid_key(vg_uuid)
        missing = known - {selected_key} - observed
        present = "still listed" if selected_key in observed else "absent"
        if missing:
            raise HMCError(
                f"delete readback shows target {present} and missing previously listed groups {sorted(missing)[:8]}"
            )
        _check_other_backings(entries, vg_uuid, state, "delete readback")
        return f"the group {present}"

    await _write_then_read(
        operation, lambda: hmc._delete_volume_group(vios_uuid, vg_uuid), listed
    )
    try:
        observation = await listed()
    except HMCTLSFingerprintError as exc:
        raise HMCTLSFingerprintError(
            f"{exc}; state unverified after the write. Inspect the group before retrying."
        ) from exc
    except HMCError as exc:
        raise HMCError(
            f"{operation}: state unverified after the DELETE ({exc}); do not retry "
            "until the group list is inspected."
        ) from exc
    if observation != "the group absent":
        raise HMCError(
            f"{operation}: the DELETE was accepted but the group is still listed; it "
            "may still be in progress or have partly failed. Inspect before retrying."
        )
    return None
