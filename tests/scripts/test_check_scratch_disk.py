"""Two offline HMCs exercise the complete disk check with real facade calls."""

import asyncio
import importlib
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from conftest import LOGON_RESPONSE, captured_system_entry, mock_system_summaries
from defusedxml import ElementTree as ET
from lifecycle_fixtures import (
    GROUP,
    LPAR,
    MAPPING,
    OTHER,
    PARTITION,
    PROFILE,
    STAMP,
    SYSTEM,
    VIOS,
    entry,
    feed,
    group,
    vios,
)

from hmcpctl import config
from hmcpctl.ssh import transport
from hmcpctl.ssh.commands import HMC_NO_RESULTS

ROOT = Path(__file__).parents[2]
SHA = "ab" * 20
STEPS = ("create_disk", "map", "detach_mapping", "delete_disk")
PEER = ("keep", "existing")


class Lab:
    def __init__(self, site, script, capsys):
        self.name, digit = site
        self.script, self.capture = script, capsys
        self.host = self.name + ".test"
        self.ids = {u: digit + u[1:] for u in (SYSTEM, VIOS, GROUP, LPAR)}
        self.frame = "/rest/api/uom/ManagedSystem/" + self.ids[SYSTEM]
        self.guest = "/rest/api/uom/LogicalPartition/" + self.ids[LPAR]
        server = "/rest/api/uom/VirtualIOServer/" + self.ids[VIOS]
        self.maps = server + "?group=ViosSCSIMapping"
        self.groups = server + "/VolumeGroup"
        self.vg = self.groups + "/" + self.ids[GROUP]
        self.writes = []
        self.reads = set()
        self.fault = ""
        self.argv = [
            "--profile",
            self.name,
            "--hmc-host",
            self.host,
            "--system",
            self.name,
            "--system-uuid",
            self.ids[SYSTEM],
            "--vios",
            "vios",
            "--vios-uuid",
            self.ids[VIOS],
            "--lpar",
            "lpar",
            "--lpar-uuid",
            self.ids[LPAR],
            "--group",
            "group",
            "--group-uuid",
            self.ids[GROUP],
            "--disk",
            "work",
            "--capacity-mib",
            "2048",
            "--target",
            "vtscsi0",
            "--approve-write",
        ]

    def local(self, xml):
        for key, value in self.ids.items():
            xml = xml.replace(key, value)
        return xml.replace("hmc.test", self.host)

    @property
    def phase(self):
        return len(self.writes)

    def register(self, router):
        router.put("/rest/api/web/Logon").respond(200, text=LOGON_RESPONSE)
        router.delete("/rest/api/web/Logon").respond(204)
        mock_system_summaries(router, (self.ids[SYSTEM], self.name, "operating"))
        frame = captured_system_entry(self.ids[SYSTEM], self.name)
        router.get(self.frame).respond(200, text=feed(frame))
        guest = self.local(PARTITION).replace(
            "</PartitionName>",
            "</PartitionName><IsOperationInProgress>false</IsOperationInProgress>",
        )
        router.get(self.frame + "/LogicalPartition").respond(200, text=feed(guest))
        self.partition = guest
        router.get(self.guest).mock(side_effect=self.guest_detail)
        router.get(self.frame + "/VirtualIOServer").mock(side_effect=self.servers)
        router.get(self.guest + "/VirtualSCSIClientAdapter").mock(
            side_effect=self.client
        )
        router.get(self.groups).mock(side_effect=self.listing)
        router.get(self.vg).mock(side_effect=self.detail)
        router.get(self.maps).mock(side_effect=self.mappings)
        router.post(self.vg).mock(side_effect=self.write)
        router.post(self.maps).mock(side_effect=self.write)

    def guest_detail(self, request):
        guest = self.partition
        if self.fault == "power drift" and ("client", 1) in self.reads:
            guest = guest.replace("not activated", "running")
        return httpx.Response(200, text=guest, request=request)

    def servers(self, request):
        xml = self.server("")
        if self.fault == "vios drift" and ("client", 2) in self.reads:
            xml = xml.replace(">1</PartitionID>", ">11</PartitionID>")
        return httpx.Response(200, text=feed(xml), request=request)

    def server(self, mapping):
        return self.local(vios(mapping)).replace(
            "</PartitionName>",
            "</PartitionName><PartitionState>running</PartitionState>",
        )

    def client(self, request):
        self.reads.add(("client", self.phase))
        active = self.phase == 2 or (self.phase == 3 and self.fault == "client remains")
        adapter = entry(
            "VirtualSCSIClientAdapter",
            PROFILE,
            """
            <LocalPartitionID>2</LocalPartitionID><VirtualSlotNumber>7</VirtualSlotNumber>
            <RemoteSlotNumber>11</RemoteSlotNumber>
            <RemoteLogicalPartitionID>1</RemoteLogicalPartitionID>""",
        )
        return httpx.Response(
            200, text=feed(adapter if active else ""), request=request
        )

    def disks(self):
        if self.fault == "missing size":
            return self.local(group(PEER)).replace("<DiskCapacity>2</DiskCapacity>", "")
        if self.fault == "switched disk" and ("client", 3) in self.reads:
            return self.local(group(PEER, ("work", "replacement")))
        if self.phase in (0, 4) and self.fault != "collision":
            return self.local(group(PEER))
        return self.local(group(PEER, ("work", "device")))

    def listing(self, request):
        xml = self.disks()
        if (
            self.phase == 1
            and self.fault == "map backing"
            and ("client", 1) in self.reads
        ):
            xml = xml.replace("device", "replacement")
        self.reads.add(("groups", self.phase))
        return httpx.Response(200, text=feed(xml), request=request)

    def detail(self, request):
        xml = self.disks()
        if self.phase == 3 and self.fault == "replacement":
            xml = xml.replace("device", "replacement")
        if (
            self.phase == 4
            and self.fault == "lost peer"
            and ("detail", 4) not in self.reads
        ):
            xml = self.local(group())
        self.reads.add(("detail", self.phase))
        return httpx.Response(200, text=xml, headers={"ETag": "group"}, request=request)

    def mapped(self):
        xml = MAPPING.replace("disk-one", "device").replace(
            "<DiskName>", "<DiskCapacity>2</DiskCapacity><DiskName>"
        )
        if self.fault == "wrong guest":
            xml = xml.replace(LPAR, OTHER)
        if self.fault == "wrong backing":
            xml = xml.replace(">device<", ">replacement<")
        return self.server(xml)

    def mappings(self, request):
        active = self.phase == 2
        xml = self.mapped() if active else self.server("")
        if self.fault == "mapped collision":
            peer = (
                MAPPING.replace(LPAR, OTHER)
                .replace(GROUP, PROFILE)
                .replace("vtscsi0", "vtscsi1")
                .replace("RemoteLogicalPartitionID>2", "RemoteLogicalPartitionID>3")
            )
            xml = self.server(peer)
        tag = "mapping"
        if self.phase == 3 and self.fault == "still mapped":
            xml = (
                self.mapped().replace("vtscsi0", "vtscsi1")
                if ("maps", 3) not in self.reads
                else self.server("")
            )
        if self.phase == 3 and self.fault == "unreadable after interrupt":
            return httpx.Response(503)
        if (
            self.phase == 2
            and self.fault == "changed edit"
            and ("client", 2) in self.reads
        ):
            self.fault = ""
            tag = "changed"
        self.reads.add(("maps", self.phase))
        return httpx.Response(200, text=xml, headers={"ETag": tag}, request=request)

    def write(self, request):
        self.writes.append(request)
        if (self.fault, self.phase) in {("lost delete", 4), ("lost map", 2)}:
            raise httpx.ReadTimeout("private")
        if (self.fault, self.phase) in {("partial detach", 3), ("partial delete", 4)}:
            return httpx.Response(200, headers={"Link": '</more>; rel="next"'})
        if self.fault == "bad receipt" and self.phase == 3:
            return httpx.Response(200, text="<JobResponse>")
        if self.fault == "wrong receipt" and self.phase == 2:
            return httpx.Response(
                200, text=self.mapped().replace(">device<", ">replacement<")
            )
        if (
            self.fault in ("interrupt", "unreadable after interrupt")
            and self.phase == 3
        ):
            raise asyncio.CancelledError()
        if self.phase == 1:
            xml = self.disks()
            if self.fault == "size":
                xml = xml.replace(">2<", ">8<")
            return httpx.Response(200, text=xml)
        return httpx.Response(200)

    async def ssh(self, _config, command, *_args, **_kwargs):
        if command.endswith("-F description"):
            return "" if self.fault == "unowned" else STAMP
        fields = command.split(" -F ")[1].split()[0]
        if command.startswith("lssyscfg -r sys "):
            return f"{fields}\n{self.ids[SYSTEM]},{self.name},Operating"
        if command.startswith("lssyscfg -r lpar "):
            guest = OTHER if self.fault == "wrong target" else self.ids[LPAR]
            return (
                f"{fields}\n{guest},lpar,2,aixlinux,Not Activated\n"
                f"{self.ids[VIOS]},vios,1,vioserver,Running"
            )
        if not command.startswith("lshwres -r virtualio "):
            raise AssertionError(command)
        return self.slots(fields)

    def slots(self, fields):
        self.reads.add(("slots", self.phase))
        if self.fault == "guest by number":
            return fields + "\nvios,1,19,server,,2,9"
        if self.fault == "peer partition":
            number = 5 if self.phase == 3 else 3
            fields += f"\nother,{number},9,client,altvios,4,8\naltvios,4,8,server,,3,9"
            if self.phase != 2:
                return fields
        server = "vios,1,11,server,lpar,2,7"
        if self.phase == 2:
            return fields + "\n" + server + "\nlpar,2,7,client,vios,1,11"
        if self.phase == 3 and self.fault == "orphan":
            return fields + "\n" + server
        if self.phase == 3 and self.fault == "unreadable":
            return ""
        return HMC_NO_RESULTS

    def run(self, fault, count, *, code=1, cleanup="unresolved"):
        self.fault = fault
        with respx.mock(
            base_url=f"https://{self.host}", assert_all_called=False
        ) as router:
            self.register(router)
            actual = self.script.main(self.argv)
            if code == 2:
                assert not router.calls
            assert all(
                r.request.method in ("GET", "POST")
                or r.request.url.path == "/rest/api/web/Logon"
                for r in router.calls
            )
        changes = self.writes
        assert [str(r.url).removeprefix("https://" + self.host) for r in changes] == [
            self.vg,
            self.maps,
            self.maps,
            self.vg,
        ][:count]
        out, err = self.capture.readouterr()
        assert not err
        assert actual == code
        assert (
            self.host not in out and "private" not in out and self.ids[LPAR] not in out
        )
        assert len(out.splitlines()) == 4
        assert all(row.endswith("cleanup=" + cleanup) for row in out.splitlines()), out
        return out


@pytest.fixture(params=[("alpha", "7"), ("beta", "8")])
def lab(request, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    script = importlib.import_module("check_scratch_disk")
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    site = Lab(request.param, script, capsys)
    fields = {
        "host": site.host,
        "port": 443,
        "user": "tester",
        "agent_id": "agent",
        "verify_ssl": True,
    }
    fields["password"] = "synthetic"  # pragma: allowlist secret - synthetic test only
    monkeypatch.setattr(config, "resolve_config_path", lambda: Path("example.toml"))
    monkeypatch.setattr(
        config, "_read_config_document", lambda _p: {"profiles": {site.name: fields}}
    )
    monkeypatch.setattr(transport, "_run_hmc_command", site.ssh)

    def git(command, **_kwargs):
        state = "dirty" if site.fault == "dirty" else ""
        return SimpleNamespace(stdout=state if "status" in command else SHA)

    monkeypatch.setattr(script.subprocess, "run", git)
    return site


def test_round_trip(lab):
    out = lab.run("", 4, code=0, cleanup="restored")
    assert out.splitlines() == [
        f"scratch-disk storage.{name} commit={SHA} PASS cleanup=restored"
        for name in STEPS
    ]
    create, attach, detach, delete = (ET.fromstring(r.content) for r in lab.writes)
    assert sorted(n.text for n in create.findall(".//{*}DiskName")) == ["keep", "work"]
    assert {
        d.findtext("{*}DiskName"): d.findtext("{*}DiskCapacity")
        for d in create.findall(".//{*}VirtualDisk")
    } == {"keep": "2", "work": "2"}
    assert attach.findtext(".//{*}DiskName") == "work"
    assert attach.findtext(".//{*}TargetName") == "vtscsi0"
    link = attach.find(".//{*}AssociatedLogicalPartition").get("href")
    assert link.endswith(lab.frame + "/LogicalPartition/" + lab.ids[LPAR])
    assert detach.find(".//{*}VirtualSCSIMapping") is None
    assert [n.text for n in delete.findall(".//{*}UniqueDeviceID")] == ["existing"]
    assert {("slots", 4), ("client", 4), ("detail", 4), ("maps", 4)} <= lab.reads


@pytest.mark.parametrize("fault", ["override", "dirty", "host"])
def test_override(lab, monkeypatch, fault):
    if fault == "override":
        monkeypatch.setenv("HMC_HOST", "other.test")
    if fault == "host":
        lab.argv[lab.argv.index(lab.host)] = "other.test"
    lab.run(fault, 0, code=2, cleanup="not-needed")


@pytest.mark.parametrize(
    "fault",
    [
        "wrong target",
        "unowned",
        "collision",
        "mapped collision",
        "missing size",
        "guest by number",
    ],
)
def test_no_create(lab, fault):
    lab.run(fault, 0, cleanup="not-needed")


@pytest.mark.parametrize(
    ("fault", "count"),
    [
        ("vios drift", 2),
        ("power drift", 1),
        ("switched disk", 3),
        ("bad receipt", 3),
        ("partial detach", 3),
        ("wrong receipt", 2),
        ("size", 1),
        ("map backing", 1),
        ("wrong guest", 2),
        ("wrong backing", 2),
        ("changed edit", 2),
        ("replacement", 3),
        ("still mapped", 3),
        ("client remains", 3),
        ("orphan", 3),
        ("peer partition", 3),
        ("unreadable", 3),
        ("lost peer", 4),
    ],
)
def test_refuse_drift(lab, fault, count):
    cleanup = "unresolved-baseline" if fault == "lost peer" else "unresolved"
    lab.run(fault, count, cleanup=cleanup)


@pytest.mark.parametrize(
    ("fault", "count", "code"),
    [
        ("lost delete", 4, 1),
        ("partial delete", 4, 1),
        ("lost map", 2, 1),
        ("interrupt", 3, 130),
        ("unreadable after interrupt", 3, 130),
    ],
)
def test_inspect_once_without_replay(lab, fault, count, code):
    cleanup = "unresolved-baseline" if count == 4 else "unresolved"
    out = lab.run(fault, count, code=code, cleanup=cleanup)
    assert ("INTERRUPTED" if code == 130 else "FAIL") in out
    assert ("detail", count) in lab.reads
    if fault != "unreadable after interrupt":
        assert {("slots", count), ("maps", count)} <= lab.reads
