"""Two offline labs for the standalone LPAR lifecycle check."""

import asyncio
import datetime
import importlib
import os
import shlex
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import httpx
import pytest
import respx
from conftest import (
    LOGON_RESPONSE,
    assert_no_mutating_requests,
    captured_lpar_entry,
    captured_system_entry,
    live_fixture,
    mock_system_summaries,
)
from lifecycle_fixtures import JOB, JOB_URL, LPAR, OTHER, entry, feed
from resource_uuid_cases import INVALID_UUIDS, MIXED

from hmcpctl import api
from hmcpctl import config as settings
from hmcpctl.documents.common import UOM_NS
from hmcpctl.operations import jobs
from hmcpctl.ssh import lpar, profiles
from hmcpctl.xmlutil import ATOM_NS, WEB_NS

SCRIPT = Path(__file__).parents[2] / "scripts/check_lpar_lifecycle.py"
SHA = "ab" * 20


def report(create, delete, cleanup, commit=SHA, *, attach=None, save=None):
    default = "PASS" if delete != "SKIP" else "SKIP"
    outcomes = [
        ("lpar.create", create),
        ("adapter.add_network", attach or default),
        ("lpar_profile.save_current", save or default),
        ("lpar.delete", delete),
    ]
    return "".join(
        f"lpar-lifecycle {operation} commit={commit} {outcome} cleanup={cleanup}\n"
        for operation, outcome in outcomes
    )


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
    assert result.stdout == report("FAIL", "SKIP", "not-needed", "unavailable")
    assert not result.stderr


def observe(lab, *, guest=None):
    args = lab.script.arguments(lab.argv)
    config = lab.script.configuration(args)

    async def read():
        async with lab.script.ControlClient(
            config, args, STAMP, lab.script.Result()
        ) as client:
            if hasattr(lab, "documents"):
                await lab.script._api_profiles._version(client)
            client.guest = guest
            await lab.script.observe(client, args)

    try:
        asyncio.run(read())
    except asyncio.CancelledError:
        return 130
    except (ValueError, api.HMCError, RuntimeError):
        return 1
    return 0


def inventory_api(frame, system, guest, vios):
    client = MagicMock()
    facade = MagicMock(
        spec_set=[
            "LparResources",
            "LparCreation",
            "HMCClient",
            "get_system",
            "list_lpars",
            "list_vios",
            "__file__",
        ]
    )
    facade.LparResources = api.LparResources
    facade.LparCreation = api.LparCreation
    facade.__file__ = api.__file__
    facade.HMCClient.return_value.__aenter__.return_value = client
    facade.get_system = AsyncMock(
        return_value=api.ResourceSnapshot(system, frame, "operating", {})
    )
    client.memory_limits = []
    client.references = set()

    def observe(hmc, name):
        if facade.get_system.await_count != hmc.omitted:
            hmc.memory_limits.append(131072)
        return facade.get_system.return_value

    facade.get_system.side_effect = observe
    for method, uid, partition in (
        ("list_lpars", guest, "other"),
        ("list_vios", vios, "io"),
    ):
        row = api.ResourceSnapshot(uid, partition, None, {}, system.upper())
        setattr(facade, method, AsyncMock(return_value=api.ResourceListing((row,), ())))
    return facade, client


def lab_arguments(name, frame, system, host):
    argv = ["--profile", name, "--system", frame, "--system-uuid", system]
    argv.extend(
        [
            "--vlan",
            "42",
            "--slot",
            "4",
            "--switch",
            "lab",
            "--switch-id",
            "0",
            "--fresh",
            "saved",
        ]
    )
    argv.extend(["--hmc-host", host, "--caller", "example", "--cpus", "2"])
    argv.extend(
        ["--memory-mib", "131072", "--lpar", name + "-guest", "--approve-write"]
    )
    return argv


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
    argv = lab_arguments(name, frame, system, host)
    git = MagicMock()
    git.side_effect = [SimpleNamespace(stdout=""), SimpleNamespace(stdout=SHA)]
    monkeypatch.setattr(script.subprocess, "run", git)
    profile = config.model_dump(exclude_unset=True)
    document = MagicMock(return_value={"profiles": {name: profile}})
    monkeypatch.setattr(settings, "resolve_config_path", lambda: Path("synthetic.toml"))
    monkeypatch.setattr(settings, "_read_config_document", document)
    facade, client = inventory_api(frame, system, guest, vios)
    monkeypatch.setattr(script, "api", facade)
    client.config = config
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

    def run(code, commit=SHA, *, reads=0, listings=0, omitted=None):
        monkeypatch.setattr(script, "ControlClient", facade.HMCClient)
        client.omitted = omitted
        if code == 2:
            assert script.main(argv) == code
            result = capsys.readouterr()
            assert not result.err
            assert result.out == report("FAIL", "SKIP", "not-needed", commit)
        else:
            assert observe(SimpleNamespace(script=script, argv=argv)) == code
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
            facade.HMCClient.assert_called_once_with(
                config, script.arguments(argv), STAMP, script.Result()
            )
            assert facade.get_system.await_args_list == [call(client, frame)] * (
                omitted or (2 if reads else 1)
            )
            facade.HMCClient.return_value.__aexit__.assert_awaited_once()
        for index, method in enumerate((facade.list_lpars, facade.list_vios)):
            if index < listings:
                method.assert_awaited_once_with(client, system)
            else:
                method.assert_not_called()

    return SimpleNamespace(
        script=script,
        vios=vios,
        commands=commands,
        ssh=ssh,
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
        ["--approve-write", "--approve-write"],
        ["--approve-read", "--approve-write"],
        ["--approve-read", "--lpar", "other"],
    ],
)
def test_write_approval(lab, extra):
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


STAMP = "[hmcpctl owner:hmcpctl created:2026-01-01] [caller example]"


SAVED_NIC = """<IOConfigurationInstance><ProfileVirtualIOAdapters>
<ProfileVirtualIOAdapterSubclass><ProfileClientNetworkAdapter>
<VirtualSlotNumber>4</VirtualSlotNumber><MaCAddressValue>001122334455</MaCAddressValue>
<PortVLANID>42</PortVLANID><VirtualSwitchID>0</VirtualSwitchID>
</ProfileClientNetworkAdapter></ProfileVirtualIOAdapterSubclass>
</ProfileVirtualIOAdapters></IOConfigurationInstance>"""


def control_documents(lab):
    def feed(body):
        return f'<feed xmlns="{ATOM_NS}">{body}</feed>'

    base = f"https://{lab.profile['host']}:443"
    root = "/rest/api/uom"
    system = f"{root}/ManagedSystem/{lab.system}"
    guest = f"{root}/LogicalPartition/{lab.guest}"
    profiles = guest + "/LogicalPartitionProfile"
    profile = lab.guest.replace("2-", "4-", 1)
    member = f"{profiles}/{profile}"
    console = f"{base}{root}/ManagementConsole/{lab.vios}"
    extra = f"""
        <AssociatedPartitionProfile href="{base}{member}" rel="related"/>
        <PartitionProfiles><link rel="related" href="{base}{member}"/></PartitionProfiles>
        <PartitionUUID>{lab.guest}</PartitionUUID><PartitionID>7</PartitionID>
        <AssociatedManagedSystem rel="related" href="{base}{system}"/>
        <Description ksv="V1_0">{STAMP}</Description><PartitionType>AIX/Linux</PartitionType>
        <DefaultProfileName>default</DefaultProfileName>
        <IsOperationInProgress>false</IsOperationInProgress>
        <ClientNetworkAdapters/>"""
    partition = captured_lpar_entry(lab.guest, "other").replace(
        "</LogicalPartition>", extra + "</LogicalPartition>"
    )
    profile_entry = f"""<entry xmlns="{ATOM_NS}"><id>{profile}</id>
        <link rel="MANAGEMENT_CONSOLE" href="{console}"/><content>
        <LogicalPartitionProfile xmlns="{UOM_NS}">
        <Metadata><Atom><AtomID>{profile}</AtomID><AtomCreated>123</AtomCreated></Atom></Metadata>
        <ProfileName>default</ProfileName><SettingID>17</SettingID>
        <AssociatedPartition href="{base}{system}/LogicalPartition/{lab.guest}"/>
        </LogicalPartitionProfile></content></entry>"""
    vios = captured_lpar_entry(lab.vios, "io").replace(
        "LogicalPartition", "VirtualIOServer"
    )
    return {
        "console": (
            root + "/ManagementConsole",
            feed(entry("ManagementConsole", lab.vios, VERSION)),
        ),
        "system": (system, feed(captured_system_entry(lab.system, lab.frame))),
        "list": (system + "/LogicalPartition", feed(partition)),
        "io": (system + "/VirtualIOServer", feed(vios)),
        "guest": (guest, feed(partition)),
        "profiles": (profiles, feed(profile_entry)),
        "member": (member, profile_entry),
        "network": (guest + "/ClientNetworkAdapter", feed("")),
    }


def mock_session(router):
    router.put("/rest/api/web/Logon").respond(200, text=LOGON_RESPONSE)
    router.delete("/rest/api/web/Logon").respond(204)


def mock_observations(router, lab, systems, inventories):
    summary = mock_system_summaries(router, (lab.system, lab.frame, lab.system_state))
    if hasattr(lab, "summaries"):
        rows = [
            {
                "UUID": uid,
                "SystemName": lab.frame,
                "State": state,
                "StateDetail": "",
            }
            for uid, state in lab.summaries
        ]
        summary.mock(side_effect=[httpx.Response(200, json=[row]) for row in rows])
    for name, (route, body) in lab.documents.items():
        if name == "system" and systems is not None:
            router.get(route).mock(side_effect=systems)
        elif name == "list" and inventories is not None:
            router.get(route).mock(
                side_effect=[httpx.Response(200, text=doc) for doc in inventories]
            )
        else:
            router.get(route).respond(200, text=body)


@pytest.fixture
def control(lab, monkeypatch, capsys):
    monkeypatch.setattr(lab.script, "api", api)
    lab.argv[-2] = "other"
    lab.selected = lab.guest
    lab.native[3] = "io,9,2,001122aaBBcc,10,ETHERNET0"
    lab.native.insert(2, f"{lab.guest},other,7,aixlinux,Not Activated,default,{STAMP}")
    lab.commands.insert(
        2,
        f"lssyscfg -r lpar -m {shlex.quote(lab.frame)} --filter lpar_ids=7 "
        "-F uuid,name,lpar_id,lpar_env,state,default_profile,description",
    )
    documents = control_documents(lab)
    lab.system_state = "operating"

    def run(
        code,
        target=None,
        *,
        inventories=None,
        listing_count=None,
        systems=None,
        count=None,
    ):
        base = f"https://{lab.profile['host']}:443"
        with respx.mock(base_url=base, assert_all_called=False) as router:
            mock_session(router)
            mock_observations(router, lab, systems, inventories)
            alternate = router.get(f"/rest/api/uom/ManagedSystem/{lab.guest}").respond(
                404
            )
            assert observe(lab, guest=lab.selected) == code
            assert_no_mutating_requests(router)
            assert bool(router.calls) == (code != 2)
            paths = [c.request.url.path for c in router.calls]
            observed = set(paths)
            if count is not None:
                assert lab.ssh.called == (code == 0)
                assert not alternate.called
                assert router.calls.last.request.method == "DELETE"
                assert not any("/search/" in path for path in paths)
                assert paths.count(documents["system"][0]) == count
            if target:
                assert documents[target][0] in observed
            if listing_count is not None:
                assert paths.count(documents["list"][0]) == listing_count
            if not code:
                assert {path for path, _ in documents.values()} <= observed
                assert [c.args[1] for c in lab.ssh.call_args_list] == lab.commands
        assert capsys.readouterr() == ("", "")

    lab.check = run
    lab.documents = documents
    return lab


def test_control(control):
    control.check(0)


def test_control_parent_metadata(control):
    path, xml = control.documents["member"]
    extra = f"""<SystemName ksv="V1_0">{control.frame}</SystemName>
        <SystemUUID>{control.system.upper()}</SystemUUID>
        <PartitionUUID kxe="false">{control.guest.upper()}</PartitionUUID>
        <PartitionName kb="ROR">other</PartitionName><PartitionID>7</PartitionID>
        <AssociatedManagedSystem rel="related"
            href="/rest/api/uom/ManagedSystem/{control.system}"/>"""
    control.documents["member"] = (
        path,
        xml.replace("<ProfileName>", extra + "<ProfileName>"),
    )
    control.check(0)


@pytest.mark.parametrize(
    "tail",
    [
        ["--lpar", "free"],
        ["--control-lpar", "other"],
        ["--control-uuid", MIXED],
        ["--control-lpar", "other", "--control-uuid", INVALID_UUIDS[0]],
        ["--control-lpar", MIXED, "--control-uuid", MIXED],
    ],
)
def test_control_selectors(control, tail):
    control.argv.extend(tail)
    assert control.script.main(control.argv) == 2
    control.ssh.assert_not_called()


def test_control_wrong_uuid(control):
    control.selected = control.vios
    control.check(1)


@pytest.mark.parametrize(
    "index,old,new",
    [
        (2, "Not Activated", "Running"),
        (2, "owner:hmcpctl", "owner:other"),
        (2, "7", "8"),
        (2, "other", "new"),
        (2, "default", "saved"),
        (2, STAMP, STAMP + " " + STAMP),
        (3, "other,7,default", "other,7,saved"),
        (3, "default", "default\nother,7,more"),
        (4, "io,9", "other,7"),
    ],
)
def test_control_native(control, index, old, new):
    control.native[index] = control.native[index].replace(old, new)
    control.check(1)


def test_control_interrupt(control):
    control.native[2] = asyncio.CancelledError("private")
    control.check(130)


@pytest.mark.parametrize(
    "target,old,new",
    [
        ("guest", ">7</PartitionID>", "><text>7</text><other>8</other></PartitionID>"),
        ("list", ">7</PartitionID>", "><text>7</text><other>8</other></PartitionID>"),
        ("guest", "</PartitionID>", "</PartitionID><PartitionID>7</PartitionID>"),
        ("guest", "<PartitionID>", '<PartitionID text="8">'),
        ("guest", "AIX/Linux", "<text>AIX/Linux</text><other>IBM i</other>"),
        ("guest", "owner:hmcpctl", "owner:other"),
        ("guest", "not activated", "running"),
        ("guest", ">false<", ">true<"),
        ("guest", "<IsOperationInProgress>", '<IsOperationInProgress value="true">'),
        ("system", "<SystemName>", '<SystemName value="other">'),
        ("guest", "<ClientNetworkAdapters/>", "<VirtualNICDedicated/>"),
        (
            "guest",
            "<ClientNetworkAdapters/>",
            "<AssociatedTrunkAdapters><link/></AssociatedTrunkAdapters>",
        ),
        ("member", "<ProfileName>", "<ProfileSRIOVEthernetLogicalPort/><ProfileName>"),
        ("profiles", "<ProfileName>", "<ProfileSRIOVRoCELogicalPort/><ProfileName>"),
        ("member", "<ProfileName>", "<HostEthernetAdapterLogicalPort/><ProfileName>"),
        (
            "member",
            "<LogicalPartitionProfile ",
            '<LogicalPartitionProfile ClientNetworkAdapters="1" ',
        ),
        ("list", "<PartitionID>", "<SystemName>different</SystemName><PartitionID>"),
        ("guest", "<PartitionID>", "<PartitionID>8</PartitionID><PartitionID>"),
        ("member", "<ProfileName>", '<ProfileName value="other">'),
        ("profiles", "<SettingID>", '<SettingID value="18">'),
        ("profiles", ">123<", ">456<"),
        ("profiles", "<SettingID>", "<itemsPerPage>0</itemsPerPage><SettingID>"),
        ("member", "<AssociatedPartition ", '<AssociatedPartition rel="next" '),
        (
            "guest",
            "<AssociatedManagedSystem rel=",
            '<AssociatedManagedSystem value="other" rel=',
        ),
        (
            "member",
            "<ProfileName>",
            "<ClientNetworkAdapters><link/></ClientNetworkAdapters><ProfileName>",
        ),
        ("network", "</feed>", "<itemsPerPage>bad</itemsPerPage></feed>"),
        ("guest", ">7<", ">9<"),
        ("io", "</PartitionState>", "</PartitionState><PartitionID>7</PartitionID>"),
        ("profiles", "<AtomID>", '<AtomID value="other">'),
        ("profiles", "<AtomCreated>", '<AtomCreated value="other">'),
        ("guest", "<PartitionUUID>", '<PartitionUUID value="other">'),
        (
            "guest",
            "<ClientNetworkAdapters/>",
            "<ClientNetworkAdapters><link/></ClientNetworkAdapters>",
        ),
        ("guest", "/LogicalPartitionProfile/", "/LogicalPartitionProfile/bad"),
        ("guest", "/ManagedSystem/", "/ManagedSystem/bad"),
        ("profiles", "/ManagedSystem/", "/ManagedSystem/bad"),
        ("member", "/LogicalPartition/", "/LogicalPartition/bad"),
        ("profiles", ">default<", ">other<"),
        ("profiles", ">17<", ">18<"),
        ("member", "<SettingID>17</SettingID>", ""),
        ("profiles", "</SettingID>", "</SettingID><SettingID>17</SettingID>"),
        ("profiles", "MANAGEMENT_CONSOLE", "next"),
        ("profiles", "</feed>", "<itemsPerPage>0</itemsPerPage></feed>"),
        ("profiles", "</feed>", "<itemsPerPage>-1</itemsPerPage></feed>"),
        ("profiles", "</feed>", "<startIndex>2</startIndex></feed>"),
        ("profiles", "</feed>", "<totalResults>2</totalResults></feed>"),
        ("profiles", "</feed>", '<link rel="next" href="/other"/></feed>'),
        ("network", "</feed>", "<totalResults>1</totalResults></feed>"),
        ("network", "</feed>", "<entry/></feed>"),
        ("network", "</feed>", '<link rel="SELF" href="/other"/></feed>'),
    ],
)
def test_control_xml(control, target, old, new):
    path, xml = control.documents[target]
    assert old in xml
    control.documents[target] = (path, xml.replace(old, new))
    control.check(1, target)


@pytest.mark.parametrize(
    "target,field",
    [
        ("guest", "<SystemName value='other'>{frame}</SystemName>"),
        ("guest", "<SystemUUID>{vios}</SystemUUID>"),
        ("profiles", "<PartitionUUID>{vios}</PartitionUUID>"),
        ("member", "<PartitionID>8</PartitionID>"),
        ("member", "<PartitionName>io</PartitionName>"),
        (
            "member",
            '<AssociatedManagedSystem rel="related" href="/rest/api/uom/ManagedSystem/{vios}"/>',
        ),
    ],
)
def test_control_conflicting_parent(control, target, field):
    path, xml = control.documents[target]
    end = "</LogicalPartition>" if target == "guest" else "</LogicalPartitionProfile>"
    extra = field.format(frame=control.frame, vios=control.vios)
    control.documents[target] = (path, xml.replace(end, extra + end))
    control.check(1, target)


@pytest.mark.parametrize("target", ["profiles", "member"])
@pytest.mark.parametrize(
    "kind",
    [
        "ProfileClientNetworkAdapter",
        "ProfileTrunkAdapter",
        "ProfileVirtualNICDedicated",
        "ProfileVirtualNICShared",
    ],
)
def test_control_saved_network(control, target, kind):
    path, xml = control.documents[target]
    saved = SAVED_NIC.replace("ProfileClientNetworkAdapter", kind)
    assert kind in saved
    control.documents[target] = (
        path,
        xml.replace("<ProfileName>", saved + "<ProfileName>"),
    )
    control.check(1, target)


@pytest.mark.parametrize("read", [2, 3])
@pytest.mark.parametrize("change", ["reordered", "missing", "duplicate"])
def test_repeated_inventory(control, read, change):
    uid = control.guest.replace("2-", "5-", 1)
    control.native[1] += f"\n{uid},additional,10,aixlinux"
    control.native[3] += "\nadditional,10,default"
    sibling = captured_lpar_entry(uid, "additional")
    guest = control.documents["list"][1].partition(">")[2].removesuffix("</feed>")

    def feed(*entries):
        count = f"<totalResults>{len(entries)}</totalResults>"
        return f'<feed xmlns="{ATOM_NS}">{count}{"".join(entries)}</feed>'

    replies = [feed(guest, sibling)] * 3
    replies[read - 1] = {
        "reordered": feed(sibling, guest),
        "missing": feed(guest),
        "duplicate": feed(guest, sibling, sibling),
    }[change]
    passed = change == "reordered"
    control.check(
        0 if passed else 1, inventories=replies, listing_count=3 if passed else read
    )


def test_control_empty_system_detail(control):
    path, _ = control.documents["system"]
    control.documents["system"] = (path, f'<feed xmlns="{ATOM_NS}"/>')
    control.check(1, "system")


def test_control_sparse_system(control):
    control.system_state = "no connection"
    control.check(1)


def test_control_nonempty_network(control):
    path, xml = control.documents["network"]
    adapter = f"""<entry><id>{control.vios}</id><content>
    <ClientNetworkAdapter xmlns="{UOM_NS}">
    <MACAddress>001122334455</MACAddress><PortVLANID>42</PortVLANID>
    <VirtualSlotNumber>4</VirtualSlotNumber><VirtualSwitchID>0</VirtualSwitchID>
    </ClientNetworkAdapter></content></entry>"""
    control.documents["network"] = (path, xml.replace("</feed>", adapter + "</feed>"))
    control.check(1, "network")


def test_control_missing_payload(control):
    path, _ = control.documents["guest"]
    control.documents["guest"] = (path, "")
    control.check(1, "guest")


@pytest.mark.parametrize("target", ["profiles", "member"])
@pytest.mark.parametrize(
    "extra",
    [
        "",
        "<ProfileType>FULL_SYSTEM_LPAR_PROFILE_TYPE</ProfileType>",
        "<ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>" * 2,
        "<ProfileType value='other'>REG_LPAR_PROFILE_TYPE</ProfileType>",
    ],
)
def test_profile_identity(control, target, extra):
    for key in ("profiles", "member"):
        path, xml = control.documents[key]
        field = (
            extra
            if key == target
            else "<ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>"
        )
        control.documents[key] = (
            path,
            xml.replace("<ProfileName>", field + "<ProfileName>"),
        )
    control.check(1, target)


@pytest.mark.parametrize("target", ["list", "guest", "profiles", "member"])
@pytest.mark.parametrize(
    "conflict",
    [
        f'<id xmlns="{ATOM_NS}">00000000-1111-4111-8111-111111111111</id>',
        "<Extra><ProfileName>other</ProfileName></Extra>",
        "<LogicalPartition><PartitionID>9</PartitionID></LogicalPartition>",
        "<LogicalPartitionProfile><ProfileName>other</ProfileName></LogicalPartitionProfile>",
        "<Extra><PartitionState>running</PartitionState></Extra>",
    ],
)
def test_placement(control, target, conflict):
    path, xml = control.documents[target]
    marker = "<PartitionID>" if target in ("list", "guest") else "<ProfileName>"
    assert marker in xml
    control.documents[target] = path, xml.replace(marker, conflict + marker)
    control.check(1, target)


def test_captured_profile(control):
    fixture = (
        SCRIPT.parents[1]
        / "tests/fixtures/partition_profile_contract/normalized-profile.xml"
    )
    body = fixture.read_text().replace(
        "https://hmc.test:12443", f"https://{control.profile['host']}:443"
    )
    member = control.documents["member"][0]
    for i, uid in enumerate(
        (member.split("/")[-1], control.system, control.guest, control.vios), 1
    ):
        body = body.replace(f"00000000-0000-4000-8000-{i:012d}", uid)
    body = body.replace(">base<", ">default<")
    feed = f'<feed xmlns="{ATOM_NS}">{body}</feed>'
    control.documents["profiles"] = control.documents["profiles"][0], feed
    control.documents["member"] = member, body
    control.check(0)


BOUND = "<ConfigurableSystemMemory>131072</ConfigurableSystemMemory>"
DRIFT = BOUND.replace("131072", "131073")


@pytest.mark.parametrize("unused", [False, True])
@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    "old,new",
    [
        ("", ""),
        ("sparse", ""),
        ("reassigned", ""),
        ("fallback", ""),
        ("empty", ""),
        ("<id>urn:uuid:{system}</id>", ""),
        (
            'href="{path}/LogicalPartition/',
            'href="{path}/ManagedSystem/{guest}/LogicalPartition/',
        ),
        ("<AtomID>{upper}</AtomID>", "<AtomID>{guest}</AtomID>"),
        ("<SystemUUID>{system}", "<SystemUUID>{guest}"),
        ("urn:uuid:{system}", "urn:uuid:{guest}"),
        ('rel="SELF" href="{path}"', 'rel="SELF" href="{other}"'),
        ('href="{path}"', 'href="{other}/../{system}"'),
        (
            'href="{path}/LogicalPartition/',
            'href="{other}/../{system}/LogicalPartition/',
        ),
        ('href="{path}/LogicalPartition/', 'href="{other}/LogicalPartition/'),
        ("{frame}</SystemName>", "wrong</SystemName>"),
        ("<State>operating</State>", ""),
        ("<State>", "<IsOperationInProgress>true</IsOperationInProgress><State>"),
        ("<entry>", "<entry><id>{system}</id>"),
        ("<AtomID>{upper}</AtomID>", "<AtomID> </AtomID>"),
        ("<State>operating", "<State>standby"),
        ("<State>", '<State value="wrong">'),
        ("<State>", "<Extra><State>operating</State></Extra><State>"),
        (BOUND, ""),
        (BOUND, "<ConfigurableSystemMemory/>"),
        (BOUND, BOUND * 2),
        (BOUND, BOUND + " KiB"),
        (BOUND, DRIFT),
        (BOUND, BOUND.replace("131072", "0")),
        (BOUND, BOUND.replace("131072", "-1")),
        (BOUND, BOUND.replace("131072", "1_024")),
        (BOUND, BOUND.replace("131072", "<text>131072</text>")),
        (BOUND, BOUND.replace(">", ' value="1">', 1)),
        ("<State>", BOUND + "<State>"),
    ],
)
def test_system_samples(control, unused, index, old, new):
    lab = control
    if unused:
        lab.argv[-2] = "free"
        lab.selected = None
        del lab.native[2], lab.commands[2]
        for key in ("guest", "profiles", "member", "network"):
            del lab.documents[key]
    path, body = lab.documents["system"]
    other = path.replace(lab.system, lab.guest)
    upper = lab.system.upper()
    body = body.replace("<content ", f'<link rel="SELF" href="{path}"/><content ')
    body = body.replace("<Atom/>", f"<Atom><AtomID>{upper}</AtomID></Atom>", 1)
    extra = f"<SystemUUID>{lab.system}</SystemUUID><AssociatedLogicalPartitions>"
    extra += f'<link rel="related" href="{path}/LogicalPartition/{lab.guest}"/>'
    body = body.replace("<State>", extra + "</AssociatedLogicalPartitions><State>")
    fields = {
        "system": lab.system,
        "frame": lab.frame,
        "guest": lab.guest,
        "path": path,
        "other": other,
        "upper": upper,
    }
    old, new = old.format(**fields), new.format(**fields)
    replies = [httpx.Response(200, text=body) for _ in range(2)]
    summaries = {
        "sparse": (lab.system, "no connection"),
        "reassigned": (lab.guest, "operating"),
    }
    if old in summaries:
        lab.summaries = [(lab.system, "operating")] * index + [summaries[old]]
    elif old == "fallback":
        replies[index] = httpx.Response(500, text="Nested path contains null property")
    elif old == "empty":
        replies[index] = httpx.Response(204)
    elif old:
        assert body.count(old) == 1
        replies[index] = httpx.Response(200, text=body.replace(old, new, 1))
    count = index if old in summaries else index + 1
    if not old or new == DRIFT:
        count = 2
    lab.check(int(bool(old)), systems=replies, count=count)


@pytest.mark.parametrize("conflict", [False, True])
def test_system_capture(control, conflict):
    record = live_fixture("rest-ms-entry-mtms-pair")
    path, body = record["path"], record["body"]
    uid = path.split("/")[-1]
    if conflict:
        assert body.count(f"<AtomID>{uid}</AtomID>") == 1
        body = body.replace(f"<AtomID>{uid}", f"<AtomID>{MIXED}", 1)
    args = SimpleNamespace(
        system="sys-R1",
        switch_id=0,
        switch="lab",
        system_uuid=uid,
        lpar="unused",
        memory_mib=4096,
    )
    config = api.HMCConfig.from_mapping(dict(control.profile, host="hmc.test"))

    async def read():
        async with control.script.ControlClient(
            config, args, STAMP, control.script.Result()
        ) as client:
            await control.script._api_profiles._version(client)
            await client.check_switch()
            return await client.get_managed_system(uid)

    with respx.mock(base_url="https://hmc.test:443") as router:
        mock_session(router)
        router.get(path).respond(200, text=body)
        console = "00000011-abcd-4ef0-8abc-000000000011"
        router.get("/rest/api/uom/ManagementConsole").respond(
            200, text=feed(entry("ManagementConsole", console, VERSION))
        )
        switches = [
            entry(
                "VirtualSwitch",
                f"0000001{i + 8}-abcd-4ef0-8abc-00000000001{i + 8}",
                f"<SwitchID>{i}</SwitchID><SwitchName>{name}</SwitchName>",
            )
            for i, name in enumerate(("lab", "other"))
        ]
        router.get(path + "/VirtualSwitch").respond(200, text=feed(*switches))
        if conflict:
            with pytest.raises(ValueError):
                asyncio.run(read())
        else:
            assert asyncio.run(read())
        assert_no_mutating_requests(router)


@pytest.mark.parametrize("position", [1, 2])
def test_missing_detail(lab, position):
    lab.run(1, omitted=position)


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--lpar", "scratch,one"),
        ("--caller", "bad token"),
        ("--caller", "a" * 64),
        ("--slot", "65536"),
        ("--vlan", "4095"),
        ("--vlan", "0"),
        ("--switch-id", "65536"),
        ("--switch-id", "-1"),
        ("--fresh", ""),
        ("--fresh", "a" * 32),
        ("--switch", " lab"),
        ("--cpus", "-1"),
        ("--cpus", "1.5"),
        ("--memory-mib", "0"),
        ("--memory-mib", "９"),
    ],
)
def test_write_arguments(lab, flag, value):
    if len(value) == 64:
        lab.profile["agent_id"] = "a" * 35
    lab.argv[lab.argv.index(flag) + 1] = value
    lab.run(2, SHA if flag in {"--lpar", "--caller"} else "unavailable")


def test_longest_fresh_name(lab):
    lab.argv[lab.argv.index("--fresh") + 1] = "a" * 31
    assert lab.script.arguments(lab.argv).fresh == "a" * 31


class Day(datetime.date):
    @classmethod
    def today(cls):
        return cls(2026, 1, 1)


def changed(body, old, new):
    assert old in body
    return body.replace(old, new, 1)


def system_reads(lab, fault):
    _, body = lab.documents["system"]
    key = lab.system.upper()
    body = changed(body, "<Atom/>", f"<Atom><AtomID>{key}</AtomID></Atom>")
    third = {
        "atom": changed(body, f"<AtomID>{key}", f"<AtomID>{lab.guest}"),
        "missing": changed(body, BOUND, ""),
        "drift": changed(body, BOUND, DRIFT),
    }.get(fault, body)
    return [httpx.Response(200, text=doc) for doc in (body, body, third, *([body] * 8))]


async def interrupted():
    yield b"partial"
    raise asyncio.CancelledError("private")


def create_reply(lab, fault):
    _, data = lab.documents["guest"]
    data = changed(data, f'<Description ksv="V1_0">{STAMP}</Description>', "")
    if fault == "refused":
        return httpx.Response(406)
    if fault == "refused length":
        return httpx.Response(406, headers={"Content-Length": "999999999"})
    if fault == "unmarshal":
        return httpx.Response(400, text="REST0001")
    if fault == "lost put":
        return httpx.ReadTimeout("private")
    if fault == "interrupt put":
        return httpx.Response(201, content=interrupted())
    if fault == "async":
        return httpx.Response(202)
    data = {
        "empty": "",
        "reused": data.replace(lab.guest, lab.vios),
        "parent": data.replace(lab.system, lab.vios),
        "port": data.replace(":443", ":4433"),
        "identity": changed(data, "<PartitionUUID>", "<PartitionUUID>bad"),
        "wrong ID": changed(data, ">7</PartitionID>", ">8</PartitionID>"),
        "active": changed(data, "not activated", "running"),
        "child": changed(
            data, "/LogicalPartition/" + lab.guest, "/LogicalPartition/" + lab.vios
        ),
        "other name": changed(data, ">other<", ">different<"),
    }.get(fault, data)
    return httpx.Response(201, text=data)


def observations(lab, fault):
    listing = lab.documents["list"][1]
    empty = f'<feed xmlns="{ATOM_NS}"></feed>'
    if hasattr(lab, "control_entry"):
        listing = changed(listing, "</feed>", lab.control_entry + "</feed>")
        empty = changed(empty, "</feed>", lab.control_entry + "</feed>")
    first = listing
    if fault == "early ID":
        first = changed(listing, ">7</PartitionID>", ">8</PartitionID>")
    if fault == "early stamp":
        first = changed(listing, STAMP, STAMP.replace("example", "wrong"))
    return [empty, empty, first, *([listing] * 5), empty]


def restored_controls(base, profiles_text, fault):
    after = base.copy()
    after[2] = "io,9,saved\nio,9,default"
    if fault == "drift after":
        after[3] = changed(after[3], "ETHERNET0", "other")
    if fault == "leftover":
        after[2] = profiles_text
    if fault == "leftover mac":
        after[3] += "\nio,9,4,0211223344aa,42,lab"
    if fault == "leftover saved":
        after[2] += "\nother,7,saved"
    return after


def native_replies(lab, fault):
    system, guests, detail, profiles_text, eth = lab.native
    io = guests.splitlines()[1]
    saved = "io,9,saved"
    base = [system, io, "io,9,default\n" + saved, eth]
    new = [system, guests, detail, saved + "\n" + profiles_text, eth]
    if fault == "active native":
        new[2] = detail.replace("Not Activated", "Running")
    if fault == "drift before":
        new[4] = eth + "\nio,9,5,021122334455,42,s"
    before_stamp = (
        guests
        if fault != "native mismatch"
        else changed(guests, lab.guest.upper(), lab.system)
    )
    if fault == "interrupt verify":
        return [*base, before_stamp, asyncio.CancelledError("private")]
    added = new.copy()
    added[4] += "\nother,7,4,0211223344aa,42,lab"
    fresh = added.copy()
    fresh[3] += "\nother,7,saved"
    after = restored_controls(base, profiles_text, fault)
    replies = [*base, before_stamp, *new, *added, *fresh, *after]
    if isinstance(fault, tuple):
        index, old, replacement = fault
        replies[index] = changed(replies[index], old, replacement)
    if fault == "lost attach":
        replies = [*base, before_stamp, *new, *added[1:]]
    if fault == "lost save":
        replies = [*base, before_stamp, *new, *added, *fresh[1:]]
    return replies


def owner_reply(fault):
    return {
        "wrong caller": STAMP.replace("example", "different"),
        "wrong date": STAMP.replace("01-01", "01-02"),
        "extra": STAMP + "\n\n",
        "padded": STAMP + " ",
        "lf": STAMP + "\n",
        "bare": STAMP,
    }.get(fault, STAMP + "\r\n")


CPU = """<ProcessorAttributes><HasDedicatedProcessors>true</HasDedicatedProcessors>
<SharingMode>keep idle procs</SharingMode><DedicatedProcessorConfiguration>
<MinimumProcessors>2</MinimumProcessors><DesiredProcessors>2</DesiredProcessors>
<MaximumProcessors>2</MaximumProcessors></DedicatedProcessorConfiguration></ProcessorAttributes>"""
MEMORY = """<ProfileMemory><MinimumMemory>131072</MinimumMemory>
<DesiredMemory>131072</DesiredMemory><MaximumMemory>131072</MaximumMemory></ProfileMemory>"""
NIC = """<VirtualSlotNumber>4</VirtualSlotNumber><LocalPartitionID>7</LocalPartitionID>
<MACAddress>0211223344AA</MACAddress><PortVLANID>42</PortVLANID>
<VirtualSwitchID>0</VirtualSwitchID><TaggedVLANSupported>false</TaggedVLANSupported>"""
SAVED_NIC_FIELDS = NIC.replace("MACAddress", "MaCAddressValue").replace(
    "TaggedVLANSupported", "IsTaggedVLANSupported"
)
IO = f"""<IOConfigurationInstance><ProfileVirtualIOAdapters>
<ProfileVirtualIOAdapterSubclass>
<ProfileClientNetworkAdapter>{SAVED_NIC_FIELDS}</ProfileClientNetworkAdapter>
</ProfileVirtualIOAdapterSubclass></ProfileVirtualIOAdapters></IOConfigurationInstance>"""
VERSION = """<VersionInfo><Version>10</Version><Release>3</Release>
<ServicePackName>1060</ServicePackName></VersionInfo>"""


def job_reply(lab):
    echo = f"""<TimeStarted>100</TimeStarted><TimeCompleted>101</TimeCompleted>
<RequestURL href="LogicalPartition/{lab.guest}/do/SaveCurrentConfig"/>
<TargetUuid>{lab.guest}</TargetUuid>
<JobRequestInstance><RequestedOperation><OperationName>SaveCurrentConfig</OperationName>
<GroupName>LogicalPartition</GroupName></RequestedOperation><JobParameters><JobParameter>
<ParameterName>PartitionProfileName</ParameterName><ParameterValue>saved</ParameterValue>
</JobParameter></JobParameters></JobRequestInstance>"""
    results = (
        "<Results>"
        + "".join(
            f"<JobParameter><ParameterName>{k}</ParameterName>"
            f"<ParameterValue>{v}</ParameterValue></JobParameter>"
            for k, v in (("returnCode", "0"), ("result", ""), ("detailedStatus", ""))
        )
        + "</Results>"
    )
    return feed(
        changed(
            JOB.replace("RUNNING", "COMPLETED_OK"),
            "</JobResponse>",
            echo + results + "</JobResponse>",
        )
    )


def saved_uuid(original):
    return changed(original, "4-", "6-")


def cycle_documents(lab, *, saved_io):
    docs = lab.documents
    for key in ("list", "guest"):
        path, body = docs[key]
        prefix, start, rest = body.partition("<PartitionMemoryConfiguration>")
        suffix = rest.partition("</PartitionProcessorConfiguration>")[2]
        assert start and suffix
        resources = MEMORY.replace("ProfileMemory", "PartitionMemoryConfiguration")
        resources += CPU.replace(
            "ProcessorAttributes", "PartitionProcessorConfiguration"
        )
        docs[key] = path, prefix + resources + suffix
    profile_path, default = docs["member"]
    original = profile_path.split("/")[-1]
    saved = saved_uuid(original)
    fresh = (
        default.replace(CPU + MEMORY, "")
        .replace(original, saved)
        .replace(">default<", ">saved<")
        .replace(">17<", ">18<")
    )
    fresh = changed(
        fresh,
        "</LogicalPartitionProfile>",
        "<ProfileType>REG_LPAR_PROFILE_TYPE</ProfileType>"
        + CPU
        + MEMORY
        + saved_io
        + "</LogicalPartitionProfile>",
    )
    docs["fresh"] = profile_path.replace(original, saved), fresh
    docs["switch"] = (
        docs["system"][0] + "/VirtualSwitch",
        feed(
            entry(
                "VirtualSwitch",
                original.replace("4-", "5-", 1),
                "<SwitchID>0</SwitchID><SwitchName>lab</SwitchName>",
            )
        ),
    )
    docs["job"] = JOB_URL, job_reply(lab)
    docs["scsi"] = docs["guest"][0] + "/VirtualSCSIClientAdapter", feed()
    lab.adapter = original.replace("4-", "7-", 1)
    lab.card = entry("ClientNetworkAdapter", lab.adapter, NIC)


def with_children(lab, body, *, saved):
    root = f"https://{lab.profile['host']}:443"
    path = lab.documents["network"][0] + "/" + lab.adapter
    links = (
        f'<ClientNetworkAdapters><link rel="related" href="{root}{path}"/>'
        + "</ClientNetworkAdapters>"
    )
    body = changed(body, "<ClientNetworkAdapters/>", links)
    if saved:
        link = f'<link rel="related" href="{root}{lab.documents["fresh"][0]}"/>'
        body = changed(body, "</PartitionProfiles>", link + "</PartitionProfiles>")
    return body


def child_routes(router, lab, fault):
    paths = lab.documents
    completed = paths["job"][1]
    running = feed(JOB)
    lab.job = router.get(JOB_URL).mock(
        side_effect=[
            httpx.Response(200, text=doc) for doc in (running, completed, completed)
        ]
    )
    eth, empty = paths["network"]
    attach = httpx.Response(201, text=lab.card)
    save = httpx.Response(202, text=completed if fault == "completed ack" else running)
    if fault == "empty attach":
        attach = httpx.Response(204)
    if fault == "lost attach":
        attach = httpx.ReadTimeout("private")
    if fault == "lost save":
        save = httpx.ReadTimeout("private")
    if fault == "interrupt attach":
        attach = httpx.Response(201, content=interrupted())
    if fault == "interrupt save":
        save = httpx.Response(202, content=interrupted())
    lab.attach = router.put(eth).mock(side_effect=[attach])
    lab.save = router.put(paths["guest"][0] + "/do/SaveCurrentConfig").mock(
        side_effect=[save]
    )
    router.get(eth).mock(
        side_effect=[
            httpx.Response(200, text=doc) for doc in [empty] * 2 + [feed(lab.card)] * 5
        ]
    )
    path, profiles_feed = paths["profiles"]
    saved = feed(paths["member"][1], paths["fresh"][1])
    router.get(path).mock(
        side_effect=[
            httpx.Response(200, text=doc) for doc in [profiles_feed] * 5 + [saved] * 2
        ]
    )


def routes(router, lab, fault, lost, absence):
    mock_session(router)
    saved_io = IO
    if fault == "client":
        saved_io = changed(
            IO,
            "<MaCAddressValue>",
            "<AdapterType>Client</AdapterType><MaCAddressValue>",
        )
    cycle_documents(lab, saved_io=saved_io)
    listings = observations(lab, fault)
    shown = listings[-2]
    inventory = listings[:8] + [with_children(lab, shown, saved=False)] * 5
    inventory += [with_children(lab, shown, saved=True)] * 5 + [listings[-1]]
    mock_observations(router, lab, system_reads(lab, fault), inventory)
    child_routes(router, lab, fault)
    path, body = lab.documents["guest"]
    listing = lab.documents["list"][0]
    profile = lab.documents["member"][0].split("/")[-1]
    submit = router.put(listing).mock(side_effect=[create_reply(lab, fault)])
    if fault in {"summary", "stamp summary", "lost summary"}:
        count = 2 if fault == "summary" else 5
        bad = (
            httpx.Response(503)
            if fault == "lost summary"
            else httpx.Response(200, json=[])
        )
        router.get("/rest/api/uom/ManagedSystem/quick/All").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json=[
                        {
                            "SystemName": lab.frame,
                            "UUID": lab.system,
                            "State": "operating",
                            "StateDetail": "",
                        }
                    ],
                )
            ]
            * count
            + [bad]
        )
    if fault == "profile drift":
        feed, data = lab.documents["profiles"]
        early = data.replace(">17<", ">18<")
        router.get(feed).mock(
            side_effect=[httpx.Response(200, text=item) for item in (early, data)]
        )
    added = with_children(lab, body, saved=False)
    saved = with_children(lab, body, saved=True)
    final = saved.replace(profile, lab.vios) if fault == "final link" else saved
    missing = {
        "absent": httpx.Response(404),
        "present": httpx.Response(200, text=body),
        "empty": httpx.Response(204),
        "refused": httpx.Response(404, headers={"Content-Length": "999999999"}),
        "bad length": httpx.Response(404, headers={"Content-Length": "3"}),
        "partial": httpx.Response(404, headers={"Content-Range": "bytes 0-1/2"}),
        "lost": httpx.ReadTimeout("private"),
    }[absence]
    router.get(path).mock(
        side_effect=[
            *[
                httpx.Response(200, text=doc)
                for doc in [body] * 3 + [added] * 3 + [saved] * 4 + [final]
            ],
            missing,
        ]
    )
    state = "running" if fault == "active power" else "not activated"
    router.get(path + "/quick/PartitionState").respond(200, json=state)
    delete = httpx.ReadTimeout("private") if lost else httpx.Response(204)
    if fault == "accepted":
        delete = httpx.Response(202)
    if fault == "partial ack":
        delete = httpx.Response(200, headers={"Content-Range": "bytes 0-1/2"})
    if fault == "refused delete":
        delete = httpx.Response(403)
    if fault == "interrupt delete":
        delete = httpx.Response(200, content=interrupted())
    remove = router.delete(path).mock(side_effect=[delete])
    return submit, remove


def check_writes(lab, submit, remove):
    if lab.attach.called:
        assert lab.attach.call_count == 1
        body = lab.attach.calls[0].request.content
        assert b">4</VirtualSlotNumber>" in body
        assert b">42</PortVLANID>" in body
        assert b">0</VirtualSwitchID>" in body
    if lab.save.called:
        assert lab.attach.called and lab.save.call_count == 1
        assert b">saved</ParameterValue>" in lab.save.calls[0].request.content
    if remove.called:
        assert lab.save.called
    if submit.called:
        body = submit.calls[0].request.content
        assert b">other</PartitionName>" in body
        assert b">2</DesiredProcessors>" in body
        assert b">131072</DesiredMemory>" in body


@pytest.fixture
def cycle(control, monkeypatch, capsys):
    lab = control
    monkeypatch.setattr(datetime, "date", Day)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    ownership = AsyncMock()
    fallback = AsyncMock(side_effect=AssertionError("fallback"))
    monkeypatch.setattr(profiles, "run_hmc_command", ownership)
    monkeypatch.setattr(lpar, "run_hmc_command", fallback)
    lab.profile["host"] = lab.argv[lab.argv.index("--hmc-host") + 1] = lab.profile[
        "host"
    ].upper()

    def run(fault="", *, lost=False, absence="absent"):
        lab.ssh.side_effect = native_replies(lab, fault)
        stamp = api.HMCCLIError("private") if fault == "lost stamp" else ""
        replies = [stamp] + [STAMP] * 4 + [owner_reply(fault)]
        if isinstance(fault, int):
            replies[fault] = STAMP.replace("example", "different")
        ownership.side_effect = replies
        with respx.mock(
            base_url=f"https://{lab.profile['host']}", assert_all_called=False
        ) as router:
            submit, remove = routes(router, lab, fault, lost, absence)
            code = lab.script.main(lab.argv)
            assert code != 2
            assert not fallback.called
            check_writes(lab, submit, remove)
            native = [c.args[1] for c in ownership.call_args_list]
            stamps = [c for c in native if c.startswith("chsyscfg ")]
            if stamps:
                assert "name=other,description=" + STAMP in stamps[0]
            if remove.called:
                assert native[-1].endswith("lpar_names=other -F description")
                assert ownership.call_args_list[-1].kwargs["max_output_bytes"] == 65536
            out, err = capsys.readouterr()
            assert not err
            lab.paths = [c.request.url.path for c in router.calls]
            return code, out, (submit.call_count, len(stamps), remove.call_count)

    lab.cycle = run
    return lab


@pytest.mark.parametrize("fault", ["atom", "missing", "drift", "summary", "too much"])
def test_admission_limit(cycle, fault):
    if fault == "too much":
        cycle.argv[cycle.argv.index("--memory-mib") + 1] = "131073"
    assert cycle.cycle(fault) == (1, report("FAIL", "SKIP", "not-needed"), (0, 0, 0))
    if fault in {"atom", "missing", "drift"}:
        assert cycle.paths.count(cycle.documents["system"][0]) == 3


@pytest.mark.parametrize(
    "fault",
    [
        "refused",
        "refused length",
        "unmarshal",
        "lost put",
        "async",
        "empty",
        "reused",
        "parent",
        "port",
        "identity",
        "wrong ID",
        "active",
        "child",
        "other name",
        "native mismatch",
        "lost stamp",
        "stamp summary",
        "lost summary",
    ],
)
def test_creation_receipt(cycle, fault):
    count = int(fault == "lost stamp")
    assert cycle.cycle(fault) == (1, report("FAIL", "SKIP", "required"), (1, count, 0))
    if fault == "lost put":
        assert cycle.ssh.call_count == 5
        assert cycle.ssh.call_args.args[1] == cycle.commands[1]
    if "summary" in fault:
        assert cycle.paths.count("/rest/api/uom/ManagedSystem/quick/All") == 6


@pytest.mark.parametrize(
    "fault",
    [
        "early ID",
        "early stamp",
        "profile drift",
        "active native",
        "drift before",
        "final link",
        "wrong caller",
        "wrong date",
        "extra",
        "padded",
        "active power",
    ],
)
def test_owned_guest(cycle, fault):
    late = fault in {
        "final link",
        "wrong caller",
        "wrong date",
        "extra",
        "padded",
        "active power",
    }
    outcomes = ("PASS", "FAIL") if late else ("FAIL", "SKIP")
    assert cycle.cycle(fault) == (1, report(*outcomes, "required"), (1, 1, 0))


@pytest.mark.parametrize("lost", [True, False])
@pytest.mark.parametrize(
    "absence",
    ["absent", "present", "empty", "refused", "bad length", "partial", "lost"],
)
def test_cleanup(cycle, lost, absence):
    restored = absence == "absent"
    passed = restored and not lost
    assert cycle.cycle(lost=lost, absence=absence) == (
        0 if passed else 1,
        report(
            "PASS", "PASS" if passed else "FAIL", "restored" if restored else "required"
        ),
        (1, 1, 1),
    )
    assert cycle.paths.count(cycle.documents["guest"][0]) == 13
    assert cycle.ssh.call_count == (24 if restored else 20)
    if restored:
        assert cycle.paths.count(cycle.documents["system"][0]) == 11
        assert cycle.paths.count(cycle.documents["list"][0]) == 20


@pytest.mark.parametrize("fault", ["accepted", "partial ack", "refused delete"])
def test_delete_acknowledgement(cycle, fault):
    assert cycle.cycle(fault) == (1, report("PASS", "FAIL", "required"), (1, 1, 1))
    assert cycle.paths.count(cycle.documents["guest"][0]) == 12


@pytest.mark.parametrize(
    "fault", ["leftover", "drift after", "leftover mac", "leftover saved"]
)
def test_restoration(cycle, fault):
    assert cycle.cycle(fault) == (1, report("PASS", "FAIL", "required"), (1, 1, 1))


@pytest.mark.parametrize("fault", ["lf", "bare"])
def test_terminated_stamp(cycle, fault):
    assert cycle.cycle(fault) == (0, report("PASS", "PASS", "restored"), (1, 1, 1))


@pytest.mark.parametrize("when", ["put", "verify", "delete"])
def test_interrupt_cycle(cycle, when):
    writes = (1, int(when != "put"), int(when == "delete"))
    outcomes = ("PASS", "INTERRUPTED") if when == "delete" else ("INTERRUPTED", "SKIP")
    assert cycle.cycle("interrupt " + when) == (
        130,
        report(*outcomes, "required"),
        writes,
    )


# An empty partition feed forces the facade to reread the system summary.
SYSTEM_READS = ["switch", "summary", "system", "summary", "system"]
PROFILE_READS = ["list", "guest", "list", "profiles", "member"]
AUTH = ["list", "guest", "summary"]
DELETE = [*AUTH, "power", "delete", "absent"]


def exchange_order(*, vios):
    # A sparse logical inventory forces an extra system lookup before creation.
    empty = ["list", "summary", "io"] if vios else ["list", "io", "summary"]
    admission = ["list", "summary", "summary"] if vios else ["list", "summary"]
    present = ["list", "io"] if vios else ["list", "io", "summary"]
    initial = [*SYSTEM_READS, *present, *PROFILE_READS, "network"]
    check = [*SYSTEM_READS, *present, *PROFILE_READS, "fresh", "network"]
    freshness = [*AUTH, "profiles", "member"]
    current = ["guest", "network", "scsi"]
    return [
        "login",
        "console",
        *SYSTEM_READS,
        *empty,
        *admission,
        "system",
        "create",
        "summary",
        *PROFILE_READS,
        *initial,
        *AUTH,
        "network",
        "attach",
        "network",
        *initial,
        "console",
        *freshness,
        *freshness,
        "save",
        "job",
        "job",
        "console",
        *AUTH,
        "job",
        "profiles",
        "member",
        "fresh",
        *current,
        *current,
        *check,
        *DELETE,
        *SYSTEM_READS,
        *empty,
        "logout",
    ]


VIOS_ONLY = exchange_order(vios=True)
LOGICAL_ONLY = exchange_order(vios=False)
CONTROL_TYPES = {
    "aixlinux": "AIX/Linux",
    "os400": "OS400",
    "vioserver": "Virtual IO Server",
}


def requests_for(lab, order):
    paths = {key: path for key, (path, _) in lab.documents.items()}
    paths.update(
        login="/rest/api/web/Logon",
        logout="/rest/api/web/Logon",
        summary="/rest/api/uom/ManagedSystem/quick/All",
        attach=paths["network"],
        save=paths["guest"] + "/do/SaveCurrentConfig",
        create=paths["list"],
        power=paths["guest"] + "/quick/PartitionState",
        delete=paths["guest"],
        absent=paths["guest"],
    )
    writes = {
        "login": "PUT",
        "logout": "DELETE",
        "create": "PUT",
        "attach": "PUT",
        "save": "PUT",
        "delete": "DELETE",
    }
    return [(writes.get(name, "GET"), paths[name]) for name in order]


def typed_documents(lab, role):
    # Preserve the control UUID, name and ID when moving it between populations.
    lab.native[1] = changed(lab.native[1], "vioserver", role)
    kind = CONTROL_TYPES[role]
    route, feed = lab.documents["io"]
    if role == "vioserver":
        lab.documents["io"] = (
            route,
            changed(
                feed,
                "</VirtualIOServer>",
                f"<PartitionType>{kind}</PartitionType></VirtualIOServer>",
            ),
        )
        return VIOS_ONLY
    lab.documents["io"] = route, f'<feed xmlns="{ATOM_NS}"></feed>'
    lab.control_entry = changed(
        captured_lpar_entry(lab.vios, "io"),
        "</LogicalPartition>",
        f"<PartitionType>{kind}</PartitionType></LogicalPartition>",
    )
    return LOGICAL_ONLY


async def altered_type(response, name, field, role):
    body = (await response.aread()).decode()
    if field == "role":
        wrong = "AIX/Linux" if role != "aixlinux" else "OS400"
        prefix, marker, control = body.partition("<PartitionName>io</PartitionName>")
        assert marker
        body = (
            prefix
            + marker
            + changed(
                control,
                f"<PartitionType>{CONTROL_TYPES[role]}</PartitionType>",
                f"<PartitionType>{wrong}</PartitionType>",
            )
        )
    else:
        assert name in {"create", "list", "guest"}
        body = changed(
            body,
            "<PartitionType>AIX/Linux</PartitionType>",
            "" if field == "missing" else "<PartitionType>OS400</PartitionType>",
        )
    return httpx.Response(response.status_code, text=body, request=response.request)


def expected_failure(order, index):
    create = order.index("create")
    writes = (
        int(index >= create),
        int(index > create + 1),
        int(index >= order.index("delete")),
    )
    networks = [i for i, key in enumerate(order) if key == "network"]
    if index <= networks[0]:
        outcomes = report("FAIL", "SKIP", "required" if writes[0] else "not-needed")
    elif index <= networks[3]:
        outcomes = report("PASS", "SKIP", "required", attach="FAIL")
    elif index <= networks[-1]:
        outcomes = report("PASS", "SKIP", "required", attach="PASS", save="FAIL")
    else:
        outcomes = report(
            "PASS", "FAIL", "restored" if order[index] == "logout" else "required"
        )
    return 1, outcomes, writes


def check_stop(actual, expected, order, index, field):
    if (
        order[index] in {"system", "io"}
        and isinstance(field, tuple)
        and (
            field[0] in {"<content", "</feed>", "<ManagedSystem ", "<VirtualIOServer "}
            or field[1].startswith("<JobResponse ")
        )
    ):
        assert actual == expected[: index + 1] + expected[-1:]
    if order[index] in {
        "console",
        "job",
        "save",
        "attach",
        "switch",
        "create",
        "guest",
        "list",
        "profiles",
        "member",
        "fresh",
        "network",
        "scsi",
    }:
        # Controller-assigned fields first become comparable at the next read.
        stop = index
        if index == order.index("attach") and field == (
            "<MACAddress>02",
            "<MACAddress>04",
        ):
            stop = order.index("network", index)
        if index == positions("profiles")[-2] and field == (
            "<SettingID>18",
            "<SettingID>19",
        ):
            stop = order.index("fresh")
        assert actual == expected[: stop + 1] + expected[-1:]


async def alter_reply(response, field, *, name, role, guest, media):
    if isinstance(field, tuple):
        old, new = field
        body = (await response.aread()).decode()
        response = httpx.Response(
            response.status_code, text=changed(body, old, new), request=response.request
        )
    elif field in {"role", "missing", "wrong"}:
        response = await altered_type(response, name, field, role)
    elif field:
        target = f"/rest/api/uom/LogicalPartition/{guest}"
        response.headers[field] = "bytes 0-0/2" if field == "Content-Range" else target
    if media is not None:
        response.headers["Content-Type"] = media
    return response


def exercise(
    lab,
    monkeypatch,
    *,
    role="vioserver",
    index=None,
    field="",
    lost=False,
    valid=False,
    media=None,
):
    order = typed_documents(lab, role)
    actual, altered = [], []
    send = httpx.AsyncClient.send

    async def observe_send(client, request, **kwargs):
        position = len(actual)
        actual.append((request.method, request.url.path))
        response = await send(client, request, **kwargs)
        if position == index:
            if field == "lost":
                altered.append(position)
                raise httpx.ReadTimeout("private", request=request)
            response = await alter_reply(
                response,
                field,
                name=order[position],
                role=role,
                guest=lab.vios,
                media=media,
            )
            altered.append(position)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", observe_send)
    outcome = lab.cycle(lost=lost)
    expected = requests_for(lab, order)
    if valid:
        assert altered == [index]
    if index is None or valid:
        assert actual == expected
        assert outcome == (
            int(lost),
            report("PASS", "FAIL" if lost else "PASS", "restored"),
            (1, 1, 1),
        )
        return
    assert altered == [index]
    assert actual[: index + 1] == expected[: index + 1]
    check_stop(actual, expected, order, index, field)
    assert lab.attach.called == (index >= order.index("attach"))
    assert lab.save.called == (index >= order.index("save"))
    assert outcome == expected_failure(order, index)


@pytest.mark.parametrize("role", CONTROL_TYPES)
@pytest.mark.parametrize("lost", [True, False])
def test_exchange_order(cycle, monkeypatch, role, lost):
    exercise(cycle, monkeypatch, role=role, lost=lost)


def replies(order, names):
    for index, name in enumerate(order):
        if name in names:
            yield index, False
            if index >= order.index("absent"):
                yield index, True


@pytest.mark.parametrize("field", ["Content-Location", "Location", "Content-Range"])
@pytest.mark.parametrize("index,lost", list(replies(VIOS_ONLY, set(VIOS_ONLY))))
def test_response_guard(cycle, monkeypatch, field, index, lost):
    exercise(cycle, monkeypatch, field=field, index=index, lost=lost)


@pytest.mark.parametrize("field", ["Content-Location", "Location", "Content-Range"])
@pytest.mark.parametrize("index,lost", list(replies(LOGICAL_ONLY, {"summary"})))
def test_logical_summaries(cycle, monkeypatch, field, index, lost):
    exercise(cycle, monkeypatch, role="aixlinux", field=field, index=index, lost=lost)


@pytest.mark.parametrize(
    "role,index,lost",
    [
        (role, index, lost)
        for role in CONTROL_TYPES
        for index, lost in (
            replies(VIOS_ONLY, {"io"})
            if role == "vioserver"
            else replies(LOGICAL_ONLY, {"list"})
        )
    ],
)
def test_control_roles(cycle, monkeypatch, role, index, lost):
    exercise(cycle, monkeypatch, role=role, field="role", index=index, lost=lost)


GUEST_OBSERVATIONS = [
    index
    for index, name in enumerate(VIOS_ONLY)
    if VIOS_ONLY.index("create") <= index < VIOS_ONLY.index("delete")
    and name in {"create", "list", "guest"}
]


@pytest.mark.parametrize("index", GUEST_OBSERVATIONS)
@pytest.mark.parametrize("shape", ["group", "member"])
def test_guest_scsi(cycle, monkeypatch, index, shape):
    member = "<VirtualSCSIClientAdapter/>"
    if shape == "group":
        path = cycle.documents["guest"][0] + "/VirtualSCSIClientAdapter/" + cycle.vios
        member = (
            "<VirtualSCSIClientAdapters>"
            f'<link rel="related" href="{path}"/>'
            "</VirtualSCSIClientAdapters>"
        )
    end = "</LogicalPartition>"
    exercise(cycle, monkeypatch, index=index, field=(end, member + end))


def test_empty_scsi_group(cycle):
    for key in ("list", "guest"):
        path, body = cycle.documents[key]
        marker = "<ClientNetworkAdapters/>"
        cycle.documents[key] = (
            path,
            changed(body, marker, marker + "<VirtualSCSIClientAdapters/>"),
        )
    assert cycle.cycle() == (0, report("PASS", "PASS", "restored"), (1, 1, 1))


@pytest.mark.parametrize("field", ["wrong", "missing"])
@pytest.mark.parametrize("index", GUEST_OBSERVATIONS)
def test_guest_role(cycle, monkeypatch, index, field):
    exercise(cycle, monkeypatch, field=field, index=index)


def positions(name):
    return [i for i, kind in enumerate(VIOS_ONLY) if name == kind]


@pytest.mark.parametrize(
    "index",
    [
        i
        for i, name in enumerate(VIOS_ONLY)
        if name in {"profiles", "member", "network", "job", "fresh", "scsi"}
    ],
)
def test_lost_observation(cycle, monkeypatch, index):
    exercise(cycle, monkeypatch, index=index, field="lost")


SAVE_REPLIES = positions("save") + positions("job")
SAVED_READS = positions("fresh") + positions("profiles")[-2:]


@pytest.mark.parametrize(
    "index,marker",
    [(i, "<Version>") for i in positions("console")]
    + [(i, "<Status>") for i in SAVE_REPLIES]
    + [(i, "<ParameterValue>0") for i in positions("job")[1:]]
    + [(i, "<ProfileName>saved") for i in SAVED_READS]
    + [(i, "<ProfileName>default") for i in positions("profiles") + positions("member")]
    + [(i, "<VersionInfo>") for i in positions("console")]
    + [(i, "<JobResponse xmlns") for i in SAVE_REPLIES]
    + [(i, "<ProfileMemory>") for i in SAVED_READS],
)
def test_nil_declaration(cycle, monkeypatch, index, marker):
    nil = ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:nil="true"'
    separator = " " if " " in marker else ">"
    field = marker.replace(separator, nil + separator, 1)
    exercise(cycle, monkeypatch, index=index, field=(marker, field))


@pytest.mark.parametrize(
    "index,name",
    [(i, "default") for i in positions("profiles") + positions("member")]
    + [(i, "saved") for i in SAVED_READS],
)
@pytest.mark.parametrize("suffix", ["", ":saved", ":default"])
def test_profile_title(cycle, monkeypatch, index, name, suffix):
    uid = cycle.documents["member"][0].rsplit("/", 1)[1]
    if name == "saved":
        uid = saved_uuid(uid)
    marker = f"<id>{uid}</id>"
    title = f"<title>LogicalPartitionProfile{suffix}</title>"
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, marker + title),
        valid=suffix in {"", ":" + name},
    )


@pytest.mark.parametrize("index", positions("profiles") + SAVE_REPLIES)
@pytest.mark.parametrize("suffix", ["", ":other"])
def test_feed_title(cycle, monkeypatch, index, suffix):
    kind = "JobResponse" if index in SAVE_REPLIES else "LogicalPartitionProfile"
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("</feed>", f"<title>{kind}{suffix}</title></feed>"),
        valid=not suffix,
    )


@pytest.mark.parametrize("index", positions("profiles")[-2:])
@pytest.mark.parametrize(
    "scheme,kind",
    [
        (WEB_NS, "JobResponse"),
        (WEB_NS, "LogicalPartitionProfile"),
        (UOM_NS, "LogicalPartitionProfile"),
    ],
)
def test_saved_feed_category(cycle, monkeypatch, index, scheme, kind):
    category = f'<category scheme="{scheme}" term="{kind}"/>'
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("</feed>", category + "</feed>"),
        valid=scheme == UOM_NS,
    )


@pytest.mark.parametrize(
    "index,on_feed",
    [(i, False) for i in SAVED_READS] + [(i, True) for i in positions("profiles")[-2:]],
)
@pytest.mark.parametrize("label", ["LogicalPartitionProfile", "HttpErrorResponse"])
def test_profile_category_label(cycle, monkeypatch, index, on_feed, label):
    marker = "</feed>"
    if not on_feed:
        uid = saved_uuid(cycle.documents["member"][0].rsplit("/", 1)[1])
        marker = f"<id>{uid}</id>"
    category = f'<category term="LogicalPartitionProfile" label="{label}"/>'
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, category + marker),
        valid=label == "LogicalPartitionProfile",
    )


@pytest.mark.parametrize("index", SAVE_REPLIES + SAVED_READS)
@pytest.mark.parametrize("diagnostic", ["ReasonCode", "Message"])
@pytest.mark.parametrize("attribute", [True, False])
def test_diagnostic(cycle, monkeypatch, index, diagnostic, attribute):
    tag = "JobID" if index in SAVE_REPLIES else "SettingID"
    marker = f"<{tag}>" + ("J1" if tag == "JobID" else "18")
    if attribute:
        field = marker.replace(">", f' {diagnostic}="failure">')
    else:
        field = f"<{diagnostic}>failure</{diagnostic}>" + marker
    exercise(cycle, monkeypatch, index=index, field=(marker, field))


@pytest.mark.parametrize("index", SAVE_REPLIES[:2])
def test_premature_results(cycle, monkeypatch, index):
    result = job_reply(cycle).split("<Results>")[1].split("</Results>")[0]
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("<JobID>", f"<Results>{result}</Results><JobID>"),
    )


@pytest.mark.parametrize("index", SAVE_REPLIES[:2])
def test_running_metadata(cycle, monkeypatch, index):
    fields = (
        "<TimeStarted>100</TimeStarted><TimeCompleted>0</TimeCompleted>"
        '<Progress kxe="false" kb="ROO" schemaVersion="V1_0">'
        "<Metadata><Atom/></Metadata></Progress>"
    )
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("<JobID>", fields + "<JobID>"),
        valid=True,
    )


@pytest.mark.parametrize("start,end", [(100, 101), (99, 101), (100, 102), (100, 98)])
def test_job_times(cycle, monkeypatch, start, end):
    initial = "<TimeStarted>100</TimeStarted><TimeCompleted>101</TimeCompleted>"
    changed_times = (
        f"<TimeStarted>{start}</TimeStarted><TimeCompleted>{end}</TimeCompleted>"
    )
    exercise(
        cycle,
        monkeypatch,
        index=SAVE_REPLIES[-1],
        field=(initial, changed_times),
        valid=initial == changed_times,
    )


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "amount", ["1.0", "50", "100.0", "101", "100.0000000000000001"]
)
def test_job_progress(cycle, monkeypatch, index, amount):
    progress = (
        "<Progress><CompletedTasks><NLSMessage>"
        "<UntranslatedMessage>Saving</UntranslatedMessage><MessageKey>task</MessageKey>"
        f"</NLSMessage></CompletedTasks><LinearProgress>{amount}</LinearProgress></Progress>"
    )
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("<JobID>", progress + "<JobID>"),
        valid=amount in {"1.0", "50", "100.0"},
    )


@pytest.mark.parametrize("index", SAVE_REPLIES + SAVED_READS)
@pytest.mark.parametrize(
    "shape", ["atom", "uom", "error", "wrong envelope", "wrong resource"]
)
def test_media_agreement(cycle, monkeypatch, index, shape):
    job = index in SAVE_REPLIES
    kind = "JobResponse" if job else "LogicalPartitionProfile"
    envelope = "entry" if index in positions("fresh") else "feed"
    media = {
        "atom": f"application/atom+xml; type={envelope}",
        "uom": f"application/vnd.ibm.powervm.uom+xml; type={kind}",
        "error": "application/vnd.ibm.powervm.web+xml; type=HttpErrorResponse",
        "wrong envelope": "application/atom+xml; type="
        + ("entry" if envelope == "feed" else "feed"),
        "wrong resource": "application/xml; type=HttpErrorResponse",
    }[shape]
    exercise(
        cycle, monkeypatch, index=index, media=media, valid=shape in {"atom", "uom"}
    )


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "declaration",
    [
        (True, "web", "JobResponse"),
        (True, "web", "HttpErrorResponse"),
        (True, "uom", "JobResponse"),
        (False, "web", "JobResponse"),
    ],
)
def test_web_job(cycle, monkeypatch, index, declaration):
    web, media, kind = declaration
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(UOM_NS, WEB_NS) if web else "",
        media=f"application/vnd.ibm.powervm.{media}+xml; type={kind}",
        valid=web and media == "web" and kind == "JobResponse",
    )


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "old,new",
    [
        ("</feed>", "<ErrorData/></feed>"),
        ("<content>", "<title>HttpErrorResponse</title><content>"),
        ("<content>", "<title>JobResponse:other</title><content>"),
        ("<JobID>", f'<title xmlns="{ATOM_NS}">HttpErrorResponse</title><JobID>'),
        ("<content>", f'<category scheme="{WEB_NS}" term="JobResponse"/><content>'),
        ("</feed>", '<category term="HttpErrorResponse"/></feed>'),
        ("</feed>", "<HTTPStatus>500</HTTPStatus></feed>"),
        ("<JobID>", "<HTTPStatus>500</HTTPStatus><JobID>"),
        (
            "</feed>",
            (
                f'<HttpErrorResponse xmlns="{WEB_NS}">'
                "<Message>failed</Message></HttpErrorResponse></feed>"
            ),
        ),
        ("<feed ", '<feed ErrorMessage="failed" '),
        ("<Status>", '<Status errorCode="42">'),
        ("</feed>", "<result>failed</result></feed>"),
        ("</feed>", "<detailedStatus>failed</detailedStatus></feed>"),
        ("<feed ", '<feed returnCode="1" '),
        ("<feed ", '<feed status="FAILED" '),
        ("<feed ", '<feed JobId="J2" '),
        ("<feed ", '<feed PartitionProfileName="other" '),
        ("</feed>", "<PartitionProfileName>other</PartitionProfileName></feed>"),
        ("<JobID>", "<ProfileName>other</ProfileName><JobID>"),
        ("<JobID>", "<jobID>J2</jobID><JobID>"),
        ("<feed ", '<feed errorData="private" '),
        ("<content>", "<errorData/><content>"),
        ("<JobID>J1", "<JobID>J2"),
        ("<Status>", "<Status>COMPLETED_WITH_ERROR</Status><Status>"),
        (
            "<JobID>",
            (
                f'<link xmlns="{ATOM_NS}" rel="SELF" '
                'href="/rest/api/uom/jobs/J2"/><JobID>'
            ),
        ),
        (
            "<content>",
            ('<other><link rel="SELF" href="/rest/api/uom/jobs/J2"/></other><content>'),
        ),
        (
            "<JobID>",
            "<PartitionName>io</PartitionName><PartitionID>9</PartitionID><JobID>",
        ),
        ("<JobID>", "<PartitionName>io</PartitionName><JobID>"),
        ("<JobID>", "<PartitionID>9</PartitionID><JobID>"),
        ("<JobID>", "<SystemName>other</SystemName><JobID>"),
        ("<JobID>", "<JobID PartitionName='io'>"),
        ("<JobID>", f'<Progress xmlns="{WEB_NS}"/><JobID>'),
        ("<JobID>", "<Progress><PartitionID>9</PartitionID></Progress><JobID>"),
        ("<JobID>", "<Progress/><Progress/><JobID>"),
        ("<JobID>", "<TimeStarted>invalid</TimeStarted><JobID>"),
        (
            "<JobID>",
            "<TimeStarted>2</TimeStarted><TimeCompleted>1</TimeCompleted><JobID>",
        ),
        ("<JobID>", "failed<JobID>"),
        ("<Atom>", "<Atom><PartitionID>9</PartitionID>"),
        (f"<AtomID>{OTHER}", f"<AtomID>{LPAR}"),
        (
            "<content>",
            "<category term='JobResponse' label='HttpErrorResponse'/><content>",
        ),
        ("<content>", "<summary>failed</summary><content>"),
        ("<JobID>", "<PartitionUUID>wrong</PartitionUUID><JobID>"),
        ("<JobID>", "<ManagedSystemUUID>wrong</ManagedSystemUUID><JobID>"),
        ("<JobID>", "<JobID errorData='failure'>"),
        ("<feed ", '<feed xmlns:x="other" x:ErrorData="failure" '),
        ("</feed>", "<JobID>J2</JobID></feed>"),
        ("<JobID>", "<ErrorData/><JobID>"),
        ("<JobID>", "<JobID>J1</JobID><JobID>"),
        ("<Status>", '<Status ErrorData="private">'),
        ("</feed>", "<Status>COMPLETED_WITH_ERROR</Status></feed>"),
    ],
)
def test_job_document(cycle, monkeypatch, index, old, new):
    exercise(cycle, monkeypatch, index=index, field=(old, new))


@pytest.mark.parametrize("index", SAVE_REPLIES)
def test_job_declarations(cycle, monkeypatch, index):
    declarations = '<title>JobResponse</title><category term="JobResponse"/>'
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("<content>", declarations + "<content>"),
        valid=True,
    )


@pytest.mark.parametrize("index", positions("job")[1:])
@pytest.mark.parametrize(
    "old,new",
    [
        ("COMPLETED_OK", "COMPLETED_WITH_ERROR"),
        (
            "</JobRequestInstance>",
            "<PartitionName>io</PartitionName></JobRequestInstance>",
        ),
        ("<Results>", "<Results>failed"),
        ("<TimeCompleted>101", "<TimeCompleted>99"),
        ("<OperationName>", "<Other/><OperationName>"),
        ("<ParameterName>", "<PartitionID>9</PartitionID><ParameterName>"),
        (
            "<ParameterName>result</ParameterName><ParameterValue>",
            "<ParameterName>result</ParameterName><ParameterValue>failed",
        ),
        (">saved<", ">another<"),
        (
            "</JobRequestInstance>",
            "<PartitionProfileName>other</PartitionProfileName></JobRequestInstance>",
        ),
        (">0</ParameterValue>", ">4</ParameterValue>"),
        (">SaveCurrentConfig<", ">PowerOn<"),
        ("<TargetUuid>", "<TargetUuid>wrong"),
        ("<OperationName>SaveCurrentConfig</OperationName>", ""),
        ('/do/SaveCurrentConfig"', '/do/Other"'),
        (
            "<ParameterName>detailedStatus</ParameterName><ParameterValue>",
            "<ParameterName>detailedStatus</ParameterName><ParameterValue>private",
        ),
    ],
)
def test_original_job(cycle, monkeypatch, index, old, new):
    exercise(cycle, monkeypatch, index=index, field=(old, new))


@pytest.mark.parametrize("index", positions("job")[::2])
def test_job_regression(cycle, monkeypatch, index):
    before = "RUNNING" if index == positions("job")[0] else "COMPLETED_OK"
    exercise(cycle, monkeypatch, index=index, field=(before, "NOT_STARTED"))


@pytest.mark.parametrize("fault", ["completed ack", "timeout"])
def test_job_stops_after_one_poll(cycle, monkeypatch, fault):
    if fault == "timeout":
        monkeypatch.setattr(
            jobs, "DEFAULT_POLLING", replace(jobs.DEFAULT_POLLING, timeout_seconds=0)
        )
    assert cycle.cycle(fault) == (
        1,
        report("PASS", "SKIP", "required", attach="PASS", save="FAIL"),
        (1, 1, 0),
    )
    assert cycle.job.call_count == 1


@pytest.mark.parametrize("index", positions("member") + positions("profiles"))
@pytest.mark.parametrize(
    "extra",
    [
        "<SharedProcessorConfiguration/>",
        "<CurrentUncappedWeight>9</CurrentUncappedWeight>",
        "<ErrorData/>",
        "<ElectronicErrorReportingEnabled>failed</ElectronicErrorReportingEnabled>",
        (
            "<ProcessorAttributes>"
            "<HasDedicatedProcessors>false</HasDedicatedProcessors></ProcessorAttributes>"
        ),
    ],
)
def test_default_contents(cycle, monkeypatch, index, extra):
    marker = "<ProfileName>default"
    exercise(cycle, monkeypatch, index=index, field=(marker, extra + marker))


def test_default_collision_in_receipt(cycle, monkeypatch):
    exercise(
        cycle,
        monkeypatch,
        index=VIOS_ONLY.index("create"),
        field=("<DefaultProfileName>default", "<DefaultProfileName>saved"),
    )


def test_fresh_is_default(cycle):
    cycle.argv[cycle.argv.index("--fresh") + 1] = "default"
    assert cycle.cycle() == (1, report("FAIL", "SKIP", "required"), (1, 0, 0))
    assert not cycle.attach.called and not cycle.save.called


@pytest.mark.parametrize("nested", [True, False])
def test_guest_reporting_options(cycle, monkeypatch, nested):
    marker = "<PartitionMemoryConfiguration>"
    option = "IsRedundantErrorPathReportingEnabled"
    settings = f"<{option}>false</{option}>" + marker
    if nested:
        field = "RedundantErrorPathReportingEnabled"
        settings += f"<{field}>false</{field}>"
    exercise(
        cycle,
        monkeypatch,
        index=positions("guest")[-1],
        field=(marker, settings),
        valid=not nested,
    )


@pytest.mark.parametrize("index", positions("console") + GUEST_OBSERVATIONS)
def test_observed_error(cycle, monkeypatch, index):
    marker = "<VersionInfo>" if VIOS_ONLY[index] == "console" else "<PartitionID>"
    exercise(cycle, monkeypatch, index=index, field=(marker, "<ErrorData/>" + marker))


@pytest.mark.parametrize("index", positions("console"))
def test_console_version(cycle, monkeypatch, index):
    version = "1059" if index == positions("console")[0] else "1061"
    exercise(cycle, monkeypatch, index=index, field=(">1060<", f">{version}<"))


@pytest.mark.parametrize("index", positions("console"))
@pytest.mark.parametrize(
    "field",
    [
        ("<ServicePackName>1060", '<ServicePackName ServicePackName="1059">1060'),
        ("<VersionInfo>", "<VersionInfo>" + VERSION.replace("1060", "1059")),
        ("<Version>", '<Version Release="2">'),
        ("<Release>", '<Release other="2">'),
        ("<VersionInfo>", '<VersionInfo ServicePackName="1059">'),
        ("<VersionInfo>", "<VersionInfo>1059"),
        ("<VersionInfo>", "<VersionInfo><ServicePack>1059</ServicePack>"),
        (
            "<VersionInfo>",
            "<VersionInfo><Metadata><Atom><AtomID>other</AtomID></Atom></Metadata>",
        ),
        ("<VersionInfo>", "<VersionInfo><Release>2</Release>"),
        ("<Version>10</Version>", ""),
        ("<VersionInfo>", "<BaseVersion>V10R2</BaseVersion><VersionInfo>"),
        ("<VersionInfo>", "<Other><Release>2</Release></Other><VersionInfo>"),
        (
            "<VersionInfo>",
            "<ManagementConsoleUUID>other</ManagementConsoleUUID><VersionInfo>",
        ),
        ("<VersionInfo>", '<Other xmlns:c="other" c:version="9"/><VersionInfo>'),
        ("<Atom>", '<Atom AtomID="other">'),
        ("<AtomID>", "<AtomID>other"),
        (
            "<VersionInfo>",
            "<Other><ManagementConsoleCurrentLevel/></Other><VersionInfo>",
        ),
        ("<VersionInfo>", "<Other><AtomID>other</AtomID></Other><VersionInfo>"),
        ("<VersionInfo>", "<Other><id>other</id></Other><VersionInfo>"),
    ],
)
def test_console_claims(cycle, monkeypatch, index, field):
    exercise(cycle, monkeypatch, index=index, field=field)


@pytest.mark.parametrize("index", positions("console"))
def test_console_atom_id(cycle, monkeypatch, index):
    field = (f"<AtomID>{cycle.vios}", f"<AtomID>{cycle.system}")
    exercise(cycle, monkeypatch, index=index, field=field)


@pytest.mark.parametrize("index", positions("console"))
@pytest.mark.parametrize("service_pack", ["SP1060", "SP1059"])
def test_console_capture(cycle, monkeypatch, index, service_pack):
    body = live_fixture("rest-management-console")["body"]
    level = ""
    for name in ("VersionInfo", "BaseVersion", "ManagementConsoleCurrentLevel"):
        start = body.index(f"<{name} ")
        end = body.index(f"</{name}>") + len(f"</{name}>")
        level += body[start:end]
    level = changed(level, "SP1060", service_pack)
    original = cycle.documents["console"][1]
    control = changed(original, VERSION, level)
    # Give the collection its own identity to detect conflation with the member.
    control = changed(control, "<entry ", f"<id>{cycle.system}</id><entry ")
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(original, control),
        valid=service_pack == "SP1060",
    )


@pytest.mark.parametrize("index", positions("console")[1:])
def test_console_identity(cycle, monkeypatch, index):
    original = cycle.documents["console"][1]
    changed_console = original.replace(cycle.vios, cycle.system)
    exercise(cycle, monkeypatch, index=index, field=(original, changed_console))


@pytest.mark.parametrize("index", positions("profiles") + positions("member"))
def test_default_absolute_parent(cycle, monkeypatch, index):
    marker = '<AssociatedPartition href="'
    parent = (
        cycle.documents["member"][1].partition(marker)[2].partition("/rest/api/")[0]
    )
    exercise(cycle, monkeypatch, index=index, field=(marker + parent, marker))


def test_explicit_client_role(cycle):
    assert cycle.cycle("client") == (0, report("PASS", "PASS", "restored"), (1, 1, 1))


@pytest.mark.parametrize("index", SAVED_READS)
@pytest.mark.parametrize(
    "old,new",
    [
        (
            "</ProcessorAttributes>",
            "<SharedProcessorConfiguration/></ProcessorAttributes>",
        ),
        (
            "</ProcessorAttributes>",
            "</ProcessorAttributes><DesiredProcessingUnits>0.5</DesiredProcessingUnits>",
        ),
        (
            "</ProcessorAttributes>",
            "</ProcessorAttributes><UncappedWeight>1</UncappedWeight>",
        ),
        (
            "</ProcessorAttributes>",
            (
                "<CurrentHasDedicatedProcessors>false</CurrentHasDedicatedProcessors>"
                "</ProcessorAttributes>"
            ),
        ),
        (
            "</DedicatedProcessorConfiguration>",
            (
                "<DesiredVirtualProcessors>9</DesiredVirtualProcessors>"
                "</DedicatedProcessorConfiguration>"
            ),
        ),
        (
            "</ProfileVirtualIOAdapters>",
            "<Metadata><ProfileVirtualSCSIClientAdapter/></Metadata></ProfileVirtualIOAdapters>",
        ),
        (
            "</ProcessorAttributes>",
            "</ProcessorAttributes><Extra><SharedProcessorConfiguration/></Extra>",
        ),
        ("<DesiredProcessors>2", "<DesiredProcessors>3"),
        ("<MinimumProcessors>2", "<MinimumProcessors>1"),
        ("<MaximumMemory>131072", "<MaximumMemory>131073"),
        ("MaCAddressValue>02", "MaCAddressValue>04"),
        ("<MaCAddressValue>", "<AdapterType>Server</AdapterType><MaCAddressValue>"),
        (
            "</ProcessorAttributes>",
            "</ProcessorAttributes><CurrentUncappedWeight>9</CurrentUncappedWeight>",
        ),
        ("<ProcessorAttributes>", '<ProcessorAttributes CurrentUncappedWeight="9">'),
        (
            "<MaCAddressValue>",
            "<Extra><PortVLANID>1</PortVLANID></Extra><MaCAddressValue>",
        ),
        ("<MaCAddressValue>", "<MACAddress>0411223344AA</MACAddress><MaCAddressValue>"),
        ("<MaCAddressValue>", '<MaCAddressValue AdapterUUID="wrong">'),
        (
            "<MaCAddressValue>",
            "<VirtualSwitchName>other</VirtualSwitchName><MaCAddressValue>",
        ),
        ("<MaCAddressValue>", "<AdapterUUID>wrong</AdapterUUID><MaCAddressValue>"),
        ("<MaCAddressValue>", "<TaggedVLANIDs>5</TaggedVLANIDs><MaCAddressValue>"),
        (
            "</ProcessorAttributes>",
            "</ProcessorAttributes><CurrentSharingMode>capped</CurrentSharingMode>",
        ),
        ("<VirtualSwitchID>0", "<VirtualSwitchID>1"),
        ("<VirtualSlotNumber>4", "<VirtualSlotNumber>5"),
        ("<PortVLANID>42", "<PortVLANID>43"),
        ("<LocalPartitionID>7", "<LocalPartitionID>9"),
        ("IsTaggedVLANSupported>false", "IsTaggedVLANSupported>true"),
        ("<SettingID>18", "<SettingID>19"),
        ("<SettingID>18", '<SettingID ManagedSystemUUID="wrong">18'),
        (
            "<SettingID>18",
            "<Other><ManagedSystemUUID>wrong</ManagedSystemUUID></Other><SettingID>18",
        ),
        ("<SettingID>18", "<CurrentMemory>8192</CurrentMemory><SettingID>18"),
        ("<SettingID>18", '<SettingID CurrentMemory="8192">18'),
        ("<SettingID>18", "<ErrorData>failed</ErrorData><SettingID>18"),
        (">saved<", ">unapproved<"),
        (IO, IO + IO),
    ],
)
def test_saved_contents(cycle, monkeypatch, index, old, new):
    exercise(cycle, monkeypatch, index=index, field=(old, new))


@pytest.mark.parametrize("index", SAVED_READS)
@pytest.mark.parametrize("field", ["SystemUUID", "ManagedSystemUUID"])
@pytest.mark.parametrize("same", [True, False])
def test_saved_system(cycle, monkeypatch, index, field, same):
    marker = "<SettingID>18"
    uid = cycle.system.upper() if same else cycle.vios
    claim = f"<{field}>{uid}</{field}>"
    valid = same and field == "SystemUUID"
    exercise(
        cycle, monkeypatch, index=index, field=(marker, claim + marker), valid=valid
    )


@pytest.mark.parametrize("index", [None, *positions("member"), *positions("profiles")])
@pytest.mark.parametrize(
    "field",
    [
        ("<MaximumProcessors>2", "<MaximumProcessors>3"),
        ("<MaximumMemory>131072", "<MaximumMemory>131328"),
    ],
)
def test_populated_default(cycle, monkeypatch, index, field):
    populate_default(cycle, CPU + MEMORY)
    exercise(cycle, monkeypatch, index=index, field=field)


@pytest.mark.parametrize("index", positions("network")[:2])
def test_preexisting_adapter(cycle, monkeypatch, index):
    card = entry("ClientNetworkAdapter", cycle.vios, NIC)
    exercise(cycle, monkeypatch, index=index, field=("</feed>", card + "</feed>"))


def populate_default(cycle, settings):
    marker = "<ProfileName>default"
    for kind in ("profiles", "member"):
        path, body = cycle.documents[kind]
        cycle.documents[kind] = path, changed(body, marker, settings + marker)


def test_profile_reporting_options(cycle):
    populate_default(
        cycle,
        "<ElectronicErrorReportingEnabled>true</ElectronicErrorReportingEnabled>"
        "<RedundantErrorPathReportingEnabled>false</RedundantErrorPathReportingEnabled>",
    )
    assert cycle.cycle() == (0, report("PASS", "PASS", "restored"), (1, 1, 1))


def test_unchanged_control_has_guest_mac(cycle):
    cycle.native[4] = changed(cycle.native[4], "001122aaBBcc", "0211223344AA")
    assert cycle.cycle() == (
        1,
        report("PASS", "SKIP", "required", attach="FAIL"),
        (1, 1, 0),
    )
    assert cycle.attach.call_count == 1 and not cycle.save.called


def test_empty_attachment_receipt(cycle):
    assert cycle.cycle("empty attach") == (
        0,
        report("PASS", "PASS", "restored"),
        (1, 1, 1),
    )


@pytest.mark.parametrize("index", positions("attach") + positions("network")[2:])
@pytest.mark.parametrize(
    "old,new",
    [
        ("<MACAddress>02", "<MACAddress>04"),
        ("<MACAddress>02", "<MACAddress>03"),
        ("<VirtualSlotNumber>4", "<VirtualSlotNumber>3"),
        ("<PortVLANID>42", "<PortVLANID>41"),
        ("<VirtualSwitchID>0", "<VirtualSwitchID>1"),
        ("<LocalPartitionID>7", "<LocalPartitionID>9"),
        ("VLANSupported>false", "VLANSupported>true"),
        ("<MACAddress>", "<VirtualSwitchName>other</VirtualSwitchName><MACAddress>"),
    ],
)
def test_attachment(cycle, monkeypatch, index, old, new):
    exercise(cycle, monkeypatch, index=index, field=(old, new))


@pytest.mark.parametrize("index", positions("attach") + positions("network")[2:])
def test_adapter_identity(cycle, monkeypatch, index):
    adapter = cycle.documents["member"][0].split("/")[-1].replace("4-", "7-", 1)
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=("<AtomID>" + adapter, "<AtomID>" + cycle.guest),
    )


@pytest.mark.parametrize("index", positions("switch"))
@pytest.mark.parametrize(
    "field",
    [
        (">lab<", ">other<"),
        ("<SwitchID>0", "<SwitchID>4"),
        ("<VirtualSwitch ", '<VirtualSwitch SwitchID="9" '),
        ("<VirtualSwitch ", '<VirtualSwitch SwitchName="other" '),
        ("<VirtualSwitch ", '<VirtualSwitch SystemUUID="wrong" '),
        ("<SwitchID>", "<Other><SystemUUID>wrong</SystemUUID></Other><SwitchID>"),
        ("<SwitchID>", "<Other><AtomID>wrong</AtomID></Other><SwitchID>"),
        ("<SwitchID>", "<Extra><SwitchID>9</SwitchID></Extra><SwitchID>"),
    ],
)
def test_switch(cycle, monkeypatch, index, field):
    exercise(cycle, monkeypatch, index=index, field=field)


@pytest.mark.parametrize("index", positions("scsi"))
def test_unexpected_scsi(cycle, monkeypatch, index):
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(
            "</feed>",
            entry("VirtualSCSIClientAdapter", cycle.vios, "") + "</feed>",
        ),
    )


@pytest.mark.parametrize("index", positions("profiles")[2:5])
def test_collision(cycle, monkeypatch, index):
    exercise(cycle, monkeypatch, index=index, field=(">default<", ">saved<"))


@pytest.mark.parametrize(
    "index", [i for i in GUEST_OBSERVATIONS if VIOS_ONLY[i] != "create"]
)
@pytest.mark.parametrize(
    "field",
    [
        ("<DesiredProcessors>2", "<DesiredProcessors>4"),
        ("<PartitionID>7", "<CurrentMemory>8192</CurrentMemory><PartitionID>7"),
        ("<PartitionID>7", "<PartitionID>8"),
        (
            "<PartitionID>7",
            "<CurrentUncappedWeight>9</CurrentUncappedWeight><PartitionID>7",
        ),
        ("<PartitionUUID>", "<PartitionUUID>wrong"),
        (STAMP, STAMP.replace("example", "different")),
    ],
)
def test_current(cycle, monkeypatch, index, field):
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=field,
    )


@pytest.mark.parametrize("index", positions("summary"))
def test_summary_identity(cycle, monkeypatch, index):
    exercise(cycle, monkeypatch, index=index, field=(cycle.system, cycle.vios))


@pytest.mark.parametrize("index", positions("switch")[1:])
def test_switch_identity(cycle, monkeypatch, index):
    uid = cycle.guest.replace("2-", "5-", 1)
    switch = entry(
        "VirtualSwitch", uid, "<SwitchID>0</SwitchID><SwitchName>lab</SwitchName>"
    )
    exercise(
        cycle, monkeypatch, index=index, field=(switch, switch.replace(uid, cycle.vios))
    )


@pytest.mark.parametrize("index", positions("system"))
def test_system_state(cycle, monkeypatch, index):
    exercise(cycle, monkeypatch, index=index, field=(">operating<", ">standby<"))


@pytest.mark.parametrize("index", positions("member") + positions("profiles"))
def test_default_selection(cycle, monkeypatch, index):
    exercise(cycle, monkeypatch, index=index, field=(">default<", ">other<"))


@pytest.mark.parametrize("index", [1, 2, 3, 4, 5])
def test_owner_again(cycle, index):
    code, _, writes = cycle.cycle(index)
    assert (code, writes) == (1, (1, 1, 0))
    assert cycle.attach.called == (index > 1)
    assert cycle.save.called == (index > 3)


@pytest.mark.parametrize(
    "reply",
    [
        (index, old, new)
        for index in (14, 19)
        for old, new in (
            ("4,0211", "5,0211"),
            ("0211", "0411"),
            (",42,", ",44,"),
            (",lab", ",bad"),
        )
    ]
    + [
        (13, "7,default", "7,saved"),
        (18, "7,saved", "7,wrong"),
        (12, "Not Activated", "Running"),
        (12, STAMP, "private"),
        (17, "Not Activated", "Running"),
        (17, STAMP, "private"),
    ],
)
def test_native_changes(cycle, reply):
    code, _, writes = cycle.cycle(reply)
    assert (code, writes) == (1, (1, 1, 0))
    assert cycle.attach.called
    assert cycle.ssh.call_count > reply[0]
    assert cycle.save.called == (reply[0] >= 15)


@pytest.mark.parametrize(
    "index,old,new",
    [
        (index, old, new)
        for indices, old, new in (
            ((0, 5, 10, 15, 20), " frame", " other"),
            ((1, 4, 6, 11, 16, 21), "io,9,vioserver", "io,9,aixlinux"),
            ((2, 8, 13, 18, 22), "io,9,default", "io,8,default"),
            ((3, 9, 14, 19, 23), "io,9,2", "io,8,2"),
        )
        for index in indices
    ],
)
def test_native_observations(cycle, index, old, new):
    code, _, writes = cycle.cycle((index, old, new))
    assert code == 1
    assert writes == (int(index >= 4), int(index >= 5), int(index >= 20))
    assert cycle.attach.called == (index >= 10)
    assert cycle.save.called == (index >= 15)


@pytest.mark.parametrize("operation", ["attach", "save"])
@pytest.mark.parametrize("failure", ["lost", "interrupt"])
def test_child_failure(cycle, operation, failure):
    lost = failure == "lost"
    outcome = "FAIL" if lost else "INTERRUPTED"
    saving = operation == "save"
    assert cycle.cycle(failure + " " + operation) == (
        1 if lost else 130,
        report(
            "PASS",
            "SKIP",
            "required",
            attach="PASS" if saving else outcome,
            save=outcome if saving else "SKIP",
        ),
        (1, 1, 0),
    )
    assert cycle.attach.call_count == 1 and cycle.save.call_count == int(saving)
    assert cycle.ssh.call_count == (15 if saving else 10) + (4 if lost else 0)


REGISTRY_SELF = "http://www.iana.org/assignments/relation/self"
ATTACHED = positions("attach") + positions("network")[2:]


def added_link(
    lab, monkeypatch, index, target, *, role="SELF", valid=False, marker="<content"
):
    link = f'<link rel="{role}" href="{target}"/>'
    exercise(lab, monkeypatch, index=index, field=(marker, link + marker), valid=valid)


@pytest.mark.parametrize("index", ATTACHED)
@pytest.mark.parametrize(
    "shape", ["bound", "foreign", "alias", "foreign alias", "wrong switch"]
)
def test_switch_reference(cycle, monkeypatch, index, shape):
    path = cycle.documents["system"][0]
    uid = cycle.guest.replace("2-", "5-", 1)
    if shape.startswith("foreign"):
        path = path.replace(cycle.system, cycle.vios)
    if shape == "wrong switch":
        uid = cycle.vios
    if "alias" not in shape:
        path += "/VirtualSwitch"
    added_link(
        cycle,
        monkeypatch,
        index,
        path + "/" + uid,
        role="related",
        valid=shape == "bound",
    )


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize("marker", ['<link rel="SELF"', "<content>", "</feed>"])
@pytest.mark.parametrize(
    "link",
    [
        ("SELF", JOB_URL),
        ("SELF", "/rest/api/uom/jobs/J2"),
        ("SELF", "//" + JOB_URL),
        ("SELF", JOB_URL + "?"),
        ("SELF", JOB_URL + "#"),
        ("SELF", JOB_URL.replace("J1", "%4A1")),
        ("ſelf", JOB_URL),
        ("SELF", JOB_URL + ";other-job"),
        ("SELF", JOB_URL + "/44444444-4444-4444-8444-444444444444;extra"),
        (REGISTRY_SELF, JOB_URL),
        (REGISTRY_SELF, "/rest/api/uom/jobs/J2"),
    ],
)
def test_job_link(cycle, monkeypatch, index, marker, link):
    role, target = link
    valid = (
        role == "SELF"
        and target == JOB_URL
        and (marker != "</feed>" or index != positions("save")[0])
    )
    added_link(cycle, monkeypatch, index, target, role=role, valid=valid, marker=marker)


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "target", ["nulljobs/J1", "nulljobs/J2", "other/J1", "nulljobs/J1?", "nulljobs/J1#"]
)
def test_job_companion(cycle, monkeypatch, index, target):
    added_link(cycle, monkeypatch, index, target, valid=target == "nulljobs/J1")


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "relation",
    [
        "via",
        "related",
        "foreign",
        "absolute",
        "other host",
        "normalized",
        "query",
        "fragment",
    ],
)
def test_request_link(cycle, monkeypatch, index, relation):
    uid = cycle.vios if relation == "foreign" else cycle.guest
    role = "related" if relation == "related" else "via"
    path = f"LogicalPartition/{uid}/do/SaveCurrentConfig"
    if relation == "query":
        path += "?"
    if relation == "fragment":
        path += "#"
    if relation == "absolute":
        path = f"https://{cycle.profile['host']}:443/rest/api/uom/" + path
    if relation == "other host":
        path = "HTTPS://elsewhere.example/rest/api/uom/" + path
    if relation == "normalized":
        path = (
            f"/rest/api/uom/LogicalPartition/{cycle.vios}/../{uid}/do/SaveCurrentConfig"
        )
    url = f'<RequestURL rel="{role}" href="{path}"/>'
    if index in positions("job")[1:]:
        marker = (
            f'<RequestURL href="LogicalPartition/{cycle.guest}/do/SaveCurrentConfig"/>'
        )
        replacement = url
    else:
        marker = "<JobID>"
        replacement = url + marker
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, replacement),
        valid=relation == "via",
    )


@pytest.mark.parametrize(
    "index", GUEST_OBSERVATIONS + positions("profiles")[-2:] + positions("fresh")
)
@pytest.mark.parametrize("value", ["2", "4", "5", "invalid"])
def test_virtual_slot_limit(cycle, monkeypatch, index, value):
    limit = f"<MaximumVirtualIOSlots>{value}</MaximumVirtualIOSlots>"
    if index in GUEST_OBSERVATIONS:
        marker = "</LogicalPartition>"
        extra = f"<PartitionIOConfiguration>{limit}</PartitionIOConfiguration>"
    else:
        marker = "<ProfileVirtualIOAdapters>"
        extra = limit
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, extra + marker),
        valid=value == "5",
    )


def member_path(lab, name):
    docs = lab.documents
    root = docs["system"][0]
    original = docs["member"][0]
    return {
        "system": root,
        "io": docs["io"][0] + "/" + lab.vios,
        "list": docs["guest"][0],
        "guest": docs["guest"][0],
        "create": docs["list"][0] + "/" + lab.guest,
        "switch": root + "/VirtualSwitch/" + lab.guest.replace("2-", "5-", 1),
        "profiles": original,
        "member": original,
        "fresh": original.replace("4-", "6-", 1),
        "console": docs["console"][0] + "/" + lab.vios,
        "attach": docs["network"][0] + "/" + lab.guest.replace("2-", "7-", 1),
        "network": docs["network"][0] + "/" + lab.guest.replace("2-", "7-", 1),
    }[name]


MEMBERS = (
    GUEST_OBSERVATIONS
    + ATTACHED
    + [
        i
        for i, name in enumerate(VIOS_ONLY)
        if name in {"system", "io", "switch", "profiles", "member", "fresh", "console"}
    ]
)


XML_REPLIES = set(VIOS_ONLY) - {
    "login",
    "logout",
    "summary",
    "power",
    "delete",
    "absent",
}


def resource_marker(index):
    if index in SAVE_REPLIES:
        return "<JobResponse "
    if index in GUEST_OBSERVATIONS:
        return "<LogicalPartition "
    if index in ATTACHED:
        return "<ClientNetworkAdapter "
    if index not in MEMBERS:
        return "<feed "
    kind = {
        "console": "ManagementConsole",
        "system": "ManagedSystem",
        "io": "VirtualIOServer",
        "switch": "VirtualSwitch",
    }.get(VIOS_ONLY[index], "LogicalPartitionProfile")
    return f"<{kind} "


@pytest.mark.parametrize(
    "index,lost", list(replies(VIOS_ONLY, XML_REPLIES - {"job", "save"}))
)
def test_misplaced_job(cycle, monkeypatch, index, lost):
    failed = (
        f'<JobResponse xmlns="{WEB_NS}"><JobID>J1</JobID>'
        "<Status>COMPLETED_WITH_ERROR</Status></JobResponse>"
    )
    marker = f"</{resource_marker(index)[1:-1]}>"
    if index in SAVED_READS:
        marker = "<SettingID>18"
    exercise(
        cycle, monkeypatch, index=index, lost=lost, field=(marker, failed + marker)
    )


@pytest.mark.parametrize("index", SAVED_READS)
@pytest.mark.parametrize(
    "field",
    [
        ("<SettingID>18", "<JobID>J2</JobID><SettingID>18"),
        ("<SettingID>18", "<Status>COMPLETED_WITH_ERROR</Status><SettingID>18"),
        ("<SettingID>18", "<returnCode>1</returnCode><SettingID>18"),
        ("<SettingID>18", "<SettingID xmlns:a='other' a:JobId='J2'>18"),
    ],
)
def test_job_claim_in_profile(cycle, monkeypatch, index, field):
    exercise(cycle, monkeypatch, index=index, field=field)


@pytest.mark.parametrize("index,lost", list(replies(VIOS_ONLY, XML_REPLIES)))
def test_instance_type(cycle, monkeypatch, index, lost):
    prefix = "instance" if lost or index == SAVE_REPLIES[-1] else "xsi"
    declaration = (
        f'xmlns:{prefix}="http://www.w3.org/2001/XMLSchema-instance" '
        f'xmlns:web="{WEB_NS}" {prefix}:type="web:HttpErrorResponse" '
    )
    marker = resource_marker(index)
    if index in positions("profiles")[-2:]:
        uid = cycle.documents["member"][0].rsplit("/", 1)[1]
        marker += (
            f'xmlns="{UOM_NS}">\n        <Metadata><Atom><AtomID>{saved_uuid(uid)}'
        )
    field = marker.replace(" ", " " + declaration, 1)
    exercise(cycle, monkeypatch, index=index, field=(marker, field), lost=lost)


@pytest.mark.parametrize("index", SAVE_REPLIES)
@pytest.mark.parametrize(
    "declaration",
    [
        ("<content>", '<title type="text">JobResponse</title><content>', True),
        ("<content>", '<title type="html">JobResponse</title><content>', False),
        ("<content>", '<content type="application/xml; type=JobResponse">', True),
        (
            "<content>",
            '<content type="application/xml; type=HttpErrorResponse">',
            False,
        ),
        ("<content>", '<content TYPE="application/xml">', False),
        ("<content>", '<content xmlns:x="other" x:type="application/xml">', False),
        ("<JobID>", '<JobID xmlns:q="other" q:type="HttpErrorResponse">', False),
        ("<JobResponse ", '<JobResponse type="JobResponse" ', False),
        ("<Status>", '<Status TYPE="HttpErrorResponse">', False),
        ("<link ", '<link type="application/xml" ', False),
    ],
)
def test_atom_type(cycle, monkeypatch, index, declaration):
    marker, replacement, valid = declaration
    exercise(cycle, monkeypatch, index=index, field=(marker, replacement), valid=valid)


@pytest.mark.parametrize("index", MEMBERS)
@pytest.mark.parametrize(
    "shape", ["valid", "foreign", "unsupported", "other console", "slashes", "unicode"]
)
def test_member_reference(cycle, monkeypatch, index, shape):
    target = member_path(cycle, VIOS_ONLY[index])
    role = "SELF"
    if shape == "foreign":
        target = target.rpartition("/")[0] + "/99999999-1111-4111-8111-111111111111"
    if shape == "unsupported":
        role = REGISTRY_SELF
    if shape == "other console":
        role = "MANAGEMENT_CONSOLE"
        target = cycle.documents["console"][0] + "/" + cycle.guest
    if shape == "slashes":
        target = "//" + target
    if shape == "unicode":
        role = "ſelf"
    added_link(cycle, monkeypatch, index, target, role=role, valid=shape == "valid")


@pytest.mark.parametrize(
    "index",
    [
        i
        for i, name in enumerate(VIOS_ONLY)
        if name
        in {
            "system",
            "io",
            "switch",
            "list",
            "guest",
            "console",
            "profiles",
            "scsi",
            "network",
            "create",
        }
    ],
)
@pytest.mark.parametrize(
    "shape", ["valid", "foreign", "unsupported", "query", "fragment"]
)
def test_feed_reference(cycle, monkeypatch, index, shape):
    name = VIOS_ONLY[index]
    if name == "switch":
        target = cycle.documents["system"][0] + "/VirtualSwitch"
    elif name == "scsi":
        target = cycle.documents["guest"][0] + "/VirtualSCSIClientAdapter"
    else:
        target = cycle.documents["list" if name == "create" else name][0]
    if shape == "foreign":
        target += "/" + cycle.vios
    if shape == "query":
        target += "?"
    if shape == "fragment":
        target += "#"
    role = REGISTRY_SELF if shape == "unsupported" else "SELF"
    added_link(
        cycle,
        monkeypatch,
        index,
        target,
        role=role,
        marker="</feed>",
        valid=shape == "valid",
    )


@pytest.mark.parametrize("index", positions("system"))
@pytest.mark.parametrize("shape", ["valid", "wrong system", "unknown", "stale"])
def test_system_links(cycle, monkeypatch, index, shape):
    base = cycle.documents["system"][0]
    group = "Other" if shape == "unknown" else "AssociatedVirtualIOServers"
    uid = cycle.guest if shape == "stale" else cycle.vios
    if shape == "wrong system":
        base = base.replace(cycle.system, cycle.guest)
    marker = "<State>"
    link = (
        f'<{group}><link rel="related" href="{base}/VirtualIOServer/{uid}"/></{group}>'
    )
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, link + marker),
        valid=shape == "valid",
    )


def captured_save(cycle):
    host = cycle.profile["host"].lower()
    cycle.profile["host"] = cycle.argv[cycle.argv.index("--hmc-host") + 1] = host
    sample = SCRIPT.parents[1] / "tests/fixtures/live/save-current-fresh.xml"
    reply = sample.read_text().replace(
        "https://hmc.test:443", f"https://{cycle.profile['host']}:443"
    )
    return reply.replace(LPAR, cycle.guest)


@pytest.mark.parametrize("index", positions("job")[1:])
def test_captured_save(cycle, monkeypatch, index):
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(job_reply(cycle), captured_save(cycle)),
        valid=True,
    )


@pytest.mark.parametrize("index", SAVE_REPLIES)
def test_rotating_job_links(cycle, monkeypatch, index):
    reply = captured_save(cycle)
    start = reply.index('<link rel="SELF"')
    end = reply.index("<author>")
    marker = f'<link rel="SELF" href="{JOB_URL}"/>'
    exercise(
        cycle, monkeypatch, index=index, field=(marker, reply[start:end]), valid=True
    )


@pytest.mark.parametrize(
    "index", positions("profiles") + positions("member") + positions("fresh")
)
@pytest.mark.parametrize("shape", ["bound", "other parent", "misplaced", "normalized"])
def test_profile_parent_link(cycle, monkeypatch, index, shape):
    parent = cycle.documents["system"][0]
    if shape == "other parent":
        parent = parent.replace(cycle.system, cycle.guest)
    if shape == "normalized":
        parent = parent.replace(cycle.system, cycle.vios + "/../" + cycle.system)
    tag = "AssociatedManagedSystem" if shape != "misplaced" else "Other"
    marker = "<ProfileName>"
    field = f'<{tag} rel="related" href="{parent}"/>' + marker
    exercise(
        cycle, monkeypatch, index=index, field=(marker, field), valid=shape == "bound"
    )


@pytest.mark.parametrize("index", positions("network")[2:] + positions("attach"))
@pytest.mark.parametrize(
    "shape", ["bound", "other parent", "unsupported", "slashes", "query", "fragment"]
)
def test_switch_association(cycle, monkeypatch, index, shape):
    base = cycle.documents["system"][0]
    uid = cycle.guest.replace("2-", "5-", 1)
    if shape == "other parent":
        base = base.replace(cycle.system, cycle.guest)
    rel = "other" if shape == "unsupported" else "related"
    href = f"{base}/VirtualSwitch/{uid}"
    if shape == "slashes":
        href = "//" + href
    if shape == "query":
        href += "?"
    if shape == "fragment":
        href += "#"
    link = (
        f'<AssociatedVirtualSwitch><link rel="{rel}" href="{href}"/>'
        "</AssociatedVirtualSwitch>"
    )
    marker = "<LocalPartitionID>"
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, link + marker),
        valid=shape == "bound",
    )


@pytest.mark.parametrize("index", GUEST_OBSERVATIONS)
@pytest.mark.parametrize("value,configured", [("4", False), ("4", True), ("5", True)])
def test_current_slot_limit(cycle, monkeypatch, index, value, configured):
    limit = "<MaximumVirtualIOSlots>6</MaximumVirtualIOSlots>" if configured else ""
    limit += f"<CurrentMaximumVirtualIOSlots>{value}</CurrentMaximumVirtualIOSlots>"
    marker = "</LogicalPartition>"
    group = f"<PartitionIOConfiguration>{limit}</PartitionIOConfiguration>"
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, group + marker),
        valid=value == "5",
    )


@pytest.mark.parametrize("index", positions("profiles")[-2:])
@pytest.mark.parametrize("shape", ["bound", "wrong", "unsupported"])
@pytest.mark.parametrize("parent", [True, False])
def test_combined_profile_links(cycle, monkeypatch, index, shape, parent):
    original = cycle.documents["member"][0]
    fresh = original.replace("4-", "6-", 1)
    if parent:
        marker = "<ProfileName>saved"
        target = cycle.documents["system"][0]
        if shape == "wrong":
            target = target.replace(cycle.system, cycle.guest)
        role = "unknown" if shape == "unsupported" else "related"
        altered = f'<AssociatedManagedSystem rel="{role}" href="{target}"/>' + marker
    else:
        marker = f"<id>{fresh.split('/')[-1]}</id>"
        target = original if shape == "wrong" else fresh
        role = REGISTRY_SELF if shape == "unsupported" else "SELF"
        altered = marker + f'<link rel="{role}" href="{target}"/>'
    exercise(
        cycle, monkeypatch, index=index, field=(marker, altered), valid=shape == "bound"
    )


@pytest.mark.parametrize("index", positions("io"))
@pytest.mark.parametrize("shape", ["bound", "wrong", "unsupported"])
def test_control_child_links(cycle, monkeypatch, index, shape):
    parent = cycle.guest if shape == "wrong" else cycle.vios
    role = "unknown" if shape == "unsupported" else "related"
    target = f"/rest/api/uom/VirtualIOServer/{parent}/VolumeGroup/{cycle.system}"
    marker = "</VirtualIOServer>"
    record = f'<StoragePools><link rel="{role}" href="{target}"/></StoragePools>'
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, record + marker),
        valid=shape == "bound",
    )


@pytest.mark.parametrize("index", positions("system"))
@pytest.mark.parametrize("shape", ["bound", "stale", "wrong", "unsupported"])
def test_system_switches(cycle, monkeypatch, index, shape):
    base = cycle.documents["system"][0]
    if shape == "wrong":
        base = base.replace(cycle.system, cycle.guest)
    uid = cycle.guest.replace("2-", "5-", 1) if shape != "stale" else cycle.vios
    role = "unknown" if shape == "unsupported" else "related"
    link = f'<link rel="{role}" href="{base}/VirtualSwitch/{uid}"/>'
    marker = "<State>"
    field = f"""<AssociatedSystemIOConfiguration><AssociatedSystemVirtualNetwork>
    <VirtualSwitches>{link}</VirtualSwitches></AssociatedSystemVirtualNetwork>
    </AssociatedSystemIOConfiguration>"""
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, field + marker),
        valid=shape == "bound",
    )


@pytest.mark.parametrize("index", GUEST_OBSERVATIONS)
def test_guest_parent_spelling(cycle, monkeypatch, index):
    original = cycle.documents["system"][0]
    indirect = original.replace(cycle.system, cycle.vios + "/../" + cycle.system)
    exercise(cycle, monkeypatch, index=index, field=(original, indirect))


def guest_associations():
    for index in GUEST_OBSERVATIONS:
        yield index, "selected"
        yield index, "default"
        if index > VIOS_ONLY.index("attach"):
            yield index, "adapter"
        if index > VIOS_ONLY.index("save"):
            yield index, "fresh"


@pytest.mark.parametrize("index,role", list(guest_associations()))
@pytest.mark.parametrize("shape", ["ordinary", "case", "declared", "conflict", "feed"])
def test_guest_link_attributes(cycle, monkeypatch, index, role, shape):
    member = cycle.documents["member"][0]
    host = cycle.profile["host"]
    base = f"https://{host.lower()}:443"
    fresh = f"https://{host}:443" + member.replace("4-", "6-", 1)
    marker = {
        "selected": f'<AssociatedPartitionProfile href="{base}{member}" rel="related"',
        "default": '<PartitionProfiles><link rel="related"',
        "fresh": f'<link rel="related" href="{fresh}"',
        "adapter": '<ClientNetworkAdapters><link rel="related"',
    }[role]
    kind = "ClientNetworkAdapter" if role == "adapter" else "LogicalPartitionProfile"
    other = "VirtualSwitch" if role == "adapter" else "ClientNetworkAdapter"
    media = "application/vnd.ibm.powervm.uom+xml"
    replacement = {
        "ordinary": marker + ' kxe="false"',
        "case": marker.replace('"related"', '"RELATED"'),
        "declared": marker + f' type="{media}; type={kind}"',
        "conflict": marker + f' type="{media}; type={other}"',
        "feed": marker + ' type="application/atom+xml; type=feed"',
    }[shape]
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(marker, replacement),
        valid=shape == "ordinary",
    )


@pytest.mark.parametrize("index", GUEST_OBSERVATIONS)
@pytest.mark.parametrize(
    "shape", ["absolute", "relative", "slashes", "query", "fragment"]
)
def test_guest_parent_reference(cycle, monkeypatch, index, shape):
    root = cycle.documents["system"][0]
    absolute = f"https://{cycle.profile['host'].lower()}:443{root}"
    replacement = {
        "absolute": absolute.replace(cycle.system, cycle.system.upper()),
        "relative": root,
        "slashes": "//" + root,
        "query": absolute + "?",
        "fragment": absolute + "#",
    }[shape]
    exercise(
        cycle,
        monkeypatch,
        index=index,
        field=(absolute, replacement),
        valid=shape in {"absolute", "relative"},
    )
