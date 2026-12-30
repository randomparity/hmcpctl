"""Exercise named inventory through the real facade in two offline labs."""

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
from lifecycle_fixtures import (
    GROUP,
    LPAR,
    OTHER,
    PROFILE,
    STAMP,
    SYSTEM,
    VIOS,
    entry,
    feed,
)
from resource_uuid_cases import MIXED

from hmcpctl import config

SCRIPT = Path(__file__).parents[2] / "scripts/check_system_inventory.py"
SHA = "a" * 40
ROOT = "/rest/api/uom/ManagedSystem"
SUMMARY = ROOT + "/quick/All"
DISCOVERY = "lssyscfg -r sys -F uuid,name,state"
OPERATIONS = (
    "system.get",
    "lpar.list",
    "lpar.get",
    "lpar.get_state",
    "lpar.list_ownership",
    "vios.list",
    "network.list_switches",
)


def partition(uid, name, number, parent, *, server=False, description=""):
    role = "Virtual IO Server" if server else "AIX/Linux"
    state = "running" if server else "not activated"
    return entry(
        "VirtualIOServer" if server else "LogicalPartition",
        uid,
        f"<PartitionID>{number}</PartitionID><PartitionType>{role}</PartitionType>"
        f"<PartitionName>{name}</PartitionName><PartitionState>{state}</PartitionState>"
        f'<AssociatedManagedSystem rel="related" href="{parent}"/>'
        f"<Description>{description}</Description>",
    )


def switch(uid, name, number):
    return entry(
        "VirtualSwitch",
        uid,
        f"<SwitchID>{number}</SwitchID><SwitchName>{name}</SwitchName><SwitchMode>Veb</SwitchMode>",
    )


def expected(code, failed, commit):
    lines = []
    for index, operation in enumerate(OPERATIONS):
        result = "PASS" if index < failed else "SKIP"
        if index == failed:
            result = "INTERRUPTED" if code == 130 else "FAIL"
        lines.append(
            f"system {operation} commit={commit} {result} cleanup=not-needed\n"
        )
    return "".join(lines)


def observations(base, system, guest, server, profile):
    name = profile + " frame"
    frame = f"{ROOT}/{system}"
    parent = base + frame
    first = partition(guest, profile, 2, parent, description=STAMP)
    second = partition(PROFILE, "extra", 3, parent)
    guests = frame + "/LogicalPartition"
    detail = "/rest/api/uom/LogicalPartition/"
    quick = "/quick/PartitionState"
    sw = frame + "/VirtualSwitch"
    summary = {"UUID": system, "SystemName": name, "State": "operating"}
    routes = {
        frame: feed(captured_system_entry(system, name)),
        guests: feed(second, first),
        frame + "/VirtualIOServer": feed(
            partition(server, "vio", 5, parent, server=True)
        ),
        detail + guest: first,
        detail + PROFILE: second,
        detail + guest + quick: "not activated",
        detail + PROFILE + quick: "not activated",
        sw: feed(switch(GROUP, "backup", 1), switch(MIXED, "data", 0)),
    }
    return SimpleNamespace(
        summary=summary,
        frame=frame,
        guests=guests,
        routes=routes,
        first=first,
        second=second,
        detail=detail + PROFILE,
        quick=detail + PROFILE + quick,
    )


def inputs(monkeypatch, script, profile, host, ids):
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    system, guest, server = ids
    name = profile + " frame"
    fields = {
        "host": host,
        "port": 443,
        "verify_ssl": True,
        "user": "tester",
        "password": "synthetic",  # pragma: allowlist secret - offline account
    }
    doc = config.ConfigDocument(Path("synthetic.toml"), {"profiles": {profile: fields}})
    monkeypatch.setattr(config, "load_config_document", lambda: doc)
    git = {"status": "", "rev-parse": SHA}

    def run_git(args, **_kwargs):
        return SimpleNamespace(stdout=git[args[1]])

    monkeypatch.setattr(script.subprocess, "run", run_git)
    argv = [
        "--profile",
        profile,
        "--hmc-host",
        host,
        "--system",
        name,
        "--system-uuid",
        system,
        "--approve-discovery",
    ]
    parts = (
        f"lssyscfg -r lpar -m '{name}' -F uuid,name,lpar_id,lpar_env,state,description"
    )
    switches = (
        f"lshwres -r virtualio --rsubtype vswitch -m '{name}' -F vswitch,switch_mode"
    )
    native = {
        DISCOVERY: f"{OTHER},remote,Operating\n{system.upper()},{name},Operating\n",
        parts: (
            f"{guest},{profile},2,aixlinux,Not Activated,{STAMP}\n"
            f"{PROFILE},extra,3,aixlinux,Not Activated,\n"
            f"{server},vio,5,vioserver,Running,\n"
        ),
        switches: "data,VEB\nbackup,VEB\n",
    }
    ssh = AsyncMock(side_effect=lambda _, command, **_kwargs: native[command])
    monkeypatch.setattr(script, "run_hmc_command", ssh)
    return argv, fields, git, native, ssh, parts, switches


@pytest.fixture
def lab(monkeypatch, capsys, request):
    assert SCRIPT.is_file(), "named inventory command missing"
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    script = importlib.import_module(SCRIPT.stem)
    profile, system, guest, server = getattr(
        request, "param", ("east", SYSTEM, LPAR, VIOS)
    )
    host = profile + ".test"
    argv, fields, git, native, ssh, parts, switches = inputs(
        monkeypatch, script, profile, host, (system, guest, server)
    )

    base = "https://" + host
    state = observations(base, system, guest, server, profile)
    routes = state.routes
    with respx.mock(
        base_url=base, assert_all_called=False, assert_all_mocked=False
    ) as router:
        session = "/rest/api/web/Logon"
        router.put(session).respond(200, text=LOGON_RESPONSE)
        router.delete(session).respond(204)
        router.get(SUMMARY).mock(
            side_effect=lambda _: httpx.Response(200, json=[state.summary])
        )

        def reply(request):
            return httpx.Response(200, text=routes[request.url.path])

        for path in routes:
            router.get(path).mock(side_effect=reply)
        allowed = {
            ("PUT", base + session),
            ("DELETE", base + session),
            ("GET", base + SUMMARY),
        }
        allowed.update(("GET", base + p) for p in routes)

        def check(code, failed=7, commit=SHA, *, search=None):
            if search:
                allowed.add(("GET", base + search))
            assert script.main(argv) == code
            assert capsys.readouterr() == (expected(code, failed, commit), "")
            requests = {(c.request.method, str(c.request.url)) for c in router.calls}
            assert requests <= allowed
            for call in ssh.await_args_list:
                cfg, command = call.args
                assert cfg.host == host and command in native
            if code == 0:
                assert {call.args[1] for call in ssh.await_args_list} == native.keys()
                assert {("GET", base + p) for p in routes} <= requests
            if code == 2:
                assert not requests and not ssh.called

        yield SimpleNamespace(
            check=check,
            argv=argv,
            fields=fields,
            git=git,
            native=native,
            parts=parts,
            switches=switches,
            ssh=ssh,
            router=router,
            **vars(state),
        )


@pytest.mark.parametrize(
    "lab", [("east", SYSTEM, LPAR, VIOS), ("west", LPAR, VIOS, SYSTEM)], indirect=True
)
def test_pass(lab):
    lab.check(0)


@pytest.mark.parametrize(
    "problem",
    [
        "approval",
        "override",
        "dirty",
        "host",
        "verify_ssl",
        "ssh_verify_host_key",
        "port",
    ],
)
def test_local(lab, monkeypatch, problem):
    if problem == "approval":
        lab.argv.pop()
    elif problem == "dirty":
        lab.git["status"] = " M file"
    elif problem == "override":
        monkeypatch.setenv("HmC_HOST", "private")
    else:
        lab.fields[problem] = "other.test" if problem == "host" else False
    lab.check(2, 0, "unavailable" if problem in ("approval", "dirty") else SHA)


@pytest.mark.parametrize("problem", ["native", "summary", "detail"])
def test_discovery(lab, problem):
    if problem == "native":
        lab.native[DISCOVERY] *= 2
    elif problem == "summary":
        lab.summary["SystemName"] = "remote"
    else:
        lab.router.get(lab.frame).respond(204)
    lab.check(1, 0)


@pytest.mark.parametrize("drift", [False, True])
def test_fallback(lab, drift):
    path = ROOT + "/search/(SystemName==east%20frame)"
    search = lab.router.get(path).respond(200, text=lab.routes[lab.frame])

    def unavailable(_request):
        if drift:
            lab.summary["State"] = "no connection"
        return httpx.Response(500, text="Nested path contains null property")

    lab.router.get(lab.frame).mock(side_effect=unavailable)
    if drift:
        lab.check(1, 0)
    else:
        lab.check(0, search=path)
        assert search.called


def test_missing(lab):
    lab.routes[lab.guests] = feed(lab.first)
    lab.check(1, 1)
    assert lab.switches not in {call.args[1] for call in lab.ssh.await_args_list}


def test_foreign(lab):
    lab.routes[lab.guests] = feed(lab.first, lab.second.replace(SYSTEM, OTHER))
    lab.check(1, 1)


def test_detail(lab):
    lab.routes[lab.detail] = lab.second.replace("<PartitionID>3", "<PartitionID>4")
    lab.check(1, 2)


def test_state(lab):
    lab.routes[lab.quick] = "running"
    lab.check(1, 3)


def test_lookup(lab):
    def changed(_request):
        lab.routes[lab.guests] = feed(lab.second.replace("extra", "renamed"), lab.first)
        return httpx.Response(200, text="not activated")

    lab.router.get(lab.quick.replace(PROFILE, LPAR)).mock(side_effect=changed)
    lab.check(1, 3)


def test_owner(lab):
    lab.native[lab.parts] = lab.native[lab.parts].replace("tenant", "new")
    lab.check(1, 4)


def test_ambiguous_owner(lab):
    repeated = STAMP + " " + STAMP
    lab.native[lab.parts] = lab.native[lab.parts].replace(STAMP, repeated)
    lab.routes[lab.guests] = lab.routes[lab.guests].replace(STAMP, repeated)
    lab.check(1, 4)


def test_vios(lab):
    lab.native[lab.parts] = lab.native[lab.parts].replace("Running", "Not Activated")
    lab.check(1, 5)


@pytest.mark.parametrize(
    "value", ["data,VEB", "data,VEB\nbackup,VEPA", "[stderr] private"]
)
def test_switches(lab, value):
    lab.native[lab.switches] = value
    lab.check(1, 6)


def test_unknown_mode(lab):
    lab.native[lab.switches] = lab.native[lab.switches].replace("VEB", "UNKNOWN")
    path = lab.frame + "/VirtualSwitch"
    lab.routes[path] = lab.routes[path].replace("Veb", "Unknown")
    lab.check(1, 6)


def test_interrupted(lab):
    lab.ssh.side_effect = asyncio.CancelledError("private")
    lab.check(130, 0)


def test_entrypoint_refusal():
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--profile", "private"],
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert (result.returncode, result.stdout, result.stderr) == (
        2,
        expected(2, 0, "unavailable"),
        "",
    )
