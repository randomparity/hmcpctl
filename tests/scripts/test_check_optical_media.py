"""Two offline HMCs exercise the complete optical check with real facade calls."""

import asyncio
import hashlib
import importlib
import os
from io import StringIO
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
    VG,
    VIOS,
    entry,
    feed,
    group,
    vios,
)

from hmcpctl import config
from hmcpctl.ssh import transport
from hmcpctl.ssh.commands import HMC_NO_RESULTS
from hmcpctl.xmlutil import WEB_NS

ROOT = Path(__file__).parents[2]
SHA = "ab" * 20
STEPS = ("list", "upload_iso", "mount", "list_mappings", "unmount", "delete")
SOURCE = "https://images.test/private.iso"
DATA = b"x" * 1048576
FILE = "/rest/api/web/File"
PUT = FILE + "/contents/" + OTHER
RELEASE = FILE + "/" + OTHER
MOUNT = (
    MAPPING.replace("VirtualDisk", "VirtualOpticalMedia")
    .replace("DiskName", "MediaName")
    .replace("work", "seed.iso")
    .replace("LogicalVolumeVirtualTargetDevice", "VirtualOpticalTargetDevice")
    .replace("vtscsi0", "vtopt0")
    .replace("UniqueDeviceID", "MediaUDID")
    .replace("</MediaUDID>", "</MediaUDID><Size>0.0009765625</Size>")
)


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
            "--repository",
            "library",
            "--media",
            "seed.iso",
            "--size",
            str(len(DATA)),
            "--sha256",
            hashlib.sha256(DATA).hexdigest(),
            "--target",
            "vtopt0",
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
            f"</PartitionName><IsOperationInProgress>false</IsOperationInProgress>"
            f"<Description>{STAMP}</Description><PartitionType>AIX/Linux</PartitionType>",
        )
        router.get(self.frame + "/LogicalPartition").respond(200, text=feed(guest))
        router.get(SOURCE).respond(
            200, content=b"y" * len(DATA) if self.fault == "source" else DATA
        )
        self.guest_xml = guest
        router.get(self.guest).mock(side_effect=self.guest_detail)
        router.get(self.frame + "/VirtualIOServer").mock(side_effect=self.servers)
        router.get(self.guest + "/VirtualSCSIClientAdapter").mock(
            side_effect=self.client
        )
        router.get(self.groups).mock(side_effect=self.listing)
        router.put(FILE).mock(side_effect=self.write)
        router.put(PUT).mock(side_effect=self.write)
        router.delete(RELEASE).mock(side_effect=self.write)
        router.get(self.vg).mock(side_effect=self.detail)
        router.get(self.maps).mock(side_effect=self.mappings)
        router.post(self.vg).mock(side_effect=self.write)
        router.post(self.maps).mock(side_effect=self.write)

    def guest_detail(self, request):
        xml = self.guest_xml
        if self.phase == 3 and self.fault == "rest owner":
            xml = xml.replace(STAMP, STAMP + " changed")
        if self.phase == 3 and self.fault == "power":
            xml = xml.replace("not activated", "running")
        return httpx.Response(200, text=xml, request=request)

    def servers(self, request):
        if ("client", self.phase) in self.reads:
            self.reads.add(("selected", self.phase))
        xml = self.feed_server()
        if self.fault in {"VIOS collision", "VIOS retained", "matching repository"}:
            extra = (self.fault, self.phase) in {
                ("VIOS collision", 0),
                ("VIOS retained", 6),
            }
            repo = self.repository(self.imported or extra)
            xml = xml.replace("</VirtualIOServer>", repo + "</VirtualIOServer>")
        if self.phase == 4 and self.fault == "VIOS":
            xml = xml.replace(">1</PartitionID>", ">8</PartitionID>")
        return httpx.Response(200, text=feed(xml), request=request)

    def feed_server(self):
        if self.fault in {
            "matching repository",
            "still attached",
            "final attachment",
            "feed backing",
        }:
            if (
                self.fault == "feed backing"
                and self.phase == 4
                and ("client", 4) in self.reads
            ):
                return self.server(MOUNT.replace("disk-one", "different"))
            retained = (self.fault, self.phase) in {
                ("still attached", 5),
                ("final attachment", 6),
            }
            return self.server(MOUNT if self.phase == 4 or retained else "")
        return self.server("").replace(
            "<VirtualSCSIMappings></VirtualSCSIMappings>", ""
        )

    def server(self, mapping):
        busy = "true" if self.phase == 5 and self.fault == "VIOS busy" else "false"
        return self.local(vios(mapping)).replace(
            "</PartitionName>",
            "</PartitionName><PartitionState>running</PartitionState>"
            f"<IsOperationInProgress>{busy}</IsOperationInProgress>",
        )

    def client(self, request):
        self.reads.add(("client", self.phase))
        active = self.phase == 4 or (self.phase == 5 and self.fault == "client remains")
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

    @property
    def imported(self):
        return self.phase in (2, 3, 4, 5)

    def repository(self, occupied):
        extra = ""
        if occupied:
            size = "1" if self.fault == "size" else "0.0009765625"
            extra = (
                "<VirtualOpticalMedia><MediaName>seed.iso</MediaName>"
                f"<MediaUDID>disk-one</MediaUDID><Size>{size}</Size></VirtualOpticalMedia>"
            )
        return (
            "<MediaRepositories><VirtualMediaRepository><RepositoryName>library</RepositoryName>"
            "<RepositorySize>15</RepositorySize>"
            "<OpticalMedia><VirtualOpticalMedia><MediaName>old.iso</MediaName>"
            "<MediaUDID>keep</MediaUDID><Size>1</Size><MountType>ro</MountType>"
            "</VirtualOpticalMedia>"
            f"{extra}</OpticalMedia></VirtualMediaRepository></MediaRepositories>"
        )

    def library(self):
        free = 10 if self.imported else 11
        group = (
            f"<GroupCapacity>30</GroupCapacity><FreeSpace>{free}</FreeSpace>"
            "<GroupSerialID>base</GroupSerialID>"
            "<PhysicalVolumes><PhysicalVolume><VolumeName>hdisk0</VolumeName>"
            "<UniqueDeviceID>physical</UniqueDeviceID></PhysicalVolume></PhysicalVolumes>"
        )
        repo = self.repository(self.imported or self.fault == "collision")
        xml = self.volume(group + repo)
        if self.fault == "no mode":
            return xml.replace("<MountType>ro</MountType>", "")
        if self.fault == "no size":
            return xml.replace(">15<", ">unknown<")
        if self.fault == "replacement" and ("selected", 5) in self.reads:
            return xml.replace("disk-one", "another")
        if self.fault == "reselected" and ("authorized", 3) in self.reads:
            return xml.replace("disk-one", "another")
        return xml

    def volume(self, repo):
        volume = group(("existing", "saved"))
        if self.fault == "disk visibility":
            volume = group().replace(">group<", ">rootvg<")
            if self.phase == 6:
                volume = volume.replace("<VirtualDisks></VirtualDisks>", "")
        xml = self.local(volume.replace("</VolumeGroup>", repo + "</VolumeGroup>"))
        if self.fault == "disk" and ("selected", 5) in self.reads:
            return xml.replace(">saved<", ">changed<")
        if self.fault == "physical" and self.phase == 6:
            return xml.replace(">physical<", ">other<")
        if self.fault == "capacity" and self.phase == 6:
            return xml.replace(">15<", ">16<")
        if self.fault == "peer mode" and self.phase == 6:
            return xml.replace(">ro<", ">rw<")
        return xml

    def listing(self, request):
        xml = self.library()
        if self.fault == "serial" and ("selected", 5) in self.reads:
            xml = xml.replace(">base<", ">changed<")
        if self.fault == "missing peer" and self.phase == 6:
            xml = xml.replace("keep", "gone")
        return httpx.Response(200, text=feed(xml), request=request)

    def detail(self, request):
        xml = self.library()
        if self.fault == "library" and self.phase == 2:
            xml = xml.replace(">library<", ">wrong<")
        self.reads.add(("detail", self.phase))
        tag = "imported" if self.phase in (2, 3, 4, 5) else "group"
        headers = {} if self.fault == "no version" else {"ETag": tag}
        return httpx.Response(200, text=xml, headers=headers, request=request)

    def mappings(self, request):
        row = MOUNT if self.phase == 4 else ""
        if self.fault == "other client":
            row = row.replace(LPAR, OTHER)
        if self.fault == "group link":
            row = row.replace(VG, VG.replace(GROUP, PROFILE))
        if self.fault == "wrong backing":
            row = row.replace("disk-one", "different")
        if self.fault == "stale name":
            row = (
                MAPPING.replace(LPAR, OTHER)
                .replace("work", "seed.iso")
                .replace("RemoteLogicalPartitionID>2", "RemoteLogicalPartitionID>8")
            )
        if self.fault == "changed mapping" and ("authorized", 4) in self.reads:
            row = row.replace("vtopt0", "vtopt9")
        self.reads.add(("maps", self.phase))
        return httpx.Response(
            200, text=self.server(row), headers=self.versions(), request=request
        )

    def versions(self):
        headers = [("ETag", "mounted" if self.phase == 4 else "mapping")]
        if self.fault == "new version" and ("authorized", 4) in self.reads:
            headers = [("ETag", "changed")]
        if (
            self.fault == "list version"
            and ("client", 4) in self.reads
            and ("authorized", 4) not in self.reads
        ):
            headers = [("ETag", "intermediate")]
        if self.fault == "versions":
            headers.append(("ETag", "another"))
        return headers

    def handle(self):
        server = PROFILE if self.fault == "file target" else self.ids[VIOS]
        atom_id = PROFILE if self.fault == "handle" else OTHER
        return (
            f'<entry xmlns="http://www.w3.org/2005/Atom"><id>{OTHER}</id><content>'
            f'<File xmlns="{WEB_NS}">'
            f"<Metadata><Atom><AtomID>{atom_id}</AtomID></Atom></Metadata>"
            f"<FileUUID>{OTHER}</FileUUID><Filename>seed.iso</Filename>"
            f"<ExpectedFileSizeInBytes>{len(DATA)}</ExpectedFileSizeInBytes>"
            f"<TargetVirtualIOServerUUID>{server}</TargetVirtualIOServerUUID>"
            "<FileEnumType>BROKERED_MEDIA_ISO</FileEnumType></File></content></entry>"
        )

    def write(self, request):
        self.writes.append(request)
        if (self.fault, self.phase) in {
            ("lost upload", 2),
            ("lost release", 3),
            ("lost delete", 6),
        }:
            raise httpx.ReadTimeout("private")
        if self.fault == "interrupt" and self.phase == 5:
            raise asyncio.CancelledError()
        if (self.fault, self.phase) in {("partial unmount", 5), ("partial delete", 6)}:
            return httpx.Response(200, headers={"Link": '</more>; rel="next"'})
        if self.fault == "wrong receipt" and self.phase == 6:
            return httpx.Response(
                200, text=self.library().replace(">group<", ">wrong<")
            )
        if self.phase >= 4:
            return self.storage_reply(request)
        return self.file_reply()

    def file_reply(self):
        if self.phase == 1:
            uid = PROFILE if self.fault == "location" else OTHER
            return httpx.Response(
                201, text=self.handle(), headers={"Location": FILE + "/" + uid}
            )
        if self.phase == 2 and self.fault == "contents location":
            return httpx.Response(204, headers={"Location": FILE + "/" + PROFILE})
        if self.phase == 3 and self.fault == "release reference":
            return httpx.Response(
                204, headers={"Content-Location": FILE + "/" + PROFILE}
            )
        return httpx.Response(204)

    def storage_reply(self, request):
        if self.phase == 4:
            return httpx.Response(200)
        target = str(request.url)
        headers = {"Location": target, "Content-Location": target}
        if self.phase == 5 and self.fault == "other VIOS":
            headers["Location"] = target.replace(self.ids[VIOS], PROFILE)
        if self.phase == 6 and self.fault == "other group":
            headers["Content-Location"] = target.replace(self.ids[GROUP], PROFILE)
        return httpx.Response(201, headers=headers)

    async def ssh(self, _config, command, *_args, **_kwargs):
        if command.endswith("-F description"):
            if ("client", self.phase) in self.reads:
                self.reads.add(("authorized", self.phase))
            if self.fault == "owner drift" and self.phase == 4:
                return STAMP + " changed"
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
            number = 5 if self.phase == 5 else 3
            fields += f"\nother,{number},9,client,altvios,4,8\naltvios,4,8,server,,3,9"
            if self.phase != 4:
                return fields
        server = "vios,1,11,server,lpar,2,7"
        if self.phase == 4:
            return fields + "\n" + server + "\nlpar,2,7,client,vios,1,11"
        if self.phase == 5 and self.fault == "orphan":
            return fields + "\n" + server
        if self.phase == 5 and self.fault == "unreadable":
            return ""
        return HMC_NO_RESULTS

    def run(self, fault, count, *, code=1, cleanup="unresolved"):
        self.fault = fault
        if fault == "disk visibility":
            self.argv[self.argv.index("group")] = "rootvg"
        with respx.mock(
            base_url=f"https://{self.host}", assert_all_called=False
        ) as router:
            self.register(router)
            actual = self.script.main(self.argv)
            if code == 2:
                assert not router.calls
        assert [
            (r.method, str(r.url).removeprefix("https://" + self.host))
            for r in self.writes
        ] == [
            ("PUT", FILE),
            ("PUT", PUT),
            ("DELETE", RELEASE),
            ("POST", self.maps),
            ("POST", self.maps),
            ("POST", self.vg),
        ][:count]
        out, err = self.capture.readouterr()
        assert not err
        assert actual == code, out
        assert (
            self.host not in out and "private" not in out and self.ids[LPAR] not in out
        )
        assert len(out.splitlines()) == 6
        assert all(row.endswith("cleanup=" + cleanup) for row in out.splitlines()), out
        return out


@pytest.fixture(params=[("alpha", "7"), ("beta", "8")])
def lab(request, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    script = importlib.import_module("check_optical_media")
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    site = Lab(request.param, script, capsys)
    fields = {
        "host": site.host,
        "port": 443,
        "iso_url_allowlist": "images.test",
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
    monkeypatch.setattr(script.sys, "stdin", StringIO(SOURCE + "\n"))
    return site


@pytest.mark.parametrize("fault", ["", "matching repository"])
def test_round_trip(lab, fault):
    out = lab.run(fault, 6, code=0, cleanup="restored")
    assert out.splitlines() == [
        f"optical-media media.{name} commit={SHA} PASS cleanup=restored"
        for name in STEPS
    ]
    file, contents, _, mount, unmount, delete = lab.writes
    document = ET.fromstring(file.content)
    assert document.findtext("{*}TargetVirtualIOServerUUID") == lab.ids[VIOS]
    assert document.findtext("{*}Filename") == "seed.iso"
    assert contents.content == DATA
    attached = ET.fromstring(mount.content)
    assert attached.findtext(".//{*}MediaName") == "seed.iso"
    assert attached.findtext(".//{*}TargetName") == "vtopt0"
    link = attached.find(".//{*}AssociatedLogicalPartition").get("href")
    assert link.endswith(lab.frame + "/LogicalPartition/" + lab.ids[LPAR])
    assert ET.fromstring(unmount.content).find(".//{*}VirtualSCSIMapping") is None
    final = ET.fromstring(delete.content)
    assert [n.text for n in final.findall(".//{*}MediaUDID")] == ["keep"]
    assert final.findtext(".//{*}DiskName") == "existing"
    assert {("slots", 6), ("detail", 6), ("maps", 6), ("client", 6)} <= lab.reads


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
        "source",
        "wrong target",
        "unowned",
        "collision",
        "VIOS collision",
        "guest by number",
        "stale name",
        "no version",
        "versions",
        "no mode",
        "no size",
    ],
)
def test_no_upload(lab, fault):
    lab.run(fault, 0, cleanup="not-needed")


@pytest.mark.parametrize(
    ("fault", "count"),
    [
        ("file target", 1),
        ("handle", 1),
        ("location", 1),
        ("contents location", 2),
        ("release reference", 3),
        ("size", 2),
        ("library", 2),
        ("reselected", 3),
        ("rest owner", 3),
        ("power", 3),
        ("VIOS", 4),
        ("owner drift", 4),
        ("other client", 4),
        ("wrong backing", 4),
        ("group link", 4),
        ("changed mapping", 4),
        ("partial unmount", 5),
        ("other VIOS", 5),
        ("replacement", 5),
        ("serial", 5),
        ("client remains", 5),
        ("orphan", 5),
        ("peer partition", 5),
        ("unreadable", 5),
        ("missing peer", 6),
        ("VIOS retained", 6),
        ("feed backing", 4),
        ("still attached", 5),
        ("final attachment", 6),
        ("peer mode", 6),
        ("disk", 5),
        ("disk visibility", 6),
        ("new version", 4),
        ("list version", 4),
        ("VIOS busy", 5),
        ("physical", 6),
        ("capacity", 6),
    ],
)
def test_stop_on_drift(lab, fault, count):
    out = lab.run(
        fault, count, cleanup="unresolved-baseline" if count == 1 else "unresolved"
    )
    operation = {
        "changed mapping": "unmount",
        "list version": "list_mappings",
        "replacement": "delete",
        "reselected": "mount",
        "serial": "delete",
        "VIOS retained": "delete",
        "feed backing": "list_mappings",
        "still attached": "unmount",
        "final attachment": "delete",
    }.get(fault)
    if operation:
        assert f"media.{operation} commit={SHA} FAIL" in out


@pytest.mark.parametrize(
    ("fault", "count"),
    [
        ("lost upload", 2),
        ("lost release", 3),
        ("interrupt", 5),
        ("lost delete", 6),
        ("partial delete", 6),
        ("other group", 6),
        ("wrong receipt", 6),
    ],
)
def test_uncertain(lab, fault, count):
    code = 130 if fault == "interrupt" else 1
    out = lab.run(
        fault,
        count,
        code=code,
        cleanup="unresolved-baseline" if count == 6 else "unresolved",
    )
    assert ("INTERRUPTED" if code == 130 else "FAIL") in out
    assert {
        ("slots", count),
        ("detail", count),
        ("client", count),
        ("maps", count),
    } <= lab.reads
