"""Two offline labs for the standalone, read-only LPAR check."""

import asyncio
import importlib
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED

from hmcpctl import api
from hmcpctl import config as settings

SCRIPT = Path(__file__).parents[2] / "scripts/check_lpar_lifecycle.py"
SHA = "ab" * 20


def test_fresh_process():
    assert SCRIPT.is_file(), "missing lifecycle command"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--approve-write", "private-detail"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 2
    assert (
        result.stdout
        == "lpar-lifecycle baseline commit=unavailable FAIL cleanup=not-needed\n"
    )
    assert not result.stderr


def inventory_api(frame, system, guest, vios):
    client = MagicMock()
    facade = MagicMock(
        spec_set=["HMCClient", "get_system", "list_lpars", "list_vios", "__file__"]
    )
    facade.__file__ = api.__file__
    facade.HMCClient.return_value.__aenter__.return_value = client
    facade.get_system = AsyncMock(
        return_value=api.ResourceSnapshot(system, frame, None, {})
    )
    for method, uid, partition in (
        ("list_lpars", guest, "other"),
        ("list_vios", vios, "io"),
    ):
        row = api.ResourceSnapshot(uid, partition, None, {}, system.upper())
        setattr(facade, method, AsyncMock(return_value=api.ResourceListing((row,), ())))
    return facade, client


@pytest.fixture(params=[("delta", "1"), ("echo", "2")])
def lab(request, monkeypatch, capsys):
    assert SCRIPT.is_file(), "missing lifecycle command"
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    script = importlib.import_module(SCRIPT.stem)
    for key in os.environ.copy():
        if key.upper().startswith(("HMC_", "GIT_")) or key.upper() in script.OVERRIDES:
            monkeypatch.delenv(key)
    name, prefix = request.param
    system, guest, vios = (
        f"{prefix}aaaaaa{n}-1111-4111-8111-111111111111" for n in range(1, 4)
    )
    frame = name + " frame"
    host = name + ".example"
    config = api.HMCConfig.from_mapping(
        {
            "host": host,
            "user": "tester",
            "verify_ssl": True,
            "port": 443,
            "password": "synthetic",  # pragma: allowlist secret - offline fixture
        }
    )
    argv = ["--profile", name, "--system", frame, "--system-uuid", system]
    argv.extend(["--hmc-host", host, "--lpar", name + "-guest", "--approve-read"])
    git = MagicMock(
        side_effect=[SimpleNamespace(stdout=""), SimpleNamespace(stdout=SHA)]
    )
    monkeypatch.setattr(script.subprocess, "run", git)
    profile = config.model_dump(exclude_unset=True)
    document = MagicMock(return_value={"profiles": {name: profile}})
    monkeypatch.setattr(settings, "resolve_config_path", lambda: Path("synthetic.toml"))
    monkeypatch.setattr(settings, "_read_config_document", document)
    facade, client = inventory_api(frame, system, guest, vios)
    monkeypatch.setattr(script, "api", facade)
    native = [
        f"{system.upper()},{frame}",
        f"{guest.upper()},other,7,aixlinux\n{vios},io,9,vioserver",
        "other,7,default\nio,9,default",
        "other,7,2,001122aaBBcc,10,ETHERNET0",
    ]
    target = "-m " + shlex.quote(frame)
    commands = [
        "lssyscfg -r sys -F uuid,name",
        f"lssyscfg -r lpar {target} -F uuid,name,lpar_id,lpar_env",
        f"lssyscfg -r prof {target} -F lpar_name,lpar_id,name",
        (
            f"lshwres -r virtualio --rsubtype eth --level lpar {target} "
            "-F lpar_name,lpar_id,slot_num,mac_addr,port_vlan_id,vswitch"
        ),
    ]
    ssh = AsyncMock(side_effect=iter(native))
    monkeypatch.setattr(script, "run_hmc_command", ssh)

    def run(code, commit=SHA, *, reads=0, listings=0):
        assert script.main(argv) == code
        result = capsys.readouterr()
        outcome = {0: "PASS", 1: "FAIL", 2: "FAIL", 130: "INTERRUPTED"}[code]
        assert not result.err
        assert (
            result.out
            == f"lpar-lifecycle baseline commit={commit} {outcome} cleanup=not-needed\n"
        )
        assert not client.mock_calls
        expected = [
            call(config, cmd, include_stderr=True, max_output_bytes=1 << 20)
            for cmd in commands
        ]
        assert ssh.call_args_list == expected[:reads]
        if code == 2:
            facade.HMCClient.assert_not_called()
        else:
            document.assert_called_once()
            facade.HMCClient.assert_called_once_with(config)
            facade.get_system.assert_awaited_once_with(client, frame)
            facade.HMCClient.return_value.__aexit__.assert_awaited_once()
        for index, method in enumerate((facade.list_lpars, facade.list_vios)):
            if index < listings:
                method.assert_awaited_once_with(client, system)
            else:
                method.assert_not_called()

    return SimpleNamespace(
        argv=argv,
        system=system,
        guest=guest,
        frame=frame,
        git=git,
        profile=profile,
        facade=facade,
        native=native,
        run=run,
    )


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--profile", ""),
        ("--system", " frame"),
        ("--lpar", MIXED),
        ("--system-uuid", INVALID_UUIDS[1]),
        ("--lpar", "bad\nname"),
    ],
)
def test_admission(lab, flag, value):
    lab.argv[lab.argv.index(flag) + 1] = value
    lab.run(2, "unavailable")


@pytest.mark.parametrize(
    "extra",
    [
        [],
        ["--approve-write"],
        ["--approve-read", "--approve-write"],
        ["--approve-read", "--lpar", "other"],
    ],
)
def test_read_approval(lab, extra):
    lab.argv[-1:] = extra
    lab.run(2, "unavailable")


@pytest.mark.parametrize(
    "variable", ["Hmc_Host", "HMC_PROFILE", "SSL_CERT_FILE", "https_proxy", "GIT_DIR"]
)
def test_override(lab, monkeypatch, variable):
    monkeypatch.setenv(variable, "private-detail")
    lab.run(2, "unavailable" if variable == "GIT_DIR" else SHA)


@pytest.mark.parametrize(
    "status,commit", [("?? untracked", SHA), ("", "private-detail")]
)
def test_commit(lab, status, commit):
    lab.git.side_effect = [
        SimpleNamespace(stdout=status),
        SimpleNamespace(stdout=commit),
    ]
    lab.run(2, "unavailable")


def test_foreign_facade(lab):
    lab.facade.__file__ = str(SCRIPT)
    lab.run(2, "unavailable")


@pytest.mark.parametrize("key", ["timeout", "ssh_timeout"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), 0, -1, True])
def test_unbounded_timeout(lab, key, value):
    lab.profile[key] = value
    lab.run(2)


@pytest.mark.parametrize(
    "update",
    [
        {"host": "Wrong.example"},
        {"port": 0},
        {"port": True},
        {"port": 65536},
        {},
        {"verify_ssl": False},
        {"ssh_verify_host_key": False},
        {"user": ""},
    ],
)
def test_profile(lab, update):
    if update:
        lab.profile.update(update)
    else:
        del lab.profile["port"]
    lab.run(2)


@pytest.mark.parametrize(
    "fault", ["missing", "name", "uuid", "duplicate", "wrong-parent", "omission"]
)
@pytest.mark.parametrize("population", ["list_lpars", "list_vios"])
def test_inventory(lab, fault, population):
    method = getattr(lab.facade, population)
    (row,) = method.return_value.entries
    entries = {
        "missing": (),
        "name": (replace(row, name="elsewhere"),),
        "uuid": (replace(row, uuid=lab.system),),
        "duplicate": (row, row),
        "wrong-parent": (replace(row, system_uuid=lab.guest),),
    }
    omissions = (
        (api.UnreadableSystem(lab.frame, lab.system, None, None),)
        if fault == "omission"
        else ()
    )
    method.return_value = api.ResourceListing(entries.get(fault, (row,)), omissions)
    lab.run(1, reads=2, listings=1 if population == "list_lpars" else 2)


@pytest.mark.parametrize("name", ["other", "io"])
def test_occupied_name(lab, name):
    lab.argv[-2] = name
    lab.run(1, reads=2)


@pytest.mark.parametrize("change", [None, {"name": "elsewhere"}, {"uuid": "bad"}])
def test_system(lab, change):
    method = lab.facade.get_system
    method.return_value = replace(method.return_value, **change) if change else None
    lab.run(1)


@pytest.mark.parametrize(
    "index,old,new",
    [
        (0, " frame", " wrong"),
        (0, "AAAAAA1", "CCCCCC1"),
        (1, "vioserver", "other"),
        (1, "io,", "other,"),
        (1, "\n", "\v"),
        (1, "\n", "\r"),
        (1, "\n", "\u2028"),
        (1, "other", " "),
        (1, "other", '"bad'),
    ],
)
def test_rows(lab, index, old, new):
    assert old in lab.native[index]
    lab.native[index] = lab.native[index].replace(old, new)
    lab.run(1, reads=index + 1)


def test_wrong_role(lab):
    lab.native[1] = lab.native[1].replace("aixlinux", "vioserver")
    lab.run(1, reads=2, listings=1)


@pytest.mark.parametrize(
    "field,name,code",
    [('a"b', 'a"b', 1), ('"a,""b"', 'a,"b', 0)],
)
def test_partition_quoting(lab, field, name, code):
    method = lab.facade.list_lpars
    (guest,) = method.return_value.entries
    method.return_value = api.ResourceListing((replace(guest, name=name),), ())
    lab.native[1] = lab.native[1].replace("other", field)
    lab.native[2] = lab.native[2].replace("other", field)
    lab.native[3] = lab.native[3].replace("other", field)
    lab.run(code, reads=2 if code else 4, listings=0 if code else 2)


def test_duplicate_partition_uuid_across_roles(lab):
    method = lab.facade.list_vios
    (vios,) = method.return_value.entries
    lab.native[1] = lab.native[1].replace(vios.uuid, lab.guest)
    method.return_value = api.ResourceListing((replace(vios, uuid=lab.guest),), ())
    lab.run(1, reads=2)


@pytest.mark.parametrize("number", ["07", "7", "0", "missing"])
def test_partition_number(lab, number):
    lab.native[1] = lab.native[1].replace("io,9,", f"io,{number},")
    lab.run(1, reads=2)


@pytest.mark.parametrize("index", range(2))
@pytest.mark.parametrize("suffix", ["", "duplicate", "[stderr]\nprivate-detail"])
def test_incomplete_or_duplicate(lab, index, suffix):
    row = lab.native[index]
    if suffix == "duplicate":
        suffix = row
    lab.native[index] = row + "\n" + suffix if suffix else ""
    lab.run(1, reads=index + 1)


def test_interrupted_listing(lab):
    lab.facade.list_vios.side_effect = asyncio.CancelledError()
    lab.run(130, reads=2, listings=2)


@pytest.mark.parametrize(
    "error,code",
    [(None, 0), (ValueError("private-detail"), 1), (asyncio.CancelledError(), 130)],
)
def test_result(lab, error, code):
    lab.native[1] = lab.native[1].replace("\n", "\r\n") + "\r\n"
    if error:
        lab.native[1] = error
    lab.run(code, reads=2 if error else 4, listings=0 if error else 2)


@pytest.mark.parametrize("index", [2, 3])
@pytest.mark.parametrize(
    "field", ['a"b', '"bad', '"bad"x', '""', " ", " padded", "x,", "x\ry"]
)
def test_control_name(lab, index, field):
    lab.native[index] = lab.native[index].rsplit(",", 1)[0] + "," + field
    lab.run(1, reads=index + 1, listings=2)


@pytest.mark.parametrize("index", [2, 3])
@pytest.mark.parametrize("parent", ["io,7", "other,9", "other,07", "Other,7"])
def test_control_parent(lab, index, parent):
    lab.native[index] = lab.native[index].split("\n")[0].replace("other,7", parent)
    lab.run(1, reads=index + 1, listings=2)


@pytest.mark.parametrize(
    "index,extra",
    [(2, 'other,7,"default"'), (3, "other,7,2,021122334455,11,switch")],
)
def test_control_duplicate(lab, index, extra):
    lab.native[index] += "\n" + extra
    lab.run(1, reads=index + 1, listings=2)


@pytest.mark.parametrize(
    "old,new",
    [
        ("2", "0"),
        ("2", "02"),
        ("2", "65536"),
        ("2", "٢"),
        ("001122aaBBcc", "000000000000"),
        ("001122aaBBcc", "011122334455"),
        ("001122aaBBcc", "001122aaBBcg"),
        ("001122aaBBcc", "001122aaBB"),
        ("10", "0"),
        ("10", "01"),
        ("10", "4095"),
        ("10", "1.0"),
    ],
)
def test_adapter_fields(lab, old, new):
    lab.native[3] = lab.native[3].replace(f",{old},", f",{new},")
    lab.run(1, reads=4, listings=2)


@pytest.mark.parametrize("index", [2, 3])
@pytest.mark.parametrize(
    "bad,code",
    [
        ("", 1),
        ("other,7", 1),
        ("[stderr]\nprivate-detail", 1),
        (ValueError("private-detail"), 1),
        (asyncio.CancelledError(), 130),
    ],
)
def test_control_read(lab, index, bad, code):
    lab.native[index] = bad
    lab.run(code, reads=index + 1, listings=2)


def test_sparse_profiles_and_reused_mac(lab):
    lab.native[2] = "other,7,default"
    lab.native[3] += "\nio,9,1,001122aaBBcc,1,s"
    lab.run(0, reads=4, listings=2)


def test_control_boundaries(lab):
    lab.native[2] += '\r\nother,7,"a,""b"\r\n'
    lab.native[3] += (
        '\nio,9,2,021122334455,1,"a,""b"\nother,7,65535,021122334466,4094,s'
    )
    lab.run(0, reads=4, listings=2)
