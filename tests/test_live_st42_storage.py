"""ST42 guard and recovery behavior against an offline VIOS model."""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
from collections import Counter
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import httpx
import pytest
from defusedxml import ElementTree as DET

from hmcpctl.client.volume_group_lifecycle import vios_identity
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import localname, parse_feed

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import config as live_config
from live_test import runner
from live_test import st42_identity as st42
from live_test import st42_reservation as custody
from live_test.arms.released_volume_group import run_released_volume_group
from live_test.st42_native import ReleasedClient

from hmcpctl.client.core import HMCClient

PV = "hdisk9"
PVID = "0000000000000009"
GROUP = "hpvg1234abcd"
PV2 = "hdisk6"
PVID2 = "0000000000000006"
DEVICE2 = "6" * 46
VOLUME2 = "f" * 42


def add_member(group, name, device, volume):
    """Append a copy of *group*'s first member renamed to another disk."""
    volumes = group.find(".//{*}PhysicalVolumes")
    member = DET.fromstring(ET.tostring(volumes.find("{*}PhysicalVolume")))
    for field, value in (
        ("VolumeName", name),
        ("UniqueDeviceID", device),
        ("VolumeUniqueID", volume),
    ):
        set_field(member, field, value)
    volumes.append(member)
    return member


def captured_entry(name):
    path = Path(__file__).parent / "fixtures" / "live" / f"{name}.json"
    return DET.fromstring(json.loads(path.read_text())["body"])


def atom_feed(entries, path):
    ns = "{http://www.w3.org/2005/Atom}"
    feed = ET.Element(ns + "feed")
    ET.SubElement(feed, ns + "link", {"rel": "self", "href": path})
    feed.extend(entries)
    return ET.tostring(feed)


def set_field(node, tag, value):
    node.find("{*}" + tag).text = value


def group_xml(name, pv, uid, device, volume):
    entry = captured_entry("rest-volume-group")
    original = entry.find("{*}id").text
    entry = DET.fromstring(ET.tostring(entry).replace(original.encode(), uid.encode()))
    resource = entry.find("{*}content")[0]
    set_field(resource, "GroupName", name)
    set_field(resource, "GroupSerialID", uid + "-serial")
    set_field(resource, "UniqueDeviceID", uid + "-device")
    member = resource.find("{*}PhysicalVolumes/{*}PhysicalVolume")
    for field, value in (
        ("VolumeName", pv),
        ("UniqueDeviceID", device),
        ("VolumeUniqueID", volume),
    ):
        set_field(member, field, value)
    return entry


class Inventory:
    """Replay capture-shaped REST responses and independent VIOS CLI observations."""

    def __init__(self, fault):
        self.fault = fault
        self.vios = parse_feed(ET.tostring(captured_entry("rest-vios-entry")))[0]
        self.uuid, self.name, self.system = vios_identity(self.vios)
        self.number = int(self.vios["Resource"]["PartitionID"])
        self.gid = captured_entry("rest-volume-group").find("{*}id").text.lower()
        self.device = "d" * 46
        self.volume = "c" * 42 if fault == "shared-secondary" else "a" * 42
        self.root = "11111111-0000-4000-8000-000000000001"
        self.peer = "22222222-0000-4000-8000-000000000002"
        self.inside = False
        self.created = self.consent = 0
        self.calls = []
        self.requests = []
        self.detail_reads = 0
        self.phase = None
        self.second = False
        self.extended = False
        self.posts = []

    def group(self, *, root=False, detail=False):
        if root:
            if self.fault in {"local-owned", "local-owned-available"}:
                return group_xml("rootvg", PV, self.root, self.device, self.volume)
            if self.fault in {"late-serial-claim", "late-device-claim"}:
                group = group_xml("rootvg", "hdisk0", self.root, "b" * 46, "c" * 42)
                claim = (
                    "GroupSerialID"
                    if self.fault == "late-serial-claim"
                    else "UniqueDeviceID"
                )
                value = self.gid + (
                    "-serial" if self.fault == "late-serial-claim" else "-device"
                )
                set_field(group.find("{*}content")[0], claim, value)
                return group
            group = group_xml("rootvg", "hdisk0", self.root, "b" * 46, "c" * 42)
            if self.fault == "second-device-grouped":
                add_member(group, "hdisk5", DEVICE2, VOLUME2)
            return group
        uid = self.uuid if self.fault == "reused-group" and not detail else self.gid
        volume = "changed" if detail and self.fault == "changed-detail" else self.volume
        group = group_xml(GROUP, PV, uid, self.device, volume)
        resource = group.find("{*}content")[0]
        if (
            self.created
            and self.fault
            in {
                "backing-changed",
                "backing-lost",
                "device-backing-changed",
                "device-backing-lost",
            }
            and self.phase == "created"
        ):
            field = resource.find(
                "{*}UniqueDeviceID"
                if self.fault.startswith("device-")
                else "{*}GroupSerialID"
            )
            if self.fault.endswith("changed"):
                field.text = "replacement"
            else:
                resource.remove(field)
        if self.extended:
            add_member(group, PV2, DEVICE2, VOLUME2)
        if self.fault == ("late-detail-occupancy" if detail else "late-list-occupancy"):
            set_field(resource, "FreeSpace", "1")
        if self.fault == "case-route" and self.phase == "created":
            group.find("{*}id").text = self.gid.upper()
            resource.find("{*}Metadata/{*}Atom/{*}AtomID").text = self.gid.upper()
            for link in group.findall("{*}link"):
                link.set(
                    "href", link.attrib["href"].replace(self.gid, self.gid.upper())
                )
        return group

    def set_mapping_backing(self, collection, mappings):
        if mappings and self.fault in {"mapped-neighbor", "mapped-release"}:
            row = collection.find("{*}VirtualSCSIMapping")
            storage = row.find("{*}Storage")
            storage.remove(storage.find("{*}VirtualDisk"))
            physical = self.group(root=self.fault == "mapped-neighbor").find(
                ".//{*}PhysicalVolume"
            )
            storage.append(physical)
            set_field(
                row.find("{*}ServerAdapter"),
                "BackingDeviceName",
                physical.findtext("{*}VolumeName"),
            )
            target = row.find("{*}TargetDevice")[0]
            target.tag = (
                target.tag.rpartition("}")[0] + "}PhysicalVolumeVirtualTargetDevice"
            )
        else:
            collection.clear()

    def vios_entry(self, peer=False, *, mappings=False):
        entry = captured_entry(
            "rest-vios-scsi-mapping" if mappings else "rest-vios-entry"
        )
        resource = entry.find("{*}content")[0]
        set_field(
            resource,
            "SystemName",
            "wrong-system" if self.fault == "wrong-rest-system" else "sys-A",
        )
        keep = {
            "Metadata",
            "PartitionType",
            "PartitionID",
            "PartitionUUID",
            "PartitionName",
            "SystemName",
            "AssociatedManagedSystem",
            "VirtualSCSIMappings",
            "PhysicalVolumes",
        }
        for node in list(resource):
            if localname(node.tag) not in keep:
                resource.remove(node)
        self.set_mapping_backing(resource.find("{*}VirtualSCSIMappings"), mappings)
        volumes = resource.find("{*}PhysicalVolumes")
        if volumes is not None:
            volumes.clear()
        for root in (True, False) if volumes is not None else ():
            member = (
                group_xml("rootvg", "hdisk0", self.root, "b" * 46, "c" * 42)
                if root
                else self.group()
            ).find(".//{*}PhysicalVolume")
            if (
                not peer
                and not root
                and self.phase == "product-create"
                and self.fault
                in {"alias-conflict", "primary-conflict", "missing-released-path"}
            ):
                self.phase = "contradictory-selected-read"
                if self.fault == "missing-released-path":
                    continue
                if self.fault == "alias-conflict":
                    set_field(member, "UniqueDeviceID", "e" * 46)
                else:
                    set_field(member, "VolumeName", "hdisk7")
            if peer and not root and self.fault == "healthy-peer":
                set_field(member, "VolumeName", "hdisk71")
            if peer and not root and self.fault == "peer-secondary-disagrees":
                set_field(member, "VolumeUniqueID", "e" * 42)
            set_field(
                member,
                "AvailableForUsage",
                "false"
                if root
                or (self.inside and not peer)
                or (
                    peer
                    and self.fault
                    not in {
                        "peer-secondary-disagrees",
                        "healthy-peer",
                        "peer-mapping",
                        "product-peer-number",
                        "second-peer-owned",
                    }
                )
                else "true",
            )
            if self.fault in {"local-owned", "not-free"} and not root:
                set_field(member, "AvailableForUsage", "false")
            volumes.append(member)
        if volumes is not None and self.second and not peer:
            self.second_path(volumes)
        if volumes is not None and peer and self.fault == "second-peer-owned":
            held = add_member(self.group(), PV2, DEVICE2, VOLUME2)
            set_field(held, "AvailableForUsage", "false")
            volumes.append(held)
        if peer:
            set_field(resource, "PartitionName", "peer-vios")
            set_field(
                resource,
                "PartitionID",
                str(self.number) if self.fault == "peer-collision" else "14",
            )
            return DET.fromstring(
                ET.tostring(entry)
                .replace(self.uuid.upper().encode(), self.peer.encode())
                .replace(self.uuid.encode(), self.peer.encode())
            )
        return entry

    def second_path(self, volumes):
        if self.fault == "second-missing":
            return
        device = self.device if self.fault == "second-shares-device" else DEVICE2
        member = add_member(self.group(), PV2, device, VOLUME2)
        set_field(
            member,
            "AvailableForUsage",
            "false" if self.extended or self.fault == "second-owned" else "true",
        )
        if self.fault == "second-no-volume":
            member.remove(member.find("{*}VolumeUniqueID"))
        volumes.append(member)
        if self.fault == "second-alias-conflict":
            alias = add_member(self.group(), "hdisk5", DEVICE2, VOLUME2)
            set_field(alias, "AvailableForUsage", "true")
            volumes.append(alias)

    def membership(self, request):
        assert request.url.path.lower().endswith("/" + self.gid)
        assert request.headers["If-Match"] == '"v1"'
        doc = DET.fromstring(request.content)
        members = sorted(
            m.findtext("{*}VolumeName")
            for m in doc.findall("{*}PhysicalVolumes/{*}PhysicalVolume")
        )
        self.posts.append(members)
        operation = "extend" if len(self.posts) == 1 else "reduce"
        if self.fault == f"rejected-{operation}":
            return httpx.Response(500)
        self.extended = PV2 in members and self.fault != "extend-diverges"
        if self.fault == f"lost-{operation}":
            raise httpx.ReadError("reply lost", request=request)
        return httpx.Response(200)

    def transport(self, request):
        path, method = request.url.path, request.method
        if path == "/rest/api/web/Logon":
            return httpx.Response(
                200,
                text="<LogonResponse><X-API-Session>test</X-API-Session></LogonResponse>",
            )
        self.requests.append((method, path))
        if method == "GET":
            if path.endswith("/quick/All"):
                return httpx.Response(
                    200, json=[{"SystemName": "sys-A", "UUID": self.system}]
                )
            if path.endswith("/VirtualIOServer"):
                entries = [] if self.fault == "wrong-vios" else [self.vios_entry()]
                if self.fault in {
                    "peer-owned",
                    "second-peer-owned",
                    "peer-secondary-disagrees",
                    "healthy-peer",
                    "product-peer-number",
                    "peer-collision",
                    "rest-only-peer",
                    "peer-mapping",
                }:
                    peer_row = self.vios_entry(peer=True)
                    if self.fault == "product-peer-number" and self.phase in {
                        "product-create",
                        "product-delete",
                    }:
                        set_field(
                            peer_row.find("{*}content")[0],
                            "PartitionID",
                            str(self.number),
                        )
                        self.phase = "conflicting-product-peer-read"
                    entries.append(peer_row)
                data = atom_feed(entries, path)
            elif path.endswith("/VolumeGroup"):
                rows = [self.group(root=True)]
                if self.inside:
                    rows.append(self.group())
                elif self.fault == "occupied-name":
                    rows.append(
                        group_xml(GROUP, "hdisk7", self.gid, "e" * 46, "f" * 42)
                    )
                if self.peer in path:
                    rows = []
                if self.peer in path and self.fault == "peer-owned":
                    group = group_xml(
                        "peer-owned", PV, self.gid, self.device, self.volume
                    )
                    group = DET.fromstring(
                        ET.tostring(group).replace(
                            self.uuid.upper().encode(), self.peer.encode()
                        )
                    )
                    rows = [group]
                if self.peer in path and self.fault == "second-peer-owned":
                    held = group_xml("peer-held", PV2, self.gid, DEVICE2, VOLUME2)
                    rows = [
                        DET.fromstring(
                            ET.tostring(held).replace(
                                self.uuid.upper().encode(), self.peer.encode()
                            )
                        )
                    ]
                data = atom_feed(rows, path)
            elif path.lower().endswith(("/" + self.uuid, "/" + self.peer)):
                entry = self.vios_entry(
                    peer=self.peer in path, mappings=bool(request.url.query)
                )
                if request.url.query and (
                    self.fault == "mapping-number"
                    or (self.fault == "peer-mapping" and self.peer in path)
                ):
                    set_field(entry.find("{*}content")[0], "PartitionID", "600")
                data = ET.tostring(entry)
            else:
                assert path.lower().endswith("/" + self.gid)
                if (
                    self.fault == "product-refusal-error"
                    and self.phase == "product-reduce"
                ):
                    return httpx.Response(503)
                self.detail_reads += 1
                group = self.group(detail=True)
                if self.fault == "divergent-native" and self.detail_reads == 3:
                    volumes = group.find(".//{*}PhysicalVolumes")
                    volumes.append(self.group(root=True).find(".//{*}PhysicalVolume"))
                return httpx.Response(
                    200, content=ET.tostring(group), headers={"ETag": '"v1"'}
                )
            if self.fault == "partial-feed" and path.endswith("/VolumeGroup"):
                return httpx.Response(
                    200, content=data, headers={"Content-Range": "items 0-0/2"}
                )
            return httpx.Response(200, content=data)
        if method == "PUT":
            assert path.lower().endswith("/" + self.uuid + "/volumegroup")
            self.created += 1
            self.inside = self.fault != "delayed"
            doc = DET.fromstring(request.content)
            assert doc.findtext("{*}GroupName") == GROUP
            assert [
                m.findtext("{*}VolumeName")
                for m in doc.findall("{*}PhysicalVolumes/{*}PhysicalVolume")
            ] == [PV]
            if self.fault == "lost-create":
                raise httpx.ReadError("reply lost", request=request)
            if self.fault in {"baseline-receipt", "padded-receipt"}:
                receipt = group_xml(
                    GROUP,
                    PV,
                    self.root if self.fault == "baseline-receipt" else self.gid,
                    self.device,
                    self.volume,
                )
                if self.fault == "padded-receipt":
                    receipt.find("{*}id").text = " " + self.gid + " "
                return httpx.Response(201, content=ET.tostring(receipt))
            if self.fault == "single-feed-receipt":
                return httpx.Response(201, content=atom_feed([self.group()], path))
            if self.fault == "unreadable-receipt":
                return httpx.Response(201, content=b"<entry>")
            if self.fault == "multiple-receipts":
                return httpx.Response(
                    201, content=atom_feed([self.group(), self.group()], path)
                )
            body = (
                b""
                if self.fault == "missing-receipt"
                else ET.tostring(
                    self.group(detail=False)
                    if self.fault != "reused-group"
                    else group_xml(GROUP, PV, self.gid, self.device, self.volume)
                )
            )
            return httpx.Response(201, content=body)
        if method == "POST":
            return self.membership(request)
        assert method == "DELETE" and path.lower().endswith("/" + self.gid)
        assert request.content == b""
        self.consent += 1
        self.inside = self.fault == "delayed-delete"
        if self.fault in {"lost-delete", "lost-and-unreadable"}:
            raise httpx.ReadError("reply lost", request=request)
        return httpx.Response(204)

    def second_pvid(self):
        return "000000000000beef" if self.fault == "second-pvid-mismatch" else PVID2

    def second_rows(self):
        if not self.second:
            return ""
        owner = (
            GROUP
            if self.extended
            else "rootvg"
            if self.fault == "second-owned"
            else "None"
        )
        rows = f"\n{PV2}:{self.second_pvid()}:{owner}"
        if self.fault == "second-duplicate-pvid":
            rows += f"\nhdisk5:{PVID2}:None"
        return rows

    async def call_tool(self, tool, args):
        self.calls.append((tool, args))
        assert tool == "hmc_run_command"
        return SimpleNamespace(data=self.command(args["cmd"]))

    def command(self, cmd):
        if cmd.startswith("lssyscfg"):
            number = self.number + (self.fault == "wrong-cli")
            selected = f"{self.name},{number},vioserver,{self.root if self.fault == 'wrong-cli-uuid' else self.uuid}"
            if self.fault in {
                "cli-only-peer",
                "second-peer-owned",
                "peer-secondary-disagrees",
                "healthy-peer",
                "product-peer-number",
                "peer-owned",
                "peer-collision",
                "peer-mapping",
            }:
                return selected + f"\npeer-vios,14,vioserver,{self.peer}"
            return selected
        parts = shlex.split(cmd)
        assert parts[:5] == ["viosvrcmd", "-m", "sys-A", "--id", str(self.number)]
        inner = parts[-1]
        if inner == st42.COMMANDS[0]:
            pvid = "000000000000beef" if self.fault == "reused-disk" else PVID
            extra = f"\nhdisk8:{PVID}:None" if self.fault == "duplicate-pvid" else ""
            if self.fault == "other-assignment":
                extra = "\nhdisk7:0000000000000007:unlisted"
            owner = "None" if self.fault == "neighbor-unassigned" else "rootvg"
            return f"{PV}:{pvid}:{GROUP if self.inside else 'None'}\nhdisk0:0000000000000001:{owner}{extra}{self.second_rows()}"
        if inner == st42.COMMANDS[1]:
            if self.consent and self.fault in {"readback", "lost-and-unreadable"}:
                raise RuntimeError("independent disk inventory failed")
            pvid = "000000000000beef" if self.fault == "reused-disk" else PVID
            rows = [] if self.inside else [f"{PV}:{pvid}:1000"]
            if self.second and not self.extended and self.fault != "second-owned":
                rows.append(f"{PV2}:{self.second_pvid()}:1000")
            return "\n".join(rows) or ":"
        if inner == "lsvg":
            return f"rootvg\n{GROUP}" if self.inside else "rootvg"
        if inner == f"lsvg -pv {GROUP} -field pvname -fmt :":
            lagging = self.fault == "cli-member-lag" and self.phase == "extended"
            members = [PV, PV2] if self.extended and not lagging else [PV]
            return "\n".join(members) + (
                "\nhdisk8" if self.fault == "extra-member" else ""
            )
        assert inner == f"lsvg -lv {GROUP}"
        header = "another-group" if self.fault == "wrong-lv-header" else GROUP
        return f"{header}:\nLV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT\n" + (
            "op-disk jfs2 1 1 1 open/syncd N/A\n" if self.fault == "nonempty" else ""
        )


@pytest.fixture(autouse=True)
def private_home_for_direct_ssh(monkeypatch, tmp_path):
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh/known_hosts").touch(mode=0o600)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))


def setup_case(monkeypatch, fault=None, *, second=False):
    model = Inventory(fault)
    model.second = second
    monkeypatch.setattr(runner, "served_client", lambda: nullcontext(model))
    config = HMCConfig(
        host="hmc.test", port=443, user="tester", password="p", verify_ssl=True
    )
    for key, value in {
        "HMC_HOST": config.host,
        "HMC_USER": config.user,
        "HMC_PORT": str(config.port),
        "HMC_VERIFY_SSL": "true",
    }.items():
        monkeypatch.setenv(key, value)
    state = runner.RunState(
        config=live_config.LiveTestConfig(
            system_name="sys-A", vdisk_volume_group_name="rootvg"
        ),
        hmc_config=config,
    )
    release = st42.Release("sys-A", model.name, PV, PVID, GROUP)
    pair = st42.Second(PV2, PVID2) if second else None
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url=self.config.base_url,
            transport=httpx.MockTransport(model.transport),
        ),
    )
    return state, model, ReleasedClient(config, release, pair)


@pytest.mark.parametrize(
    "fault, puts, deletes, accepted",
    [
        (None, 1, 1, True),
        ("case-route", 1, 1, True),
        ("baseline-receipt", 1, 0, False),
        ("padded-receipt", 1, 1, True),
        ("peer-secondary-disagrees", 0, 0, False),
        ("healthy-peer", 1, 1, True),
        ("neighbor-unassigned", 0, 0, False),
        ("shared-secondary", 1, 1, True),
        ("mapped-neighbor", 1, 1, True),
        ("mapped-release", 0, 0, False),
        ("occupied-name", 0, 0, False),
        ("wrong-rest-system", 0, 0, False),
        ("partial-feed", 0, 0, False),
        ("other-assignment", 0, 0, False),
        ("wrong-cli", 0, 0, False),
        ("wrong-vios", 0, 0, False),
        ("peer-owned", 0, 0, False),
        ("divergent-native", 1, 0, False),
        ("unreadable-receipt", 1, 0, False),
        ("delayed", 1, 0, False),
        ("readback", 1, 1, False),
        ("lost-and-unreadable", 1, 1, False),
        ("local-owned", 0, 0, False),
        ("local-owned-available", 0, 0, False),
        ("not-free", 0, 0, False),
        ("mapping-number", 0, 0, False),
        ("peer-collision", 0, 0, False),
        ("peer-mapping", 0, 0, False),
        ("cli-only-peer", 0, 0, False),
        ("rest-only-peer", 0, 0, False),
        ("wrong-cli-uuid", 0, 0, False),
        ("reused-disk", 0, 0, False),
        ("duplicate-pvid", 0, 0, False),
        ("backing-changed", 1, 0, False),
        ("backing-lost", 1, 0, False),
        ("device-backing-changed", 1, 0, False),
        ("device-backing-lost", 1, 0, False),
        ("reused-group", 1, 0, False),
        ("changed-detail", 1, 0, False),
        ("missing-receipt", 1, 0, False),
        ("multiple-receipts", 1, 0, False),
        ("single-feed-receipt", 1, 1, True),
        ("lost-create", 1, 0, False),
        ("lost-delete", 1, 1, False),
        ("delayed-delete", 1, 1, False),
        ("extra-member", 1, 0, False),
        ("nonempty", 1, 0, False),
        ("wrong-lv-header", 1, 0, False),
    ],
)
@pytest.mark.asyncio
async def test_storage_trace(monkeypatch, fault, puts, deletes, accepted):
    state, model, native = setup_case(monkeypatch, fault)
    events = []

    def checkpoint(event):
        events.append(event)
        model.phase = event.event

    async with native:
        facts = await run_released_volume_group(state, native, checkpoint)
    trace = Counter(method for method, _ in model.requests)
    assert facts == {key: trace[key] for key in ("PUT", "POST", "DELETE")}
    assert facts == {"PUT": puts, "POST": 0, "DELETE": deletes}, state.results
    assert state.results[-1]["status"] == ("PASS" if accepted else "FAIL")
    assert state.results[-2]["native_storage_dispatches"] == facts
    if fault == "mapped-release":
        assert any("mapping" in str(row["data"]).lower() for row in state.results)
    if fault == "peer-mapping":
        assert any("contradicts CLI" in str(row["data"]) for row in state.results)
    if fault == "peer-secondary-disagrees":
        assert any("same native device" in str(row["data"]) for row in state.results)
    if fault == "baseline-receipt":
        assert [e.event for e in events] == ["create-intent"]
        assert native.group is None
    if fault in {"readback", "lost-and-unreadable"}:
        outcomes = {row["tool"]: row["status"] for row in state.results}
        assert outcomes["ST42 consented deletion"] == (
            "FAIL" if fault == "lost-and-unreadable" else "PASS"
        )
        assert outcomes["ST42 independent inventory observation"] == "FAIL"
    if accepted:
        assert (
            "GET",
            f"/rest/api/uom/VirtualIOServer/{model.vios['UUID']}",
        ) in model.requests
        assert native.target.vios_uuid == model.uuid
        assert [e.event for e in events] == [
            "create-intent",
            "created",
            "delete-intent",
        ]
        assert events[1].group.native_ids == (model.device, model.volume)
        assert events[1].group.uuid == model.gid
        assert events[1].dispatches == {"PUT": 1, "POST": 0, "DELETE": 0}
        assert (
            sum(
                row["tool"].startswith("ST42 refusal") and row["status"] == "PASS"
                for row in state.results
            )
            == 3
        )
        assert not model.inside and not state.observations


@pytest.mark.parametrize(
    "kind,puts,deletes",
    [
        ("checkpoint-before-create", 0, 0),
        ("deferred-checkpoint", 0, 0),
        ("after-request-hook", 0, 0),
        ("runtime-hook-failure", 0, 0),
        ("receipt", 1, 0),
        ("terminal-delete", 1, 0),
        ("interrupted-after-receipt", 1, 0),
        ("interrupt-create-intent", 0, 0),
        ("unexpected-callback-failure", 0, 0),
        ("transport-selection", 0, 0),
    ],
)
@pytest.mark.asyncio
async def test_callback_and_transport_boundaries(monkeypatch, kind, puts, deletes):
    state, model, native = setup_case(monkeypatch)
    events = []

    def checkpoint(event):
        events.append(event)
        if kind == "interrupt-create-intent" and event.event == "create-intent":
            raise asyncio.CancelledError()
        if kind == "unexpected-callback-failure":
            raise RuntimeError("checkpoint X-API-Session: sham-session-secret")
        if kind == "deferred-checkpoint":

            async def deferred():
                pytest.fail("deferred checkpoint must never authorize a write")

            return deferred()
        if event.event == "create-intent" and kind == "checkpoint-before-create":
            raise OSError("checkpoint unavailable")
        if event.event == "created" and kind == "receipt":
            raise OSError("receipt checkpoint unavailable")
        if event.event == "delete-intent" and kind == "terminal-delete":
            raise OSError("removal checkpoint unavailable")
        if event.event == "created" and kind == "interrupted-after-receipt":
            raise asyncio.CancelledError()

    async with native:

        async def refuse_built(request):
            if request.method == "PUT" and request.url.path.endswith("/VolumeGroup"):
                error = RuntimeError if kind == "runtime-hook-failure" else ValueError
                raise error("selected request rejected after build before transport")

        if kind in {"after-request-hook", "runtime-hook-failure"}:
            native._http.event_hooks["request"].append(refuse_built)
        if kind == "transport-selection":
            original_select = native._http._transport_for_url

            def select(url):
                if url.path.endswith("/VolumeGroup") and native.pending == ("PUT", 0):
                    raise ValueError("no transport selected")
                return original_select(url)

            monkeypatch.setattr(native._http, "_transport_for_url", select)
        if kind in {"interrupted-after-receipt", "interrupt-create-intent"}:
            with pytest.raises(asyncio.CancelledError):
                await run_released_volume_group(state, native, checkpoint)
            observed = state.results[-2]["native_storage_dispatches"]
            assert observed == {"PUT": puts if puts else None, "POST": 0, "DELETE": 0}
            if puts:
                assert events[-1].group.uuid == model.gid
                assert events[-1].dispatches["PUT"] == 1
        else:
            facts = await run_released_volume_group(state, native, checkpoint)
            assert facts == {"PUT": puts, "POST": 0, "DELETE": deletes}
    assert (model.created, model.consent) == (puts, deletes)
    assert not any(method == "POST" for method, _ in model.requests)
    assert state.results[-1]["status"] == "FAIL"
    assert "sham-session-secret" not in json.dumps(state.results)


@pytest.mark.asyncio
async def test_mismatched_reader_source_refuses_without_storage_reads(monkeypatch):
    state, model, native = setup_case(monkeypatch)
    state.hmc_config = HMCConfig(host="another.test", user="tester")
    async with native:
        facts = await run_released_volume_group(
            state, native, lambda event: pytest.fail("unexpected checkpoint")
        )
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert model.requests == []


@pytest.fixture
def matrix_repo(tmp_path):
    import subprocess

    repo = tmp_path / "candidate"
    subprocess.run(
        [
            "git",
            "clone",
            "--quiet",
            "--shared",
            str(Path(__file__).resolve().parents[1]),
            str(repo),
        ],
        check=True,
    )
    head = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    return repo, head


@pytest.mark.asyncio
async def test_native_and_served_evidence_reach_their_actual_consumers(
    monkeypatch, matrix_repo
):
    from datetime import UTC, datetime

    import hardware_matrix as matrix
    from fastmcp import Client
    from live_test import evidence
    from live_test.arms import storage

    from hmcpctl.authorization.access_policy import compile_access_policy
    from hmcpctl.server import TOOL_SECURITY, create_mcp

    state, model, native = setup_case(monkeypatch)
    async with native:
        assert await run_released_volume_group(state, native, lambda _: None) == {
            "PUT": 1,
            "POST": 0,
            "DELETE": 1,
        }
    assert not state.observations and not any(
        "cli_observation" in row for row in state.results
    )
    tool = "hmc_list_volume_groups"
    grant = {"tools": [tool], "connections": ["<default>"], "targets": "all-targets"}
    policy = compile_access_policy(
        {"policies": {"reads": {"grants": [grant]}}},
        "reads",
        TOOL_SECURITY,
        "test.toml",
    )
    for key, value in {
        "HMC_HOST": "hmc.test",
        "HMC_PORT": "443",
        "HMC_USER": "tester",
        "HMC_PASSWORD": "p",
    }.items():
        monkeypatch.setenv(key, value)
    async with Client(create_mcp(policy, catalog="registered")) as served:
        status, groups = await state.call(served, tool, vios_name_or_uuid=model.uuid)
    assert status == "PASS" and {group["name"] for group in groups} == {"rootvg"}
    state.artifacts.vios_partition_id = model.number
    await storage._verify_volume_groups(model, state, groups, True)

    repo, head = matrix_repo
    results = repo / "test-results-storage.json"
    sidecar = evidence.observations_path(str(results))
    assert evidence.emit_observations(
        state, sidecar, ("V10R3", "POWER10"), "V1_0", repo
    )
    now = datetime.now(UTC)
    results.write_text(
        json.dumps(
            {
                "run": {
                    "group": "storage",
                    "subtasks": runner.SUBTASK_GROUPS["storage"],
                    "partial": False,
                    "tree_clean": True,
                    "tested_commit": head,
                    "schema_version": "V1_0",
                    "finished": now.isoformat(),
                },
                "results": state.results,
            }
        )
    )
    accepted = matrix.generate_matrix(results, repo)["observations"]
    assert [(row["operation"], row["id"], row["result"]) for row in accepted] == [
        ("storage.list_volume_groups", "st3-hmc-list-volume-groups", "passed")
    ]
    assert not any("cli_observation" in row for row in state.results)


@pytest.mark.parametrize(
    "fault,method,puts",
    [
        ("local-owned-available", "arm_create", 0),
        ("late-detail-occupancy", "arm_delete", 1),
        ("late-list-occupancy", "arm_delete", 1),
        ("late-serial-claim", "arm_delete", 1),
        ("late-device-claim", "arm_delete", 1),
    ],
)
@pytest.mark.asyncio
async def test_terminal_recheck_uses_both_current_views(
    monkeypatch, fault, method, puts
):
    state, model, native = setup_case(monkeypatch)
    original = getattr(native, method)

    def late_change(*args):
        *bindings, check = args

        async def observe_changed_inventory():
            model.fault = fault
            await check()

        original(*bindings, observe_changed_inventory)

    monkeypatch.setattr(native, method, late_change)
    async with native:
        counts = await run_released_volume_group(state, native, lambda _: None)
    assert counts == {"PUT": puts, "POST": 0, "DELETE": 0}
    assert (model.created, model.consent) == (puts, 0)
    assert model.inside == bool(puts)
    assert model.fault == fault
    if fault == "local-owned-available":
        assert any(
            "already has a group owner" in str(row["data"]) for row in state.results
        )


@pytest.mark.parametrize(
    "fault,op",
    [
        ("product-peer-number", "create"),
        ("product-peer-number", "delete"),
        ("product-refusal-error", "reduce"),
    ],
)
@pytest.mark.asyncio
async def test_product_read_must_agree(monkeypatch, fault, op):
    from hmcpctl.operations.storage import resources, volume_groups

    state, model, native = setup_case(monkeypatch, fault)
    operations = resources if op == "create" else volume_groups
    entry = getattr(operations, f"{op}_volume_group")

    async def mark_product_read(*args, **kwargs):
        if op in {"create", "reduce"} or kwargs.get("acknowledge_data_loss"):
            model.phase = f"product-{op}"
        return await entry(*args, **kwargs)

    monkeypatch.setattr(operations, f"{op}_volume_group", mark_product_read)
    async with native:
        counts = await run_released_volume_group(state, native, lambda _: None)
    assert counts == {"PUT": int(op != "create"), "POST": 0, "DELETE": 0}, state.results
    assert state.results[-1]["status"] == "FAIL"
    if op == "reduce":
        assert any(
            row["tool"] == "ST42 refusal reduce" and row["status"] == "FAIL"
            for row in state.results
        )
    else:
        assert model.phase == "conflicting-product-peer-read"
        assert any("contradicts CLI" in str(row["data"]) for row in state.results)


@pytest.mark.parametrize(
    "fault", ["alias-conflict", "primary-conflict", "missing-released-path"]
)
@pytest.mark.asyncio
async def test_selected_disk_agrees_in_product_create_read(monkeypatch, fault):
    from hmcpctl.operations.storage import resources

    state, model, native = setup_case(monkeypatch, fault)
    create = resources.create_volume_group

    async def product_create(*args, **kwargs):
        model.phase = "product-create"
        return await create(*args, **kwargs)

    monkeypatch.setattr(resources, "create_volume_group", product_create)
    intents = []

    def checkpoint(event):
        intents.append(event.event)
        raise OSError("test stopped at an unexpected intent")

    async with native:
        counts = await run_released_volume_group(state, native, checkpoint)
    assert model.phase == "contradictory-selected-read"
    assert not intents
    assert counts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert all(method == "GET" for method, _ in model.requests)
    assert any("released local disk" in str(row["data"]) for row in state.results)


@pytest.mark.parametrize(
    "entered", [False, True], ids=["before-transport", "after-transport"]
)
@pytest.mark.asyncio
async def test_cancellation_at_consented_delete(monkeypatch, entered):
    original_transport = Inventory.transport

    def transport(model, request):
        response = original_transport(model, request)
        if (
            entered
            and request.method == "DELETE"
            and request.url.path.endswith(model.gid)
        ):
            raise asyncio.CancelledError()
        return response

    monkeypatch.setattr(Inventory, "transport", transport)
    state, model, native = setup_case(monkeypatch)
    events = []
    async with native:

        async def stop_before(request):
            if (
                not entered
                and request.method == "DELETE"
                and request.url.path.endswith(model.gid)
            ):
                raise asyncio.CancelledError()

        native._http.event_hooks["request"].append(stop_before)
        with pytest.raises(asyncio.CancelledError):
            await run_released_volume_group(state, native, events.append)
    trace = Counter(method for method, _ in model.requests)
    assert (trace["PUT"], trace["POST"], trace["DELETE"]) == (1, 0, int(entered))
    assert [event.event for event in events] == [
        "create-intent",
        "created",
        "delete-intent",
    ]
    assert events[1].group.uuid == model.gid
    assert state.results[-2]["native_storage_dispatches"] == {
        "PUT": 1,
        "POST": 0,
        "DELETE": 1 if entered else None,
    }


async def run_two_disk(monkeypatch, fault=None, checkpoint=None):
    state, model, native = setup_case(monkeypatch, fault, second=True)
    events = []

    def record(event):
        events.append(event)
        model.phase = event.event
        if checkpoint is not None:
            checkpoint(event)

    async with native:
        facts = await run_released_volume_group(state, native, record)
    return state, model, events, facts


def outcomes(state):
    return {row["tool"]: row["status"] for row in state.results}


@pytest.mark.asyncio
async def test_two_disk_extend_then_reduce_restores_both_disks(monkeypatch):
    state, model, events, facts = await run_two_disk(monkeypatch)
    assert facts == {"PUT": 1, "POST": 2, "DELETE": 1}, state.results
    assert model.posts == [sorted([PV, PV2]), [PV]]
    assert [event.event for event in events] == [
        "create-intent",
        "created",
        "extend-intent",
        "extended",
        "reduce-intent",
        "reduced",
        "delete-intent",
    ]
    extended = events[3].group
    assert extended.second == (PV2, (DEVICE2, VOLUME2))
    assert events[3].dispatches == {"PUT": 1, "POST": 1, "DELETE": 0}
    assert events[5].group.second is None
    assert events[0].baseline.second_ids == (DEVICE2, VOLUME2)
    result = outcomes(state)
    assert result["ST42 positive extend"] == "PASS"
    assert result["ST42 positive reduce"] == "PASS"
    assert result["ST42 independent inventory observation"] == "PASS"
    assert state.results[-1]["status"] == "PASS"
    assert not model.inside and not model.extended


@pytest.mark.asyncio
async def test_one_disk_run_keeps_positive_membership_skipped(monkeypatch):
    state, _, native = setup_case(monkeypatch)
    async with native:
        facts = await run_released_volume_group(state, native, lambda _: None)
    assert facts == {"PUT": 1, "POST": 0, "DELETE": 1}
    skipped = [row for row in state.results if row["tool"].startswith("ST42 positive")]
    assert [(row["tool"], row["status"]) for row in skipped] == [
        ("ST42 positive extend", "SKIP"),
        ("ST42 positive reduce", "SKIP"),
    ]


@pytest.mark.parametrize(
    "fault,message",
    [
        ("second-owned", "availability contradicts"),
        ("second-missing", "availability contradicts"),
        ("second-no-volume", "lacks its native volume identity"),
        ("second-pvid-mismatch", "CLI disk identity"),
        ("second-duplicate-pvid", "CLI disk identity"),
        ("second-alias-conflict", "alias and primary identity"),
        ("second-device-grouped", "unexpected native group owner"),
        ("second-shares-device", "share a native device identity"),
        ("second-peer-owned", "selected disk path is occupied"),
    ],
)
@pytest.mark.asyncio
async def test_second_disk_identity_refuses_before_any_write(
    monkeypatch, fault, message
):
    state, model, events, facts = await run_two_disk(monkeypatch, fault)
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert all(method == "GET" for method, _ in model.requests)
    assert events == []
    assert any(message in str(row["data"]) for row in state.results), state.results
    assert state.results[-1]["status"] == "FAIL"


@pytest.mark.parametrize(
    "fault,posts,failed,extended",
    [
        ("rejected-extend", 1, "extend", False),
        ("lost-extend", 1, "extend", True),
        ("extend-diverges", 1, "extend", False),
        ("rejected-reduce", 2, "reduce", True),
        ("lost-reduce", 2, "reduce", False),
        ("cli-member-lag", 1, "extend", True),
    ],
)
@pytest.mark.asyncio
async def test_failure_between_steps_keeps_the_group(
    monkeypatch, fault, posts, failed, extended
):
    state, model, events, facts = await run_two_disk(monkeypatch, fault)
    assert facts == {"PUT": 1, "POST": posts, "DELETE": 0}
    assert model.consent == 0 and model.inside
    assert model.extended is extended
    assert outcomes(state)[f"ST42 positive {failed}"] == "FAIL"
    assert "ST42 consented deletion" not in outcomes(state)
    assert state.results[-1]["status"] == "FAIL"
    assert events[-1].event in {f"{failed}-intent", "extended"}


@pytest.mark.parametrize("intent", ["extend-intent", "reduce-intent"])
@pytest.mark.asyncio
async def test_interrupted_membership_intent_reports_uncertain_post(
    monkeypatch, intent
):
    state, model, native = setup_case(monkeypatch, second=True)
    events = []

    def checkpoint(event):
        events.append(event.event)
        if event.event == intent:
            raise asyncio.CancelledError()

    async with native:
        with pytest.raises(asyncio.CancelledError):
            await run_released_volume_group(state, native, checkpoint)
    posted = int(intent == "reduce-intent")
    assert len(model.posts) == posted
    assert state.results[-2]["native_storage_dispatches"] == {
        "PUT": 1,
        "POST": None,
        "DELETE": 0,
    }
    assert events[-1] == intent


@pytest.mark.asyncio
async def test_membership_write_boundary(monkeypatch):
    from hmcpctl.errors import HMCError

    state, model, native = setup_case(monkeypatch, second=True)
    with pytest.raises(ValueError, match="pinned one-disk group"):
        native.arm_extend(lambda: None)
    with pytest.raises(ValueError, match="pinned extended group"):
        native.arm_reduce(lambda: None)
    body = ET.tostring(group_xml(GROUP, PV, model.gid, model.device, model.volume))
    resource = ET.tostring(DET.fromstring(body).find("{*}content")[0])
    with pytest.raises(HMCError, match="permitted members"):
        native._check_body("POST", resource, sorted([PV, PV2]))
    assert native._check_body("POST", resource, [PV]) is None
    with pytest.raises(HMCError, match="unexpected body"):
        native._check_body("DELETE", b"x", None)
    native.counts.update(PUT=1, POST=1)
    native.target = st42.Target(model.system, model.uuid, model.number)
    native.group = st42.Group(GROUP, model.gid, PV, ("d", "a"), (None, None))
    with pytest.raises(ValueError, match="pinned create receipt"):
        native.arm_delete(lambda: None)
    with pytest.raises(ValueError, match="repeats the first released disk"):
        ReleasedClient(
            state.hmc_config,
            native.release,
            st42.Second("hdisk7", PVID.upper()),
        )


def test_pinned_members_and_transition_target_verify_each_disk(monkeypatch):
    _, model, native = setup_case(monkeypatch, second=True)
    one = st42.Group(GROUP, model.gid, PV, (model.device, model.volume), (None, None))
    two = one.extended(native.second, (DEVICE2, VOLUME2))
    entry = parse_feed(
        ET.tostring(group_xml(GROUP, PV, model.gid, model.device, model.volume))
    )[0]
    drifted = group_xml(GROUP, PV, model.gid, model.device, model.volume)
    add_member(drifted, PV2, DEVICE2, "e" * 42)
    drifted = parse_feed(ET.tostring(drifted))[0]
    one.verify(entry)
    with pytest.raises(ValueError, match="differs from its verified receipt"):
        two.verify(drifted)

    async def served(self, vios_uuid, vg_uuid):
        return drifted

    monkeypatch.setattr(HMCClient, "_guarded_group", served)
    native.target = st42.Target(model.system, model.uuid, model.number)
    native.group, native.transition = one, two
    with pytest.raises(ValueError, match="differs from its verified receipt"):
        asyncio.run(native._guarded_group(model.uuid, model.gid))


def test_membership_permits_and_wire_checks_bind_counts_and_pins(monkeypatch):
    from hmcpctl.errors import HMCError

    _, model, native = setup_case(monkeypatch, second=True)
    native.target = st42.Target(model.system, model.uuid, model.number)
    one = st42.Group(GROUP, model.gid, PV, (model.device, model.volume), (None, None))
    two = one.extended(native.second, (DEVICE2, VOLUME2))
    native.group = one
    native.counts.update(PUT=1, POST=1)
    with pytest.raises(ValueError, match="pinned one-disk group"):
        native.arm_extend(lambda: None)
    with pytest.raises(ValueError, match="pinned extended group"):
        native.arm_reduce(lambda: None)
    native.group, native.counts["POST"] = two, 0
    with pytest.raises(ValueError, match="pinned extended group"):
        native.arm_reduce(lambda: None)
    native.group = one
    with pytest.raises(ValueError, match="pinned create receipt"):
        native.arm_delete(lambda: None)
    native.group = two
    with pytest.raises(ValueError, match="pinned one-disk group"):
        native.arm_extend(lambda: None)
    native.counts.update(PUT=1, POST=2)
    with pytest.raises(ValueError, match="pinned create receipt"):
        native.arm_delete(lambda: None)
    native.group, native.counts["PUT"] = one, 0
    with pytest.raises(ValueError, match="pinned create receipt"):
        native.arm_delete(lambda: None)
    native.counts.update(PUT=1, POST=0)
    native.second = None
    with pytest.raises(ValueError, match="released second disk"):
        native.arm_extend(lambda: None)
    native.second = st42.Second(PV2, PVID2)
    native.counts["POST"] = 2
    target, native.target = native.target, None
    with pytest.raises(ValueError, match="pinned create receipt"):
        native.arm_delete(lambda: None)
    native.target, native.counts["POST"] = target, 0

    route = native._group_route()
    body = group_xml(GROUP, PV, model.gid, model.device, model.volume)
    add_member(body, PV2, DEVICE2, VOLUME2)
    content = ET.tostring(body.find("{*}content")[0])
    request = httpx.Request("POST", "https://hmc.test" + route, content=content)
    native._dispatch = ("POST", route, 0, sorted([PV, PV2]))
    native.counts["POST"] = 1
    with pytest.raises(HMCError, match="outside the released route"):
        native._at_transport(request)
    native.counts["POST"] = 0
    native._dispatch = ("POST", route, 0, [PV])
    with pytest.raises(HMCError, match="permitted members"):
        native._at_transport(request)
    native._dispatch = ("POST", route, 0, sorted([PV, PV2]))
    native._at_transport(request)
    assert native.counts["POST"] == 1


@pytest.mark.parametrize("fault", [None, "case-route"])
@pytest.mark.asyncio
async def test_saved_receipt_keeps_the_form_of_earlier_versions(monkeypatch, fault):
    """The digest was computed by the code before #2549, for both spellings."""
    state, model, native = setup_case(monkeypatch, fault)
    events = []

    def checkpoint(event):
        events.append(event)
        model.phase = event.event

    async with native:
        await run_released_volume_group(state, native, checkpoint)
    saved = {"baseline": asdict(events[0].baseline), "group": asdict(events[1].group)}
    assert (
        custody.digest(saved)
        == "1b3c2dee39ec13d4ff5c16737a256a99d5bd922ed3d8c9abd5a373014e775a28"  # pragma: allowlist secret -- digest
    )


def test_cli_inventory_ignores_only_uuid_letter_case():
    uid = "abcdef01-2345-6789-abcd-0123456789ab"
    row = f"vios-a,1,vioserver,{uid.upper()}"
    assert st42._cli_vios(row) == {uid: ("vios-a", 1)}
    for other in (uid, uid[:-1], ""):
        with pytest.raises(ValueError, match="identity is ambiguous"):
            st42._cli_vios(f"{row}\nVIOS-A,2,vioserver,{other}")


def test_group_inventory_matches_the_pinned_group_in_any_letter_case(monkeypatch):
    _, model, native = setup_case(monkeypatch)
    model.inside = True
    ids = (model.device, model.volume)
    pinned = st42.Group(GROUP, model.gid.upper(), PV, ids, (None, None))
    assert pinned.uuid != model.gid

    def inventory(group, *rows):
        entries = parse_feed(atom_feed([model.group(root=True), *rows], "/x"))
        return st42._group_inventory(entries, native.release, ids, group)

    groups, _, selected, _ = inventory(pinned, model.group())
    assert groups[GROUP] == model.gid and selected.name == GROUP
    with pytest.raises(ValueError, match="single pinned native owner"):
        inventory(replace(pinned, uuid=model.peer), model.group())
    twin = group_xml("other", "hdisk7", model.gid.upper(), "e" * 46, "f" * 42)
    with pytest.raises(ValueError, match="group inventory is ambiguous"):
        inventory(pinned, model.group(), twin)


@pytest.mark.asyncio
async def test_guarded_reads_ignore_only_uuid_letter_case(monkeypatch):
    _, model, native = setup_case(monkeypatch)
    group = parse_feed(ET.tostring(model.group()))[0]

    async def served_group(self, vios_uuid, vg_uuid):
        return group

    async def served_peers(self, system_uuid):
        return [model.vios]

    monkeypatch.setattr(HMCClient, "_guarded_group", served_group)
    monkeypatch.setattr(HMCClient, "_guarded_peers", served_peers)
    ids = (model.device, model.volume)
    native.target = st42.Target(model.system, model.uuid, model.number)
    native.group = st42.Group(GROUP, model.gid, PV, ids, (None, None))
    vios, gid, system = model.uuid.upper(), model.gid.upper(), model.system.upper()
    assert (vios, gid, system) != (model.uuid, model.gid, model.system)
    assert await native._guarded_group(vios, gid) is group
    for scope in ((model.peer, gid), (vios, model.peer), (vios, gid[:-1])):
        with pytest.raises(HMCError, match="outside the released scope"):
            await native._guarded_group(*scope)
    assert await native._guarded_peers(system) == [model.vios]
    for other in (model.peer, system[:-1]):
        with pytest.raises(HMCError, match="scoped VIOS set differs"):
            await native._guarded_peers(other)


@pytest.mark.asyncio
async def test_released_route_ignores_only_uuid_letter_case(monkeypatch):
    _, model, native = setup_case(monkeypatch)
    native.target = st42.Target(model.system, model.uuid, model.number)
    native.group = st42.Group(GROUP, model.gid, PV, ("d", "a"), (None, None))
    route = native._group_route()
    native._dispatch = ("DELETE", route, 0, None)
    vios, gid = model.uuid.upper(), model.gid.upper()
    released = f"/rest/api/uom/VirtualIOServer/{vios}/VolumeGroup/{gid}"

    async def authorized():
        pass

    for refused in (
        released.replace(gid, model.peer),
        released.replace(vios, model.peer),
        released.replace("VolumeGroup", "volumegroup"),
        released + "?x=1",
        released + "/",
    ):
        with pytest.raises(HMCError, match="outside the released route"):
            native._at_transport(httpx.Request("DELETE", "https://hmc.test" + refused))
        native._permit = ("DELETE", route, authorized, "delete", None)
        with pytest.raises(HMCError, match="stopped at the released boundary"):
            await native._request("DELETE", refused)
    assert native.counts["DELETE"] == 0 and not native._consumed
    native._at_transport(httpx.Request("DELETE", "https://hmc.test" + released))
    assert native.counts["DELETE"] == 1
