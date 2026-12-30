"""Exercise both DLPAR setters at mocked external boundaries."""

import asyncio
import importlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from conftest import LOGON_RESPONSE, captured_system_entry
from defusedxml import ElementTree
from lifecycle_fixtures import GROUP, LPAR, OTHER, STAMP, SYSTEM, entry, feed
from resource_uuid_cases import MIXED

from hmcpctl import config
from hmcpctl.ssh import profiles

SCRIPT = Path(__file__).parents[2] / "scripts/check_lpar_dlpar.py"
SHA = "a" * 40
BASE = (2, 2048)
CPU = (3, 2048)
MEM = (2, 2304)


def frame(lab):
    capacity = "0" if lab.fault == "capacity" else "18"
    raw = captured_system_entry(lab.system, lab.name, available_proc=capacity)
    return feed(
        raw.replace(
            "</AssociatedSystemMemoryConfiguration>",
            "<MemoryRegionSize>256</MemoryRegionSize></AssociatedSystemMemoryConfiguration>",
        ).replace(
            "</AssociatedSystemProcessorConfiguration>",
            "<CurrentMaximumAllowedProcessorsPerPartition>16"
            "</CurrentMaximumAllowedProcessorsPerPartition>"
            "<CurrentMaximumProcessorsPerAIXOrLinuxPartition>16"
            "</CurrentMaximumProcessorsPerAIXOrLinuxPartition>"
            "</AssociatedSystemProcessorConfiguration>",
        )
    )


def guest(lab, kind):
    cpu, mem = lab.current
    desired = (
        4
        if kind != "feed"
        and lab.fault == kind
        and (kind != "advanced" or lab.authorizing)
        else cpu
    )
    parent = (
        lab.frame
        if not (kind == "feed" and lab.fault == "feed")
        else lab.frame.replace(lab.system, GROUP)
    )
    busy = str(lab.fault == "busy" and lab.current == CPU).lower()
    owner = (
        "other"
        if lab.fault == "foreign" and kind == "advanced" and lab.authorizing
        else STAMP
    )
    state = "not activated" if kind == "reply" and lab.fault == "stopped" else "running"
    limit = 8 if kind == "reply" and lab.fault == "drift" and lab.current == BASE else 4
    profile = "other" if lab.fault == "profile" and kind == "reply" else "work"
    return entry(
        "LogicalPartition",
        lab.uid.upper() if kind == "advanced" else lab.uid,
        f"""
<Description ksv="V1_2_0">{owner}</Description>
<PartitionName>{lab.guest}</PartitionName><PartitionID>{lab.number}</PartitionID>
<AssociatedManagedSystem rel="related" href="{parent}"/>
<PartitionState>{state}</PartitionState><PartitionType>AIX/Linux</PartitionType>
<ResourceMonitoringControlState>active</ResourceMonitoringControlState>
<CurrentProfileSync>Disabled</CurrentProfileSync>
<LastActivatedProfile>{profile}</LastActivatedProfile>
<IsOperationInProgress>{busy}</IsOperationInProgress><PartitionCapabilities>
<DynamicLogicalPartitionMemoryCapable>true</DynamicLogicalPartitionMemoryCapable>
<DynamicLogicalPartitionProcessorCapable>true</DynamicLogicalPartitionProcessorCapable>
</PartitionCapabilities><PartitionProcessorConfiguration>
<CurrentHasDedicatedProcessors>true</CurrentHasDedicatedProcessors>
<HasDedicatedProcessors>true</HasDedicatedProcessors>
<CurrentDedicatedProcessorConfiguration><CurrentMinimumProcessors>1</CurrentMinimumProcessors>
<CurrentProcessors>{cpu}</CurrentProcessors><CurrentMaximumProcessors>4</CurrentMaximumProcessors>
</CurrentDedicatedProcessorConfiguration><DedicatedProcessorConfiguration>
<MinimumProcessors>1</MinimumProcessors><DesiredProcessors>{desired}</DesiredProcessors>
<MaximumProcessors>{limit}</MaximumProcessors></DedicatedProcessorConfiguration>
</PartitionProcessorConfiguration><PartitionMemoryConfiguration>
<SharedMemoryEnabled>false</SharedMemoryEnabled>
<MinimumMemory>1024</MinimumMemory><CurrentMinimumMemory>1024</CurrentMinimumMemory>
<CurrentMemory>{mem}</CurrentMemory><RuntimeMemory>{mem}</RuntimeMemory>
<DesiredMemory>{mem}</DesiredMemory><MaximumMemory>4096</MaximumMemory>
<CurrentMaximumMemory>4096</CurrentMaximumMemory>
</PartitionMemoryConfiguration>""",
    )


class InterruptedBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"partial"
        raise httpx.ReadError("private")


def post(lab, request):
    node = ElementTree.fromstring(request.content)

    def field(name):
        return node.findtext(".//{*}" + name)

    target = (int(field("DesiredProcessors")), int(field("DesiredMemory")))
    lab.authorizing = False
    lab.writes.append(
        (
            str(request.url),
            request.headers.get("If-Match"),
            field("PartitionName"),
            field("Description"),
            field("CurrentProfileSync"),
            target,
        )
    )
    if lab.fault == "unknown":
        raise httpx.ReadError("private")
    if lab.fault != "cleanup" or target != BASE:
        lab.current = target
    if lab.fault == "rejected":
        return httpx.Response(412, stream=InterruptedBody())
    if lab.fault == "interrupt" and target == CPU:
        raise asyncio.CancelledError
    if (lab.fault, target) in {("lost", CPU), ("restore", BASE)}:
        raise httpx.ReadError("private")
    return httpx.Response(200, text=guest(lab, "reply"))


def read(lab, request):
    path = request.url.path
    if path.endswith("/quick/All"):
        early = lab.fault == "summary" and lab.selected
        late = lab.fault == "late_summary" and lab.authorizing and len(lab.writes) == 2
        if lab.fault == "final_summary" and lab.authorizing and len(lab.writes) == 2:
            lab.fault = "late_summary"
        name = "changed" if early or late else lab.name
        return httpx.Response(
            200, json=[{"UUID": lab.system, "SystemName": name, "State": "operating"}]
        )
    if path == lab.frame:
        text = frame(lab)
        if lab.fault == "bounds" and lab.current == BASE and lab.authorizing:
            text = text.replace(
                "Partition>16</CurrentMaximumAllowed",
                "Partition>1</CurrentMaximumAllowed",
            )
    elif path == lab.frame + "/LogicalPartition":
        lab.selected = True
        text = feed(guest(lab, "feed"))
    elif path == lab.path:
        text = guest(lab, "advanced" if request.url.query else "detail")
        if lab.fault == "before_memory" and len(lab.writes) == 2:
            lab.fault = "changed_saved"
    else:
        raise AssertionError(path)
    return httpx.Response(200, text=text, headers={"ETag": "version"})


def native(lab, command):
    cpu, mem = lab.current
    fault = lab.fault
    pair = f"{lab.number},{lab.guest}"
    if " -r sys " in command:
        return f"{OTHER if fault == 'frame' else lab.system},{lab.name},Operating"
    if " -r proc " in command:
        run = 1 if fault == "runtime" else 2 if fault == "still" else cpu
        return f"{pair},ded,1,{cpu},4,ded,1,{cpu},4,{run},,,,,,,"
    if " -r mem " in command:
        return f"{pair},ded,{mem},{mem},{2048 if fault == 'memory' else mem}"
    if " -r prof " in command:
        if fault == "unreadable" and len(lab.writes) == 2:
            return ""
        saved_cpu = 4 if fault == "saved" and lab.current == CPU else 1
        saved_mem = 2304 if fault == "saved_mem" and lab.current == MEM else 1024
        if fault == "changed_saved":
            saved_mem = 1536
        return f"{pair},work,{saved_cpu},{saved_mem}"
    if command.endswith("-F description"):
        lab.authorizing = True
        return "" if fault == "owner" else STAMP
    uid = GROUP if fault == "guest" else lab.uid
    rmc = "inactive" if fault == "rmc" else "active"
    return f"{uid},{lab.guest},{lab.number},aixlinux,Running,{rmc},work,0,{STAMP}"


@pytest.fixture
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    script = importlib.import_module(SCRIPT.stem)
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    return script


@pytest.fixture
def lab(request, monkeypatch, capsys, script):
    profile, system, uid, number = getattr(request, "param", ("east", SYSTEM, LPAR, 2))
    host = profile + ".test"
    name = profile + " frame"
    partition = profile + "-guest"
    fields = {
        "host": host,
        "port": 443,
        "agent_id": "agent",
        "user": "tester",
        "password": "offline",  # pragma: allowlist secret - synthetic lab only
        "verify_ssl": True,
    }
    doc = config.ConfigDocument(Path("synthetic.toml"), {"profiles": {profile: fields}})
    monkeypatch.setattr(config, "load_config_document", lambda: doc)
    git = {"status": "", "rev-parse": SHA}
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda args, **_kwargs: SimpleNamespace(stdout=git[args[1]]),
    )
    argv = [
        "--profile",
        profile,
        "--hmc-host",
        host,
        "--system",
        name,
        "--system-uuid",
        system,
        "--lpar",
        partition,
        "--lpar-uuid",
        uid,
        "--current-profile",
        "work",
        "--approve-write",
    ]
    lab = SimpleNamespace(
        name=name,
        system=system,
        uid=uid,
        guest=partition,
        number=number,
        frame="/rest/api/uom/ManagedSystem/" + system,
        path="/rest/api/uom/LogicalPartition/" + uid,
        writes=[],
        current=BASE,
        fault="",
        authorizing=False,
        selected=False,
        git=git,
        fields=fields,
        argv=argv,
    )
    ssh = AsyncMock(side_effect=lambda _cfg, command, **_kwargs: native(lab, command))
    for module in (script, script.processors, profiles):
        monkeypatch.setattr(module, "run_hmc_command", ssh)
    base = "https://" + host
    with respx.mock(base_url=base, assert_all_called=False) as router:
        router.put("/rest/api/web/Logon").respond(200, text=LOGON_RESPONSE)
        router.delete("/rest/api/web/Logon").respond(204)
        router.get().mock(side_effect=lambda request: read(lab, request))
        router.post().mock(side_effect=lambda request: post(lab, request))

        def check(code, writes, first, second="SKIP not-needed", commit=SHA):
            assert script.main(argv) == code
            lines = [
                f"dlpar lpar.dlpar_{op} commit={commit} {out.replace(' ', ' cleanup=')}\n"
                for op, out in zip(("proc", "mem"), (first, second), strict=True)
            ]
            assert capsys.readouterr() == ("".join(lines), "")
            assert lab.writes == [
                (
                    base + lab.path + "?group=Advanced",
                    "version",
                    partition,
                    STAMP,
                    "Disabled",
                    v,
                )
                for v in writes
            ]
            if code == 2:
                assert not router.calls and not ssh.called
            for call in ssh.await_args_list:
                cfg, command = call.args
                assert cfg.host == host and command.startswith(
                    ("lssyscfg ", "lshwres ")
                )
                if "lpar_ids=" in command:
                    assert f"lpar_ids={number} " in command
                if command.endswith("-F description"):
                    assert f"lpar_names={partition}" in command
                assert (
                    command.startswith("lssyscfg -r sys ") or f"-m '{name}' " in command
                )

        lab.check = check
        yield lab


@pytest.mark.parametrize(
    "fault", ["dirty", "sha", "override", "endpoint", "duplicate", "trust", "approval"]
)
def test_local(lab, monkeypatch, fault):
    if fault == "dirty":
        lab.git["status"] = " M changed"
    if fault == "sha":
        lab.git["rev-parse"] = "bad"
    if fault == "override":
        monkeypatch.setenv("hmc_host", "alternate")
    if fault == "endpoint":
        lab.fields["host"] = "alternate"
    if fault == "duplicate":
        lab.argv.extend(["--lpar", lab.guest])
    if fault == "trust":
        lab.fields["verify_ssl"] = False
    if fault == "approval":
        lab.argv.pop()
    lab.check(
        2,
        [],
        "FAIL not-needed",
        commit="unavailable" if fault in {"dirty", "sha"} else SHA,
    )


PASS = "PASS restored"
STOP = "FAIL unresolved"
SKIP = "SKIP not-needed"
FAIL = "FAIL not-needed"


@pytest.mark.parametrize(
    "lab", [("east", SYSTEM, LPAR, 2), ("west", OTHER, MIXED, 7)], indirect=True
)
def test_both(lab):
    lab.check(0, [CPU, BASE, MEM, BASE], PASS, PASS)


@pytest.mark.parametrize(
    "fault,code,writes,first,second",
    [
        *(
            (f, 1, [], FAIL, SKIP)
            for f in (
                "summary",
                "capacity",
                "frame",
                "guest",
                "feed",
                "detail",
                "advanced",
                "runtime",
                "owner",
                "rmc",
                "foreign",
            )
        ),
        *((f, 1, [CPU, BASE], PASS, FAIL) for f in ("bounds", "late_summary")),
        *((f, 1, [CPU, BASE, MEM], PASS, STOP) for f in ("memory", "saved_mem")),
        *(
            (f, 1, [CPU], STOP, SKIP)
            for f in (
                "saved",
                "still",
                "busy",
                "unknown",
                "reply",
                "profile",
                "stopped",
            )
        ),
        ("rejected", 1, [CPU], STOP, SKIP),
        ("before_memory", 1, [CPU, BASE], PASS, FAIL),
        ("final_summary", 1, [CPU, BASE], PASS, FAIL),
        ("cleanup", 1, [CPU, BASE], STOP, SKIP),
        ("unreadable", 1, [CPU, BASE], STOP, SKIP),
        ("drift", 1, [CPU, BASE], "FAIL restored", SKIP),
        ("lost", 1, [CPU, BASE], "FAIL restored", SKIP),
        ("restore", 1, [CPU, BASE], "FAIL restored", SKIP),
        ("interrupt", 130, [CPU, BASE], "INTERRUPTED restored", SKIP),
    ],
)
def test_result(lab, fault, code, writes, *, first, second):
    lab.fault = fault
    lab.check(code, writes, first, second)
