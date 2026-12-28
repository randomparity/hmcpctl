"""Contract tests for the post-run recovery check.

Every case drives the checks through a stub call path. The stub refuses any
tool outside the read-only allowlist, so a mutating call added later fails
every case rather than one.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shlex
import subprocess
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import click
import httpx
import pytest
from conftest import assert_no_mutating_requests, live_fixture, mock_system_summaries
from live_connection import offline_hmc_config
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS
from typer.main import get_command

from hmcpctl import cli
from hmcpctl.client.client_parse import parse_hmc_feed
from hmcpctl.client.client_storage import mapping_lpar_uuid, storage_mapping_id
from hmcpctl.ssh import sriov as sriov_ssh

SCRIPTS_ROOT = Path(__file__).parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_ROOT))
import live_test_recovery as recovery  # noqa: E402
from live_test.arms import storage_lifecycle  # noqa: E402
from live_test.arms.storage import scsi_adapter_listing  # noqa: E402
from live_test.config import hmc_identity  # noqa: E402
from live_test.observation import CallFailure  # noqa: E402
from live_test.recovery import backup as backup_recovery  # noqa: E402
from live_test.recovery import baseline as baseline_recovery  # noqa: E402
from live_test.recovery import common as common_recovery  # noqa: E402
from live_test.recovery import memory as memory_recovery  # noqa: E402
from live_test.recovery import partition as partition_recovery  # noqa: E402
from live_test.recovery import pcie as pcie_recovery  # noqa: E402
from live_test.recovery import procedures, reporting  # noqa: E402
from live_test.recovery import storage as storage_recovery  # noqa: E402

_MARKER = "pcie-deadbeef"
_SYSTEM = "sys-R1"
_LPAR = f"live-pcie-{_MARKER}"
_DRC = "21010020"
_BASELINE = "none"
#: The one profile read ADR 0165 Decision 1 admits, as a literal.
_PROFILE_READ = f"lssyscfg -r prof -m {_SYSTEM} -F lpar_name,name,io_slots --header"


@pytest.fixture
def unarmed_creation_results(monkeypatch, tmp_path, request):
    """Use the real ST58 arm and runner writer; replace only the MCP boundary."""
    from live_test import artifacts as live_artifacts
    from live_test import config as settings
    from live_test.arms import creation_memory_layout as arm

    @asynccontextmanager
    async def served_client():
        yield object()

    def no_hmc(*_args, **_kwargs):
        pytest.fail("unarmed ST58 must not construct an HMC client")

    monkeypatch.setattr(arm, "HMCClient", no_hmc)
    monkeypatch.setattr(recovery.runner, "served_client", served_client)
    monkeypatch.setattr(recovery.runner, "served_schemas", AsyncMock(return_value={}))
    emitted = []
    original_emit = recovery.runner.evidence.emit_observations

    def emit(state, *args):
        emitted.extend(state.observations)
        return original_emit(state, *args)

    monkeypatch.setattr(recovery.runner.evidence, "emit_observations", emit)
    destination = tmp_path / "results.json"
    config = settings.LiveTestConfig(**getattr(request, "param", {}))
    assert (
        asyncio.run(
            recovery.runner.main(
                group=arm.GROUP,
                results_path=str(destination),
                config=config,
                hmc_config=offline_hmc_config(),
            )
        )
        == 0
    )
    assert not emitted
    assert not destination.with_name("results-observations.json").exists()
    document = json.loads(destination.read_text())
    assert set(document) == {"run", "config", "hmc", "artifacts", "results"}
    assert document["artifacts"] == dataclasses.asdict(
        live_artifacts.LiveTestArtifacts()
    )
    assert len(document["results"]) == 1
    assert document["results"][0]["data"] == "None"
    assert document["results"][0]["result"] == "skipped"
    return destination, document


@pytest.mark.parametrize(
    "unarmed_creation_results",
    [
        {},
        {"creation_memory_layout_hpt_ratio": "1:128"},
        {"creation_memory_layout_fresh_vios_delete_authorized": True},
        {
            "creation_memory_layout_fresh_vios_delete_authorized": True,
            "creation_memory_layout_hpt_ratio": "1:128",
        },
        {
            "creation_memory_layout_hpt_ratio": "1:128",
            "creation_memory_layout_ppt_ratio": "1:256",
        },
    ],
    indirect=True,
)
def test_finished_unarmed_creation_recovery_is_skipped(
    unarmed_creation_results, monkeypatch, capsys
):
    destination, document = unarmed_creation_results
    original = destination.read_bytes()
    capsys.readouterr()

    def no_checks(*_args, **_kwargs):
        pytest.fail("unarmed recovery must not bootstrap or read an HMC")

    bootstrap = Mock(return_value=False)
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", bootstrap)
    monkeypatch.setattr(recovery, "_run_checks", no_checks)
    assert recovery.main(["--results", str(destination)]) == 0
    bootstrap.assert_not_called()
    output = capsys.readouterr()
    assert "SKIPPED" in output.out
    assert "no fixture work" in output.out
    assert "not baseline, configured-value or runtime proof" in output.out
    conflicting = destination.with_name("test-results-storage.json")
    conflicting.write_bytes(original)
    assert recovery.main(["--results", str(conflicting)]) == 2
    assert str(conflicting) in capsys.readouterr().err
    bootstrap.assert_not_called()

    assert "CLEAN" not in output.out + output.err
    assert destination.read_bytes() == original
    assert json.loads(original) == document


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("run", "partial"), True),
        (("run", "partial"), None),
        (("run", "partial"), 0),
        (("run", "partial"), "missing"),
        (("run", "finished"), "missing"),
        (("run", "finished"), None),
        (("run", "finished"), "unfinished"),
        (("run", "finished"), "2026-10-25T12:00:00"),
        (("run", "tested_commit"), "missing"),
        (("run", "tested_commit"), "not-a-commit"),
        (("run", "tree_clean"), "missing"),
        (("run", "schema_version"), None),
        (("run", "detach_probe"), True),
        (("run", "group"), "all"),
        (("run", "subtasks"), [58, 1]),
        (("run", "subtasks"), [58, 58]),
        (("run", "subtasks"), [58.0]),
        (("run",), "missing"),
        (("artifacts", "creation_memory_layout"), "missing"),
        (("artifacts", "creation_memory_layout"), None),
        (("artifacts", "creation_memory_layout"), {"phase": "intent"}),
        (("artifacts", "system_uuid"), "prior-system"),
        (("artifacts", "lp3_baseline"), {"attempted": True}),
        (("artifacts", "test_user_uuid"), "prior-user"),
        (("artifacts",), []),
        (("config", "creation_memory_layout_hpt_ratio"), "bad token"),
        (("config", "creation_memory_layout_ppt_ratio"), "bad token"),
        (("config", "creation_memory_layout_fresh_vios_delete_authorized"), "false"),
        (("config",), {}),
        (("hmc",), None),
        (("hmc", "port"), "443"),
        (("results",), []),
        (("results", 0, "subtask"), 58.0),
        (("results", 0, "tool"), "other"),
        (("results", 0, "status"), "PASS"),
        (("results", 0, "status"), "FAIL"),
        (("results", 0, "data"), None),
        (("results", 0, "data"), {}),
        (("results", 0, "data"), "missing"),
        (("results", 0, "timestamp"), None),
        (("results", 0, "timestamp"), "unfinished"),
        (("results", 0, "extra"), True),
        (
            ("results", 0, "note"),
            "requires named group, HMC configuration and durable checkpoint",
        ),
        (("results", 0, "note"), "prior invocation/restored journal refused"),
        (("results", 0, "note"), ""),
        (("results", 0, "result"), "passed"),
        (("extra",), True),
    ],
)
def test_unarmed_creation_recovery_refuses_incomplete_or_contradictory_record(
    unarmed_creation_results, monkeypatch, capsys, path, value
):
    destination, document = unarmed_creation_results
    changed = deepcopy(document)
    parent = changed
    for key in path[:-1]:
        parent = parent[key]
    if value == "missing":
        del parent[path[-1]]
    else:
        parent[path[-1]] = value
    destination.write_text(json.dumps(changed))
    original = destination.read_bytes()
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", AsyncMock(return_value=[]))
    capsys.readouterr()
    assert recovery.main(["--results", str(destination)]) == 2
    output = capsys.readouterr()
    assert "CLEAN" not in output.out + output.err
    assert "SKIPPED" not in output.out
    assert destination.read_bytes() == original


@pytest.mark.parametrize("fault", ["armed", "extra-skip", "extra-attempt"])
def test_unarmed_creation_recovery_refuses_armed_or_extra_work(
    unarmed_creation_results, monkeypatch, capsys, fault
):
    destination, document = unarmed_creation_results
    if fault == "armed":
        document["config"].update(
            creation_memory_layout_hpt_ratio="1:128",
            creation_memory_layout_ppt_ratio="1:256",
            creation_memory_layout_fresh_vios_delete_authorized=True,
        )
    else:
        row = dict(document["results"][0])
        if fault == "extra-attempt":
            row.update(tool="hmc_create_lpar", status="FAIL", data="unknown")
        document["results"].append(row)
    destination.write_text(json.dumps(document))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", AsyncMock(return_value=[]))
    capsys.readouterr()
    assert recovery.main(["--results", str(destination)]) == 2
    output = capsys.readouterr()
    assert "CLEAN" not in output.out + output.err
    assert "SKIPPED" not in output.out


def _readback(io_slots: str, profile: str = "default") -> str:
    """The admitted table: the fixture profile's row among rows it must not read.

    The foreign rows list the slot, so selecting one of them reads as drift.
    """
    return (
        "lpar_name,name,io_slots\n"
        f'{_LPAR},{profile},"{io_slots}"\n'
        f'{_LPAR},other_profile,"{_DRC}/none/1"\n'
        f'vios-1,{profile},"{_DRC}/none/1,21030030/none/0"\n'
    )


def _stamped(token: str) -> str:
    """An ADR 0064 ownership stamp as the HMC returns it in a description."""
    return (
        "{'UUID': '11111111-2222-3333-4444-555555555555'} "
        f"[hmcpctl owner:hmcpctl created:2026-09-21] [caller {token}]"
    )


_INPUTS = pcie_recovery.RecoveryInputs(
    system_name=_SYSTEM,
    run_marker=_MARKER,
    fixture_lpar=_LPAR,
    drc_index=_DRC,
    baseline_io_slots=_BASELINE,
    profile_name="default",
)


def _caller(responses: dict[str, object], seen: list[str] | None = None):
    """A stub call path that enforces the same guard the real one does."""

    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        if seen is not None:
            seen.append(tool)
        response = responses.get(tool)
        if response is None:
            return "FAIL", None
        if isinstance(response, CallFailure):
            return "FAIL", response
        return "PASS", response

    return call


#: How the HMC answers a lookup for a partition it does not have: a failing
#: command carrying HSCL8012 (ADR 0162), not a successful empty answer.
_NOT_FOUND = CallFailure(
    "HMCCLIError",
    f"HMCCLIError: HSCL8012 The partition named {_LPAR} was not found.",
    "",
    None,
    False,
)

#: A system with nothing left behind: no partition, slot unowned, profile at
#: its baseline.
_CLEAN = {
    "hmc_get_lpar_description": _NOT_FOUND,
    "hmc_get_lpar_state": "Not Activated",
    "hmc_list_dedicated_pcie_slots": {
        "items": [{"drc_index": _DRC, "owner_lpar": None}]
    },
    "hmc_run_command": _readback(_BASELINE),
}


def _responses(**overrides) -> dict:
    return {**_CLEAN, **overrides}


# ---------------------------------------------------------------------------
# Each stranded condition is detected (Validation 9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_clean_system_yields_no_findings():
    assert await pcie_recovery.check(_caller(_responses()), _INPUTS) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["not activated", "Not Activated"])
async def test_a_surviving_marked_partition_is_reported(state):
    """Not Activated (#950): `rmsyscfg` alone is a legal remedy, in REST's case or the CLI's."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_get_lpar_state=state
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in findings] == ["surviving partition"]
    assert _LPAR in findings[0].detail
    assert "rmsyscfg" in findings[0].remedy
    assert "chsysstate" not in findings[0].remedy


@pytest.mark.asyncio
async def test_a_running_surviving_partition_needs_a_shutdown_first():
    """Running (#950): the HMC refuses `rmsyscfg` outside Not Activated."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_get_lpar_state="Running"
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in findings] == ["surviving partition"]
    remedy = findings[0].remedy
    assert "chsysstate" in remedy
    assert "shutdown --immed" in remedy
    assert remedy.index("chsysstate") < remedy.index("rmsyscfg")


@pytest.mark.asyncio
async def test_an_unreadable_state_on_a_surviving_partition_is_not_clean():
    """A remedy cannot be chosen without knowing the state (#950)."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_get_lpar_state=None
    )

    with pytest.raises(recovery.StateUnreadable, match="could not read the state"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_a_partition_of_the_same_name_from_another_run_is_not_claimed():
    """The marker is the ownership proof; a name collision is not this run's."""
    responses = _responses(hmc_get_lpar_description=_stamped("pcie-someoneelse"))

    assert await pcie_recovery.check(_caller(responses), _INPUTS) == []


@pytest.mark.asyncio
async def test_this_runs_marker_in_a_stamp_this_checkout_cannot_read_is_not_clean():
    """A run on pre-rename code stamped `[hmc-mcp ...]`, which this code reads as
    unowned. Returning "not ours" there reported CLEAN while the partition survived
    (#899 review). The marker is per-run random, so seeing it is enough to refuse.
    """
    old_stamp = f"[hmc-mcp owner:hmc-mcp created:2026-09-21] [caller {_MARKER}]"
    responses = _responses(hmc_get_lpar_description=old_stamp)

    with pytest.raises(recovery.StateUnreadable, match="tested commit"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_a_stranded_slot_is_reported():
    responses = _responses(
        hmc_list_dedicated_pcie_slots={
            "items": [{"drc_index": _DRC, "owner_lpar": _LPAR}]
        }
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in findings] == ["stranded slot"]
    assert _DRC in findings[0].detail
    assert "io_slots-" in findings[0].remedy


@pytest.mark.asyncio
async def test_a_slot_owned_by_the_literal_string_null_reads_as_unowned():
    """The HMC spells an unowned slot `null` in some responses."""
    responses = _responses(
        hmc_list_dedicated_pcie_slots={
            "items": [{"drc_index": _DRC, "owner_lpar": "null"}]
        }
    )

    assert await pcie_recovery.check(_caller(responses), _INPUTS) == []


@pytest.mark.asyncio
async def test_profile_drift_from_the_baseline_is_reported():
    """Drift is only reachable while the fixture survives: see `_surviving`."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER),
        hmc_run_command=_readback(f"{_DRC}/none/0"),
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    drift = [f for f in findings if f.what == "profile drift"]
    assert len(drift) == 1
    assert "still listed" in drift[0].detail
    assert _BASELINE in drift[0].remedy


@pytest.mark.asyncio
async def test_profile_drift_to_an_unrelated_value_is_still_reported():
    """Drift is drift; the arm's own Guard B refuses on any mismatch."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER),
        hmc_run_command=_readback("21030030/none/0"),
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    drift = [f for f in findings if f.what == "profile drift"]
    assert len(drift) == 1
    assert "still listed" not in drift[0].detail


@pytest.mark.parametrize(
    "extra", ["", " two", ";echo x", "'s", "$(id)", '"', "=x", ",x"]
)
@pytest.mark.asyncio
async def test_printed_commands_are_quoted(monkeypatch, extra):
    """One shell must hand each value back whole; plain names print as before.

    A value that the HMC would read as record structure gets no profile command.
    """
    inputs = pcie_recovery.RecoveryInputs(
        system_name=f"sys{extra}",
        run_marker=_MARKER,
        fixture_lpar=f"lpar{extra}",
        drc_index=f"slot{extra}",
        baseline_io_slots=f"base{extra}",
        profile_name=f"prof{extra}",
    )
    monkeypatch.setattr(pcie_recovery, "select_profile_io_slots", lambda *_: "none")
    monkeypatch.setattr(
        pcie_recovery, "profile_io_slot_rows_command", lambda _: "lssyscfg -r prof"
    )
    items = [{"drc_index": inputs.drc_index, "owner_lpar": f"owner{extra}"}]
    findings = await pcie_recovery.check(
        _caller(
            _responses(
                hmc_get_lpar_description=_stamped(_MARKER),
                hmc_get_lpar_state="Running",
                hmc_list_dedicated_pcie_slots={"items": items},
            )
        ),
        inputs,
    )
    fixture, stranded, drift = (finding.remedy for finding in findings)
    shutdown, _, remove = fixture.partition("; once it is Not Activated, ")

    def parsed(command):
        script = "hmc() { printf '%s\\n' \"$@\"; }; " + command
        shell = subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True, check=True
        )
        return shell.stdout.splitlines()

    target = ["-m", f"sys{extra}", "-r", "lpar", "-n", f"lpar{extra}"]
    assert parsed(shutdown) == ["chsysstate", *target, "-o", "shutdown", "--immed"]
    assert parsed(remove) == ["rmsyscfg", *target]
    if extra in ('"', "=x", ",x"):
        for remedy in (stranded, drift):
            assert remedy.startswith("no command can be printed")
            assert "chsyscfg" not in remedy
        return
    change = ["chsyscfg", "-m", f"sys{extra}", "-r", "prof", "-i"]
    prefix = f"name=prof{extra},lpar_name="
    freed = f"{prefix}owner{extra},io_slots-=slot{extra}//0"
    restored = f"{prefix}lpar{extra},io_slots=base{extra}"
    assert parsed(stranded) == [*change, freed]
    assert parsed(drift) == [*change, restored]
    if not extra:
        assert remove == "hmc rmsyscfg -m sys -r lpar -n lpar"
        assert stranded == f'hmc chsyscfg -m sys -r prof -i "{freed}"'
        assert drift == f'hmc chsyscfg -m sys -r prof -i "{restored}"'


def test_a_slot_list_is_one_quoted_pair_in_the_printed_record():
    """An unquoted comma would end the `io_slots` attribute after its first slot."""
    slots = [("name", "prof"), ("io_slots", "21010010/none/0,21010011/none/0")]
    assert pcie_recovery._profile_change("sys", slots) == (
        "hmc chsyscfg -m sys -r prof -i "
        "'name=prof,\"io_slots=21010010/none/0,21010011/none/0\"'"
    )


@pytest.mark.asyncio
async def test_a_deleted_fixture_is_not_asked_for_its_profile():
    """A profile dies with its partition; asking answers HSCL8012.

    Without this gate every clean run would read that refusal as an unreadable
    system and exit 2.
    """
    seen: list[str] = []

    findings = await pcie_recovery.check(_caller(_responses(), seen), _INPUTS)

    assert findings == []
    assert "hmc_run_command" not in seen


@pytest.mark.asyncio
async def test_every_condition_at_once_is_reported_together():
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER),
        hmc_list_dedicated_pcie_slots={
            "items": [{"drc_index": _DRC, "owner_lpar": _LPAR}]
        },
        hmc_run_command=_readback(f"{_DRC}/none/0"),
    )

    findings = await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in findings] == [
        "surviving partition",
        "stranded slot",
        "profile drift",
    ]


@pytest.mark.asyncio
async def test_an_unreadable_profile_is_not_clean():
    """A failed read is not evidence of a clean profile. Exit 2, not exit 0."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_run_command=None
    )

    with pytest.raises(recovery.StateUnreadable, match="could not read profile"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        pytest.param(
            f"lpar_name,name,io_slots\n{_LPAR},default,none\n{_LPAR},default,none\n",
            "2 rows",
            id="two-rows-for-the-profile",
        ),
        pytest.param(
            f"lpar_name,name,io_slots\n{_LPAR},other_profile,none\n",
            "0 rows",
            id="no-row-for-the-profile",
        ),
        pytest.param("none\n", "header", id="headerless"),
        pytest.param(_readback(f"{_DRC}//0"), "unadmitted io_slots", id="empty-pool"),
    ],
)
@pytest.mark.asyncio
async def test_a_profile_answer_outside_the_admitted_form_is_unreadable(answer, reason):
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_run_command=answer
    )

    with pytest.raises(recovery.StateUnreadable, match=reason):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_an_unreadable_system_carries_the_findings_already_confirmed():
    """Exit 2 must not swallow what was found before the read failed."""
    responses = _responses(
        hmc_get_lpar_description=_stamped(_MARKER), hmc_run_command=None
    )

    with pytest.raises(recovery.StateUnreadable) as raised:
        await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in raised.value.findings] == ["surviving partition"]


@pytest.mark.asyncio
async def test_a_partition_lookup_failing_for_another_reason_is_not_clean():
    """Only HSCL8012 means "no such partition"; any other failure is unreadable.

    Reading every failed lookup as "gone" reported a system clean after, say, an
    authentication refusal, while a partition carrying this run's marker survived.
    """
    lost = CallFailure("HMCCLIError", "HMCCLIError: connection lost", "", None, False)
    responses = _responses(hmc_get_lpar_description=lost)

    with pytest.raises(recovery.StateUnreadable, match="could not look up"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_an_unreadable_partition_lookup_keeps_the_stranded_slot():
    lost = CallFailure("HMCCLIError", "HMCCLIError: connection lost", "", None, False)
    responses = _responses(
        hmc_get_lpar_description=lost,
        hmc_list_dedicated_pcie_slots={
            "items": [{"drc_index": _DRC, "owner_lpar": "someone"}]
        },
    )

    with pytest.raises(recovery.StateUnreadable) as raised:
        await pcie_recovery.check(_caller(responses), _INPUTS)

    assert [f.what for f in raised.value.findings] == ["stranded slot"]


@pytest.mark.asyncio
async def test_a_partition_lookup_answering_no_description_is_not_clean():
    responses = _responses(hmc_get_lpar_description={"unexpected": "shape"})

    with pytest.raises(recovery.StateUnreadable, match="could not look up"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_an_unlistable_system_is_not_clean():
    """The slot listing is the reachability probe; failing it is never clean."""
    responses = _responses(hmc_list_dedicated_pcie_slots=None)

    with pytest.raises(recovery.StateUnreadable, match="could not list"):
        await pcie_recovery.check(_caller(responses), _INPUTS)


@pytest.mark.asyncio
async def test_a_run_with_no_drc_index_still_probes_then_checks_the_partition():
    inputs = pcie_recovery.RecoveryInputs(
        _SYSTEM, _MARKER, _LPAR, None, None, "default"
    )
    seen: list[str] = []

    await pcie_recovery.check(_caller(_responses(), seen), inputs)

    assert seen == ["hmc_list_dedicated_pcie_slots", "hmc_get_lpar_description"]


# ---------------------------------------------------------------------------
# No mutating call is ever issued (Validation 10)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_tool_the_checks_call_is_on_the_read_only_allowlist():
    seen: list[str] = []

    await pcie_recovery.check(_caller(_responses(), seen), _INPUTS)

    assert set(seen) <= recovery._READ_ONLY_TOOLS
    assert seen  # the checks did run


@pytest.mark.parametrize(
    "tool", ["hmc_delete_lpar", "hmc_create_lpar", "hmc_assign_dedicated_slot"]
)
def test_a_mutating_tool_is_refused(tool):
    with pytest.raises(recovery.MutatingCallRefused, match="read-only allowlist"):
        recovery.guard_read_only(tool, {})


@pytest.mark.parametrize(
    "command",
    ["chsyscfg -r prof -i x", "rmsyscfg -r lpar -n x", "mksyscfg -r lpar", ""],
)
def test_run_command_is_refused_for_anything_but_lssyscfg(command):
    """`hmc_run_command` shares one tool between reads and mutations."""
    with pytest.raises(recovery.MutatingCallRefused, match="read-only only for"):
        recovery.guard_read_only("hmc_run_command", {"cmd": command})


def test_run_command_is_allowed_for_lssyscfg():
    recovery.guard_read_only("hmc_run_command", {"cmd": _PROFILE_READ})


@pytest.mark.asyncio
async def test_the_guard_is_on_the_call_path_not_only_in_review():
    """A check that reached for a mutation would raise, not silently succeed."""

    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        return "PASS", None

    with pytest.raises(recovery.MutatingCallRefused):
        await call("hmc_delete_lpar", lpar_name_or_uuid=_LPAR)


# ---------------------------------------------------------------------------
# The profile read is the arm's own, not a second spelling of it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_profile_read_is_the_admitted_form_selected_by_profile_name():
    """ADR 0165 Decision 1: three fields, `--header`, no `--filter`.

    A partition may carry several profiles, so the fixture's row is chosen by
    `lpar_name` and `name` both. A real VIOS partition with two profiles is
    where selecting on the partition alone surfaced.
    """
    sent: list[str] = []

    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        if tool == "hmc_run_command":
            sent.append(arguments["cmd"])
            return "PASS", _readback(_BASELINE, profile="fixture-profile")
        return "PASS", _CLEAN[tool]

    inputs = pcie_recovery.RecoveryInputs(
        _SYSTEM, _MARKER, _LPAR, _DRC, _BASELINE, "fixture-profile"
    )

    assert await pcie_recovery._profile_drift(call, inputs) is None
    assert sent == [_PROFILE_READ]


def test_recovery_reads_the_profile_with_the_arms_own_builders():
    """One definition of the admitted read, so the two cannot drift apart."""
    from live_test.arms import dedicated_pcie

    assert (
        pcie_recovery.profile_io_slot_rows_command
        is dedicated_pcie.profile_io_slot_rows_command
    )
    assert (
        pcie_recovery.select_profile_io_slots is dedicated_pcie.select_profile_io_slots
    )


def test_an_unset_profile_name_falls_back_to_the_arms_default():
    """The run records an empty string; the fallback must be the arm's.

    A second spelling would query, and tell the operator to repair, a profile
    the arm never touched.
    """
    from live_test.arms import dedicated_pcie

    document = _document()
    document["config"]["dedicated_pcie_profile_name"] = ""

    inputs = pcie_recovery.inputs_from_document(document)

    assert inputs.profile_name == dedicated_pcie._DEFAULT_DEDICATED_PROFILE


# ---------------------------------------------------------------------------
# The allowlisted tools exist on the server the checks actually talk to
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_read_only_tool_is_registered_on_the_composed_server():
    """An allowlist of tools the server does not serve guards nothing.

    `hmc_run_command` is an opt-in escape hatch. Composing without it left the
    profile-drift check calling a tool that answered "Unknown tool", which the
    check then read as no drift — a clean verdict on an unexamined system.
    Every case above stubs the call path, so only this one sees it.
    """
    async with recovery.runner.served_client() as client:
        registered = {tool.name for tool in await client.list_tools()}

    assert recovery._READ_ONLY_TOOLS <= registered


@pytest.mark.asyncio
async def test_the_checks_run_through_the_live_runs_served_client(monkeypatch):
    """The test above holds only if the checks use the very client it inspects."""
    served = object()
    seen = []

    @asynccontextmanager
    async def served_client():
        yield served

    async def no_findings(call, checks, *, users=False):
        return []

    monkeypatch.setattr(recovery.runner, "served_client", served_client)
    monkeypatch.setattr(
        recovery, "_read_only_caller", lambda client, state: seen.append(client)
    )
    monkeypatch.setattr(recovery, "check_run", no_findings)

    assert await recovery._run_checks(((pcie_recovery.check, _INPUTS),)) == []
    assert seen == [served]


# ---------------------------------------------------------------------------
# Inputs come from the results document
# ---------------------------------------------------------------------------


def _document(**artifact_overrides) -> dict:
    return {
        "run": {"partial": False, "subtasks": [24]},
        "config": {
            "dedicated_pcie_system_name": _SYSTEM,
            "dedicated_pcie_profile_name": "default",
        },
        "artifacts": {
            "pcie_run_marker": _MARKER,
            "pcie_fixture_lpar": _LPAR,
            "pcie_drc_index": _DRC,
            "pcie_baseline_io_slots": _BASELINE,
            **artifact_overrides,
        },
    }


def test_inputs_are_read_from_the_documents_artifact_fields():
    inputs = pcie_recovery.inputs_from_document(_document())

    assert inputs == _INPUTS


def test_a_document_recording_no_fixture_yields_no_inputs():
    """A run that never reached ST29 created nothing to look for."""
    assert pcie_recovery.inputs_from_document(_document(pcie_run_marker=None)) is None


@pytest.mark.parametrize(
    "document", ["not a dict", {}, {"artifacts": {}}, {"config": {}}, []]
)
def test_a_malformed_document_yields_no_inputs(document):
    assert pcie_recovery.inputs_from_document(document) is None


def test_a_run_that_stopped_before_the_baseline_still_yields_inputs():
    """The ST29 fields alone are enough to look for a surviving partition."""
    inputs = pcie_recovery.inputs_from_document(_document(pcie_baseline_io_slots=None))

    assert inputs is not None
    assert inputs.run_marker == _MARKER
    assert inputs.baseline_io_slots is None


def test_a_document_with_no_fixture_exits_zero_without_contacting_the_hmc(
    tmp_path, monkeypatch, capsys
):
    def forbidden():
        raise AssertionError("bootstrapped credentials with nothing to check")

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", forbidden)
    path = tmp_path / "results.json"
    document = _document() | {"artifacts": {}, "results": []}
    path.write_text(json.dumps(document), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 0
    assert "CLEAN" in capsys.readouterr().out


def test_an_unreadable_document_exits_two_not_zero(tmp_path, capsys):
    """Could-not-determine is not clean."""
    assert recovery.main(["--results", str(tmp_path / "absent.json")]) == 2
    assert "cannot read" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def test_a_clean_report_names_the_marker_it_matched_on(capsys):
    reporting.report(_document(), [], [], [])

    output = capsys.readouterr().out
    assert "CLEAN" in output
    assert _MARKER in output


def test_a_stranded_report_prints_the_command_and_disclaims_acting(capsys):
    finding = recovery.Finding("stranded slot", "detail here", "hmc chsyscfg ...")

    reporting.report(_document(), [finding], [], [])

    output = capsys.readouterr().out
    assert "STRANDED" in output
    assert "hmc chsyscfg ..." in output
    assert "issues no mutating call" in output
    assert "CLEAN" not in output


# ---------------------------------------------------------------------------
# The read-only guard admits the test-partition reads and nothing more
# ---------------------------------------------------------------------------

_TEST_SYSTEM = "sys-E2"
_TEST_LPAR = "lt-lpar"
_VIOS = "vios-uuid-1"
_VIOS_ID = 2
_VG = "vg-uuid-1"
_ISO = "lt.iso"
_BLANK = "hmcpctl_live_0a1b2c3d"
_OLD_BLANK = "hmcpctl_live_9f9f9f9f"
_LISTING = (
    f"lshwres -r virtualio --rsubtype scsi -m {_TEST_SYSTEM} --level lpar "
    f"--filter lpar_ids={_VIOS_ID} -F slot_num,remote_lpar_name,remote_slot_num"
)


def test_run_command_is_allowed_for_lshwres():
    recovery.guard_read_only("hmc_run_command", {"cmd": _LISTING})


def test_the_vmedia_adapter_listings_pass_the_read_only_guard():
    """ST19 reads both adapter listings through the command recovery admits."""
    for attribute, value in (("lpar_ids", _VIOS_ID), ("lpar_names", _TEST_LPAR)):
        recovery.guard_read_only(
            "hmc_run_command",
            {"cmd": scsi_adapter_listing(_TEST_SYSTEM, attribute, value)},
        )


@pytest.mark.parametrize("character", list(";|&$`<>()") + ["\n"])
def test_run_command_refuses_a_shell_metacharacter(character):
    """A command built from a results document must not chain a second one."""
    with pytest.raises(recovery.MutatingCallRefused, match="metacharacter"):
        recovery.guard_read_only(
            "hmc_run_command", {"cmd": f"lshwres -m x{character}rmsyscfg"}
        )


def test_every_allowlisted_tool_is_a_read():
    """`hmc_run_command` is the one exception, bounded by its command prefix."""
    from hmcpctl.server import TOOL_SECURITY

    for tool in recovery._READ_ONLY_TOOLS - {"hmc_run_command"}:
        assert TOOL_SECURITY[tool].effect == "read", tool


def test_every_mutating_vmedia_call_has_a_trigger():
    """A new mutating vMedia call must not land outside every witnessed class."""
    import re

    from hmcpctl.server import TOOL_SECURITY

    source = "".join(
        (SCRIPTS_ROOT / "live_test" / "arms" / name).read_text(encoding="utf-8")
        for name in ("vmedia.py", "vmedia_media_change.py")
    )
    # Every tool-name literal, not only `state.call(client, ...)`: ST19 calls
    # through a helper that takes the name as its first argument.
    named = set(re.findall(r'"(hmc_\w+)"', source)) & set(TOOL_SECURITY)
    # vmedia.py sends only `scsi_adapter_listing`'s lshwres through it, pinned below.
    # ST71 also sends loadopt/unloadopt, whose residue is a medium or an empty
    # device on the test partition, read by the mapping-left and empty-target classes.
    named.discard("hmc_run_command")
    mutating = {tool for tool in named if TOOL_SECURITY[tool].effect != "read"}

    assert mutating
    assert mutating <= storage_recovery.MEDIA_MUTATIONS


# ---------------------------------------------------------------------------
# Which test-partition classes a document makes applicable
# ---------------------------------------------------------------------------


def _row(subtask: int, tool: str, status: str = "PASS", data=None) -> dict:
    return {"subtask": subtask, "tool": tool, "status": status, "data": data}


def _lpar_document(subtasks, rows=(), **artifacts) -> dict:
    return {
        "run": {"partial": False, "subtasks": list(subtasks), "group": "vmedia"},
        "config": {
            "system_name": _TEST_SYSTEM,
            "lp3_name": _TEST_LPAR,
            "iso_media_name": _ISO,
        },
        "artifacts": {
            "vios_uuid": _VIOS,
            "vios_partition_id": _VIOS_ID,
            "vg_uuid": _VG,
            "vmedia_repo_created": False,
            "vmedia_iso_name": None,
            "vmedia_orig_boot_order": [],
            **artifacts,
        },
        "results": list(rows),
    }


_VMEDIA_ROWS = (
    _row(16, "hmc_get_media_repository (rootvg, none)"),
    _row(16, "hmc_create_media_repository"),
    _row(19, "hmc_mount_optical_media"),
    _row(
        20, "hmc_read_lpar_boot_order (baseline)", data={"pending_boot_string": "/a /b"}
    ),
    _row(20, "hmc_set_lpar_boot_order (boot device list)"),
    _row(20, "hmc_power_on_lpar"),
)


def _inputs(document):
    return storage_recovery.lpar_inputs_from_document(
        document, recovery.dispatched_subtasks(document)
    )


def test_a_vmedia_document_makes_every_class_applicable():
    inputs = _inputs(
        _lpar_document(
            range(16, 23),
            _VMEDIA_ROWS,
            vmedia_iso_name="lt_0a1b2c3d.iso",
            vmedia_blank_name=_BLANK,
            vmedia_repo_created=True,
        )
    )

    assert inputs.vmedia_ran and inputs.repository_owned and inputs.powered_on
    assert inputs.boot_written and inputs.boot_baseline == "/a /b"
    assert inputs.iso_names == {"lt_0a1b2c3d.iso", _BLANK}
    assert not inputs.provisioned


@pytest.mark.parametrize(
    "name", [_ISO, "operator.iso", "hmcpctl_live_xyz", "lt_0A1B2C3D.iso"]
)
def test_only_a_run_tagged_medium_is_the_runs(name):
    """The configured ISO name, or a name an older arm recorded, may be an operator's."""
    inputs = _inputs(_lpar_document(range(16, 23), _VMEDIA_ROWS, vmedia_iso_name=name))

    assert inputs.iso_names == frozenset()


def test_a_teardown_only_run_reads_the_ownership_it_restored():
    """ST22 acts on artifacts an earlier invocation recorded (subset restore)."""
    document = _lpar_document(
        [22],
        [_row(22, "hmc_set_lpar_boot_order (boot order restore guard)", "FAIL")],
        vmedia_repo_created=True,
        vmedia_orig_boot_order=["/a", "/b"],
    )

    inputs = _inputs(document)

    # The rows that proved the claim are in the earlier file (#2527).
    assert not inputs.repository_owned and inputs.repository_pending == _VG
    assert inputs.vmedia_ran and inputs.boot_written
    assert inputs.boot_baseline == "/a /b"
    assert not inputs.powered_on


def test_media_calls_do_not_make_the_repository_the_runs():
    """The arm writes its own media into an operator's repository (#1347)."""
    rows = [
        _row(18, "hmc_upload_iso (http)"),
        _row(19, "hmc_create_optical_media (blank)"),
        _row(19, "hmc_delete_optical_media (blank)"),
    ]

    assert not _inputs(_lpar_document([18, 19], rows)).repository_owned


@pytest.mark.asyncio
async def test_a_media_record_without_a_vios_is_never_clean():
    """ST22 alone on such a file cannot make recovery exit 0 (#2525)."""
    inputs = _inputs(_lpar_document([22], vios_uuid=None, vmedia_blank_name=_BLANK))

    with pytest.raises(storage_recovery.StateUnreadable, match="artifacts.vios_uuid"):
        await storage_recovery.check_test_partition(_lpar_caller(_LPAR_CLEAN), inputs)


def test_the_repository_group_falls_back_for_an_older_document():
    newer = _inputs(_lpar_document([19], vmedia_vg_uuid="vg-uuid-2"))
    older = _inputs(_lpar_document([19]))

    assert newer.vg_uuid == "vg-uuid-2"
    assert older.vg_uuid == _VG


def test_a_skipped_power_on_was_never_made_and_a_failed_one_was():
    skipped = _lpar_document([20], [_row(20, "hmc_power_on_lpar", "SKIP")])
    failed = _lpar_document([20], [_row(20, "hmc_power_on_lpar", "FAIL")])

    assert not _inputs(skipped).powered_on
    assert _inputs(failed).powered_on


def test_a_bare_cec_power_on_is_not_the_test_partitions():
    document = _lpar_document(
        [25], [_row(25, "hmc_power_on_lpar (no partition profile)")]
    )

    assert _inputs(document) is None


def test_a_round2_provision_triggers_only_the_adapter_class():
    document = _lpar_document(range(16), [_row(14, "hmc_provision_lpar (live)")])

    inputs = _inputs(document)

    assert inputs.provisioned
    assert not (inputs.vmedia_ran or inputs.repository_owned or inputs.powered_on)
    assert not inputs.boot_written


def test_a_dedicated_document_yields_no_partition_inputs():
    assert _inputs(_document()) is None


@pytest.mark.parametrize(
    "run",
    [None, {}, {"subtasks": "16"}, {"subtasks": [16, "17"]}, {"subtasks": [True]}],
)
def test_unrecorded_subtasks_are_unknown(run):
    document = _lpar_document([16])
    document["run"] = run

    assert recovery.dispatched_subtasks(document) is None


# ---------------------------------------------------------------------------
# Each test-partition class is detected, and clean when it is not stranded
# ---------------------------------------------------------------------------


def _optical(media: str) -> dict:
    return {
        "Storage": {"VirtualOpticalMedia": {"MediaName": media}},
        "AssociatedLogicalPartition": {"href": "https://hmc/LogicalPartition/LP-1"},
    }


_LPAR_CLEAN = {
    "hmc_list_optical_mappings": [_optical("operator.iso")],
    "hmc_run_command": f"5,{_TEST_LPAR},3\n6,other-lpar,3\n",
    "hmc_list_storage_mappings": [{"id": "vhost0/vtscsi0"}],
    "hmc_get_media_repository": None,
    "hmc_list_optical_media": [{"name": "operator.iso", "size_mib": 1024}],
    "hmc_get_lpar_state": "not activated",
    "hmc_read_lpar_boot_order": {"pending_boot_string": "/a  /b"},
}


def _lpar_responses(**overrides) -> dict:
    return {**_LPAR_CLEAN, **overrides}


def _lpar_caller(responses: dict, seen: list | None = None):
    """Like `_caller`, but a `None` response is an answer, not a failure."""

    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        if seen is not None:
            seen.append((tool, arguments))
        if tool not in responses:
            return "FAIL", None
        response = responses[tool]
        if isinstance(response, CallFailure):
            return "FAIL", response
        return "PASS", response

    return call


_ALL = _inputs(
    _lpar_document(
        range(16, 23),
        _VMEDIA_ROWS,
        vmedia_blank_name=_BLANK,
        vmedia_repo_created=True,
    )
)


@pytest.mark.asyncio
async def test_a_clean_test_partition_yields_no_findings():
    seen: list = []

    assert (
        await storage_recovery.check_test_partition(
            _lpar_caller(_LPAR_CLEAN, seen), _ALL
        )
        == []
    )
    assert {tool for tool, _ in seen} == set(_LPAR_CLEAN)


@pytest.mark.asyncio
async def test_the_adapter_listing_is_the_1237_command_by_vios_id():
    seen: list = []

    await storage_recovery.check_test_partition(_lpar_caller(_LPAR_CLEAN, seen), _ALL)

    assert ("hmc_run_command", {"cmd": _LISTING}) in seen


@pytest.mark.parametrize(
    ("overrides", "what", "remedy"),
    [
        (
            {"hmc_list_optical_mappings": [_optical(_BLANK)]},
            "optical mapping left",
            f"hmcpctl storage unmount-optical-media {_VIOS} --lpar {_TEST_LPAR} --name {_BLANK}",
        ),
        (
            {"hmc_list_optical_media": [{"name": _BLANK, "size_mib": 1024}]},
            "run media left",
            f"hmcpctl storage delete-media {_VIOS} --vg {_VG} --name {_BLANK}",
        ),
        (
            {"hmc_run_command": f"5,{_TEST_LPAR},3\n7,{_TEST_LPAR},4\n"},
            "unmapped server adapter",
            f"-o r --id {_VIOS_ID} -s <slot>",
        ),
        (
            {"hmc_get_media_repository": {"RepositoryName": "VMLibrary"}},
            "media repository left",
            f"hmcpctl storage delete-media-repo {_VIOS} --vg {_VG}",
        ),
        (
            {"hmc_get_lpar_state": "running"},
            "test partition running",
            f"hmcpctl lpars power-off {_TEST_LPAR} --system {_TEST_SYSTEM}",
        ),
        (
            {"hmc_read_lpar_boot_order": {"pending_boot_string": "/b /a"}},
            "boot string drift",
            f"hmcpctl lpars set-boot-order {_TEST_SYSTEM} {_TEST_LPAR} /a /b",
        ),
        (
            {"hmc_read_lpar_boot_order": {"pending_boot_string": None}},
            "boot string drift",
            "set-boot-order",
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_stranded_class_is_reported_with_its_remedy(overrides, what, remedy):
    findings = await storage_recovery.check_test_partition(
        _lpar_caller(_lpar_responses(**overrides)), _ALL
    )

    assert [finding.what for finding in findings] == [what]
    assert remedy in findings[0].remedy
    if remedy.startswith("hmcpctl storage"):
        root = get_command(cli.app)
        storage = root.commands["storage"]
        for command in (
            findings[0].remedy.replace("<each ISO>", "install.iso").split("; ")
        ):
            tokens = shlex.split(command)
            leaf = storage.get_command(click.Context(storage), tokens[2])
            assert leaf is not None
            with leaf.make_context(tokens[2], tokens[3:]):
                pass


@pytest.mark.asyncio
async def test_no_listed_adapter_reads_as_zero():
    responses = _lpar_responses(
        hmc_run_command="No results were found.", hmc_list_storage_mappings=[]
    )

    assert (
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL) == []
    )


@pytest.mark.asyncio
async def test_the_captured_unmapped_adapter_is_reported_by_slot():
    """The #1250 capture: two listed adapters toward the partition, one mapped.

    The mappings are the ones REST links to the partition in the same window, so the
    adapter-only mapping it also carried is excluded exactly as the tool excludes it.
    """
    listing = live_fixture("cli-vios-scsi-unmapped-adapter")
    capture = live_fixture("rest-vios-scsi-mapping-unmapped-adapter")
    resource = parse_hmc_feed(capture["body"], capture["path"])[0]["Resource"]
    linked = [
        {"id": storage_mapping_id(mapping)}
        for mapping in resource["VirtualSCSIMappings"]["VirtualSCSIMapping"]
        if mapping_lpar_uuid(mapping) == "00000002-ABCD-4EF0-8ABC-000000000002"
    ]
    responses = _lpar_responses(
        hmc_run_command=listing["stdout"], hmc_list_storage_mappings=linked
    )
    inputs = dataclasses.replace(_ALL, lpar_name="sys-R1-lp3")

    findings = await storage_recovery.check_test_partition(
        _lpar_caller(responses), inputs
    )

    assert [(finding.what, finding.detail) for finding in findings] == [
        (
            "unmapped server adapter",
            (
                f"VIOS {_VIOS_ID} has 2 vSCSI server adapter(s) toward sys-R1-lp3 "
                "(slots 3, 5) but 1 mapped"
            ),
        )
    ]


@pytest.mark.asyncio
async def test_a_class_whose_trigger_is_absent_makes_no_call():
    seen: list = []
    inputs = _inputs(_lpar_document(range(16), [_row(14, "hmc_provision_lpar (live)")]))

    await storage_recovery.check_test_partition(_lpar_caller(_LPAR_CLEAN, seen), inputs)

    assert {tool for tool, _ in seen} == {
        "hmc_run_command",
        "hmc_list_storage_mappings",
    }


@pytest.mark.parametrize(
    "tool",
    [
        "hmc_list_optical_mappings",
        "hmc_run_command",
        "hmc_list_storage_mappings",
        "hmc_get_media_repository",
        "hmc_list_optical_media",
        "hmc_get_lpar_state",
        "hmc_read_lpar_boot_order",
    ],
)
@pytest.mark.asyncio
async def test_each_failed_read_is_unreadable(tool):
    responses = {key: value for key, value in _LPAR_CLEAN.items() if key != tool}

    with pytest.raises(recovery.StateUnreadable):
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)


@pytest.mark.parametrize(
    ("artifact", "value", "message"),
    [
        ("vios_uuid", None, "vios_uuid"),
        ("vg_uuid", None, "vg_uuid"),
        ("vios_partition_id", "2", "vios_partition_id"),
    ],
)
@pytest.mark.asyncio
async def test_a_missing_document_field_is_unreadable(artifact, value, message):
    inputs = _inputs(_lpar_document(range(16, 23), _VMEDIA_ROWS, **{artifact: value}))

    with pytest.raises(recovery.StateUnreadable, match=message):
        await storage_recovery.check_test_partition(_lpar_caller(_LPAR_CLEAN), inputs)


@pytest.mark.asyncio
async def test_a_boot_write_with_no_baseline_is_unreadable():
    inputs = _inputs(
        _lpar_document([22], [_row(22, "hmc_set_lpar_boot_order (guard)", "PASS")])
    )

    with pytest.raises(recovery.StateUnreadable, match="baseline"):
        await storage_recovery.check_test_partition(_lpar_caller(_LPAR_CLEAN), inputs)


@pytest.mark.asyncio
async def test_a_mapping_without_an_adapter_id_is_unreadable_and_names_the_slots():
    responses = _lpar_responses(hmc_list_storage_mappings=[{"id": None}])

    with pytest.raises(recovery.StateUnreadable, match="slots 5"):
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)


@pytest.mark.parametrize("listing", ["5", "x,lt-lpar", "5;lt-lpar"])
@pytest.mark.asyncio
async def test_a_malformed_adapter_listing_is_unreadable(listing):
    responses = _lpar_responses(hmc_run_command=listing)

    with pytest.raises(recovery.StateUnreadable, match="server adapter"):
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)


@pytest.mark.asyncio
async def test_an_optical_entry_it_cannot_read_is_unreadable():
    responses = _lpar_responses(hmc_list_optical_mappings=[{"Storage": {}}])

    with pytest.raises(recovery.StateUnreadable, match="optical"):
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)


@pytest.mark.asyncio
async def test_an_unreadable_class_does_not_stop_the_others():
    responses = _lpar_responses(
        hmc_get_media_repository={"RepositoryName": "VMLibrary"},
    )
    del responses["hmc_list_optical_mappings"]

    with pytest.raises(recovery.StateUnreadable) as raised:
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)

    assert [finding.what for finding in raised.value.findings] == [
        "media repository left"
    ]


@pytest.mark.asyncio
async def test_pcie_findings_survive_an_unreadable_partition_class():
    responses = {
        **_responses(
            hmc_list_dedicated_pcie_slots={
                "items": [{"drc_index": _DRC, "owner_lpar": "someone"}]
            }
        ),
        **{
            key: value for key, value in _LPAR_CLEAN.items() if key != "hmc_run_command"
        },
        "hmc_get_lpar_state": "Not Activated",
    }
    responses["hmc_run_command"] = _readback(_BASELINE)

    with pytest.raises(recovery.StateUnreadable) as raised:
        await recovery.check_run(
            _lpar_caller(responses),
            (
                (pcie_recovery.check, _INPUTS),
                (storage_recovery.check_test_partition, _ALL),
            ),
        )

    assert "stranded slot" in [finding.what for finding in raised.value.findings]


# ---------------------------------------------------------------------------
# main: exit codes and what the report names
# ---------------------------------------------------------------------------


def _main(tmp_path, monkeypatch, document, findings=None, raises=None):
    """Run `main` over *document*; return (exit code, whether the HMC was contacted)."""
    contacted = []

    async def run_checks(checks, *, users=False):
        pcie = dict(checks).get(pcie_recovery.check)
        partition = dict(checks).get(storage_recovery.check_test_partition)
        lpar_config = dict(checks).get(partition_recovery.check_lpar_config)
        contacted.append((pcie, partition, users, lpar_config))
        if raises is not None:
            raise raises
        return findings or []

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return recovery.main(["--results", str(path)]), bool(contacted)


_FINDING = recovery.Finding("test partition running", "detail", "hmcpctl ...")


def test_a_clean_vmedia_run_exits_zero(tmp_path, monkeypatch, capsys):
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)

    assert _main(tmp_path, monkeypatch, document) == (0, True)
    assert "CLEAN" in capsys.readouterr().out


def test_a_stranded_vmedia_run_exits_one(tmp_path, monkeypatch):
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)

    assert _main(tmp_path, monkeypatch, document, [_FINDING]) == (1, True)


def test_a_round2_run_is_not_witnessed_and_exits_two(tmp_path, monkeypatch, capsys):
    """Its partition and network changes are checked by hand."""
    document = _lpar_document(n for n in range(16) if n != 11)

    assert _main(tmp_path, monkeypatch, document) == (2, False)
    output = capsys.readouterr().out
    assert "NOT WITNESSED" in output
    assert "CLEAN" not in output


def test_a_finding_beside_unwitnessed_subtasks_exits_two_and_prints_both(
    tmp_path, monkeypatch, capsys
):
    document = _lpar_document(range(26), _VMEDIA_ROWS)

    assert _main(tmp_path, monkeypatch, document, [_FINDING]) == (2, True)
    output = capsys.readouterr().out
    assert "STRANDED" in output
    # 0, 2 and 3 only read, so they are witnessed (#629, #1348).
    assert "NOT WITNESSED  subtasks 1, 4," in output


def test_a_document_with_no_subtasks_exits_two(tmp_path, monkeypatch, capsys):
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)
    del document["run"]

    assert _main(tmp_path, monkeypatch, document) == (2, False)
    assert "run.subtasks" in capsys.readouterr().err


def test_an_unreadable_class_exits_two_with_its_findings(tmp_path, monkeypatch, capsys):
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)
    unreadable = recovery.StateUnreadable("could not read X", [_FINDING])

    assert _main(tmp_path, monkeypatch, document, raises=unreadable) == (2, True)
    captured = capsys.readouterr()
    assert "STRANDED" in captured.out
    assert "NOT confirmed clean" in captured.err


def test_the_report_names_the_run_it_witnessed(capsys):
    document = _lpar_document([16])
    document["run"].update(tested_commit="abc1234", finished="2026-10-01T00:00:00")

    reporting.report(document, [], [], [])

    output = capsys.readouterr().out
    assert "abc1234" in output
    assert "2026-10-01T00:00:00" in output


@pytest.mark.asyncio
async def test_an_unreadable_pcie_check_still_reads_the_test_partition():
    responses = {
        **{key: value for key, value in _LPAR_CLEAN.items()},
        "hmc_get_lpar_state": "running",
    }

    with pytest.raises(recovery.StateUnreadable) as raised:
        await recovery.check_run(
            _lpar_caller(responses),
            (
                (pcie_recovery.check, _INPUTS),
                (storage_recovery.check_test_partition, _ALL),
            ),
        )

    assert "test partition running" in [
        finding.what for finding in raised.value.findings
    ]


@pytest.mark.asyncio
async def test_more_mapped_adapters_than_listed_ones_is_unreadable():
    """The surplus could cancel out an unmapped adapter, so the count cannot judge."""
    responses = _lpar_responses(
        hmc_list_storage_mappings=[{"id": "vhost0/vtscsi0"}, {"id": "vhost1/vtopt0"}]
    )

    with pytest.raises(recovery.StateUnreadable, match="2 mapped"):
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL)


def test_a_media_change_document_reads_its_media_and_power_on():
    """ST71 (#1284) leaves the same test-partition residue as the vmedia arm."""
    document = _lpar_document(
        [16, 71, 22],
        [
            _row(71, "vtd", data={"vtd": "vtopt1"}),
            _row(71, "vtd", data={"vtd": "vt;rm"}),
            _row(71, "hmc_power_on_lpar (q3)"),
        ],
        vmedia_change_names=[_BLANK, "lt_0a1b2c3d.iso", "operator.iso"],
    )

    inputs = _inputs(document)

    assert inputs.vmedia_ran and inputs.powered_on
    assert inputs.media_change_vtds == {"vtopt1"}
    assert inputs.iso_names == {
        _BLANK,
        "lt_0a1b2c3d.iso",
    }  # ST18 can add an ISO (#2525)


_MEDIA_CHANGE = _inputs(
    _lpar_document([16, 71, 22], [_row(71, "vtd", data={"vtd": "vtopt1"})])
)
_EMPTY_TARGET = {
    "id": "vhost1/vtopt1",
    "lpar_uuid": "LPAR-UUID",
    "backing_kind": None,
    "backing_name": None,
}


@pytest.mark.asyncio
async def test_an_empty_optical_target_after_st70_is_reported():
    responses = _lpar_responses(
        hmc_list_storage_mappings=[{"id": "vhost0/vtscsi0"}, _EMPTY_TARGET],
        hmc_run_command=f"5,{_TEST_LPAR},3\n7,{_TEST_LPAR},4\n",
    )

    findings = await storage_recovery.check_test_partition(
        _lpar_caller(responses), _MEDIA_CHANGE
    )

    (empty,) = [f for f in findings if f.what == "empty optical target left"]
    assert "vtopt1" in empty.detail
    assert "rmvdev -vtd vtopt1" in empty.remedy


@pytest.mark.asyncio
async def test_an_empty_optical_device_st70_never_named_is_not_reported():
    """An operator's own empty device on the test partition is baseline (#1250 capture)."""
    other = {**_EMPTY_TARGET, "id": "vhost1/vtopt0"}
    responses = _lpar_responses(
        hmc_list_storage_mappings=[{"id": "vhost0/vtscsi0"}, other],
        hmc_run_command=f"5,{_TEST_LPAR},3\n7,{_TEST_LPAR},4\n",
    )

    findings = await storage_recovery.check_test_partition(
        _lpar_caller(responses), _MEDIA_CHANGE
    )

    assert "empty optical target left" not in [f.what for f in findings]


@pytest.mark.asyncio
async def test_an_empty_optical_target_is_not_read_unless_st70_ran():
    responses = _lpar_responses(
        hmc_list_storage_mappings=[{"id": "vhost0/vtscsi0"}, _EMPTY_TARGET],
        hmc_run_command=f"5,{_TEST_LPAR},3\n7,{_TEST_LPAR},4\n",
    )

    findings = await storage_recovery.check_test_partition(
        _lpar_caller(responses), _ALL
    )

    assert "empty optical target left" not in [f.what for f in findings]


@pytest.mark.parametrize("state", ["not activated", "Not Activated"])
@pytest.mark.asyncio
async def test_a_powered_off_test_partition_reads_clean_in_either_spelling(state):
    """REST answers lower case; the CLI answers title case."""
    responses = _lpar_responses(hmc_get_lpar_state=state)

    assert (
        await storage_recovery.check_test_partition(_lpar_caller(responses), _ALL) == []
    )


# ---------------------------------------------------------------------------
# An interrupted run is never confirmed clean (#1340)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("partial", [True, "yes", 1])
@pytest.mark.parametrize("findings", [[], [_FINDING]])
def test_a_partial_run_exits_two_whatever_it_found(
    tmp_path, monkeypatch, capsys, partial, findings
):
    """The call in flight at the stop has no row, so its class was never checked."""
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)
    document["run"].update(partial=partial, finished="2026-10-01T00:00:00")

    assert _main(tmp_path, monkeypatch, document, findings) == (2, True)
    captured = capsys.readouterr()
    assert captured.out.startswith("PARTIAL ")
    assert "interrupted 2026-10-01T00:00:00" in captured.out
    assert "CLEAN" not in captured.out
    assert ("STRANDED" in captured.out) == bool(findings)
    assert "NOT confirmed clean" in captured.err


def test_a_complete_run_is_judged_on_its_findings(tmp_path, monkeypatch, capsys):
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)

    assert _main(tmp_path, monkeypatch, document) == (0, True)
    output = capsys.readouterr().out
    assert output.startswith("recovery check for")
    assert "PARTIAL" not in output
    assert "CLEAN" in output


@pytest.mark.parametrize(
    ("group", "subtasks"),
    [
        ("vmedia", [16, 17, 22]),
        ("dedicated", [24]),
        ("dedicated-core", [29]),
        ("lpar-power", [41]),
        ("provision-boot", [72]),
        ("users", [11]),
        (None, [2]),
    ],
)
def test_a_missing_marker_leaves_completion_unconfirmed(
    tmp_path, monkeypatch, capsys, group, subtasks
):
    """A document written before #1336 has no `partial` key."""
    document = _lpar_document(subtasks)
    document["config"]["vdisk_volume_group_name"] = "datavg"
    document["run"].update(group=group, finished="2026-10-01T00:00:00")
    if group == "dedicated-core":
        document["results"] = [_row(29, "hmc_list_io_slots")]
    assert _main(tmp_path, monkeypatch, document)[0] == 0
    assert "CLEAN" in capsys.readouterr().out

    del document["run"]["partial"]
    assert _main(tmp_path, monkeypatch, document)[0] == 2
    output = capsys.readouterr().out
    assert "completion unconfirmed at 2026-10-01T00:00:00" in output
    assert "interrupted 2026" not in output and "CLEAN" not in output


@pytest.mark.parametrize(
    ("marker", "marked"),
    [
        ({"partial": False}, True),
        # The arm settles an interrupted run from its own journal.
        ({"partial": True}, True),
        ({"partial": None}, False),
        ({"partial": "false"}, False),
        ({}, False),
    ],
)
def test_a_group_procedure_needs_the_marker_to_confirm_completion(
    tmp_path, monkeypatch, capsys, marker, marked
):
    from live_test.arms import profile_contract_run

    async def confirmed(_config, _document):
        return {}

    monkeypatch.setattr(profile_contract_run, "recover_document", confirmed)
    run = {"group": "partition-profile-contract", "subtasks": [45]} | marker
    document = {"run": run, "results": []}
    assert _main(tmp_path, monkeypatch, document) == (0 if marked else 2, False)
    captured = capsys.readouterr()
    assert ("CLEAN" in captured.out) == marked
    assert ("completion is unconfirmed" in captured.err) == (not marked)


# ---------------------------------------------------------------------------
# The users arm (subtask 11, #632) is witnessed by its reserved prefix
# ---------------------------------------------------------------------------

_CONSOLE = {"uuid": "console-1"}


def _users(*names: str) -> list[dict]:
    """A `hmc_list_users` answer in the parser's shape (entry UUID, wrapped UserID)."""
    return [
        {
            "UUID": f"abcdef00-0000-4000-8000-{index:012}",
            "Resource": {"UserID": {"text": name}},
        }
        for index, name in enumerate(names)
    ]


@pytest.mark.asyncio
async def test_a_surviving_scratch_user_is_reported_whoever_the_document_names():
    """A run killed before writing its document leaves an earlier run's name there."""
    call = _caller(
        {
            "hmc_get_console_info": _CONSOLE,
            "hmc_list_users": _users("operator", "hmcpctl-live-0badf00d"),
        }
    )

    findings = await recovery.check_run(call, (), users=True)

    assert [finding.remedy for finding in findings] == [
        "rmhmcusr -u hmcpctl-live-0badf00d"
    ]


@pytest.mark.asyncio
async def test_no_scratch_user_means_no_finding():
    call = _caller(
        {"hmc_get_console_info": _CONSOLE, "hmc_list_users": _users("operator")}
    )

    assert await recovery.check_run(call, (), users=True) == []


@pytest.mark.asyncio
async def test_an_unlistable_user_table_is_not_clean():
    call = _caller({"hmc_get_console_info": _CONSOLE})

    with pytest.raises(recovery.StateUnreadable, match="HMC user list"):
        await recovery.check_run(call, (), users=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("uuid", [None, "uuid-1", _users("")[0]["UUID"].upper()])
async def test_a_user_list_it_cannot_map_is_not_clean(uuid):
    """A missing, malformed or ambiguous UUID could hide a scratch user."""
    listing = [
        *_users("operator"),
        {"UUID": uuid, "Resource": {"UserID": {"text": "hmcpctl-live-0badf00d"}}},
    ]
    call = _caller({"hmc_get_console_info": _CONSOLE, "hmc_list_users": listing})

    with pytest.raises(recovery.StateUnreadable, match="list.*hmcpctl-live-0badf00d"):
        await recovery.check_run(call, (), users=True)


def _users_document(**artifacts) -> dict:
    return {
        "run": {"partial": False, "subtasks": [11], "group": "users"},
        "config": {},
        "artifacts": artifacts,
        "results": [_row(11, "hmc_create_user")],
    }


def test_a_users_run_is_witnessed_and_its_stranded_user_exits_one(
    tmp_path, monkeypatch
):
    document = _users_document(test_user_name="hmcpctl-live-0badf00d")
    finding = recovery.Finding("HMC user x", "detail", "rmhmcusr -u x")

    assert _main(tmp_path, monkeypatch, document, [finding]) == (1, True)


def test_a_clean_users_run_exits_zero(tmp_path, monkeypatch, capsys):
    document = _users_document(test_user_name=None)

    assert _main(tmp_path, monkeypatch, document) == (0, True)
    assert "CLEAN" in capsys.readouterr().out


def test_a_pre_632_document_with_an_st11_create_exits_two(tmp_path, monkeypatch):
    """Its configured user carries no prefix, so the scan cannot witness it."""
    document = _users_document(test_user_uuid="configured-user-uuid")

    assert _main(tmp_path, monkeypatch, document) == (2, False)


@pytest.fixture
def run_real_checks(tmp_path, monkeypatch):
    """Run `main` and its real checks against stub HMC replies."""

    def run(document, responses=None, seen=None):
        async def checks(selected, *, users=False):
            call = _caller(responses or {}, seen)
            return await recovery.check_run(call, selected, users=users)

        monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
        monkeypatch.setattr(recovery, "_run_checks", checks)
        path = tmp_path / "damaged.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return recovery.main(["--results", str(path)])

    return run


@pytest.mark.parametrize("subtask", [[11], {"id": 11}])
@pytest.mark.parametrize("artifacts", [{"test_user_name": "x"}, {}])
def test_a_damaged_subtask_is_reported(run_real_checks, capsys, subtask, artifacts):
    """A row that cannot say whose call it is holds the run and hides no finding."""
    document = _users_document(**artifacts)
    listing = _users("hmcpctl-live-0badf00d")
    replies = {"hmc_get_console_info": _CONSOLE, "hmc_list_users": listing}
    if artifacts:
        assert run_real_checks(document, replies) == 1
    document["results"].append(_row(11, "hmc_list_users") | {"subtask": subtask})
    assert run_real_checks(document, replies) == 2
    out = capsys.readouterr().out
    assert "NOT READ  results row 2: the subtask" in out
    assert ("STRANDED  HMC user" in out) == bool(artifacts)


@pytest.mark.parametrize("missing", ["config", "artifacts"])
def test_a_damaged_subtask_is_reported_without_run_inputs(
    run_real_checks, capsys, missing
):
    """Nothing names the partition, so the damage is reported and nothing is read."""
    document = _lpar_document(range(16, 23), _VMEDIA_ROWS)
    del document[missing]
    document["results"][0] = document["results"][0] | {"subtask": [16]}
    seen = []
    assert run_real_checks(document, seen=seen) == 2
    assert not seen
    assert "NOT READ  results row 1: the subtask" in capsys.readouterr().out


def test_a_damaged_vmedia_subtask_keeps_the_other_rows(run_real_checks, capsys):
    rows = [*_VMEDIA_ROWS, _row(16, "hmc_upload_iso") | {"subtask": {}}]
    document = _lpar_document(range(16, 23), rows)
    inputs = storage_recovery.lpar_inputs_from_document(document, [*range(16, 23)])
    whole = storage_recovery.lpar_inputs_from_document(
        document | {"results": list(_VMEDIA_ROWS)}, [*range(16, 23)]
    )
    assert dataclasses.replace(inputs, damage="") == whole
    assert run_real_checks(document) == 2
    assert f"results row {len(rows)}: the subtask" in capsys.readouterr().out


def test_a_damaged_row_beside_an_unarmed_skip_is_reported(
    unarmed_creation_results, run_real_checks, capsys
):
    _, document = unarmed_creation_results
    assert run_real_checks(document) == 0
    document["results"].append(document["results"][0] | {"subtask": [65]})
    assert run_real_checks(document) == 2
    assert "NOT READ" in capsys.readouterr().out


#: Subtasks that no runner writes; 60 was never used as a number.
_UNUSABLE = ("20", None, True, 20.0, 60, 999, [20])


@pytest.mark.parametrize("subtask", _UNUSABLE)
def test_an_unusable_subtask_is_named_by_its_position(run_real_checks, capsys, subtask):
    rows = [
        _row(39, "hmc_create_lpar (scratch)"),
        _row(39, "hmc_delete_lpar (scratch)"),
    ]
    listing = {"hmc_run_command": "lpar-A,Running\n"}
    assert run_real_checks(_lpar_document([39], rows), listing) == 0
    assert "CLEAN" in capsys.readouterr().out
    rows[1] = rows[1] | {"subtask": subtask}
    assert run_real_checks(_lpar_document([39], rows), listing) == 2
    out = capsys.readouterr().out
    assert "NOT READ  results row 2: the subtask" in out and "CLEAN" not in out


@pytest.mark.parametrize("stop", [None, RuntimeError("down")])
def test_a_check_that_cannot_run_still_names_the_unusable_row(
    tmp_path, monkeypatch, capsys, stop
):
    def bootstrap():
        return stop

    async def checks(*_, **__):
        raise stop

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", bootstrap)
    monkeypatch.setattr(recovery, "_run_checks", checks)
    document = _users_document(test_user_name="x")
    document["results"].append(_row("11", "hmc_create_user"))
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    assert recovery.main(["--results", str(path)]) == 2
    assert "results row 2: the subtask" in capsys.readouterr().err


@pytest.mark.parametrize("subtask", [59, 76])
def test_a_file_without_config_still_names_its_unusable_row(
    run_real_checks, capsys, subtask
):
    document = {
        "run": {"group": None, "subtasks": [subtask], "partial": False},
        "results": [_row(subtask, "x"), _row(str(subtask), "x")],
    }
    assert run_real_checks(document) == 2
    out = capsys.readouterr().out
    assert f"ST{subtask} recovery requires a readable" in out
    assert "results row 2: the subtask" in out


@pytest.mark.parametrize(
    ("group", "module"),
    [
        ("partition-profile-contract", "profile_contract_run"),
        ("system-profiles", "system_profiles"),
        ("lpar-memory-move", "memory_move"),
        ("lpar-accelerator-qos", "accelerator_qos"),
        ("lpar-processor-move", "processor_move"),
        ("lpar-paging-switchover", "paging_switchover"),
        ("lpar-memory-statistics", "memory_statistics"),
    ],
)
def test_a_group_procedure_never_passes_over_an_unusable_row(
    tmp_path, monkeypatch, capsys, group, module
):
    arm = import_module(f"live_test.arms.{module}")
    task = recovery.runner.SUBTASK_GROUPS[group][0]

    recovered = AsyncMock(return_value={"status": "clean"})
    monkeypatch.setattr(arm, "recover_document", recovered)
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    path = tmp_path / "results.json"
    flags = {
        "paging_switchover": ["--paging-switchover"],
        "memory_statistics": ["--memory-statistics"],
    }
    run = {"group": group, "subtasks": [task], "partial": False}
    for extra, code in ((task, 0), (str(task), 2), (999, 2), (11, 2)):
        rows = [_row(task, "x"), _row(extra, "x")]
        path.write_text(json.dumps({"run": run, "results": rows}))
        assert recovery.main(["--results", str(path), *flags.get(module, [])]) == code
        captured = capsys.readouterr()
        assert ("results row 2: " in captured.err) == (code == 2)
        attested = "CLEAN: " in captured.out or "PAGING clean" in captured.out
        assert not (code == 2 and attested)
    # The profile contract reserves its one attempt in there; statistics reserves none.
    assert recovered.await_count == (1 if module == "memory_statistics" else 4)


def test_a_paging_difference_is_reported_beside_an_unusable_row(
    tmp_path, monkeypatch, capsys
):
    from live_test.arms import paging_switchover

    async def drifted(*_):
        return {"status": "drift"}

    monkeypatch.setattr(paging_switchover, "recover_document", drifted)
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    path = tmp_path / "results.json"
    for subtask, code in ((66, 1), ("66", 2)):
        run = {"subtasks": [66], "partial": False}
        path.write_text(json.dumps({"run": run, "results": [_row(subtask, "x")]}))
        assert recovery.main(["--results", str(path), "--paging-switchover"]) == code
        assert "PAGING drift" in capsys.readouterr().out


def test_the_guest_route_names_an_unusable_row(tmp_path, capsys):
    path = tmp_path / "results.json"
    run = {"subtasks": [39], "partial": False}
    path.write_text(json.dumps({"run": run, "results": [_row(39.0, "x")]}))
    args = ["--results", str(path), "--dlpar-sha256", "f" * 64]
    assert recovery.main(args) == 2
    captured = capsys.readouterr()
    assert "results row 1: the subtask" in captured.err and "ST39 held" in captured.out


@pytest.mark.parametrize("group", ["partition-profiles", "vg-lifecycle"])
def test_the_st46_and_st42_routes_name_an_unusable_row(
    tmp_path, monkeypatch, capsys, group
):
    from live_test import profile_evidence

    monkeypatch.setattr(profile_evidence, "recover", lambda *_: 0)
    tasks = recovery.runner.SUBTASK_GROUPS[group]
    path = tmp_path / "results.json"
    run = {"group": group, "subtasks": tasks, "partial": False}
    path.write_text(json.dumps({"run": run, "results": [_row("x", "x")]}))
    path.chmod(0o600)
    assert recovery.main(["--results", str(path)]) == 2
    captured = capsys.readouterr()
    assert "results row 1: the subtask" in captured.out + captured.err
    assert "CLEAN" not in captured.out


def test_an_unusable_row_leaves_the_st46_attempt_held(tmp_path, capsys):
    from live_test import profile_evidence as profiles

    path = tmp_path / profiles.arm.CORE_RESULT
    run = {"group": profiles.arm.CORE_GROUP, "subtasks": [46], "partial": False}
    path.write_text(json.dumps({"run": run, "results": [_row("46", "x")]}))
    assert recovery.main(["--results", str(path)]) == 2
    assert "results row 1: the subtask" in capsys.readouterr().err
    assert json.loads((tmp_path / profiles.RECEIPT).read_text()) == {"held": True}
    path.write_text(json.dumps({"run": run, "results": [_row(46, "x")]}))
    assert recovery.main(["--results", str(path)]) == 2
    assert "ERROR: cannot read" in capsys.readouterr().err


@pytest.mark.parametrize("rows", [None, {}, "x", "missing"])
def test_unusable_results_are_never_clean(run_real_checks, capsys, rows):
    document = _lpar_document([39]) | {"results": rows}
    if rows == "missing":
        del document["results"]
    assert run_real_checks(document, {"hmc_run_command": "lpar-A,Running\n"}) == 2
    out = capsys.readouterr().out
    state = "missing" if rows == "missing" else "not a list"
    assert f"results is {state}, so no step can be read" in out and "CLEAN" not in out


#: Subtasks whose check reads by the system name. The users arm needs none, the PCIe arm
#: has its own, and the network arm's files are tested with that arm.
_NAMED = sorted(recovery._WITNESSED_SUBTASKS - {0, 2, 3, 9, 11, 24, 25, 29})


@pytest.mark.parametrize("config", [None, {}, {"system_name": " \t"}])
@pytest.mark.parametrize("subtask", _NAMED)
def test_a_lost_name_is_reported_without_a_read(
    run_real_checks, capsys, subtask, config
):
    document = _lpar_document([subtask], [_row(subtask, "x")])
    document["run"]["group"] = None
    document["config"] = config
    seen = []
    assert run_real_checks(document, seen=seen) == 2
    out = capsys.readouterr().out
    assert "NOT READ" in out and "CLEAN" not in out and seen == []
    if subtask not in (23, 65, 75, 77):  # These first miss other parts of the file.
        assert "system" in out.split("NOT READ", 1)[1]


def test_a_lost_name_of_the_pcie_system_is_never_sent(run_real_checks, capsys):
    document = _document() | {"results": []}
    names = {"dedicated_pcie_system_name": " \t"}
    document["config"] |= names | {"dedicated_pcie_lpar_prefix": "live-pcie-"}
    seen = []
    assert run_real_checks(document, seen=seen) == 2
    assert "system name is missing" in capsys.readouterr().out and seen == []


@pytest.mark.parametrize("name", ["system_name", "lp3_name"])
def test_a_round2_or_st65_file_with_a_lost_name_is_refused(name):
    group = recovery.runner.ROUND2_CORE
    tasks = recovery.runner.SUBTASK_GROUPS[group]
    config = {"system_name": _SYSTEM, "lp3_name": _LPAR} | {name: " "}
    document = {"run": {"group": group}, "config": config}
    with pytest.raises(ValueError, match=f"nonempty config.{name}, so"):
        recovery.round2_inputs_from_document(document, tasks)
    if name == "system_name":
        with pytest.raises(ValueError, match="ST65 recovery requires .*system_name"):
            recovery.creation_memory_inputs_from_document(document, [65])


@pytest.mark.parametrize("subtask", [37, 39, 48, 57, 70])
def test_a_file_without_a_lost_name_keeps_its_exit_code(
    run_real_checks, capsys, subtask
):
    whole = _vios_document() if subtask == 37 else _storage_document()
    whole["run"] = {"partial": False, "subtasks": [subtask], "group": None}
    replies = {
        "hmc_run_command": "No results were found.\n",
        "hmc_list_volume_groups": [{"name": _GROUP}],
        "hmc_list_vios_backups": [],
        "hmc_list_storage_mappings": _MAPPED if subtask == 37 else [],
    }
    assert run_real_checks(whole, replies) == 0
    assert "CLEAN" in capsys.readouterr().out
    del whole["config"]
    assert run_real_checks(whole, replies) == 2


def test_a_lost_name_of_the_partition_is_never_sent():
    document = _lpar_document([*range(16, 23), 40], _VMEDIA_ROWS)
    document["config"]["lp3_name"] = " "
    sent = []

    async def call(tool, **arguments):
        sent.append(arguments)
        return "PASS", ""

    with pytest.raises(recovery.StateUnreadable) as error:
        asyncio.run(storage_recovery.check_test_partition(call, _inputs(document)))
    assert str(error.value).count("no readable config.lp3_name") == 1
    assert sent
    assert all(str(value).strip() for args in sent for value in args.values())
    with pytest.raises(ValueError, match="config.lp3_name, so its backup"):
        lost = _vios_document()
        lost["config"]["lp3_name"] = ""
        recovery.vios_backup_inputs_from_document(lost, [37])


def test_a_row_outside_the_dispatch_list_is_named(run_real_checks, capsys):
    """The list lost subtask 11, so nothing looked for its user."""
    document = _users_document() | {"results": [_row(2, "x"), _row(11, "x")]}
    replies = {"hmc_get_console_info": _CONSOLE, "hmc_list_users": _users()}
    document["run"]["subtasks"] = [2, 11]
    assert run_real_checks(document, replies) == 0
    document["run"]["subtasks"] = [2]
    capsys.readouterr()
    assert run_real_checks(document, replies) == 2
    out = capsys.readouterr().out
    assert "results row 2: run.subtasks lists nothing" in out and "CLEAN" not in out


def test_a_child_row_number_keeps_the_exit_code(run_real_checks, capsys):
    from live_test import st42_history

    # What the arms write through functions they share with another arm.
    for task, shared in {25: {29, 30, 34, 35}, 72: {41}, 73: {41}, 59: {5901}}.items():
        assert shared <= set(st42_history.CHILD_ROWS[task])
    for task, children in st42_history.CHILD_ROWS.items():
        rows = [_row(number, "x") for number in (task, *children)]
        document = {"run": {"subtasks": [task]}, "results": rows}
        assert common_recovery.row_problem(document) == ""
    document = _lpar_document([59], [_row(59, "x"), _row(5901, "x")])
    assert run_real_checks(document, {"hmc_run_command": "lpar-A,Running\n"}) == 0
    assert "CLEAN" in capsys.readouterr().out


def test_a_pre_632_round2_document_still_runs_its_partition_checks(
    tmp_path, monkeypatch, capsys
):
    """The unreadable ST11 must not hide the provisioned test partition's residue."""
    document = _lpar_document(
        range(16),
        [_row(11, "hmc_create_user"), _row(14, "hmc_provision_lpar (live)")],
        test_user_uuid="configured-user-uuid",
    )

    assert _main(tmp_path, monkeypatch, document, [_FINDING]) == (2, True)
    output = capsys.readouterr().out
    assert "STRANDED" in output and "predates the users arm" in output


# ---------------------------------------------------------------------------
# The lpar-config arm (ST39, #1345)
# ---------------------------------------------------------------------------

_LPAR_CONFIG = partition_recovery.LparConfigInputs(_SYSTEM)
_LISTING_CMD = f"lssyscfg -r lpar -m {_SYSTEM} -F name,state"


def _lpar_config_caller(listing: str | None, seen: list[str]):
    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        seen.append(arguments.get("cmd", tool))
        return ("PASS", listing) if listing is not None else ("FAIL", None)

    return call


@pytest.mark.asyncio
async def test_lpar_config_scratch_partition_is_reported():
    seen: list[str] = []
    listing = (
        "lpar-A,Running\n"
        "hmcpctl-live-lpar-0a1b2c3d,Not Activated\n"
        "hmcpctl-live-lpar-0a1b2c3e-rn,Open Firmware\n"
    )

    findings = await recovery.check_run(
        _lpar_config_caller(listing, seen),
        ((partition_recovery.check_lpar_config, _LPAR_CONFIG),),
    )

    assert seen == [_LISTING_CMD]
    assert [f.what for f in findings] == [
        "partition hmcpctl-live-lpar-0a1b2c3d",
        "partition hmcpctl-live-lpar-0a1b2c3e-rn",
    ]
    assert findings[0].remedy == (
        f"rmsyscfg -r lpar -m {_SYSTEM} -n hmcpctl-live-lpar-0a1b2c3d"
    )
    assert findings[1].remedy.startswith(
        f"chsysstate -m {_SYSTEM} -r lpar -n hmcpctl-live-lpar-0a1b2c3e-rn "
        "-o shutdown --immed; rmsyscfg"
    )


@pytest.mark.asyncio
async def test_lpar_config_clean_system_has_no_finding():
    call = _lpar_config_caller("lpar-A,Running\n", [])

    assert (
        await recovery.check_run(
            call, ((partition_recovery.check_lpar_config, _LPAR_CONFIG),)
        )
        == []
    )


@pytest.mark.asyncio
async def test_lpar_config_unreadable_listing_is_not_clean():
    with pytest.raises(recovery.StateUnreadable, match="partitions of"):
        await recovery.check_run(
            _lpar_config_caller(None, []),
            ((partition_recovery.check_lpar_config, _LPAR_CONFIG),),
        )


@pytest.mark.parametrize(
    "subtask,group",
    [
        (39, "lpar-config"),
        (47, "lpar-settings"),
        (49, "lpar-physical-io"),
        (74, "lpar-vscsi-client"),
        (50, "lpar-memory-quantities"),
        (56, "lpar-processor-quantities"),
    ],
)
def test_lpar_config_run_is_witnessed(tmp_path, monkeypatch, capsys, subtask, group):
    document = {
        "run": {"partial": False, "subtasks": [subtask], "group": group},
        "config": {"system_name": _SYSTEM},
        "artifacts": {},
        "results": [],
    }

    seen = []

    async def run_checks(checks, *, users=False):
        lpar_config = dict(checks).get(partition_recovery.check_lpar_config)
        seen.append(lpar_config)
        return []

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 0
    assert seen == [partition_recovery.LparConfigInputs(_SYSTEM)]
    assert "CLEAN" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The lpar-power arm (ST41, #1346)
# ---------------------------------------------------------------------------

_LPAR_POWER = partition_recovery.LparPowerInputs(_SYSTEM, "datavg")
_LSVG = f"viosvrcmd -m {_SYSTEM} --id 2 -c 'lsvg -lv datavg'"


def _lpar_power_caller(
    partitions: str | None,
    mappings: list | None,
    adapters: str = "",
    volumes: str = "datavg:\nLV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT\n",
):
    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        if tool == "hmc_list_storage_mappings":
            return ("PASS", mappings) if mappings is not None else ("FAIL", None)
        if tool == "hmc_list_volume_groups":
            return "PASS", [{"name": "datavg", "uuid": "vg"}]
        if arguments["cmd"] == _LSVG:
            return "PASS", volumes
        if "virtualio" in arguments["cmd"]:
            return "PASS", adapters
        return ("PASS", partitions) if partitions is not None else ("FAIL", None)

    return call


@pytest.mark.asyncio
async def test_lpar_power_residue_is_reported_with_its_commands():
    listing = (
        "lpar-A,Running,aixlinux,1\n"
        "vios-A,Running,vioserver,2\n"
        "hmcpctl-live-pwr-0a1b2c3d-p,Open Firmware,aixlinux,9\n"
    )
    mappings = [
        {"id": "vhost0/vtscsi0", "backing_name": "lv_op"},
        {"id": "vhost3/vtscsi3", "backing_name": "lppwr0a1b2c3d"},
    ]
    adapters = "2,lpar-A,3\n5,hmcpctl-live-pwr-0a1b2c3d-p,2\n"
    volumes = (
        "datavg:\nLV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT\n"
        "lv_op jfs2 1 1 1 open/syncd N/A\nlppwr0a1b2c3d jfs2 1 1 1 open/syncd N/A\n"
    )

    findings = await recovery.check_run(
        _lpar_power_caller(listing, mappings, adapters, volumes),
        ((partition_recovery.check_lpar_power, _LPAR_POWER),),
    )

    assert [f.what for f in findings] == [
        "partition hmcpctl-live-pwr-0a1b2c3d-p",
        "mapping vhost3/vtscsi3 on VIOS vios-A",
        "vSCSI server adapter 5 on VIOS vios-A",
        "volume lppwr0a1b2c3d on VIOS vios-A",
    ]
    assert findings[0].remedy.startswith(
        f"chsysstate -m {_SYSTEM} -r lpar -n hmcpctl-live-pwr-0a1b2c3d-p -o shutdown"
    )
    assert 'rmvdev -vtd vtscsi3"' in findings[1].remedy
    assert findings[2].remedy == (
        f"chhwres -r virtualio --rsubtype scsi -m {_SYSTEM} -o r -p vios-A -s 5"
    )
    assert (
        findings[3].remedy
        == f'viosvrcmd -m {_SYSTEM} --id 2 -c "rmlv -f lppwr0a1b2c3d"'
    )


@pytest.mark.asyncio
async def test_lpar_power_clean_system_has_no_finding():
    call = _lpar_power_caller(
        "lpar-A,Running,aixlinux,1\nvios-A,Running,vioserver,2\n",
        [{"id": "vhost0/vtscsi0", "backing_name": "lv_op"}],
        "2,lpar-A,3\n",
    )

    assert (
        await recovery.check_run(
            call, ((partition_recovery.check_lpar_power, _LPAR_POWER),)
        )
        == []
    )


@pytest.mark.parametrize("listing", [None, 42, "", "  ", "datavg:", "not a listing"])
@pytest.mark.asyncio
async def test_lpar_power_malformed_pass_volume_inventory_is_unreadable(listing):
    call = _lpar_power_caller("vios-A,Running,vioserver,2\n", [], volumes=listing)

    with pytest.raises(recovery.StateUnreadable, match="volumes of"):
        await recovery.check_run(
            call, ((partition_recovery.check_lpar_power, _LPAR_POWER),)
        )


@pytest.mark.asyncio
async def test_lpar_power_unreadable_mappings_are_not_clean():
    call = _lpar_power_caller("vios-A,Running,vioserver,2\n", None)

    with pytest.raises(recovery.StateUnreadable, match="storage mappings"):
        await recovery.check_run(
            call, ((partition_recovery.check_lpar_power, _LPAR_POWER),)
        )


def test_the_guard_admits_only_the_exact_volume_listing():
    recovery.guard_read_only("hmc_run_command", {"cmd": _LSVG})
    for refused in (
        f"viosvrcmd -m {_SYSTEM} --id 2 -c 'rmlv -f lppwr0a1b2c3d'",
        f"viosvrcmd -m {_SYSTEM} --id 2 -c 'lsvg -lv datavg; rmlv x'",
    ):
        with pytest.raises(recovery.MutatingCallRefused):
            recovery.guard_read_only("hmc_run_command", {"cmd": refused})


@pytest.mark.parametrize("detach_probe", [False, True])
def test_lpar_power_run_is_witnessed(tmp_path, monkeypatch, capsys, detach_probe):
    document = {
        "run": {"partial": False, "subtasks": [41], "group": "lpar-power"},
        "config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"},
        "artifacts": {},
        "results": [],
    }
    if detach_probe:
        document["run"]["detach_probe"] = True
    seen = []

    async def run_checks(checks, *, users=False):
        lpar_power = dict(checks).get(partition_recovery.check_lpar_power)
        seen.append(lpar_power)
        return []

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 0
    assert seen == [_LPAR_POWER]
    assert "CLEAN" in capsys.readouterr().out


def _recover_power_file(tmp_path, monkeypatch, partitions="", **sections) -> int:
    """Recover a saved ST41 file through the real checks and an offline system."""
    document = {
        "run": {"partial": False, "subtasks": [41], "group": "lpar-power"},
        "config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"},
        "artifacts": {},
        "results": [{"subtask": 41, "tool": "hmc_create_lpar", "status": "PASS"}],
        **sections,
    }
    call = _lpar_power_caller("vios-A,Running,vioserver,2\n" + partitions, [])

    async def run_checks(checks, *, users=False):
        return await recovery.check_run(call, checks, users=users)

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return recovery.main(["--results", str(path)])


@pytest.mark.parametrize(
    ("group", "tools"),
    [
        ("lpar-power-core", ["hmc_create_lpar", "hmc_delete_lpar"]),
        ("lpar-power", ["hmc_provision_lpar", "hmc_decommission_lpar"]),
        # Saved before the split, when one run held both cycles.
        ("lpar-power", ["hmc_create_lpar", "hmc_provision_lpar"]),
    ],
)
@pytest.mark.parametrize("code", [0, 1])
def test_every_power_route_is_recovered(
    tmp_path, monkeypatch, capsys, group, tools, code
):
    name = "hmcpctl-live-pwr-0a1b2c3d"
    left = f"{name},Running,aixlinux,9\n" if code else ""
    rows = [{"subtask": 41, "tool": tool, "status": "PASS"} for tool in tools]
    run = {"subtasks": [41], "group": group, "partial": False}
    assert (
        _recover_power_file(tmp_path, monkeypatch, left, run=run, results=rows) == code
    )
    assert (f"rmsyscfg -r lpar -m {_SYSTEM} -n {name}" in capsys.readouterr().out) == (
        code == 1
    )


@pytest.mark.parametrize(
    "sections",
    [
        {"run": {"partial": False, "subtasks": [41], "group": ["lpar-power"]}},
        {"run": {"partial": False, "subtasks": [41], "group": {}}},
        {"results": [{"subtask": 41, "tool": ["hmc_create_lpar"], "status": "PASS"}]},
        {"results": [{"subtask": {}, "tool": "hmc_create_lpar", "status": "PASS"}]},
        {"run": {"partial": False, "subtasks": [3], "group": "lpar-power-core"}},
        {"run": {"partial": False, "subtasks": [3, 41], "group": "lpar-power"}},
        {"config": None},
        *(
            {
                "config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"}
                | {key: value}
            }
            for key in ("system_name", "vdisk_volume_group_name")
            for value in (None, " ", 7, ["x"])
        ),
    ],
)
def test_a_damaged_power_file_is_never_clean(tmp_path, monkeypatch, capsys, sections):
    left = "hmcpctl-live-pwr-0a1b2c3d,Running,aixlinux,9\n"
    assert _recover_power_file(tmp_path, monkeypatch, left, **sections) == 2
    out = capsys.readouterr().out
    assert "ST41 file is damaged" in out and "CLEAN" not in out
    # The file still names the system and the subtask, so its partition is still found.
    named = (sections.get("config", {"system_name": _SYSTEM}) or {}).get("system_name")
    selected = 41 in sections.get("run", {"subtasks": [41]})["subtasks"]
    if named == _SYSTEM and selected:
        assert "partition hmcpctl-live-pwr-0a1b2c3d" in out


@pytest.mark.parametrize("subtask", [41, 72, 73])
@pytest.mark.parametrize(
    "lost", [(), ("system_name",), ("vdisk_volume_group_name",), None]
)
def test_a_power_file_must_name_its_system_and_group(
    tmp_path, monkeypatch, capsys, subtask, lost
):
    names = {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"}
    missing = tuple(names) if lost is None else lost
    config = {key: value for key, value in names.items() if key not in missing}
    code = _recover_power_file(
        tmp_path,
        monkeypatch,
        run={"subtasks": [subtask], "group": None, "partial": False},
        config=config,
        results=[_row(subtask, "x")],
    )
    out = capsys.readouterr().out
    assert code == (2 if missing else 0)
    assert ("CLEAN" in out) == (not missing)
    if missing:
        assert f"ST{subtask} file is damaged" in out
        assert f"it has no readable {' or '.join(missing)}" in out


@pytest.mark.parametrize("task", sorted(recovery.runner.SUBTASKS))
def test_rows_without_a_dispatch_list_are_never_clean(
    tmp_path, monkeypatch, capsys, task
):
    """The list selects every check, so without it the rows of any arm go unread."""
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: None)
    run = {"group": None, "subtasks": [], "partial": False}
    row = {"subtask": task, "tool": "x", "status": "PASS"}
    path = tmp_path / "results.json"
    for subtasks in ([], None, [task, "x"]):
        run["subtasks"] = subtasks
        path.write_text(json.dumps({"run": run, "results": [row]}))
        assert recovery.main(["--results", str(path)]) == 2
        captured = capsys.readouterr()
        assert "CLEAN" not in captured.out
        assert "results row 1: run.subtasks lists nothing" in "".join(captured)


def test_an_arm_that_records_no_dispatch_keeps_its_exit_code(tmp_path, capsys):
    """A complete activation-source file has labelled rows and an empty list."""
    from live_test.arms import system_profile_activation_source as source

    document = {
        "run": {"group": source.GROUP, "subtasks": [], "partial": False},
        "calibration": {"consistent": True},
        "jobs": [{"id": "1", "status": "FAILED"}],
    }
    document["results"] = source._result_rows(document)
    assert document["results"]
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    assert recovery.main(["--results", str(path)]) == 0
    assert "NOT READ" not in capsys.readouterr().out
    # Only this arm's own labels stand for its rows.
    document["results"][-1]["subtask"] = "20"
    path.write_text(json.dumps(document))
    assert recovery.main(["--results", str(path)]) == 2
    assert "results row 1: the subtask" in capsys.readouterr().out


def test_every_runner_selection_records_a_dispatch_list():
    runner = recovery.runner
    for group in (None, *runner.SUBTASK_GROUPS):
        assert runner._selected_tasks(None, group)


def test_a_power_file_must_dispatch_the_subtask_of_its_group(
    tmp_path, monkeypatch, capsys
):
    groups = {
        group: tasks[0]
        for group, tasks in recovery.runner.SUBTASK_GROUPS.items()
        if len(tasks) == 1 and tasks[0] in partition_recovery._POWER_SUBTASKS
    }
    assert groups == partition_recovery._POWER_GROUPS
    for group, task in groups.items():
        for subtasks, code in (([task], 0), ([], 2), ([3, task], 2)):
            run = {"subtasks": subtasks, "group": group, "partial": False}
            assert _recover_power_file(tmp_path, monkeypatch, run=run) == code
            out = capsys.readouterr().out
            assert (f"{group} runs only subtask {task}" in out) == (code == 2)
            assert ("CLEAN" in out) == (code == 0)


@pytest.mark.parametrize(
    ("run", "config", "left", "code"),
    [
        ({"subtasks": [41], "group": "lpar-power-core"}, "gonevg", "", 0),
        ({"subtasks": [41], "group": "lpar-power-core"}, "gonevg", "x", 1),
        ({"subtasks": [70], "group": "lpar-reconfigure"}, "gonevg", "", 0),
        ({"subtasks": [70], "group": "lpar-reconfigure"}, "", "", 0),
        ({"subtasks": [41], "group": "lpar-power-core"}, "datavg", "", 0),
    ],
)
def test_an_unlisted_group_leaves_the_volumes_unchecked(
    tmp_path, monkeypatch, capsys, run, config, left, code
):
    partition = "hmcpctl-live-pwr-0a1b2c3d,Running,aixlinux,9\n" if left else ""
    assert (
        _recover_power_file(
            tmp_path,
            monkeypatch,
            partition,
            run=run | {"partial": False},
            config={"system_name": _SYSTEM, "vdisk_volume_group_name": config},
            results=[_row(run["subtasks"][0], "x")],
        )
        == code
    )
    out = capsys.readouterr().out
    unlisted = config != "datavg"
    assert ("NOT CHECKED  volumes" in out) == unlisted
    assert ("no VIOS lists volume group 'gonevg'" in out) == (config == "gonevg")
    assert ("the file names no volume group" in out) == (not config)
    assert ("nothing this run dispatched was left behind" in out) == (not unlisted)
    assert ("CLEAN" in out) == (code == 0)


def _recover_media_file(
    tmp_path, monkeypatch, *, left="", repository=True, **sections
) -> int:
    """Recover a saved release media file, with *left* mounted and listed on the VIOS."""
    held = {"name": "VMLibrary"} if repository is True else repository
    media = _LPAR_CLEAN["hmc_list_optical_media"] + ([{"name": left}] if left else [])
    mappings = _LPAR_CLEAN["hmc_list_optical_mappings"] + (
        [_optical(left)] if left else []
    )
    call = _lpar_caller(
        _lpar_responses(
            hmc_list_optical_media=media,
            hmc_list_optical_mappings=mappings,
            hmc_get_media_repository=held,
        )
    )
    document = _lpar_document([16, 18, 19, 22], _MEDIA_ROWS, **_MEDIA_RECORD) | {
        "run": _MEDIA_RUN,
        **sections,
    }

    async def run_checks(checks, *, users=False):
        return await recovery.check_run(call, checks, users=users)

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return recovery.main(["--results", str(path)])


_CREATE, _DELETE = "hmc_create_media_repository", "hmc_delete_media_repository"
_MEDIA_RUN = {"subtasks": [16, 18, 19, 22], "group": "vmedia-core", "partial": False}
_MEDIA_RECORD = {
    "vmedia_iso_name": None,
    "vmedia_blank_name": None,
    "vmedia_change_names": [],
}
_MEDIA_CONFIG = {
    "system_name": _TEST_SYSTEM,
    "lp3_name": _TEST_LPAR,
    "iso_media_name": _ISO,
}
_MEDIA_ROWS = (
    _row(16, "hmc_get_media_repository"),
    _row(18, "hmc_upload_iso (round trip)", data={"media_name": "lt_0a1b2c3d.iso"}),
    # An earlier run's medium: seen in a listing, but not made by this run.
    _row(19, "hmc_list_optical_media (baseline)", data=[{"name": _OLD_BLANK}]),
    _row(19, "hmc_create_optical_media", data={"media_name": _BLANK}),
)


def _media_artifacts(**changes) -> dict:
    return _lpar_document([], **_MEDIA_RECORD, **changes)["artifacts"]


@pytest.mark.parametrize(
    ("left", "code"), [("", 0), (_OLD_BLANK, 0), (_BLANK, 1), ("lt_0a1b2c3d.iso", 1)]
)
def test_a_release_media_file_is_checked_for_what_its_rows_made(
    tmp_path, monkeypatch, capsys, left, code
):
    """A finished run records no medium, so its own rows must still name what to look for."""
    assert _recover_media_file(tmp_path, monkeypatch, left=left) == code
    out = capsys.readouterr().out
    assert ("CLEAN" in out) == (code == 0)
    unmount = out.find(f"unmount-optical-media {_VIOS}")
    delete = out.find(f"delete-media {_VIOS}")
    assert (0 < unmount < delete) if code else (unmount == delete == -1)


def test_a_full_media_file_is_still_read_by_its_record_alone(
    tmp_path, monkeypatch, capsys
):
    run = {"subtasks": list(range(16, 23)), "group": "vmedia", "partial": False}
    rows = [_row(16, _CREATE, "SKIP"), *_MEDIA_ROWS]
    sections = {"run": run, "results": rows}
    assert _recover_media_file(tmp_path, monkeypatch, left=_BLANK, **sections) == 0
    assert "delete-media" not in capsys.readouterr().out


def test_an_interrupted_release_media_run_names_its_medium(
    tmp_path, monkeypatch, capsys
):
    sections = {
        "run": _MEDIA_RUN | {"partial": True},
        "artifacts": _media_artifacts() | {"vmedia_blank_name": _BLANK},
    }
    assert (
        _recover_media_file(tmp_path, monkeypatch, left=_BLANK, results=[], **sections)
        == 2
    )
    assert f"--name {_BLANK}" in capsys.readouterr().out
    # The same unchanged file, after the printed commands were run.
    assert _recover_media_file(tmp_path, monkeypatch, results=[], **sections) == 2
    out = capsys.readouterr().out
    assert "STRANDED" not in out and "NOT READ" not in out and "PARTIAL" in out


_FAILED_UPLOAD = _row(18, "hmc_upload_iso (round trip)", "FAIL") | {
    "note": "unmet: media-listed, cleanup failed"
}


@pytest.mark.parametrize(
    "sections",
    [
        {"run": _MEDIA_RUN | {"group": ["vmedia-core"]}},
        {"run": {"partial": False, "subtasks": [19], "group": {}}},
        {"run": _MEDIA_RUN | {"group": None}},
        {"run": _MEDIA_RUN | {"group": "vmedia"}},
        {"run": _MEDIA_RUN | {"subtasks": [16, 18]}},
        {"run": {k: v for k, v in _MEDIA_RUN.items() if k != "partial"}},
        {"results": {}},
        {"results": [_row(19, "x") | {"tool": ["hmc_create_optical_media"]}]},
        {"results": [_row(19, "x") | {"subtask": {}}]},
        # Each lost name, beside the rows that a finished run always has.
        *(
            {"results": [_row(16, "x"), _row(19, "x"), _FAILED_UPLOAD | {"data": data}]}
            for data in ({"media_name": "<REDACTED-HOST>"}, {}, [], "None", None)
        ),
        {"results": []},
        {"results": [None, "x"]},
        *(
            {"results": [row for row in _MEDIA_ROWS if row["subtask"] != subtask]}
            for subtask in (16, 18, 19)
        ),
        {"config": None},
        *(
            {"config": _MEDIA_CONFIG | {key: value}}
            for key in _MEDIA_CONFIG
            for value in (None, " ", 7)
        ),
        {"artifacts": []},
        {"artifacts": {"vios_uuid": _VIOS, "vios_partition_id": _VIOS_ID}},
        {"artifacts": _media_artifacts() | {"vmedia_blank_name": "blank"}},
        {"artifacts": _media_artifacts() | {"vmedia_repo_created": True}},
        # As a file saved today holds it, where a claim alone counts.
        {
            "artifacts": _media_artifacts(
                vmedia_repo_created=True, vmedia_vg_uuid=_VG, vmedia_repo_pending=None
            )
        },
        {"artifacts": _media_artifacts() | {"vmedia_orig_boot_order": ["/a"]}},
        {"artifacts": _media_artifacts() | {"vmedia_repo_pending": _VG}},
        {"artifacts": _media_artifacts() | {"vmedia_powered_on": True}},
        # Another route's rows: what it wrote is not for this file to offer for removal.
        {"results": [*_MEDIA_ROWS, _row(16, "hmc_create_media_repository")]},
        {"results": [*_MEDIA_ROWS, _row(20, "hmc_set_lpar_boot_order")]},
        {
            "artifacts": _media_artifacts() | {"vmedia_blank_name": _BLANK},
            "results": [_row(16, "x"), _row(19, "x"), _FAILED_UPLOAD],
        },
        *(
            {"artifacts": _media_artifacts() | {"vmedia_change_names": value}}
            for value in (5, True, {"a": 1}, [7])
        ),
    ],
)
def test_a_damaged_release_media_file_is_never_clean(
    tmp_path, monkeypatch, capsys, sections
):
    assert _recover_media_file(tmp_path, monkeypatch, left=_BLANK, **sections) == 2
    out = capsys.readouterr().out
    assert "file is damaged" in out and "CLEAN" not in out
    # Whatever still names the medium and where it is, is still read.
    if set(sections) == {"artifacts"} and "vg_uuid" in sections["artifacts"]:
        assert "run media left" in out
    assert "delete-media-repo" not in out and "boot-order" not in out


_REPOSITORY_RUN = {
    "subtasks": [16, 17, 22],
    "group": "vmedia-repository",
    "partial": False,
}
_BOOT_RUN = {"subtasks": [16, 20, 21, 22], "group": "vmedia-boot", "partial": False}
_SPLIT_RECORD = {
    "vmedia_vg_uuid": None,
    "vmedia_repo_pending": None,
    "vmedia_powered_on": False,
}


def _recover_split_file(tmp_path, monkeypatch, selection, **sections) -> int:
    rows = [_row(task, "hmc_list_volume_groups") for task in selection["subtasks"]]
    record = _media_artifacts(**_SPLIT_RECORD)
    whole = {"run": selection, "results": rows, "artifacts": record}
    return _recover_media_file(tmp_path, monkeypatch, **(whole | sections))


@pytest.mark.parametrize("run", [_REPOSITORY_RUN, _BOOT_RUN])
def test_a_damaged_file_of_a_split_media_group_is_never_clean(
    tmp_path, monkeypatch, capsys, run
):
    assert _recover_split_file(tmp_path, monkeypatch, run) == 0
    record = _media_artifacts(**_SPLIT_RECORD)
    rows = [_row(task, "x") for task in run["subtasks"]]
    damage: list[dict] = [
        {"run": run | {"group": [run["group"]]}},
        {"run": run | {"subtasks": [16, 22]}},
        {"run": run | {"partial": None}},
        {"config": _MEDIA_CONFIG | {"iso_media_name": " "}},
        {"results": {}},
        {"results": [*rows, _row(19, "hmc_create_optical_media")]},
        *({"results": rows[:n] + rows[n + 1 :]} for n in range(len(rows))),
        *(
            {"artifacts": {k: v for k, v in record.items() if k != key}}
            for key in ("vmedia_repo_created", "vmedia_blank_name", *_SPLIT_RECORD)
            if key != "vmedia_vg_uuid"
        ),
        *(
            {"artifacts": record | change}
            for change in (
                {"vmedia_repo_created": 1},
                {"vmedia_repo_created": True},  # It names no group.
                {"vmedia_repo_created": True, "vmedia_vg_uuid": 7},
                {"vmedia_repo_created": True, "vmedia_vg_uuid": " "},
                _CLAIM | {"vmedia_repo_pending": _VG},
                {"vmedia_repo_pending": " "},
                {"vmedia_repo_pending": 7},
                {"vmedia_powered_on": None},
                {"vmedia_orig_boot_order": "/a"},
                {"vmedia_orig_boot_order": [7]},
            )
        ),
    ]
    capsys.readouterr()
    for sections in damage:
        assert _recover_split_file(tmp_path, monkeypatch, run, **sections) == 2, (
            sections
        )
        out = capsys.readouterr().out
        assert "file is damaged" in out and "CLEAN" not in out, sections
        assert "delete-media-repo" not in out, sections


@pytest.mark.parametrize("subtasks", [[16, 17, 22], [2]])
def test_a_repository_that_may_be_the_runs_is_never_offered_for_deletion(
    tmp_path, monkeypatch, capsys, subtasks
):
    """The second file only restored the mark: it dispatched no media subtask."""
    sections = {
        "run": {"subtasks": subtasks, "group": None, "partial": False},
        "artifacts": _media_artifacts(
            **_SPLIT_RECORD | {"vmedia_repo_pending": "vg-uuid-2"}
        ),
        "results": [_row(subtasks[0], "hmc_create_media_repository", "FAIL")],
    }
    assert _recover_media_file(tmp_path, monkeypatch, **sections) == 1
    out = capsys.readouterr().out
    assert "media repository unconfirmed" in out
    assert "list-optical-media" in out and "--vg vg-uuid-2" in out
    assert "delete-media-repo" not in out


_NONE_READ = _row(16, "hmc_get_media_repository (rootvg, none)", data=None)
_MADE = (_NONE_READ, _row(16, _CREATE))
_GONE_NOTE = {"note": "repository already gone (expected on re-run)"}
_READ_NOTE = {"note": "a repository read failed"}
_FOUND = _row(16, _CREATE, "SKIP") | {"note": "a repository already exists"}
_CLAIM = {"vmedia_repo_created": True, "vmedia_vg_uuid": _VG}
_DROPPED = _row(16, "hmc_get_media_repository (restored ownership)", "FAIL")


def _recover_older_file(
    tmp_path, monkeypatch, rows, record, *, repository: object = True
) -> int:
    return _recover_media_file(
        tmp_path,
        monkeypatch,
        repository=repository,
        run={"subtasks": [16, 17, 22], "group": None, "partial": False},
        artifacts=_media_artifacts() | record,
        results=list(rows),
    )


@pytest.mark.parametrize(
    "rows",
    [
        _MADE,
        # ST22 skipped its delete, which changed nothing.
        (*_MADE, _row(22, _DELETE, "SKIP") | {"note": "not confirmed"}),
        # ST17 replaced the repository twice.
        (*_MADE, *(_row(17, f"{t} (x)") for t in (_DELETE, _CREATE) * 2)),
    ],
)
@pytest.mark.parametrize("record", [_CLAIM, {"vmedia_repo_created": True}])
def test_an_older_file_that_proves_its_create_names_the_repository_the_runs(
    tmp_path, monkeypatch, capsys, rows, record
):
    assert _recover_older_file(tmp_path, monkeypatch, rows, record) == 1
    out = capsys.readouterr().out
    assert "media repository left" in out and "delete-media-repo" in out
    gone = _recover_older_file(tmp_path, monkeypatch, rows, record, repository=None)
    assert gone == 0 and "CLEAN" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("rows", "record"),
    [
        # The claim is true, and its rows are missing or contradict it.
        ((), _CLAIM),
        ((), {"vmedia_repo_created": 1}),
        ((_FOUND,), _CLAIM),
        ((*_MADE, _row(22, _DELETE)), _CLAIM),
        (_MADE, _CLAIM | {"vmedia_vg_uuid": "vg-uuid-2"}),
        # The create passed, and the run never claimed it.
        (_MADE, {}),
        # The create failed, or its reply was lost; the old arm claimed what it read back.
        ((_NONE_READ, _row(16, _CREATE, "FAIL")), {}),
        ((_NONE_READ, _row(16, _CREATE, "FAIL")), _CLAIM),
        # A create after a doubt, or with nothing read before it, proves nothing.
        ((_NONE_READ, _row(16, _CREATE, "FAIL"), _row(17, _CREATE)), _CLAIM),
        ((_row(16, _CREATE), _NONE_READ), _CLAIM),
        # The delete failed, alone or before the next create.
        ((*_MADE, _row(22, _DELETE, "FAIL")), _CLAIM),
        ((*_MADE, _row(17, _DELETE, "FAIL"), _row(17, _CREATE)), _CLAIM),
        # The run's own is gone, so this one was made later.
        ((*_MADE, _row(22, _DELETE)), {}),
        ((*_MADE, _row(22, _DELETE, "SKIP") | _GONE_NOTE), _CLAIM),
        # A rerun dropped the claim of the file that it restored.
        ((_DROPPED, _FOUND), {}),
        ((_row(16, _CREATE, "SKIP") | _READ_NOTE,), {}),
        # ST16 was interrupted, perhaps in its create.
        ((_NONE_READ,), {}),
    ],
)
def test_an_older_file_that_proves_no_claim_says_what_to_inspect(
    tmp_path, monkeypatch, capsys, rows, record
):
    assert _recover_older_file(tmp_path, monkeypatch, rows, record) == 1
    out = capsys.readouterr().out
    assert "media repository unconfirmed" in out and "list-optical-media" in out
    assert "made after the run" in out and "delete-media-repo" not in out
    gone = _recover_older_file(tmp_path, monkeypatch, rows, record, repository=None)
    assert gone == 0 and "CLEAN" in capsys.readouterr().out


@pytest.mark.parametrize(
    "lost",
    [
        None,
        *(_row(22, _DELETE) | {"tool": tool} for tool in ([_DELETE], None)),
        *(_row(22, _DELETE) | {"subtask": task} for task in ("22", None)),
    ],
)
@pytest.mark.parametrize("subtasks", [[16, 17, 22], [16, 17, 22, 24, 25]])
def test_an_older_file_with_a_row_that_cannot_be_read_proves_no_claim(
    tmp_path, monkeypatch, capsys, lost, subtasks
):
    """Another arm's check removes the row before the repository is judged."""
    code = _recover_media_file(
        tmp_path,
        monkeypatch,
        run={"subtasks": subtasks, "group": None, "partial": False},
        artifacts=_media_artifacts() | _CLAIM,
        results=[*_MADE, lost],
    )
    out = capsys.readouterr().out
    assert "media repository unconfirmed" in out and "delete-media-repo" not in out
    assert code == 2 and "by hand" in out


@pytest.mark.parametrize("subtasks", [[16, 71, 22], [*range(16, 23)], [2]])
def test_a_damaged_record_outside_the_media_groups_is_never_clean(
    tmp_path, monkeypatch, capsys, subtasks
):
    whole = _media_artifacts(**_SPLIT_RECORD)

    def recovered(artifacts):
        code = _recover_media_file(
            tmp_path,
            monkeypatch,
            run={"subtasks": subtasks, "group": None, "partial": False},
            artifacts=artifacts,
            results=[_FOUND | {"subtask": subtasks[0]}],
        )
        return code, capsys.readouterr().out

    code, out = recovered(whole)
    assert "is damaged" not in out and code == 0
    for change in (
        {"vmedia_repo_created": 1},
        {"vmedia_repo_created": None},
        {"vmedia_repo_created": True},  # It names no group.
        _CLAIM | {"vmedia_repo_pending": _VG},
        {"vmedia_repo_pending": 7},
        {"vmedia_powered_on": "true"},
        {"vmedia_orig_boot_order": [7]},
    ):
        code, out = recovered(whole | change)
        assert code == 2 and "power is damaged" in out and "CLEAN" not in out, change
        assert "delete-media-repo" not in out, change
    del whole["vmedia_repo_pending"]
    assert recovered(whole)[0] == 2


def test_an_empty_pending_mark_is_not_damage(tmp_path, monkeypatch, capsys):
    record = _media_artifacts(**_SPLIT_RECORD | {"vmedia_repo_pending": ""})
    sections = {"artifacts": record}
    assert _recover_split_file(tmp_path, monkeypatch, _BOOT_RUN, **sections) == 2
    out = capsys.readouterr().out
    assert "is damaged" not in out and "in every volume group" in out


@pytest.mark.parametrize("rows", [(_FOUND,), (_row(22, "x"),)])
def test_an_older_file_that_changed_no_repository_is_clean(
    tmp_path, monkeypatch, capsys, rows
):
    assert _recover_older_file(tmp_path, monkeypatch, rows, {}) == 0
    assert "CLEAN" in capsys.readouterr().out


@pytest.mark.parametrize("rows", [_MADE, (*_MADE, _row(22, _DELETE, "FAIL"))])
@pytest.mark.parametrize(
    ("record", "repository"),
    [
        ({"vios_uuid": None}, True),
        ({"vg_uuid": None, "vmedia_vg_uuid": None}, True),
        ({}, CallFailure("HMCError", "unreadable", None, None, False)),
    ],
)
def test_an_older_repository_that_cannot_be_read_is_never_clean(
    tmp_path, monkeypatch, capsys, rows, record, repository
):
    claim = _CLAIM | record
    code = _recover_older_file(
        tmp_path, monkeypatch, rows, claim, repository=repository
    )
    out = capsys.readouterr().out
    assert code == 2 and "NOT READ" in out and "CLEAN" not in out
    assert ("in every volume group" in out) == (repository is True)


def test_a_file_saved_today_is_not_judged_by_its_rows():
    inputs = _inputs(_lpar_document([16, 17, 22], _MADE, vmedia_repo_pending=None))
    assert not inputs.repository_owned and inputs.repository_pending is None


def test_a_media_record_that_is_not_a_list_does_not_stop_the_other_checks(
    tmp_path, monkeypatch, capsys
):
    sections = {
        "run": {"partial": False, "subtasks": [16, 22], "group": "vmedia"},
        "artifacts": _media_artifacts()
        | {"vmedia_blank_name": _BLANK, "vmedia_change_names": 5},
    }
    assert _recover_media_file(tmp_path, monkeypatch, left=_BLANK, **sections) == 2
    out = capsys.readouterr().out
    assert "vmedia_change_names" in out and "run media left" in out


@pytest.mark.asyncio
async def test_lpar_reconfigure_disk_residue_is_reported():
    listing = (
        "vios-A,Running,vioserver,2\nhmcpctl-live-pwr-0a1b2c3d-p,Running,aixlinux,9\n"
    )
    mappings = [
        {"id": "vhost3/vtscsi3", "backing_name": "lppwr0a1b2c3d"},
        {"id": "vhost4/vtscsi4", "backing_name": "lprcf0a1b2c3d"},
    ]
    adapters = "5,hmcpctl-live-pwr-0a1b2c3d-p,2\n6,hmcpctl-live-lpar-0a1b2c3d-r,2\n"
    volumes = (
        "datavg:\nLV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT\n"
        "lprcf0a1b2c3d jfs2 1 1 1 closed/syncd N/A\n"
    )
    inputs = partition_recovery.lpar_reconfigure_inputs_from_document(
        {"config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"}},
        [70],
    )

    findings = await recovery.check_run(
        _lpar_power_caller(listing, mappings, adapters, volumes),
        ((partition_recovery.check_lpar_reconfigure_storage, inputs),),
    )

    assert [f.what for f in findings] == [
        "mapping vhost4/vtscsi4 on VIOS vios-A",
        "vSCSI server adapter 6 on VIOS vios-A",
        "volume lprcf0a1b2c3d on VIOS vios-A",
    ]
    assert all("lpar-reconfigure" in f.detail for f in findings)


def test_lpar_reconfigure_inputs_need_its_subtask_and_system():
    document = {"config": {"system_name": _SYSTEM}}
    assert (
        partition_recovery.lpar_reconfigure_inputs_from_document(document, [39]) is None
    )
    assert partition_recovery.lpar_reconfigure_inputs_from_document({}, [70]) is None
    inputs = partition_recovery.lpar_reconfigure_inputs_from_document(document, [70])
    assert (inputs.system_name, inputs.volume_group, inputs.label) == (
        _SYSTEM,
        "",
        "lpar-reconfigure",
    )


# ---------------------------------------------------------------------------
# The provision-boot arm (ST72, #1849)
# ---------------------------------------------------------------------------

_MEDIUM = "hmcpctl_0a1b2c3d4e5f.iso"
_BOOT_MEDIA = storage_recovery.ProvisionBootMediaInputs(
    _SYSTEM, "vios-uuid", "repo", _MEDIUM
)


def _media_caller(names: list[str] | None):
    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        assert tool == "hmc_list_optical_media" and arguments["vg_uuid"] == "repo"
        if names is None:
            return "FAIL", None
        return "PASS", [{"name": name} for name in names]

    return call


@pytest.mark.asyncio
async def test_a_provision_boot_medium_left_is_reported_with_its_command():
    findings = await recovery.check_run(
        _media_caller(["other.iso", _MEDIUM]),
        ((storage_recovery.check_provision_boot_media, _BOOT_MEDIA),),
    )

    assert [f.what for f in findings] == [f"medium {_MEDIUM}"]
    assert "delete-media vios-uuid --vg repo --name" in findings[0].remedy


@pytest.mark.asyncio
async def test_a_deleted_provision_boot_medium_is_clean():
    checks = ((storage_recovery.check_provision_boot_media, _BOOT_MEDIA),)

    assert await recovery.check_run(_media_caller(["other.iso"]), checks) == []


@pytest.mark.parametrize(
    "inputs",
    [
        _BOOT_MEDIA,
        storage_recovery.ProvisionBootMediaInputs(_SYSTEM, "vios-uuid", None, None),
    ],
)
@pytest.mark.asyncio
async def test_an_unread_or_unreported_medium_is_not_clean(inputs):
    with pytest.raises(recovery.StateUnreadable):
        await recovery.check_run(
            _media_caller(None),
            ((storage_recovery.check_provision_boot_media, inputs),),
        )


def test_a_provision_boot_run_is_witnessed_by_both_checks(
    tmp_path, monkeypatch, capsys
):
    document = {
        "run": {"partial": False, "subtasks": [72], "group": "provision-boot"},
        "config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "datavg"},
        "artifacts": {
            "provision_boot_media": {
                "vios_uuid": "vios-uuid",
                "vg_uuid": "repo",
                "media_name": _MEDIUM,
            }
        },
        "results": [],
    }
    seen = []

    async def run_checks(checks, *, users=False):
        seen.append(dict(checks))
        return []

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 0
    assert seen == [
        {
            partition_recovery.check_lpar_power: _LPAR_POWER,
            storage_recovery.check_provision_boot_media: _BOOT_MEDIA,
        }
    ]
    assert "CLEAN" in capsys.readouterr().out


def test_a_logical_workflow_run_is_witnessed_by_the_lpar_power_check():
    """ST73 reuses lpar-power's names, so its residue is found the same way."""
    document = {"config": {"system_name": _SYSTEM, "vdisk_volume_group_name": "vg"}}

    assert partition_recovery.lpar_power_inputs_from_document(
        document, [73]
    ) == partition_recovery.LparPowerInputs(_SYSTEM, "vg")
    assert 73 in recovery._WITNESSED_SUBTASKS


def test_a_provision_boot_run_refused_before_its_call_reads_no_medium():
    document = {"config": {"system_name": _SYSTEM}, "artifacts": {}}

    assert (
        storage_recovery.provision_boot_media_inputs_from_document(document, [72])
        is None
    )


# ---------------------------------------------------------------------------
# The vios-backup arm (ST37, #1349)
# ---------------------------------------------------------------------------

_VIOS_INPUTS = backup_recovery.VIOSBackupInputs(
    system_name=_SYSTEM,
    lpar_name="sys-R1-lp3",
    vios="vios-A",
    vios_uuid="0000000A-ABCD-4EF0-8ABC-00000000000A",
    backup_name="hmcpctl-live-st37-0a1b2c3d",
    mapping_id="vhost0/lp3-disk",
    backing="lp3-vd1",
)
_MAPPED = [{"id": "vhost0/lp3-disk", "backing_name": "lp3-vd1"}]


def _vios_document(subtasks=(37,), **artifacts) -> dict:
    return {
        "run": {"partial": False, "subtasks": list(subtasks)},
        "config": {"system_name": _SYSTEM, "lp3_name": "sys-R1-lp3"},
        "artifacts": {
            "vios_backup_vios": "vios-A",
            "vios_backup_vios_uuid": "0000000A-ABCD-4EF0-8ABC-00000000000A",
            "vios_backup_name": "hmcpctl-live-st37-0a1b2c3d",
            "vios_backup_mapping": "vhost0/lp3-disk",
            "vios_backup_backing": "lp3-vd1",
            **artifacts,
        },
        "results": [],
    }


@pytest.mark.asyncio
async def test_a_clean_vios_backup_run_yields_no_findings():
    seen: list[str] = []
    responses = {"hmc_list_vios_backups": [], "hmc_list_storage_mappings": _MAPPED}

    assert (
        await recovery.check_vios_backup(_caller(responses, seen), _VIOS_INPUTS) == []
    )
    assert set(seen) == {"hmc_list_vios_backups", "hmc_list_storage_mappings"}


@pytest.mark.asyncio
async def test_a_kept_backup_is_reported_with_its_rmviosbk():
    responses = {
        "hmc_list_vios_backups": [
            {"name": "hmcpctl-live-st37-0a1b2c3d", "type": "viosioconfig"}
        ],
        "hmc_list_storage_mappings": _MAPPED,
    }

    (finding,) = await recovery.check_vios_backup(_caller(responses), _VIOS_INPUTS)

    assert finding.remedy == (
        "rmviosbk -t viosioconfig -m sys-R1 -p vios-A -f hmcpctl-live-st37-0a1b2c3d"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rendered",
    ["hmcpctl-live-st37-0a1b2c3d.tar.gz", "vios-A/hmcpctl-live-st37-0a1b2c3d"],
)
async def test_a_kept_backup_rendered_differently_is_still_reported(rendered):
    responses = {
        "hmc_list_vios_backups": [{"name": rendered, "type": "viosioconfig"}],
        "hmc_list_storage_mappings": _MAPPED,
    }

    (finding,) = await recovery.check_vios_backup(_caller(responses), _VIOS_INPUTS)

    assert finding.what == "VIOS backup left"


@pytest.mark.asyncio
async def test_a_missing_disk_mapping_is_reported_with_its_mkvdev():
    responses = {"hmc_list_vios_backups": [], "hmc_list_storage_mappings": []}

    (finding,) = await recovery.check_vios_backup(_caller(responses), _VIOS_INPUTS)

    assert finding.remedy == (
        'viosvrcmd -m sys-R1 -p vios-A -c "mkvdev -vdev lp3-vd1 -vadapter vhost0 '
        '-dev lp3-disk"'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "responses",
    [
        {"hmc_list_storage_mappings": _MAPPED},
        {"hmc_list_vios_backups": []},
    ],
    ids=["backups-unreadable", "mappings-unreadable"],
)
async def test_an_unreadable_vios_listing_is_not_clean(responses):
    with pytest.raises(recovery.StateUnreadable):
        await recovery.check_vios_backup(_caller(responses), _VIOS_INPUTS)


@pytest.mark.asyncio
async def test_a_mapping_name_that_is_not_a_device_name_is_not_used():
    inputs = backup_recovery.VIOSBackupInputs(
        **{**vars(_VIOS_INPUTS), "mapping_id": "vhost0/x;rmdev"}
    )

    with pytest.raises(recovery.StateUnreadable, match="plain device names"):
        await recovery.check_vios_backup(_caller({}), inputs)


def test_vios_backup_inputs_need_subtask_37_and_its_artifacts():
    assert recovery.vios_backup_inputs_from_document(_vios_document(), [37]) == (
        _VIOS_INPUTS
    )
    assert recovery.vios_backup_inputs_from_document(_vios_document(), [16]) is None
    assert (
        recovery.vios_backup_inputs_from_document(
            _vios_document(vios_backup_name=None), [37]
        )
        is None
    )


def test_a_vios_backup_run_is_witnessed(tmp_path, monkeypatch, capsys):
    async def checks(checks, *, users=False):
        pcie = dict(checks).get(pcie_recovery.check)
        partition = dict(checks).get(storage_recovery.check_test_partition)
        vios = dict(checks).get(recovery.check_vios_backup)
        assert pcie is None and partition is None
        return await recovery.check_vios_backup(
            _caller({"hmc_list_vios_backups": [], "hmc_list_storage_mappings": []}),
            vios,
        )

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(_vios_document()), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 1
    output = capsys.readouterr().out
    assert "disk mapping missing" in output
    assert "NOT WITNESSED" not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backups", "what"),
    [
        (
            [{"name": "hmcpctl-live-st37-0a1b2c3d", "type": "viosioconfig"}],
            "VIOS off baseline, backup kept",
        ),
        ([], "VIOS off baseline, backup gone"),
    ],
)
async def test_an_off_baseline_run_is_never_clean(backups, what):
    inputs = backup_recovery.VIOSBackupInputs(
        **{**vars(_VIOS_INPUTS), "off_baseline": True}
    )
    responses = {"hmc_list_vios_backups": backups, "hmc_list_storage_mappings": _MAPPED}

    (finding,) = await recovery.check_vios_backup(_caller(responses), inputs)

    assert finding.what == what


def test_the_kept_backup_row_marks_the_run_off_baseline():
    document = _vios_document()
    document["results"] = [
        {"tool": "final compare (lsmap -all -net)", "status": "FAIL"},
        {"tool": recovery.vios_backup.KEPT_ROW, "status": "FAIL"},
    ]

    inputs = recovery.vios_backup_inputs_from_document(document, [37])

    assert inputs is not None and inputs.off_baseline
    compared_only = _vios_document()
    compared_only["results"] = [
        {"tool": "final compare (lsmap -all)", "status": "FAIL"}
    ]
    assert not recovery.vios_backup_inputs_from_document(
        compared_only, [37]
    ).off_baseline


# ---------------------------------------------------------------------------
# The network arm (ST9, #629)
# ---------------------------------------------------------------------------

_LPAR_CNA = {
    "UUID": "0000C0A0-0000-4000-8000-000000000000",
    "Resource": {"PortVLANID": "1"},
}


def _network_document(**artifacts):
    rows = [
        {"subtask": 9, "tool": "hmc_create_virtual_network (create)", "status": "PASS"},
        {
            "subtask": 9,
            "tool": "hmc_list_adapters (ClientNetworkAdapter, baseline)",
            "status": "PASS",
            "data": [_LPAR_CNA],
        },
    ]
    return {
        "run": {"partial": False, "group": "network", "subtasks": [2, 9]},
        "config": {"system_name": "sys-one", "lp3_name": "lp-three"},
        "artifacts": {"test_vlan_id": 3101, **artifacts},
        "results": rows,
    }


def _network_inputs():
    inputs = recovery.network_inputs_from_document(_network_document(), [2, 9])
    assert inputs is not None
    return inputs


def _clean_hmc(**overrides):
    responses = {
        "hmc_list_virtual_networks": [
            {"UUID": "net-1", "Resource": {"NetworkVLANID": "3100", "NetworkName": "x"}}
        ],
        "hmc_list_adapters": [_LPAR_CNA],
        "hmc_list_vios_vfc_group_labels": [{"name": "prod-group"}],
    }
    responses.update(overrides)
    return responses


def test_network_inputs_come_from_the_runs_own_st9_rows():
    inputs = _network_inputs()
    assert inputs.vlan == 3101
    assert set(inputs.adapters) == {"ClientNetworkAdapter"}
    assert recovery.network_inputs_from_document(_network_document(), [2]) is None
    skipped = _network_document()
    skipped["results"] = [{"subtask": 9, "tool": "network arm", "status": "SKIP"}]
    assert recovery.network_inputs_from_document(skipped, [9]) is None


def test_a_vlan_never_created_is_not_witnessed_from_a_restored_artifact():
    document = _network_document()
    document["results"] = document["results"][1:]
    assert recovery.network_inputs_from_document(document, [9]).vlan is None


def test_a_storage_write_after_a_skipped_create_is_not_damage():
    document = _network_document(test_vlan_id=None)
    skip = _row(9, "hmc_create_virtual_network", "SKIP")
    delete = _row(9, "hmc_delete_adapter (verified fixture delete)")
    document["results"] = [skip, document["results"][1], delete]
    assert recovery.network_inputs_from_document(document, [2, 9]).problems == ()
    # A run with a target has a read titled "after" beside that delete.
    document["results"].append(_row(9, "network target"))
    document["results"].append(_row(9, "hmc_list_adapters (x, after add)"))
    assert recovery.network_inputs_from_document(document, [2, 9]).problems == ()


def test_an_st9_file_from_before_the_network_group_is_not_damaged():
    document = _network_document()
    document["run"] = {"partial": False, "group": None, "subtasks": [9]}
    document["results"] = [_row(9, "hmc_create_virtual_network")]
    assert recovery.network_inputs_from_document(document, [9]) is None
    # A file that only lost its group keeps the title of the group's create.
    document["results"] = [_row(9, "hmc_create_virtual_network (create)")]
    assert recovery.network_inputs_from_document(document, [9]).vlan == 3101
    del document["config"]
    assert recovery.network_inputs_from_document(document, [9]).lost


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "reported"),
    [(None, True), (" ", True), ("hmcpctl-live-vlan3101-0badcafe", True), ("x", False)],
)
async def test_an_unreadable_network_entry_is_reported_unless_named(name, reported):
    entry = {"UUID": "net-2", "Resource": {"NetworkVLANID": "?", "NetworkName": name}}
    call = _caller(_clean_hmc(hmc_list_virtual_networks=[entry]))
    if not reported:
        assert await recovery.check_network(call, _network_inputs()) == []
        return
    with pytest.raises(recovery.StateUnreadable, match="VLAN of virtual network"):
        await recovery.check_network(call, _network_inputs())


@pytest.mark.asyncio
async def test_a_clean_network_run_yields_no_findings():
    assert await recovery.check_network(_caller(_clean_hmc()), _network_inputs()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "what"),
    [
        (
            {
                "hmc_list_virtual_networks": [
                    {
                        "UUID": "net-9",
                        "Resource": {
                            "NetworkVLANID": "3101",
                            "NetworkName": "anything",
                        },
                    }
                ]
            },
            "network left on the test VLAN",
        ),
        (
            {
                "hmc_list_adapters": [
                    _LPAR_CNA,
                    {"UUID": "00000001-0000-4000-8000-000000000000", "Resource": {}},
                ]
            },
            "ClientNetworkAdapter off its baseline",
        ),
        (
            {
                "hmc_list_adapters": [
                    {
                        **_LPAR_CNA,
                        "Resource": {**_LPAR_CNA["Resource"], "LocalPartitionID": "4"},
                    }
                ]
            },
            "ClientNetworkAdapter off its baseline",
        ),
        (
            {"hmc_list_vios_vfc_group_labels": [{"name": "hmcl-0a1b2c3d"}]},
            "vFC group label left",
        ),
    ],
)
async def test_each_network_residue_is_a_finding(overrides, what):
    call = _caller(_clean_hmc(**overrides))
    findings = await recovery.check_network(call, _network_inputs())
    assert [finding.what for finding in findings] == [what]
    # Lost rows keep the finding, but nothing shows that the VLAN was unused.
    lost = dataclasses.replace(_network_inputs(), problems=("lost rows",))
    with pytest.raises(recovery.StateUnreadable, match="lost rows") as stop:
        await recovery.check_network(call, lost)
    assert [finding.what for finding in stop.value.findings] == [what]
    assert "unused before the run" not in str(stop.value.findings)


@pytest.mark.asyncio
async def test_an_unreadable_network_listing_is_not_clean():
    with pytest.raises(recovery.StateUnreadable):
        await recovery.check_network(
            _caller(_clean_hmc(hmc_list_virtual_networks=None)), _network_inputs()
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("partition", ["", "bad", "0", None])
async def test_network_recovery_rejects_malformed_partition(partition):
    row = {
        **_LPAR_CNA,
        "Resource": {**_LPAR_CNA["Resource"], "LocalPartitionID": partition},
    }
    with pytest.raises(recovery.StateUnreadable, match="could not compare"):
        await recovery.check_network(
            _caller(_clean_hmc(hmc_list_adapters=[row])), _network_inputs()
        )


def test_a_network_run_is_witnessed_and_can_exit_clean(tmp_path, monkeypatch, capsys):
    async def checks(checks, *, users=False):
        network_inputs = dict(checks).get(recovery.check_network)
        assert network_inputs is not None
        return await recovery.check_network(_caller(_clean_hmc()), network_inputs)

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(_network_document()), encoding="utf-8")

    assert recovery.main(["--results", str(path)]) == 0
    output = capsys.readouterr().out
    assert "CLEAN" in output
    assert "NOT WITNESSED" not in output


_SCSI_BASELINE = "hmc_run_command (vSCSI adapters, baseline)"
_FC_BASELINE = "hmc_list_fc_ports (vFC adapters, baseline)"
_FC_REFUSAL = "Invalid or contradictory Fibre Channel slot inventory"
_BAD_SCSI = "vios-A,1,200000,server,7,4\n"
_INSPECT_NATIVE = "Inspect the native adapter slots on the HMC: "


@pytest.fixture
def native_run(tmp_path, monkeypatch, mock_hmc):
    """Run ST9 offline, then recover it with native reads made by the real tools."""
    import test_live_network_arm as st9

    real_call = recovery.runner.RunState.call
    real_check = recovery.check_network

    def connection(**_kwargs):
        return offline_hmc_config(verify_ssl=True)

    def produce(hmc=None):
        hmc = hmc or st9.FakeHMC()
        state = st9._state(monkeypatch, hmc)
        scripted = recovery.runner.RunState.call
        asyncio.run(st9.network.mutate_virtual_networking(object(), state))
        document = {
            "run": {"group": "network", "subtasks": [9], "partial": False},
            "artifacts": dataclasses.asdict(state.artifacts),
            "config": dataclasses.asdict(state.config),
            "results": json.loads(json.dumps(state.results, default=str)),
        }
        run = Mock(document=document, hmc=hmc, fc="".join(map(st9._fc_text, hmc.fc)))
        run.saved = {row["tool"]: row for row in document["results"]}
        run.adds = hmc.mutations()

        async def ssh(config, cmd, **_kwargs):
            assert config.verify_ssl is True
            run.commands.append(cmd)
            reply = run.fc if "--rsubtype fc" in cmd else hmc.scsi
            if isinstance(reply, Exception):
                raise reply
            return reply

        async def call(self, client, tool, **kwargs):
            if tool == "hmc_list_fc_ports" or "scsi" in kwargs.get("cmd", ""):
                return await real_call(self, client, tool, **kwargs)
            return await scripted(self, client, tool, **kwargs)

        async def check(*args):
            try:
                findings = await real_check(*args)
            except recovery.StateUnreadable as error:
                problems = str(error).split("; ")
                run.missing = [p for p in problems if ": cannot verify the " in p]
                run.problems = [p for p in problems if p not in run.missing]
                raise
            run.problems = run.missing = []
            return findings

        for module in ("server_tools.command", "ssh.io_inventory"):
            monkeypatch.setattr(f"hmcpctl.{module}.run_hmc_command", ssh)
        monkeypatch.setattr("hmcpctl.client.client_factory.build_config", connection)
        monkeypatch.setattr(
            "hmcpctl.operations.virtualization.vnic.resolve_ssh_names",
            AsyncMock(return_value=(st9.SYSTEM, None)),
        )
        monkeypatch.setattr(recovery.runner, "_bootstrap_config", connection)
        monkeypatch.setattr(recovery.runner.RunState, "call", call)
        monkeypatch.setattr(recovery, "check_network", check)

        def recover():
            """The exit code, the inner problems and the native reads made."""
            path = tmp_path / "results.json"
            path.write_text(json.dumps(document), encoding="utf-8")
            run.commands = []
            hmc.calls.clear()
            code = recovery.main(["--results", str(path)])
            assert not hmc.mutations()
            return code, run.problems, [cmd.split()[4] for cmd in run.commands]

        run.recover = recover
        return run

    return produce


_BOTH_READS = ["scsi", "fc"]


def test_native_clean_run(native_run):
    run = native_run()
    assert {_SCSI_BASELINE, _FC_BASELINE} <= set(run.saved)
    assert run.recover() == (0, [], _BOTH_READS)


def _with_bad_row(rows):
    return [*rows, {**rows[0], "slot_num": "200000"}]


@pytest.mark.parametrize(
    ("title", "change", "reason"),
    [
        (_SCSI_BASELINE, lambda text: {"data": text + _BAD_SCSI}, "slot_num '200000'"),
        (
            _SCSI_BASELINE,
            lambda text: {"data": [*text.splitlines(keepends=True), _BAD_SCSI]},
            "row 3: slot_num '200000'",
        ),
        (_SCSI_BASELINE, lambda text: {"data": ""}, "blank"),
        (_SCSI_BASELINE, lambda text: {"data": [None]}, "blank"),
        (
            _SCSI_BASELINE,
            lambda text: {"data": text + _BAD_SCSI, "status": "FAIL"},
            "a failed read that holds rows",
        ),
        (_SCSI_BASELINE, lambda text: {"status": "SKIP"}, "unusable status 'SKIP'"),
        (_FC_BASELINE, lambda rows: {"data": _with_bad_row(rows)}, "row 2: slot_num"),
        (_FC_BASELINE, lambda rows: {"data": rows * 2}, "contradicts"),
        (_FC_BASELINE, lambda rows: {"data": None}, "blank"),
        (
            _FC_BASELINE,
            lambda rows: {"data": f"hmc: {_FC_REFUSAL}", "status": "FAIL"},
            _FC_REFUSAL,
        ),
    ],
)
def test_native_saved_fault(native_run, title, change, reason):
    run = native_run()
    row = run.saved[title]
    row.update(change(row["data"]))
    code, problems, reads = run.recover()
    assert code == 2
    (problem,) = problems
    number = run.document["results"].index(row) + 1
    assert problem.startswith(f"Inspect saved result {number} {title!r}: ")
    assert reason in problem
    assert reads == _BOTH_READS


@pytest.mark.parametrize("fault", ["slot", "blank", "competing"])
@pytest.mark.parametrize("kind", ["vSCSI", "vFC"])
def test_native_fresh_fault(native_run, kind, fault):
    import test_live_network_arm as st9

    run = native_run()
    if kind == "vSCSI":
        run.hmc.scsi = {
            "slot": run.hmc.scsi + _BAD_SCSI,
            "blank": "\n",
            "competing": run.hmc.scsi + "lp7,7,4,client,2,9\nlp8,8,4,client,2,9\n",
        }[fault]
    else:
        run.fc = {
            "slot": run.fc + st9._fc_line(200000, 7, 4),
            "blank": "",
            "competing": run.fc + st9._fc_line(32, 7, 4) + st9._fc_line(33, 7, 4),
        }[fault]
    code, problems, reads = run.recover()
    assert code == 2
    assert reads == _BOTH_READS
    assert any(
        p.startswith(f"{_INSPECT_NATIVE}fresh {kind} listing: ") for p in problems
    )
    assert not any("saved" in p for p in problems)


@pytest.mark.parametrize(
    ("failed", "fresh", "expected"),
    [
        ([], "unavailable", "Could not read the fresh vFC listing"),
        (["baseline"], "unavailable", "Could not read the fresh vFC listing"),
        (["baseline", "after delete", "final"], "unavailable", "fresh vFC listing"),
        (["baseline", "after delete", "final"], _FC_REFUSAL, _FC_REFUSAL),
    ],
)
def test_native_fresh_unavailable(native_run, failed, fresh, expected):
    """Only a listing ST9 could not read either may stay unread."""
    from hmcpctl.errors import HMCCLIError

    run = native_run()
    for label in failed:
        row = run.saved[f"hmc_list_fc_ports (vFC adapters, {label})"]
        row.update(status="FAIL", result="failed", data="unavailable")
    run.fc = HMCCLIError(fresh)
    code, problems, reads = run.recover()
    assert code == 2
    assert [expected in problem for problem in problems] == [True]
    assert len(run.missing) == ("baseline" in failed)
    assert reads == _BOTH_READS


def test_native_never_listed(native_run):
    """REST is enough for a kind that ST9 could not list, and so did not change."""
    import test_live_network_arm as st9

    from hmcpctl.errors import HMCCLIError

    hmc = st9.FakeHMC()
    hmc._hmc_list_fc_ports = lambda _: ("FAIL", "unavailable")
    run = native_run(hmc)
    assert st9.ADD_TOOL[st9._FC_KIND] not in run.adds
    run.fc = HMCCLIError("unavailable")
    assert run.recover() == (0, [], _BOTH_READS)


def test_native_unread_listing_is_named_beside_another_fault(native_run):
    from hmcpctl.errors import HMCCLIError

    run = native_run()
    for title, row in run.saved.items():
        if title.startswith("hmc_list_fc_ports"):
            row.update(status="FAIL", result="failed", data="unavailable")
    run.fc = HMCCLIError("unavailable")
    run.saved[_SCSI_BASELINE]["data"] += _BAD_SCSI
    code, problems, _ = run.recover()
    assert code == 2 and len(problems) == 2
    assert problems[1] == "Could not read the fresh vFC listing"


def test_native_unavailable_vscsi_holds(native_run):
    """No REST baseline exists for vSCSI when its first native read failed."""
    import test_live_network_arm as st9

    from hmcpctl.errors import HMCCLIError

    hmc = st9.FakeHMC()
    answer = hmc._hmc_run_command
    hmc._hmc_run_command = lambda kwargs: (
        ("FAIL", "unavailable") if "scsi" in kwargs["cmd"] else answer(kwargs)
    )
    run = native_run(hmc)
    assert run.recover()[0] == 0
    hmc.scsi = HMCCLIError("unavailable")
    code, problems, reads = run.recover()
    assert (code, reads) == (2, _BOTH_READS)
    assert problems == ["Could not read the fresh vSCSI listing"]


@pytest.mark.parametrize("title", [_SCSI_BASELINE, _FC_BASELINE])
@pytest.mark.parametrize(
    "damage",
    [
        lambda title: {"tool": title[:-1]},
        lambda title: {"tool": title.replace("baseline", "basel")},
        lambda title: {"tool": title.partition(" ")[0]},
        lambda title: {"tool": title.replace("(", ""), "data": ""},
        lambda title: {"tool": title.replace("(", ""), "data": [{}]},
        lambda title: {"tool": title.replace("adapters", "adapter"), "data": ""},
        lambda title: {"tool": None},
        lambda title: {"tool": None, "subtask": None},
        lambda title: {"subtask": "9"},
        lambda title: {"subtask": 2},
    ],
)
def test_native_malformed_label(native_run, title, damage):
    run = native_run()
    run.saved[title].update(damage(title))
    code, problems, reads = run.recover()
    assert code == 2
    (problem,) = problems
    assert problem.startswith("Inspect saved result ")
    assert problem.endswith("malformed tool label or subtask")
    assert reads == _BOTH_READS


@pytest.mark.parametrize("fresh", [False, True])
def test_native_refusal_is_escaped(native_run, fresh):
    from hmcpctl.errors import HMCCLIError

    run = native_run()
    message = f"\x1b[2J\n{_FC_REFUSAL}"
    if fresh:
        run.fc = HMCCLIError(message)
    else:
        run.saved[_FC_BASELINE].update(status="FAIL", result="failed", data=message)
    code, problems, _ = run.recover()
    assert code == 2
    (problem,) = problems
    assert _FC_REFUSAL in problem and problem.isprintable()


@pytest.mark.parametrize("fresh", [False, True], ids=["saved", "fresh"])
@pytest.mark.parametrize("kind", ["vSCSI", "vFC"])
@pytest.mark.parametrize("slot", ["65534", "65535", "9" * 4301])
def test_native_slot_range(native_run, slot, kind, fresh):
    """65534 is the last slot, and a number too long for int() is still judged."""
    import test_live_network_arm as st9

    run = native_run()
    line = f"vios-A,1,{slot},server,any,any\n"
    if kind == "vSCSI" and fresh:
        run.hmc.scsi += line
    elif kind == "vSCSI":
        row = run.saved[_SCSI_BASELINE]
        row["data"] = [*row["data"].splitlines(keepends=True), line]
    elif fresh:
        run.fc += st9._fc_line(slot, 7, 4)
    else:
        rows = run.saved[_FC_BASELINE]["data"]
        rows.append(rows[0] | {"slot_num": slot, "remote_lpar_id": "7"})
    code, problems, reads = run.recover()
    assert reads == _BOTH_READS
    if slot == "65534":
        assert (code, problems) == (0, [])
    else:
        assert code == 2
        where = f"fresh {kind} listing" if fresh else "Inspect saved result"
        assert any(where in problem for problem in problems)


@pytest.mark.parametrize("serving", [True, False], ids=["label-copy", "fresh-copy"])
def test_native_cut_listing(native_run, serving):
    """The recorder's cut alone never holds a clean run on a large system."""
    import test_live_network_arm as st9

    spare = "".join(f"vios-A,1,{n},server,any,any\n" for n in range(100, 200))
    listing = (st9.SCSI_TOWARD_LPAR if serving else "") + spare
    run = native_run(st9.FakeHMC(scsi=listing))
    title = "hmc_run_command (vSCSI adapters, serving VIOS)"
    assert run.saved[title]["data"] == listing[:2000]
    assert run.recover() == (0, [], _BOTH_READS)

    if serving:
        # A bad tail in the whole copy is not hidden by the cut one.
        label = "hmc_run_command (vSCSI adapters, label owners, after set)"
        run.saved[label]["data"].append(_BAD_SCSI)
        code, problems, _ = run.recover()
        assert code == 2
        assert any(f"{label!r}: row 103" in problem for problem in problems)
        run.saved[label]["data"].pop()
    run.saved[title]["data"] = "X" + listing[:1999]
    code, problems, _ = run.recover()
    assert code == 2
    assert len(problems) == 1 and "no matching whole copy" in problems[0]


@pytest.mark.parametrize("system", ["", "sys(a)"])
def test_native_invalid_scope(native_run, monkeypatch, system):
    """Unusable names stop the native reads, but not the saved check."""
    import test_live_network_arm as st9

    run = native_run()
    monkeypatch.setattr(st9, "SYSTEM", system)
    run.document["config"]["system_name"] = system
    run.saved[_FC_BASELINE]["data"] *= 2
    code, problems, reads = run.recover()
    assert (code, reads) == (2, [])
    assert any(f"{_FC_BASELINE!r}: " in problem for problem in problems)


def test_native_row_alone_needs_a_valid_envelope(native_run):
    run = native_run()
    run.document["results"] = [run.saved[_SCSI_BASELINE]]
    run.document["config"]["lp3_name"] = None
    code, problems, reads = run.recover()
    assert (code, reads) == (2, [])
    assert "no readable config.lp3_name" in " ".join(problems)


def test_recovery_may_list_fc_ports():
    recovery.guard_read_only("hmc_list_fc_ports", {"system_name_or_uuid": _SYSTEM})


# ---------------------------------------------------------------------------
# The storage arm (#1348)
# ---------------------------------------------------------------------------

_RUN_DISK = "hpctl0a1b2c3d"
_GROUP = "datavg"
_VOLUMES = f"{_GROUP}:\nLV NAME  TYPE  LPs  PPs  PVs  LV STATE  MOUNT POINT\nop-disk  jfs2  4  4  1  open/syncd  N/A\n"


def _storage_document(**artifacts) -> dict:
    document = _lpar_document([0, 3, 40], **artifacts)
    document["run"]["group"] = "storage"
    document["config"]["vdisk_volume_group_name"] = _GROUP
    return document


def _storage_caller(
    volumes: str,
    mappings: list,
    seen: list | None = None,
    adapters: str = f"5,{_TEST_LPAR},3\n",
):
    """Answer the volume listing and the adapter listing by their commands."""

    async def call(tool: str, **arguments):
        recovery.guard_read_only(tool, arguments)
        if seen is not None:
            seen.append((tool, arguments))
        if tool == "hmc_run_command":
            if "lsvg -lv" in arguments["cmd"]:
                return "PASS", volumes
            return "PASS", adapters
        if tool == "hmc_list_storage_mappings":
            return "PASS", mappings
        return "FAIL", None

    return call


_STORAGE_MAPPINGS = [
    {"id": "vhost0/vtscsi0", "backing_name": "op-disk", "backing_kind": "VirtualDisk"}
]


_VTD = "vhost0/vtopt1"
_MATCH = {"id": _VTD, "backing_kind": "VirtualDisk", "backing_name": _RUN_DISK}
_EMPTY = dict(_EMPTY_TARGET, id=_VTD)
_OTHER = dict(_MATCH, backing_name="hpctl01234567")
_HEADER = _VOLUMES.split("op-disk")[0]
_RUN_LV = _VOLUMES.replace("op-disk", _RUN_DISK)
_DAMAGED_LV = _RUN_LV.replace(_RUN_DISK, "malformed row:\n" + _RUN_DISK)


def _disk_cli(
    tmp_path, monkeypatch, arm, reads, *, listing=_HEADER, extra=False, clients=None
):
    document = _storage_document() if arm == 40 else _lpar_document([0, 78])
    if arm == 78:
        document["run"]["group"] = "vdisk-resize"
        document["config"]["vdisk_volume_group_name"] = _GROUP
    vios = {"vios_name_or_uuid": _VIOS, "system_name_or_uuid": _TEST_SYSTEM}
    lpar = {"lpar_name_or_uuid": _TEST_LPAR, "system_name_or_uuid": _TEST_SYSTEM}
    tool = "hmc_list_storage_mappings"
    script = []
    if len(reads) == 3:
        document["run"].pop("group")
        document["run"]["subtasks"].append(71)
        document["results"] = [
            _row(71, "vtd", data={"vtd": x}) for x in ("vtopt1", "vtopt2")
        ]
        document["results"].append(_row(71, "hmc_power_on_lpar"))
        media = [_BLANK, "hmcpctl_live_abcdef01"]
        document["artifacts"]["vmedia_change_names"] = media
        mounted = clients != []
        rows = [
            dict(
                _optical(m),
                AssociatedLogicalPartition={"href": href},
                TargetDevice={
                    "VirtualOpticalTargetDevice": {
                        "TargetName": {"text": target, "@attrs": {"ksv": "V1_0"}}
                    }
                },
            )
            for target, m, href in zip(
                ("vtopt1", "target-R2"),
                media,
                clients or [f"https://hmc/LogicalPartition/{MIXED}"] * 2,
                strict=True,
            )
        ]
        script.extend(
            [
                ("hmc_get_lpar_state", lpar, "running" if mounted else "not activated"),
                ("hmc_list_optical_mappings", lpar | vios, rows if mounted else []),
                ("hmc_list_optical_media", dict(vios, vg_uuid=_VG), []),
            ]
        )
    adapters = f"5,{_TEST_LPAR},3\n" + (f"6,{_TEST_LPAR},4\n" if extra else "")
    command = storage_lifecycle.volume_listing(_TEST_SYSTEM, _VIOS_ID, _GROUP)
    script.extend(
        [
            (tool, vios, reads[0]),
            ("hmc_run_command", {"cmd": command}, listing),
            ("hmc_run_command", {"cmd": _LISTING}, adapters),
            *((tool, lpar | vios, r) for r in reads[1:]),
        ]
    )
    seen = []

    @asynccontextmanager
    async def served():
        yield object()

    async def state_call(self, client, tool, **args):
        seen.append((tool, args))
        reply = script[len(seen) - 1][2]
        return ("FAIL", None) if reply is None else ("PASS", reply)

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery.runner, "served_client", served)
    monkeypatch.setattr(recovery.runner.RunState, "call", state_call)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    rc = recovery.main(["--results", str(path)])
    assert seen == [(tool, args) for tool, args, _ in script]
    return rc


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize(
    "wide,part,rc",
    [
        ([], [_EMPTY], 0),
        ([_MATCH], [_EMPTY], 1),
        ([], [_MATCH], 1),
        ([_MATCH], [_MATCH], 1),
        ([_MATCH], [dict(_MATCH, id="vhost0/vtopt2")], 1),
        ([], [dict(_MATCH, backing_name="x\0y")], 2),
        ([_MATCH], [_OTHER], 1),
        ([_MATCH], [{"id": _VTD, "backing_name": _RUN_DISK}], 2),
        ([dict(_MATCH, id=None)], [_EMPTY], 2),
        ([dict(_MATCH, id="vhost0/unsafe command")], [_EMPTY], 2),
        (None, [_MATCH], 2),
        ([_MATCH], None, 2),
        ([_MATCH], [_MATCH, {}], 2),
        ([{}], [_EMPTY], 2),
        ([None], [_EMPTY], 2),
        ([dict(_EMPTY, id="/vtopt1")], [_EMPTY], 2),
        ([], [dict(_EMPTY, backing_kind="VirtualDisk")], 2),
        ([], [dict(_MATCH, backing_name="  ")], 2),
        ([], [dict(_EMPTY, backing_name="foreign")], 2),
        ([], [dict(_MATCH, backing_kind="Unknown")], 2),
        ([], [dict(_MATCH, backing_name={})], 2),
        ([], [{"id": _VTD, "backing_kind": None}], 2),
    ],
)
def test_disk_cli_mapping(tmp_path, monkeypatch, capsys, arm, wide, part, rc):
    assert _disk_cli(tmp_path, monkeypatch, arm, [wide, part]) == rc
    out = capsys.readouterr().out
    for row in (wide or []) + (part or []):
        if row and row.get("backing_name") in (_RUN_DISK, _OTHER["backing_name"]):
            key = (
                row["id"] if row["id"] in (_VTD, "vhost0/vtopt2") else "unknown target"
            )
            assert out.count(f"{row['backing_name']} observed as {key}") == 1
            assert "Inspect" in out and "unsafe command" not in out
    assert "ST42" not in out
    assert ("CLEAN" in out) == (rc == 0)
    assert ("NOT READ" in out) == (rc == 2)
    assert "detach-mapping" not in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize(
    "listing,rc",
    [
        (_HEADER, 0),
        (_VOLUMES.replace("N/A", "/var"), 0),
        (_RUN_LV.replace("open/syncd", "closed/syncd"), 1),
        (_RUN_LV, 1),
        (_HEADER.replace(_GROUP, "other"), 2),
        (_HEADER.replace("LPs", ""), 2),
        (_VOLUMES + "short", 2),
        (_RUN_LV + "bad", 2),
        (_DAMAGED_LV, 2),
        (_VOLUMES * 2, 2),
        (_VOLUMES + "other:\n" + _RUN_LV, 2),
        (_VOLUMES.replace("4  4", "x  4"), 2),
        (_VOLUMES.replace("open/syncd", "unknown"), 2),
        (_VOLUMES + _VOLUMES.splitlines()[-1], 2),
        (_VOLUMES.rstrip() + " " + _RUN_DISK, 2),
    ],
)
def test_disk_cli_lv(tmp_path, monkeypatch, capsys, arm, listing, rc):
    assert _disk_cli(tmp_path, monkeypatch, arm, [[], [_EMPTY]], listing=listing) == rc
    out = capsys.readouterr().out
    assert (_RUN_DISK in out) == listing.startswith(
        (_RUN_LV, _DAMAGED_LV, _RUN_LV.replace("open/syncd", "closed/syncd"))
    )
    assert "delete-disk" not in out
    if _RUN_DISK in out:
        assert "Inspect" in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize(
    "wide,last,rc",
    [
        ([dict(_MATCH, id="vhost1/vtopt1")], [_EMPTY], 1),
        ([], [_MATCH], 1),
        ([_MATCH], [{}, _EMPTY], 2),
        ([_MATCH], [_MATCH, _EMPTY], 1),
        ([], [_EMPTY], 1),
    ],
)
def test_disk_cli_overlap(tmp_path, monkeypatch, capsys, arm, wide, last, rc):
    control = dict(_EMPTY, id="vhost0/vtopt2")
    reads = [wide, [_EMPTY], [*last, control]]
    assert _disk_cli(tmp_path, monkeypatch, arm, reads, extra=True) == rc
    out = capsys.readouterr().out
    assert "rmvdev -vtd vtopt2" in out and "unmapped server adapter" in out
    disputed = bool(wide) or _MATCH in last
    assert (_RUN_DISK in out) == disputed
    assert ("rmvdev -vtd vtopt1" in out) != disputed
    assert (f"--name {_BLANK}" in out) != disputed
    assert "--name hmcpctl_live_abcdef01" in out and out.index("power-off") < out.index(
        "unmount"
    )


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize("disk_first", [True, False])
@pytest.mark.parametrize("target,rc", [("vhost0/vtopt3", 1), (None, 2)])
def test_disk_cli_moved_medium(
    tmp_path, monkeypatch, capsys, arm, disk_first, target, rc
):
    medium = "hmcpctl_live_abcdef01"
    disk = dict(_MATCH, id="vhost0/vtopt3")
    moved = {
        "id": target,
        "backing_kind": "VirtualOpticalMedia",
        "backing_name": medium,
    }
    reads = [[disk], [moved], [moved]] if disk_first else [[moved], [moved], [disk]]
    assert _disk_cli(tmp_path, monkeypatch, arm, reads) == rc
    out = capsys.readouterr().out
    assert medium in out and f"--name {medium}" not in out
    assert f"--name {_BLANK}" in out
    assert _RUN_DISK in out and "Inspect" in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize("disk_first", [True, False])
@pytest.mark.parametrize("backing", [{"backing_name": None}, {"backing_name": {}}, {}])
def test_disk_cli_unidentified_medium(
    tmp_path, monkeypatch, capsys, arm, disk_first, backing
):
    disk = dict(_MATCH, id="vhost0/vtopt3")
    moved = {"id": disk["id"], "backing_kind": "VirtualOpticalMedia", **backing}
    control = dict(
        _MATCH, backing_kind="VirtualOpticalMedia", backing_name=_BLANK, lpar_uuid=MIXED
    )
    ambiguous = [moved, control]
    reads = (
        [[disk], ambiguous, [_EMPTY]] if disk_first else [ambiguous, [disk], [_EMPTY]]
    )
    assert _disk_cli(tmp_path, monkeypatch, arm, reads, extra=True) == 2
    out = capsys.readouterr().out
    assert _RUN_DISK in out and "Inspect" in out and "NOT READ" in out
    assert "--name hmcpctl_live_abcdef01" not in out
    assert f"--name {_BLANK}" in out and "unmapped server adapter" in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize("disk_first", [True, False])
@pytest.mark.parametrize("target", ["vhost0/vtopt3", None])
@pytest.mark.parametrize(
    "name,status,unmount",
    [
        ("hmcpctl_live_abcdef01", 1, False),
        ("operator.iso", 1, True),
        (None, 2, False),
        ({}, 2, False),
        ("", 2, False),
        (" padded ", 2, False),
        ("x\0y", 2, False),
    ],
)
def test_disk_cli_optical_name_and_device(
    tmp_path, monkeypatch, capsys, arm, *, disk_first, target, name, status, unmount
):
    disk = dict(_MATCH, id="vhost0/vtopt3")
    medium = "hmcpctl_live_abcdef01"
    control = dict(
        _MATCH, backing_kind="VirtualOpticalMedia", backing_name=_BLANK, lpar_uuid=MIXED
    )
    separate = dict(control, id="vhost0/target-R2", backing_name=medium)
    optical = dict(control, id=target, backing_name=name)
    reads = [[disk, control], [separate, control], [optical, control]]
    if not disk_first:
        reads.reverse()
    assert _disk_cli(tmp_path, monkeypatch, arm, reads, extra=True) == (
        2 if target is None else status
    )
    out = capsys.readouterr().out
    assert _RUN_DISK in out and "Inspect" in out and medium in out
    assert (f"--name {medium}" in out) == unmount
    assert f"--name {_BLANK}" in out and "unmapped server adapter" in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize("disk_first", [True, False])
@pytest.mark.parametrize("observation", ["alongside", "moved", "unnamed"])
@pytest.mark.parametrize(
    "client,relation",
    [
        ({"lpar_uuid": MIXED}, "same"),
        ({"lpar_uuid": MIXED.upper()}, "same"),
        ({"lpar_uuid": VALID_UUIDS[-1]}, "foreign"),
        ({"lpar_uuid": None}, "unknown"),
        ({"lpar_uuid": INVALID_UUIDS[2]}, "unknown"),
        ({"lpar_uuid": {}}, "unknown"),
        ({}, "unknown"),
    ],
)
def test_disk_cli_optical_client(
    tmp_path, monkeypatch, capsys, arm, *, disk_first, observation, client, relation
):
    medium = "hmcpctl_live_abcdef01"
    disk = dict(
        _MATCH, id="vhost0/vtopt3", lpar_uuid=VALID_UUIDS[-1] if disk_first else MIXED
    )
    control = dict(
        _MATCH, backing_kind="VirtualOpticalMedia", backing_name=_BLANK, lpar_uuid=MIXED
    )
    unknown = dict(control, id=disk["id"], backing_name=None)
    candidate = {
        "id": disk["id"],
        "backing_kind": "VirtualOpticalMedia",
        "backing_name": medium,
        **client,
    }
    if observation == "alongside":
        rows = [unknown, dict(candidate, id="vhost0/vtopt4"), control]
        unmount = relation == "same"
    else:
        if observation == "unnamed":
            candidate["backing_name"] = None
        rows = [candidate, control]
        unmount = relation == "foreign"
    reads = [[disk], [control], rows] if disk_first else [rows, [disk], [_EMPTY]]
    rc = _disk_cli(tmp_path, monkeypatch, arm, reads, extra=True)
    assert rc == (1 if observation == "moved" else 2)
    out = capsys.readouterr().out
    assert (f"--name {medium}" in out) == unmount
    assert f"--name {_BLANK}" in out and "unmapped server adapter" in out
    assert f"{_RUN_DISK} observed as {disk['id']}" in out and "Inspect" in out


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize("disk_first", [True, False])
def test_disk_cli_changed_client_selector(
    tmp_path, monkeypatch, capsys, arm, disk_first
):
    medium = "hmcpctl_live_abcdef01"
    disk = dict(_MATCH, id="vhost0/vtopt3", lpar_uuid=MIXED)
    other = dict(
        disk,
        backing_kind="VirtualOpticalMedia",
        backing_name=medium,
        lpar_uuid=VALID_UUIDS[-1],
    )
    reads = [[disk], [disk], [other]] if disk_first else [[other], [disk], [other]]
    clients = [f"https://hmc/LogicalPartition/{uid}" for uid in (MIXED, MIXED.upper())]
    assert _disk_cli(tmp_path, monkeypatch, arm, reads, clients=clients) == 1
    out = capsys.readouterr().out
    for name in (medium, _BLANK):
        assert (
            f"hmcpctl storage unmount-optical-media {_VIOS} --lpar {MIXED} "
            f"--name {name} --system {_TEST_SYSTEM}"
        ) in out
    assert f"--lpar {_TEST_LPAR} --name" not in out
    assert f"--lpar {VALID_UUIDS[-1]} --name" not in out
    assert out.count(f"{_RUN_DISK} observed as {disk['id']}") == 1


@pytest.mark.parametrize("arm", [40, 78])
@pytest.mark.parametrize(
    "href",
    [
        None,
        "https://hmc/LogicalPartition/",
        f"https://hmc/LogicalPartition/{INVALID_UUIDS[2]}",
        f"https://hmc/LogicalPartition/{VALID_UUIDS[-1]}",
        f"https://hmc/VirtualIOServer/{MIXED}",
        f"https://hmc/LogicalPartition/{MIXED}\n",
        "https://[bad/LogicalPartition/",
    ],
)
def test_disk_cli_uncertain_selector(tmp_path, monkeypatch, capsys, arm, href):
    clients = [f"https://hmc/LogicalPartition/{MIXED}", href]
    if href is None:
        clients.reverse()
    assert (
        _disk_cli(
            tmp_path, monkeypatch, arm, [[_MATCH], [_EMPTY], [_EMPTY]], clients=clients
        )
        == 2
    )
    out = capsys.readouterr().out
    assert "unmount-optical-media" not in out and "rmvdev -vtd vtopt1" not in out
    assert (
        "NOT READ" in out and _RUN_DISK in out and "Inspect the optical mappings" in out
    )


@pytest.mark.parametrize("arm", [40, 78])
def test_disk_cli_no_optical_rows(tmp_path, monkeypatch, capsys, arm):
    reads = [_STORAGE_MAPPINGS] * 3
    assert _disk_cli(tmp_path, monkeypatch, arm, reads, clients=[]) == 0
    assert "CLEAN" in capsys.readouterr().out


def test_a_vdisk_resize_document_reads_the_run_disk_witness():
    document = _lpar_document([0, 78])
    document["run"]["group"] = "vdisk-resize"
    document["config"]["vdisk_volume_group_name"] = _GROUP

    inputs = _inputs(document)

    assert inputs.storage_ran and inputs.volume_group == _GROUP


def test_a_clean_vdisk_resize_run_is_witnessed_and_exits_zero(
    tmp_path, monkeypatch, capsys
):
    document = _lpar_document([0, 78])
    document["run"]["group"] = "vdisk-resize"
    document["config"]["vdisk_volume_group_name"] = _GROUP

    assert _main(tmp_path, monkeypatch, document) == (0, True)
    output = capsys.readouterr().out
    assert "NOT WITNESSED" not in output and "CLEAN" in output


def test_a_storage_document_applies_only_its_classes():
    inputs = _inputs(_storage_document())

    assert inputs.storage_ran and inputs.volume_group == _GROUP
    assert not (inputs.vmedia_ran or inputs.provisioned or inputs.powered_on)


@pytest.mark.asyncio
async def test_a_clean_storage_run_reads_volumes_mappings_and_adapters():
    seen: list = []
    call = _storage_caller(_VOLUMES, _STORAGE_MAPPINGS, seen)

    assert (
        await storage_recovery.check_test_partition(call, _inputs(_storage_document()))
        == []
    )
    assert (
        "hmc_run_command",
        {"cmd": storage_lifecycle.volume_listing(_TEST_SYSTEM, _VIOS_ID, _GROUP)},
    ) in seen


@pytest.mark.asyncio
async def test_a_run_disk_and_its_mapping_left_are_reported_by_prefix():
    """Found by name shape, so a run killed before its document was written is too."""
    call = _storage_caller(
        _VOLUMES + f"{_RUN_DISK}  jfs2  2  2  1  open/syncd  N/A\n",
        [*_STORAGE_MAPPINGS, dict(_MATCH, id="vhost1/vtscsi1")],
        adapters=f"5,{_TEST_LPAR},3\n6,{_TEST_LPAR},4\n",
    )

    findings = await storage_recovery.check_test_partition(
        call, _inputs(_storage_document())
    )

    assert [finding.what for finding in findings] == [
        "run disk mapping left",
        "run disk left",
    ]
    assert all(
        "Inspect" in item.remedy and _RUN_DISK in item.detail for item in findings
    )


@pytest.mark.asyncio
async def test_an_operator_volume_is_never_the_runs():
    call = _storage_caller(
        _VOLUMES + "hpctl-operator  jfs2  2  2  1  open/syncd  N/A\n", _STORAGE_MAPPINGS
    )

    assert (
        await storage_recovery.check_test_partition(call, _inputs(_storage_document()))
        == []
    )


@pytest.mark.asyncio
async def test_an_unparsable_volume_listing_is_unreadable():
    call = _storage_caller("Cluster does not exist.", _STORAGE_MAPPINGS)

    with pytest.raises(recovery.StateUnreadable, match="volumes in datavg"):
        await storage_recovery.check_test_partition(call, _inputs(_storage_document()))


@pytest.mark.asyncio
async def test_a_group_name_the_guard_cannot_carry_is_unreadable_not_refused():
    document = _storage_document()
    document["config"]["vdisk_volume_group_name"] = "data vg"

    with pytest.raises(recovery.StateUnreadable, match="cannot carry"):
        await storage_recovery.check_test_partition(
            _storage_caller(_VOLUMES, _STORAGE_MAPPINGS), _inputs(document)
        )


@pytest.mark.parametrize("group", ["datavg", "example-lt-609-vg", "vg.2"])
def test_the_guard_admits_exactly_the_volume_listing(group):
    """Every name `_run_disk_left` accepts, the runner's hyphenated default included."""
    recovery.guard_read_only(
        "hmc_run_command",
        {"cmd": storage_lifecycle.volume_listing("sys-A", 3, group)},
    )


@pytest.mark.parametrize(
    "command",
    [
        "viosvrcmd -m sys-A --id 3 -c 'rmlv -f hpctl0a1b2c3d'",
        "viosvrcmd -m sys-A --id 3 -c 'lsvg -lv datavg; rmlv x'",
        "viosvrcmd -m sys-A -p vios-A -c 'lsvg -lv datavg'",
        "viosvrcmd -m sys-A --id 3 -c 'lsvg -lv datavg' ; rmsyscfg",
        "viosvrcmd -m 'sys A' --id 3 -c 'lsvg -lv datavg'",
    ],
)
def test_the_guard_refuses_any_other_vios_command(command):
    with pytest.raises(recovery.MutatingCallRefused):
        recovery.guard_read_only("hmc_run_command", {"cmd": command})


def test_a_clean_storage_run_exits_zero(tmp_path, monkeypatch, capsys):
    assert _main(tmp_path, monkeypatch, _storage_document()) == (0, True)
    assert "CLEAN" in capsys.readouterr().out


@pytest.mark.parametrize("subtasks,pending", [([42], None), ([0, 3], "hpvg1234abcd")])
def test_st42_or_pending_group_applies_to_recovery(subtasks, pending):
    document = _lpar_document(subtasks, storage_volume_group_name=pending)
    inputs = storage_recovery.lpar_inputs_from_document(document, subtasks)
    assert inputs is not None and inputs.applies and inputs.scratch_vg_ran
    assert inputs.scratch_vg_pending == pending


@pytest.mark.parametrize(
    "pending,names,expected",
    [
        (None, [], None),
        (None, [{"name": "rootvg"}, {"name": "hpvg1234abcd"}], "run volume group left"),
        ("hpvg1234abcd", [], "scratch group restoration unconfirmed"),
    ],
)
@pytest.mark.asyncio
async def test_scratch_recovery_is_read_only_and_keeps_uncertainty(
    pending, names, expected
):
    document = _lpar_document([42], storage_volume_group_name=pending)
    inputs = storage_recovery.lpar_inputs_from_document(document, [42])
    seen = []
    finding = await storage_recovery._run_volume_group_left(
        _caller({"hmc_list_volume_groups": names}, seen), inputs
    )
    assert (finding.what if finding else None) == expected
    assert seen == ["hmc_list_volume_groups"]


@pytest.mark.parametrize("pending,data", [("rootvg", []), (None, [{}]), (None, None)])
@pytest.mark.asyncio
async def test_scratch_recovery_refuses_invalid_or_unreadable_state(pending, data):
    document = _lpar_document([42], storage_volume_group_name=pending)
    inputs = storage_recovery.lpar_inputs_from_document(document, [42])
    with pytest.raises(recovery.StateUnreadable):
        await storage_recovery._run_volume_group_left(
            _caller({"hmc_list_volume_groups": data}), inputs
        )


@pytest.mark.asyncio
async def test_selected_checks_continue_after_unreadable_and_keep_users_distinct(
    monkeypatch,
):
    seen = []
    inputs = object()
    first = recovery.Finding("first", "detail", "remedy")
    partial = recovery.Finding("partial", "detail", "remedy")
    last = recovery.Finding("last", "detail", "remedy")

    async def users(call):
        seen.append("users")
        raise recovery.StateUnreadable("users unreadable", [first])

    async def successful(call, value):
        assert value is inputs
        seen.append("first")
        return [first]

    async def unreadable(call, value):
        assert value is inputs
        seen.append("partial")
        raise recovery.StateUnreadable("arm unreadable", [partial])

    async def sibling(call, value):
        assert value is inputs
        seen.append("last")
        return [last]

    monkeypatch.setattr(recovery, "check_users", users)
    with pytest.raises(recovery.StateUnreadable) as error:
        await recovery.check_run(
            None,
            ((successful, inputs), (unreadable, inputs), (sibling, inputs)),
            users=True,
        )
    assert seen == ["users", "first", "partial", "last"]
    assert str(error.value) == "users unreadable; arm unreadable"
    assert error.value.findings == [first, partial, last]


@pytest.mark.parametrize(
    "selected,users",
    [((), False), ((), True), ((1, 4), False), (tuple(range(7)), True)],
)
def test_main_selects_ordered_inputs_once_and_bootstraps_only_when_needed(
    tmp_path, monkeypatch, selected, users
):
    decoders = (
        "inputs_from_document",
        "lpar_inputs_from_document",
        "vios_backup_inputs_from_document",
        "network_inputs_from_document",
        "lpar_config_inputs_from_document",
        "lpar_power_inputs_from_document",
        "round2_inputs_from_document",
    )
    checkers = (
        pcie_recovery.check,
        storage_recovery.check_test_partition,
        recovery.check_vios_backup,
        recovery.check_network,
        partition_recovery.check_lpar_config,
        partition_recovery.check_lpar_power,
        baseline_recovery.check_round2,
    )
    # False-valued decoded objects must survive selection unchanged.
    values = [[] for _ in checkers]
    decoded = []
    for index, decoder in enumerate(decoders):

        def decode(*args, index=index, **_):
            decoded.append(index)
            return values[index] if index in selected else None

        monkeypatch.setattr(recovery, decoder, decode)
    monkeypatch.setattr(recovery, "users_witnessed", lambda *args: users)
    bootstrapped = []
    monkeypatch.setattr(
        recovery.runner, "_bootstrap_config", lambda: bootstrapped.append(True) or True
    )
    forwarded = []

    async def run(checks, *, users=False):
        assert len(decoded) == 7
        assert isinstance(checks, tuple)
        assert [checker for checker, _ in checks] == [checkers[i] for i in selected]
        assert all(
            value is values[i] for (_, value), i in zip(checks, selected, strict=True)
        )
        forwarded.append(users)
        return []

    monkeypatch.setattr(recovery, "_run_checks", run)
    path = tmp_path / "results.json"
    run = {"subtasks": [], "partial": False}
    path.write_text(json.dumps({"run": run, "results": []}))
    assert recovery.main(["--results", str(path)]) == 0
    assert len(decoded) == 7
    assert bootstrapped == ([True] if users or selected else [])
    assert forwarded == ([users] if users or selected else [])


@pytest.mark.asyncio
async def test_selected_checker_uses_actual_read_only_wrapper(monkeypatch):
    served = object()
    calls = []

    @asynccontextmanager
    async def served_client():
        yield served

    async def state_call(self, client, tool, **arguments):
        assert client is served
        calls.append((tool, arguments))
        return "PASS", {}

    value = object()

    async def checker(call, inputs):
        assert inputs is value
        await call("hmc_get_console_info")
        await call("hmc_power_on_lpar")
        return []

    monkeypatch.setattr(recovery.runner, "served_client", served_client)
    monkeypatch.setattr(recovery.runner.RunState, "call", state_call)
    with pytest.raises(recovery.MutatingCallRefused):
        await recovery._run_checks(((checker, value),))
    assert calls == [("hmc_get_console_info", {})]


def test_system_profiles_recovery(tmp_path, monkeypatch, capsys):
    from unittest.mock import AsyncMock

    from live_test.arms import system_profiles

    path = tmp_path / "results.json"
    path.write_text(
        json.dumps(
            {"run": {"group": "system-profiles", "subtasks": [44], "partial": True}}
        )
    )
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    check = AsyncMock(side_effect=ValueError("partial native run"))
    monkeypatch.setattr(system_profiles, "recover_document", check)
    assert recovery.main(["--results", str(path)]) == 2
    assert "CLEAN" not in capsys.readouterr().out
    check.assert_awaited_once()


def _creation_memory_document(phase="complete"):
    from live_test import artifacts as live_artifacts
    from live_test import config as settings

    from hmcpctl.config import HMCConfig

    system = "00000000-0000-0000-0000-000000000001"
    journal = {
        "invocation_id": "a" * 32,
        "candidate_commit": "b" * 40,
        "system_uuid": system,
        "hmc_identity": hmc_identity(HMCConfig.from_mapping({})),
        "phase": phase,
        "lpar_name": "hmcpctl-live-lpar-deadbeef",
        "lpar_token": "lparcfg-deadbeef",
        "lpar_uuid": None,
        "vios_name": "hmcpctl-live-c06-vios-cafefeed",
        "vios_uuid": None,
        "preabsence": {"lpar": True, "vios": True},
        "create_returned": {"lpar": False, "vios": False},
        "fresh_vios_delete_authorized": True,
        "requested": {
            "lpar": {
                "min_num_huge_pages": 0,
                "desired_num_huge_pages": 0,
                "max_num_huge_pages": 0,
                "hpt_ratio": "1:128",
                "ppt_ratio": "1:256",
                "kvm_reserved_mem_percent": "0",
            },
            "vios": {"hpt_ratio": "1:128", "ppt_ratio": "1:256"},
        },
        "baseline": {
            "pools": {
                "partitions": [],
                "available_processing_units": "10.0",
                "available_memory_mib": "8192",
            },
            "vios": [],
        },
        "outcome": {"lpar": "not-attempted", "vios": "not-attempted"},
        "deletion": {"lpar": "confirmed-absent", "vios": "confirmed-absent"},
    }
    artifacts = dataclasses.asdict(
        live_artifacts.LiveTestArtifacts(creation_memory_layout=journal)
    )
    return {
        "run": {
            "group": "creation-memory-layout",
            "subtasks": [58],
            "tested_commit": "b" * 40,
        },
        "hmc": journal["hmc_identity"],
        "config": json.loads(json.dumps(dataclasses.asdict(settings.LiveTestConfig()))),
        "artifacts": artifacts,
        "results": [],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase",
    [
        "preflight",
        "lpar-create-pending",
        "lpar-create-returned",
        "lpar-delete-pending",
        "lpar-deleted",
        "vios-create-pending",
        "vios-create-returned",
        "vios-delete-pending",
        "vios-deleted",
        "complete",
        "stopped-uncertain",
    ],
)
@pytest.mark.parametrize(
    "fault", ["", "orphan", "foreign", "system", "unreadable", "baseline"]
)
async def test_creation_memory_recovery_all_phases_are_read_only(
    monkeypatch, phase, fault
):
    document = _creation_memory_document(phase)
    inputs = recovery.creation_memory_layout_inputs_from_document(document, [58])
    from hmcpctl.config import HMCConfig

    monkeypatch.setattr(
        memory_recovery, "HMCConfig", lambda: HMCConfig.from_mapping({})
    )
    seen = []

    async def call(tool, **arguments):
        recovery.guard_read_only(tool, arguments)
        seen.append(tool)
        if fault == "unreadable":
            return "FAIL", None
        if tool == "hmc_get_system":
            return "PASS", {
                "UUID": "00000000-0000-0000-0000-000000000009"
                if fault == "system"
                else inputs.journal["system_uuid"],
                "Resource": {"SystemName": "canonical-system"},
            }
        if tool == "hmc_list_vios":
            return "PASS", [] if fault != "orphan" else [
                {
                    "UUID": "00000000-0000-0000-0000-000000000003",
                    "Resource": {"PartitionName": "hmcpctl-live-c06-vios-cafefeed"},
                }
            ]
        command = arguments["cmd"]
        if command.endswith("-F name"):
            return "PASS", "foreign" if fault == "baseline" else ""
        return "PASS", "10.0" if command.endswith(
            "curr_avail_sys_proc_units"
        ) else "8192,256"

    if fault == "foreign":
        inputs.journal["hmc_identity"]["host"] = "foreign.test"
    if fault in {"foreign", "system", "unreadable"}:
        with pytest.raises(recovery.StateUnreadable):
            await recovery.check_creation_memory_layout(call, inputs)
    else:
        findings = await recovery.check_creation_memory_layout(call, inputs)
        assert bool(findings) == (
            phase != "complete" or fault in {"orphan", "baseline"}
        )
    assert set(seen) <= {"hmc_get_system", "hmc_run_command", "hmc_list_vios"}


@pytest.mark.asyncio
@pytest.mark.parametrize("uppercase", [False, True])
async def test_creation_memory_recovery_compares_canonical_observed_uuid(
    monkeypatch, uppercase
):
    from hmcpctl.config import HMCConfig

    document = _creation_memory_document()
    journal = document["artifacts"]["creation_memory_layout"]
    system = "aaaaaaaa-0000-0000-0000-000000000001"
    vios = "bbbbbbbb-0000-0000-0000-000000000002"
    journal["system_uuid"] = system
    journal["baseline"]["vios"] = [{"uuid": vios, "name": "existing"}]
    inputs = recovery.creation_memory_layout_inputs_from_document(document, [58])
    monkeypatch.setattr(
        memory_recovery, "HMCConfig", lambda: HMCConfig.from_mapping({})
    )

    async def call(tool, **arguments):
        recovery.guard_read_only(tool, arguments)
        if tool == "hmc_get_system":
            return "PASS", {
                "UUID": system.upper() if uppercase else system,
                "Resource": {"SystemName": "canonical-system"},
            }
        if tool == "hmc_list_vios":
            return "PASS", [
                {
                    "UUID": vios.upper() if uppercase else vios,
                    "Resource": {"PartitionName": "existing"},
                }
            ]
        command = arguments["cmd"]
        if command.endswith("-F name"):
            return "PASS", ""
        return "PASS", "10.0" if command.endswith(
            "curr_avail_sys_proc_units"
        ) else "8192,256"

    assert await recovery.check_creation_memory_layout(call, inputs) == []


@pytest.mark.parametrize("field", ["system_uuid", "lpar_uuid", "vios_uuid", "baseline"])
def test_creation_memory_saved_uuid_case_is_still_strict(field):
    from live_test import artifacts as live_artifacts

    artifacts = _creation_memory_document()["artifacts"]
    identity = "AAAAAAAA-0000-0000-0000-000000000001"
    journal = artifacts["creation_memory_layout"]
    if field == "baseline":
        journal["baseline"]["vios"] = [{"uuid": identity, "name": "existing"}]
    else:
        journal[field] = identity
    with pytest.raises(ValueError, match="canonical UUID|VIOS baseline"):
        live_artifacts.decode_artifacts(artifacts)


def test_creation_memory_journal_unknown_keys_types_and_saved_grant_refuse():
    from copy import deepcopy

    from live_test import artifacts as live_artifacts

    original = _creation_memory_document()["artifacts"]
    for key, value in [
        ("unknown", 1),
        ("phase", "invented"),
        ("lpar_uuid", "invalid"),
        ("fresh_vios_delete_authorized", "true"),
        ("preabsence", {"lpar": True}),
        ("baseline", {}),
        ("requested", {}),
        ("hmc_identity", {}),
    ]:
        artifacts = deepcopy(original)
        artifacts["creation_memory_layout"][key] = value
        with pytest.raises((ValueError, TypeError)):
            live_artifacts.decode_artifacts(artifacts)
    assert (
        live_artifacts.decode_artifacts(original).creation_memory_layout[
            "fresh_vios_delete_authorized"
        ]
        is True
    )


@pytest.mark.asyncio
async def test_legacy_non_st58_round2_restore_recovery_keeps_valid_inputs(
    tmp_path, monkeypatch
):
    from live_test import artifacts as live_artifacts
    from live_test import baseline
    from live_test import config as settings

    from hmcpctl.config import HMCConfig

    config = settings.LiveTestConfig()
    hmc = HMCConfig.from_mapping({"host": "hmc.test"})
    tables = {name: [] for name in baseline.TABLES}
    tables.update(
        system=[
            {
                "name": config.system_name,
                "type_model": "9009-42A",
                "serial_num": "REDACTED",
            }
        ],
        partitions=[
            {
                "lpar_id": "1",
                "name": "vios",
                "lpar_env": "vioserver",
                "state": "Not Activated",
            }
        ],
        vios=[
            {"id": "1", "name": "vios", "uuid": "00000000-0000-0000-0000-000000000003"}
        ],
    )
    snapshot = {
        "version": 1,
        "scope": {"host": "hmc.test", "system": config.system_name, "vios_ids": [1]},
        "tables": tables,
    }
    artifacts = live_artifacts.LiveTestArtifacts(
        vios_partition_id=1,
        lp3_baseline={
            "round2_snapshot": snapshot,
            "description": "baseline",
            "proc_compat": {"profile": "default_profile", "profile_mode": "default"},
        },
    )
    document = {
        "run": {"group": "round2"},
        "config": json.loads(json.dumps(dataclasses.asdict(config))),
        "hmc": hmc_identity(hmc),
        "artifacts": dataclasses.asdict(artifacts),
        "results": [],
    }
    for key in (
        "creation_memory_layout_hpt_ratio",
        "creation_memory_layout_ppt_ratio",
        "creation_memory_layout_fresh_vios_delete_authorized",
    ):
        del document["config"][key]
    del document["artifacts"]["creation_memory_layout"]
    inputs = baseline_recovery.round2_inputs_from_document(
        document, recovery.runner.SUBTASK_GROUPS["round2"]
    )
    assert inputs.snapshot == snapshot
    path = tmp_path / "old.json"
    path.write_text(json.dumps(document))
    state = recovery.runner.RunState(config=config)
    assert recovery.runner._restore_artifacts_from_results(state, hmc, str(path))
    assert state.artifacts.creation_memory_layout == {}
    assert recovery.creation_memory_layout_inputs_from_document(document, [1]) is None
    from unittest.mock import AsyncMock

    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: hmc)
    capture = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(baseline_recovery.independent_baseline, "capture", capture)

    async def call(tool, **arguments):
        recovery.guard_read_only(tool, arguments)
        return (
            "PASS",
            inputs.description
            if tool == "hmc_get_lpar_description"
            else inputs.compatibility,
        )

    assert await baseline_recovery.check_round2(call, inputs) == []
    capture.assert_awaited_once_with(hmc, config.system_name, [1])


@pytest.mark.parametrize("value", [None, [], {"unknown": True}])
def test_creation_memory_artifact_explicit_malformed_values_never_default(value):
    from live_test import artifacts as live_artifacts

    artifacts = _creation_memory_document()["artifacts"]
    artifacts["creation_memory_layout"] = value
    with pytest.raises((ValueError, TypeError)):
        live_artifacts.decode_artifacts(artifacts)
    artifacts = _creation_memory_document()["artifacts"]
    artifacts["unknown"] = None
    with pytest.raises(ValueError):
        live_artifacts.decode_artifacts(artifacts)


@pytest.mark.parametrize(
    "phase",
    [
        "before-create",
        "unknown-create",
        "post-create",
        "pre-update",
        "during-submit",
        "after-cleanup",
        "complete",
    ],
)
@pytest.mark.asyncio
async def test_sharing_recovery_selects_prefix_for_every_phase(phase):
    document = {
        "run": {"subtasks": [59], "partial": phase != "complete"},
        "config": {"system_name": _SYSTEM},
        "results": [],
    }
    inputs = partition_recovery.lpar_config_inputs_from_document(document, [59])
    assert inputs is not None, (
        "ST59 header must select the scratch prefix before any UUID is known"
    )
    assert 59 in recovery._WITNESSED_SUBTASKS
    seen = []

    async def call(tool, **arguments):
        recovery.guard_read_only(tool, arguments)
        seen.append((tool, arguments))
        return (
            "PASS",
            "hmcpctl-live-lpar-11111111,not activated\nhmcpctl-live-lpar-22222222,not activated\nforeign,not activated",
        )

    findings = await partition_recovery.check_lpar_config(call, inputs)
    assert len(findings) == 2
    assert len(seen) == 1
    assert all("hmcpctl-live-lpar-" in finding.what for finding in findings)


@pytest.mark.parametrize("system", [None, "", 17, [], {}, " \t\n"])
def test_sharing_recovery_refuses_unreadable_system_before_bootstrap(
    tmp_path, monkeypatch, capsys, system
):
    document = {
        "run": {"subtasks": [59]},
        "config": {"system_name": system},
        "results": [],
    }
    with pytest.raises(ValueError, match="system_name"):
        partition_recovery.lpar_config_inputs_from_document(document, [59])
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))

    def forbidden():
        raise AssertionError("unreadable context must refuse before credentials/HMC")

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", forbidden)
    assert recovery.main(["--results", str(path)]) == 2
    assert "CLEAN" not in capsys.readouterr().out


def test_sharing_recovery_keeps_legacy_decoder():
    for subtask in (39, 47, 48, 49, 50, 51, 52, 53, 55, 56, 58, 59):
        inputs = partition_recovery.lpar_config_inputs_from_document(
            {"config": {"system_name": _SYSTEM}}, [subtask]
        )
        assert inputs is not None and inputs.system_name == _SYSTEM
    with pytest.raises(ValueError, match="ST39 recovery requires .*system_name"):
        partition_recovery.lpar_config_inputs_from_document({}, [39])


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"run": {"subtasks": None}},
        {
            "run": {"subtasks": [59], "partial": True},
            "config": {"system_name": _SYSTEM},
        },
        "unreadable-json",
    ],
)
def test_sharing_recovery_incomplete_never_claims_clean(
    tmp_path, monkeypatch, capsys, document
):
    path = tmp_path / "results.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)

    async def clean(checks, *, users=False):
        return []

    monkeypatch.setattr(recovery, "_run_checks", clean)
    assert recovery.main(["--results", str(path)]) == 2
    assert "CLEAN" not in capsys.readouterr().out


def test_serial_procedure_exact_read_only_dispatch(monkeypatch):
    from live_test.arms import lpar_serial_adapter

    dispatch = Mock(return_value=2)
    monkeypatch.setattr(lpar_serial_adapter, "main", dispatch)
    assert recovery.main(["--serial-procedure", "--results", "r"]) == 2
    dispatch.assert_called_once_with(["recover", "--results", "r"])


@pytest.mark.parametrize(
    "extra",
    [
        ["--packet-sha256", "s"],
        ["--output", "o"],
        ["--source-packet", "p"],
    ],
)
def test_serial_recovery_rejects_other_authority_or_output(monkeypatch, extra):
    from live_test.arms import lpar_serial_adapter

    dispatch = Mock()
    monkeypatch.setattr(lpar_serial_adapter, "main", dispatch)
    with pytest.raises(SystemExit) as result:
        recovery.main(["--serial-procedure", "--results", "r", *extra])
    assert result.value.code == 2
    dispatch.assert_not_called()


@pytest.mark.parametrize("credentials", [False, True])
def test_processor_move_route_refuses_unarmed_proof(
    tmp_path, monkeypatch, capsys, credentials
):
    from hmcpctl.config import HMCConfig

    document = {
        "run": {
            "group": "lpar-processor-move",
            "subtasks": [61],
            "tree_clean": False,
            "partial": True,
        },
        "results": [],
    }
    path = tmp_path / "result.json"
    path.write_text(json.dumps(document))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: credentials)
    monkeypatch.setattr(procedures, "HMCConfig", lambda: HMCConfig.from_mapping({}))
    assert recovery.main(["--results", str(path)]) == 2
    captured = capsys.readouterr()
    assert "CLEAN:" not in captured.out
    assert ("unconfirmed" if credentials else "credentials unavailable") in captured.err


def test_vios_source_recovery_exact_route(monkeypatch):
    from live_test.arms import vios_ame_source

    route = Mock(return_value=2)
    monkeypatch.setattr(vios_ame_source, "main", route)
    assert (
        recovery.main(
            [
                "--vios-ame-source-packet",
                "p.json",
                "--packet-sha256",
                "a" * 64,
                "--results",
                "capture/results.json",
                "--output",
                "private",
            ]
        )
        == 2
    )
    route.assert_called_once_with(
        [
            "recover",
            "--packet",
            "p.json",
            "--packet-sha256",
            "a" * 64,
            "--results",
            "capture/results.json",
            "--output",
            "private",
        ]
    )


@pytest.mark.parametrize("other", ["--source-packet", "--activation-source-packet"])
def test_vios_source_recovery_packets_are_exclusive(monkeypatch, other):
    from live_test.arms import vios_ame_source

    route = Mock()
    monkeypatch.setattr(vios_ame_source, "main", route)
    with pytest.raises(SystemExit) as caught:
        recovery.main(
            [
                "--vios-ame-source-packet",
                "p",
                other,
                "q",
                "--packet-sha256",
                "a" * 64,
                "--output",
                "o",
            ]
        )
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("missing", ["--packet-sha256", "--output"])
def test_vios_source_recovery_requires_each_binding(monkeypatch, missing):
    from live_test.arms import vios_ame_source

    route = Mock()
    monkeypatch.setattr(vios_ame_source, "main", route)
    args = ["--vios-ame-source-packet", "p"]
    for flag, value in {"--packet-sha256": "a" * 64, "--output": "o"}.items():
        if flag != missing:
            args.extend([flag, value])
    with pytest.raises(SystemExit) as caught:
        recovery.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("failure", [False, True])
def test_statistics_recovery_routes_without_clean_claim(
    tmp_path, monkeypatch, capsys, failure
):
    from live_test.arms import memory_statistics

    document = {"run": {"group": "lpar-memory-statistics"}, "results": []}
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    readback = AsyncMock(side_effect=ValueError("incomplete") if failure else None)
    monkeypatch.setattr(memory_statistics, "recover_document", readback)
    assert recovery.main(["--memory-statistics", "--results", str(path)]) == (
        2 if failure else 0
    )
    readback.assert_awaited_once()
    output = capsys.readouterr()
    assert "CLEAN" not in output.out
    if failure:
        assert "unconfirmed" in output.err
    else:
        assert "reset verification unavailable" in output.out


def test_vios_boot_source_recovery_exact_route(monkeypatch):
    from live_test.arms import vios_boot_source

    route = Mock(return_value=2)
    monkeypatch.setattr(vios_boot_source, "main", route)
    assert (
        recovery.main(
            [
                "--vios-boot-source-packet",
                "p.json",
                "--packet-sha256",
                "a" * 64,
                "--results",
                "capture/results.json",
                "--output",
                "private",
            ]
        )
        == 2
    )
    route.assert_called_once_with(
        [
            "recover",
            "--packet",
            "p.json",
            "--packet-sha256",
            "a" * 64,
            "--results",
            "capture/results.json",
            "--output",
            "private",
        ]
    )


@pytest.mark.parametrize("other", ["--source-packet", "--activation-source-packet"])
def test_vios_boot_source_recovery_packets_are_exclusive(monkeypatch, other):
    from live_test.arms import vios_boot_source

    route = Mock()
    monkeypatch.setattr(vios_boot_source, "main", route)
    with pytest.raises(SystemExit) as caught:
        recovery.main(
            [
                "--vios-boot-source-packet",
                "p",
                other,
                "q",
                "--packet-sha256",
                "a" * 64,
                "--output",
                "o",
            ]
        )
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("missing", ["--packet-sha256", "--output"])
def test_vios_boot_source_recovery_requires_each_binding(monkeypatch, missing):
    from live_test.arms import vios_boot_source

    route = Mock()
    monkeypatch.setattr(vios_boot_source, "main", route)
    args = ["--vios-boot-source-packet", "p"]
    for flag, value in {"--packet-sha256": "a" * 64, "--output": "o"}.items():
        if flag != missing:
            args.extend([flag, value])
    with pytest.raises(SystemExit) as caught:
        recovery.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


def _c07_document(phase="complete"):
    from live_test import artifacts as live_artifacts
    from live_test import config as settings

    from hmcpctl.config import HMCConfig

    config = settings.LiveTestConfig(
        system_name="00000000-0000-0000-0000-000000000001",
        creation_memory_case="ame-zero-vios",
        creation_memory_fresh_delete_authorized=True,
    )
    journal = {
        "invocation_id": "a" * 32,
        "candidate_commit": "b" * 40,
        "system_uuid": config.system_name,
        "hmc_identity": hmc_identity(
            HMCConfig.from_mapping({"host": "hmc.test", "user": "test"})
        ),
        "case": "ame-zero-vios",
        "kind": "VirtualIOServer",
        "name": "hmcpctl-live-c07-vios-deadbeef",
        "token": None,
        "uuid": "00000000-0000-0000-0000-000000000002",
        "phase": phase,
        "preabsence": True,
        "create_returned": True,
        "fresh_delete_authorized": True,
        "requested": {"mem_mode": "ded", "mem_expansion": "0"},
        "baseline": {
            "pools": {
                "partitions": [],
                "available_processing_units": "10.0",
                "available_memory_mib": "8192",
            },
            "vios": [],
        },
        "outcome": "created-verified",
        "deletion": "confirmed-absent",
    }
    return {
        "run": {
            "group": "creation-memory",
            "subtasks": [65],
            "partial": False,
            "tested_commit": "b" * 40,
        },
        "hmc": deepcopy(journal["hmc_identity"]),
        "config": json.loads(json.dumps(dataclasses.asdict(config))),
        "artifacts": dataclasses.asdict(
            live_artifacts.LiveTestArtifacts(creation_memory=journal)
        ),
        "results": [],
    }


@pytest.mark.parametrize(
    "path,value",
    [
        (("unknown",), 1),
        (("requested", "unknown"), 1),
        (("requested", "mem_expansion"), 0),
        (("requested", "mem_expansion"), "0.0"),
        (("hmc_identity", "port"), True),
        (("hmc_identity", "unknown"), 1),
        (("token",), "not-a-vios-token"),
        (("uuid",), "invalid"),
        (("invocation_id",), "invalid"),
        (("candidate_commit",), "invalid"),
        (("preabsence",), 1),
        (("baseline", "unknown"), []),
        (("baseline", "pools", "partitions"), ["duplicate", "duplicate"]),
        (("baseline", "vios"), [{"uuid": "invalid", "name": "paging"}]),
        (("deletion",), "clean"),
        (("phase",), "invalid"),
    ],
)
def test_c07_closed_journal_decoder_refuses_malformed_intent(path, value):
    from live_test import artifacts as live_artifacts

    document = _c07_document()
    node = document["artifacts"]["creation_memory"]
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises((ValueError, TypeError)):
        live_artifacts.decode_artifacts(document["artifacts"])


@pytest.mark.parametrize(
    "fault", ["journal", "candidate", "hmc", "config", "group", "selection"]
)
def test_c07_inputs_refuse_unbound_or_missing_journal(fault):
    document = _c07_document()
    if fault == "journal":
        document["artifacts"]["creation_memory"] = {}
    elif fault == "candidate":
        document["run"]["tested_commit"] = "c" * 40
    elif fault == "hmc":
        document["hmc"]["host"] = "foreign.test"
    elif fault == "config":
        document["config"]["creation_memory_case"] = "ame-positive-vios"
    elif fault == "group":
        document["run"]["group"] = "all"
    else:
        document["run"]["subtasks"] = [65, 1]
    with pytest.raises((ValueError, TypeError)):
        recovery.creation_memory_inputs_from_document(document, [65])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase",
    [
        "prepared",
        "create-pending",
        "create-returned",
        "delete-pending",
        "deleted",
        "complete",
        "stopped-uncertain",
    ],
)
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "residual",
        "baseline",
        "system",
        "unreadable",
        "candidate",
        "hmc",
        "renamed",
        "duplicate",
    ],
)
async def test_c07_recovery_all_phases_are_read_only_and_never_resume(
    monkeypatch, phase, fault
):
    from live_test.arms import creation_memory

    from hmcpctl.config import HMCConfig

    document = _c07_document(phase)
    j = document["artifacts"]["creation_memory"]
    inputs = recovery.creation_memory_inputs_from_document(document, [65])
    monkeypatch.setattr(
        memory_recovery,
        "HMCConfig",
        lambda: HMCConfig.from_mapping(
            {"host": "foreign.test" if fault == "hmc" else "hmc.test", "user": "test"}
        ),
    )
    monkeypatch.setattr(
        creation_memory,
        "_candidate",
        lambda: ("c" if fault == "candidate" else "b") * 40,
    )
    calls = []

    async def call(tool, **args):
        recovery.guard_read_only(tool, args)
        calls.append(tool)
        if fault == "unreadable":
            return "FAIL", None
        if tool == "hmc_get_system":
            return "PASS", {
                "UUID": "invalid" if fault == "system" else j["system_uuid"],
                "Resource": {"SystemName": "system-test"},
            }
        rows = (
            [
                {
                    "UUID": j["uuid"],
                    "Resource": {
                        "PartitionName": "renamed" if fault == "renamed" else j["name"]
                    },
                }
            ]
            if fault in {"residual", "renamed", "duplicate"}
            else []
        )
        if fault == "duplicate":
            rows *= 2
        if tool == "hmc_list_lpars":
            return "PASS", {"entries": [], "unreadable_systems": []}
        if tool == "hmc_list_vios":
            return "PASS", {"entries": rows}
        if args["cmd"].endswith("-F name"):
            return "PASS", "\n".join(r["Resource"]["PartitionName"] for r in rows)
        if args["cmd"].endswith("curr_avail_sys_proc_units"):
            return "PASS", "10.0"
        return "PASS", "4096,256" if fault == "baseline" else "8192,256"

    if fault in {"unreadable", "system", "candidate", "hmc", "duplicate"}:
        with pytest.raises(recovery.StateUnreadable):
            await recovery.check_creation_memory(call, inputs)
    else:
        findings = await recovery.check_creation_memory(call, inputs)
        assert bool(findings) is (phase != "complete" or fault != "")
    assert all(
        t in {"hmc_get_system", "hmc_run_command", "hmc_list_lpars", "hmc_list_vios"}
        for t in calls
    )


def test_c07_real_unarmed_writer_recovery_route_and_forgery(
    tmp_path, monkeypatch, capsys
):
    from live_test import config as settings
    from live_test.arms import creation_memory as arm

    @asynccontextmanager
    async def served():
        yield object()

    monkeypatch.setattr(recovery.runner, "served_client", served)
    monkeypatch.setattr(recovery.runner, "served_schemas", AsyncMock(return_value={}))
    monkeypatch.setattr(
        arm, "HMCClient", lambda *args: pytest.fail("unarmed must not connect")
    )
    path = tmp_path / "result.json"
    assert (
        asyncio.run(
            recovery.runner.main(
                group=arm.GROUP,
                results_path=str(path),
                config=settings.LiveTestConfig(),
                hmc_config=offline_hmc_config(),
            )
        )
        == 0
    )
    document = json.loads(path.read_text())
    assert recovery.creation_memory_skip_reason(document, [65])
    monkeypatch.setattr(
        recovery.runner,
        "_bootstrap_config",
        lambda: pytest.fail("unarmed recovery must not authenticate"),
    )
    assert recovery.main(["--results", str(path)]) == 0
    assert "SKIPPED  ST65" in capsys.readouterr().out
    conflict = path.with_name("test-results-vg-if-match.json")
    conflict.write_bytes(path.read_bytes())
    assert recovery.main(["--results", str(conflict)]) == 2
    assert str(conflict) in capsys.readouterr().err

    for fault in ("partial", "note", "missing-journal", "extra-row", "armed"):
        forged = deepcopy(document)
        if fault == "partial":
            forged["run"]["partial"] = True
        elif fault == "note":
            forged["results"][0]["note"] = "different"
        elif fault == "missing-journal":
            forged["artifacts"].pop("creation_memory")
        elif fault == "extra-row":
            forged["results"].append(deepcopy(forged["results"][0]))
        else:
            forged["config"]["creation_memory_case"] = "ame-zero-vios"
            forged["config"]["creation_memory_fresh_delete_authorized"] = True
        assert recovery.creation_memory_skip_reason(forged, [65]) is None
        path.write_text(json.dumps(forged))
        assert recovery.main(["--results", str(path)]) == 2
        assert "CLEAN" not in capsys.readouterr().out


def test_c07_saved_journal_is_bounded_before_semantic_decoding():
    from live_test import artifacts as live_artifacts

    document = _c07_document()
    document["artifacts"]["creation_memory"]["baseline"]["pools"]["partitions"] = [
        "x" * (5 * 1024 * 1024)
    ]
    with pytest.raises(ValueError, match="5 MiB"):
        live_artifacts.decode_artifacts(document["artifacts"])


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_statistics_raw_recovery_refuses_nonregular_without_bootstrap(
    tmp_path, monkeypatch, kind
):
    import os

    path = tmp_path / "record"
    if kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    bootstrap = Mock(side_effect=AssertionError("nonregular record reached bootstrap"))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", bootstrap)
    assert recovery.main(["--memory-statistics", "--results", str(path)]) == 2
    bootstrap.assert_not_called()


def test_boot_start_recovery_uses_original_results_without_effect_grant(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import lpar_boot_start

    route = Mock(return_value=2)
    monkeypatch.setattr(lpar_boot_start, "main", route)
    assert recovery.main(["--boot-start-procedure", "--results", "private.json"]) == 2
    route.assert_called_once_with(["recover", "--results", "private.json"])


@pytest.mark.parametrize("status,code", [("clean", 0), ("drift", 1), ("unverified", 2)])
def test_paging_recovery_routes_before_generic_partial_gate(
    tmp_path, monkeypatch, capsys, status, code
):
    from live_test.arms import paging_switchover

    run = {"group": "lpar-paging-switchover", "partial": True}
    document = {"run": run, "results": []}
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    readback = AsyncMock(return_value={"status": status})
    monkeypatch.setattr(paging_switchover, "recover_document", readback)
    assert recovery.main(["--paging-switchover", "--results", str(path)]) == code
    readback.assert_awaited_once()
    assert "historical forward result unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("raw", ['{"run":{},"run":{}}', "x" * (1024 * 1024 + 1)])
def test_paging_recovery_bounds_raw_input(tmp_path, monkeypatch, raw):
    from live_test.arms import paging_switchover

    path = tmp_path / "results.json"
    path.write_text(raw)
    readback = AsyncMock()
    monkeypatch.setattr(paging_switchover, "recover_document", readback)
    monkeypatch.setattr(
        recovery.runner,
        "_bootstrap_config",
        lambda: pytest.fail("invalid raw input reached credentials"),
    )
    assert recovery.main(["--paging-switchover", "--results", str(path)]) == 2
    readback.assert_not_called()


@pytest.mark.parametrize(
    "selectors",
    [
        ["--paging-switchover", "--boot-start-procedure"],
        ["--boot-start-procedure", "--paging-switchover"],
    ],
)
def test_simultaneous_st66_st68_recovery_refuses_before_credentials(
    monkeypatch, selectors
):
    monkeypatch.setattr(
        recovery.runner,
        "_bootstrap_config",
        lambda: pytest.fail("ambiguous phases reached credentials"),
    )
    with pytest.raises(SystemExit) as error:
        recovery.main(selectors)
    assert error.value.code == 2


def test_vnic_creation_policy_recovery_route(monkeypatch):
    from live_test.arms import vnic_creation_policy

    route = Mock(return_value=2)
    monkeypatch.setattr(vnic_creation_policy, "main", route)
    args = [
        "--packet-sha256",
        "a" * 64,
        "--results",
        "capture/results.json",
        "--output",
        "private",
    ]
    assert recovery.main(["--vnic-creation-policy-packet", "p.json", *args]) == 2
    route.assert_called_once_with(["recover", "--packet", "p.json", *args])


@pytest.mark.parametrize("missing", ["--packet-sha256", "--output"])
def test_vnic_creation_policy_recovery_requires_binding(monkeypatch, missing):
    from live_test.arms import vnic_creation_policy

    route = Mock()
    monkeypatch.setattr(vnic_creation_policy, "main", route)
    args = [
        "--vnic-creation-policy-packet",
        "p",
        "--packet-sha256",
        "a" * 64,
        "--output",
        "o",
    ]
    offset = args.index(missing)
    del args[offset : offset + 2]
    with pytest.raises(SystemExit) as caught:
        recovery.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


def _pending_group_report(group):
    return {
        "run": {
            "group": group,
            "subtasks": [0, 42],
            "partial": False,
            "tested_commit": "a" * 40,
        },
        "config": {
            "system_name": "sys-A",
            "scratch_pv_name": "hdisk9",
            "scratch_vg_name": "hmcpctl_lt_vg_0123456789ab",
        },
        "hmc": {"host": "hmc.test", "user": "tester", "port": 443, "verify_ssl": True},
        "artifacts": {
            "vios_uuid": "vios-A",
            "vios_partition_id": 1,
            "storage_volume_group_name": "hmcpctl_lt_vg_0123456789ab",
        },
        "results": [],
    }


@pytest.mark.parametrize(
    "name", ["ordinary.json", "test-results-vg-lifecycle.json", "relative"]
)
def test_untrusted_named_custody_still_reads_pending_group(
    tmp_path, monkeypatch, capsys, name
):
    directory = tmp_path.resolve() / "checkout"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    path = directory / (
        "test-results-vg-lifecycle.json" if name == "relative" else name
    )
    path.write_text(json.dumps(_pending_group_report("vg-if-match")))
    path.chmod(0o600)
    selected = []

    async def checks(chosen, **_kwargs):
        selected.append([type(inputs).__name__ for _, inputs in chosen])
        return []

    monkeypatch.setattr(recovery, "_run_checks", checks)
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda *_: True)
    if name == "relative":
        monkeypatch.chdir(directory)
        path = Path(path.name)
    assert recovery.main(["--results", str(path)]) == 2
    assert selected == [["LparResidueInputs"]]
    if name != "ordinary.json":
        assert "lacks private custody" in capsys.readouterr().err


def test_conflicting_conventional_name_keeps_the_reports_own_checks(
    tmp_path, monkeypatch, capsys
):
    report = _pending_group_report("vmedia")
    report["run"]["subtasks"] = [16]
    report["artifacts"] = {"vios_uuid": "vios-A", "vios_partition_id": 1}
    directory = tmp_path.resolve()
    selected = []

    async def checks(chosen, **_kwargs):
        selected.append(sorted(type(inputs).__name__ for _, inputs in chosen))
        return []

    monkeypatch.setattr(recovery, "_run_checks", checks)
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda *_: True)
    for name in ("ordinary.json", "test-results-storage.json"):
        path = directory / name
        path.write_text(json.dumps(report))
        recovery.main(["--results", str(path)])
    assert len(selected) == 2 and selected[0] and selected[0] == selected[1]
    assert "ST42 recovery unresolved" in capsys.readouterr().err


_SRIOV_CONFIG = recovery.live_config.LiveTestConfig(
    system_name="system-a",
    lp3_name="lpar-c",
    sriov_profile_name="default_profile",
    sriov_adapter_id=2,
    sriov_physical_port_id=0,
    sriov_logical_port_id="27008005",
)
_SRIOV_FREE = {
    "system": "system-a",
    "adapter_id": "2",
    "physical_port_id": "0",
    "logical_port_id": "27008005",
    "availability": "unconfigured",
    "owner_lpar": None,
    "owner_lpar_id": None,
    "capacity_percent": None,
    "maximum_capacity_percent": None,
    "compatibility": None,
}
_SRIOV_OWNED = _SRIOV_FREE | {
    "availability": "1",
    "owner_lpar": "lpar-c",
    "owner_lpar_id": "3",
    "capacity_percent": "2.0",
    "maximum_capacity_percent": "100.0",
}
_SRIOV_INVENTORY = {
    "resource_kind": "sriov_logical_port",
    "system": "system-a",
    "selector": {
        "adapter_id": "2",
        "physical_port_id": None,
        "logical_port_id": "27008005",
    },
    "capability": "available",
    "unavailable_reason": None,
    "items": [_SRIOV_FREE],
}
_EMPTY_PROFILE = "lpar-c,default_profile,none\n"
_ASSIGNED_PROFILE = (
    "lpar-c,default_profile,0:2:0:27008005:0:0:0:all::all:0:0:2.0:100.0:none:0::::"
)


_SRIOV_ASSIGN = "hmc_assign_sriov_logical_port"


def _sriov_assigned_twice(rows, scenario="no-op"):
    """The rows an arm from before #2482 saved, with its second assignment."""
    second = {
        "subtask": 27,
        "tool": _SRIOV_ASSIGN + " (reassign)",
        "status": {"refused": "FAIL", "skipped": "SKIP"}.get(scenario, "PASS"),
        "data": None,
    }
    again = [second]
    if second["status"] == "PASS":
        second["data"] = {"changed": scenario == "changed"}
        again.append(_row(27, "sriov post-reassign verify"))
    after = max(i for i, row in enumerate(rows) if row["subtask"] == 26) + 1
    rows[after:after] = again
    if scenario == "changed":
        rows.append(_row(27, _SRIOV_ASSIGN + " (reassign verified)"))
    next(row for row in rows if row["subtask"] == 24)["tool"] = _SRIOV_ASSIGN


@pytest.fixture
def sriov_listing(monkeypatch, mock_hmc):
    """Feed the actual facade's REST and bounded SSH reads."""
    mock_system_summaries(
        mock_hmc, ("11111111-1111-4111-8111-111111111111", "system-a", "operating")
    )
    replies = [
        live_fixture("cli-lshmc-version-v11r2")["stdout"],
        "9009-42A",
        *(
            live_fixture("cli-sriov-" + name + "-v11r2-p9")["stdout"]
            for name in (
                "logport-eth",
                "logport-default",
                "physport-roce",
                "physport-ethc",
                "physport-eth",
            )
        ),
    ]
    command = AsyncMock(side_effect=replies)
    monkeypatch.setattr(sriov_ssh, "run_hmc_command", command)
    yield replies, command
    assert_no_mutating_requests(mock_hmc)


_SRIOV_STOPS = (
    "abort",
    "unavailable",
    "unhealthy",
    "physical_failure",
    "saturated",
    "logical_failure",
    "occupied",
    "profile_busy",
    "profile_unread",
)
_SRIOV_HALTED = ("sriov halted port check", "sriov halted profile check")


def _sriov_old_stop(rows, port="free"):
    """The rows an arm from before #2491 saved after a stopped baseline."""
    del rows[-2:]
    final = (
        "hmc_list_sriov_logical_ports (final)",
        "sriov final inventory check",
        "lp3 profile final check",
    )
    labels = {
        "free": ("sriov cleanup: port already unconfigured", *final),
        "removed": (
            "hmc_unassign_sriov_logical_port (cleanup)",
            "chhwres -o r (effective cleanup)",
            *final,
        ),
        "foreign": ("sriov cleanup: owner mismatch",),
    }[port]
    rows += [_row(28, label) for label in ("sriov pre-cleanup state", *labels)]
    for row in rows:
        if row["tool"] == "hmc_unassign_sriov_logical_port (cleanup)":
            row["data"] = {"changed": False}
        elif row["tool"] == "sriov cleanup: owner mismatch":
            row["status"] = "FAIL"


def _sriov_transcript(scenario, replies, free, owned):
    unlisted = {"capability": "capability-unavailable", "items": []}
    early_stops = {
        "abort": (0, TimeoutError(), TimeoutError(), "none"),
        "unavailable": (0, unlisted, unlisted, "none"),
        "unhealthy": (0, {"items": []}, free, "none"),
        "physical_failure": (1, TimeoutError(), free, "none"),
        "saturated": (
            2,
            {"items": [{"availability": "1", "capacity_percent": 100}]},
            free,
            "none",
        ),
        "logical_failure": (3, TimeoutError(), free, "none"),
        "occupied": (3, owned, owned, "none"),
        "profile_busy": (5, "other", free, "other"),
        "profile_unread": (5, TimeoutError(), free, TimeoutError()),
    }
    clean = [free, "none", free, free, "none"]
    if scenario in early_stops:
        index, *answers = early_stops[scenario]
        return [*replies[:index], *answers]
    if scenario == "failed_assign":
        return [*replies[:6], TimeoutError(), free, "none", *clean]
    if scenario == "first_unassign_failed":
        return [*replies[:9], TimeoutError(), *replies[12:]]
    if scenario == "other_owner":
        other = owned | {"items": [_SRIOV_OWNED | {"owner_lpar": "other"}]}
        return [*replies[:12], other, "none"]
    if scenario == "unassign_failed":
        return [*replies[:14], TimeoutError()]
    if scenario == "remove_failed":
        return [*replies[:15], TimeoutError()]
    if scenario == "unassign_unread":
        return [*replies[:9], {"changed": True}, owned, TimeoutError(), *replies[12:]]
    if scenario == "final_unread":
        return [*replies[:18], TimeoutError()]
    if scenario == "all_changed":
        return [{"changed": True} if r == {"changed": False} else r for r in replies]
    return replies


@pytest.fixture
def sriov_attempt(tmp_path, monkeypatch, sriov_listing, request):
    """Drive the named arm through its writer with an offline tool transcript."""
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "result.json"
    connection = offline_hmc_config(verify_ssl=True)
    free = _SRIOV_INVENTORY
    owned = free | {"items": [_SRIOV_OWNED]}
    replies = [
        {"items": [{"adapter_id": "2", "mode": "sriov", "availability": "1"}]},
        {"items": [{"physical_port_id": "0"}]},
        free,
        free,
        free,
        "none",
        {"changed": True},
        owned,
        "none",
        {"changed": False},
        owned,
        "none",
        owned,
        "none",
        {"changed": False},
        "removed",
        free,
        free,
        "none",
    ]
    scenario = getattr(request, "param", "complete")
    replies = _sriov_transcript(scenario, replies, free, owned)
    client = AsyncMock()
    client.list_tools.return_value = []
    client.call_tool.side_effect = [
        reply if isinstance(reply, Exception) else Mock(data=reply) for reply in replies
    ]

    @asynccontextmanager
    async def served():
        yield client

    monkeypatch.setattr(recovery.runner, "served_client", served)
    assert asyncio.run(
        recovery.runner.main(
            group="sriov",
            results_path=str(path),
            config=_SRIOV_CONFIG,
            hmc_config=connection,
        )
    ) == int(
        scenario
        not in (
            "complete",
            "all_changed",
            "unavailable",
            "unhealthy",
            "saturated",
        )
    )
    assert client.call_tool.await_count == len(replies)
    client.reset_mock()
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: connection)
    monkeypatch.setattr(
        recovery.live_config.LiveTestConfig, "from_env_file", lambda: _SRIOV_CONFIG
    )
    document = json.loads(path.read_text())
    assert document["run"]["subtasks"] == [23]

    def recover(profile=_EMPTY_PROFILE, *, prefix=()):
        path.write_text(json.dumps(document))
        client.call_tool.side_effect = [
            reply if isinstance(reply, Exception) else Mock(data=reply)
            for reply in (*prefix, profile)
        ]
        return recovery.main(["--results", str(path)])

    return document, client, recover


def test_sriov_recovery(sriov_attempt, sriov_listing, capsys):
    _, client, recover = sriov_attempt
    assert recover() == 0
    assert "CLEAN" in capsys.readouterr().out
    _, command = sriov_listing
    assert command.await_count == 7
    for call in command.await_args_list:
        assert call.args[0] == offline_hmc_config(verify_ssl=True)
        assert call.kwargs == {"max_output_bytes": 1048576}
        assert call.args[1] == "lshmc -V" or " -m system-a" in call.args[1]
    assert [call.args for call in client.call_tool.await_args_list] == [
        (
            "hmc_run_command",
            {
                "cmd": (
                    "lssyscfg -r prof -m system-a "
                    "--filter 'lpar_names=lpar-c,profile_names=default_profile' "
                    "-F lpar_name,name,sriov_eth_logical_ports"
                )
            },
        ),
    ]


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        ("hmc", "host", "other.test"),
        ("hmc", "verify_ssl", 1),
        ("hmc", "port", 12443.0),
        ("config", "system_name", "other"),
        ("config", "sriov_adapter_id", True),
        ("config", "sriov_physical_port_id", 1),
        ("config", "sriov_logical_port_id", "2700400b"),
        ("config", "lp3_name", "other"),
        ("config", "sriov_profile_name", None),
    ],
)
def test_sriov_target_must_match_local_settings(
    sriov_attempt, sriov_listing, capsys, section, key, value
):
    document, client, recover = sriov_attempt
    document[section][key] = value
    assert recover() == 2
    client.call_tool.assert_not_awaited()
    sriov_listing[1].assert_not_awaited()
    assert "NOT READ" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["-option", "a,b", "a b", "unsafe;cmd", ""])
def test_sriov_refuses_unsafe_local_name(
    sriov_attempt, sriov_listing, monkeypatch, name, capsys
):
    document, client, recover = sriov_attempt
    document["config"]["lp3_name"] = name
    config = dataclasses.replace(_SRIOV_CONFIG, lp3_name=name)
    monkeypatch.setattr(
        recovery.live_config.LiveTestConfig, "from_env_file", lambda: config
    )
    assert recover() == 2
    client.call_tool.assert_not_awaited()
    sriov_listing[1].assert_not_awaited()
    assert "NOT READ" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("config_id", "0"),
        ("lpar_name", "other,lpar_id=42,capacity=2.0"),
        ("capacity", "2.0"),
        ("max_capacity", "100.0"),
        ("phys_port_id", "1"),
        ("lpar_id", "3"),
    ],
)
def test_sriov_conflicting_default_row(
    sriov_attempt, sriov_listing, capsys, field, value
):
    _, _, recover = sriov_attempt
    replies, _ = sriov_listing
    replies[3] = replies[3].replace("unconfigured", f"unconfigured,{field}={value}", 1)
    assert recover(_ASSIGNED_PROFILE) == 2
    output = capsys.readouterr().out
    assert "STRANDED" in output and "NOT READ" in output


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (1, "9009-42A", "other"),
        (2, "27008001", "27008005"),
        (3, "27008005", "27008111"),
        (3, "-T1-S5", "-T2-S5"),
        (3, "unconfigured", "unknown"),
    ],
)
def test_sriov_unreadable_inventory(sriov_attempt, sriov_listing, index, old, new):
    _, _, recover = sriov_attempt
    replies, _ = sriov_listing
    assert old in replies[index]
    replies[index] = replies[index].replace(old, new, 1)
    assert recover() == 2


@pytest.mark.parametrize(
    ("owner", "profile", "code", "count"),
    [
        ("lpar-c", _EMPTY_PROFILE, 1, 1),
        ("other", _ASSIGNED_PROFILE, 1, 2),
        ("null", _EMPTY_PROFILE, 2, 0),
        ("other", TimeoutError(), 2, 1),
        (None, _ASSIGNED_PROFILE, 1, 1),
        (None, _EMPTY_PROFILE * 2, 2, 0),
        (None, "", 2, 0),
        (None, "other,default_profile,none", 2, 0),
        (None, "lpar-c,other,none", 2, 0),
        (None, "lpar-c,default_profile,unknown", 2, 0),
        (None, 'lpar-c,default_profile,"none', 2, 0),
    ],
)
def test_sriov_observations(
    sriov_attempt, sriov_listing, capsys, owner, profile, code, count
):
    _, client, recover = sriov_attempt
    replies, _ = sriov_listing
    if owner:
        replies[2] = (
            replies[2].replace("27008001", "27008005", 1).replace("lpar-4", owner)
        )
        replies[3] = replies[3].replace("27008005", "27008001", 1)
    assert recover(profile) == code
    output = capsys.readouterr().out
    assert client.call_tool.await_count == 1
    assert output.count("STRANDED") == count
    assert ("NOT READ" in output) == (code == 2)
    assert "CLEAN" not in output


def test_sriov_inventory_timeout_keeps_profile(sriov_attempt, sriov_listing, capsys):
    _, _, recover = sriov_attempt
    sriov_listing[1].side_effect = TimeoutError()
    assert recover(_ASSIGNED_PROFILE) == 2
    assert "STRANDED" in capsys.readouterr().out


@pytest.mark.parametrize(
    "fault",
    ["partial", "missing", "empty", "wrong", "duplicate", "mixed", "truncated", "lost"],
)
def test_sriov_incomplete(sriov_attempt, capsys, fault):
    document, _, recover = sriov_attempt
    run = document["run"]
    if fault == "missing":
        del run["partial"]
    elif fault == "empty":
        document["results"] = []
    elif fault == "truncated":
        document["results"] = document["results"][:1]
    elif fault in ("wrong", "lost"):
        run.update(subtasks=[2], group=None if fault == "lost" else "sriov")
    elif fault == "duplicate":
        run["subtasks"] = [23, 23]
    elif fault == "mixed":
        run.update(group=None, subtasks=[23, 999])
    else:
        run["partial"] = True
    assert recover(profile=_ASSIGNED_PROFILE) == 2
    output = capsys.readouterr().out
    assert "CLEAN" not in output
    assert "NOT WITNESSED  subtasks 23" not in output
    if fault in ("partial", "mixed"):
        assert "STRANDED" in output


@pytest.mark.parametrize("fault", ["lost", "assign", "reversed", "duplicate", "float"])
def test_sriov_contradictory_history(sriov_attempt, fault):
    document, _, recover = sriov_attempt
    rows = document["results"]
    final = next(row for row in rows if row["tool"] == "lp3 profile final check")
    if fault in ("lost", "assign"):
        document["run"].update(group=None, subtasks=[2])
        rows.pop(0)
        if fault == "assign":
            rows[:] = [
                row for row in rows if row["tool"] == _SRIOV_ASSIGN + " (single)"
            ]
    elif fault == "reversed":
        rows.reverse()
    elif fault == "duplicate":
        rows.append(final | {"status": "FAIL"})
    else:
        final["subtask"] = 28.0
    assert recover() == 2


def test_sriov_conflict_keeps_users_check(sriov_attempt, capsys):
    document, client, recover = sriov_attempt
    document["run"]["subtasks"] = [11, 23]
    assert recover(profile=_ASSIGNED_PROFILE, prefix=({"uuid": "console"}, [])) == 2
    assert [call.args[0] for call in client.call_tool.await_args_list] == [
        "hmc_get_console_info",
        "hmc_list_users",
        "hmc_run_command",
    ]
    assert "STRANDED" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["foreign", "late", "early", "unknown", "repeat"])
def test_sriov_unexpected_actions(sriov_attempt, fault):
    document, _, recover = sriov_attempt
    rows = document["results"]
    assign = next(row for row in rows if row["subtask"] == 24)
    if fault == "foreign":
        rows.insert(0, _row(11, "hmc_create_user"))
    elif fault == "late":
        rows.append(assign)
    elif fault == "early":
        rows.insert(0, assign)
    elif fault == "unknown":
        rows.append(_row(24, "unexpected action"))
    else:
        rows.append(rows[-1])
    assert recover() == 2


def test_sriov_all_selection_accepts_the_arm_history(sriov_attempt):
    document, _, _ = sriov_attempt
    document["run"].update(
        group="all", subtasks=recovery.runner._selected_tasks(None, "all")
    )
    call = AsyncMock(side_effect=[("PASS", _EMPTY_PROFILE)])
    check = recovery.sriov.check_sriov
    inputs = (document, offline_hmc_config(verify_ssl=True))
    assert asyncio.run(recovery.check_run(call, ((check, inputs),))) == []


@pytest.mark.parametrize(("selection", "number"), [([2, 23], 11), ([23], 24)])
def test_sriov_foreign_action_between_markers(sriov_attempt, selection, number):
    document, _, recover = sriov_attempt
    document["run"].update(group=None, subtasks=selection)
    document["results"].insert(1, _row(number, "hmc_create_user"))
    assert recover() == 2


def test_sriov_logoff_error_keeps_profile(sriov_attempt, mock_hmc, capsys):
    _, _, recover = sriov_attempt
    mock_hmc.delete("/rest/api/web/Logon").mock(side_effect=httpx.ReadTimeout("test"))
    assert recover(_ASSIGNED_PROFILE) == 2
    assert "STRANDED" in capsys.readouterr().out


def test_sriov_subtask_without_group(sriov_attempt):
    document, _, recover = sriov_attempt
    document["run"]["group"] = None
    assert recover() == 0


@pytest.mark.parametrize(
    "fault", ["wrong_stage", "duplicate_stage", "missing_cleanup", "skip"]
)
def test_sriov_action_membership(sriov_attempt, fault):
    document, _, recover = sriov_attempt
    rows = document["results"]
    if fault == "wrong_stage":
        next(row for row in rows if row["subtask"] == 24)["subtask"] = 25
    elif fault == "duplicate_stage":
        rows.insert(1, rows[1])
    else:
        marker = next(row for row in rows if row["tool"] == "sriov pre-cleanup state")
        if fault == "skip":
            marker["status"] = "SKIP"
        else:
            rows.remove(marker)
    assert recover() == 2


@pytest.mark.parametrize(
    "sriov_attempt",
    [
        *_SRIOV_STOPS,
        "failed_assign",
        "first_unassign_failed",
        "other_owner",
        "unassign_failed",
        "remove_failed",
        "unassign_unread",
        "final_unread",
        "all_changed",
    ],
    indirect=True,
)
def test_sriov_finished_attempt_uses_independent_verdict(sriov_attempt):
    _, _, recover = sriov_attempt
    assert recover() == 0


@pytest.mark.parametrize("sriov_attempt", _SRIOV_STOPS, indirect=True)
@pytest.mark.parametrize("port", ["new", "free", "removed", "foreign"])
def test_sriov_stopped_run_reports_residue(sriov_attempt, capsys, port):
    """Both forms are complete, and neither hides an assignment that remains."""
    document, _, recover = sriov_attempt
    if port != "new":
        _sriov_old_stop(document["results"], port)
    assert recover(_ASSIGNED_PROFILE) == 1
    assert "STRANDED" in capsys.readouterr().out


@pytest.mark.parametrize("sriov_attempt", ["occupied"], indirect=True)
@pytest.mark.parametrize(
    "damage",
    ["no port", "no profile", "no rows", "repeated", "swapped", "old lost", "mixed"],
)
def test_sriov_stopped_run_refuses_damaged_rows(sriov_attempt, damage):
    document, _, recover = sriov_attempt
    rows = document["results"]
    new = rows[-2:]
    assert tuple(row["tool"] for row in new) == _SRIOV_HALTED
    if damage in ("old lost", "mixed"):
        _sriov_old_stop(rows)
        rows[-1:] = [] if damage == "old lost" else [rows[-1], *new]
    else:
        rows[-2:] = {
            "no port": new[1:],
            "no profile": new[:1],
            "no rows": [],
            "repeated": [*new, new[1]],
            "swapped": new[::-1],
        }[damage]
    assert recover() == 2


@pytest.mark.parametrize("keep_assign", [True, False])
def test_sriov_passed_baseline_requires_the_cleanup_rows(sriov_attempt, keep_assign):
    document, _, recover = sriov_attempt
    kept = range(23, 28 if keep_assign else 24)
    document["results"] = [
        *(row for row in document["results"] if row["subtask"] in kept),
        *(_row(28, label) for label in _SRIOV_HALTED),
    ]
    assert recover() == 2


@pytest.mark.parametrize(
    ("sriov_attempt", "scenario"),
    [
        ("complete", "no-op"),
        ("complete", "changed"),
        ("complete", "refused"),
        ("failed_assign", "skipped"),
    ],
    indirect=["sriov_attempt"],
)
@pytest.mark.parametrize("damage", [None, "lost", "relabelled"])
def test_sriov_file_with_a_second_assignment(sriov_attempt, capsys, scenario, damage):
    """Files saved before #2482 stay readable, but neither form passes as the other."""
    document, _, recover = sriov_attempt
    rows = document["results"]
    _sriov_assigned_twice(rows, scenario)
    if damage == "lost":
        rows[:] = [row for row in rows if row["subtask"] != 27]
    elif damage == "relabelled":
        next(row for row in rows if row["subtask"] == 24)["tool"] += " (single)"
    assert recover() == (2 if damage else 0)
    output = capsys.readouterr().out
    assert ("incomplete dispatch evidence" in output) == bool(damage)
    assert "unreadable" not in output


@pytest.mark.parametrize("sriov_attempt", ["all_changed"], indirect=True)
@pytest.mark.parametrize(
    ("profile", "verified", "code"),
    [
        ("FAIL", "PASS", 2),
        ("FAIL", "FAIL", 0),
        # Files saved before #2487 hold this pair after an unreadable profile.
        ("PASS", "FAIL", 0),
    ],
)
def test_sriov_unassign_verdicts_must_agree(sriov_attempt, profile, verified, code):
    document, _, recover = sriov_attempt
    rows = {row["tool"]: row for row in document["results"]}
    rows["sriov post-unassign profile verify"]["status"] = profile
    rows["hmc_unassign_sriov_logical_port (verified)"]["status"] = verified
    assert recover() == code


@pytest.mark.parametrize(
    ("twice", "index"),
    [*((False, i) for i in range(23)), *((True, i) for i in range(25))],
)
def test_sriov_missing_record_preserves_residue(sriov_attempt, capsys, twice, index):
    document, _, recover = sriov_attempt
    if twice:
        _sriov_assigned_twice(document["results"])
    assert len(document["results"]) == (25 if twice else 23)
    del document["results"][index]
    assert recover(_ASSIGNED_PROFILE) == 2
    assert "STRANDED" in capsys.readouterr().out


def test_sriov_abort_cannot_precede_assignment(sriov_attempt):
    document, _, recover = sriov_attempt
    document["results"].insert(1, _row(23, "baseline-abort") | {"status": "FAIL"})
    assert recover() == 2


@pytest.mark.parametrize(
    "record",
    [
        "0:0:0:0::::::::::",
        "0:2:0:0:0:0:0:all::all:0:0:2.0:100.0",
        "0:0:0:27008005:0:0:0:all::all:0:0:2.0:100.0",
        "0:2:0:27008005::::::::::",
    ],
)
def test_sriov_malformed_profile_record(sriov_attempt, record):
    _, _, recover = sriov_attempt
    assert recover(f"lpar-c,default_profile,{record}") == 2


@pytest.mark.parametrize(
    "value",
    [
        None,
        "unknown",
        {},
        {"changed": 0},
        "changed=False",
        "unchanged=False",
        "changed=Falsenope",
    ],
)
def test_sriov_missing_change_evidence(sriov_attempt, value):
    document, _, recover = sriov_attempt
    row = next(row for row in document["results"] if row["subtask"] == 26)
    row["data"] = value
    assert recover() == 2


@pytest.mark.parametrize(
    "record",
    [
        "0:2:1:27008005",
        "0:3:0:27008005",
        "0:2:0:27008006",
        "0:2:0:27008005,0:2:1:27008005",
        "0:2:0:27008005,0:2:0:27008005",
    ],
)
def test_sriov_ambiguous_profile_identity(sriov_attempt, record):
    _, _, recover = sriov_attempt
    entries = ",".join(
        f"{identity}:0:0:0:all::all:0:0:2.0:100.0:none:0::::"
        for identity in record.split(",")
    )
    assert recover(f'lpar-c,default_profile,"{entries}"') == 2


def test_label_listing_guard():
    for system in ("sys-one", "a system", "one's system"):
        cmd = f"lslabelvios -r group -m {shlex.quote(system)} -F name,resource"
        recovery.guard_read_only("hmc_run_command", {"cmd": cmd})
        with pytest.raises(recovery.MutatingCallRefused):
            recovery.guard_read_only("hmc_run_command", {"cmd": cmd, "other": True})
        for variant in (
            cmd + " ",
            cmd + " -x",
            cmd + "'",
            cmd.replace("-r group", "-r port"),
            cmd.replace("name,resource", "name"),
            cmd.replace("-m", "--id"),
            cmd + "\n",
            cmd.replace("-F", "-f"),
        ):
            with pytest.raises(recovery.MutatingCallRefused):
                recovery.guard_read_only("hmc_run_command", {"cmd": variant})
