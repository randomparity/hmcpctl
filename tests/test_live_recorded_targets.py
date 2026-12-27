"""ST0 and ST1 record the VIOS and the partition that the media tests use (#2532)."""

import sys
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from live_connection import offline_hmc_config

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import inventory, runner, st42_history
from live_test.arms import connectivity, vmedia

pytestmark = pytest.mark.asyncio
FIRST, SECOND, OURS, NAMESAKE = (
    f"{n}1111111-1111-4111-8111-111111111111" for n in "1234"
)
CONFIG = runner.RunState().config
BLANK = f"{vmedia.BLANK_PREFIX}12345678"
GROUP = CONFIG.vdisk_volume_group_name
st0, st1 = inventory.capture_lpar_baseline, connectivity.inventory_connectivity


@pytest.fixture
def run(monkeypatch):
    """A run and its VIOSs with their volume groups; None is an unreadable list.

    Without a VIOS the reads of the partition fail too.
    """
    vioses, calls = {FIRST: ["rootvg"], SECOND: [GROUP]}, []

    async def call(_state, _client, tool, **kwargs):
        calls.append(tool)
        if tool == "hmc_list_vios":
            return "PASS", [
                {"UUID": uuid, "Resource": {"PartitionID": uuid[0]}} for uuid in vioses
            ]
        if tool == "hmc_list_volume_groups":
            groups = vioses[kwargs["vios_name_or_uuid"]]
            if groups is None:
                return "FAIL", "HTTP 500"
            return "PASS", [{"name": name} for name in groups]
        if tool in {"hmc_get_lpar", "hmc_lpar_summary", "hmc_list_adapters"}:
            if not vioses:
                return "FAIL", "HTTP 500"
            ours = kwargs.get("system_name_or_uuid") == CONFIG.system_name
            return "PASS", {"uuid": OURS if ours else NAMESAKE}
        return "PASS", {}

    monkeypatch.setattr(runner.RunState, "call", call)
    return runner.RunState(), vioses, calls


@pytest.mark.parametrize(
    ("step", "end"), [(st0, "hmc_run_command"), (st1, "hmc_plan_lpar")]
)
@pytest.mark.parametrize(
    ("listed", "recorded", "why"),
    [
        ({FIRST: None}, FIRST, ""),
        ({FIRST: ["rootvg"], SECOND: [GROUP]}, SECOND, ""),
        ({SECOND: [GROUP], FIRST: ["rootvg"]}, SECOND, ""),
        ({FIRST: ["rootvg"], SECOND: ["rootvg"]}, None, GROUP),
        ({FIRST: [GROUP], SECOND: [GROUP]}, None, GROUP),
        ({FIRST: None, SECOND: [GROUP]}, None, "read"),
    ],
)
async def test_step_records_the_targets_of_the_media_tests_or_says_why_not(
    run, step, end, listed, recorded, why
):
    state, vioses, calls = run
    vioses.clear()
    vioses.update(listed)
    await step(None, state)

    number = int(recorded[0]) if recorded else None
    assert (state.artifacts.vios_uuid, state.artifacts.vios_partition_id) == (
        recorded,
        number,
    )
    said = [str(row) for row in state.results if "no VIOS is recorded" in str(row)]
    assert len(said) == bool(why) and all(why in row for row in said)
    assert state.artifacts.lp3_uuid == OURS
    assert NAMESAKE not in str(state.results) + str(state.artifacts.lp3_baseline)
    assert calls[-1] == end


async def test_st0_rows_do_not_depend_on_the_number_of_vioses(run):
    state, vioses, _ = run
    await st0(None, state)
    two = [(row["tool"], row["status"]) for row in state.results]
    assert all(
        st42_history._core_tool(row, group)
        for row in state.results
        for group in ("storage-core", "storage-attach")
    )
    state.results.clear()
    del vioses[FIRST]
    await st0(None, state)
    assert [(row["tool"], row["status"]) for row in state.results] == two


async def test_st0_replaces_a_restored_record_that_names_nothing_left(run):
    state, vioses, _ = run
    saved = state.artifacts
    saved.vios_uuid, saved.lp3_uuid = FIRST, NAMESAKE
    saved.vg_uuid = saved.vdisk_vg_name = saved.vmedia_vg_uuid = "of the first VIOS"
    await st0(None, state)
    assert (saved.vios_uuid, saved.lp3_uuid) == (SECOND, OURS)
    assert (saved.vg_uuid, saved.vdisk_vg_name, saved.vmedia_vg_uuid) == (None,) * 3
    vioses.clear()
    await st0(None, state)
    assert (saved.vios_uuid, saved.lp3_uuid) == (None, None)
    assert "lpars" not in saved.lp3_baseline


@pytest.mark.parametrize(
    ("target", "left", "value", "named"),
    [
        ("vios_uuid", "vmedia_blank_name", BLANK, f"medium {BLANK}"),
        ("vios_uuid", "vmedia_repo_created", True, "a media repository"),
        ("vios_uuid", "vmedia_repo_pending", "rootvg", "a media repository"),
        ("vios_uuid", "storage_disk_name", "hpctl12345678", "disk hpctl12345678"),
        (
            "vios_uuid",
            "storage_volume_group_name",
            "hpvg12345678",
            "group hpvg12345678",
        ),
        ("lp3_uuid", "vmedia_orig_boot_order", ["disk"], "a saved boot order"),
        ("lp3_uuid", "vmedia_powered_on", True, "a power-on"),
    ],
)
async def test_st0_stops_when_something_is_left_on_another_target(
    run, target, left, value, named
):
    state = run[0]
    setattr(state.artifacts, left, value)
    state.artifacts.vios_uuid, state.artifacts.lp3_uuid = SECOND, OURS
    await st0(None, state)

    setattr(state.artifacts, target, FIRST)
    with pytest.raises(
        vmedia.RecordedTargetConflict, match="live_test_recovery"
    ) as stop:
        await st0(None, state)
    message = str(stop.value)
    assert FIRST in message and named in message
    assert "on the file of the run that made it" in message
    assert "only copied the record proves nothing when it is CLEAN" in message
    assert "the earlier run's file" not in message
    by_hand = message.find(f"with UUID {FIRST} by hand")
    assert (by_hand != -1) is (target == "lp3_uuid")
    assert by_hand < message.index("When nothing is left")
    assert getattr(state.artifacts, target) == FIRST


async def test_a_rerun_on_the_same_vios_keeps_the_recorded_volume_groups(run):
    saved = run[0].artifacts
    saved.vios_uuid, saved.storage_disk_name = SECOND, "hpctl12345678"
    saved.vg_uuid, saved.vdisk_vg_name, saved.vmedia_vg_uuid = "a", "b", "c"
    await st0(None, run[0])
    assert saved.vios_uuid == SECOND
    assert (saved.vg_uuid, saved.vdisk_vg_name, saved.vmedia_vg_uuid) == ("a", "b", "c")


@pytest.mark.parametrize(
    ("listed", "why"),
    [
        ({}, "lists no VIOS"),
        ({FIRST: ["rootvg"], SECOND: ["rootvg"]}, "0 of the system's 2 VIOSs"),
        ({FIRST: None, SECOND: [GROUP]}, "volume groups of VIOS 1"),
    ],
)
async def test_the_stop_names_why_no_vios_was_found(run, listed, why):
    state, vioses, _ = run
    vioses.clear()
    vioses.update(listed)
    state.artifacts.vios_uuid = SECOND
    state.artifacts.storage_disk_name = "hpctl12345678"
    with pytest.raises(vmedia.RecordedTargetConflict) as stop:
        await st0(None, state)
    assert "found none (no VIOS is recorded: " in str(stop.value)
    assert why in str(stop.value)


async def test_st1_keeps_a_recorded_vios_and_stops_for_a_lost_partition(run):
    state = run[0]
    state.artifacts.vios_uuid = FIRST
    await st1(None, state)
    assert state.artifacts.vios_uuid == FIRST

    state.artifacts.lp3_uuid, state.artifacts.vmedia_powered_on = None, True
    with pytest.raises(vmedia.RecordedTargetConflict, match="test partition") as stop:
        await st1(None, state)
    assert "with UUID" not in str(stop.value)


async def test_a_rerun_that_st0_stops_leaves_the_earlier_files(
    run, tmp_path, monkeypatch, capsys
):
    async def leave_a_disk(_client, state):
        state.artifacts.storage_disk_name = "hpctl12345678"

    later = AsyncMock(side_effect=leave_a_disk)
    for number in (4, 10, 15):
        monkeypatch.setitem(runner.SUBTASKS, number, later)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "served_client", nullcontext)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    path = "test-results-profiles.json"
    options = {
        "config": CONFIG,
        "hmc_config": offline_hmc_config(),
        "results_path": path,
    }

    await runner.main(group="profiles", **options)
    before = {file: file.read_bytes() for file in tmp_path.iterdir()}
    assert b"hpctl12345678" in before[tmp_path / path]
    later.reset_mock()
    del run[1][SECOND]
    assert await runner.main(group="profiles", **options) == 1
    assert "Nothing was changed" in capsys.readouterr().out
    later.assert_not_awaited()
    assert {file: file.read_bytes() for file in tmp_path.iterdir()} == before


@pytest.mark.parametrize(
    ("group", "number"),
    [(None, 13), (None, 14), (None, 21), ("storage", 40), ("vdisk-resize", 78)],
)
async def test_a_later_step_without_a_recorded_vios_does_nothing(run, group, number):
    state, _, calls = run
    state.group, state.artifacts.lp3_uuid = group, OURS
    await runner.SUBTASKS[number](None, state)
    assert calls == []
    assert {row["status"] for row in state.results} <= {"SKIP", "FAIL"}
    assert "vios" in str(state.results).lower()
