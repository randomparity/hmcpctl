"""The vdisk-resize live arm (ST78; #1979) against a scripted HMC and VIOS."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import config as live_config
from live_test import observation, runner
from live_test.arms import storage_lifecycle, storage_resize
from live_test.artifacts import decode_artifacts

SYSTEM = "sys-R1"
VIOS = "vios-R1-uuid"
VG = "0000BBBB-0000-4000-8000-000000000001"
OTHER_VG = "0000BBBB-0000-4000-8000-000000000002"
MUTATIONS = {
    "hmc_create_virtual_disk",
    "hmc_extend_virtual_disk",
    "hmc_delete_virtual_disk",
    "hmc_resize_media_repository",
}
LSREP_HEADER = "Size(mb) Free(mb) Parent Pool         Parent Size      Parent Free"
RUN_DISK = "hpctldeadbeef"
#: ``lsvg -lv`` reads of a run that extends its disk, counted from 1.
BASELINE, POST_CREATE, POST_CLEANUP = 1, 2, 3
MEDIA = "Name File Size Optical Access\ninstall-A.iso 104 None rw"


def _failure(text: str) -> observation.CallFailure:
    return observation.classify_failure(RuntimeError(text))


@dataclass
class FakeHMC:
    """One volume group holding the operator's volume and the media repository."""

    group: str
    volumes: dict[str, int] = field(default_factory=lambda: {"op-disk": 102400})
    free_mib: int = 447 * 1024
    repository_gib: int = 10
    media: str = MEDIA
    extend_fails: bool = False
    extend_leaves_size: bool = False
    extend_reports_mapped: bool = False
    delete_fails: bool = False
    resize_media_changes: bool = False
    lsrep_short_mib: int = 0
    lsrep_frozen: bool = False
    copies: int = 1
    create_refused: bool = False
    #: A volume with the requested name that appears just before the create.
    volume_appears: bool = False
    create_unlisted: bool = False
    #: The ``lsvg -lv`` reads (counted from 1) to break, and how.
    listing_faults: dict[int, str] = field(default_factory=dict)
    listings: int = 0
    vg_uuid: str = VG
    vg_after_extend: str | None = None
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def _listing(self) -> str:
        rows = "".join(
            f"{name}  jfs  {mib // 512}  {mib // 512 * self.copies}  1  closed/syncd  N/A\n"
            for name, mib in sorted(self.volumes.items())
        )
        return f"{self.group}:\nLV NAME  TYPE  LPs  PPs  PVs  LV STATE  MOUNT POINT\n{rows}"

    def _read_listing(self) -> tuple[str, Any]:
        self.listings += 1
        listing = self._listing()
        fault = self.listing_faults.get(self.listings)
        if fault == "failed":
            return "FAIL", _failure("HMCError: HTTP 500")
        if fault == "other-group":
            return "PASS", listing.replace(f"{self.group}:", "othervg:", 1)
        if fault == "cut-row":
            return "PASS", listing.rstrip().rsplit(" ", 2)[0]
        return "PASS", listing

    def _create(self, name: str, capacity_mib: int) -> tuple[str, Any]:
        if self.volume_appears:
            self.volumes[name] = 51200
        if self.create_refused or name in self.volumes:
            return "FAIL", _failure("HMCError: HTTP 409")
        if not self.create_unlisted:
            self.volumes[name] = capacity_mib
            self.free_mib -= capacity_mib
        return "PASS", {}

    def _command(self, cmd: str) -> tuple[str, Any]:
        if "lsvg -lv" in cmd:
            return self._read_listing()
        if "lsrep" in cmd:
            size = self.repository_gib * 1024 - self.lsrep_short_mib
            return (
                "PASS",
                f"{LSREP_HEADER}\n{size} {size - 104} {self.group} 457216 0\n\n{self.media}",
            )
        name = cmd.rsplit("lslv ", 1)[1].rstrip("'")
        partitions = self.volumes[name] // 512
        return "PASS", (
            f"LOGICAL VOLUME: {name}  VOLUME GROUP: {self.group}\n"
            "MAX LPs:  32512   PP SIZE:   512 megabyte(s)\n"
            f"COPIES:  {self.copies}\n"
            f"LPs:  {partitions}   PPs:  {partitions * self.copies}\n"
            "STALE PPs:  0   BB POLICY:  non-relocatable\n"
        )

    def _extend(self, name: str, size_gib: int) -> tuple[str, Any]:
        if self.extend_fails:
            return "FAIL", _failure(
                "HMCError: extend_virtual_disk may have been applied"
            )
        self.vg_uuid = self.vg_after_extend or self.vg_uuid
        previous = self.volumes[name] // 1024
        if not self.extend_leaves_size:
            self.free_mib -= size_gib * 1024 - self.volumes[name]
            self.volumes[name] = size_gib * 1024
        return "PASS", {
            "disk_name": name,
            "previous_size_gib": previous,
            "size_gib": size_gib,
            "rescan_required": self.extend_reports_mapped,
            "mapped_lpar_uuids": [],
        }

    def _resize(self, size_gib: int) -> tuple[str, Any]:
        previous = self.repository_gib
        if self.lsrep_frozen:
            self.lsrep_short_mib += (size_gib - previous) * 1024
        self.repository_gib = size_gib
        if self.resize_media_changes:
            self.media = self.media.replace(" rw", " ro")
        return "PASS", {
            "repository_name": "VMLibrary",
            "previous_size_gib": previous,
            "size_gib": size_gib,
        }

    async def call(self, _client, tool: str, **kwargs: Any) -> tuple[str, Any]:
        self.calls.append((tool, kwargs))
        if tool == "hmc_list_volume_groups":
            return "PASS", [
                {
                    "uuid": self.vg_uuid,
                    "name": self.group,
                    "free_space_gib": self.free_mib / 1024,
                }
            ]
        if tool == "hmc_run_command":
            return self._command(kwargs["cmd"])
        if tool == "hmc_create_virtual_disk":
            return self._create(kwargs["disk_name"], kwargs["capacity_mib"])
        if tool == "hmc_extend_virtual_disk":
            return self._extend(kwargs["disk_name"], kwargs["size_gib"])
        if tool == "hmc_delete_virtual_disk":
            if self.delete_fails:
                return "FAIL", _failure("HMCError: HTTP 500")
            self.free_mib += self.volumes.pop(kwargs["disk_name"])
            return "PASS", {}
        if tool == "hmc_get_media_repository":
            repository = {"RepositoryName": "VMLibrary"}
            repository["RepositorySize"] = str(self.repository_gib)
            return "PASS", {
                "Resource": {
                    "MediaRepositories": {"VirtualMediaRepository": repository}
                }
            }
        if tool == "hmc_resize_media_repository":
            return self._resize(kwargs["size_gib"])
        return "PASS", {}


def _state(monkeypatch, *, repository_resize_gib=0, group="vdisk-resize"):
    config = replace(
        live_config.LiveTestConfig(),
        system_name=SYSTEM,
        repository_resize_gib=repository_resize_gib,
    )
    state = runner.RunState(config=config, group=group)
    state.artifacts.vios_uuid = VIOS
    state.artifacts.vios_partition_id = 3
    hmc = FakeHMC(group=config.vdisk_volume_group_name)
    monkeypatch.setattr(runner.RunState, "call", hmc.call)
    return state, hmc


async def _run(state) -> None:
    await runner.SUBTASKS[storage_resize.SUBTASK](None, state)


def _observation(state, operation: str) -> dict[str, Any]:
    (only,) = [
        row["observation"]
        for row in state.observations
        if row["operation"] == operation
    ]
    return only


def _mutations(hmc) -> list[str]:
    return [tool for tool, _ in hmc.calls if tool in MUTATIONS]


def _manual(state) -> list[dict[str, Any]]:
    return [r for r in state.results if "MANUAL RECOVERY" in str(r.get("note", ""))]


def _skips(state) -> list[str]:
    return [str(r.get("note")) for r in state.results if r["status"] == "SKIP"]


def test_the_group_runs_the_baseline_then_st78_and_is_not_default():
    assert runner.SUBTASK_GROUPS["vdisk-resize"] == [0, 78]
    assert 78 not in runner.DEFAULT_SUBTASKS
    assert 78 not in runner.SUBTASK_GROUPS["all"]


@pytest.mark.asyncio
async def test_a_mirrored_volume_is_confirmed_by_its_logical_partitions(monkeypatch):
    state, hmc = _state(monkeypatch)
    hmc.copies = 2

    await _run(state)

    observed = _observation(state, "storage.extend_disk")
    assert observed["result"] == "passed"
    assert "vios-size-confirmed" in observed["assertions"]


@pytest.mark.asyncio
async def test_the_disk_is_grown_confirmed_and_removed(monkeypatch):
    state, hmc = _state(monkeypatch)
    before = dict(hmc.volumes), hmc.free_mib

    await _run(state)

    observed = _observation(state, "storage.extend_disk")
    assert observed["result"] == "passed"
    assert observed["cleanup"] == "passed"
    assert observed["assertions"] == [
        "extend-accepted",
        "vios-size-confirmed",
        "free-space-reduced",
    ]
    assert (dict(hmc.volumes), hmc.free_mib) == before
    assert state.artifacts.storage_disk_name is None
    assert _mutations(hmc) == [
        "hmc_create_virtual_disk",
        "hmc_extend_virtual_disk",
        "hmc_delete_virtual_disk",
    ]
    (name,) = {kw["disk_name"] for tool, kw in hmc.calls if tool in MUTATIONS}
    assert storage_lifecycle.is_run_disk_name(name)
    assert "LIVE_TEST_REPOSITORY_RESIZE_GIB is not set" in " ".join(_skips(state))
    assert _manual(state) == []


@pytest.mark.asyncio
async def test_a_failed_extend_still_deletes_the_disk(monkeypatch):
    state, hmc = _state(monkeypatch)
    hmc.extend_fails = True

    await _run(state)

    observed = _observation(state, "storage.extend_disk")
    assert observed["result"] == "failed"
    assert observed["cleanup"] == "passed"
    assert _mutations(hmc)[-1] == "hmc_delete_virtual_disk"
    assert set(hmc.volumes) == {"op-disk"}


@pytest.mark.asyncio
async def test_an_unconfirmed_size_fails_the_scenario(monkeypatch):
    state, hmc = _state(monkeypatch)
    hmc.extend_leaves_size = True

    await _run(state)

    observed = _observation(state, "storage.extend_disk")
    assert observed["result"] == "failed"
    assert "vios-size-confirmed" not in observed["assertions"]


@pytest.mark.asyncio
async def test_a_scratch_disk_reported_mapped_fails_the_extend(monkeypatch):
    state, hmc = _state(monkeypatch)
    hmc.extend_reports_mapped = True

    await _run(state)

    assert (
        "extend-accepted"
        not in _observation(state, "storage.extend_disk")["assertions"]
    )


def _fix_run_disk_name(monkeypatch) -> None:
    monkeypatch.setattr(
        storage_lifecycle.secrets, "token_hex", lambda _size: "deadbeef"
    )


def _assert_inspection_only(state) -> None:
    """One manual row that says what to inspect and names no removal command."""
    (row,) = _manual(state)
    assert "inspect only" in row["note"]
    assert f"lsvg -lv {state.config.vdisk_volume_group_name}" in row["note"]
    assert "delete-disk" not in row["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["delete refused", "failed", "cut-row"])
async def test_an_unconfirmed_delete_asks_for_inspection_and_stops(monkeypatch, how):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    if how == "delete refused":
        hmc.delete_fails = True
    else:
        hmc.listing_faults = {POST_CLEANUP: how}

    await _run(state)

    observed = _observation(state, "storage.extend_disk")
    assert observed["cleanup"] == "failed"
    assert state.artifacts.storage_disk_name is not None
    assert _mutations(hmc)[-1] == "hmc_delete_virtual_disk"
    _assert_inspection_only(state)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failed", "other-group", "cut-row"])
async def test_an_unusable_baseline_sends_no_mutation(monkeypatch, fault):
    state, hmc = _state(monkeypatch)
    hmc.listing_faults = {BASELINE: fault}

    await _run(state)

    assert _mutations(hmc) == []
    assert state.artifacts.storage_disk_name is None
    assert any("cannot read" in note for note in _skips(state))


@pytest.mark.asyncio
async def test_a_name_already_in_use_is_left_alone(monkeypatch):
    state, hmc = _state(monkeypatch)
    _fix_run_disk_name(monkeypatch)
    hmc.volumes[RUN_DISK] = 51200
    before = dict(hmc.volumes)

    await _run(state)

    assert _mutations(hmc) == []
    assert hmc.volumes == before
    assert state.artifacts.storage_disk_name is None
    assert any("already in" in note for note in _skips(state))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "failed", "other-group", "cut-row"])
async def test_a_refused_create_never_deletes_a_volume_that_appears(monkeypatch, fault):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    _fix_run_disk_name(monkeypatch)
    hmc.volume_appears = True
    if fault:
        hmc.listing_faults = {POST_CREATE: fault}

    await _run(state)

    assert _mutations(hmc) == ["hmc_create_virtual_disk"]
    assert hmc.volumes == {"op-disk": 102400, RUN_DISK: 51200}
    assert state.artifacts.storage_disk_name == RUN_DISK
    _assert_inspection_only(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setup",
    [
        {"create_refused": True},
        {"create_unlisted": True},
        {"listing_faults": {POST_CREATE: "failed"}},
        {"listing_faults": {POST_CREATE: "other-group"}},
        {"listing_faults": {POST_CREATE: "cut-row"}},
    ],
    ids=["failed-absent", "accepted-absent", "unread", "other-group", "cut-row"],
)
async def test_an_unproven_create_preserves_the_disk_and_stops(monkeypatch, setup):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    _fix_run_disk_name(monkeypatch)
    for name, value in setup.items():
        setattr(hmc, name, value)

    await _run(state)

    assert _mutations(hmc) == ["hmc_create_virtual_disk"]
    assert state.artifacts.storage_disk_name == RUN_DISK
    assert any("unresolved" in note for note in _skips(state))
    _assert_inspection_only(state)


@pytest.mark.asyncio
async def test_a_volume_group_that_changes_after_the_extend_stops_the_delete(
    monkeypatch,
):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    _fix_run_disk_name(monkeypatch)
    hmc.vg_after_extend = OTHER_VG

    await _run(state)

    assert _mutations(hmc) == ["hmc_create_virtual_disk", "hmc_extend_virtual_disk"]
    assert RUN_DISK in hmc.volumes
    assert state.artifacts.storage_disk_name == RUN_DISK
    assert _observation(state, "storage.extend_disk")["cleanup"] == "failed"
    _assert_inspection_only(state)
    # The configured name now lists another group, so the advice names the first one.
    assert f"in volume group {VG} on VIOS {VIOS}" in _manual(state)[0]["note"]


@pytest.mark.asyncio
async def test_the_disk_is_deleted_when_only_the_groups_letter_case_changes(
    monkeypatch,
):
    state, hmc = _state(monkeypatch)
    hmc.vg_after_extend = VG.lower()

    await _run(state)

    assert _observation(state, "storage.extend_disk")["cleanup"] == "passed"
    assert set(hmc.volumes) == {"op-disk"}
    assert _manual(state) == []


@pytest.mark.asyncio
async def test_a_group_without_a_uuid_changes_nothing(monkeypatch):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    hmc.vg_uuid = "vg-R1"

    await _run(state)

    assert _mutations(hmc) == []


def _assert_kept_and_stopped(state, hmc) -> None:
    """The restored name stays, nothing is sent, and the one row says what to do."""
    assert hmc.calls == []
    assert state.artifacts.storage_disk_name == RUN_DISK
    (note,) = _skips(state)
    assert "inspect only" in note
    assert "delete-disk" not in note
    assert "every VIOS" in note
    assert "move aside" in note
    assert "test-results-vdisk-resize.json" in note
    assert "repository is not grown" in note


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["same", "other-vios", "other-group"])
async def test_a_rerun_keeps_the_name_of_an_unresolved_disk(monkeypatch, target):
    first, left = _state(monkeypatch)
    _fix_run_disk_name(monkeypatch)
    left.listing_faults = {POST_CREATE: "failed"}
    await _run(first)
    assert RUN_DISK in left.volumes

    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    saved = json.loads(json.dumps(asdict(first.artifacts)))
    state.artifacts = decode_artifacts(saved)
    if target == "same":
        hmc.volumes = left.volumes
    elif target == "other-vios":
        state.artifacts.vios_uuid = "vios-R2-uuid"
        state.artifacts.vios_partition_id = 4
    else:
        state.config = replace(state.config, vdisk_volume_group_name="vg-R2")
        hmc.group = "vg-R2"

    await _run(state)

    _assert_kept_and_stopped(state, hmc)


@pytest.mark.asyncio
async def test_a_restored_name_is_kept_when_the_disk_is_gone(monkeypatch):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    state.artifacts.storage_disk_name = RUN_DISK

    await _run(state)

    _assert_kept_and_stopped(state, hmc)


@pytest.mark.asyncio
async def test_a_restored_name_is_escaped_in_the_advice(monkeypatch):
    state, _ = _state(monkeypatch)
    state.artifacts.storage_disk_name = "hpctl\n\x1b[2Kforged"

    await _run(state)

    (note,) = _skips(state)
    assert note.isprintable()


@pytest.mark.asyncio
async def test_too_little_free_space_skips_without_mutation(monkeypatch):
    state, hmc = _state(monkeypatch)
    hmc.free_mib = 1024

    await _run(state)

    assert _mutations(hmc) == []
    assert any("MiB free" in note for note in _skips(state))


@pytest.mark.asyncio
async def test_st78_runs_only_in_its_own_arm(monkeypatch):
    state, hmc = _state(monkeypatch, group="storage")

    await _run(state)

    assert hmc.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("short_mib", [0, 42])
async def test_the_repository_grows_once_to_the_authorized_target(
    monkeypatch, short_mib
):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    hmc.lsrep_short_mib = short_mib

    await _run(state)

    observed = _observation(state, "media.resize_repository")
    assert observed["result"] == "passed"
    assert observed["cleanup"] == "not-required"
    assert observed["assertions"] == [
        "resize-accepted",
        "size-read-back",
        "vios-size-grew",
        "media-kept",
    ]
    assert hmc.repository_gib == 11
    assert _mutations(hmc).count("hmc_resize_media_repository") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [10, 12, 9])
async def test_a_target_other_than_one_gib_more_is_skipped(monkeypatch, target):
    state, hmc = _state(monkeypatch, repository_resize_gib=target)

    await _run(state)

    assert "hmc_resize_media_repository" not in _mutations(hmc)
    assert hmc.repository_gib == 10
    assert any("grown at most once" in note for note in _skips(state))


@pytest.mark.asyncio
async def test_a_repository_lsrep_never_shows_grown_fails_the_scenario(monkeypatch):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    hmc.lsrep_frozen = True

    await _run(state)

    observed = _observation(state, "media.resize_repository")
    assert observed["result"] == "failed"
    assert "vios-size-grew" not in observed["assertions"]


@pytest.mark.asyncio
async def test_changed_media_fails_the_repository_scenario(monkeypatch):
    state, hmc = _state(monkeypatch, repository_resize_gib=11)
    hmc.resize_media_changes = True

    await _run(state)

    observed = _observation(state, "media.resize_repository")
    assert observed["result"] == "failed"
    assert "media-kept" not in observed["assertions"]


#: The VIOS 4.1 ``lslv`` layout observed on a live run, with synthetic names.
LSLV = """\
LOGICAL VOLUME:     lv-A                   VOLUME GROUP:   vg-R1
VG STATE:           active/complete        LV STATE:       closed/syncd
TYPE:               jfs2                   WRITE VERIFY:   off
MAX LPs:            32512                  PP SIZE:        512 megabyte(s)
COPIES:             1                      SCHED POLICY:   parallel
LPs:                4                      PPs:            4
STALE PPs:          0                      BB POLICY:      non-relocatable
INTER-POLICY:       minimum                RELOCATABLE:    yes
"""


def test_lslv_size_is_partitions_times_partition_size():
    assert storage_resize.lslv_size_mib(LSLV) == 2048
    stale_only = LSLV.replace("PPs:            4\n", "\n")
    assert storage_resize.lslv_size_mib(stale_only) is None
    assert storage_resize.lslv_size_mib(LSLV + LSLV) is None
    assert storage_resize.lslv_size_mib(None) is None


#: A mirrored volume's ``lslv`` listing: two copies, so twice as many PPs as LPs.
MIRRORED_LSLV = """\
LOGICAL VOLUME:     lv-A                   VOLUME GROUP:   vg-R1
VG STATE:           active/complete        LV STATE:       closed/syncd
TYPE:               jfs2                   WRITE VERIFY:   off
MAX LPs:            32512                  PP SIZE:        512 megabyte(s)
COPIES:             2                      SCHED POLICY:   parallel
LPs:                4                      PPs:            8
STALE PPs:          0                      BB POLICY:      non-relocatable
INTER-POLICY:       minimum                RELOCATABLE:    yes
"""


def test_lslv_size_counts_logical_partitions_on_a_mirrored_volume():
    assert storage_resize.lslv_size_mib(MIRRORED_LSLV) == 2048


def test_lsrep_parses_size_and_media_rows():
    listing = f"{LSREP_HEADER}\n11264 11160 vg-R1 457216 0\n\n{MEDIA}"

    assert storage_resize.repository_listing(listing) == (
        11264,
        ("Name File Size Optical Access", "install-A.iso 104 None rw"),
    )
    assert storage_resize.repository_listing("no repository") is None


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "eleven", "12345678"])
def test_the_repository_target_must_be_a_positive_whole_gib(value):
    from live_test.config_values import convert_values

    fields = {"LIVE_TEST_REPOSITORY_RESIZE_GIB": "repository_resize_gib"}
    with pytest.raises(ValueError, match="repository_resize_gib"):
        convert_values({"LIVE_TEST_REPOSITORY_RESIZE_GIB": value}, {}, fields)
