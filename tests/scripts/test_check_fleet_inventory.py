"""Two offline fleets with independent native readings."""

import asyncio
import importlib
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from conftest import LOGON_RESPONSE, captured_system_entry
from lifecycle_fixtures import LPAR, OTHER, SYSTEM, feed
from resource_uuid_cases import MIXED

from hmcpctl import config

SCRIPT = Path(__file__).parents[2] / "scripts/check_fleet_inventory.py"
SHA = "a" * 40
ROOT = "/rest/api/uom/ManagedSystem"
SUMMARY = ROOT + "/quick/All"
INVENTORY = "lssyscfg -r sys -F uuid,name,state"


def result(first, second, commit=SHA):
    return (
        f"fleet system.list commit={commit} {first} cleanup=not-needed\n"
        f"fleet capacity.report commit={commit} {second} cleanup=not-needed\n"
    )


def native_replies(systems):
    native = {
        INVENTORY: "".join(f"{u.upper()},{n},Operating\n" for u, n in reversed(systems))
    }
    for (_, name), free in zip(systems, ("18", "7.50"), strict=True):
        selector = f"-m '{name}' --level sys -F"
        native[f"lshwres -r mem {selector} configurable_sys_mem,curr_avail_sys_mem"] = (
            "131072,112448\n"
        )
        cpu_fields = "configurable_sys_proc_units,curr_avail_sys_proc_units"
        native[f"lshwres -r proc {selector} {cpu_fields}"] = f"20,{free}\n"

    return native


@pytest.fixture
def lab(monkeypatch, capsys, request):
    assert SCRIPT.is_file(), "missing fleet command"
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    script = importlib.import_module(SCRIPT.stem)
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    profile, left, right = getattr(request, "param", ("east", MIXED, OTHER))
    host = profile + ".test"
    fields = {
        "host": host,
        "user": "tester",
        "password": "synthetic",  # pragma: allowlist secret - offline lab
        "port": 443,
        "verify_ssl": True,
    }
    doc = config.ConfigDocument(Path("synthetic.toml"), {"profiles": {profile: fields}})
    monkeypatch.setattr(config, "load_config_document", lambda: doc)
    git = {"status": "", "rev-parse": SHA}

    def run_git(args, **_kwargs):
        return SimpleNamespace(stdout=git[args[1]])

    monkeypatch.setattr(script.subprocess, "run", run_git)
    argv = ["--profile", profile, "--hmc-host", host, "--approve-fleet"]
    names = [profile + " one", profile + " two"]
    systems = list(zip((left, right), names, strict=True))
    rows = [{"UUID": u, "SystemName": n, "State": "operating"} for u, n in systems]
    native = native_replies(systems)

    ssh = AsyncMock(side_effect=lambda _, command, **_kwargs: native[command])
    monkeypatch.setattr(script, "run_hmc_command", ssh)
    base = f"https://{host}"
    with respx.mock(
        base_url=base, assert_all_called=False, assert_all_mocked=False
    ) as router:
        session = "/rest/api/web/Logon"
        router.put(session).respond(200, text=LOGON_RESPONSE)
        router.delete(session).respond(204)
        router.get(SUMMARY).mock(side_effect=lambda _: httpx.Response(200, json=rows))
        allowed = {
            ("PUT", base + session),
            ("DELETE", base + session),
            ("GET", base + SUMMARY),
        }
        for (uuid, name), free in zip(systems, ("18", "7.5"), strict=True):
            path = f"{ROOT}/{uuid}"
            partitions = path + "/LogicalPartition"
            allowed.update({("GET", base + path), ("GET", base + partitions)})
            entry = captured_system_entry(uuid, name, available_proc=free)
            detail = router.get(path).respond(200, text=feed(entry))
            router.get(partitions).respond(204)

        def check(code, output):
            assert script.main(argv) == code
            assert capsys.readouterr() == (output, "")
            assert {
                (c.request.method, str(c.request.url)) for c in router.calls
            } <= allowed
            for call in ssh.await_args_list:
                cfg, command = call.args
                assert cfg.host == host and command in native

        yield SimpleNamespace(
            check=check,
            argv=argv,
            router=router,
            ssh=ssh,
            fields=fields,
            git=git,
            native=native,
            rows=rows,
            detail=detail,
            right=right,
            name=names[1],
        )


@pytest.mark.parametrize(
    "lab", [("east", MIXED, OTHER), ("west", SYSTEM, LPAR)], indirect=True
)
def test_pass(lab):
    lab.check(0, result("PASS", "PASS"))
    assert {call.args[1] for call in lab.ssh.await_args_list} == lab.native.keys()
    assert any(
        call.request.url.path.endswith("/LogicalPartition") for call in lab.router.calls
    )


def test_approval():
    assert SCRIPT.is_file(), "missing fleet command"
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--profile", "private"],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert (run.returncode, run.stdout, run.stderr) == (
        2,
        result("FAIL", "SKIP", "unavailable"),
        "",
    )


@pytest.mark.parametrize(
    "problem", ["approval", "override", "host", "tls", "ssh", "port", "dirty"]
)
def test_local(lab, monkeypatch, problem):
    if problem == "approval":
        lab.argv.pop()
    elif problem == "override":
        monkeypatch.setenv("hMc_Host", "private")
    elif problem == "dirty":
        lab.git["status"] = " M file"
    else:
        lab.fields.update(
            {
                "host": {"host": "other.test"},
                "tls": {"verify_ssl": False},
                "ssh": {"ssh_verify_host_key": False},
                "port": {"port": 0},
            }[problem]
        )
    commit = "unavailable" if problem in ("dirty", "approval") else SHA
    lab.check(2, result("FAIL", "SKIP", commit))
    assert not lab.router.calls and not lab.ssh.called


@pytest.mark.parametrize(
    "problem", ["missing", "duplicate", "state", "empty", "renamed"]
)
def test_inventory(lab, problem):
    if problem == "missing":
        lab.rows.pop()
    elif problem == "duplicate":
        lab.native[INVENTORY] *= 2
    elif problem == "state":
        lab.rows[1]["State"] = "power off"
    elif problem == "empty":
        lab.detail.respond(204)
    else:
        lab.detail.respond(200, text=feed(captured_system_entry(lab.right, "other")))
    lab.check(1, result("FAIL", "SKIP"))


def test_summary(lab):
    def empty_partition_feed(_request):
        lab.rows.append(
            {"UUID": SYSTEM, "SystemName": "extra", "State": "no connection"}
        )
        return httpx.Response(204)

    lab.router.get(f"{ROOT}/{lab.right}/LogicalPartition").mock(
        side_effect=empty_partition_feed
    )
    lab.check(1, result("PASS", "FAIL"))


@pytest.mark.parametrize(
    "change", [{"configurable_mem": "131073"}, {"available_proc": "9"}]
)
def test_capacity(lab, change):
    entry = captured_system_entry(
        lab.right, lab.name, **({"available_proc": "7.5"} | change)
    )
    lab.detail.respond(200, text=feed(entry))
    lab.check(1, result("PASS", "FAIL"))


@pytest.mark.parametrize(
    "kind,output", [("mem", "131072,500"), ("proc", "21,7.5"), ("proc", "private")]
)
def test_native(lab, kind, output):
    key = next(k for k in lab.native if kind in k and lab.name in k)
    lab.native[key] = output
    lab.check(1, result("PASS", "FAIL"))


def test_interrupt(lab):
    lab.ssh.side_effect = asyncio.CancelledError("private")
    lab.check(130, result("INTERRUPTED", "SKIP"))
