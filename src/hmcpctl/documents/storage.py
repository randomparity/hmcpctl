from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, get_args

from .._resource_uuid import is_uuid, resource_uuid_key
from ..errors import HMCError
from ..resource_identity import optional_system_selector
from ..xmlutil import ATOM_NS, WEB_NS, escapes_string_arguments, leaf_text
from .common import UOM_NS, document_envelope

StorageKind = Literal["PhysicalVolume", "VirtualDisk"]
STORAGE_KINDS = frozenset(get_args(StorageKind))
MAPPING_NAME_FIELDS = {
    "VirtualDisk": "DiskName",
    "PhysicalVolume": "VolumeName",
    "VirtualOpticalMedia": "MediaName",
}
VIRTUAL_DISK_NAME_MAX = 15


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


def storage_quantity(
    resource: Mapping[str, Any], field: str, operation: str
) -> Decimal | None:
    """Keep the HMC's decimal precision when making storage safety decisions."""
    value = resource.get(field)
    if value is None:
        return None
    if type(value) is int or isinstance(value, str) and _DECIMAL_TEXT.fullmatch(value):
        return Decimal(value)
    raise HMCError(f"{operation} returned an invalid {field}")


SYSTEM_GROUP = "rootvg"
MAX_VOLUME_GROUP_DISKS = 64
MAX_STORAGE_SELECTOR_LENGTH = 256
VOLUME_COUNT_ERROR = f"extend_volume_group needs one or more distinct physical volume names (up to {MAX_VOLUME_GROUP_DISKS})"


def checked_storage_selector(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= MAX_STORAGE_SELECTOR_LENGTH
        or not value.strip()
        or not value.isprintable()
    ):
        raise ValueError(
            f"{label} must be a printable name or UUID of 1 to {MAX_STORAGE_SELECTOR_LENGTH} characters"
        )
    return value


def check_volume_group_target(vios: str, vg: str, system: str | None) -> None:
    checked_storage_selector(vios, "VIOS")
    checked_storage_selector(vg, "volume group")
    checked_storage_system(system)


def checked_storage_system(system: str | None) -> str | None:
    if system is not None and (
        not isinstance(system, str) or len(system) > MAX_STORAGE_SELECTOR_LENGTH
    ):
        raise ValueError(
            f"managed system must be at most {MAX_STORAGE_SELECTOR_LENGTH} characters"
        )
    scoped = optional_system_selector(system)
    if scoped:
        checked_storage_selector(scoped, "managed system")
    return scoped


def check_volume_count(names: object) -> object:
    if not isinstance(names, list) or not 1 <= len(names) <= MAX_VOLUME_GROUP_DISKS:
        raise ValueError(VOLUME_COUNT_ERROR)
    return names


def check_volume_names(names: list[str]) -> list[str]:
    check_volume_count(names)
    names = names.copy()
    for name in names:
        checked_storage_selector(name, "physical volume")
    if len(set(names)) != len(names):
        raise ValueError(
            "extend_volume_group needs one or more distinct physical volume names"
        )
    return names


@dataclass(frozen=True)
class VolumeGroupState:
    name: str
    pvs: frozenset[str]
    group_identifiers: tuple[object, object]
    pv_identities: dict[str, tuple[str, object, object, object, object]]
    disks: dict[str, Mapping[str, Any]]
    repositories: dict[str, Mapping[str, Any]]
    child_collections: frozenset[str]
    capacity: Decimal
    free: Decimal
    # VIOS context for later reads, independent of the group's optional link.
    verified_system: str | None = field(default=None, compare=False)

    @property
    def empty(self) -> bool:
        return not self.disks and not self.repositories and self.free == self.capacity


def storage_items(container: object, key: str) -> list[Any]:
    if container is None or container == "":
        return []
    if not isinstance(container, Mapping):
        raise HMCError(f"volume group {key} collection has an invalid shape")
    allowed_group = {
        "PhysicalVolume": "ViosStorage",
        "link": "ViosStorage",
        "VirtualMediaRepository": "ViosStorage",
        "VirtualSCSIMapping": "ViosSCSIMapping",
    }.get(key)
    if allowed_group is not None and container == {"group": allowed_group}:
        return []
    attributes = container.get("@attrs", {})
    if attributes and (not allowed_group or attributes != {"group": allowed_group}):
        raise HMCError(
            f"volume group {key} collection contains unresolved or unexpected attributes"
        )
    if set(container) - {"Metadata", "@attrs", key}:
        raise HMCError(
            f"volume group {key} collection contains unresolved or unexpected content"
        )
    value = container.get(key)
    if key in container and value is None:
        raise HMCError(f"volume group {key} collection has an unreadable entry")
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def named_storage_children(
    container: object, key: str, field: str
) -> dict[str, Mapping[str, Any]]:
    children = {}
    for item in storage_items(container, key):
        name = leaf_text(item.get(field)) if isinstance(item, Mapping) else None
        if not isinstance(name, str) or not name:
            raise HMCError(f"volume group lists a {key} with no readable {field}")
        if name in children:
            raise HMCError(
                f"volume group has duplicate {key} with {field} {name!r}; expected exactly one",
                409,
            )
        children[name] = item
    return children


def _device_name(value: object) -> str | None:
    # element_to_dict yields {"@attrs": ..., "text": ...} for a leaf carrying
    # attributes it does not ignore; the name is its text either way.
    text = value.get("text") if isinstance(value, Mapping) else value
    return text if isinstance(text, str) and text and "/" not in text else None


def storage_mapping_id(mapping: Mapping[str, Any]) -> str | None:
    """Return a VirtualSCSIMapping's ``<server adapter>/<target device>`` identity.

    The HMC sends no mapping UUID; the VIOS device names ``vhost0/vtscsi0`` identify
    it (ADR 0168). Returns None unless both names exist and ``TargetDevice`` holds
    exactly one device element.
    """
    adapter = mapping.get("ServerAdapter")
    target = mapping.get("TargetDevice")
    devices = (
        [value for key, value in target.items() if not key.startswith("@")]
        if isinstance(target, Mapping)
        else []
    )
    if (
        not isinstance(adapter, Mapping)
        or len(devices) != 1
        or not isinstance(devices[0], Mapping)
    ):
        return None
    adapter_name = _device_name(adapter.get("AdapterName"))
    target_name = _device_name(devices[0].get("TargetName"))
    return f"{adapter_name}/{target_name}" if adapter_name and target_name else None


def device_identity(disk: Mapping[str, Any]) -> str:
    """Read a required ID from a disk whose XML scalar shape was validated."""
    identity = leaf_text(disk.get("UniqueDeviceID"))
    if not isinstance(identity, str) or not identity.strip():
        raise HMCError("storage disk has a missing or invalid device identity")
    return identity


def physical_disk_identities(entry: Mapping[str, Any]) -> dict[str, str]:
    """Index the members of an admitted volume group by name and device ID."""
    members = named_storage_children(
        entry["Resource"].get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
    )
    if not members:
        raise HMCError("volume group has no readable physical disk identities")
    return {name: device_identity(member) for name, member in members.items()}


def verify_physical_disk_identities(
    observed: Mapping[str, Any], expected: Mapping[str, str]
) -> None:
    """Compare an independent guarded group read to the intended membership."""
    if physical_disk_identities(observed) != expected:
        raise HMCError("volume group readback shows different physical disk identities")


def unlisted_root_disk(
    owner: str, entries: Sequence[Mapping[str, Any]], backing: Mapping[str, Any]
) -> bool:
    """Accept an unlisted rootvg backing only in the absence of a listed claimant."""
    name = leaf_text(backing.get("DiskName"))
    if not isinstance(name, str) or not name.strip():
        return False
    identity = device_identity(backing) if "UniqueDeviceID" in backing else None
    roots = []
    for entry in entries:
        group = entry["Resource"]
        root = leaf_text(group.get("GroupName")) == "rootvg"
        if root:
            roots.append(entry_identity(entry, "VolumeGroup"))
        elif "VirtualDisks" not in group:
            raise HMCError("volume group is missing its virtual disk collection")
        disks = named_storage_children(
            group.get("VirtualDisks"), "VirtualDisk", "DiskName"
        )
        if name in disks or any(
            "UniqueDeviceID" in disk and device_identity(disk) == identity
            for disk in disks.values()
        ):
            return False
    return roots == [resource_uuid_key(owner)]


def select_volume_group(
    entries: list[dict[str, Any]], vios_uuid: str, value: str
) -> dict[str, Any]:
    """Select one identified inventory entry for the VIOS."""
    selector_key = resource_uuid_key(value) if is_uuid(value) else None
    candidates = []
    matches = []
    incomplete = False
    for entry in entries:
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
        if selector_key is not None:
            incomplete |= not valid_uuid
            matched = valid_uuid and resource_uuid_key(uuid) == selector_key
        else:
            incomplete |= not isinstance(name, str) or not name
            matched = name == value
        if matched:
            incomplete |= not valid_uuid
            matches.append(entry)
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
    return matches[0]


def entry_identity(entry: Mapping[str, Any], kind: str) -> str:
    resource = entry.get("Resource", entry)
    if not isinstance(resource, Mapping) or entry.get("ResourceType", kind) != kind:
        raise HMCError(f"{kind} inventory contains an invalid resource")
    metadata = resource.get("Metadata", {})
    if not isinstance(metadata, Mapping):
        raise HMCError(f"{kind} inventory contains ambiguous Metadata identity")
    atom = metadata.get("Atom", {})
    if atom == "":
        atom = {}
    if not isinstance(atom, Mapping):
        raise HMCError(f"{kind} inventory contains ambiguous Atom identity")
    atom_id = leaf_text(atom.get("AtomID"))
    fields = [entry.get("UUID"), atom_id]
    if kind == "VirtualIOServer":
        fields.append(leaf_text(resource.get("PartitionUUID")))
    try:
        normalized = {resource_uuid_key(value) for value in fields if value is not None}
    except ValueError as exc:
        raise HMCError(f"{kind} inventory contains an invalid identity") from exc
    if len(normalized) != 1:
        raise HMCError(f"{kind} inventory contains an absent or conflicting identity")
    return normalized.pop()


def group_backing_identifiers(resource: Mapping[str, Any]) -> tuple[object, object]:
    return leaf_text(resource.get("GroupSerialID")), leaf_text(
        resource.get("UniqueDeviceID")
    )


def _identity_text(row: Mapping[str, Any], *fields: str) -> dict[str, Any]:
    return {**row, **{key: leaf_text(row[key]) for key in fields if key in row}}


def _virtual_disks(container: object, owner: str) -> dict[str, Mapping[str, Any]]:
    disks = named_storage_children(container, "VirtualDisk", "DiskName")
    for name, disk in disks.items():
        normalized = _identity_text(disk, "DiskName", "UniqueDeviceID")
        link = disk.get("VolumeGroup")
        if isinstance(link, Mapping):
            # The guarded XML reader has already bound this link to the containing group.
            normalized["VolumeGroup"] = {
                "rel": link["rel"],
                "href": resource_uuid_key(owner),
            }
        disks[name] = normalized
    return disks


def _repositories(container: object) -> dict[str, Mapping[str, Any]]:
    repositories = named_storage_children(
        container, "VirtualMediaRepository", "RepositoryName"
    )
    for name, repo in repositories.items():
        normalized = _identity_text(repo, "RepositoryName", "RepositorySize")
        optical = repo.get("OpticalMedia")
        media = named_storage_children(optical, "VirtualOpticalMedia", "MediaName")
        if isinstance(optical, Mapping) and "VirtualOpticalMedia" in optical:
            normalized["OpticalMedia"] = {
                **optical,
                "VirtualOpticalMedia": [
                    _identity_text(
                        media[key], "MediaName", "MediaUDID", "Size", "MountType"
                    )
                    for key in sorted(media)
                ],
            }
        repositories[name] = normalized
    return repositories


def volume_group_state(
    entry: Mapping[str, Any] | None, expected_uuid: str, operation: str
) -> VolumeGroupState:
    if entry is None:
        raise HMCError(f"{operation}: the volume group could not be read")
    resource = entry.get("Resource", entry)
    if not isinstance(resource, Mapping):
        raise HMCError(f"{operation}: the volume group has an invalid shape")
    if entry.get("ResourceType", "VolumeGroup") != "VolumeGroup":
        raise HMCError(f"{operation}: unexpected volume-group resource type")
    if not is_uuid(expected_uuid) or entry_identity(
        entry, "VolumeGroup"
    ) != resource_uuid_key(expected_uuid):
        raise HMCError(
            f"{operation}: volume group detail identity does not match the selected UUID"
        )
    name = leaf_text(resource.get("GroupName"))
    capacity = storage_quantity(resource, "GroupCapacity", operation)
    free = storage_quantity(resource, "FreeSpace", operation)
    if not isinstance(name, str) or not name or capacity is None or free is None:
        raise HMCError(
            f"{operation}: the volume group reports no readable GroupName, "
            "GroupCapacity or FreeSpace; refusing to guess whether it is in use"
        )
    if capacity <= 0 or free < 0 or free > capacity:
        raise HMCError(f"{operation}: inconsistent volume group capacity or free space")
    pvs = named_storage_children(
        resource.get("PhysicalVolumes"), "PhysicalVolume", "VolumeName"
    )
    if not pvs:
        raise HMCError(
            f"{operation}: volume group has no readable physical-volume membership"
        )
    if "VirtualDisks" not in resource and name != SYSTEM_GROUP:
        raise HMCError(f"{operation}: missing virtual disk collection")
    if any(
        "AvailableForUsage" in pv and leaf_text(pv["AvailableForUsage"]) != "false"
        for pv in pvs.values()
    ):
        raise HMCError(
            f"{operation}: owned physical volume reports conflicting availability"
        )
    return VolumeGroupState(
        name=name,
        pvs=frozenset(pvs),
        group_identifiers=group_backing_identifiers(resource),
        pv_identities={
            name: (
                device_identity(pv),
                leaf_text(pv.get("VolumeUniqueID")),
                leaf_text(pv.get("ReservePolicy")),
                leaf_text(pv.get("ReservePolicyAlgorithm")),
                leaf_text(pv.get("AvailableForUsage")),
            )
            for name, pv in pvs.items()
        },
        disks=_virtual_disks(resource.get("VirtualDisks"), expected_uuid),
        repositories=_repositories(resource.get("MediaRepositories")),
        child_collections=frozenset(
            key for key in ("VirtualDisks", "MediaRepositories") if key in resource
        ),
        capacity=capacity,
        free=free,
    )


def refuse_system_group(state: VolumeGroupState) -> None:
    if state.name == SYSTEM_GROUP:
        raise ValueError(
            f"Refusing to change {SYSTEM_GROUP}: it holds the VIOS's own system volumes."
        )


def require_empty_group(state: VolumeGroupState, operation: str) -> None:
    if state.empty:
        return
    held = [
        f"virtual disks {sorted(state.disks)}" if state.disks else "",
        f"media repository {sorted(state.repositories)}" if state.repositories else "",
        f"{state.capacity - state.free:g} GiB allocated"
        if state.free < state.capacity
        else "",
    ]
    raise ValueError(
        f"Refusing to {operation} volume group {state.name!r}: it is not empty "
        f"({', '.join(part for part in held if part)}). Remove its logical volumes "
        "first; REST cannot show which physical volume holds them (ADR 0379)."
    )


@escapes_string_arguments
def build_volume_group_document(name: str, physical_volumes: list[str]) -> str:
    """Document to create a Volume Group from a set of physical volumes."""
    pvs = "\n".join(
        f'    <PhysicalVolume schemaVersion="V1_0">\n'
        f"      <Metadata><Atom/></Metadata>\n"
        f'      <VolumeName kb="CUR" kxe="false">{pv}</VolumeName>\n'
        f"    </PhysicalVolume>"
        for pv in physical_volumes
    )
    body = f"""  <Metadata><Atom/></Metadata>
  <GroupName kb="CUR" kxe="false">{name}</GroupName>
  <PhysicalVolumes kb="CUD" kxe="false" schemaVersion="V1_0">
    <Metadata><Atom/></Metadata>
{pvs}
  </PhysicalVolumes>"""
    return document_envelope("VolumeGroup", body)


def validate_virtual_disk(disk_name: str, capacity_mib: int) -> None:
    """Refuse a disk name or capacity the VIOS will not create; *disk_name* is unescaped."""
    if len(disk_name) > VIRTUAL_DISK_NAME_MAX:
        raise ValueError(
            f"disk_name is {len(disk_name)} characters; the VIOS limits "
            f"backing-device names to {VIRTUAL_DISK_NAME_MAX} characters"
        )
    if capacity_mib <= 0 or capacity_mib % 1024:
        raise ValueError("capacity_mib must be a positive multiple of 1024")


@escapes_string_arguments
def build_virtual_disk_element(disk_name: str, capacity_mib: int) -> str:
    """One VirtualDisk for insertion into a fetched VolumeGroup (read-modify-write, #936).

    V10R3 rejects ``kb`` on VirtualDisk and requires DiskCapacity (GiB) before DiskName.
    """
    # the decorator escaped disk_name; the VIOS limit counts the raw characters
    validate_virtual_disk(html.unescape(disk_name), capacity_mib)
    capacity_gib = capacity_mib // 1024
    return f"""<VirtualDisk xmlns="{UOM_NS}" schemaVersion="V1_0">
  <Metadata><Atom/></Metadata>
  <DiskCapacity kb="CUR" kxe="false">{capacity_gib}</DiskCapacity>
  <DiskName kb="CUR" kxe="false">{disk_name}</DiskName>
</VirtualDisk>"""


_TARGET_DEVICE_ELEMENTS = {
    "PhysicalVolume": "PhysicalVolumeVirtualTargetDevice",
    "VirtualDisk": "LogicalVolumeVirtualTargetDevice",
    "VirtualOpticalMedia": "VirtualOpticalTargetDevice",
}


def _target_device(element: str, name: str | None) -> str:
    """Typed V10R3 TargetDevice pinning the vtscsi name; empty when *name* is unset."""
    if not name:
        return ""
    return f"""
      <TargetDevice kb="CUR" kxe="false">
        <{element} schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>
          <TargetName kb="CUR" kxe="false">{name}</TargetName>
        </{element}>
      </TargetDevice>"""


def _mapping_document(storage_xml: str, target_xml: str, lpar_link: str) -> str:
    """VirtualIOServer document with one VirtualSCSIMapping, in the V10R3 child order.

    Arguments are already escaped by the public builders; this helper adds no values.
    """
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<VirtualIOServer xmlns="{UOM_NS}" xmlns:atom="{ATOM_NS}" schemaVersion="V1_0">
  <Metadata><Atom/></Metadata>
  <VirtualSCSIMappings kb="CUD" kxe="false" schemaVersion="V1_0">
    <Metadata><Atom/></Metadata>
    <VirtualSCSIMapping schemaVersion="V1_0">
      <Metadata><Atom/></Metadata>
      <AssociatedLogicalPartition kb="CUR" kxe="false" href="{lpar_link}" rel="related"/>
      <Storage kb="CUR" kxe="false">
{storage_xml}
      </Storage>{target_xml}
    </VirtualSCSIMapping>
  </VirtualSCSIMappings>
</VirtualIOServer>
"""


@escapes_string_arguments
def build_vscsi_mapping_document(
    storage_kind: StorageKind,
    storage_name: str,
    lpar_link: str,
    target_device: str | None = None,
) -> str:
    """A VirtualIOServer document carrying the one new VirtualSCSIMapping.

    The client appends that mapping to the VIOS's fetched mapping group before
    posting, never this sparse document itself (ADR 0169).

    storage_kind is "PhysicalVolume" (whole disk) or "VirtualDisk" (a logical
    volume from a VG). storage_name is the device/disk name (e.g. hdisk5 or
    the DiskName). lpar_link is the system-scoped href of the client LPAR the
    storage is mapped to (ADR 0179). target_device optionally pins the vtscsi name.
    """
    # storage_kind is the one caller value that becomes an element *name*
    # below, and escaping cannot make a name safe. This check, not the
    # escaping decorator, is what protects that site; it still fires because
    # escaping is the identity on the two legal values.
    if storage_kind not in STORAGE_KINDS:
        raise ValueError(
            f"storage_kind must be PhysicalVolume or VirtualDisk, got {storage_kind!r}"
        )
    name_field = "VolumeName" if storage_kind == "PhysicalVolume" else "DiskName"
    storage = f"""        <{storage_kind} schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>
          <{name_field} kb="CUR" kxe="false">{storage_name}</{name_field}>
        </{storage_kind}>"""
    target = _target_device(_TARGET_DEVICE_ELEMENTS[storage_kind], target_device)
    return _mapping_document(storage, target, lpar_link)


@escapes_string_arguments
def build_virtual_optical_mapping_document(
    media_name: str,
    lpar_link: str,
    target_device: str | None = None,
) -> str:
    """A VirtualIOServer document carrying one new optical-media VirtualSCSIMapping.

    Like build_vscsi_mapping_document, the client appends the mapping to the
    VIOS's fetched mapping group rather than posting this document (ADR 0169).

    media_name is the MediaName of the VirtualOpticalMedia (ISO container) to mount.
    lpar_link is the system-scoped href of the client LPAR the optical media is mapped
    to (ADR 0179). target_device optionally pins the vtscsi name. This creates a
    read-only optical mapping.
    """
    storage = f"""        <VirtualOpticalMedia schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>
          <MediaName kb="CUR" kxe="false">{media_name}</MediaName>
        </VirtualOpticalMedia>"""
    target = _target_device(
        _TARGET_DEVICE_ELEMENTS["VirtualOpticalMedia"], target_device
    )
    return _mapping_document(storage, target, lpar_link)


# Virtual Network (child of ManagedSystem)
#
# Create: PUT /rest/api/uom/ManagedSystem/{sys}/VirtualNetwork
# Fields: NetworkName, NetworkVLANID, VswitchID, TaggedNetwork, and an
# AssociatedSwitch Atom link to the backing VirtualSwitch.


@escapes_string_arguments
def build_virtual_network_document(
    name: str,
    vlan_id: int,
    virtual_switch_id: int,
    switch_link: str | None = None,
    tagged: bool = False,
) -> str:
    """Document to create a Virtual Network (VLAN) on a managed system.

    switch_link is the Atom href of the backing VirtualSwitch
    (.../ManagedSystem/{sys}/VirtualSwitch/{uuid}); when given it is emitted as
    the AssociatedSwitch link. tagged controls TaggedNetwork.
    """
    assoc = ""
    if switch_link:
        assoc = (
            f'  <AssociatedSwitch kb="COD" kxe="false" href="{switch_link}" '
            'rel="related"/>\n'
        )
    tagged_str = "true" if tagged else "false"
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<VirtualNetwork xmlns="{UOM_NS}" xmlns:atom="{ATOM_NS}" schemaVersion="V1_0">
  <Metadata><Atom/></Metadata>
{assoc}  <NetworkName kb="CUR" kxe="false">{name}</NetworkName>
  <NetworkVLANID kb="COD" kxe="false">{vlan_id}</NetworkVLANID>
  <VswitchID kb="ROR" kxe="false">{virtual_switch_id}</VswitchID>
  <TaggedNetwork kb="COD" kxe="false">{tagged_str}</TaggedNetwork>
</VirtualNetwork>
"""


# Web File ISO upload (ADR 0177)
#
# Create:   PUT /rest/api/web/File with this document; the response's File
#           carries the FileUUID.
# Contents: PUT /rest/api/web/File/contents/{FileUUID} with the ISO bytes.
# Release:  DELETE /rest/api/web/File/{FileUUID}.


@escapes_string_arguments
def build_web_file_document(filename: str, size_bytes: int, vios_uuid: str) -> str:
    """File document creating a brokered ISO upload handle (ADR 0177).

    The element order is the order HMC V10R3 M1060 accepted on 2026-09-23.
    """
    if size_bytes < 0:
        raise ValueError("size_bytes must not be negative")
    return (
        f'<File:File xmlns:File="{WEB_NS}" xmlns="{WEB_NS}" schemaVersion="V1_0">'
        "<Metadata><Atom/></Metadata>"
        f"<Filename>{filename}</Filename>"
        "<InternetMediaType>application/octet-stream</InternetMediaType>"
        f"<ExpectedFileSizeInBytes>{size_bytes}</ExpectedFileSizeInBytes>"
        "<FileEnumType>BROKERED_MEDIA_ISO</FileEnumType>"
        f"<TargetVirtualIOServerUUID>{vios_uuid}</TargetVirtualIOServerUUID>"
        "</File:File>"
    )


# Session logon (/rest/api/web/Logon)
#
# Authenticate: PUT /rest/api/web/Logon with a LogonRequest document; the
# response carries the X-API-Session token.
