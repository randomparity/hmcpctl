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
GROUPS = VIOS_PATH + "/VolumeGroup"
GROUP_PATH = GROUPS + "/" + GROUP
PEERS = f"/rest/api/uom/ManagedSystem/{SYSTEM}/VirtualIOServer"
DISK = "dev-368"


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
    if path == VIOS_PATH:
        return mock_hmc.get(url__eq=f"https://hmc.test{path}").mock(
            return_value=httpx.Response(200, text=document)
        )
    return mock_hmc.get(path).mock(return_value=httpx.Response(200, text=document))
