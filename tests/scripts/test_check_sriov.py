"""Exercise one real SR-IOV round trip at HTTP and SSH boundaries."""

import asyncio
import datetime
import importlib
import json
import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from conftest import LOGON_RESPONSE, captured_system_entry
from lifecycle_fixtures import JOB, JOB_URL, OTHER, PROFILE, STAMP, entry, feed
from resource_uuid_cases import MIXED

from hmcpctl import config
from hmcpctl.ssh import transport
from hmcpctl.ssh.commands import HMC_NO_RESULTS

SHA = "cd" * 20
ROOT = Path(__file__).parents[2]
FIXTURES = ROOT / "tests/fixtures"
CAPTURE = json.loads((FIXTURES / "pcie/power9-v10r3m1060-live-sriov.json").read_text())
PROBES = {p["name"]: p["stdout"] for p in CAPTURE["probes"]}
PHYSICAL = json.loads(
    (FIXTURES / "sriov/sriov-physport-granularity-v10r3.json").read_text()
)
WRITES = ["create", "stamp", "assign", "save", "unassign", "delete"]


class Day(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 1, 1)


def resources(cpu, ram):
    return f"""<{cpu}><HasDedicatedProcessors>true</HasDedicatedProcessors>
<SharingMode>keep idle procs</SharingMode><DedicatedProcessorConfiguration>
<MinimumProcessors>2</MinimumProcessors><DesiredProcessors>2</DesiredProcessors>
<MaximumProcessors>2</MaximumProcessors></DedicatedProcessorConfiguration></{cpu}>
<{ram}><MinimumMemory>131072</MinimumMemory><DesiredMemory>131072</DesiredMemory>
<MaximumMemory>131072</MaximumMemory></{ram}>"""


def job(guest):
    echo = f"""<TimeStarted>100</TimeStarted><TimeCompleted>101</TimeCompleted>
<RequestURL href="LogicalPartition/{guest}/do/SaveCurrentConfig"/>
<TargetUuid>{guest}</TargetUuid>
<JobRequestInstance><RequestedOperation><OperationName>SaveCurrentConfig</OperationName>
<GroupName>LogicalPartition</GroupName></RequestedOperation><JobParameters><JobParameter>
<ParameterName>PartitionProfileName</ParameterName><ParameterValue>saved</ParameterValue>
</JobParameter></JobParameters></JobRequestInstance>"""
    values = (("returnCode", "0"), ("result", ""), ("detailedStatus", ""))
    results = "".join(
        f"<JobParameter><ParameterName>{k}</ParameterName>"
        f"<ParameterValue>{v}</ParameterValue></JobParameter>"
        for k, v in values
    )
    body = JOB.replace("RUNNING", "COMPLETED_OK")
    return feed(
        body.replace(
            "</JobResponse>", f"{echo}<Results>{results}</Results></JobResponse>"
        )
    )


class Lab:
    def __init__(self, name, index, check, capsys):
        self.check, self.capsys = check, capsys
        self.name, self.frame, self.host = name, name + "-sys", name + ".test"
        self.system = f"{index}1111111-1111-4111-8111-111111111111"
        self.guest = MIXED if index == "1" else "22222222-2222-4222-8222-222222222222"
        self.authorizations = 0
        self.logical, self.capacity = "2700400" + index, str(int(index) + 1)
        self.lpar = name + "-guest"
        self.stamp = STAMP
        self.record = f"0:1:0:{self.logical}:0:0:0:all::all:0:0:{self.capacity}.0:100.0:none:0::::"
        self.frame_path = f"/rest/api/uom/ManagedSystem/{self.system}"
        self.path = f"/rest/api/uom/LogicalPartition/{self.guest}"
        self.writes = []
        self.reads = []
        self.mismatches = []
        self.fault = ""
        self.argv = [
            "--profile",
            name,
            "--hmc-host",
            self.host,
            "--system",
            self.frame,
            "--system-uuid",
            self.system,
            "--lpar",
            self.lpar,
            "--default",
            "default",
            "--fresh",
            "saved",
            "--caller",
            "tenant",
            "--cpus",
            "2",
            "--memory-mib",
            "131072",
            "--adapter",
            "1",
            "--physical",
            "0",
            "--logical",
            self.logical,
            "--capacity",
            self.capacity,
            "--approve-write",
        ]

    @property
    def present(self):
        return "create" in self.writes and "delete" not in self.writes

    @property
    def assigned(self):
        if self.fault == "lost effective" and "unassign" in self.writes:
            return False
        residue = self.fault == "residue" and ("port", 6) in self.reads
        return "assign" in self.writes and (self.present or residue)

    @property
    def saved(self):
        if "unassign" in self.writes and self.fault != "still saved":
            return "none"
        return {
            "empty": "none",
            "multi": self.record + "," + self.record,
            "wrong saved capacity": self.record.replace(
                f":{self.capacity}.0:", ":9.0:"
            ),
        }.get(self.fault, self.record)

    def http(self, router):
        router.put("/rest/api/web/Logon").respond(200, text=LOGON_RESPONSE)
        router.delete("/rest/api/web/Logon").respond(204)
        router.get("/rest/api/uom/ManagedSystem/quick/All").mock(
            side_effect=self.summary
        )
        router.get(self.frame_path).mock(side_effect=self.system_detail)
        version = (
            "<VersionInfo><Version>10</Version><Release>3</Release>"
            "<ServicePackName>1060</ServicePackName></VersionInfo>"
        )
        router.get("/rest/api/uom/ManagementConsole").respond(
            200, text=feed(entry("ManagementConsole", OTHER, version))
        )
        listing = self.frame_path + "/LogicalPartition"
        router.put(listing).mock(side_effect=self.create)
        router.get(listing).mock(side_effect=self.partitions)
        router.get(JOB_URL).respond(200, text=job(self.guest))
        for path in {self.path, self.path.replace(self.guest, self.guest.upper())}:
            router.get(path).mock(side_effect=self.partition)
            router.get(path + "/quick/PartitionState").respond(
                200, json="not activated"
            )
            router.delete(path).mock(side_effect=self.delete)
            router.put(path + "/do/SaveCurrentConfig").mock(side_effect=self.save)
            for kind in ("ClientNetworkAdapter", "VirtualSCSIClientAdapter"):
                router.get(path + "/" + kind).respond(200, text=feed())
            profiles = path + "/LogicalPartitionProfile"
            router.get(profiles).mock(side_effect=self.profiles)
            router.get(profiles + "/" + PROFILE).respond(200, text=self.profile(False))
            router.get(profiles + "/" + OTHER).respond(200, text=self.profile(True))

    def system_detail(self, request):
        wrong = self.fault == "memory" and ("profiles", 0) in self.reads
        frame = captured_system_entry(OTHER if wrong else self.system, self.frame)
        return httpx.Response(200, text=feed(frame), request=request)

    def summary(self, request):
        changed = self.fault == "renamed frame" and self.present
        row = {
            "UUID": self.system,
            "SystemName": "elsewhere" if changed else self.frame,
            "State": "operating",
            "StateDetail": "",
        }
        return httpx.Response(200, json=[row], request=request)

    def document(self):
        description = (
            f"<Description>{self.stamp}</Description>" if "stamp" in self.writes else ""
        )
        body = f"""
<PartitionName>{self.lpar}</PartitionName><PartitionID>7</PartitionID>
<PartitionState>not activated</PartitionState><PartitionUUID>{self.guest}</PartitionUUID>
<PartitionType>AIX/Linux</PartitionType><IsOperationInProgress>false</IsOperationInProgress>
{description}<DefaultProfileName>default</DefaultProfileName>
<AssociatedManagedSystem rel="related" href="https://{self.host}:443{self.frame_path}"/>
{resources("PartitionProcessorConfiguration", "PartitionMemoryConfiguration")}"""
        if self.fault == "renamed guest" and "unassign" in self.writes:
            body = body.replace(self.lpar, "foreign")
        return entry("LogicalPartition", self.guest, body)

    def profile(self, fresh):
        name, uid, number = ("saved", OTHER, 18) if fresh else ("default", PROFILE, 17)
        return entry(
            "LogicalPartitionProfile",
            uid,
            f"""
<AssociatedPartition href="https://{self.host}:443{self.path}"/>
<ProfileName>{name}</ProfileName><ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>
<SettingID>{number}</SettingID>{resources("ProcessorAttributes", "ProfileMemory")}
<IOConfigurationInstance><ProfileVirtualIOAdapters/></IOConfigurationInstance>""",
        )

    def profiles(self, request):
        missing = (
            self.fault == "before save"
            and self.authorizations >= 2
            or self.fault == "during verify"
            and "save" in self.writes
        )
        documents = [] if missing else [self.profile(False)]
        if "save" in self.writes:
            documents.append(self.profile(True))
        if self.fault == "replaced" and "unassign" in self.writes:
            documents.pop()
        return httpx.Response(200, text=feed(*documents), request=request)

    def partitions(self, request):
        body = (
            self.document().replace(self.guest, self.guest.upper())
            if self.present
            else ""
        )
        return httpx.Response(200, text=feed(body), request=request)

    def partition(self, request):
        if not self.present:
            self.reads.append("absence")
            return httpx.Response(404, request=request)
        body = self.document()
        if self.fault == "pending" and "unassign" in self.writes:
            body = body.replace(">false<", ">true<")
        return httpx.Response(200, text=body, request=request)

    def create(self, request):
        self.writes.append("create")
        assert self.lpar.encode() in request.content
        if self.fault == "refused":
            return httpx.Response(406, headers={"Content-Length": "999999999"})
        if self.fault == "unmarshal":
            return httpx.Response(400, text="REST0001")
        if self.fault == "reused":
            return httpx.Response(201, text=self.document().replace(self.guest, OTHER))
        return httpx.Response(201, text=self.document())

    def save(self, request):
        self.writes.append("save")
        assert b"saved" in request.content
        if self.fault == "failed save":
            raise httpx.ReadTimeout("private")
        return httpx.Response(202, text=feed(JOB))

    def delete(self, request):
        self.writes.append("delete")
        if self.fault == "lost delete":
            raise httpx.ReadTimeout("private", request=request)
        return httpx.Response(204)

    def ports(self, command):
        if "rsubtype adapter" in command:
            return (
                PROBES["adapter"].replace("sriov,1", "sriov,0")
                if self.fault == "adapter"
                else PROBES["adapter"]
            )
        if "rsubtype physport" in command:
            level = command.split("--level ")[1].split()[0]
            if level == "eth":
                return HMC_NO_RESULTS
            value = PHYSICAL["selection_cases"][0][level]["stdout"]
            return value.replace(",1.0", ",7.0") if self.fault == "capacity" else value
        if "--level eth" in command:
            return self.effective()
        return self.free()

    def free(self):
        contradiction = self.fault == "free owner" and ("port", 2) in self.reads
        assigned = self.assigned
        self.reads.append(("port", len(self.writes)))
        if self.fault == "unreadable" and "delete" in self.writes:
            return "private"
        if assigned or self.fault in {"occupied", "missing"}:
            return HMC_NO_RESULTS
        return (
            f"adapter_id=1,logical_port_id={self.logical},logical_port_type=unconfigured,"
            "location_code=<REDACTED-LOC>-T1-S2"
            + (",lpar_state=Running" if contradiction else "")
        )

    def effective(self):
        header = PROBES["effective-logical-ports-before"].splitlines()[0]
        other = "other,1"
        if self.fault == "sibling" and self.assigned:
            other = f"{self.lpar},7"
        moved = self.fault == "moved sibling" and ("port", 6) in self.reads
        drift = self.fault == "ceiling" and "assign" in self.writes
        later = self.fault == "disagree" and ("port", 3) in self.reads
        maximum = 10 if drift or later else 100
        rows = [
            header,
            f"1,{other},Not Activated,{2 if moved else 1},27004009,eth,1,1,5,{maximum}",
        ]
        if self.assigned or self.fault == "occupied":
            owner = (
                "other,1" if self.fault in {"owner", "occupied"} else f"{self.lpar},7"
            )
            state = "Running" if self.fault == "running owner" else "Not Activated"
            rows.append(
                f"0,{owner},{state},1,{self.logical},eth,0,1,{self.capacity},100"
            )
        return "\n".join(rows)

    def profile_rows(self, command):
        if "--header" not in command:
            if "profile_names=default" in command:
                return "default,none"
            if self.fault == "late capacity":
                return "saved," + self.record.replace(f":{self.capacity}.0:", ":9.0:")
            if self.fault == "no-op" or "unassign" in self.writes:
                return "saved,none"
            return "saved," + self.saved
        return self.inventory()

    def inventory(self):
        self.reads.append(("profiles", len(self.writes)))
        if self.fault == "interrupt" and "unassign" in self.writes:
            raise OSError("private")
        base = "other,1,base,none"
        if self.fault == "unrelated" and self.present:
            base = "other,1,changed,none"
        if not self.present:
            return base
        default = self.record if self.fault == "default" else "none"
        body = f"{base}\n{self.lpar},7,default,{default}"
        if "save" in self.writes:
            body += f'\n{self.lpar},7,saved,"{self.saved}"'
        return body

    def native(self, command, fields):
        if fields == "uuid,name,state":
            return f"{OTHER if self.fault == 'parent' else self.system},{self.frame},Operating"
        if fields == "uuid,name,lpar_id,lpar_env":
            name = self.lpar if self.fault == "existing" else "other"
            base = f"{OTHER},{name},1,vioserver"
            return base + (
                f"\n{self.guest},{self.lpar},7,aixlinux" if self.present else ""
            )
        return self.guest_rows(command, fields)

    def guest_rows(self, command, fields):
        if fields.endswith(",description"):
            state = "Running" if self.fault == "active" else "Not Activated"
            stamp = "other" if self.fault == "stamp" else self.stamp
            return f"{self.guest},{self.lpar},7,aixlinux,{state},default,{stamp}"
        if fields == "name,lpar_id,state,rmc_state":
            if self.fault == "last state" and "assign" not in self.writes:
                return f"{self.lpar},7,Running,active"
            return f"{self.lpar},7,Not Activated,inactive"
        if fields == "description":
            if self.assigned:
                self.authorizations += 1
            if self.fault == "late owner" and "unassign" in self.writes:
                return self.stamp.replace("tenant", "someone")
            return self.stamp
        if "sriov_eth_logical_ports" in fields:
            return self.profile_rows(command)
        raise AssertionError(command)

    def write(self, command):
        if command.startswith("mksyscfg "):
            self.writes.append("fallback")
            raise AssertionError(command)
        if command.startswith("chhwres "):
            self.writes.append("assign")
            record = (
                f"adapter_id=1,phys_port_id=0,logical_port_id={self.logical},"
                f"logical_port_type=eth,capacity={self.capacity}"
            )
            assert (
                shlex.split(command)
                == (
                    f"chhwres -r sriov --rsubtype logport -m {self.frame} "
                    f"-o a -p {self.lpar} -a {record}"
                ).split()
            )
            if self.fault == "lost assign":
                raise OSError("private")
        elif command.startswith("chsyscfg -r prof"):
            self.writes.append("unassign")
            assert (
                shlex.split(command)
                == (
                    f"chsyscfg -r prof -m {self.frame} "
                    f"-i name=saved,lpar_name={self.lpar},sriov_eth_logical_ports=none"
                ).split()
            )
            if self.fault == "interrupt":
                raise asyncio.CancelledError("private")
            if self.fault == "lost removal":
                raise OSError("private")
        else:
            self.writes.append("stamp")
            assert shlex.split(command) == [
                "chsyscfg",
                "-r",
                "lpar",
                "-m",
                self.frame,
                "-i",
                f"name={self.lpar},description={self.stamp}",
            ]
        return ""

    async def ssh(self, cfg, command, *_args, **_kwargs):
        try:
            assert cfg.host == self.host
            return self.dispatch(command)
        except (AssertionError, KeyError) as error:
            self.mismatches.append(error)
            raise

    def dispatch(self, command):
        if command == "lshmc -V":
            return PROBES["hmc-version"]
        if command.endswith("-F type_model"):
            return PROBES["system-model"]
        if command.startswith("lshwres "):
            return self.ports(command)
        if not command.startswith("lssyscfg "):
            return self.write(command)
        fields = command.split(" -F ")[1].split()[0]
        body = self.native(command, fields)
        return f"{fields}\n{body}" if "--header" in command else body

    def run(self, fault, count, *, code=1, cleanup="unresolved"):
        self.fault = fault
        with respx.mock(
            base_url=f"https://{self.host}", assert_all_called=False
        ) as router:
            self.http(router)
            actual = self.check.main(self.argv)
            if code == 2:
                assert not router.calls
        out, err = self.capsys.readouterr()
        assert not err
        assert not self.mismatches
        assert self.writes == WRITES[:count]
        assert actual == code
        assert len(out.splitlines()) == 4
        assert all(line.endswith(f"cleanup={cleanup}") for line in out.splitlines())
        assert self.host not in out and self.guest not in out and "private" not in out
        return out


@pytest.fixture(params=[("alpha", "1"), ("beta", "2")])
def lab(request, monkeypatch, capsys):
    script = ROOT / "scripts/check_sriov.py"
    monkeypatch.syspath_prepend(str(script.parent))
    check = importlib.import_module("check_sriov")
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in check.OVERRIDES:
            monkeypatch.delenv(key)
    site = Lab(*request.param, check, capsys)
    profile = {
        "host": site.host,
        "port": 443,
        "user": "test",
        "agent_id": "agent",
        "verify_ssl": True,
    }
    profile["password"] = "synthetic"  # pragma: allowlist secret - offline fixture
    monkeypatch.setattr(config, "resolve_config_path", lambda: Path("synthetic.toml"))
    monkeypatch.setattr(
        config,
        "_read_config_document",
        lambda _path: {"profiles": {site.name: profile}},
    )
    monkeypatch.setattr(datetime, "date", Day)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(transport, "_run_hmc_command", site.ssh)

    def git(command, **_kwargs):
        status = "dirty" if site.fault == "dirty" else ""
        return SimpleNamespace(stdout=status if "status" in command else SHA)

    monkeypatch.setattr(check.subprocess, "run", git)

    return site


def test_round_trip(lab):
    out = lab.run("", 6, code=0, cleanup="restored")
    assert out.count(f"commit={SHA} PASS") == 4
    assert "absence" in lab.reads
    for phase in (3, 4, 5, 6):
        assert ("port", phase) in lab.reads
        assert ("profiles", phase) in lab.reads


@pytest.mark.parametrize("fault", ["dirty", "override", "endpoint"])
def test_admission(lab, fault, monkeypatch):
    if fault == "override":
        monkeypatch.setenv("HMC_HOST", lab.host)
    if fault == "endpoint":
        lab.argv[lab.argv.index(lab.host)] = "other.test"
    lab.run(fault, 0, code=2, cleanup="not-needed")


@pytest.mark.parametrize(
    ("fault", "count"),
    [
        ("capacity", 0),
        ("parent", 0),
        ("adapter", 0),
        ("occupied", 0),
        ("missing", 0),
        ("existing", 0),
        ("refused", 1),
        ("unmarshal", 1),
        ("renamed frame", 1),
        ("reused", 1),
        ("renamed guest", 5),
        ("last state", 2),
        ("sibling", 3),
        ("ceiling", 3),
        ("disagree", 3),
        ("free owner", 2),
        ("moved sibling", 6),
        ("late capacity", 4),
        ("stamp", 2),
        ("active", 2),
        ("default", 1),
        ("unrelated", 1),
        ("running owner", 3),
        ("before save", 3),
        ("during verify", 4),
        ("pending", 5),
        ("memory", 0),
        ("owner", 3),
        ("lost assign", 3),
        ("failed save", 4),
        ("empty", 4),
        ("multi", 4),
        ("wrong saved capacity", 4),
        ("no-op", 4),
        ("interrupt", 5),
        ("lost removal", 5),
        ("late owner", 5),
        ("still saved", 5),
        ("lost effective", 5),
        ("lost delete", 6),
        ("replaced", 5),
        ("unreadable", 6),
        ("residue", 6),
    ],
)
def test_refusal(lab, fault, count):
    cleanup = "not-needed" if count == 0 and fault != "memory" else "unresolved"
    if fault == "lost delete":
        cleanup = "restored"
    code = 130 if fault == "interrupt" else 1
    out = lab.run(fault, count, code=code, cleanup=cleanup)
    assert ("INTERRUPTED" if code == 130 else "FAIL") in out
    if fault in {
        "interrupt",
        "lost assign",
        "lost removal",
        "failed save",
        "lost delete",
    }:
        assert ("port", count) in lab.reads and ("profiles", count) in lab.reads
