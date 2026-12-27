"""The Ethernet-only network group (#2541), from the runner to recovery, over mocked HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import test_live_network_switch
from live_connection import offline_hmc_config
from storage.volume_group_fixtures import feed
from test_live_network_arm import (
    FOREIGN,
    LPAR,
    SYSTEM,
    SYSTEM_ID,
    network,
    runner,
)
from test_live_network_rest import FRAME, OWNER
from test_live_network_switch import HTTP, ROUND_TRIP, VIOS, Row, _refusal
from test_live_network_target import APPROVED

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
import live_network
import live_test_recovery
import run_release_window
from live_test import config as live_config
from live_test.recovery import network as recovery

CORE = network.CORE_GROUP
#: The shared fixture: an HMC that keeps its networks and adapters.
hmc = test_live_network_switch.hmc
_NONE = "No results were found.\n"
_LISTINGS = ("lssyscfg ", "lshwres ", "lslabelvios ")


@dataclass
class Lab:
    """The mocked HMC, the commands it got, and the run's private results file."""

    http: HTTP
    results: Path
    partition: str = f"{LPAR},3,Not Activated,1\n"
    #: The vSCSI listing, by which the full group finds the serving VIOS.
    servers: str = _NONE
    commands: list[str] = field(default_factory=list)

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.http.writes]

    def run(self, *, group: str = CORE, target: Any = APPROVED, **settings: Any) -> int:
        """Run *group* as the wrapper does, after the credentials are known."""
        self.results = self.results.with_name(f"test-results-{group}.json")
        config = live_config.LiveTestConfig(
            system_name=SYSTEM,
            lp3_name=LPAR,
            network_target_json=json.dumps(target) if target else "",
            **settings,
        )
        return asyncio.run(
            runner.main(
                None,
                str(self.results),
                group=group,
                config=config,
                hmc_config=offline_hmc_config(),
            )
        )

    def rows(self) -> list[dict[str, Any]]:
        return json.loads(self.results.read_text())["results"]

    def recover(
        self, change: Callable[[dict], Any] = lambda document: None
    ) -> tuple[int, str]:
        """What the recovery script returns and prints for this run's changed file."""
        document = json.loads(self.results.read_text())
        change(document)
        self.results.write_text(json.dumps(document))
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = live_test_recovery.main(["--results", str(self.results)])
        return code, printed.getvalue()


@pytest.fixture
def lab(hmc, tmp_path, monkeypatch) -> Lab:
    served = Lab(hmc, tmp_path / network.CORE_RESULT)
    get = hmc._get
    unused = (
        f"{FRAME}/NetworkBridge",
        *(f"{OWNER}/{kind}" for kind in network._ADAPTER_TYPES[1:]),
    )

    def answer(path, kind, request):
        # Subtask 2 also lists what the round trip never reads.
        if path in unused:
            return httpx.Response(200, text=feed(path))
        return get(path, kind, request)

    async def command(_config, cmd, **_options):
        served.commands.append(cmd)
        if "--rsubtype scsi" in cmd:
            return served.servers
        return served.partition if "resource_config" in cmd else _NONE

    monkeypatch.setattr(hmc, "_get", answer)
    for module in (
        "ssh.io_inventory",
        "ssh.vios_labels",
        "ssh.profiles",
        "server_tools.command",
    ):
        monkeypatch.setattr(
            f"hmcpctl.{module}.run_hmc_command", AsyncMock(side_effect=command)
        )
    monkeypatch.setattr(runner, "_bootstrap_config", offline_hmc_config)
    monkeypatch.setattr(runner.evidence, "destination_is_ignored", lambda _path: True)
    monkeypatch.chdir(tmp_path)
    return served


def script_run(
    lab: Lab, monkeypatch, *arguments: str, target: Any = APPROVED, candidate=None
) -> Path:
    """Run the arm's script in the current directory; return its passed results file.

    The run counts as one of the clean checkout *candidate*.
    """
    config = live_config.LiveTestConfig(
        system_name=SYSTEM, lp3_name=LPAR, network_target_json=json.dumps(target)
    )
    with monkeypatch.context() as patch:
        patch.setenv("HMC_SCHEMA_VERSION", "V1_0")
        patch.setattr(live_config.LiveTestConfig, "from_env_file", lambda: config)
        patch.setattr(runner, "_bootstrap_config", lambda *_: offline_hmc_config())
        observed = ("V10R3M1060", "POWER10")
        patch.setattr(runner.evidence, "read_environment", lambda: observed)
        if candidate:
            patch.setattr(runner.evidence, "repository_root", lambda: candidate)
        assert live_network.main(list(arguments)) == 0
    group = CORE if arguments else "network"
    lab.results = Path(f"test-results-{group}.json").absolute()
    return lab.results


# ---------------------------------------------------------------------------
# The route: selection, target gate and exact writes
# ---------------------------------------------------------------------------


def test_the_group_sends_only_the_four_ethernet_writes(lab):
    before = dict(lab.http.networks), dict(lab.http.adapters)

    assert lab.run() == 0

    assert lab.writes() == ROUND_TRIP
    assert (lab.http.networks, lab.http.adapters) == before
    assert all(cmd.startswith(_LISTINGS) for cmd in lab.commands)
    rows = lab.rows()
    assert {row["subtask"] for row in rows} == {2, 9}
    assert {row["status"] for row in rows} == {"PASS"}
    assert not [row for row in rows if row["tool"] == "refusal tests"]


def test_only_the_full_script_writes_beyond_the_round_trip(lab, monkeypatch):
    """The release window's own command, then the same script as an operator runs it."""
    lab.servers = f"{VIOS},1,12,server,3,2\n"
    config = live_config.LiveTestConfig(
        system_name=SYSTEM, lp3_name=LPAR, network_target_json=json.dumps(APPROVED)
    )
    entry = run_release_window._network_approval(vars(config))
    authorization = {"candidate": "", "mutation_boundary": {"network": [entry]}}
    monkeypatch.setattr(run_release_window, "git", lambda *_: "")
    with monkeypatch.context() as patch:
        patch.setattr(live_config.LiveTestConfig, "from_env_file", lambda: config)
        result, (script, *arguments), _ = run_release_window._command(
            "network", {"root": Path.cwd(), "authorization": authorization}
        )
    assert script == "scripts/live_network.py"
    # What these write is tested with the full group.
    storage, labels = AsyncMock(), AsyncMock()
    monkeypatch.setattr(network._Arm, "client_round_trip", storage)
    monkeypatch.setattr(network._Arm, "label_round_trips", labels)

    assert script_run(lab, monkeypatch, *arguments) == result
    assert lab.writes() == ROUND_TRIP
    assert all(cmd.startswith(_LISTINGS) for cmd in lab.commands)
    storage.assert_not_awaited()
    labels.assert_not_awaited()

    lab.http.writes.clear()
    script_run(lab, monkeypatch)
    writes = lab.writes()
    assert writes[:4] == ROUND_TRIP and len(writes) == 8  # Two refusal tests.
    assert [call.args[0] for call in storage.await_args_list] == [
        "VirtualSCSIClientAdapter",
        "VirtualFibreChannelClientAdapter",
    ]
    labels.assert_awaited_once()


def test_the_round_trip_alone_commands_only_partition_listings(lab):
    config = live_config.LiveTestConfig(
        system_name=SYSTEM, lp3_name=LPAR, network_target_json=json.dumps(APPROVED)
    )
    state = runner.RunState(config=config, group=CORE)

    async def round_trip():
        async with runner.served_client() as client:
            await network.mutate_virtual_networking(client, state)

    asyncio.run(round_trip())

    assert lab.writes() == ROUND_TRIP
    # The adapter delete also reads the partition's description, to check its owner.
    assert network.partition_listing(SYSTEM, LPAR) in lab.commands
    assert all(cmd.startswith("lssyscfg -r lpar ") for cmd in lab.commands)


#: Targets the run may not start with.
UNUSABLE: dict[str, Any] = {
    "none": None,
    "another system": APPROVED | {"system_name": "other"},
    "another partition": APPROVED | {"partition_name": "other"},
    "an extra key": APPROVED | {"extra": 1},
}


@pytest.mark.parametrize("target", UNUSABLE.values(), ids=UNUSABLE)
def test_the_group_does_not_start_without_its_own_target(lab, capsys, target):
    assert lab.run(target=target) == 1

    assert network.network_target.SETTING in capsys.readouterr().out
    assert not lab.http.counts and not lab.commands
    assert not lab.results.exists()


@pytest.mark.parametrize("target", UNUSABLE.values(), ids=UNUSABLE)
def test_subtask_9_checks_the_target_again_before_its_first_read(lab, target):
    config = live_config.LiveTestConfig(
        system_name=SYSTEM,
        lp3_name=LPAR,
        network_target_json=json.dumps(target) if target else "",
    )
    state = runner.RunState(config=config, group=CORE)

    asyncio.run(network.mutate_virtual_networking(None, state))

    assert [(row["tool"], row["status"]) for row in state.results] == [
        ("network target", "FAIL")
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"hmc_uuid": FOREIGN},
        {"system_uuid": FOREIGN},
        {"partition_uuid": FOREIGN},
        {"switch_id": 7},
        {"vlan_id": 3100},
    ],
    ids=lambda change: next(iter(change)),
)
def test_a_reading_off_the_target_stops_the_group_before_a_write(lab, change):
    assert lab.run(target=APPROVED | change) == 1

    assert lab.writes() == []
    last = lab.rows()[-1]
    assert (last["subtask"], last["tool"], last["status"]) == (
        9,
        "network target",
        "FAIL",
    )


def test_a_skipped_step_fails_the_group(lab):
    # Subtask 2 also fails, on its target row, so ask for the skip alone.
    lab.partition = f"{LPAR},3,Running,1\n"

    assert lab.run() == 1

    assert lab.writes() == []
    skip = {"status": "SKIP"}
    assert runner._skips_fail(CORE, [skip])
    assert not runner._skips_fail("network", [skip])
    assert not runner._skips_fail(CORE, [{"status": "PASS"}])


def test_the_group_has_one_selection_and_fresh_results(lab):
    folder = lab.results.parent
    assert runner._prepare_selection(None, CORE, str(lab.results)) == ([2, 9], [])
    for subtask, group, name in (
        (9, None, network.CORE_RESULT),
        (None, "network", network.CORE_RESULT),
        (None, CORE, "test-results-network.json"),
        (9, CORE, network.CORE_RESULT),
    ):
        with pytest.raises(ValueError):
            runner._prepare_selection(subtask, group, str(folder / name))
    (folder / "test-results-network-core-observations.json").write_text("{}")
    with pytest.raises(ValueError, match="Preserve prior"):
        runner._prepare_selection(None, CORE, str(lab.results))


# ---------------------------------------------------------------------------
# The row that skips the refusal tests of the full group
# ---------------------------------------------------------------------------

MARK = "refusal tests"
NEW = "hmc_create_virtual_network"


def _refuse_create(lab: Lab, monkeypatch, *, effect: bool) -> None:
    """Refuse each network create, which with *effect* the HMC still carries out."""
    put = lab.http._put

    def answer(path, kind, request):
        if kind != "VirtualNetwork":
            return put(path, kind, request)
        if effect:
            put(path, kind, request)
        return _refusal(500, "refused")

    monkeypatch.setattr(lab.http, "_put", answer)


def _at(document: dict, tool: str) -> int:
    (index,) = [i for i, r in enumerate(document["results"]) if r["tool"] == tool]
    return index


def _set(tool: str, /, **fields: Any) -> Callable[[dict], None]:
    return lambda doc: doc["results"][_at(doc, tool)].update(fields)


def _move(tool: str, step: int) -> Callable[[dict], None]:
    def change(document):
        rows, index = document["results"], _at(document, tool)
        rows.insert(index + step, rows.pop(index))

    return change


def _drop(tool: str) -> Callable[[dict], None]:
    return lambda doc: doc["results"].pop(_at(doc, tool))


def _copy(tool: str, /, **fields: Any) -> Callable[[dict], None]:
    """Add a second row like *tool*'s, with *fields*, just after it."""

    def change(document):
        index = _at(document, tool)
        document["results"].insert(index, document["results"][index] | fields)

    return change


@pytest.mark.parametrize("effect", [False, True])
def test_a_failed_create_reads_clean_with_its_skip_row(lab, monkeypatch, effect):
    _refuse_create(lab, monkeypatch, effect=effect)

    assert lab.run(group="network") == 1

    assert MARK in [row["tool"] for row in lab.rows()]
    assert lab.recover()[0] == 0


def test_a_skipped_create_reads_clean_until_its_skip_row_moves(lab):
    used = {"vlan_range_start": 3100, "vlan_range_end": 3100}
    lab.run(group="network", target=None, **used)
    assert lab.writes() == []

    assert lab.recover()[0] == 0
    code, printed = lab.recover(_copy(NEW, tool=f"{NEW} (create)"))

    assert code == 2 and MARK in printed


#: What a failed create's file shows after damage to the row or to what it follows.
DAMAGED: dict[str, Callable[[dict], Any]] = {
    "subtask": _set(MARK, subtask=2),
    "note": _set(MARK, note="another reason"),
    "status": _set(MARK, status="PASS"),
    "data": _set(MARK, data="x"),
    "two rows": _copy(MARK),
    "lost": _drop(MARK),
    "title": _set(MARK, tool="refusal"),
    "earlier": _move(MARK, -1),
    "later": _move(MARK, 1),
    "create reply": _set(f"{NEW} (create)", status="PASS"),
    "no create reply": _drop(f"{NEW} (create)"),
    "create passed": _set(NEW, status="PASS", result="passed", note=""),
    "create note": _set(NEW, note="unmet: network-listed"),
    "delete skip": _set("hmc_delete_virtual_network", note="another reason"),
}


@pytest.mark.parametrize("change", DAMAGED.values(), ids=DAMAGED)
def test_a_damaged_refusal_skip_row_is_reported(lab, monkeypatch, change):
    _refuse_create(lab, monkeypatch, effect=False)
    lab.run(group="network")

    code, printed = lab.recover(change)

    assert code == 2 and MARK in printed


def test_a_passed_round_trip_has_no_refusal_skip_row(lab):
    assert lab.run(group="network") == 0
    assert lab.recover()[0] == 0
    note = "the Ethernet round trip did not complete"
    fields = {"tool": MARK, "status": "SKIP", "result": "skipped", "note": note}

    code, printed = lab.recover(_copy("hmc_delete_virtual_network", **fields))

    assert code == 2 and MARK in printed


@pytest.mark.parametrize("effect", [False, True])
@pytest.mark.parametrize("trace", ["assertion", "call"])
def test_a_file_from_before_the_row_is_not_reported(lab, monkeypatch, effect, trace):
    """Before #2506 the round trip sent the duplicate itself."""
    _refuse_create(lab, monkeypatch, effect=effect)
    lab.run(group="network")

    def older(document):
        _drop(MARK)(document)
        rows = document["results"]
        if trace == "assertion":
            rows[_at(document, NEW)]["note"] += ", duplicate-vlan-refused"
        else:
            _copy(f"{NEW} (create)", tool=f"{NEW} (duplicate VLAN)")(document)

    assert lab.recover(older)[0] == 0


# ---------------------------------------------------------------------------
# Recovery of the Ethernet-only group's file
# ---------------------------------------------------------------------------

#: Words of the steps this group leaves out. No recovery message may name one.
LEFT_OUT = ("scsi", "fibre", "vfc", "fc-port", "label", "mapping", "refusal", "paired")
RUN = f"{network.NAME_PREFIX}vlan{APPROVED['vlan_id']}-"
BASELINE = f"hmc_list_adapters ({network._ETHERNET}, baseline)"


def _quiet(lab: Lab, printed: str) -> bool:
    """Whether recovery read and named nothing of the steps left out."""
    named = [word for word in LEFT_OUT if word in printed.lower()]
    return not named and not lab.commands


def _run_fields(**fields: Any) -> Callable[[dict], None]:
    return lambda doc: doc["run"].update(fields)


def test_recovery_reads_a_clean_file(lab):
    assert lab.run() == 0
    lab.commands.clear()

    code, printed = lab.recover()

    assert code == 0 and _quiet(lab, printed)
    assert lab.writes() == ROUND_TRIP


@pytest.mark.parametrize("fault", ["create", "target", "state", "system"])
def test_recovery_reads_a_failed_run_that_left_nothing(lab, monkeypatch, fault):
    if fault == "create":
        _refuse_create(lab, monkeypatch, effect=False)
    elif fault == "state":
        lab.partition = f"{LPAR},3,Running,1\n"
    elif fault == "system":
        # The round trip's own read, after the one of subtask 2.
        lab.http.replies["GET", "ManagedSystem", 2] = lambda: _refusal(500, "x")
    change = {"switch_id": 7} if fault == "target" else {}
    assert lab.run(target=APPROVED | change) == 1
    lab.commands.clear()

    code, printed = lab.recover()

    assert code == 0 and _quiet(lab, printed)


@pytest.mark.parametrize(
    ("kind", "count"),
    [("VirtualNetwork", 2), ("VirtualNetwork", 4), ("ClientNetworkAdapter", 4)],
)
def test_recovery_reads_an_interrupted_file(lab, kind, count):
    def interrupt():
        raise KeyboardInterrupt

    lab.http.events["GET", kind, count] = interrupt
    with pytest.raises(KeyboardInterrupt):
        lab.run()
    left = any(row.name.startswith(RUN) for row in lab.http.networks.values())
    lab.commands.clear()

    code, printed = lab.recover()

    assert code == 2 and "PARTIAL" in printed and _quiet(lab, printed)
    assert ("network left on the test VLAN" in printed) is left


#: Each kind of damage: the file cannot be trusted, and recovery says why.
UNTRUSTED: dict[str, tuple[Callable[[dict], Any], str]] = {
    "no group": (lambda doc: doc["run"].pop("group"), "group and subtasks"),
    "another group": (_run_fields(group="round2"), "group and subtasks"),
    "other subtasks": (_run_fields(subtasks=[2]), "group and subtasks"),
    "no completion": (lambda doc: doc["run"].pop("partial"), "completion unconfirmed"),
    "no rows": (lambda doc: doc.update(results=[]), "rows of both subtasks"),
    "bad rows": (lambda doc: doc.update(results="x"), "rows of both subtasks"),
    "no ST9 rows": (
        lambda doc: doc.update(
            results=[row for row in doc["results"] if row["subtask"] == 2]
        ),
        "rows of both subtasks",
    ),
    "no subtask": (_set(NEW, subtask=None), "does not name its subtask"),
    "listed subtask": (_set(NEW, subtask=[9]), "does not name its subtask"),
    "listed title": (_set(NEW, tool=[NEW]), "does not name its subtask"),
    "no title": (_set(NEW, tool=None), "does not name its subtask"),
    "refusal test": (_set(NEW, tool=MARK), "leaves out: 'refusal tests'"),
    "label": (_set(NEW, tool="hmc_set_vios_fc_port_label"), "leaves out"),
    "no target": (
        lambda doc: doc["config"].update(network_target_json=""),
        "needs the approved target",
    ),
    "another VLAN": (
        lambda doc: doc["artifacts"].update(test_vlan_id=12),
        f"VLAN '12' is not the target's {APPROVED['vlan_id']}: check both",
    ),
    "another partition": (
        lambda doc: doc["config"].update(lp3_name="other"),
        "names another system or partition",
    ),
    "no system": (lambda doc: doc["config"].pop("system_name"), "names another system"),
    "no config": (lambda doc: doc.pop("config"), "needs the approved target"),
    "no baseline": (_drop(BASELINE), "without a saved client-adapter baseline"),
}


@pytest.mark.parametrize(("change", "words"), UNTRUSTED.values(), ids=UNTRUSTED)
def test_recovery_reports_a_damaged_file(lab, change, words):
    lab.run()

    code, printed = lab.recover(change)

    assert code == 2 and words in printed


@pytest.mark.parametrize(
    "tool", [MARK, "duplicate_vlan_test", "hmc_add_vscsi_adapter (paired)"]
)
def test_a_left_out_step_of_subtask_2_is_reported(lab, tool):
    lab.run()

    code, printed = lab.recover(_copy(NEW, subtask=2, tool=tool))

    assert code == 2 and f"leaves out: {tool!r}" in printed


def test_a_full_file_that_lost_its_group_still_names_what_is_left(lab):
    """Without the approved target, only the run's own VLAN says where to look."""
    lab.run(group="network", target=None)
    vlan = json.loads(lab.results.read_text())["artifacts"]["test_vlan_id"]
    lab.http.networks[FOREIGN] = Row(vlan, name="left-behind")

    code, printed = lab.recover(lambda doc: doc["run"].pop("group"))

    assert code == 2 and "left-behind" in printed
    assert "group and subtasks" in printed and "leaves out" not in printed
    document = json.loads(lab.results.read_text())
    scsi = "VirtualSCSIClientAdapter"
    document["results"].append(
        {
            "subtask": 9,
            "tool": f"hmc_list_adapters ({scsi}, baseline)",
            "status": "PASS",
            "data": [],
        }
    )
    inputs = recovery.network_inputs_from_document(document, [2, 9])
    assert inputs is not None and scsi in inputs.adapters


def _keep(change: Callable[[dict], Any] = lambda document: None):
    """Lose every ST9 row, then make *change*."""

    def lose(document):
        rows = [row for row in document["results"] if row["subtask"] == 2]
        document["results"] = rows
        change(document)

    return lose


@pytest.mark.parametrize("vlan", [APPROVED["vlan_id"], 12])
def test_recovery_names_a_network_left_even_without_its_rows(lab, vlan):
    lab.run()
    lab.http.networks[FOREIGN] = Row(vlan, name=f"{RUN}0badcafe")

    code, printed = lab.recover()
    assert code == 1 and f"{RUN}0badcafe" in printed

    code, printed = lab.recover(_keep())
    assert code == 2 and f"{RUN}0badcafe" in printed


def test_recovery_names_an_adapter_left_even_without_its_rows(lab):
    lab.run()
    lab.http.adapters[FOREIGN] = Row(APPROVED["vlan_id"])

    code, printed = lab.recover()
    assert code == 1 and "ClientNetworkAdapter off its baseline" in printed

    code, printed = lab.recover(_keep())
    assert code == 2 and "client adapter on the approved VLAN" in printed


@pytest.fixture
def reads(monkeypatch) -> list[tuple[str, Any]]:
    """Each tool that recovery calls, with the system it names."""
    calls: list[tuple[str, Any]] = []
    guard = live_test_recovery.guard_read_only

    def record(tool, arguments):
        guard(tool, arguments)
        calls.append((tool, arguments.get("system_name_or_uuid")))

    monkeypatch.setattr(live_test_recovery, "guard_read_only", record)
    return calls


NETWORKS = "hmc_list_virtual_networks"
UNCHECKED = "The virtual networks and the rest of the network arm were not checked: "
GROUPS = pytest.mark.parametrize("group", [CORE, "network"])


@GROUPS
def test_recovery_lists_the_networks_of_the_approved_uuid(lab, reads, group):
    approved = APPROVED | {"system_uuid": APPROVED["system_uuid"].upper()}
    assert lab.run(group=group, target=approved) == 0
    assert lab.recover()[0] == 0
    lab.http.networks[FOREIGN] = Row(APPROVED["vlan_id"], name=f"{RUN}0badcafe")
    reads.clear()

    code, printed = lab.recover()

    system = approved["system_uuid"]
    assert code == 1 and f"{RUN}0badcafe" in printed
    assert f"network_uuid and system_name_or_uuid {system!r}" in printed
    assert reads[:2] == [("hmc_get_system", system), (NETWORKS, system)]


def _target(**fields: Any) -> Callable[[dict], None]:
    text = json.dumps(APPROVED | fields)
    return lambda doc: doc["config"].update(network_target_json=text)


def _lose_setting(title: str) -> Callable[[dict], None]:
    """Lose the setting and each row whose title ends in *title*."""

    def lose(document):
        del document["config"]["network_target_json"]
        rows = document["results"]
        kept = [row for row in rows if not row["tool"].endswith(title)]
        assert len(kept) < len(rows)
        document["results"] = kept

    return lose


#: Files that no longer say which system was approved.
NO_SYSTEM: dict[str, Callable[[dict], Any]] = {
    "empty setting": lambda doc: doc["config"].update(network_target_json=""),
    "no setting": lambda doc: doc["config"].pop("network_target_json"),
    "null setting": lambda doc: doc["config"].update(network_target_json=None),
    "cut setting": lambda doc: doc["config"].update(network_target_json="{"),
    "only the target reads": _lose_setting("network target"),
    "only the target verdict": _lose_setting("(approved target)"),
    "no config": lambda doc: doc.pop("config"),
    "no partition": lambda doc: doc["config"].pop("lp3_name"),
    "malformed UUID": _target(system_uuid="x"),
    "another system": _target(system_name="other"),
}


@GROUPS
@pytest.mark.parametrize("change", NO_SYSTEM.values(), ids=NO_SYSTEM)
def test_recovery_reads_nothing_without_the_approved_uuid(lab, reads, group, change):
    lab.run(group=group)
    lab.http.networks[FOREIGN] = Row(APPROVED["vlan_id"], name=f"{RUN}0badcafe")

    code, printed = lab.recover(change)

    assert code == 2 and UNCHECKED in printed
    assert reads == []


@GROUPS
@pytest.mark.parametrize("systems", [{"other": SYSTEM_ID, SYSTEM: FOREIGN}, {}])
def test_recovery_does_not_follow_a_name_that_moved(lab, reads, group, systems):
    """The saved rows are still judged, without a read by the name."""
    lab.run(group=group)
    lab.http.systems = systems
    title = "hmc_run_command (vSCSI adapters, baseline)"
    row = {"subtask": 9, "tool": title, "status": "PASS", "data": "x"}

    code, printed = lab.recover(lambda doc: doc["results"].append(row))

    assert code == 2 and UNCHECKED in printed
    assert ("name is 'other'" in printed) is bool(systems)
    assert "Inspect saved result" in printed and title in printed
    assert reads == [("hmc_get_system", SYSTEM_ID)]


@pytest.mark.parametrize("older", [False, True])
def test_recovery_of_a_run_without_a_target_reads_by_name(lab, reads, older):
    lab.run(group="network", target=None)
    vlan = json.loads(lab.results.read_text())["artifacts"]["test_vlan_id"]
    lab.http.networks[FOREIGN] = Row(vlan, name="left-behind")

    def change(document):
        if older:
            del document["config"]["network_target_json"]

    code, printed = lab.recover(change)

    assert code == 1 and "left-behind" in printed
    assert f"network_uuid and system_name_or_uuid {SYSTEM!r}" in printed
    assert reads[0] == (NETWORKS, SYSTEM)
    assert {system for _, system in reads} <= {SYSTEM, None}


def _filter(keep: Callable[[str], bool]) -> Callable[[dict], None]:
    """Lose each row of subtask 9 whose title *keep* refuses."""

    def lose(document):
        rows = document["results"]
        kept = [row for row in rows if row["subtask"] != 9 or keep(row["tool"])]
        assert len(kept) < len(rows)
        document["results"] = kept

    return lose


CREATE = f"{NEW} (create)"
_WRITES = re.compile("hmc_(create|delete)_virtual_network|hmc_add_network_adapter")
#: What a finished full file may lose, and what recovery then says.
LOST: dict[str, tuple[Callable[[dict], Any], str]] = {
    "ST9 rows": (_filter(lambda _: False), "lost every row of subtask 9"),
    "create row": (_filter(lambda t: t != CREATE), "network"),
    "all but the network delete": (
        _filter(lambda t: t == "hmc_delete_virtual_network (delete)"),
        "network",
    ),
    "all but the adapter add": (
        _filter(lambda t: t.startswith("hmc_add_network_adapter")),
        "network",
    ),
    "all but the comparison": (
        _filter(lambda t: t == "network baseline compare (networks)"),
        "shows no network create",
    ),
    "adapter baseline": (_filter(lambda t: t != BASELINE), "client-adapter baseline"),
    "VLAN": (lambda doc: doc["artifacts"].pop("test_vlan_id"), "lost its test VLAN"),
    "artifacts": (lambda doc: doc.update(artifacts=None), "no readable artifacts"),
    "config": (
        lambda doc: (_filter(lambda t: t == CREATE)(doc), doc.pop("config")),
        "no readable config",
    ),
    "blank system": (
        lambda doc: doc["config"].update(system_name=" "),
        "no readable config.system_name",
    ),
}


@pytest.mark.parametrize("target", [APPROVED, None], ids=["target", "no target"])
@pytest.mark.parametrize(("change", "words"), LOST.values(), ids=LOST)
def test_a_full_file_with_lost_rows_is_never_clean(lab, reads, change, words, target):
    assert lab.run(group="network", target=target) == 0
    assert lab.recover()[0] == 0
    reads.clear()

    code, printed = lab.recover(change)

    assert code == 2 and words in printed and "CLEAN" not in printed
    assert "names another system" not in printed
    if "no readable" in words:
        assert UNCHECKED in printed and reads == []


def _late(document: dict) -> None:
    """Keep only a target verdict, and a read that followed the first write."""
    _filter(lambda tool: "after create" in tool)(document)
    row = {"subtask": 9, "tool": "network target", "status": "FAIL", "data": "moved"}
    document["results"].append(row)


def _manual(document: dict) -> None:
    """Keep a manual recovery that ST9 asks for only after a write."""
    _filter(lambda tool: tool.endswith("baseline)"))(document)
    text = "MANUAL RECOVERY REQUIRED: virtual networks on test VLAN 3 remain (x)"
    row = {"subtask": 9, "tool": "network round trip", "status": "FAIL", "data": text}
    document["results"].append(row)


@pytest.mark.parametrize(
    "change",
    [_filter(lambda tool: not _WRITES.match(tool)), _late, _manual],
    ids=["write rows", "late verdict", "late manual"],
)
def test_a_target_file_with_lost_writes_is_never_clean(lab, change):
    """A kept `hmc_delete_adapter` row explains nothing, and what is left is named."""
    lab.run(group="network")
    lab.http.networks[FOREIGN] = Row(APPROVED["vlan_id"], name=f"{RUN}0badcafe")

    code, printed = lab.recover(change)

    assert code == 2 and "shows no network create" in printed
    assert f"{RUN}0badcafe" in printed


#: The failed read of the full run, and the code its file had before this rule.
REFUSED = {
    "partition not ready": (None, 0),
    "another switch": (None, 0),
    "networks unread": (("VirtualNetwork", 3), 0),
    "adapters unread": (("ClientNetworkAdapter", 2), 0),
    "switch moved": (("VirtualSwitch", 4), 0),
    "system unread": (("ManagedSystem", 2), 2),
    "slots unread": (None, 2),
}


@pytest.mark.parametrize("stop", REFUSED)
def test_a_refused_full_run_keeps_its_exit_code(lab, stop):
    """Each way an approved run can stop before its first write."""
    failed, before = REFUSED[stop]
    if failed:
        lab.http.replies["GET", *failed] = lambda: _refusal(500, "x")
    elif stop == "partition not ready":
        lab.partition = f"{LPAR},3,Running,1\n"
    elif stop == "slots unread":
        lab.servers = "x\n"
    change = {"switch_id": 7} if stop == "another switch" else {}
    lab.run(group="network", target=APPROVED | change)
    assert lab.writes() == []

    code, printed = lab.recover()

    assert code == before and "shows no network" not in printed


MANUAL = "MANUAL RECOVERY REQUIRED: x"


@pytest.mark.parametrize(
    ("tool", "status", "text", "stops"),
    [
        ("hmc_get_lpar", "FAIL", "", True),
        (NEW, "SKIP", "the baseline could not be read", True),
        ("network round trip", "FAIL", f"{MANUAL} (verify before any mutation)", True),
        ("network round trip", "FAIL", f"{MANUAL} (inspect it)", False),
        ("network preconditions", "SKIP", "needs one Not Activated row with x", True),
        ("network preconditions", "SKIP", "needs exactly one VIOS", False),
        ("network baseline compare (networks)", "PASS", "", False),
    ],
)
def test_only_a_refused_run_explains_lost_writes(lab, tool, status, text, stops):
    lab.run(group="network")

    def change(document):
        _filter(lambda title: title == BASELINE)(document)
        row = {"subtask": 9, "tool": tool, "status": status, "note": text, "data": text}
        document["results"].append(row)

    assert ("shows no network" not in lab.recover(change)[1]) is stops


@pytest.mark.parametrize("clause", ["group", "setting"])
def test_each_target_clause_stands_alone(lab, reads, clause):
    """Without its target rows, a file still shows its target by group or setting."""
    lab.run(group=CORE if clause == "group" else "network")
    titles = ("network target", "(approved target)")

    def change(document):
        rows = document["results"]
        document["results"] = [r for r in rows if not r["tool"].endswith(titles)]
        if clause == "group":
            del document["config"]["network_target_json"]

    code, printed = lab.recover(change)

    if clause == "group":
        assert code == 2 and UNCHECKED in printed and reads == []
    else:
        assert code == 0 and reads[0] == ("hmc_get_system", SYSTEM_ID)


def test_a_whole_file_of_another_group_is_not_this_route(lab):
    """round2 also runs subtasks 2 and 9; ST9 does nothing there."""
    document = {
        "run": {"group": "round2", "subtasks": runner.SUBTASK_GROUPS["round2"]},
        "config": {},
        "artifacts": {},
        "results": [],
    }
    subtasks = document["run"]["subtasks"]

    assert recovery.network_inputs_from_document(document, subtasks) is None
