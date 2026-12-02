"""Offline mutation counts and submitted storage evidence at the public entry points."""

from __future__ import annotations

import asyncio
import copy
import xml.etree.ElementTree as ET  # nosec B405

import httpx
import pytest
from conftest import make_config
from defusedxml import ElementTree as DET
from fastmcp import Client
from fastmcp.exceptions import ToolError
from storage.volume_group_fixtures import (
    DISK,
    GROUP,
    GROUP_PATH,
    GROUPS,
    PEERS,
    VIOS,
    VIOS_PATH,
    capture,
    change,
    eligible_vios,
    extended_group,
    feed,
    pv_element,
    release_virtual_disk_mapping,
    respond,
    serialized,
)
from typer.testing import CliRunner

from hmcpctl.authorization.access_policy import compile_access_policy
from hmcpctl.cli import app
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.server import TOOL_SECURITY, create_mcp


@pytest.fixture(autouse=True)
def offline_connection(monkeypatch):
    config = make_config()
    monkeypatch.setenv("HMC_HOST", config.host)
    monkeypatch.setenv("HMC_PORT", str(config.port))
    monkeypatch.setenv("HMC_USER", config.user)
    monkeypatch.setenv("HMC_PASSWORD", config.password)


def call_mutation(surface, operation):
    arguments = {"vios_name_or_uuid": VIOS, "vg": GROUP}
    options = ["--vg", GROUP, "--yes"]
    if operation == "extend":
        arguments["physical_volumes"] = [DISK]
        options += ["--pv", DISK]
    elif operation == "reduce":
        arguments["physical_volume"] = DISK
        options += ["--pv", DISK]
    else:
        arguments["acknowledge_data_loss"] = True
        options += ["--acknowledge-data-loss"]

    if surface == "cli":
        result = CliRunner().invoke(
            app, ["storage", operation + "-vg", VIOS, *options, "--json"]
        )
        if result.exit_code:
            return " ".join(result.output.split())
        return None

    async def dispatch():
        if surface in ("mcp", "gateway"):
            tool = f"hmc_{operation}_volume_group"
            policy = compile_access_policy(
                {
                    "policies": {
                        "storage": {
                            "grants": [
                                {
                                    "tools": [tool, "hmc_invoke_tool"],
                                    "connections": ["<default>"],
                                    "targets": "all-targets",
                                }
                            ]
                        }
                    }
                },
                "storage",
                TOOL_SECURITY,
                "storage-test.toml",
            )
            async with Client(create_mcp(policy)) as client:
                if surface == "gateway":
                    await client.call_tool(
                        "hmc_invoke_tool", {"name": tool, "arguments": arguments}
                    )
                else:
                    await client.call_tool(tool, arguments)
        else:
            async with HMCClient(make_config()) as client:
                if operation == "extend":
                    await client.extend_volume_group(VIOS, GROUP, [DISK])
                elif operation == "reduce":
                    await client.reduce_volume_group(VIOS, GROUP, DISK)
                else:
                    await client.delete_volume_group(
                        VIOS, GROUP, acknowledge_data_loss=True
                    )

    try:
        asyncio.run(dispatch())
    except (HMCError, ToolError, ValueError) as error:
        return str(error)
    return None


def compare_group_children(posted, prepared, operation, description):
    body = DET.fromstring(posted)
    original = copy.deepcopy(prepared.find(".//{*}content")[0])
    submitted = body.find("{*}PhysicalVolumes").findall("{*}PhysicalVolume")
    names = [pv.findtext("{*}VolumeName") for pv in submitted]
    assert sorted(names) == (
        sorted(["dev-299", DISK]) if operation == "extend" else ["dev-299"]
    )
    for root in (original, body):
        members = root.find("{*}PhysicalVolumes")
        for pv in members.findall("{*}PhysicalVolume"):
            if pv.findtext("{*}VolumeName").strip() == DISK:
                members.remove(pv)

    def representation(node):
        return (
            node.tag,
            node.attrib,
            node.text if node.text and node.text.strip() else None,
            [representation(child) for child in node],
        )

    member = pv_element(body, "dev-299")
    assert pv_element(prepared, "dev-299").findtext("{*}Description") == description
    assert member.findtext("{*}Description") == description
    assert member.findtext("{*}ReservePolicy") == "NoReserve"
    assert member.findtext("{*}ReservePolicyAlgorithm") == "Failover"
    assert representation(original) == representation(body)


def mapping_observation(vios, fault):
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    if fault in (
        "unrelated physical mapping",
        "physical mapping conflict",
        "physical mapping alias",
        "mapping secondary conflict",
        "mapping secondary omitted",
        "path secondary omitted",
    ) or fault.startswith("paired mapping "):
        row = mapping.find(".//{*}VirtualSCSIMapping")
        storage = row.find("{*}Storage")
        storage.remove(storage.find("{*}VirtualDisk"))
        physical = copy.deepcopy(pv_element(vios, "dev-310"))
        if fault == "physical mapping conflict":
            change(physical, "UniqueDeviceID", "different-device")
        if fault == "physical mapping alias":
            change(physical, "VolumeName", "other-local-name")
        if fault == "mapping secondary conflict":
            change(physical, "VolumeUniqueID", "different-secondary-id")
        if fault in (
            "mapping secondary omitted",
            "path secondary omitted",
        ) or fault.startswith("paired mapping "):
            disk = (
                physical
                if fault == "mapping secondary omitted"
                else pv_element(vios, "dev-310")
            )
            disk.remove(disk.find("{*}VolumeUniqueID"))
        storage.append(physical)
        change(
            row.find("{*}ServerAdapter"),
            "BackingDeviceName",
            physical.findtext("{*}VolumeName"),
        )
        target = row.find("{*}TargetDevice")[0]
        target.tag = (
            target.tag.rpartition("}")[0] + "}PhysicalVolumeVirtualTargetDevice"
        )
        if fault.startswith("paired mapping "):
            other = copy.deepcopy(row)
            change(other.find("{*}ServerAdapter"), "AdapterName", "vhost90")
            change(other.find("{*}TargetDevice")[0], "TargetName", "vtscsi90")
            second = other.find("{*}Storage/{*}PhysicalVolume")
            if fault == "paired mapping conflict":
                change(second, "VolumeUniqueID", "different-secondary-id")
            if fault in ("paired mapping first omits", "paired mapping second omits"):
                disk = physical if fault == "paired mapping first omits" else second
                disk.remove(disk.find("{*}VolumeUniqueID"))
            mapping.find(".//{*}VirtualSCSIMappings").append(other)
    else:
        release_virtual_disk_mapping(mapping)
    return mapping


@pytest.mark.parametrize("surface", ["client", "cli", "mcp", "gateway"])
@pytest.mark.parametrize(
    ("operation", "fault", "message", "writes"),
    [
        ("extend", "valid", None, 1),
        ("extend", "supplementary omission", None, 1),
        ("extend", "unrelated physical mapping", None, 1),
        ("extend", "physical mapping conflict", "mapped physical volume", 0),
        ("extend", "physical mapping alias", "mapped physical volume", 0),
        ("extend", "mapping secondary conflict", "VolumeUniqueID", 0),
        ("extend", "mapping secondary omitted", None, 1),
        ("extend", "path secondary omitted", None, 1),
        ("extend", "paired mapping agreement", None, 1),
        ("extend", "paired mapping first omits", None, 1),
        ("extend", "paired mapping second omits", None, 1),
        ("extend", "paired mapping conflict", "VolumeUniqueID", 0),
        ("extend", "transport annotation", None, 1),
        ("extend", "malformed FC flag", "IsFibreChannelBacked", 0),
        ("extend", "malformed iSCSI flag", "IsISCSIBacked", 0),
        ("extend", "annotated VIOS", None, 1),
        ("extend", "IsFibreChannelBacked", "IsFibreChannelBacked", 0),
        ("extend", "IsISCSIBacked", "IsISCSIBacked", 0),
        ("extend", "UTF-16 acknowledgement", None, 1),
        ("extend", "HTTP acknowledgement charset", None, 1),
        ("extend", "unreadable acknowledgement charset", "Unsupported XML encoding", 1),
        ("extend", "invalid acknowledgement bytes", "Failed to parse", 1),
        ("reduce", "valid", None, 1),
        ("extend", "CRLF description", None, 1),
        ("extend", "LF description", None, 1),
        ("reduce", "CRLF description", None, 1),
        ("reduce", "LF description", None, 1),
        ("reduce", "padded member", None, 1),
        ("reduce", "duplicate padded member", "duplicate PhysicalVolume", 0),
        ("delete", "valid", None, 1),
        ("delete", "collection text", "element-only content", 0),
        ("delete", "collection tail", "element-only content", 0),
        ("extend", "ReservePolicy", "ReservePolicy", 0),
        ("reduce", "ReservePolicyAlgorithm", "ReservePolicyAlgorithm", 0),
        ("extend", "final omission", "changed since", 0),
        ("extend", "readback omission", "unverified", 1),
        ("extend", "invalid encoding", "inventory", 0),
        ("extend", "unknown encoding", "inventory", 0),
        ("extend", "identity conflict", "changed disk identities", 1),
        ("delete", "retained", "still listed", 1),
        ("delete", "readback feed whitespace", None, 1),
        ("delete", "accepted feed text", "state unverified", 1),
        ("delete", "accepted feed tail", "state unverified", 1),
        ("delete", "uncertain feed text", "state unverified", 1),
        ("delete", "uncertain feed tail", "state unverified", 1),
        ("delete", "misplaced feed content", "state unverified", 1),
        ("delete", "unreadable feed link", "state unverified", 1),
        ("delete", "unreadable feed count", "state unverified", 1),
    ],
)
def test_guarded_mutations_over_http(
    mock_hmc, surface, operation, fault, message, writes
):
    vios = eligible_vios()
    if operation == "reduce":
        change(pv_element(vios, DISK), "AvailableForUsage", "false")
    if fault in ("ReservePolicy", "ReservePolicyAlgorithm"):
        change(pv_element(vios, "dev-299"), fault, "different")
    if fault == "annotated VIOS":
        resource = vios.find(".//{*}VirtualIOServer")
        for field in (
            "Metadata/{*}Atom/{*}AtomID",
            "PartitionUUID",
            "PartitionType",
            "PartitionName",
        ):
            resource.find("{*}" + field).set("ksv", "V1_14_0")
    if fault == "supplementary omission":
        retained = pv_element(vios, "dev-299")
        retained.remove(retained.find("{*}ReservePolicyAlgorithm"))
    mapping = mapping_observation(vios, fault)
    if fault == "transport annotation":
        for key in ("IsFibreChannelBacked", "IsISCSIBacked"):
            pv_element(vios, DISK).find("{*}" + key).set("ksv", "V1_14_0")
    if fault in ("malformed FC flag", "malformed iSCSI flag"):
        field = (
            "IsFibreChannelBacked" if fault == "malformed FC flag" else "IsISCSIBacked"
        )
        flag = pv_element(vios, DISK).find("{*}" + field)
        flag.set("text", flag.text)
        flag.text = None
    group = DET.fromstring(capture("rest-volume-group"))
    change(pv_element(group, "dev-299"), "Description", "café")
    retained = pv_element(group, "dev-299")
    retained.find("{*}UniqueDeviceID").set("ksv", "V1_14_0")
    base = serialized(group)
    before = extended_group(vios, original=base) if operation == "reduce" else base
    after = DET.fromstring(
        extended_group(vios, original=base) if operation == "extend" else base
    )
    pv_element(after, "dev-299").find("{*}UniqueDeviceID").attrib.pop("ksv")
    final = DET.fromstring(before)
    if fault in ("padded member", "duplicate padded member"):
        member = pv_element(final, DISK)
        if fault == "duplicate padded member":
            final.find(".//{*}PhysicalVolumes").append(copy.deepcopy(member))
        change(member, "VolumeName", "\n  " + DISK + "\n")
    initial_detail = DET.fromstring(before)
    if fault in ("collection text", "collection tail"):
        disks = initial_detail.find(".//{*}VirtualDisks")
        if fault == "collection text":
            disks.text = "unreadable collection"
        else:
            disks.find("{*}Metadata").tail = "unreadable collection"
    change(pv_element(final, "dev-299"), "Description", "final café")
    if fault in ("final omission", "readback omission"):
        member = pv_element(final if fault == "final omission" else after, "dev-299")
        member.remove(member.find("{*}ReservePolicyAlgorithm"))
    if fault == "identity conflict":
        change(pv_element(after, "dev-299"), "UniqueDeviceID", "different-disk")
    description = "final café"
    if fault in ("CRLF description", "LF description"):
        newline = "\r\n" if fault == "CRLF description" else "\n"
        description = f"bay 1{newline}rack 7"
        for entry in (final, after):
            resource = entry.find("{*}content")[0]
            resource.tail = newline + "  "
            field = pv_element(resource, "dev-299").find("{*}Description")
            field.text = description
            field.tail = newline + "    "
    final_bytes = ET.tostring(
        final, encoding="iso-8859-1", xml_declaration=True
    ).replace(b"\r", b"&#xD;")
    after_bytes = ET.tostring(after, encoding="utf-8").replace(b"\r", b"&#xD;")
    if fault == "invalid encoding":
        final_bytes = ET.tostring(final, encoding="utf-8").replace(
            "café".encode(), bytes([255])
        )
    elif fault == "unknown encoding":
        final_bytes = final_bytes.replace(b"iso-8859-1", b"unknown-fixture-encoding")
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    system_view = copy.deepcopy(vios)
    if fault in ("IsFibreChannelBacked", "IsISCSIBacked"):
        flag = pv_element(system_view, DISK).find("{*}" + fault)
        flag.text = "true" if flag.text == "false" else "false"
    respond(mock_hmc, PEERS, feed(PEERS, serialized(system_view)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    readback = DET.fromstring(
        feed(GROUPS, before) if fault == "retained" else feed(GROUPS)
    )
    if "feed" in fault:
        if fault.endswith("text"):
            readback.text = "unreadable collection"
        elif fault.endswith("tail"):
            readback.find("{*}link").tail = "unreadable collection"
        elif fault == "unreadable feed link":
            readback.find("{*}link").text = "incomplete"
        elif fault == "unreadable feed count":
            count = ET.SubElement(
                readback, "{http://a9.com/-/spec/opensearch/1.1/}totalResults"
            )
            count.text = "0"
            ET.SubElement(count, "more").text = "1"
        elif fault == "misplaced feed content":
            readback.append(copy.deepcopy(group.find("{*}content")))
        else:
            readback.text = "\n"
            readback.find("{*}link").tail = "\t"
    collection = mock_hmc.get(GROUPS).mock(
        side_effect=[
            httpx.Response(200, text=feed(GROUPS, before)),
            httpx.Response(200, content=ET.tostring(readback)),
        ]
    )
    detail = mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, content=ET.tostring(initial_detail)),
            httpx.Response(200, content=final_bytes, headers={"ETag": '"verified"'}),
            httpx.Response(200, content=after_bytes),
        ]
    )
    acknowledgement = before.encode()
    response_headers = {}
    if fault == "UTF-16 acknowledgement":
        acknowledgement = ET.tostring(
            DET.fromstring(before), encoding="utf-16", xml_declaration=True
        )
    elif fault in (
        "HTTP acknowledgement charset",
        "unreadable acknowledgement charset",
        "invalid acknowledgement bytes",
    ):
        acknowledgement = before.encode("iso-8859-1")
        charset = {
            "HTTP acknowledgement charset": "iso-8859-1",
            "unreadable acknowledgement charset": "unknown-fixture-encoding",
            "invalid acknowledgement bytes": "utf-8",
        }[fault]
        response_headers["Content-Type"] = f"application/atom+xml; charset={charset}"
    post = mock_hmc.post(GROUP_PATH).mock(
        return_value=httpx.Response(
            200, content=acknowledgement, headers=response_headers
        )
    )
    status = 500 if fault.startswith("uncertain feed") else 204
    deletion = mock_hmc.delete(GROUP_PATH).mock(return_value=httpx.Response(status))
    outcome = call_mutation(surface, operation)
    if message is None:
        assert outcome is None
    else:
        assert outcome is not None and message in outcome
    assert post.call_count + deletion.call_count == writes
    if post.called:
        if fault in (
            "unreadable acknowledgement charset",
            "invalid acknowledgement bytes",
        ):
            assert "inspect" in outcome.lower() and "readback shows" in outcome
        assert detail.call_count == 3
        assert post.calls.last.request.headers["If-Match"] == '"verified"'
        prepared = DET.fromstring(detail.calls[1].response.content)
        submitted = post.calls.last.request.content
        compare_group_children(submitted, prepared, operation, description)
        if fault in ("CRLF description", "LF description"):
            assert prepared.find("{*}content")[0].tail == newline + "  "
            assert submitted.endswith(b">")
            given = pv_element(prepared, "dev-299").find("{*}Description")
            sent = pv_element(DET.fromstring(submitted), "dev-299").find(
                "{*}Description"
            )
            assert given.tail == sent.tail == newline + "    "
    if deletion.called:
        assert collection.call_count == 2
        if message == "state unverified":
            assert "inspect" in outcome.lower() and "the group absent" not in outcome
            if status == 500:
                assert "500" in outcome and "DELETE" in outcome


@pytest.mark.parametrize("surface", ["client", "cli", "mcp", "gateway"])
@pytest.mark.parametrize(
    "case",
    [
        "matching owners",
        "conflicting owners",
        "hidden root conflict",
        "free neighbor",
        "annotated readback",
        "changed readback",
        "aliased owner",
        "link-only alias",
        "link-only unique",
        "annotated owner link",
        "accepted malformed owner link",
        "uncertain malformed owner link",
    ],
)
def test_mapping_owner_corroboration_over_http(mock_hmc, surface, case):
    neighbor = "aaaaaaaa-abcd-4ef0-8abc-000000000050"
    vios = eligible_vios()
    pools = vios.find(".//{*}StoragePools")
    link = copy.deepcopy(pools.find("{*}link"))
    link.set("href", GROUPS + "/" + neighbor)
    pools.append(link)
    source = capture("rest-volume-group")
    selected = DET.fromstring(source)
    other = DET.fromstring(
        source.replace(GROUP, neighbor).replace(GROUP.upper(), neighbor.upper())
    )
    group = other.find(".//{*}content")[0]
    change(
        group,
        "GroupName",
        "rootvg" if case == "hidden root conflict" else "other-group",
    )
    for tag in ("GroupSerialID", "UniqueDeviceID"):
        change(group, tag, "other-" + tag)
    members = group.find("{*}PhysicalVolumes")
    members.remove(members.find("{*}PhysicalVolume"))
    members.append(copy.deepcopy(pv_element(vios, "dev-310")))
    if case == "free neighbor":
        change(pv_element(vios, "dev-310"), "AvailableForUsage", "true")
    projection = DET.fromstring(capture("rest-vios-scsi-mapping"))
    mapping = projection.find(".//{*}VirtualSCSIMapping")
    backed = mapping.find("{*}Storage/{*}VirtualDisk")
    namespace = backed.tag.rpartition("}")[0] + "}"
    target_disk = copy.deepcopy(backed)
    change(target_disk, "UniqueDeviceID", "selected-disk-id")
    target_disk.find("{*}UniqueDeviceID").set("ksv", "V1_14_0")
    if "owner link" in case:
        ET.SubElement(
            target_disk,
            namespace + "VolumeGroup",
            {"href": GROUP_PATH, "rel": "related"},
        )
    selected.find(".//{*}VirtualDisks").append(target_disk)
    if case == "hidden root conflict":
        change(target_disk, "DiskName", "other-name")
        change(backed, "UniqueDeviceID", "selected-disk-id")
        ET.SubElement(
            backed,
            namespace + "VolumeGroup",
            {"href": GROUPS + "/" + neighbor, "rel": "related"},
        )
    else:
        peer_disk = copy.deepcopy(backed)
        change(peer_disk, "UniqueDeviceID", "neighbor-disk-id")
        if case in ("aliased owner", "link-only alias"):
            change(peer_disk, "DiskName", "another-disk-name")
            change(peer_disk, "UniqueDeviceID", "selected-disk-id")
        group.find("{*}VirtualDisks").append(peer_disk)
        explicit = copy.deepcopy(mapping)
        disk = explicit.find("{*}Storage/{*}VirtualDisk")
        disk.remove(disk.find("{*}UniqueDeviceID"))
        ET.SubElement(
            disk, namespace + "VolumeGroup", {"href": GROUP_PATH, "rel": "related"}
        )
        vios.find(".//{*}VirtualSCSIMappings").append(explicit)
        change(
            backed,
            "UniqueDeviceID",
            "neighbor-disk-id" if case == "conflicting owners" else "selected-disk-id",
        )
    if case in ("link-only alias", "link-only unique"):
        release_virtual_disk_mapping(projection)
    before = serialized(selected)
    after = DET.fromstring(extended_group(vios, original=before))
    disk_id = after.find(".//{*}VirtualDisks/{*}VirtualDisk/{*}UniqueDeviceID")
    if case in ("annotated readback", "changed readback"):
        disk_id.attrib.pop("ksv")
    if case == "annotated owner link":
        after.find(".//{*}VirtualDisks/{*}VirtualDisk/{*}VolumeGroup").set(
            "ksv", "V1_14_0"
        )
    if "malformed owner link" in case:
        after.find(
            ".//{*}VirtualDisks/{*}VirtualDisk/{*}VolumeGroup"
        ).text = "unexpected"
    if case == "changed readback":
        disk_id.text = "replacement-disk-id"
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(projection))
    respond(mock_hmc, GROUPS, feed(GROUPS, before, serialized(other)))
    detail = mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=before),
            httpx.Response(200, text=before, headers={"ETag": '"verified"'}),
            httpx.Response(200, content=ET.tostring(after)),
        ]
    )
    status = 500 if case == "uncertain malformed owner link" else 200
    post = mock_hmc.post(GROUP_PATH).mock(
        return_value=httpx.Response(status, text=before)
    )
    deleted = mock_hmc.delete(GROUP_PATH)
    result = call_mutation(surface, "extend")
    if case in (
        "matching owners",
        "annotated readback",
        "changed readback",
        "link-only unique",
        "annotated owner link",
        "accepted malformed owner link",
        "uncertain malformed owner link",
    ):
        if "malformed owner link" in case:
            assert (
                result is not None
                and "unverified" in result
                and "inspect" in result.lower()
            )
            if case == "uncertain malformed owner link":
                assert "POST" in result and "500" in result
        elif case == "changed readback":
            assert result is not None and "changed virtual disks" in result
        else:
            assert result is None
        assert post.call_count == 1 and detail.call_count == 3
    else:
        assert result is not None and (
            {
                "conflicting owners": "conflicting",
                "free neighbor": "physical inventory",
                "aliased owner": "conflicting volume group owners",
                "link-only alias": "conflicting volume group owners",
                "hidden root conflict": "attribute mapped",
            }[case]
            in result
        )
        assert not post.called
    assert not deleted.called
