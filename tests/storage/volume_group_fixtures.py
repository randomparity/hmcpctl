"""Checked-in storage envelopes and fixture projections for offline HTTP tests."""

from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path

import httpx
from defusedxml import ElementTree as DET

from hmcpctl.xmlutil import ATOM_NS

FIXTURES = Path(__file__).parents[1] / "fixtures" / "live"
VIOS = "00000005-abcd-4ef0-8abc-000000000005"
SYSTEM = "00000003-abcd-4ef0-8abc-000000000003"
GROUP = "00000050-abcd-4ef0-8abc-000000000050"
VIOS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}"
INVENTORY_VIOS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS.upper()}"
GROUPS = VIOS_PATH + "/VolumeGroup"
GROUP_PATH = GROUPS + "/" + GROUP
PEERS = f"/rest/api/uom/ManagedSystem/{SYSTEM}/VirtualIOServer"
DISK = "dev-368"
PHYSICAL_VOLUMES = (
    "<PhysicalVolumes><PhysicalVolume><UniqueDeviceID>pv-1</UniqueDeviceID>"
    "<VolumeName>hdisk1</VolumeName></PhysicalVolume></PhysicalVolumes>"
)


def capture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())["body"]


def serialized(element):
    return ET.tostring(element, encoding="unicode")


def feed(path, *entries):
    root = ET.Element(f"{{{ATOM_NS}}}feed")
    ET.SubElement(root, f"{{{ATOM_NS}}}link", {"rel": "SELF", "href": path})
    root.extend(DET.fromstring(entry) for entry in entries)
    return serialized(root)


def change(element, field, value):
    element.find("{*}" + field).text = value


def pv_element(element, name):
    return next(
        pv
        for pv in element.findall(".//{*}PhysicalVolumes/{*}PhysicalVolume")
        if pv.findtext("{*}VolumeName") == name
    )


def eligible_vios():
    """Model one listed group and one released disk with distinct de-identified IDs."""
    entry = DET.fromstring(capture("rest-vios-entry"))
    pools = entry.find(".//{*}StoragePools")
    for link in pools.findall("{*}link"):
        if not link.get("href").casefold().endswith("/" + GROUP):
            pools.remove(link)
    for pv in entry.findall(".//{*}PhysicalVolumes/{*}PhysicalVolume"):
        name = pv.findtext("{*}VolumeName")
        if name != "dev-299":
            change(pv, "UniqueDeviceID", f"fixture-{name}")
    change(pv_element(entry, DISK), "AvailableForUsage", "true")
    release_virtual_disk_mapping(entry)
    return entry


def release_virtual_disk_mapping(entry):
    """The single modeled empty group owns no virtual disks or mappings."""
    collection = entry.find(".//{*}VirtualSCSIMappings")
    for mapping in collection.findall("{*}VirtualSCSIMapping"):
        collection.remove(mapping)


def extended_group(entry, *, identity=None, original=None):
    group = DET.fromstring(original or capture("rest-volume-group"))
    added = copy.deepcopy(pv_element(entry, DISK))
    change(added, "AvailableForUsage", "false")
    if identity:
        change(added, "UniqueDeviceID", identity)
    group.find(".//{*}PhysicalVolumes").append(added)
    return serialized(group)


def respond(mock_hmc, path, document):
    if path in (VIOS_PATH, INVENTORY_VIOS_PATH):
        return mock_hmc.get(url__eq=f"https://hmc.test{path}").mock(
            return_value=httpx.Response(200, text=document)
        )
    return mock_hmc.get(path).mock(return_value=httpx.Response(200, text=document))


def optical_inventory(vios, first, second, *, empty=False):
    """Two optical clients and a disk in the captured grouped VIOS."""
    root = DET.fromstring(capture("rest-vios-scsi-mapping").replace(VIOS.upper(), vios))
    container = root.find(".//{*}VirtualSCSIMappings")
    disk = container.find("{*}VirtualSCSIMapping")
    if empty:
        container.remove(disk)
        return serialized(root)
    for index, (client, media) in enumerate(
        ((first, "aix72.iso"), (second, "rhel8.iso"))
    ):
        row = copy.deepcopy(disk)
        link = row.find("{*}AssociatedLogicalPartition")
        link.set("href", link.get("href").rsplit("/", 1)[0] + "/" + client)
        server = row.find("{*}ServerAdapter")
        adapter = row.find("{*}ClientAdapter")
        change(server, "AdapterName", f"vhost{index}")
        change(server, "UniqueDeviceID", f"server-{index}")
        change(server, "BackingDeviceName", media)
        change(server, "RemoteLogicalPartitionID", str(index + 2))
        change(adapter, "LocalPartitionID", str(index + 2))
        change(server, "VirtualSlotNumber", str(index + 4))
        change(adapter, "RemoteSlotNumber", str(index + 4))
        storage = row.find("{*}Storage")
        storage.clear()
        ns = storage.tag.rpartition("}")[0] + "}"
        image = ET.SubElement(storage, ns + "VirtualOpticalMedia")
        ET.SubElement(image, ns + "MediaName").text = media
        target = row.find("{*}TargetDevice")
        target.clear()
        drive = ET.SubElement(target, ns + "VirtualOpticalTargetDevice")
        ET.SubElement(drive, ns + "TargetName").text = f"vtopt{index}"
        container.append(row)
    return serialized(root)
