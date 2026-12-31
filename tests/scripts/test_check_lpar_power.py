"""Exercise the ordinary power facade in two isolated labs."""

import asyncio
import importlib
import os
import shlex
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from conftest import LOGON_RESPONSE
from lifecycle_fixtures import (
    GROUP,
    JOB,
    LPAR,
    OTHER,
    PROFILE,
    STAMP,
    SYSTEM,
    entry,
    feed,
)
from unit.test_console_capture import (
    BANNER,
    CONTENTION,
    EofProcess,
    FakeConnection,
)

from hmcpctl import config
from hmcpctl._api_submission import submitted_parameters
from hmcpctl.ssh import console, profiles, refcodes

SHA = "a" * 40
OFF = "Not Activated"
ON = "Running"
ACTIVATE = {"force": "false", "novsi": "true", "bootmode": "norm"}
STOP = {"operation": "shutdown", "restart": "false", "immediate": "false"}
OPERATIONS = (
    "lpar.power_on",
    "job.get",
    "job.wait",
    "lpar.list_refcodes",
    "lpar.capture_console",
    "lpar.power_off",
)


def guest(lab, collection):
    parent = lab.frame.replace(lab.system, LPAR) if lab.fault == "parent" else lab.frame
    late = "late_" if lab.console.create_process_calls else ""
    kind = "feed" if collection else "detail"
    before_console = lab.codes and not late and not collection
    wrong = lab.fault == late + kind or (
        lab.fault == "console_detail" and before_console
    )
    number = "99" if wrong else lab.number
    return entry(
        "LogicalPartition",
        lab.uid,
        f"""
<PartitionName>{lab.guest}</PartitionName><PartitionID>{number}</PartitionID>
<Description>{lab.owner}</Description><PartitionType>AIX/Linux</PartitionType>
<AssociatedManagedSystem rel="related" href="{parent}"/>
<PartitionState>{lab.state.lower()}</PartitionState>""",
    )


def partition_feed(lab):
    selected = guest(lab, True)
    conflict = lab.fault == "late_peer" and lab.console.create_process_calls
    number = lab.number if conflict else 9
    peer = entry(
        "LogicalPartition",
        PROFILE,
        f"""
<PartitionName>peer</PartitionName><PartitionID>{number}</PartitionID>
<AssociatedManagedSystem rel="related" href="{lab.frame}"/>
<PartitionState>running</PartitionState>""",
    )
    return feed(selected, peer)


def submit(lab, request):
    lab.writes.append(
        (str(request.url), submitted_parameters(request.content.decode()))
    )
    starting = request.url.path.endswith("PowerOn")
    lab.state = ON if starting else OFF
    lab.job = "J1" if starting or lab.fault == "reused" else "J2"
    if lab.fault == ("lost_on" if starting else "lost_off"):
        raise httpx.ReadError("private failure")
    if lab.fault == "interrupt":
        raise asyncio.CancelledError
    payload = JOB.replace("J1", lab.job)
    if lab.fault == "receipt":
        payload = payload.replace("RUNNING", "COMPLETED_WITH_ERROR")
    return httpx.Response(202, text=payload)


def poll(lab, path):
    lab.reads.append((lab.job, path))
    first = len(lab.reads) == 1
    later = len(lab.reads) == 2
    payload = JOB.replace("J1", lab.job)
    status = "RUNNING" if lab.fault == "poll" and first else "COMPLETED_OK"
    if (lab.fault == "get" and first) or (lab.fault == "poll" and later):
        payload = entry(
            "JobResponse", OTHER, "<JobID>elsewhere</JobID><Status>RUNNING</Status>"
        )
        status = "RUNNING"
    if lab.fault == "route" and later:
        payload = payload.replace("/uom/jobs/", "/templates/jobs/")
    if lab.fault == "regression" and later:
        status = "RUNNING"
    if lab.fault == "shutdown_get" and lab.job == "J2":
        status = "COMPLETED_WITH_ERROR"
    if lab.fault == "echo":
        payload = payload.replace(
            "<Status>", f"<TargetUuid>{SYSTEM}</TargetUuid><Status>"
        )
    if lab.fault == "failed" and later:
        status = "COMPLETED_WITH_ERROR"
    return httpx.Response(200, text=payload.replace("RUNNING", status))


def read(lab, request):
    path = request.url.path
    if "/jobs/" in path:
        return poll(lab, path)
    if path.endswith("/quick/All"):
        late = "late_" if lab.console.create_process_calls else ""
        name = "other" if lab.fault == late + "summary" else lab.name
        return httpx.Response(
            200, json=[{"UUID": lab.system, "SystemName": name, "State": "operating"}]
        )
    if path == lab.frame + "/LogicalPartition":
        text = partition_feed(lab)
    elif path == lab.path:
        text = guest(lab, False)
    elif path == lab.path + "/quick/PartitionState":
        text = "running" if lab.fault == "quick" else lab.state.lower()
    else:
        raise AssertionError(path)
    return httpx.Response(200, text=text)


def native(lab, command):
    if " -r sys " in command:
        return f"{LPAR if lab.fault == 'frame' else lab.system},{lab.name},Operating"
    if command.endswith("-F description"):
        bad = "late_owner" if lab.writes else "owner"
        return lab.owner + " changed" if lab.fault == bad else lab.owner
    if command.startswith("lsrefcode "):
        if lab.fault == "empty":
            return ""
        code = "B" if lab.fault == "codes" and lab.codes else "A"
        lab.codes.append(command)
        header = "lpar_name,time_stamp,refcode\n" if "--header" in command else ""
        return header + f"{lab.guest},stamp,{code}"
    return partition(lab)


def partition(lab):
    lab.observed.append(len(lab.writes))
    state = lab.state
    if state == ON and lab.fault == "inactive":
        state = OFF
    if len(lab.writes) == 2:
        if lab.fault == "unreadable":
            return ""
        if lab.fault == "still_on":
            state = ON
    uid = SYSTEM if lab.fault == "guest" else lab.uid
    changed = lab.fault == "drift" and lab.console.create_process_calls
    owner = lab.owner + " changed" if changed else lab.owner
    return f"{uid},{lab.guest},{lab.number},aixlinux,{state},{owner}"


@pytest.fixture(params=[("east", SYSTEM, LPAR, 2), ("west", GROUP, OTHER, 7)])
def lab(request, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    script = importlib.import_module("check_lpar_power")
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    profile, system, uid, number = request.param
    host = profile + ".test"
    fields = {
        "host": host,
        "port": 443,
        "agent_id": "agent",
        "user": "tester",
        "password": "offline",  # pragma: allowlist secret - synthetic lab only
        "verify_ssl": True,
        "authorize_power_operations": True,
    }
    doc = config.ConfigDocument(Path("synthetic.toml"), {"profiles": {profile: fields}})
    monkeypatch.setattr(config, "load_config_document", lambda: doc)
    git = {"status": "", "rev-parse": SHA}
    monkeypatch.setattr(
        script.subprocess,
        "run",
        lambda args, **_kwargs: SimpleNamespace(stdout=git[args[1]]),
    )
    lab = SimpleNamespace(
        name=profile + " frame",
        system=system,
        uid=uid,
        guest=profile + "-guest",
        number=number,
        frame="/rest/api/uom/ManagedSystem/" + system,
        path="/rest/api/uom/LogicalPartition/" + uid,
        writes=[],
        reads=[],
        observed=[],
        codes=[],
        state=OFF,
        owner=STAMP,
        fault="",
        git=git,
        fields=fields,
        console=FakeConnection([EofProcess(BANNER, b"private" * 1024)]),
        probe=FakeConnection([EofProcess(BANNER)]),
    )
    lab.argv = [
        "--profile",
        profile,
        "--hmc-host",
        host,
        "--system",
        lab.name,
        "--system-uuid",
        system,
        "--lpar",
        lab.guest,
        "--lpar-uuid",
        uid,
        "--approve-write",
    ]
    with boundaries(lab, script, monkeypatch) as router:

        def check(code, writes, cleanup, failed=None):
            lab.connections = iter([lab.console, lab.probe])
            assert script.main(lab.argv) == code
            report(lab, capsys, code, cleanup, failed)
            base = "https://" + host + lab.path + "/do/"
            assert (
                lab.writes
                == [(base + "PowerOn", ACTIVATE), (base + "PowerOff", STOP)][:writes]
            )
            if code == 2:
                assert not router.calls and not lab.ssh.called
            if writes:
                assert writes in lab.observed
            targets(lab)

        lab.check = check
        yield lab


def boundaries(lab, script, monkeypatch):
    lab.ssh = AsyncMock(side_effect=lambda _cfg, cmd, **_kwargs: native(lab, cmd))
    for module in (script, profiles, refcodes, console):
        monkeypatch.setattr(module, "run_hmc_command", lab.ssh)
    lab.streams = AsyncMock(side_effect=lambda _cfg: next(lab.connections))
    monkeypatch.setattr(console, "open_hmc_connection", lab.streams)
    router = respx.mock(
        base_url="https://" + lab.fields["host"], assert_all_called=False
    )
    router.put("/rest/api/web/Logon").respond(200, text=LOGON_RESPONSE)
    router.delete("/rest/api/web/Logon").respond(204)
    router.get().mock(side_effect=lambda request: read(lab, request))
    router.put().mock(side_effect=lambda request: submit(lab, request))
    return router


def targets(lab):
    for call in lab.ssh.await_args_list:
        cfg, command = call.args
        assert cfg.host == lab.fields["host"]
        words = shlex.split(command)
        assert words[0] in {"lssyscfg", "lsrefcode"}
        if "sys" not in words:
            assert words[words.index("-m") + 1] == lab.name
        if "--filter" in words:
            assert f"lpar_names={lab.guest}" in words
    for connection in (lab.console, lab.probe):
        for call in connection.create_process_calls:
            assert shlex.split(call["command"]) == [
                "mkvterm",
                "-m",
                lab.name,
                "-p",
                lab.guest,
            ]
            assert call["stdin"] >= 0


def report(lab, capsys, code, cleanup, failed):
    out, err = capsys.readouterr()
    assert not err
    lines = out.splitlines()
    commit = SHA if not lab.git["status"] else "unavailable"
    for op, line in zip(OPERATIONS, lines, strict=True):
        prefix = f"power {op} commit={commit} "
        assert line in [
            f"{prefix}{result} cleanup={cleanup}"
            for result in ("PASS", "FAIL", "INTERRUPTED", "SKIP")
        ]
        if failed in {"job.get", "job.wait"}:
            attempted = "lpar.power_off" if len(lab.writes) == 2 else "lpar.power_on"
            if op == attempted:
                assert line == f"{prefix}FAIL cleanup={cleanup}"
        if op == failed or code == 0:
            outcome = {0: "PASS", 130: "INTERRUPTED"}.get(code, "FAIL")
            assert line == f"{prefix}{outcome} cleanup={cleanup}"


@pytest.mark.parametrize(
    "fault",
    [
        "dirty",
        "override",
        "approval",
        "duplicate",
        "host",
        "verify_ssl",
        "authorize_power_operations",
    ],
)
def test_local(lab, monkeypatch, fault):
    if fault == "dirty":
        lab.git["status"] = " M tracked"
    elif fault == "override":
        monkeypatch.setenv("hmc_host", "other")
    elif fault == "approval":
        lab.argv.pop()
    elif fault == "duplicate":
        lab.argv.extend(["--lpar", lab.guest])
    else:
        lab.fields[fault] = "other" if fault == "host" else False
    lab.check(2, 0, "not-needed", "lpar.power_on")


def test_cycle(lab):
    lab.check(0, 2, "restored")
    assert set(lab.reads) == {
        ("J1", "/rest/api/uom/jobs/J1"),
        ("J2", "/rest/api/uom/jobs/J2"),
    }
    assert lab.console.create_process_calls and lab.probe.create_process_calls
    assert lab.console.closed and lab.probe.closed


@pytest.mark.parametrize(
    "fault,writes,failed",
    [
        *(
            (cause, 0, "lpar.power_on")
            for cause in (
                "frame",
                "guest",
                "unstamped",
                "parent",
                "detail",
                "summary",
                "owner",
                "quick",
            )
        ),
        ("receipt", 1, "lpar.power_on"),
        ("get", 1, "job.get"),
        ("echo", 1, "job.get"),
        ("poll", 1, "job.wait"),
        ("route", 1, "job.wait"),
        ("shutdown_get", 2, "job.get"),
        ("regression", 1, "job.wait"),
        ("failed", 1, "job.wait"),
        ("inactive", 1, "lpar.power_on"),
        ("codes", 1, "lpar.list_refcodes"),
        ("empty", 1, "lpar.list_refcodes"),
        ("held", 1, "lpar.capture_console"),
        ("console_detail", 1, "lpar.capture_console"),
        *(
            (cause, 1, "lpar.power_off")
            for cause in (
                "drift",
                "late_feed",
                "late_peer",
                "late_detail",
                "late_summary",
                "late_owner",
            )
        ),
        ("interrupt", 1, "lpar.power_on"),
        ("lost_on", 1, "lpar.power_on"),
        ("lost_off", 2, "lpar.power_off"),
        ("reused", 2, "lpar.power_off"),
        ("still_on", 2, "lpar.power_off"),
        ("unreadable", 2, "lpar.power_off"),
    ],
)
def test_stop(lab, fault, writes, failed):
    lab.fault = fault
    if fault == "unstamped":
        lab.owner = "ordinary description"
    if fault == "held":
        lab.probe = FakeConnection([EofProcess(CONTENTION)])
    lab.check(
        130 if fault == "interrupt" else 1,
        writes,
        "unresolved" if writes else "not-needed",
        failed,
    )
    if fault in {"console_detail", "codes"}:
        assert not lab.streams.called
