from __future__ import annotations

import html
from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from ..errors import HMCError
from ..xmlutil import ATOM_NS, WEB_NS, escapes_string_arguments, leaf_text
from .common import UOM_NS, document_envelope

StorageKind = Literal["PhysicalVolume", "VirtualDisk"]
STORAGE_KINDS = frozenset(get_args(StorageKind))
VIRTUAL_DISK_NAME_MAX = 15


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
            roots.append(entry["UUID"].casefold())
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
    return roots == [owner.casefold()]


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
