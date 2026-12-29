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
from resource_uuid_cases import INVALID_UUIDS, MIXED

from hmcpctl import api
from hmcpctl import config as settings
from hmcpctl.documents.common import UOM_NS
from hmcpctl.xmlutil import ATOM_NS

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
        return_value=api.ResourceSnapshot(system, frame, "operating", {})
    )
    client.memory_limits = []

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

    def run(code, commit=SHA, *, reads=0, listings=0, omitted=None):
        monkeypatch.setattr(script, "ControlClient", facade.HMCClient)
        client.omitted = omitted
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
            facade.HMCClient.assert_called_once_with(config, script.arguments(argv))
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
    entry = f"""<entry xmlns="{ATOM_NS}"><id>{profile}</id>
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
        "system": (system, feed(captured_system_entry(lab.system, lab.frame))),
        "list": (system + "/LogicalPartition", feed(partition)),
        "io": (system + "/VirtualIOServer", feed(vios)),
        "guest": (guest, feed(partition)),
        "profiles": (profiles, feed(entry)),
        "member": (member, entry),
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
    lab.argv[-3:] = [
        "--approve-read",
        "--control-lpar",
        "other",
        "--control-uuid",
        lab.guest,
    ]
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
            assert lab.script.main(lab.argv) == code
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
        out, err = capsys.readouterr()
        result = {0: "PASS", 1: "FAIL", 2: "FAIL", 130: "INTERRUPTED"}[code]
        sha = SHA if code != 2 else "unavailable"
        assert (
            not err
            and out
            == f"lpar-lifecycle baseline commit={sha} {result} cleanup=not-needed\n"
        )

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
    if tail[0] == "--lpar":
        control.argv.extend(tail)
    else:
        control.argv[-4:] = tail
    control.check(2)


def test_control_wrong_uuid(control):
    control.argv[-1] = control.vios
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
    for i, uid in enumerate((member.split("/")[-1], control.system, control.guest), 1):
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
        lab.argv[-4:] = ["--lpar", "free"]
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
        system_uuid=uid,
        control_uuid=None,
    )
    config = api.HMCConfig.from_mapping(dict(control.profile, host="hmc.test"))

    async def read():
        async with control.script.ControlClient(config, args) as client:
            return await client.get_managed_system(uid)

    with respx.mock(base_url="https://hmc.test:443") as router:
        mock_session(router)
        router.get(path).respond(200, text=body)
        if conflict:
            with pytest.raises(ValueError):
                asyncio.run(read())
        else:
            assert asyncio.run(read())
        assert_no_mutating_requests(router)


@pytest.mark.parametrize("position", [1, 2])
def test_missing_detail(lab, position):
    lab.run(1, omitted=position)
