"""The storage live arm (ST0, ST3, ST40; #1348) against a scripted HMC and VIOS."""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from live_connection import offline_hmc_config

from hmcpctl.errors import HMCError

_RUNNER_PATH = Path(__file__).parents[1] / "scripts" / "live_test_runner.py"
sys.path.insert(0, str(_RUNNER_PATH.parent))
from live_test import config as live_config  # noqa: E402
from live_test import observation, runner, st42_history  # noqa: E402
from live_test.arms import storage, storage_lifecycle  # noqa: E402

ABSENT_POOL = UUID("00000000-0000-4000-8000-000000000000")
POOL_GET = f"GET /rest/api/uom/SharedStoragePool/{ABSENT_POOL} failed"
SYSTEM = "sys-A"
LPAR = "sys-A-lp3"
LPAR_UUID = "0000AAAA-0000-4000-8000-000000000003"
CLIENT = f"{LPAR},{LPAR_UUID.lower()},Not Activated,1"
SYSTEM_UUID = "00000000-0000-4000-8000-000000000001"
VIOS = "0000BBBB-0000-4000-8000-000000000002"
VIOS_ID = 1
ROOTVG = "0000BBBB-0000-4000-8000-000000000001"
CONFIGURED_VG = "0000BBBB-0000-4000-8000-000000000002"
POOL_UUID = "0000CCCC-0000-4000-8000-000000000001"
OTHER_CLIENT = "0000cccc-0000-4000-8000-000000000004"
OPERATOR_DISK = ("vhost0/vtscsi0", LPAR_UUID, "VirtualDisk", "op-disk")
VIOS_ROWS = {"3,sys-A-lp3,2"}
LPAR_ROWS = {"2,vios-A,3"}
#: The VIOS slot and client slot of each server adapter a test can map through.
SLOTS = {"vhost0": ("3", "2"), "vhost1": ("5", "4"), "vhost2": ("7", "6")}
MUTATIONS = {
    "hmc_create_virtual_disk",
    "hmc_delete_virtual_disk",
    "hmc_map_storage_to_lpar",
    "hmc_detach_storage_mapping",
    "hmc_attach_disk_to_lpar",
}


def _failure(text: str) -> observation.CallFailure:
    return observation.classify_failure(RuntimeError(text))


def _attach_reply(create: str, storage: str, **other: Any) -> dict[str, Any]:
    """`AttachDiskResult` as the tool returns it."""
    return {
        "workflow_completed": create == storage == "ok",
        "lpar_uuid": LPAR_UUID,
        "dry_run": False,
        "steps": [
            {"step": "create_disk", "status": create, "result": None, "job": None},
            {"step": "storage", "status": storage, "result": None, "job": None},
        ],
        "warnings": [],
        "change_location": None,
        **other,
    }


def _partition(uuid, name, number):
    return {
        "UUID": uuid,
        "Resource": {
            "PartitionID": str(number),
            "PartitionName": name,
            "ManagedSystemUUID": SYSTEM_UUID,
        },
    }


@dataclass
class FakeHMC:
    """A VIOS holding the operator's volume and mapping; knobs inject behaviour."""

    configured_name: str
    volumes: dict[str, int] = field(
        default_factory=lambda: {"op-disk": 102400, "VMLibrary": 10240}
    )
    free_mib: int = 448 * 1024
    mappings: set[tuple[str, str, str, str]] = field(
        default_factory=lambda: {OPERATOR_DISK}
    )
    vios_rows: set[str] = field(default_factory=lambda: set(VIOS_ROWS))
    lpar_rows: set[str] = field(default_factory=lambda: set(LPAR_ROWS))
    client_reads: list[tuple[str, Any]] = field(default_factory=list)
    lose_cleanup_reply: bool = False
    vios_groups: str | None = None
    vg_uuid: str = CONFIGURED_VG
    system_reply: tuple[str, Any] = (
        "PASS",
        {"UUID": SYSTEM_UUID, "Resource": {"SystemName": SYSTEM}},
    )
    second_vios: bool = False
    read_error: Exception | None = None
    unlisted: set[str | None] = field(default_factory=set)
    clusters: list[dict[str, Any]] = field(default_factory=list)
    pools: list[dict[str, Any]] = field(default_factory=list)
    absent_pool: tuple[str, Any] = ("PASS", "")
    listed_pool_failure: observation.CallFailure | None = None
    create_refused: bool = False
    map_fails_leaving_adapter: bool = False
    guarded_delete_allowed: bool = False
    guarded_delete_ignored: bool = False
    guarded_delete_errors: bool = False
    guard_diagnostic: str = ""
    guard_lpar: str = LPAR
    detach_fails: bool = False
    detach_leaves_adapter: bool = False
    attach_map_fails: bool = False
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def snapshot(self) -> tuple[object, ...]:
        return (
            dict(self.volumes),
            self.free_mib,
            set(self.mappings),
            set(self.vios_rows),
            set(self.lpar_rows),
        )

    def _volume_listing(self) -> str:
        rows = "".join(
            f"{name}  jfs2  {size // 512}  {size // 512}  1  open/syncd  N/A\n"
            for name, size in sorted(self.volumes.items())
        )
        return (
            f"{self.configured_name}:\n"
            "LV NAME             TYPE       LPs     PPs     PVs  LV STATE      "
            f"MOUNT POINT\n{rows}"
        )

    def _command(self, cmd: str) -> tuple[str, Any]:
        if cmd == (
            f"lssyscfg -r lpar -m {SYSTEM} --filter lpar_names={LPAR} "
            "-F name,uuid,state,resource_config"
        ):
            return self.client_reads.pop(0) if self.client_reads else ("PASS", CLIENT)
        if "lsvg -lv" in cmd:
            return "PASS", self._volume_listing()
        if cmd.endswith("-c lsvg"):
            listing = self.vios_groups
            return "PASS", listing or f"rootvg\n{self.configured_name}\n"
        rows = self.vios_rows if f"lpar_ids={VIOS_ID}" in cmd else self.lpar_rows
        return "PASS", "\n".join(sorted(rows)) or "No results were found."

    def _create(self, name: str, mib: int) -> tuple[str, Any]:
        if self.create_refused:
            return "FAIL", _failure("HMCError: HTTP 406 not acceptable")
        self.volumes[name] = mib
        self.free_mib -= mib
        return "PASS", {}

    def _delete(self, name: str) -> tuple[str, Any]:
        mapped = any(row[3] == name for row in self.mappings)
        if mapped and self.guarded_delete_errors:
            return "FAIL", _failure("HMCError: POST failed (HTTP 500)")
        if mapped and self.guarded_delete_ignored:
            return "PASS", {}
        if mapped and not self.guarded_delete_allowed:
            from fastmcp.exceptions import ToolError

            return "FAIL", observation.classify_failure(
                ToolError(
                    f"Error calling tool 'hmc_delete_virtual_disk': {self.guard_diagnostic}"
                    f"Cannot delete virtual disk {name!r}: it is mapped to "
                    f"LPAR {self.guard_lpar!r}. Use detach_storage_mapping first to remove the mapping."
                )
            )
        if name not in self.volumes:
            return "FAIL", _failure("HMCError: HTTP 404")
        self.free_mib += self.volumes.pop(name)
        if self.lose_cleanup_reply and any(
            t == "hmc_attach_disk_to_lpar" for t, _ in self.calls
        ):
            return "FAIL", _failure("lost response")
        return "PASS", {}

    def _map(self, name: str) -> tuple[str, Any]:
        self.vios_rows.add("5,sys-A-lp3,4")
        if self.map_fails_leaving_adapter:
            return "FAIL", _failure("HMCError: HTTP 500 REST0269")
        self.lpar_rows.add("4,vios-A,5")
        self.mappings.add(("vhost1/vtscsi1", LPAR_UUID, "VirtualDisk", name))
        return "PASS", {"lpar_uuid": LPAR_UUID, "change_location": {}}

    def _detach(self, mapping_id: str) -> tuple[str, Any]:
        if self.detach_fails:
            return "FAIL", _failure("HMCError: HTTP 500")
        self.mappings = {row for row in self.mappings if row[0] != mapping_id}
        if not self.detach_leaves_adapter:
            self.vios_rows.discard("5,sys-A-lp3,4")
            self.lpar_rows.discard("4,vios-A,5")
        return "PASS", {"mapping_id": mapping_id}

    def _attach(self, name: str, mib: int) -> tuple[str, Any]:
        self._create(name, mib)
        if not self.attach_map_fails:
            self._map(name)
        return "PASS", _attach_reply("ok", "error" if self.attach_map_fails else "ok")

    async def read_all(self, system: str, uuid: str, server_id: int) -> dict[str, Any]:
        """The private read: every backing, including pool units."""
        assert (system, uuid, server_id) == (SYSTEM_UUID, VIOS, VIOS_ID)
        if self.read_error:
            raise self.read_error
        mappings = {}
        for key, client, kind, name in self.mappings:
            server_slot, client_slot = SLOTS[key.partition("/")[0]]
            mappings[key] = {
                "client": client.lower(),
                "kind": kind,
                "name": name,
                "server_slot": server_slot,
                "client_slot": client_slot,
            }
        return {"mappings": mappings, "unmapped": []}

    def _public_mappings(self) -> list[dict[str, Any]]:
        """The public list shows a pool unit like an empty optical drive."""
        return [
            {
                "id": key,
                "lpar_uuid": client,
                "backing_kind": None if kind == "LogicalUnit" else kind,
                "backing_name": None if kind == "LogicalUnit" else name,
            }
            for key, client, kind, name in sorted(self.mappings)
            if key not in self.unlisted
        ]

    async def call(self, _client, tool: str, **kwargs: Any) -> tuple[str, Any]:
        self.calls.append((tool, kwargs))
        if tool == "hmc_list_vios":
            servers = [_partition(VIOS, "vios-A", VIOS_ID)]
            if self.second_vios:
                servers.insert(0, _partition(OTHER_CLIENT, "vios-B", 2))
            return "PASS", {"entries": servers, "unreadable_systems": []}
        if tool == "hmc_get_lpar":
            return "PASS", _partition(LPAR_UUID, LPAR, 3)
        if tool == "hmc_list_lpars":
            assert kwargs == {"system_name_or_uuid": SYSTEM}
            entry = _partition(LPAR_UUID.lower(), LPAR, 3)
            entry["Resource"]["Description"] = "unrelated partition details"
            return "PASS", {
                "entries": [entry],
                "unreadable_systems": [],
            }
        if tool == "hmc_get_system":
            return self.system_reply
        if tool == "hmc_list_volume_groups":
            if kwargs["vios_name_or_uuid"] == OTHER_CLIENT:
                return "PASS", [{"name": "rootvg", "uuid": ROOTVG}]
            return "PASS", [
                {"uuid": ROOTVG, "name": "rootvg", "free_space_gib": 100},
                {
                    "uuid": self.vg_uuid,
                    "name": self.configured_name,
                    "free_space_gib": self.free_mib / 1024,
                    "free_space_diagnostic": None,
                },
            ]
        if tool == "hmc_run_command":
            return self._command(kwargs["cmd"])
        if tool == "hmc_list_storage_mappings":
            return "PASS", self._public_mappings()
        if tool == "hmc_list_clusters":
            return "PASS", self.clusters
        if tool == "hmc_list_shared_storage_pools":
            return "PASS", self.pools
        if tool == "hmc_get_shared_storage_pool":
            listed = [p for p in self.pools if p["UUID"] == kwargs["ssp_uuid"]]
            if listed and self.listed_pool_failure is not None:
                return "FAIL", self.listed_pool_failure
            return ("PASS", listed[0]) if listed else self.absent_pool
        if tool == "hmc_create_virtual_disk":
            return self._create(kwargs["disk_name"], kwargs["capacity_mib"])
        if tool == "hmc_delete_virtual_disk":
            return self._delete(kwargs["disk_name"])
        if tool == "hmc_map_storage_to_lpar":
            return self._map(kwargs["storage_name"])
        if tool == "hmc_detach_storage_mapping":
            return self._detach(kwargs["mapping_id"])
        if tool == "hmc_attach_disk_to_lpar":
            return self._attach(kwargs["disk_name"], kwargs["capacity_mib"])
        return "PASS", {}


@pytest.fixture
def arm(monkeypatch):
    """A fresh storage-arm run state on synthetic names, and the HMC it talks to."""
    config = replace(
        live_config.LiveTestConfig(),
        system_name=SYSTEM,
        lp3_name=LPAR,
        protected_lpar_names=("vios-A",),
    )
    state = runner.RunState(config=config, group="storage")
    hmc = FakeHMC(configured_name=config.vdisk_volume_group_name)
    monkeypatch.setattr(runner.RunState, "call", hmc.call)
    monkeypatch.setattr(storage_lifecycle.network_mappings, "read_all", hmc.read_all)
    return state, hmc


async def _run(state, *subtasks: int) -> None:
    for number in subtasks:
        await runner.SUBTASKS[number](None, state)


def _observations(state) -> dict[str, list[dict[str, Any]]]:
    seen: dict[str, list[dict[str, Any]]] = {}
    for row in state.observations:
        seen.setdefault(row["operation"], []).append(row["observation"])
    return seen


def _change_replies(monkeypatch, hmc, change) -> None:
    """Let *change* rewrite the data of each reply."""

    async def call(_state, client, tool, **kwargs):
        status, data = await hmc.call(client, tool, **kwargs)
        return status, change(tool, data)

    monkeypatch.setattr(runner.RunState, "call", call)


def _held(state, operation: str) -> list[str]:
    (only,) = _observations(state)[operation]
    return only["assertions"]


def _manual(state) -> list[dict[str, Any]]:
    return [r for r in state.results if "MANUAL RECOVERY" in str(r.get("note", ""))]


def _mutations(hmc) -> list[str]:
    return [tool for tool, _ in hmc.calls if tool in MUTATIONS]


# ---------------------------------------------------------------------------
# The whole arm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_arm_round_trips_two_disks_and_leaves_the_vios_as_found(arm):
    state, hmc = arm
    before = hmc.snapshot()

    await _run(state, *runner.SUBTASK_GROUPS["storage"])

    assert hmc.snapshot() == before
    observations = _observations(state)
    for operation in (
        "storage.list_volume_groups",
        "cluster.get_pool",
        "storage.create_disk",
        "storage.map",
        "storage.detach_mapping",
        "storage.delete_disk",
        "storage.attach_disk",
    ):
        assert [o["result"] for o in observations[operation]] == ["passed"], operation
    # Empty feeds prove no entry shape, so they never promote.
    assert "cluster.list" not in observations
    assert "cluster.list_pools" not in observations
    assert "refused-while-mapped" in _held(state, "storage.delete_disk")
    assert "volume-survives" in _held(state, "storage.detach_mapping")
    assert state.artifacts.storage_disk_name is None
    assert _manual(state) == []
    assert _mutations(hmc) == [
        "hmc_create_virtual_disk",
        "hmc_map_storage_to_lpar",
        "hmc_delete_virtual_disk",
        "hmc_detach_storage_mapping",
        "hmc_delete_virtual_disk",
        "hmc_attach_disk_to_lpar",
        "hmc_detach_storage_mapping",
        "hmc_delete_virtual_disk",
    ]


@pytest.mark.asyncio
async def test_the_arm_touches_only_run_named_volumes_and_their_mappings(arm):
    state, hmc = arm

    await _run(state, *runner.SUBTASK_GROUPS["storage"])

    names = {
        kwargs.get("disk_name") or kwargs.get("storage_name")
        for tool, kwargs in hmc.calls
        if tool in MUTATIONS - {"hmc_detach_storage_mapping"}
    }
    assert names and all(storage_lifecycle.is_run_disk_name(n) for n in names)
    detached = {
        kwargs["mapping_id"]
        for tool, kwargs in hmc.calls
        if tool == "hmc_detach_storage_mapping"
    }
    assert detached == {"vhost1/vtscsi1"}


@pytest.mark.asyncio
async def test_st40_runs_only_in_its_own_arm(arm):
    state, hmc = arm
    state.group = "round2"

    await _run(state, 40)

    assert hmc.calls == []
    assert _mutations(hmc) == []
    assert any(r["note"] == "runs only in the storage arm" for r in state.results)


# ---------------------------------------------------------------------------
# Preconditions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_protected_test_partition_is_a_gap(arm):
    state, hmc = arm
    state.config = replace(state.config, protected_lpar_names=(LPAR,))

    await _run(state, 0, 40)

    assert _mutations(hmc) == []
    assert any("protected by operator config" in r["note"] for r in state.results)


@pytest.mark.parametrize(
    "names",
    [
        {"vdisk_volume_group_name": "datavg; rmlv x"},
        {"system_name": "sys A"},
        {"lp3_name": "bad name"},
    ],
)
@pytest.mark.asyncio
async def test_a_name_the_recovery_listing_cannot_carry_is_refused(arm, names):
    state, hmc = arm
    state.config = replace(state.config, **names)

    await _run(state, 0, 40)

    assert _mutations(hmc) == []
    assert not any("lsvg -lv" in str(kwargs) for _, kwargs in hmc.calls)
    with pytest.raises(ValueError):
        storage_lifecycle.volume_listing(SYSTEM, VIOS_ID, "datavg; rmlv x")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        ("FAIL", CLIENT),
        ("PASS", None),
        ("PASS", ""),
        ("PASS", CLIENT + "\n" + CLIENT),
        ("PASS", CLIENT.replace(LPAR, "different")),
        ("PASS", CLIENT.replace("0000aaaa", "0000bbbb")),
        ("PASS", CLIENT.replace("Not Activated", "Running")),
        ("PASS", CLIENT[:-1] + "0"),
        ("PASS", CLIENT[:-2]),
        ("PASS", CLIENT + ",extra"),
        ("PASS", CLIENT + "\n\n"),
        ("PASS", "A" * 4097),
        ("PASS", CLIENT + "\n[stderr]\nwarning"),
    ],
)
async def test_client_refusal(arm, reply):
    state, hmc = arm
    hmc.client_reads = [reply]
    await _run(state, 0, 40)
    assert not _mutations(hmc)
    assert any(
        r["status"] == "SKIP" and "resource_config" in r["note"] for r in state.results
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "lost",
        "failed",
        "cleanup",
        "pending",
        "incomplete",
        "detach",
        "retry",
        "unproven",
    ],
)
async def test_full_storage_boundary(arm, case, monkeypatch, tmp_path):
    state, hmc = arm
    hmc.detach_fails = case == "detach"
    if case in {"lost", "retry"}:
        hmc.client_reads = [("PASS", CLIENT + "\r\n"), ("PASS", CLIENT[:-1] + "0")]
    hmc.attach_map_fails = case == "failed"
    hmc.lose_cleanup_reply = case == "cleanup"
    if case == "unproven":
        attach = hmc._attach
        hmc._attach = lambda *args: (
            attach(*args) and ("PASS", _attach_reply("error", "skipped"))
        )

    async def disk(client, run):
        await storage_lifecycle.exercise_disk_lifecycle(client, run)
        if case == "pending":
            run.artifacts.storage_disk_name = "hpctl12345678"
        if case == "incomplete":
            run.results[:] = [
                r for r in run.results if r["tool"] != "hmc_attach_disk_to_lpar"
            ]

    group = AsyncMock()
    monkeypatch.setitem(runner.SUBTASKS, 40, disk)
    monkeypatch.setitem(runner.SUBTASKS, 42, group)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "served_client", nullcontext)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    report = tmp_path / "test-results-storage.json"
    await runner.main(
        group="storage",
        config=state.config,
        hmc_config=offline_hmc_config(),
        results_path=str(report),
    )
    assert group.await_count == (1 if case == "success" else 0)
    result = json.loads(report.read_text())
    rows = result["results"]
    if case != "success":
        assert any(r["subtask"] == 42 and r["status"] == "SKIP" for r in rows)
    if case == "retry":
        await _retry_without_identity(state, hmc, report, monkeypatch)
    elif case in {"lost", "detach"}:
        await _recover_storage(hmc, report, case, monkeypatch)
    elif case != "success":
        assert st42_history.kind(report, result) == "legacy-skip"
    if case == "unproven":
        saved = result["artifacts"]["storage_disk_name"]
        assert saved in hmc.volumes
        await _recover_storage(hmc, report, case, monkeypatch)
        assert not _mutations(hmc)
    if case == "pending":
        _reject_contradictions(report, result)
    if case == "cleanup":
        assert sum(r["subtask"] == 40 and r["result"] == "passed" for r in rows) == 5
        assert any(r["subtask"] == 40 and r["status"] == "FAIL" for r in rows)
        assert result["artifacts"]["storage_disk_name"] is None


async def _recover_storage(hmc, report, case, monkeypatch):
    import live_test_recovery as recovery

    assert "hmc_create_virtual_disk" in _mutations(hmc)
    assert ("hmc_attach_disk_to_lpar" in _mutations(hmc)) is (case == "unproven")
    monkeypatch.setattr(runner, "_bootstrap_config", offline_hmc_config)
    hmc.calls.clear()
    code = await asyncio.to_thread(recovery.main, ["--results", str(report)])
    assert any("lsvg -lv" in str(args) for _, args in hmc.calls)
    assert any("lshwres" in str(args) for _, args in hmc.calls)
    assert {
        args.get("lpar_name_or_uuid")
        for t, args in hmc.calls
        if t == "hmc_list_storage_mappings"
    } == {None, LPAR}
    assert code == (1 if case in {"detach", "unproven"} else 0)


async def _retry_without_identity(state, hmc, report, monkeypatch):
    async def failed_refresh(_state, client, tool, **kwargs):
        if tool == "hmc_get_lpar":
            return "FAIL", _failure("identity unavailable")
        return await hmc.call(client, tool, **kwargs)

    assert json.loads(report.read_text())["artifacts"]["lp3_uuid"] == LPAR_UUID
    monkeypatch.setattr(runner.RunState, "call", failed_refresh)
    hmc.calls.clear()
    await runner.main(
        group="storage",
        config=state.config,
        hmc_config=offline_hmc_config(),
        results_path=str(report),
    )
    assert not _mutations(hmc)
    assert json.loads(report.read_text())["artifacts"]["lp3_uuid"] is None


def _reject_contradictions(report, result):
    for conflict in (
        {"storage_disk_name": None},
        {"st42_checkpoint": {"phase": "create"}},
        {"storage_volume_group_name": "hpvg12345678"},
    ):
        with pytest.raises(ValueError):
            st42_history.kind(
                report, result | {"artifacts": result["artifacts"] | conflict}
            )
    rows = result["results"]
    clean = result | {"artifacts": result["artifacts"] | {"storage_disk_name": None}}
    for label, wrong in (
        ("hmc_run_command (client)", "passed"),
        ("hmc_attach_disk_to_lpar", "observed"),
    ):
        altered = [r | {"result": wrong} if r["tool"] == label else r for r in rows]
        with pytest.raises(ValueError):
            st42_history.kind(report, clean | {"results": altered})
    misplaced = next(r for r in rows if r["tool"] == "hmc_attach_disk_to_lpar")
    with pytest.raises(ValueError):
        st42_history.kind(
            report, result | {"results": [misplaced | {"subtask": 0}, *rows]}
        )
    skip = rows[-1]
    counts = {"native_storage_dispatches": {"PUT": 1, "POST": 0, "DELETE": 0}}
    with pytest.raises(ValueError):
        st42_history.kind(report, result | {"results": [*rows[:-1], skip | counts]})
    for number, tool in (
        (42, "hmc_create_volume_group"),
        (40, "hmc_run_command (scratch group cleanup)"),
        (40, "scratch disk reservation"),
        (40, "ST42 native storage dispatches"),
    ):
        activity = rows[-2] | {"tool": tool, "subtask": number, "result": "observed"}
        with pytest.raises(ValueError):
            st42_history.kind(
                report, result | {"results": [*rows[:-1], activity, skip]}
            )


@pytest.mark.asyncio
async def test_too_little_free_space_creates_nothing(arm):
    state, hmc = arm
    hmc.free_mib = 512

    await _run(state, 0, 40)

    assert _mutations(hmc) == []
    assert any("MiB free in the volume group" in r["note"] for r in state.results)


DIRECT_WRITES = [
    "hmc_create_virtual_disk",
    "hmc_map_storage_to_lpar",
    "hmc_delete_virtual_disk",
    "hmc_detach_storage_mapping",
    "hmc_delete_virtual_disk",
]
WRITES_BEFORE = {1: [], 2: DIRECT_WRITES}


def _other_client(hmc, *, kind="VirtualDisk", name="other-disk"):
    hmc.mappings.add(("vhost2/vtscsi2", OTHER_CLIENT, kind, name))
    hmc.vios_rows.add("7,other-lpar,6")


def _publicly_named(hmc, name):
    """Only the public list gives another client's disk this name."""
    _other_client(hmc)
    public = hmc._public_mappings
    hmc._public_mappings = lambda: [
        row | {"backing_name": name} if row["lpar_uuid"] == OTHER_CLIENT else row
        for row in public()
    ]


def _before_cycle(monkeypatch, hmc, cycle, edit):
    """Change the VIOS just before the numbered cycle reads its baseline."""
    baseline, cycles = storage_lifecycle._Scenario.baseline, []

    async def edited(scenario):
        cycles.append(scenario)
        if len(cycles) == cycle:
            edit(hmc)
        return await baseline(scenario)

    monkeypatch.setattr(storage_lifecycle._Scenario, "baseline", edited)


def _assert_stopped(state, hmc, cycle, reason):
    assert _mutations(hmc) == WRITES_BEFORE[cycle]
    assert state.artifacts.storage_disk_name is None
    assert [reason in r["note"] for r in state.results if r["status"] == "SKIP"] == [
        True
    ]
    assert not storage_lifecycle.disk_lifecycle_complete(state.results, None)


def _listing(hmc, old, new):
    text = hmc._volume_listing().replace(old, new)
    hmc._volume_listing = lambda: text


UNSAFE = {
    "wrong group listing": (
        lambda h: _listing(h, f"{h.configured_name}:", "othervg:"),
        "baseline volumes",
    ),
    "unreadable volume row": (
        lambda h: _listing(h, "VMLibrary  jfs2", "VMLibrary"),
        "baseline volumes",
    ),
    "group replaced": (lambda h: setattr(h, "vg_uuid", ROOTVG), "another UUID"),
    "group without a UUID": (
        lambda h: setattr(h, "vg_uuid", "vg-cfg"),
        "cannot read the free space",
    ),
    "too little space": (lambda h: setattr(h, "free_mib", 512), "MiB free"),
    "refused mapping read": (
        lambda h: setattr(h, "read_error", HMCError("conflict")),
        "read of every VIOS mapping",
    ),
    "failed mapping read": (
        lambda h: setattr(h, "read_error", OSError("timed out")),
        "read of every VIOS mapping",
    ),
    "unusable mapping read settings": (
        lambda h: setattr(h, "read_error", ValueError("bad setting")),
        "read of every VIOS mapping",
    ),
    "mapping missing from the public list": (
        lambda h: h.unlisted.add(OPERATOR_DISK[0]),
        "do not agree",
    ),
    "unreadable adapter row": (
        lambda h: h.vios_rows.add("[stderr]"),
        "do not agree",
    ),
    "repeated adapter slot": (
        lambda h: h.vios_rows.add("3,sys-A-lp3,9"),
        "do not agree",
    ),
    "no adapter for a mapping": (lambda h: h.vios_rows.clear(), "do not agree"),
    "adapter with another client slot": (
        lambda h: setattr(h, "vios_rows", {"3,sys-A-lp3,9"}),
        "do not agree",
    ),
    "adapter open to any client": (
        lambda h: setattr(h, "vios_rows", {"3,,any"}),
        "do not agree",
    ),
    "test partition's adapter names another": (
        lambda h: setattr(h, "vios_rows", {"3,other-lpar,2"}),
        "do not agree",
    ),
    "another client's adapter names the test partition": (
        lambda h: (
            (_other_client(h), h.vios_rows.add("7,sys-A-lp3,6"))
            and h.vios_rows.discard("7,other-lpar,6")
        ),
        "do not agree",
    ),
    "no client end": (lambda h: h.lpar_rows.clear(), "do not agree"),
    "ineligible client": (
        lambda h: h.client_reads.append(("PASS", CLIENT[:-1] + "0")),
        "resource_config",
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle", [1, 2])
@pytest.mark.parametrize("case", UNSAFE)
async def test_unsafe_evidence_stops_a_cycle_before_its_first_write(
    arm, monkeypatch, case, cycle
):
    state, hmc = arm
    edit, reason = UNSAFE[case]
    _before_cycle(monkeypatch, hmc, cycle, edit)

    await _run(state, 0, 3, 40)

    _assert_stopped(state, hmc, cycle, reason)


@pytest.mark.asyncio
@pytest.mark.parametrize("cycle", [1, 2])
@pytest.mark.parametrize(
    "use",
    [
        lambda h, name: h.volumes.update({name: 1024}),
        lambda h, name: _other_client(h, name=name),
        lambda h, name: _other_client(h, kind="LogicalUnit", name=name),
        lambda h, name: _publicly_named(h, name),
    ],
    ids=["volume", "mapped disk", "pool unit", "public list only"],
)
async def test_a_used_name_is_neither_saved_nor_created(arm, monkeypatch, use, cycle):
    state, hmc = arm
    used = "hpctl0000000b"
    use(hmc, used)
    tokens = iter(["0000000a", "0000000b"][2 - cycle :])
    monkeypatch.setattr(storage_lifecycle.secrets, "token_hex", lambda _n: next(tokens))
    before = hmc.snapshot()

    await _run(state, 0, 40)

    _assert_stopped(state, hmc, cycle, f"{used} is already in use")
    assert hmc.snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [
        lambda h: h.volumes.update({"new-disk": 1024}),
        lambda h: setattr(h, "free_mib", h.free_mib - 1024),
        _other_client,
        lambda h: h.vios_rows.add("9,other-lpar,8"),
        lambda h: h.lpar_rows.add("9,vios-B,8"),
    ],
    ids=["volume", "free space", "mapping", "VIOS adapter", "client adapter"],
)
async def test_a_changed_attach_baseline_stops_the_second_create(
    arm, monkeypatch, edit
):
    state, hmc = arm
    _before_cycle(monkeypatch, hmc, 2, edit)

    await _run(state, 0, 40)

    _assert_stopped(state, hmc, 2, "changed since the first cycle")


@pytest.mark.asyncio
async def test_other_clients_and_leftover_adapters_do_not_stop_a_clean_run(arm):
    state, hmc = arm
    _other_client(hmc, kind="LogicalUnit", name="pool-unit")
    hmc.vios_rows |= {"9,gone-lpar,8", "11,,any"}
    public = hmc._public_mappings
    hmc._public_mappings = lambda: [
        *public(),
        dict.fromkeys(("id", "lpar_uuid", "backing_kind", "backing_name")),
    ]
    before = hmc.snapshot()

    await _run(state, 0, 40)

    assert hmc.snapshot() == before
    assert storage_lifecycle.disk_lifecycle_complete(state.results, None)
    assert _mutations(hmc).count("hmc_create_virtual_disk") == 1
    assert _mutations(hmc).count("hmc_attach_disk_to_lpar") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_a_saved_disk_name_blocks_every_request(arm, listed):
    state, hmc = arm
    if listed:
        hmc.volumes["hpctl0a1b2c3d"] = 1024
    await _run(state, 0)
    state.artifacts.storage_disk_name = "hpctl0a1b2c3d"
    hmc.calls.clear()

    await _run(state, 40)

    assert hmc.calls == []
    assert state.artifacts.storage_disk_name == "hpctl0a1b2c3d"
    note = state.results[-1]["note"]
    assert "hpctl0a1b2c3d" in note and "inspect only" in note
    assert "delete" not in note and "remove" not in note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("system_uuid", "sys-A"),
        ("vios_uuid", "vios-A"),
        ("lp3_uuid", "lp3"),
        ("vios_partition_id", 0),
    ],
)
async def test_an_unusable_saved_identity_stops_before_any_read(arm, name, value):
    state, hmc = arm
    await _run(state, 0)
    state.artifacts.system_uuid = SYSTEM_UUID
    setattr(state.artifacts, name, value)
    hmc.calls.clear()

    await _run(state, 40)

    assert hmc.calls == []
    assert state.results[-1]["status"] == "SKIP"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [("FAIL", None), ("PASS", None), ("PASS", {})])
async def test_an_unknown_system_uuid_creates_nothing(arm, reply):
    state, hmc = arm
    hmc.system_reply = reply

    await _run(state, 0, 40)

    _assert_stopped(state, hmc, 1, "hmc_get_system did not return")
    assert [t for t, _ in hmc.calls].count("hmc_get_system") == 1


@pytest.mark.asyncio
async def test_each_disk_is_saved_before_it_is_requested(arm, monkeypatch):
    state, hmc = arm
    written, requested = [], []
    state.checkpoint = lambda: written.append(state.artifacts.storage_disk_name)

    async def spy(_state, _client, tool, **kwargs):
        if tool in {"hmc_create_virtual_disk", "hmc_attach_disk_to_lpar"}:
            requested.append(kwargs["disk_name"])
            assert written == requested
        return await hmc.call(_client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", spy)
    await _run(state, 0, 40)

    assert len(set(requested)) == 2


# ---------------------------------------------------------------------------
# Failures stay failures, and residue stops the arm
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_refused_create_is_a_failed_observation_not_a_skip(arm):
    """Round2 ST14 declared this 406 expected; ST40 never does."""
    state, hmc = arm

    hmc.create_refused = True
    await _run(state, 0, 40)

    (create,) = _observations(state)["storage.create_disk"]
    assert create["result"] == "failed"
    assert "create-accepted" not in create["assertions"]
    assert create["cleanup"] == "passed"
    assert _mutations(hmc) == ["hmc_create_virtual_disk"]
    assert state.artifacts.storage_disk_name is None


@pytest.mark.asyncio
async def test_a_failed_map_that_leaves_an_adapter_is_reported_and_stops_attach(arm):
    state, hmc = arm
    hmc.map_fails_leaving_adapter = True

    await _run(state, 0, 40)

    assert "mapping-listed" not in _held(state, "storage.map")
    assert _observations(state)["storage.map"][0]["result"] == "failed"
    (note,) = [r["note"] for r in _manual(state) if "vSCSI adapters" in r["note"]]
    assert "inspect only: lshwres" in note and "chhwres" not in note
    # The unmapped volume is still removed; the adapter is the operator's to clear.
    assert state.artifacts.storage_disk_name is None
    assert set(hmc.volumes) == {"op-disk", "VMLibrary"}
    assert _mutations(hmc) == [
        "hmc_create_virtual_disk",
        "hmc_map_storage_to_lpar",
        "hmc_delete_virtual_disk",
    ]
    assert "refused-while-mapped" not in str(
        _observations(state)["storage.delete_disk"]
    )
    assert "storage.attach_disk" not in _observations(state)


@pytest.mark.asyncio
async def test_a_guarded_delete_that_goes_through_stops_the_scenario(arm):
    state, hmc = arm
    hmc.guarded_delete_allowed = True

    await _run(state, 0, 40)

    assert any("was not refused" in r["note"] for r in _manual(state))
    assert "hmc_detach_storage_mapping" not in _mutations(hmc)
    observations = _observations(state)
    (delete,) = observations["storage.delete_disk"]
    assert delete["result"] == "failed" and delete["cleanup"] == "failed"
    assert observations["storage.map"][0]["cleanup"] == "failed"
    assert observations["storage.create_disk"][0]["cleanup"] == "failed"


@pytest.mark.asyncio
async def test_a_guarded_delete_accepted_without_effect_is_not_a_refusal(arm):
    state, hmc = arm
    hmc.guarded_delete_ignored = True

    await _run(state, 0, 40)

    (delete,) = _observations(state)["storage.delete_disk"]
    assert delete["result"] == "failed"
    assert "refused-while-mapped" not in delete["assertions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("diagnostic", ["GET failed (HTTP 500): ", "mixed message: "])
async def test_quoted_mapped_disk_refusal_fails(arm, diagnostic):
    state, hmc = arm
    hmc.guard_diagnostic = diagnostic
    await _run(state, 0, 40)
    assert "refused-while-mapped" not in _held(state, "storage.delete_disk")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [LPAR_UUID, LPAR_UUID.lower(), SYSTEM_UUID])
async def test_mapped_disk_guard_must_name_the_mapped_partition(arm, target):
    state, hmc = arm
    hmc.guard_lpar = f"https://hmc.example.test/rest/api/uom/LogicalPartition/{target}"
    await _run(state, 0, 40)
    assert ("refused-while-mapped" in _held(state, "storage.delete_disk")) == (
        target != SYSTEM_UUID
    )


@pytest.mark.asyncio
async def test_only_the_guards_own_refusal_counts_as_refused(arm):
    """An HMC error while the volume is mapped would hide a guard that missed it."""
    state, hmc = arm
    hmc.guarded_delete_errors = True

    await _run(state, 0, 40)

    assert "refused-while-mapped" not in _held(state, "storage.delete_disk")


@pytest.mark.asyncio
async def test_an_unreadable_listing_after_the_guarded_delete_is_not_a_guard_miss(
    arm, monkeypatch
):
    state, hmc = arm
    listing = hmc._volume_listing

    def flaky():
        # Unreadable from the guarded delete on.
        return None if "hmc_delete_virtual_disk" in _mutations(hmc) else listing()

    monkeypatch.setattr(hmc, "_volume_listing", flaky)
    await _run(state, 0, 40)

    assert "storage.delete_disk" not in _observations(state)
    assert any(
        "cannot confirm whether the guarded" in r["note"] for r in _manual(state)
    )
    assert "hmc_detach_storage_mapping" not in _mutations(hmc)


@pytest.mark.asyncio
async def test_a_failed_detach_never_deletes_the_mapped_volume(arm):
    state, hmc = arm
    hmc.detach_fails = True

    await _run(state, 0, 40)

    (detach,) = _observations(state)["storage.detach_mapping"]
    assert detach["result"] == "failed"
    assert "mapping-absent" not in detach["assertions"]
    assert _mutations(hmc).count("hmc_delete_virtual_disk") == 1  # the guarded one
    assert any("may still be mapped" in r["note"] for r in _manual(state))
    assert state.artifacts.storage_disk_name is not None


@pytest.mark.asyncio
async def test_a_detach_that_leaves_the_adapter_pair_fails_its_compare(arm):
    state, hmc = arm
    hmc.detach_leaves_adapter = True

    await _run(state, 0, 40)

    held = _held(state, "storage.detach_mapping")
    assert "mapping-absent" in held
    assert "adapters-equal-baseline" not in held
    assert _observations(state)["storage.map"][0]["cleanup"] == "failed"
    assert _mutations(hmc) == DIRECT_WRITES
    tools = [row["tool"] for row in state.results]
    assert tools.count("hmc_list_volume_groups (baseline)") == 1


def _after_call(monkeypatch, hmc, moment, edit):
    """Edit the VIOS straight after the nth call of a tool; a returned reply replaces it."""
    tool, nth = moment
    seen = []

    async def call(state, client, name, **kwargs):
        reply = await hmc.call(client, name, **kwargs)
        seen.append(name)
        if name == tool and seen.count(tool) == nth:
            return edit(hmc, state.artifacts.storage_disk_name) or reply
        return reply

    monkeypatch.setattr(runner.RunState, "call", call)


def _failed(*_):
    return "FAIL", _failure("lost response")


def _set(**values):
    return lambda hmc, _name: vars(hmc).update(values)


def _free(change):
    return lambda hmc, _name: setattr(hmc, "free_mib", hmc.free_mib + change)


def _drop(volume=None, reply=None):
    """Remove a volume, by default the run's disk."""
    return lambda hmc, name: hmc.volumes.pop(volume or name) and reply


def _add(volume=None):
    return lambda hmc, name: hmc.volumes.update({volume or name: 1024})


def _once(method, change):
    """Change only the next reply of one listing."""

    def edit(hmc, name):
        whole = getattr(hmc, method)

        def reply():
            setattr(hmc, method, whole)
            return change(whole(), name)

        setattr(hmc, method, reply)

    return edit


def _uncreate(reply=None, **values):
    """Every recorded read after the create looks like the baseline."""

    def edit(hmc, name):
        hmc._delete(name)
        vars(hmc).update(values)
        return reply

    return edit


def _partial_row(rows, name):
    """The HMC names the disk's client and backing, but not the mapping."""
    ours = {"lpar_uuid": LPAR_UUID, "backing_kind": "VirtualDisk", "backing_name": name}
    return [*(row for row in rows if row["backing_name"] != name), {"id": None, **ours}]


def _on_other_client(rows, name):
    return [
        row | {"lpar_uuid": OTHER_CLIENT} if row["backing_name"] == name else row
        for row in rows
    ]


def _less_free_space(hmc, _name):
    group = {"uuid": CONFIGURED_VG, "name": hmc.configured_name, "free_space_gib": 1}
    return "PASS", [group]


def _no_adapter_reads(hmc, _name):
    command = hmc._command
    hmc._command = lambda cmd: _failed() if "lshwres" in cmd else command(cmd)


def _without_disk(text, name):
    return "".join(ln for ln in text.splitlines(True) if not ln.startswith(name))


def _with_disk(text, name):
    return f"{text}{name}  jfs2  2  2  1  closed/syncd  N/A\n"


def _unmap(hmc, _name, reply=None):
    hmc._detach("vhost1/vtscsi1")
    return reply


def _other_uuid():
    return f"/rest/api/uom/LogicalPartition/{OTHER_CLIENT}"


CREATED = ("hmc_create_virtual_disk", 1)
MAPPED = ("hmc_map_storage_to_lpar", 1)
GUARDED = ("hmc_delete_virtual_disk", 1)
DETACHED = ("hmc_detach_storage_mapping", 1)
DELETED = ("hmc_delete_virtual_disk", 2)
#: The last recorded read, before the private one.
READ_BACK = ("hmc_list_volume_groups", 3)
_NO_ROWS = _once("_public_mappings", lambda _rows, _name: [])
_PARTIAL = _once("_public_mappings", _partial_row)
_OFFLINE = _set(read_error=OSError("timed out"))
#: Case: when to act, the edit, the writes sent, and whether the disk is left "in" the
#: group and "mapped".
UNPROVEN = {
    "refused create, name listed": (CREATED, _failed, 1, "in"),
    "refused create, less free space": (CREATED, _drop(reply=_failed()), 1, ""),
    "created outside the group": (CREATED, _drop(), 1, ""),
    "accepted create, nothing changed": (CREATED, _uncreate(), 1, ""),
    "refused create, unreadable mappings": (
        CREATED,
        _uncreate(_failed(), read_error=OSError("timed out")),
        1,
        "",
    ),
    "listing of another group": (
        CREATED,
        lambda h, _: _listing(h, f"{h.configured_name}:", "othervg:"),
        1,
        "in",
    ),
    "group replaced": (CREATED, _set(vg_uuid=ROOTVG), 1, "in"),
    "free space unchanged": (CREATED, _free(1024), 1, "in"),
    "free space fell too far": (CREATED, _free(-512), 1, "in"),
    "earlier volume gone": (CREATED, _drop("VMLibrary"), 1, "in"),
    "map accepted, not listed": (MAPPED, _unmap, 2, "in"),
    "failed map, mapping listed": (MAPPED, _failed, 2, "in mapped"),
    "failed map, earlier mapping missing once": (
        MAPPED,
        lambda *a: _unmap(*a) or _NO_ROWS(*a) or _failed(),
        2,
        "in",
    ),
    "map listed for another client": (
        MAPPED,
        _once("_public_mappings", _on_other_client),
        2,
        "in mapped",
    ),
    "earlier mapping missing once after the map": (
        MAPPED,
        _once(
            "_public_mappings",
            lambda rows, name: [r for r in rows if r["backing_name"] == name],
        ),
        2,
        "in mapped",
    ),
    "map listed without its ID": (
        MAPPED,
        lambda *a: _unmap(*a) or _PARTIAL(*a),
        2,
        "in",
    ),
    "failed map listed without its ID": (
        MAPPED,
        lambda *a: _unmap(*a) or _PARTIAL(*a) or _failed(),
        2,
        "in",
    ),
    "failed map, unreadable adapters": (
        MAPPED,
        lambda *a: _unmap(*a) or _no_adapter_reads(*a) or _failed(),
        2,
        "in",
    ),
    "mapped to a second client": (
        MAPPED,
        lambda h, name: _other_client(h, name=name),
        2,
        "in mapped",
    ),
    "refusal names another partition": (
        MAPPED,
        _set(guard_lpar="other-lpar"),
        3,
        "in mapped",
    ),
    "refusal names another UUID": (
        MAPPED,
        _set(guard_lpar=_other_uuid()),
        3,
        "in mapped",
    ),
    "unreadable refusal": (MAPPED, _set(guard_diagnostic="GET: "), 3, "in mapped"),
    "disk missing once after the refusal": (
        GUARDED,
        _once("_volume_listing", _without_disk),
        3,
        "in mapped",
    ),
    "failed guarded delete": (GUARDED, _failed, 3, "in mapped"),
    "failed detach": (GUARDED, _set(detach_fails=True), 4, "in mapped"),
    "lost detach reply": (DETACHED, _failed, 4, "in"),
    "remapped during the detach": (
        DETACHED,
        lambda h, name: _other_client(h, name=name),
        4,
        "in mapped",
    ),
    "another mapping missing once after the detach": (
        DETACHED,
        _NO_ROWS,
        4,
        "in",
    ),
    "disk missing once after the detach": (
        DETACHED,
        _once("_volume_listing", _without_disk),
        4,
        "in",
    ),
    "disk listed without a mapping ID after the detach": (DETACHED, _PARTIAL, 4, "in"),
    "unreadable adapters after the detach": (DETACHED, _no_adapter_reads, 4, "in"),
    "VIOS adapter gone after the detach": (
        DETACHED,
        lambda h, _: h.vios_rows.clear(),
        4,
        "in",
    ),
    "client adapter gone after the detach": (
        DETACHED,
        lambda h, _: h.lpar_rows.clear(),
        4,
        "in",
    ),
    "unreadable mappings before the last delete": (DETACHED, _OFFLINE, 4, "in"),
    "new volume before the last delete": (DETACHED, _add("new-disk"), 4, "in"),
    "last delete without effect": (DELETED, _add(), 5, "in"),
    "disk reappears": (READ_BACK, _add(), 5, "in"),
    "mapping reappears": (
        READ_BACK,
        lambda h, name: h._map(name) and None,
        5,
        "mapped",
    ),
    # Only the recorded listing still shows the disk; every later read is as before.
    "disk listed once after the last delete": (
        DELETED,
        _once("_volume_listing", _with_disk),
        5,
        "",
    ),
    "unreadable mappings after the last delete": (READ_BACK, _OFFLINE, 5, ""),
    "partial listing after the last delete": (
        READ_BACK,
        _once("_volume_listing", lambda text, _name: f"{text}[stderr]\n"),
        5,
        "",
    ),
    "group replaced after the last delete": (DELETED, _set(vg_uuid=ROOTVG), 5, ""),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", UNPROVEN)
async def test_the_first_cycle_stops_without_proof(arm, monkeypatch, case):
    state, hmc = arm
    moment, edit, writes, left = UNPROVEN[case]
    _after_call(monkeypatch, hmc, moment, edit)

    await _run(state, 0, 40)

    assert _mutations(hmc) == DIRECT_WRITES[:writes]
    name = state.artifacts.storage_disk_name
    assert storage_lifecycle.is_run_disk_name(name)
    assert (name in hmc.volumes) is ("in" in left)
    assert any(row[3] == name for row in hmc.mappings) is ("mapped" in left)
    assert not storage_lifecycle.disk_lifecycle_complete(state.results, None)
    (create,) = _observations(state)["storage.create_disk"]
    assert create["cleanup"] == "failed"
    notes = [row["note"] for row in _manual(state)]
    assert any(name in note for note in notes)
    assert all("inspect only" in note for note in notes)
    assert not any(cmd in str(notes) for cmd in ("hmcpctl storage", "chhwres"))


ATTACHED = ("hmc_attach_disk_to_lpar", 1)
ATTACH_DETACHED = ("hmc_detach_storage_mapping", 2)
ATTACH_DELETED = ("hmc_delete_virtual_disk", 3)
#: The last recorded read of the attach cycle, before the private one.
ATTACH_READ_BACK = ("hmc_list_volume_groups", 5)
ATTACH_WRITES = [
    *DIRECT_WRITES,
    "hmc_attach_disk_to_lpar",
    "hmc_detach_storage_mapping",
    "hmc_delete_virtual_disk",
]


def _reply(*steps, **other):
    return lambda *_: ("PASS", _attach_reply(*steps, **other))


def _unmapped(then=None):
    """The map failed and left nothing; *then* changes something else."""

    def edit(hmc, name):
        _unmap(hmc, name)
        if then:
            then(hmc, name)
        return "PASS", _attach_reply("ok", "error")

    return edit


def _swapped(*_):
    steps = _attach_reply("ok", "ok")["steps"][::-1]
    return "PASS", _attach_reply("ok", "ok", steps=steps)


#: Like UNPROVEN, for the attach cycle.
ATTACH_UNPROVEN = {
    "failed request": (ATTACHED, _failed, 6, "in mapped"),
    "failed request, disk listed": (
        ATTACHED,
        lambda *a: _unmap(*a, _failed()),
        6,
        "in",
    ),
    "failed create step, disk listed": (
        ATTACHED,
        lambda *a: _unmap(*a, _reply("error", "skipped")()),
        6,
        "in",
    ),
    "failed create step, disk mapped": (
        ATTACHED,
        _reply("error", "skipped"),
        6,
        "in mapped",
    ),
    "failed create step, nothing changed": (
        ATTACHED,
        lambda *a: _unmap(*a) or _uncreate(_reply("error", "skipped")())(*a),
        6,
        "",
    ),
    "steps out of order": (ATTACHED, _swapped, 6, "in mapped"),
    "one step": (
        ATTACHED,
        _reply("ok", "ok", steps=_attach_reply("ok", "ok")["steps"][:1]),
        6,
        "in mapped",
    ),
    "no steps": (ATTACHED, _reply("ok", "ok", steps=None), 6, "in mapped"),
    "completed with a failed map": (
        ATTACHED,
        _reply("ok", "error", workflow_completed=True),
        6,
        "in mapped",
    ),
    "not completed with both steps ok": (
        ATTACHED,
        _reply("ok", "ok", workflow_completed=False),
        6,
        "in mapped",
    ),
    "reply names another partition": (
        ATTACHED,
        _reply("ok", "ok", lpar_uuid=OTHER_CLIENT),
        6,
        "in mapped",
    ),
    "failed map step, mapping listed": (
        ATTACHED,
        _reply("ok", "error"),
        6,
        "in mapped",
    ),
    "failed map step, unreadable mapping list": (
        ATTACHED,
        _unmapped(_set(_public_mappings=dict)),
        6,
        "in",
    ),
    "failed map step, earlier mapping missing once": (
        ATTACHED,
        _unmapped(_NO_ROWS),
        6,
        "in",
    ),
    "failed map step, another mapping in the private read": (
        ATTACHED,
        _unmapped(lambda h, _: _other_client(h) or h.unlisted.add("vhost2/vtscsi2")),
        6,
        "in",
    ),
    "attached, mapping not listed": (ATTACHED, _unmap, 6, "in"),
    "mapping listed for another client": (
        ATTACHED,
        _once("_public_mappings", _on_other_client),
        6,
        "in mapped",
    ),
    "mapping listed without its ID": (ATTACHED, _PARTIAL, 6, "in mapped"),
    "mapping listed only in part": (
        ATTACHED,
        lambda *a: _unmap(*a) or _PARTIAL(*a),
        6,
        "in",
    ),
    "mapped to a second client": (
        ATTACHED,
        lambda h, name: _other_client(h, name=name),
        6,
        "in mapped",
    ),
    "another client's new mapping": (
        ATTACHED,
        lambda h, _: _other_client(h),
        6,
        "in mapped",
    ),
    "disk not listed": (ATTACHED, _drop(), 6, "mapped"),
    "earlier volume gone": (ATTACHED, _drop("VMLibrary"), 6, "in mapped"),
    "partial volume listing": (
        ATTACHED,
        _once("_volume_listing", lambda text, _name: f"{text}[stderr]\n"),
        6,
        "in mapped",
    ),
    "failed detach": (ATTACHED, _set(detach_fails=True), 7, "in mapped"),
    "lost detach reply": (ATTACH_DETACHED, _failed, 7, "in"),
    "another mapping missing once after the detach": (
        ATTACH_DETACHED,
        _NO_ROWS,
        7,
        "in",
    ),
    "remapped during the detach": (
        ATTACH_DETACHED,
        lambda h, name: _other_client(h, name=name),
        7,
        "in mapped",
    ),
    "unreadable mappings before the delete": (ATTACH_DETACHED, _OFFLINE, 7, "in"),
    "new volume before the delete": (ATTACH_DETACHED, _add("new-disk"), 7, "in"),
    "delete without effect": (ATTACH_DELETED, _add(), 8, "in"),
    "disk listed once after the delete": (
        ATTACH_DELETED,
        _once("_volume_listing", _with_disk),
        8,
        "",
    ),
    "disk listed once in the last recorded listing": (
        ATTACH_DELETED,
        lambda h, name: _once(
            "_volume_listing",
            lambda text, _: _once("_volume_listing", _with_disk)(h, name) or text,
        )(h, name),
        8,
        "",
    ),
    "disk reappears": (ATTACH_READ_BACK, _add(), 8, "in"),
    "mapping reappears": (
        ATTACH_READ_BACK,
        lambda h, name: h._map(name) and None,
        8,
        "mapped",
    ),
    "adapters left over": (ATTACHED, _set(detach_leaves_adapter=True), 8, ""),
    "free space not restored": (ATTACH_READ_BACK, _less_free_space, 8, ""),
    "group replaced": (ATTACH_DELETED, _set(vg_uuid=ROOTVG), 8, ""),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ATTACH_UNPROVEN)
async def test_the_attach_cycle_stops_without_proof(arm, monkeypatch, case):
    state, hmc = arm
    moment, edit, writes, left = ATTACH_UNPROVEN[case]
    _after_call(monkeypatch, hmc, moment, edit)

    await _run(state, 0, 40)

    assert _mutations(hmc) == ATTACH_WRITES[:writes]
    name = state.artifacts.storage_disk_name
    assert storage_lifecycle.is_run_disk_name(name)
    assert name == next(
        args["disk_name"] for tool, args in hmc.calls if tool == ATTACHED[0]
    )
    assert (name in hmc.volumes) is ("in" in left)
    assert any(row[3] == name for row in hmc.mappings) is ("mapped" in left)
    assert OPERATOR_DISK in hmc.mappings
    assert not storage_lifecycle.disk_lifecycle_complete(state.results, None)
    (attach,) = _observations(state)["storage.attach_disk"]
    assert attach["cleanup"] == "failed"
    notes = [row["note"] for row in _manual(state)]
    assert any(name in note for note in notes)
    assert all("inspect only" in note for note in notes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moment", "edit", "writes"),
    [
        (
            MAPPED,
            lambda *a: _unmap(*a, _failed()),
            [*DIRECT_WRITES[:2], DIRECT_WRITES[4]],
        ),
        (DELETED, _failed, DIRECT_WRITES),
        (READ_BACK, _less_free_space, DIRECT_WRITES),
    ],
    ids=[
        "failed map that leaves nothing",
        "lost reply to the last delete",
        "free space not restored",
    ],
)
async def test_a_restored_but_failed_first_cycle_stops_the_second(
    arm, monkeypatch, moment, edit, writes
):
    state, hmc = arm
    before = hmc.snapshot()
    _after_call(monkeypatch, hmc, moment, edit)

    await _run(state, 0, 40)

    assert _mutations(hmc) == writes
    assert hmc.snapshot() == before
    assert state.artifacts.storage_disk_name is None
    assert not storage_lifecycle.disk_lifecycle_complete(state.results, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "target",
    [LPAR, f"https://hmc.example.test/rest/api/uom/LogicalPartition/{LPAR_UUID}"],
)
async def test_a_clean_run_accepts_both_refusal_forms(arm, target):
    state, hmc = arm
    hmc.guard_lpar = target
    before = hmc.snapshot()

    await _run(state, 0, 40)

    assert hmc.snapshot() == before
    assert _mutations(hmc) == [
        *DIRECT_WRITES,
        "hmc_attach_disk_to_lpar",
        *DIRECT_WRITES[3:],
    ]
    rows = tuple(row["tool"] for row in state.results if row["subtask"] == 40)
    assert rows == storage_lifecycle.TWO_CYCLE_ROWS
    assert storage_lifecycle.disk_lifecycle_complete(
        state.results, state.artifacts.storage_disk_name
    )


@pytest.mark.asyncio
async def test_a_clean_run_accepts_uuids_in_changing_letter_case(arm, monkeypatch):
    state, hmc = arm
    before = hmc.snapshot()
    spelling = itertools.cycle([str.upper, str.lower])

    def respell(tool, data):
        if tool == "hmc_list_volume_groups":
            spell = next(spelling)
            return [{**group, "uuid": spell(group["uuid"])} for group in data]
        if tool == "hmc_list_storage_mappings":
            return [
                row | {"lpar_uuid": row["lpar_uuid"].lower()}
                if row["id"] == "vhost1/vtscsi1"
                else row
                for row in data
            ]
        return data

    _change_replies(monkeypatch, hmc, respell)

    await _run(state, 0, 40)

    assert hmc.snapshot() == before
    assert storage_lifecycle.disk_lifecycle_complete(
        state.results, state.artifacts.storage_disk_name
    )


@pytest.mark.asyncio
async def test_a_partial_attach_is_cleaned_up_from_the_listings(arm):
    """The attach tool reports a failed map step as `error`, not as a failure."""
    state, hmc = arm
    hmc.attach_map_fails = True
    before = hmc.snapshot()

    await _run(state, 0, 40)

    (attach,) = _observations(state)["storage.attach_disk"]
    assert attach["result"] == "failed"
    assert attach["assertions"] == ["volume-listed"]
    assert attach["cleanup"] == "passed"
    assert hmc.snapshot() == before
    assert state.artifacts.storage_disk_name is None


# ---------------------------------------------------------------------------
# ST3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_st3_compares_the_groups_with_the_vios_own_listing(arm):
    state, hmc = arm
    hmc.vios_groups = "rootvg\nothervg\n"

    await _run(state, 0, 3)

    (groups,) = _observations(state)["storage.list_volume_groups"]
    assert groups["result"] == "failed"
    assert groups["assertions"] == [
        "configured-group-listed",
        "no-free-space-diagnostic",
    ]


@pytest.mark.asyncio
async def test_st3_promotes_listed_clusters_and_reads_back_a_listed_pool(arm):
    state, hmc = arm
    hmc.clusters = [{"UUID": "c-1", "Resource": {"ClusterName": "cluster-A"}}]
    hmc.pools = [{"UUID": POOL_UUID, "Resource": {"StoragePoolName": "pool-A"}}]

    await _run(state, 0, 3)

    assert _held(state, "cluster.list") == ["clusters-identified"]
    assert _held(state, "cluster.list_pools") == ["pools-identified"]
    assert _held(state, "cluster.get_pool") == [
        "absent-pool-not-returned",
        "listed-pool-returned",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("returned", "same"), [(POOL_UUID.lower(), True), (ROOTVG, False), (None, False)]
)
async def test_st3_matches_the_listed_pool_in_any_letter_case(
    arm, monkeypatch, returned, same
):
    state, hmc = arm
    hmc.pools = [{"UUID": POOL_UUID, "Resource": {"StoragePoolName": "pool-A"}}]
    _change_replies(
        monkeypatch,
        hmc,
        lambda tool, data: (
            {**data, "UUID": returned}
            if tool == "hmc_get_shared_storage_pool" and data
            else data
        ),
    )

    await _run(state, 0, 3)

    held = _held(state, "cluster.get_pool")
    assert ("listed-pool-returned" in held) == same


@pytest.mark.asyncio
async def test_st3_fails_an_unnamed_cluster(arm):
    state, hmc = arm
    hmc.clusters = [{"UUID": "c-1", "Resource": {}}]

    await _run(state, 0, 3)

    assert _observations(state)["cluster.list"][0]["result"] == "failed"


@pytest.mark.parametrize(
    ("answer", "holds"),
    [
        (("PASS", ""), True),
        (("PASS", None), True),
        (("FAIL", _failure(f"HMCError: {POOL_GET} (HTTP 404)")), True),
        (
            (
                "FAIL",
                _failure(
                    f"Error calling tool 'hmc_get_shared_storage_pool': {POOL_GET} (HTTP 404): missing"
                ),
            ),
            True,
        ),
        (
            (
                "FAIL",
                _failure(
                    "HMCError: GET /rest/api/uom/SharedStoragePool/other failed (HTTP 404)"
                ),
            ),
            False,
        ),
        (("FAIL", _failure("HMCError: HMC logoff failed (HTTP 404)")), False),
        (
            (
                "FAIL",
                _failure(f"HMCTransportError: proxy failed: {POOL_GET} (HTTP 404)"),
            ),
            False,
        ),
        (
            (
                "FAIL",
                _failure(
                    "HMCTransportError: upstream said SharedStoragePool not found"
                ),
            ),
            False,
        ),
        (("FAIL", _failure("HMCError: SharedStoragePool not found")), True),
        (("FAIL", _failure("HMCError: GET failed (HTTP 500)")), False),
        (("FAIL", _failure("HMCError: Shared storage pool not found")), True),
        (("FAIL", _failure("HMCError: SharedStoragePool not found (HTTP 500)")), False),
        (("FAIL", _failure("Tool not found")), False),
        (("FAIL", "unknown error"), False),
        (("PASS", {"UUID": "someone-else"}), False),
    ],
)
@pytest.mark.asyncio
async def test_an_absent_pool_must_come_back_empty_or_not_found(
    arm, answer, holds, monkeypatch
):
    monkeypatch.setattr(storage.uuid_module, "uuid4", lambda: ABSENT_POOL)
    state, hmc = arm
    hmc.absent_pool = answer

    await _run(state, 0, 3)

    (pool,) = _observations(state)["cluster.get_pool"]
    assert (pool["result"] == "passed") is holds
    (probe,) = [r for r in state.results if r["tool"].endswith("(absent pool)")]
    assert probe["status"] == ("PASS" if holds else "FAIL")
    assert any(r["status"] == "FAIL" for r in state.results) is (not holds)


@pytest.mark.parametrize(
    "failure", [None, "listed pool", "cluster", "logon", "transport"]
)
@pytest.mark.asyncio
async def test_st3_exit_and_report_with_expected_absence(
    arm, failure, monkeypatch, tmp_path
):
    state, hmc = arm
    monkeypatch.setattr(storage.uuid_module, "uuid4", lambda: ABSENT_POOL)
    diagnostic = {
        "logon": "HMC logon failed (HTTP 404)",
        "transport": f"proxy failed: {POOL_GET} (HTTP 404)",
    }.get(failure, f"{POOL_GET} (HTTP 404)")
    hmc.absent_pool = (
        "FAIL",
        _failure(f"Error calling tool 'hmc_get_shared_storage_pool': {diagnostic}"),
    )
    if failure == "listed pool":
        hmc.pools = [{"UUID": "p-1", "Resource": {"StoragePoolName": "pool-A"}}]
        hmc.listed_pool_failure = _failure("HMCError: HTTP 404")
    if failure == "cluster":
        hmc.clusters = [{"UUID": "c-1", "Resource": {}}]

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner.evidence, "repository_root", lambda: None)
    monkeypatch.setattr(runner, "served_client", nullcontext)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    report = tmp_path / "results.json"
    code = await runner.main(
        subtask_filter=3,
        config=state.config,
        hmc_config=offline_hmc_config(),
        results_path=str(report),
    )

    assert code == (0 if failure is None else 1)
    failed = {
        r["tool"]
        for r in json.loads(report.read_text())["results"]
        if r["status"] == "FAIL"
    }
    pool_failures = {
        "hmc_get_shared_storage_pool (absent pool)",
        "hmc_get_shared_storage_pool",
    }
    assert (
        failed
        == {
            None: set(),
            "logon": pool_failures,
            "transport": pool_failures,
            "listed pool": {
                "hmc_get_shared_storage_pool (listed pool)",
                "hmc_get_shared_storage_pool",
            },
            "cluster": {"hmc_list_clusters"},
        }[failure]
    )


@pytest.mark.parametrize(
    ("listing", "names"),
    [
        (
            "datavg:\nLV NAME  TYPE  LPs\nlv-a  jfs2  4\nlv-b  jfs2  2\n",
            {"lv-a", "lv-b"},
        ),
        ("datavg:\nLV NAME  TYPE  LPs\n", set()),
        ("Cluster does not exist.", None),
        (None, None),
    ],
)
def test_volume_names_reads_only_an_lsvg_lv_listing(listing, names):
    parsed = storage_lifecycle.volume_names(listing)

    assert parsed == (None if names is None else frozenset(names))


def test_volume_group_names_refuses_a_line_that_is_not_one_name():
    assert storage.volume_group_names("rootvg\ndatavg\n") == {"rootvg", "datavg"}
    assert storage.volume_group_names("HSCL2970 The IOServer command failed") is None


def test_the_run_disk_name_fits_the_vios_limit():
    assert len(storage_lifecycle.DISK_PREFIX) + 8 <= 15
    assert storage_lifecycle.is_run_disk_name("hpctl0a1b2c3d")
    assert not storage_lifecycle.is_run_disk_name("hpctl0A1B2C3D")
    assert not storage_lifecycle.is_run_disk_name("op-disk")


def test_every_registered_storage_stage_is_covered_here():
    assert runner.SUBTASK_GROUPS["storage"] == [0, 3, storage_lifecycle.SUBTASK, 42]
    assert runner.SUBTASKS[40] is storage_lifecycle.exercise_disk_lifecycle
    assert 40 not in runner.SUBTASK_GROUPS["all"]


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False])
async def test_mapped_guard_needs_refusal_and_preserved_disk(arm, refused):
    state, hmc = arm
    hmc.guarded_delete_errors = not refused
    await _run(state, 0, 40)
    (guard,) = [row for row in state.results if row["tool"].endswith("(while mapped)")]
    assert guard["status"] == ("PASS" if refused else "FAIL")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["probe", "system", "parent", "fleet", "number", "absent", "incomplete", "holders"],
)
async def test_storage_targets_refuse_before_writing(arm, monkeypatch, fault):
    from resource_uuid_cases import MIXED

    state, hmc = arm
    state.group = "storage-core"
    hmc.second_vios = True

    def change(tool, data):
        if tool == "hmc_get_lpar" and fault == "probe":
            data["uuid"], data["UUID"] = data["UUID"], MIXED
        if tool == "hmc_get_system" and fault == "system":
            return data | {"uuid": MIXED}
        if tool == "hmc_list_lpars" and fault == "absent":
            data["entries"].clear()
        if tool == "hmc_list_vios":
            other, ours = data["entries"]
            if fault == "fleet":
                ours["ManagedSystem"] = {"UUID": MIXED, "SystemName": "other"}
            if fault == "parent":
                ours["Resource"]["ManagedSystemUUID"] = MIXED
            if fault == "number":
                other["Resource"]["PartitionID"] = str(VIOS_ID)
            if fault == "incomplete":
                data.pop("unreadable_systems")
        if tool == "hmc_list_volume_groups" and fault == "holders":
            return [{"name": hmc.configured_name, "uuid": CONFIGURED_VG}]
        return data

    _change_replies(monkeypatch, hmc, change)
    await _run(state, 0, 3, 40)
    assert not _mutations(hmc)
    assert state.results[-1]["status"] == "SKIP"


@pytest.mark.parametrize("tool", ["hmc_get_system", "hmc_list_lpars"])
def test_storage_targets_interrupted(tmp_path, monkeypatch, tool):
    hmc, result, run, _ = core_attempt(monkeypatch, tmp_path, None)

    def interrupt(*args):
        raise RuntimeError("interrupted target read")

    _after_call(monkeypatch, hmc, (tool, 1), interrupt)
    with pytest.raises(RuntimeError, match="interrupted target read"):
        run()
    assert not _mutations(hmc)
    saved = json.loads(result.read_text())
    assert saved["run"]["partial"]
    assert st42_history.kind(result, saved) == "other"


def core_attempt(monkeypatch, directory, candidate, group="storage-core"):
    """Run the named wrapper with real disk scenarios and synthetic external calls."""
    import live_storage
    import live_test_recovery
    from live_test import evidence

    config = replace(
        live_config.LiveTestConfig(),
        system_name=SYSTEM,
        lp3_name=LPAR,
        protected_lpar_names=("vios-A",),
        scratch_pv_name="hdisk9",
        scratch_vg_name="hpvg12345678",
    )
    hmc = FakeHMC(configured_name=config.vdisk_volume_group_name)
    monkeypatch.chdir(directory)
    monkeypatch.setenv("HMC_SCHEMA_VERSION", "V1_0")
    monkeypatch.setattr(live_config.LiveTestConfig, "from_env_file", lambda: config)
    monkeypatch.setattr(evidence, "read_environment", lambda: ("V10R3M1060", "POWER10"))
    monkeypatch.setattr(evidence, "repository_root", lambda: candidate)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda *_: offline_hmc_config())
    monkeypatch.setattr(runner, "served_client", nullcontext)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    monkeypatch.setattr(runner.RunState, "call", hmc.call)
    monkeypatch.setattr(storage_lifecycle.network_mappings, "read_all", hmc.read_all)
    scratch = AsyncMock()
    monkeypatch.setitem(runner.SUBTASKS, 42, scratch)
    result = directory / f"test-results-{group}.json"

    def run():
        status = live_storage.main([group.replace("storage", "-")])
        scratch.assert_not_awaited()
        return status

    def recover():
        hmc.calls.clear()
        return live_test_recovery.main(["--results", str(result)])

    return hmc, result, run, recover


@pytest.mark.parametrize(
    "fault", ["client", "cleanup", "refusal", "missing-proof", "interrupted"]
)
def test_core_arm_holds_incomplete_attempts(tmp_path, monkeypatch, fault):
    hmc, result, run, recover = core_attempt(monkeypatch, tmp_path, None)
    if fault == "client":
        hmc.client_reads = [("PASS", CLIENT[:-1] + "0")]
    if fault == "cleanup":
        _after_call(monkeypatch, hmc, ("hmc_delete_virtual_disk", 2), _failed)
    if fault == "refusal":
        hmc.guard_lpar = "other-lpar"

    async def disk(client, state):
        await storage_lifecycle.exercise_disk_lifecycle(client, state)
        if fault == "interrupted":
            raise RuntimeError("interrupted")
        if fault == "missing-proof":
            state.results[:] = [
                r for r in state.results if r["tool"] != "hmc_delete_virtual_disk"
            ]

    monkeypatch.setitem(runner.SUBTASKS, 40, disk)
    if fault == "interrupted":
        with pytest.raises(RuntimeError, match="interrupted"):
            run()
        assert json.loads(result.read_text())["run"]["partial"]
    else:
        assert run() == 1
    if fault == "client":
        assert not _mutations(hmc)
    if fault == "refusal":
        saved = json.loads(result.read_text())
        assert saved["artifacts"]["storage_disk_name"] in hmc.volumes
        assert st42_history.kind(result, saved) == "other"
        assert _mutations(hmc) == DIRECT_WRITES[:3]
        assert recover() == 1
        assert not _mutations(hmc)
        return
    recover()
    assert any("lsvg -lv" in str(args) for _, args in hmc.calls)
    assert any("lshwres" in str(args) for _, args in hmc.calls)


def test_core_recovery_before_group_resolution(tmp_path, monkeypatch):
    from live_test import st42_history

    hmc, result, run, recover = core_attempt(monkeypatch, tmp_path, None)
    monkeypatch.setitem(
        runner.SUBTASKS, 3, AsyncMock(side_effect=RuntimeError("interrupted"))
    )
    with pytest.raises(RuntimeError, match="interrupted"):
        run()
    document = json.loads(result.read_text())
    assert document["artifacts"]["vdisk_vg_name"] is None
    assert st42_history.kind(result, document) == "other"
    assert recover() == 2
    assert any("lsvg -lv" in str(args) for _, args in hmc.calls)


def test_core_storage_output_custody(tmp_path, monkeypatch):
    hmc, result, run, _ = core_attempt(monkeypatch, tmp_path, None)
    for group, subtask, name in (
        ("storage-core", 40, result.name),
        ("storage-core", None, "test-results-other.json"),
        ("storage-core", None, "test-results-storage-attach.json"),
        ("storage-attach", 40, "test-results-storage-attach.json"),
        ("storage-attach", None, result.name),
        ("storage", None, result.name),
        ("storage", None, "test-results-storage-core-observations.json"),
        ("storage", None, "test-results-storage-attach.json"),
    ):
        with pytest.raises(ValueError):
            runner._prepare_selection(subtask, group, name)
    stale = tmp_path / "test-results-storage-core-observations.json"
    stale.write_text("[]")
    assert run() == 1
    assert not hmc.calls
    stale.unlink()
    result.symlink_to(stale)
    assert run() == 1
    assert not hmc.calls


# ---------------------------------------------------------------------------
# One cycle per route (#2603)
# ---------------------------------------------------------------------------

ROUTE_WRITES = {
    "storage-core": DIRECT_WRITES,
    "storage-attach": ["hmc_attach_disk_to_lpar", *DIRECT_WRITES[3:]],
}


def _disk_rows(document):
    return [row for row in document["results"] if row["subtask"] == 40]


def changed_disk_rows(document, foreign):
    """The document once per ST40 row left out, repeated or swapped, or with *foreign* added."""
    rows = document["results"]
    start = rows.index(_disk_rows(document)[0])
    for index in range(start, len(rows)):
        yield [*rows[:index], *rows[index + 1 :]]
        yield [*rows[:index], rows[index], *rows[index:]]
        yield [*rows[:index], foreign, *rows[index:]]
        if index > start:
            yield [*rows[: index - 1], rows[index], rows[index - 1], *rows[index + 1 :]]
    yield [*rows, foreign]


def two_cycle_attempt(monkeypatch, directory, candidate):
    """Write the `storage-core` file that versions before #2603 wrote."""

    async def both(client, state):
        state.group = "storage"
        await storage_lifecycle.exercise_disk_lifecycle(client, state)
        state.group = "storage-core"

    hmc, result, run, recover = core_attempt(monkeypatch, directory, candidate)
    monkeypatch.setitem(runner.SUBTASKS, 40, both)
    # Its rows are not this version's, so the run itself reports a failure.
    assert run() == 1
    document = json.loads(result.read_text())
    for key in ("storage_groups", "storage_system", "storage_lpars"):
        document["artifacts"]["lp3_baseline"].pop(key, None)
    result.write_text(json.dumps(document))
    return hmc, result, recover


@pytest.mark.parametrize("group", ROUTE_WRITES)
def test_each_route_runs_only_its_cycle(tmp_path, monkeypatch, group):
    hmc, result, run, recover = core_attempt(monkeypatch, tmp_path, None, group)
    before = hmc.snapshot()

    assert run() == 0

    assert hmc.snapshot() == before
    assert _mutations(hmc) == ROUTE_WRITES[group]
    saved = json.loads(result.read_text())
    assert saved["run"]["group"] == group
    assert saved["run"]["subtasks"] == [0, 3, 40]
    assert saved["artifacts"]["storage_disk_name"] is None
    rows = tuple(row["tool"] for row in _disk_rows(saved))
    assert rows == storage_lifecycle.DISK_ROWS[group]
    assert st42_history.kind(result, saved) == "other"
    assert recover() == 0
    assert not _mutations(hmc)
    assert run() == 1  # Its own file blocks another run.
    assert not _mutations(hmc)


def _after_last_delete(monkeypatch, edit):
    """Change the VIOS once the cycle's own checks of the last delete are over."""
    delete = storage_lifecycle._Lifecycle.final_delete

    async def edited(scenario, *args):
        done = await delete(scenario, *args)
        assert done
        edit()
        return done

    monkeypatch.setattr(storage_lifecycle._Lifecycle, "final_delete", edited)


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        (lambda h: h.vios_rows.add("5,sys-A-lp3,4"), "vSCSI adapters differ"),
        (lambda h: h.lpar_rows.add("4,vios-A,5"), "vSCSI adapters differ"),
        (_other_client, "storage mappings differ"),
        (lambda h: _other_client(h, kind="LogicalUnit"), "storage mappings differ"),
        (lambda h: h.volumes.update({"new-disk": 1024}), None),
        (lambda h: setattr(h, "free_mib", h.free_mib - 1024), None),
        (lambda h: setattr(h, "read_error", OSError("timed out")), None),
    ],
    ids=[
        "VIOS adapter",
        "client adapter",
        "mapping",
        "pool unit",
        "volume",
        "free space",
        "failed private read",
    ],
)
def test_core_fails_when_the_vios_changes_after_the_last_delete(
    tmp_path, monkeypatch, edit, reason
):
    hmc, result, run, _ = core_attempt(monkeypatch, tmp_path, None)
    _after_last_delete(monkeypatch, lambda: edit(hmc))

    assert run() == 1

    assert _mutations(hmc) == DIRECT_WRITES
    saved = json.loads(result.read_text())
    name = saved["artifacts"]["storage_disk_name"]
    assert storage_lifecycle.is_run_disk_name(name)
    notes = [str(r["note"]) for r in saved["results"] if r["status"] == "FAIL"]
    assert all(note.startswith("MANUAL RECOVERY REQUIRED") for note in notes)
    assert f"not as before after {name} was deleted" in notes[-1]
    assert reason is None or any(reason in note for note in notes)
    assert st42_history.kind(result, saved) == "other"


def test_core_fails_when_the_client_changes_after_the_last_delete(
    tmp_path, monkeypatch
):
    hmc, result, run, _ = core_attempt(monkeypatch, tmp_path, None)
    _after_last_delete(
        monkeypatch, lambda: hmc.client_reads.append(("PASS", CLIENT[:-1] + "0"))
    )

    assert run() == 1

    last = json.loads(result.read_text())["results"][-1]
    assert (last["status"], "resource_config=1" in last["note"]) == ("SKIP", True)


def test_recovery_reports_an_adapter_that_the_release_route_leaves(
    tmp_path, monkeypatch, capsys
):
    hmc, _, run, recover = core_attempt(monkeypatch, tmp_path, None)
    hmc.detach_leaves_adapter = True

    assert run() == 1

    assert "vSCSI adapters differ from the baseline" in capsys.readouterr().out
    assert recover() == 1
    assert "5,sys-A-lp3,4" in hmc.vios_rows


@pytest.mark.parametrize("group", ROUTE_WRITES)
def test_recovery_reports_an_interrupted_route_that_leaves_an_adapter(
    tmp_path, monkeypatch, capsys, group
):
    hmc, result, run, recover = core_attempt(monkeypatch, tmp_path, None, group)
    hmc.detach_leaves_adapter = True

    async def call(_state, client, tool, **kwargs):
        reply = await hmc.call(client, tool, **kwargs)
        if tool == "hmc_delete_virtual_disk" and _mutations(hmc) == ROUTE_WRITES[group]:
            raise KeyboardInterrupt
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(runner.RunState, "call", call)
        with pytest.raises(KeyboardInterrupt):
            run()

    assert json.loads(result.read_text())["run"]["partial"]
    capsys.readouterr()
    assert recover() == 2
    assert "unmapped server adapter" in capsys.readouterr().out
    assert not _mutations(hmc)


@pytest.mark.parametrize(
    ("group", "write"),
    [
        (group, number)
        for group, writes in ROUTE_WRITES.items()
        for number in range(1, len(writes) + 1)
    ],
)
def test_an_interrupted_route_is_reported(tmp_path, monkeypatch, capsys, group, write):
    hmc, result, run, recover = core_attempt(monkeypatch, tmp_path, None, group)

    async def call(_state, client, tool, **kwargs):
        reply = await hmc.call(client, tool, **kwargs)
        if tool in MUTATIONS and len(_mutations(hmc)) == write:
            raise KeyboardInterrupt
        return reply

    before = hmc.snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(runner.RunState, "call", call)
        with pytest.raises(KeyboardInterrupt):
            run()

    assert _mutations(hmc) == ROUTE_WRITES[group][:write]
    saved = json.loads(result.read_text())
    assert saved["run"]["partial"]
    assert saved["artifacts"]["storage_disk_name"] is not None
    assert not storage_lifecycle.route_complete(group, saved["results"], None)
    assert st42_history.kind(result, saved) == "other"
    left = hmc.snapshot() != before
    assert left is (write < len(ROUTE_WRITES[group]))
    capsys.readouterr()
    assert recover() == 2  # The file is partial, so it is never clean.
    assert ("run disk left" in capsys.readouterr().out) is left
    assert not _mutations(hmc)


@pytest.mark.parametrize("group", ROUTE_WRITES)
def test_a_complete_route_file_needs_its_exact_rows(tmp_path, monkeypatch, group):
    files = {}
    for name in ROUTE_WRITES:
        _, path, run, _ = core_attempt(monkeypatch, tmp_path, None, name)
        assert run() == 0
        files[name] = path, json.loads(path.read_text())
    path, saved = files[group]
    ((_, other),) = [files[name] for name in ROUTE_WRITES if name != group]
    foreign = next(
        row for row in _disk_rows(other) if row["tool"].endswith(" (run disk)")
    )

    assert storage_lifecycle.route_complete(group, saved["results"], None)
    pending = f"{storage_lifecycle.DISK_PREFIX}0a1b2c3d"
    assert not storage_lifecycle.route_complete(group, saved["results"], pending)
    for rows in changed_disk_rows(saved, foreign):
        assert not storage_lifecycle.route_complete(group, rows, None)
        with pytest.raises(ValueError, match="Conflicting|Inconsistent"):
            st42_history.kind(path, saved | {"results": rows})
    swapped = saved | {"results": other["results"]}
    with pytest.raises(ValueError, match="Conflicting|Inconsistent"):
        st42_history.kind(path, swapped)
    for damage in ({"group": other["run"]["group"]}, {"group": [group]}):
        with pytest.raises(ValueError, match="Conflicting"):
            st42_history.kind(path, saved | {"run": saved["run"] | damage})


def test_two_cycle_core_files_stay_readable(tmp_path, monkeypatch):
    hmc, path, recover = two_cycle_attempt(monkeypatch, tmp_path, None)
    saved = json.loads(path.read_text())
    rows = saved["results"]
    labels = tuple(row["tool"] for row in _disk_rows(saved))
    assert labels == storage_lifecycle.TWO_CYCLE_ROWS

    assert st42_history.kind(path, saved) == "other"
    assert recover() == 0
    assert not _mutations(hmc)

    foreign = dict(rows[0], tool="hmc_list_lpars (confirm deleted)")
    with pytest.raises(ValueError, match="Conflicting"):
        st42_history.kind(path, saved | {"results": [foreign, *rows[1:]]})

    # What the check refused before #2603 stays refused.
    first = [row["tool"] for row in rows].index("hmc_create_virtual_disk") + 1
    for cut in (first, first + 6, len(rows) - 1):
        with pytest.raises(ValueError, match="Inconsistent storage-core"):
            st42_history.kind(path, saved | {"results": rows[:cut]})
