"""Exercise the read side of guarded volume-group preparation with HMC captures."""

from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET  # nosec B405
from pathlib import Path

import httpx
import pytest
from defusedxml import ElementTree as DET
from resource_uuid_cases import INVALID_UUIDS, MIXED, NIL

from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError

VIOS = "00000005-abcd-4ef0-8abc-000000000005"
GROUP = "00000050-abcd-4ef0-8abc-000000000050"
PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}/VolumeGroup/{GROUP}"
REQUEST = f"https://hmc.test{PATH}"
FIXTURES = Path(__file__).parents[1] / "fixtures" / "live"


def capture(name="rest-volume-group"):
    return json.loads((FIXTURES / f"{name}.json").read_text())["body"].encode()


def config():
    return HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- offline mock login
            "verify_ssl": True,
        }
    )


@pytest.mark.asyncio
async def test_preparation_preserves_xml_encoding(mock_hmc):
    root = DET.fromstring(capture())
    member = root.find(".//{*}PhysicalVolumes/{*}PhysicalVolume")
    member.find("{*}Description").text = "café"
    payload = ET.tostring(root, encoding="iso-8859-1", xml_declaration=True)
    mock_hmc.get(PATH).mock(return_value=httpx.Response(200, content=payload))
    async with HMCClient(config()) as hmc:
        _, resource, _ = await hmc._get_vg_raw_xml(VIOS, GROUP)
    retained = DET.fromstring(ET.tostring(resource))
    assert retained.findtext(".//{*}PhysicalVolume/{*}Description") == "café"


@pytest.mark.parametrize("phase", ["preparation", "inventory"])
@pytest.mark.parametrize(
    "case", ["invalid UTF-8", "unsupported encoding", "partial", "empty", "HTTP error"]
)
@pytest.mark.asyncio
async def test_guarded_reads_refuse_incomplete_document(mock_hmc, phase, case):
    from hmcpctl.client.volume_group_inventory import read_inventory

    body = capture()
    headers = {}
    status = 200
    if case == "invalid UTF-8":
        body = body.replace(b"desc-7", b"\xff")
    elif case == "unsupported encoding":
        body = b'<?xml version="1.0" encoding="unknown-fixture-encoding"?>' + body
    elif case == "partial":
        headers["Content-Range"] = "bytes 0-199/2000"
    elif case == "empty":
        body = b""
    else:
        status = 404
    mock_hmc.get(PATH).mock(
        return_value=httpx.Response(status, content=body, headers=headers)
    )
    async with HMCClient(config()) as hmc:
        with pytest.raises(HMCError):
            if phase == "preparation":
                await hmc._get_vg_raw_xml(VIOS, GROUP)
            else:
                await read_inventory(
                    hmc, PATH, "VolumeGroup", {"vios_uuid": VIOS, "vg_uuid": GROUP}
                )


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("annotated_readback", [False, True])
@pytest.mark.asyncio
async def test_independent_physical_disk_identity(
    mock_hmc, changed, annotated_readback
):
    from hmcpctl.client.volume_group_inventory import read_inventory
    from hmcpctl.documents.storage import (
        physical_disk_identities,
        verify_physical_disk_identities,
    )

    root = DET.fromstring(capture())
    identity = root.find(".//{*}PhysicalVolume/{*}UniqueDeviceID")
    if not annotated_readback:
        identity.set("ksv", "V1_0")
    before = ET.tostring(root)
    if annotated_readback:
        identity.set("ksv", "V1_0")
    else:
        del identity.attrib["ksv"]
    if changed:
        identity.text = "replacement"
    route = mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, content=b) for b in (before, ET.tostring(root))
        ]
    )
    async with HMCClient(config()) as hmc:
        args = (hmc, PATH, "VolumeGroup", {"vios_uuid": VIOS, "vg_uuid": GROUP})
        (first,) = await read_inventory(*args)
        expected = physical_disk_identities(first)
        (second,) = await read_inventory(*args)
        if changed:
            with pytest.raises(HMCError, match="physical disk identities"):
                verify_physical_disk_identities(second, expected)
        else:
            verify_physical_disk_identities(second, expected)
    assert route.call_count == 2


@pytest.mark.parametrize("listed_id", ["listed", "mapped"])
def test_rootvg_requires_genuinely_unlisted_disk(listed_id):
    from hmcpctl.client.volume_group_inventory import parsed_inventory
    from hmcpctl.documents.storage import unlisted_root_disk

    root = DET.fromstring(capture())
    group = root.find(".//{*}content")[0]
    group.find("{*}GroupName").text = "rootvg"
    disks = group.find("{*}VirtualDisks")
    uri = group.tag.rpartition("}")[0] + "}"
    disk = ET.SubElement(disks, uri + "VirtualDisk")
    ET.SubElement(disk, uri + "DiskName").text = "listed-name"
    ET.SubElement(disk, uri + "UniqueDeviceID", {"ksv": "V1_0"}).text = listed_id
    ((_, entry),) = parsed_inventory(ET.tostring(root), REQUEST, "VolumeGroup")
    vios = DET.fromstring(capture("rest-vios-scsi-mapping"))
    mapped = vios.find(".//{*}VirtualSCSIMapping/{*}Storage/{*}VirtualDisk")
    mapped.find("{*}UniqueDeviceID").set("ksv", "V1_0")
    mapped.find("{*}UniqueDeviceID").text = "mapped"
    ET.SubElement(mapped, uri + "VolumeGroup", {"href": REQUEST, "rel": "related"})
    request = vios.find("{*}link[@rel='SELF']").get("href")
    ((_, vios_entry),) = parsed_inventory(ET.tostring(vios), request, "VirtualIOServer")
    mapping = vios_entry["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    backing = mapping["Storage"]["VirtualDisk"]
    owner = backing["VolumeGroup"]["href"].rsplit("/", 1)[-1]
    assert unlisted_root_disk(owner, [entry], backing) == (listed_id != "mapped")


@pytest.mark.parametrize(
    "name",
    [
        "rest-volume-group",
        "rest-vios-entry",
        "rest-vios-scsi-mapping",
        "rest-ms-vios-feed-media",
    ],
)
def test_guarded_reader_admits_captured_inventories(name):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    document = capture(name)
    root = DET.fromstring(document)
    request = next(
        link.get("href")
        for link in root.findall("{*}link")
        if link.get("rel") == "SELF"
    )
    kind = "VolumeGroup" if name == "rest-volume-group" else "VirtualIOServer"
    ((node, entry),) = parsed_inventory(
        document, request, kind, collection=name == "rest-ms-vios-feed-media"
    )
    assert (
        entry["UUID"].casefold()
        == node.findtext("{*}Metadata/{*}Atom/{*}AtomID").casefold()
    )
    if kind == "VolumeGroup":
        ((bare, bare_entry),) = parsed_inventory(ET.tostring(node), request, kind)
        assert bare.tag == node.tag
        assert bare_entry["Resource"] == entry["Resource"]


@pytest.mark.parametrize(
    "fault",
    ["namespace", "blank", "repeated", "nested", "foreign attribute", "wrong resource"],
)
def test_refuses_invalid_physical_identity(fault):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture())
    disk = root.find(".//{*}PhysicalVolume")
    identity = disk.find("{*}UniqueDeviceID")
    if fault == "namespace":
        identity.tag = "{urn:example}UniqueDeviceID"
    elif fault == "blank":
        identity.text = " "
    elif fault == "repeated":
        disk.append(copy.deepcopy(identity))
    elif fault == "nested":
        identity.append(copy.deepcopy(identity))
    elif fault == "foreign attribute":
        identity.set("{urn:example}ksv", "V1_0")
    else:
        root = root.find(".//{*}content")[0]
        root.find("{*}Metadata/{*}Atom/{*}AtomID").text = VIOS
    with pytest.raises(HMCError):
        parsed_inventory(ET.tostring(root), REQUEST, "VolumeGroup")


@pytest.mark.parametrize("fault", ["namespace", "missing relation"])
def test_guarded_atom_link_requires_namespace_and_relation(fault):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture())
    link = root.find("{*}link[@rel='SELF']")
    if fault == "namespace":
        link.tag = "{urn:example}link"
    else:
        del link.attrib["rel"]
    with pytest.raises(HMCError, match="link"):
        parsed_inventory(ET.tostring(root), REQUEST, "VolumeGroup")


@pytest.mark.parametrize("field", ["AtomID", "PartitionUUID"])
@pytest.mark.parametrize("invalid", [*INVALID_UUIDS, NIL])
def test_guarded_vios_refuses_invalid_or_conflicting_identity(field, invalid):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(
        capture("rest-vios-entry")
        .replace(VIOS.upper().encode(), MIXED.encode())
        .replace(VIOS.encode(), MIXED.encode())
    )
    root.find(".//{*}" + field).text = invalid
    request = f"https://hmc.test/rest/api/uom/VirtualIOServer/{MIXED.lower()}"
    with pytest.raises(HMCError):
        parsed_inventory(ET.tostring(root), request, "VirtualIOServer")


@pytest.mark.parametrize("prefix", ["urn:uuid: ", "urn:uuid:urn:uuid:"])
def test_guarded_vios_refuses_invalid_identity_inside_atom_urn(prefix):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture("rest-vios-entry"))
    root.find("{*}id").text = prefix + VIOS
    request = f"https://hmc.test/rest/api/uom/VirtualIOServer/{VIOS}"
    with pytest.raises(HMCError):
        parsed_inventory(ET.tostring(root), request, "VirtualIOServer")


def test_guarded_vios_preserves_atom_and_bare_identity_spelling():
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture("rest-vios-entry"))
    root.find("{*}id").text = f" urn:uuid:{VIOS} "
    root.find(".//{*}PartitionUUID").text = VIOS
    request = f"https://hmc.test/rest/api/uom/VirtualIOServer/{VIOS}"
    ((node, entry),) = parsed_inventory(ET.tostring(root), request, "VirtualIOServer")
    assert entry["UUID"] == VIOS
    ((_, bare),) = parsed_inventory(ET.tostring(node), request, "VirtualIOServer")
    assert bare["UUID"] == VIOS.upper()


HOST = "https://hmc.test:443"
SYSTEM_PATH = f"/rest/api/uom/ManagedSystem/{MIXED}"
GROUP_PATH = f"/rest/api/uom/VirtualIOServer/{MIXED}/VolumeGroup/{MIXED}"
DAMAGE = ["\t", "\n", "\r", " ", "\x7f", "\u00a0", "\u200b"]


def link_readers():
    from hmcpctl.client import volume_group_inventory, volume_group_lifecycle

    def parent(href):
        resource = {"AssociatedManagedSystem": {"href": href}}
        return volume_group_lifecycle.parent_system(resource)

    return {
        "reference": (
            lambda href: volume_group_inventory._reference(href, REQUEST, ""),
            SYSTEM_PATH,
            SYSTEM_PATH.replace(MIXED, MIXED.lower()),
            ValueError,
        ),
        "parent": (parent, SYSTEM_PATH, MIXED.lower(), HMCError),
        "group": (
            lambda href: volume_group_lifecycle._scoped_group_link(href, MIXED.lower()),
            GROUP_PATH,
            MIXED.lower(),
            HMCError,
        ),
    }


@pytest.mark.parametrize("reader", ["reference", "parent", "group"])
@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("position", ["type", "uuid", "end"])
def test_readers_refuse_a_damaged_link(reader, damage, position):
    read, path, _, error = link_readers()[reader]
    href = {
        "type": path.replace("/uom/", f"/uom/{damage}", 1),
        "uuid": path.replace(MIXED, MIXED[:4] + damage + MIXED[4:]),
        "end": path + damage,
    }[position]
    for prefix in ("", HOST):
        with pytest.raises(error) as failure:
            read(prefix + href)
        assert MIXED not in str(failure.value)


@pytest.mark.parametrize("reader", ["reference", "parent", "group"])
@pytest.mark.parametrize("prefix", ["", "https://hmc.test", HOST])
@pytest.mark.parametrize("spelling", [str, str.lower, str.upper])
def test_readers_accept_each_valid_link_form(reader, prefix, spelling):
    read, path, expected, _ = link_readers()[reader]
    assert read(prefix + path.replace(MIXED, spelling(MIXED))) == expected


@pytest.mark.parametrize("name", ["rest-volume-group", "rest-vios-entry"])
@pytest.mark.parametrize("damage", ["\t", "\n", "\r"])
def test_strict_readers_refuse_a_damaged_self_link(name, damage):
    from hmcpctl.client.client_storage import _find_vios_element
    from hmcpctl.client.inventory import _observations
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture(name))
    links = [x for x in root.findall("{*}link") if x.get("rel").casefold() == "self"]
    assert links
    kind = "VolumeGroup" if name == "rest-volume-group" else "VirtualIOServer"
    path = PATH if kind == "VolumeGroup" else f"/rest/api/uom/{kind}/{VIOS}"
    request = HOST + path
    for link in links:
        link.set("href", request)

    def reads():
        response = httpx.Response(
            200,
            content=ET.tostring(root),
            headers={"Content-Type": "application/atom+xml"},
            request=httpx.Request("GET", request),
        )
        yield lambda: parsed_inventory(response.content, request, kind)
        yield lambda: _observations(response, kind, collection=False)
        if kind == "VirtualIOServer":
            yield lambda: _find_vios_element(response, VIOS, request)

    for read in reads():
        read()
    links[-1].set("href", request.replace("/uom/", f"/uom/{damage}"))
    for read in reads():
        with pytest.raises((HMCError, ValueError)):
            read()


@pytest.mark.parametrize("relation", ["SELF", "first", "last"])
@pytest.mark.parametrize("damage", ["\t", "\n", "\r", " "])
def test_group_list_refuses_a_damaged_feed_link(relation, damage):
    from hmcpctl.client.inventory import _observations
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    path = PATH.rpartition("/")[0]
    request = HOST + path
    entry = DET.fromstring(capture("rest-volume-group"))
    atom = "{http://www.w3.org/2005/Atom}"
    feed = ET.Element(atom + "feed")
    link = ET.SubElement(feed, atom + "link", rel=relation, href=request)
    feed.append(entry)

    def reads():
        response = httpx.Response(
            200,
            content=ET.tostring(feed),
            headers={"Content-Type": "application/atom+xml"},
            request=httpx.Request("GET", request),
        )
        body = response.content
        yield lambda: parsed_inventory(body, request, "VolumeGroup", collection=True)
        yield lambda: _observations(response, "VolumeGroup", collection=True)

    for read in reads():
        assert len(read()) == 1
    link.set("href", request.replace("/uom/", f"/uom/{damage}"))
    for read in reads():
        with pytest.raises((HMCError, ValueError)):
            read()


def test_vios_detail_refuses_a_damaged_feed_link():
    from hmcpctl.client.client_storage import _find_vios_element

    request = f"{HOST}/rest/api/uom/VirtualIOServer/{VIOS}"
    atom = "{http://www.w3.org/2005/Atom}"
    feed = ET.Element(atom + "feed")
    link = ET.SubElement(feed, atom + "link", rel="SELF", href=request)
    feed.append(DET.fromstring(capture("rest-vios-entry")))

    def read():
        sent = httpx.Request("GET", request)
        response = httpx.Response(200, content=ET.tostring(feed), request=sent)
        return _find_vios_element(response, VIOS, request)

    assert read() is not None
    link.set("href", request.replace("/uom/", "/uom/\t"))
    with pytest.raises(HMCError):
        read()
