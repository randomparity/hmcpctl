"""The vmedia live arm (ST16-22, #1347) against a scripted HMC and VIOS."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import shlex
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import click
import pytest
from live_connection import offline_hmc_config
from typer.main import get_command

from hmcpctl import cli

_RUNNER_PATH = Path(__file__).parents[1] / "scripts" / "live_test_runner.py"
sys.path.insert(0, str(_RUNNER_PATH.parent))
from live_test import config as live_config  # noqa: E402
from live_test import http_fixture, observation, runner  # noqa: E402
from live_test.arms import vmedia  # noqa: E402

#: Subtasks 16 to 22, as a default run dispatches them.
WHOLE_ARM = range(16, 23)
SYSTEM = "sys-A"
LPAR = "sys-A-lp3"
LPAR_UUID = "0000AAAA-0000-4000-8000-000000000003"
VIOS = "0000AAAA-0000-4000-8000-000000000001"
VIOS_ID = 1
OTHER_VIOS = "0000AAAA-0000-4000-8000-000000000002"
OTHER_LPAR = "0000AAAA-0000-4000-8000-000000000004"
ROOTVG = "0000AAAA-0000-4000-8000-000000000005"
CONFIGURED_VG = "0000AAAA-0000-4000-8000-000000000006"
SYSTEM_SCOPED = {"hmc_list_vios", "hmc_get_lpar", "hmc_lpar_summary"}
OPERATOR_MEDIA = "operator_install.iso"
DISK_MAPPING = ("vhost0/vtscsi0", LPAR_UUID, "VirtualDisk", "lp3_disk")
OPERATOR_MAPPING = ("vhost0/vtopt0", LPAR_UUID, "VirtualOpticalMedia", OPERATOR_MEDIA)
BOOT_DISK = "/vdevice/v-scsi@30000003/disk@8100000000000000"
BOOT_LAN = "/vdevice/l-lan@30000002:speed=auto,duplex=auto,192.0.2.10,,192.0.2.1"
VIOS_ROWS = {"11,sys-A-lp3,2"}
LPAR_ROWS = {"2,vios-A,11"}
MUTATIONS = {
    "hmc_create_media_repository",
    "hmc_delete_media_repository",
    "hmc_create_optical_media",
    "hmc_delete_optical_media",
    "hmc_upload_iso",
    "hmc_mount_optical_media",
    "hmc_unmount_optical_media",
    "hmc_power_on_lpar",
    "hmc_power_off_lpar",
    "hmc_set_lpar_boot_order",
}


def _local_refusal(tool, text):
    from fastmcp.exceptions import ToolError

    return observation.classify_failure(
        ToolError(f"Error calling tool '{tool}': {text}")
    )


def _failure(text: str) -> observation.CallFailure:
    return observation.classify_failure(RuntimeError(text))


def _repository(size: str = "10") -> dict[str, Any]:
    return {
        "Resource": {
            "MediaRepositories": {
                "VirtualMediaRepository": {
                    "RepositoryName": "VMLibrary",
                    "RepositorySize": size,
                }
            }
        }
    }


def _vios_entry(uuid: Any, number: Any) -> dict[str, Any]:
    return {"UUID": uuid, "Resource": {"PartitionID": number}}


def _lpar_entry(name: str) -> dict[str, Any]:
    return {"UUID": LPAR_UUID, "Resource": {"PartitionName": name}}


@dataclass
class FakeHMC:
    """A VIOS holding an operator repository and mapping; knobs inject behaviour."""

    configured_vg: str
    configured_name: str
    repository_vg: str | None = ROOTVG
    root_uuid: str | None = ROOTVG
    second_holder: bool = False
    repository_size: str = "10"
    media: dict[str, Any] = field(default_factory=lambda: {OPERATOR_MEDIA: 2048})
    mappings: set[tuple[str, str, str, str]] = field(
        default_factory=lambda: {DISK_MAPPING, OPERATOR_MAPPING}
    )
    vios_rows: set[str] = field(default_factory=lambda: set(VIOS_ROWS))
    lpar_rows: set[str] = field(default_factory=lambda: set(LPAR_ROWS))
    lpar_state: str = "Not Activated"
    repository_read_fails: bool = False
    mount_fails_leaving_adapter: bool = False
    unmount_fails: bool = False
    unmount_leaves_adapter: bool = False
    guarded_delete_allowed: bool = False
    guarded_delete_error: str | None = None
    # A concurrent actor removes the medium; its mapping row is left as it was.
    guarded_refusal_drops_media: bool = False
    # The media listing read right after the guarded delete fails once.
    guarded_delete_fails_listing: bool = False
    listing_fails: bool = False
    optical_id_missing: bool = False
    boot_order: dict[str, Any] = field(
        default_factory=lambda: {
            "pending_boot_string": f"{BOOT_DISK} {BOOT_LAN}",
            "boot_device_list": f"{BOOT_DISK} {BOOT_LAN}",
        }
    )
    power_on_fails: bool = False
    other_groups: tuple[str, Any] = ("PASS", [{"uuid": "vg-other", "name": "othervg"}])
    replies: dict[str, tuple[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    uploads: int = 0

    def snapshot(self) -> tuple[object, ...]:
        return (
            dict(self.media),
            set(self.mappings),
            set(self.vios_rows),
            set(self.lpar_rows),
            self.lpar_state,
            self.repository_vg,
        )

    def _raw_optical(self, row: tuple[str, str, str, str]) -> dict[str, Any]:
        adapter, target = row[0].split("/")
        raw: dict[str, Any] = {
            "Storage": {"VirtualOpticalMedia": {"MediaName": row[3]}},
            "AssociatedLogicalPartition": {
                "href": f"https://hmc.example.test/rest/api/uom/LogicalPartition/{row[1]}"
            },
            "TargetDevice": {"VirtualOpticalTargetDevice": {"TargetName": target}},
        }
        if not self.optical_id_missing:
            raw["ServerAdapter"] = {"AdapterName": adapter}
        return raw

    def _scoped(self, kwargs: dict[str, Any]) -> list[tuple[str, str, str, str]]:
        lpar = kwargs.get("lpar_name_or_uuid")
        return sorted(
            row for row in self.mappings if lpar is None or row[1] == LPAR_UUID
        )

    def _mount(self, name: str) -> tuple[str, Any]:
        if name not in self.media:
            return "FAIL", _failure(f"HMCError: no media {name}")
        if self.mount_fails_leaving_adapter:
            self.vios_rows.add("12,sys-A-lp3,3")
            return "FAIL", _failure("HMCError: HTTP 500 REST0269")
        self.mappings.add(("vhost1/vtopt1", LPAR_UUID, "VirtualOpticalMedia", name))
        self.vios_rows.add("12,sys-A-lp3,3")
        self.lpar_rows.add("3,vios-A,12")
        return "PASS", {"lpar_uuid": LPAR_UUID, "change_location": {}}

    def _unmount(self, name: str) -> tuple[str, Any]:
        if self.unmount_fails:
            return "FAIL", _failure("HMCError: HTTP 500")
        rows = {row for row in self.mappings if row[3] == name}
        if not rows:
            return "FAIL", _failure(f"HMCError: Optical mapping for media {name!r}")
        self.mappings -= rows
        if not self.unmount_leaves_adapter:
            self.vios_rows.discard("12,sys-A-lp3,3")
            self.lpar_rows.discard("3,vios-A,12")
        return "PASS", {"mapping_id": "vhost1/vtopt1"}

    def _delete(self, name: str) -> tuple[str, Any]:
        mounted = any(row[3] == name for row in self.mappings)
        if mounted and self.guarded_delete_error:
            return "FAIL", _failure(self.guarded_delete_error)
        if mounted and self.guarded_delete_fails_listing:
            self.listing_fails = True
        if mounted and not self.guarded_delete_allowed:
            if self.guarded_refusal_drops_media:
                self.media.pop(name)
            return "FAIL", _local_refusal(
                "hmc_delete_optical_media",
                f"Cannot delete optical media {name!r}: it is mounted on "
                f"1 LPAR(s): 'https://hmc.example.test/rest/api/uom/LogicalPartition/{LPAR_UUID}'. "
                "Unmount the media first.",
            )
        self.media.pop(name, None)
        return "PASS", {}

    async def call(self, _client, tool: str, **kwargs: Any) -> tuple[str, Any]:
        self.calls.append((tool, kwargs))
        if tool in SYSTEM_SCOPED or "_power_" in tool:
            # Unscoped, another system's partition or VIOS could answer.
            assert kwargs["system_name_or_uuid"] == SYSTEM
        if tool in self.replies:
            return self.replies[tool]
        if tool == "hmc_list_vios":
            return "PASS", [{"UUID": VIOS, "Resource": {"PartitionID": str(VIOS_ID)}}]
        if tool == "hmc_get_lpar":
            return "PASS", _lpar_entry(LPAR)
        if tool == "hmc_list_volume_groups":
            if kwargs["vios_name_or_uuid"] == OTHER_VIOS:
                return self.other_groups
            return "PASS", [
                {"uuid": self.root_uuid, "name": "rootvg", "free_space_gib": 100},
                {
                    "uuid": self.configured_vg,
                    "name": self.configured_name,
                    "free_space_gib": 64,
                },
            ]
        if tool == "hmc_get_media_repository":
            if self.repository_read_fails:
                return "FAIL", _failure("HMCError: HTTP 500")
            vg = kwargs["vg_uuid"]
            holds = vg == self.repository_vg or (self.second_holder and vg != ROOTVG)
            return "PASS", _repository(self.repository_size) if holds else None
        if tool == "hmc_create_media_repository":
            self.repository_vg = kwargs["vg_uuid"]
            return "PASS", {}
        if tool == "hmc_list_optical_media":
            if self.listing_fails:
                self.listing_fails = False
                return "FAIL", _failure("HMCError: HTTP 500")
            return "PASS", [{"name": n, "size_mib": s} for n, s in self.media.items()]
        if tool == "hmc_create_optical_media":
            self.media[kwargs["media_name"]] = kwargs["size_mib"]
            return "PASS", {}
        if tool == "hmc_upload_iso":
            name = kwargs["media_name"]
            if name in self.media:
                return "FAIL", _local_refusal(
                    "hmc_upload_iso",
                    f"Media name '{name}' already exists in repository. "
                    "Use a different name or delete the existing media first.",
                )
            self.media[name] = 1024
            self.uploads += 1
            return "PASS", {"status": "uploaded", "media_name": name}
        if tool == "hmc_delete_optical_media":
            return self._delete(kwargs["media_name"])
        if tool == "hmc_mount_optical_media":
            return self._mount(kwargs["media_name"])
        if tool == "hmc_unmount_optical_media":
            return self._unmount(kwargs["media_name"])
        if tool == "hmc_list_storage_mappings":
            return "PASS", [
                dict(zip(("id", "lpar_uuid", "backing_kind", "backing_name"), row))
                for row in self._scoped(kwargs)
            ]
        if tool == "hmc_list_optical_mappings":
            return "PASS", [
                self._raw_optical(row)
                for row in self._scoped(kwargs)
                if row[2] == "VirtualOpticalMedia"
            ]
        if tool == "hmc_run_command":
            rows = (
                self.vios_rows
                if f"lpar_ids={VIOS_ID}" in kwargs["cmd"]
                else self.lpar_rows
            )
            return "PASS", "\n".join(sorted(rows)) or "No results were found."
        if tool == "hmc_get_lpar_state":
            return "PASS", self.lpar_state
        if tool == "hmc_read_lpar_boot_order":
            return "PASS", self.boot_order
        if tool == "hmc_power_on_lpar" and self.power_on_fails:
            return "FAIL", _failure("HMCError: boot job failed")
        if "_power_" in tool:
            self.lpar_state = "Running" if "_on_" in tool else "Not Activated"
        if tool == "hmc_set_lpar_boot_order":
            pending = " ".join(kwargs["devices"])
            self.boot_order = self.boot_order | {"pending_boot_string": pending}
        if tool == "hmc_delete_media_repository":
            if self.media:
                return "FAIL", _failure("HMCError: Cannot delete media repository")
            self.repository_vg = None
            return "PASS", {}
        return "PASS", {}


@pytest.fixture
def arm(monkeypatch, tmp_path):
    return _make_arm(monkeypatch, tmp_path)


def _make_arm(monkeypatch, tmp_path):
    """A fresh run state on synthetic names, and the HMC it talks to."""
    config = replace(
        live_config.LiveTestConfig(),
        system_name=SYSTEM,
        lp3_name=LPAR,
        iso_path=str(tmp_path / "absent.iso"),
        iso_media_name="install.iso",
        protected_lpar_names=("vios-A",),
    )
    state = runner.RunState(config=config)
    hmc = FakeHMC(
        configured_vg=CONFIGURED_VG, configured_name=config.vdisk_volume_group_name
    )
    monkeypatch.setattr(runner.RunState, "call", hmc.call)
    monkeypatch.setattr(state.iso_http_server, "start", lambda _config: None)
    return state, hmc


async def _run(state, *subtasks: int) -> None:
    for number in subtasks:
        await runner.SUBTASKS[number](None, state)
    for row in state.results:
        _, marker, command = str(row.get("note", "")).partition("(hmcpctl storage ")
        if not marker:
            continue
        command = command.rsplit(")", 1)[0]
        tokens = shlex.split(command)
        root = get_command(cli.app)
        storage = root.commands["storage"]
        leaf = storage.get_command(click.Context(storage), tokens[0])
        assert leaf is not None
        with leaf.make_context(tokens[0], tokens[1:]):
            pass


def _observations(state) -> dict[str, list[dict[str, Any]]]:
    seen: dict[str, list[dict[str, Any]]] = {}
    for row in state.observations:
        seen.setdefault(row["operation"], []).append(row["observation"])
    return seen


def _results(state, operation: str) -> list[str]:
    return [o["result"] for o in _observations(state).get(operation, [])]


def _manual(state) -> list[dict[str, Any]]:
    return [r for r in state.results if "MANUAL RECOVERY" in str(r.get("note", ""))]


def _while_mounted(state) -> dict[str, Any]:
    (row,) = [r for r in state.results if r["tool"].endswith("(while mounted)")]
    return row


def _delete_row(state) -> dict[str, Any]:
    (row,) = [r for r in state.results if r["tool"] == "hmc_delete_optical_media"]
    return row


def _refusal_unverified(state) -> list[dict[str, Any]]:
    return [
        r
        for r in state.results
        if r["tool"] == "hmc_delete_optical_media (refusal unverified)"
    ]


def _mutations(hmc) -> list[tuple[str, dict[str, Any]]]:
    return [(tool, kwargs) for tool, kwargs in hmc.calls if tool in MUTATIONS]


# ---------------------------------------------------------------------------
# The whole arm on a VIOS that already holds an operator repository
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_arm_round_trips_a_blank_medium_and_leaves_the_vios_as_found(arm):
    state, hmc = arm
    before = hmc.snapshot()

    await _run(state, *WHOLE_ARM)

    assert hmc.snapshot() == before
    for operation in (
        "media.get_repository",
        "media.list",
        "media.create",
        "media.mount",
        "media.unmount",
        "media.delete",
        "storage.list_mappings",
    ):
        assert _results(state, operation) == ["passed"], operation
    assert _results(state, "media.list_mappings") == ["passed", "passed"]
    assert _manual(state) == []
    assert state.artifacts.vmedia_vg_uuid == ROOTVG
    assert state.artifacts.vmedia_blank_name is None


@pytest.mark.asyncio
async def test_the_arm_never_touches_the_operators_media_or_mapping(arm):
    state, hmc = arm

    await _run(state, *WHOLE_ARM)

    touched = {kwargs.get("media_name") for _, kwargs in _mutations(hmc)}
    assert OPERATOR_MEDIA not in touched
    assert touched <= {
        None,
        *(n for n in touched if n and n.startswith("hmcpctl_live_")),
    }
    assert not {"hmc_create_media_repository", "hmc_delete_media_repository"} & {
        tool for tool, _ in hmc.calls
    }


@pytest.mark.asyncio
async def test_without_an_iso_the_upload_and_boot_are_gaps_and_nothing_powers_on(arm):
    state, hmc = arm

    await _run(state, *WHOLE_ARM)

    tools = {tool for tool, _ in hmc.calls}
    assert not {"hmc_upload_iso", "hmc_power_on_lpar", "hmc_power_off_lpar"} & tools
    assert "media.upload_iso" not in _observations(state)
    skipped = [r for r in state.results if r["subtask"] in (18, 20)]
    assert skipped and all(r["status"] == "SKIP" for r in skipped)
    assert all("gap" in r["note"] for r in skipped)


@pytest.mark.asyncio
async def test_repository_create_and_delete_are_gaps_when_one_exists(arm):
    state, _ = arm

    await _run(state, 16, 17)

    skips = {r["tool"]: r["note"] for r in state.results if r["status"] == "SKIP"}
    assert "VIOS with no media repository" in skips["hmc_create_media_repository"]
    assert (
        "VIOS with no media repository" in skips["hmc_delete_media_repository (main)"]
    )
    assert "media.create_repository" not in _observations(state)


# ---------------------------------------------------------------------------
# ST16 — repository discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_st16_creates_only_when_no_group_holds_a_repository(arm):
    state, hmc = arm
    hmc.repository_vg = None

    await _run(state, 16)

    assert [t for t, _ in _mutations(hmc)] == ["hmc_create_media_repository"]
    assert state.artifacts.vmedia_repo_created
    assert state.artifacts.vmedia_vg_uuid == CONFIGURED_VG
    assert state.observations == []


@pytest.mark.asyncio
@pytest.mark.parametrize("restore_fails", [False, True])
async def test_st17_owned_repository_roundtrip_and_failed_restoration(
    arm, monkeypatch, restore_fails
):
    state, hmc = arm
    hmc.repository_vg = None
    hmc.media.clear()
    hmc.mappings = {DISK_MAPPING}
    await _run(state, 16)
    assert state.artifacts.vmedia_repo_created
    before = hmc.snapshot()
    hmc.calls.clear()
    original = hmc.call

    async def call(_state, client, tool, **kwargs):
        if (
            restore_fails
            and tool == "hmc_create_media_repository"
            and kwargs["size_mib"] == state.config.vmedia_repository_size_mib
        ):
            hmc.calls.append((tool, kwargs))
            return "FAIL", _failure("repository restoration refused")
        return await original(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    await _run(state, 17)
    assert [tool for tool, _ in hmc.calls] == [
        "hmc_delete_media_repository",
        "hmc_create_media_repository",
        "hmc_get_media_repository",
        "hmc_list_optical_media",
        "hmc_delete_media_repository",
        "hmc_get_media_repository",
        "hmc_create_media_repository",
    ]
    assert all(
        kwargs["vios_name_or_uuid"] == VIOS and kwargs["vg_uuid"] == hmc.configured_vg
        for _, kwargs in hmc.calls
    )
    assert [
        kwargs["size_mib"]
        for tool, kwargs in hmc.calls
        if tool == "hmc_create_media_repository"
    ] == [
        state.config.vmedia_short_repository_size_mib,
        state.config.vmedia_repository_size_mib,
    ]
    if restore_fails:
        assert state.artifacts.vmedia_repo_pending == CONFIGURED_VG
        assert hmc.repository_vg is None
        assert not state.artifacts.vmedia_repo_created
        assert state.artifacts.vmedia_vg_uuid is None
        assert state.results[-1]["status"] == "FAIL"
    else:
        assert hmc.snapshot() == before
        assert state.artifacts.vmedia_repo_created
        assert state.artifacts.vmedia_vg_uuid == hmc.configured_vg
        assert state.results[-1]["status"] == "PASS"


@pytest.mark.asyncio
async def test_st16_records_a_failed_repository_read_as_failed_not_skipped(arm):
    state, hmc = arm
    hmc.repository_read_fails = True

    await _run(state, 16)

    assert _results(state, "media.get_repository") == ["failed"]
    assert state.artifacts.vmedia_vg_uuid is None
    assert _mutations(hmc) == []


@pytest.mark.asyncio
async def test_st16_refuses_two_holders(arm):
    state, hmc = arm
    hmc.second_holder = True

    await _run(state, 16, 19)

    assert state.artifacts.vmedia_vg_uuid is None
    assert _mutations(hmc) == []


@pytest.mark.asyncio
async def test_st16_reads_the_repository_size_as_decimal_gib():
    assert vmedia.repository_fields(_repository("10.0")) == ("VMLibrary", 10)
    assert vmedia.repository_fields(_repository("ten")) == ("VMLibrary", None)
    assert vmedia.repository_fields(None) == (None, None)


@pytest.mark.asyncio
async def test_st16_rederives_the_group_a_restored_document_named(arm):
    state, hmc = arm
    state.artifacts.vmedia_vg_uuid = "stale-vg"
    hmc.repository_read_fails = True

    await _run(state, 16)

    assert state.artifacts.vmedia_vg_uuid is None


# ---------------------------------------------------------------------------
# ST19 — the blank-medium round trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_protected_test_partition_is_a_gap_and_the_arm_continues(arm, tmp_path):
    """The operator's protected list stops ST19 and ST20 before any HMC call."""
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    state.config = replace(
        state.config, iso_path=str(iso), protected_lpar_names=(LPAR,)
    )
    await _run(state, 16)
    before = len(hmc.calls)

    await _run(state, 19, 20)

    assert hmc.calls[before:] == []
    skips = [r for r in state.results if r["subtask"] in (19, 20)]
    assert skips and all(r["status"] == "SKIP" for r in skips)
    assert all(
        "protected by operator config" in r["note"] and "(gap)" in r["note"]
        for r in skips
    )
    assert not {"media.create", "media.mount", "media.unmount", "media.delete"} & set(
        _observations(state)
    )

    await _run(state, 21, 22)

    assert _results(state, "media.list_mappings") == ["passed"]
    assert not {"hmc_mount_optical_media", "hmc_unmount_optical_media"} & {
        t for t, _ in hmc.calls
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["foreign", "missing", "other-medium", "duplicate"])
async def test_st19_rejects_unconfirmed_mount(arm, monkeypatch, reply):
    state, hmc = arm
    hmc.mappings = {DISK_MAPPING}

    async def scripted(_self, client, tool, **kwargs):
        status, data = await hmc.call(client, tool, **kwargs)
        if tool == "hmc_list_optical_mappings" and data:
            if reply == "foreign":
                data[0]["AssociatedLogicalPartition"]["href"] = (
                    "/LogicalPartition/other"
                )
            elif reply == "missing":
                data = []
            elif reply == "duplicate":
                data *= 2
            else:
                data[0]["Storage"]["VirtualOpticalMedia"]["MediaName"] = "foreign.iso"
        return status, data

    monkeypatch.setattr(runner.RunState, "call", scripted)
    await _run(state, 16, 19)
    assert _results(state, "media.list_mappings") == ["failed"]
    assert _results(state, "media.mount") == ["failed"]


@pytest.mark.asyncio
async def test_st19_skips_when_the_partition_is_running(arm):
    state, hmc = arm
    hmc.lpar_state = "Running"

    await _run(state, 16, 19)

    assert _mutations(hmc) == []
    assert any("Running" in r["note"] for r in state.results if r["status"] == "SKIP")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size", "media", "reason"),
    [
        ("2", {OPERATOR_MEDIA: 2048}, "< 1024 MiB"),
        ("10", {OPERATOR_MEDIA: None}, "size is unknown"),
    ],
)
async def test_st19_skips_without_room_for_the_blank_medium(arm, size, media, reason):
    state, hmc = arm
    hmc.repository_size, hmc.media = size, media

    await _run(state, 16, 19)

    assert _mutations(hmc) == []
    assert any(reason in r["note"] for r in state.results if r["status"] == "SKIP")


@pytest.mark.asyncio
async def test_st19_names_the_blank_medium_before_creating_it(arm, monkeypatch):
    state, hmc = arm
    seen = []
    original = hmc.call

    async def spy(_state, _client, tool, **kwargs):
        if tool == "hmc_create_optical_media":
            seen.append(state.artifacts.vmedia_blank_name)
        return await original(_client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", spy)
    await _run(state, 16, 19)

    assert seen and seen[0].startswith(vmedia.BLANK_PREFIX)
    assert len(seen[0]) == len(vmedia.BLANK_PREFIX) + 8


@pytest.mark.asyncio
async def test_a_failed_mount_that_leaves_an_adapter_is_reported_not_removed(arm):
    state, hmc = arm
    hmc.mount_fails_leaving_adapter = True

    await _run(state, 16, 19)

    assert _results(state, "media.mount") == ["failed"]
    assert [o["cleanup"] for o in _observations(state)["media.mount"]] == ["failed"]
    assert "12,sys-A-lp3,3" in str(_manual(state))
    # The medium was never mounted, so it is still removed.
    assert not any(n.startswith(vmedia.BLANK_PREFIX) for n in hmc.media)
    assert "hmc_unmount_optical_media" not in {t for t, _ in hmc.calls}


@pytest.mark.asyncio
async def test_an_unmount_that_fails_stops_before_the_delete_and_st22_clears_it(arm):
    state, hmc = arm
    hmc.unmount_fails = True

    await _run(state, 16, 19)

    assert _results(state, "media.unmount") == ["failed"]
    assert _results(state, "media.mount") == ["failed"]
    assert "media.delete" not in _observations(state)
    assert "unmount-optical-media" in str(_manual(state))
    deletes = [k for t, k in hmc.calls if t == "hmc_delete_optical_media"]
    assert len(deletes) == 1  # only the guarded attempt

    hmc.unmount_fails = False
    before_teardown = len(hmc.calls)
    await _run(state, 22)

    teardown = _mutations(replace(hmc, calls=hmc.calls[before_teardown:]))
    assert [t for t, _ in teardown] == [
        "hmc_unmount_optical_media",
        "hmc_delete_optical_media",
    ]
    assert all(k["media_name"].startswith(vmedia.BLANK_PREFIX) for _, k in teardown)
    assert hmc.media == {OPERATOR_MEDIA: 2048}
    assert state.artifacts.vmedia_blank_name is None


@pytest.mark.asyncio
async def test_an_unmount_that_leaves_the_adapter_pair_fails_its_compare(arm):
    state, hmc = arm
    hmc.unmount_leaves_adapter = True

    await _run(state, 16, 19)

    unmount = _observations(state)["media.unmount"][0]
    assert unmount["result"] == "failed"
    assert "adapters-equal-baseline" not in unmount["assertions"]
    assert _manual(state)
    assert _results(state, "media.delete") == ["passed"]


@pytest.mark.asyncio
async def test_a_delete_the_guard_lets_through_while_mounted_fails(arm):
    state, hmc = arm
    hmc.guarded_delete_allowed = True

    await _run(state, 16, 19)

    delete = _observations(state)["media.delete"][0]
    assert delete["result"] == "failed"
    assert "refused-while-mounted" not in delete["assertions"]
    assert "refused-while-mounted" in _delete_row(state)["note"]
    assert not _refusal_unverified(state)


@pytest.mark.asyncio
async def test_the_guards_refusal_while_mounted_is_expected_not_failed(arm):
    state, _hmc = arm

    await _run(state, 16, 19)

    assert _while_mounted(state)["status"] == "PASS"
    assert (
        "refused-while-mounted" in _observations(state)["media.delete"][0]["assertions"]
    )
    assert not [r for r in state.results if r["status"] == "FAIL"]


@pytest.mark.asyncio
async def test_a_delete_that_fails_for_another_reason_while_mounted_fails(arm):
    state, hmc = arm
    hmc.guarded_delete_error = "HMCError: HTTP 500 REST0269"

    await _run(state, 16, 19)

    assert _while_mounted(state)["status"] == "FAIL"
    delete = _observations(state)["media.delete"][0]
    assert "refused-while-mounted" not in delete["assertions"]


@pytest.mark.asyncio
async def test_a_refusal_whose_medium_left_the_listing_is_not_counted_refused(arm):
    state, hmc = arm
    hmc.guarded_refusal_drops_media = True

    await _run(state, 16, 19)

    assert _while_mounted(state)["status"] == "FAIL"
    delete = _observations(state)["media.delete"][0]
    assert "refused-while-mounted" not in delete["assertions"]
    assert delete["result"] == "failed"


@pytest.mark.asyncio
async def test_a_refusal_followed_by_an_unreadable_listing_is_unverified(arm):
    state, hmc = arm
    hmc.guarded_delete_fails_listing = True

    await _run(state, 16, 19)

    assert _while_mounted(state)["status"] == "FAIL"
    (listing,) = [
        r
        for r in state.results
        if r["tool"] == "hmc_list_optical_media (after the guarded delete)"
    ]
    assert listing["status"] == "FAIL"
    (unverified,) = _refusal_unverified(state)
    assert unverified["result"] == "skipped"
    assert "listing" in unverified["note"]
    delete = _observations(state)["media.delete"][0]
    assert "refused-while-mounted" not in delete["assertions"]
    assert delete["result"] == "passed"
    assert "refused-while-mounted" not in _delete_row(state)["note"]
    # The final delete's own listing confirms removal, so nothing is left to recover.
    assert not _manual(state)


@pytest.mark.asyncio
async def test_an_accepted_delete_with_an_unreadable_listing_still_fails(arm):
    state, hmc = arm
    hmc.guarded_delete_allowed = True
    hmc.guarded_delete_fails_listing = True

    await _run(state, 16, 19)

    delete = _observations(state)["media.delete"][0]
    assert delete["result"] == "failed"
    assert "refused-while-mounted" in _delete_row(state)["note"]
    assert not _refusal_unverified(state)


# ---------------------------------------------------------------------------
# ST18 — the ISO upload, when an ISO exists
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_st18_uploads_under_a_run_tagged_name_and_removes_it(arm, tmp_path):
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    state.config = replace(state.config, iso_path=str(iso))

    await _run(state, 16, 18)

    (upload,) = _observations(state)["media.upload_iso"]
    assert upload["result"] == "passed"
    assert upload["cleanup"] == "passed"
    names = {k["media_name"] for t, k in hmc.calls if t == "hmc_upload_iso"}
    (name,) = names
    assert name.startswith("install_") and name.endswith(".iso") and len(name) == 20
    assert hmc.media == {OPERATOR_MEDIA: 2048}
    assert state.artifacts.vmedia_iso_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "collision_status", "expected_exit"),
    [
        ("expected", "PASS", 0),
        ("accepted", "FAIL", 1),
        ("unrelated", "FAIL", 1),
        ("invalid-dispatch", "FAIL", 1),
        ("cleanup-failure", "PASS", 1),
    ],
)
async def test_st18_runner_exit_and_results(
    arm, tmp_path, monkeypatch, reply, collision_status, expected_exit
):
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    config = replace(state.config, iso_path=str(iso))
    results = tmp_path / "results.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(http_fixture.IsoHttpServer, "start", lambda self, config: None)

    async def call(_state, client, tool, **kwargs):
        if tool == "hmc_upload_iso" and kwargs["media_name"] in hmc.media:
            if reply == "accepted":
                return "PASS", {"status": "uploaded"}
            if reply == "unrelated":
                return "FAIL", _failure("HMCError: HTTP 503 password=fixture-secret")
            if reply == "invalid-dispatch":
                return "FAIL", observation.CallFailure(
                    "InvalidDispatch", "already exists in repository", "", None, False
                )
        if tool == "hmc_delete_optical_media" and reply == "cleanup-failure":
            return "FAIL", _failure("HMCError: delete failed")
        return await hmc.call(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    hmc_config = offline_hmc_config()
    assert (
        await runner.main(16, str(results), config=config, hmc_config=hmc_config) == 0
    )
    assert (
        await runner.main(18, str(results), config=config, hmc_config=hmc_config)
        == expected_exit
    )

    rows = json.loads(results.read_text())["results"]
    (collision,) = [
        r for r in rows if r["tool"] == "hmc_upload_iso (same-name reupload)"
    ]
    assert collision["status"] == collision_status
    (verified,) = [
        r
        for r in rows
        if r["tool"] == "hmc_upload_iso (round trip)"
        and r["result"] in {"passed", "failed"}
        and "MANUAL" not in r["note"]
    ]
    assert verified["status"] == ("FAIL" if expected_exit else "PASS")
    if reply in {"accepted", "unrelated", "invalid-dispatch"}:
        assert "reupload-refused" in verified["note"]
    if reply == "unrelated":
        assert "HTTP 503" in collision["data"]
        assert "fixture-secret" not in results.read_text()
    (name,) = {k["media_name"] for t, k in hmc.calls if t == "hmc_upload_iso"}
    assert hmc.media == (
        {OPERATOR_MEDIA: 2048, name: 1024}
        if reply == "cleanup-failure"
        else {OPERATOR_MEDIA: 2048}
    )
    if reply == "cleanup-failure":
        assert "cleanup failed" in verified["note"]


def test_the_iso_name_keeps_the_configured_stem_and_suffix():
    config = replace(live_config.LiveTestConfig(), iso_media_name="boot.media.iso")

    first, second = vmedia.iso_media_name(config), vmedia.iso_media_name(config)

    assert first.startswith("boot.media_") and first.endswith(".iso")
    assert first != second


# ---------------------------------------------------------------------------
# ST21 — the mapping reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_st21_fails_an_optical_entry_without_an_identity(arm):
    state, hmc = arm
    hmc.optical_id_missing = True

    await _run(state, 16, 21)

    assert _results(state, "storage.list_mappings") == ["failed"]
    assert _results(state, "media.list_mappings") == ["failed"]


@pytest.mark.asyncio
async def test_st21_records_an_empty_partition_listing_as_non_promoting(arm):
    state, hmc = arm
    hmc.mappings = {("vhost5/vtscsi5", "OTHER-LPAR", "VirtualDisk", "d")}

    await _run(state, 16, 21)

    assert "storage.list_mappings" not in _observations(state)
    assert "media.list_mappings" not in _observations(state)
    empties = [r for r in state.results if r["tool"].endswith("(empty)")]
    assert {r["result"] for r in empties} == {"observed"}


# ---------------------------------------------------------------------------
# ST22 — teardown touches only what the run created
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_st22_without_run_media_mutates_nothing_in_an_operator_repository(arm):
    state, hmc = arm
    await _run(state, 16)

    await _run(state, 22)

    assert _mutations(hmc) == []


@pytest.mark.asyncio
async def test_st22_removes_only_the_repository_this_run_created(arm):
    state, hmc = arm
    hmc.repository_vg = None
    hmc.media = {}
    hmc.mappings = {DISK_MAPPING}

    await _run(state, 16, 19, 22)

    assert [t for t, _ in _mutations(hmc)][-1] == "hmc_delete_media_repository"
    assert hmc.repository_vg is None
    assert not state.artifacts.vmedia_repo_created


# ---------------------------------------------------------------------------
# ST20 — boot from the run's ISO, only when one exists
# ---------------------------------------------------------------------------


@pytest.fixture
def with_iso(arm, tmp_path):
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    state.config = replace(state.config, iso_path=str(iso))
    return state, hmc


@pytest.mark.parametrize(
    ("reported", "sets", "skip_reason"),
    [
        (
            {
                "pending_boot_string": BOOT_LAN,
                "boot_device_list": f"{BOOT_DISK} {BOOT_LAN}",
            },
            [[BOOT_DISK, BOOT_LAN], [BOOT_LAN]],
            None,
        ),
        (
            {"pending_boot_string": None, "boot_device_list": BOOT_DISK},
            [],
            "REST0126",
        ),
        (
            {"pending_boot_string": BOOT_LAN, "boot_device_list": None},
            [],
            "no boot device list",
        ),
        (
            {"pending_boot_string": "cd disk", "boot_device_list": BOOT_DISK},
            [],
            "cannot be restored",
        ),
    ],
)
@pytest.mark.asyncio
async def test_st20_writes_only_a_boot_order_it_can_restore(
    with_iso, reported, sets, skip_reason
):
    state, hmc = with_iso
    hmc.boot_order = reported

    await _run(state, 16, 20, 22)

    assert [
        k["devices"] for t, k in hmc.calls if t == "hmc_set_lpar_boot_order"
    ] == sets
    skipped = [
        r
        for r in state.results
        if r["tool"] == "hmc_set_lpar_boot_order (boot device list)"
        and r["status"] == "SKIP"
    ]
    if skip_reason is None:
        assert skipped == []
    else:
        assert len(skipped) == 1 and skip_reason in skipped[0]["note"]
    assert state.artifacts.vmedia_orig_boot_order == []
    assert hmc.media == {OPERATOR_MEDIA: 2048}


@pytest.mark.asyncio
async def test_st20_restores_boot_order_and_unmounts_after_a_failed_boot(with_iso):
    state, hmc = with_iso
    hmc.power_on_fails = True
    before = hmc.snapshot()

    await _run(state, 16, 20, 22)

    tools = [t for t, _ in hmc.calls]
    assert "hmc_unmount_optical_media" in tools
    assert tools.count("hmc_set_lpar_boot_order") == 2
    assert state.artifacts.vmedia_mapping_uuid is None
    assert hmc.snapshot() == before


# ---------------------------------------------------------------------------
# A restored results document never hands the arm an operator object
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_restored_untagged_medium_name_is_never_removed(arm):
    """The arm before #1347 recorded the first listed medium as its ISO."""
    state, hmc = arm
    state.artifacts.vmedia_iso_name = OPERATOR_MEDIA
    before = hmc.snapshot()

    await _run(state, 16, 22)

    assert _mutations(hmc) == []
    assert hmc.snapshot() == before


@pytest.mark.asyncio
async def test_restored_ownership_never_claims_an_existing_repository(arm):
    state, hmc = arm
    hmc.repository_vg = CONFIGURED_VG
    state.artifacts.vmedia_repo_created = True
    state.artifacts.vg_uuid = CONFIGURED_VG
    state.artifacts.vdisk_vg_name = state.config.vdisk_volume_group_name

    await _run(state, 16, 17, 22)

    assert not {"hmc_delete_media_repository", "hmc_create_media_repository"} & {
        t for t, _ in hmc.calls
    }
    assert not state.artifacts.vmedia_repo_created
    assert "no longer treated as owned" in str(_manual(state))


@pytest.mark.asyncio
async def test_a_failed_upload_does_not_block_the_boot_in_the_same_run(arm, tmp_path):
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    state.config = replace(state.config, iso_path=str(iso))
    original = hmc.call
    uploads = 0

    async def first_upload_fails(_self, _client, tool, **kwargs):
        nonlocal uploads
        if tool == "hmc_upload_iso":
            uploads += 1
            if uploads == 1:
                return "FAIL", _failure("HMCError: HTTP 500")
        return await original(_client, tool, **kwargs)

    runner.RunState.call = first_upload_fails
    try:
        await _run(state, 16, 18, 20, 22)
    finally:
        runner.RunState.call = original

    assert "hmc_power_on_lpar" in {t for t, _ in hmc.calls}
    assert hmc.media == {OPERATOR_MEDIA: 2048}


@pytest.mark.asyncio
async def test_a_restored_run_medium_blocks_a_new_one_until_teardown(arm):
    """Overwriting the recorded name would hide the earlier medium from ST22."""
    state, hmc = arm
    earlier = f"{vmedia.BLANK_PREFIX}0a1b2c3d"
    hmc.media[earlier] = 1024
    state.artifacts.vmedia_blank_name = earlier
    state.artifacts.vios_uuid, state.artifacts.lp3_uuid = VIOS, LPAR_UUID

    await _run(state, 16, 19)

    assert "hmc_create_optical_media" not in {t for t, _ in hmc.calls}
    assert state.artifacts.vmedia_blank_name == earlier

    await _run(state, 22)

    assert earlier not in hmc.media
    assert state.artifacts.vmedia_blank_name is None


@pytest.mark.asyncio
async def test_st18_reports_an_upload_it_cannot_confirm_removed(arm, tmp_path):
    state, hmc = arm
    iso = tmp_path / "install.iso"
    iso.write_bytes(b"iso")
    state.config = replace(state.config, iso_path=str(iso))
    await _run(state, 16)
    original = hmc.call
    lists = 0

    async def flaky(_self, _client, tool, **kwargs):
        nonlocal lists
        if tool == "hmc_list_optical_media":
            lists += 1
            if lists == 2:
                return "FAIL", _failure("HMCError: HTTP 500")
        return await original(_client, tool, **kwargs)

    runner.RunState.call = flaky
    try:
        await _run(state, 18)
    finally:
        runner.RunState.call = original

    (upload,) = _observations(state)["media.upload_iso"]
    assert upload["cleanup"] == "failed"
    assert "delete-media" in str(_manual(state))


@pytest.mark.asyncio
async def test_a_mapping_lost_by_the_unmount_is_a_manual_row(arm, monkeypatch):
    state, hmc = arm
    original = hmc._unmount

    def lossy(name):
        result = original(name)
        hmc.mappings.discard(OPERATOR_MAPPING)
        return result

    monkeypatch.setattr(hmc, "_unmount", lossy)
    await _run(state, 16, 19)

    unmount = _observations(state)["media.unmount"][0]
    assert "mappings-equal-baseline" not in unmount["assertions"]
    assert OPERATOR_MEDIA in str(_manual(state))


# ---------------------------------------------------------------------------
# Every media call names the managed system, so none waits on LPAR parent
# discovery (#1408)
# ---------------------------------------------------------------------------

MEDIA_TOOLS = {
    "hmc_create_optical_media",
    "hmc_delete_optical_media",
    "hmc_mount_optical_media",
    "hmc_unmount_optical_media",
}


def _assert_media_calls_scoped(hmc, *required: str) -> None:
    media = [(tool, kwargs) for tool, kwargs in hmc.calls if tool in MEDIA_TOOLS]
    assert set(required) <= {tool for tool, _ in media}
    unscoped = [
        tool for tool, kwargs in media if kwargs.get("system_name_or_uuid") != SYSTEM
    ]
    assert unscoped == []


@pytest.mark.asyncio
async def test_the_round_trip_scopes_every_media_call_to_the_system(arm):
    state, hmc = arm

    await _run(state, *WHOLE_ARM)

    _assert_media_calls_scoped(hmc, *MEDIA_TOOLS)
    mounts = [k["lpar_name_or_uuid"] for t, k in hmc.calls if "mount_optical" in t]
    assert set(mounts) == {LPAR_UUID}


@pytest.mark.asyncio
async def test_the_boot_test_scopes_its_mount_and_cleanup_unmount(
    with_iso, monkeypatch
):
    state, hmc = with_iso
    hmc.power_on_fails = True
    original = hmc._mount

    def with_mapping_id(name):
        # A response that includes a UUID uses the same scoped cleanup.
        status, data = original(name)
        return status, {**data, "UUID": "0000BBBB-0000-4000-8000-000000000001"}

    monkeypatch.setattr(hmc, "_mount", with_mapping_id)

    await _run(state, 16, 20)

    _assert_media_calls_scoped(
        hmc, "hmc_mount_optical_media", "hmc_unmount_optical_media"
    )


@pytest.mark.asyncio
async def test_boot_cleanup_refuses_an_unowned_iso(with_iso):
    state, hmc = with_iso
    state.artifacts.vmedia_iso_name = OPERATOR_MEDIA
    state.artifacts.vmedia_mapping_uuid = "unrelated"
    await vmedia._restore_boot_configuration(None, state, VIOS, LPAR_UUID)
    assert not _mutations(hmc)
    assert state.results[0]["status"] == "SKIP"


@pytest.mark.asyncio
@pytest.mark.parametrize("unmount_fails", [False, True])
async def test_attributed_media_names_survive_mount_and_teardown(
    arm, monkeypatch, unmount_fails
):
    state, hmc = arm
    before = hmc.snapshot()
    original = hmc._raw_optical

    def attributed(row):
        mapping = original(row)
        medium = mapping["Storage"]["VirtualOpticalMedia"]
        medium["MediaName"] = {
            "@attrs": {"ksv": "V1_3_0"},
            "text": medium["MediaName"],
        }
        return mapping

    monkeypatch.setattr(hmc, "_raw_optical", attributed)
    hmc.unmount_fails = unmount_fails
    await _run(state, 16, 19)
    assert _results(state, "media.list_mappings") == ["passed"]
    assert _results(state, "media.unmount") == ["failed" if unmount_fails else "passed"]
    hmc.unmount_fails = False
    await _run(state, 22)
    assert hmc.snapshot() == before


@pytest.mark.asyncio
async def test_the_teardown_scopes_its_run_media_unmount_and_delete(arm):
    state, hmc = arm
    hmc.unmount_fails = True
    await _run(state, 16, 19)
    hmc.unmount_fails = False
    hmc.calls.clear()

    await _run(state, 22)

    _assert_media_calls_scoped(
        hmc, "hmc_unmount_optical_media", "hmc_delete_optical_media"
    )


# ---------------------------------------------------------------------------
# Only confirmed targets, and only what the run made (#2525)
# ---------------------------------------------------------------------------

LEFT = f"{vmedia.BLANK_PREFIX}0a1b2c3d"
LEFT_MAPPING = ("vhost1/vtopt1", LPAR_UUID, "VirtualOpticalMedia", LEFT)
TWO_VIOS = [_vios_entry(OTHER_VIOS, "2"), _vios_entry(VIOS, "1")]
UNREADABLE: tuple[str, Any] = ("FAIL", [])


def _refusal(state) -> str:
    return " ".join(r["note"] for r in state.results if r["tool"] == "vmedia targets")


def _left_behind(state, hmc, *, group: str = ROOTVG) -> None:
    """What an interrupted ST19 leaves: a mounted medium, and its saved record."""
    hmc.media[LEFT] = 1024
    hmc.mappings.add(LEFT_MAPPING)
    state.artifacts.vios_uuid = VIOS
    state.artifacts.lp3_uuid = LPAR_UUID
    state.artifacts.vmedia_vg_uuid = group
    state.artifacts.vmedia_blank_name = LEFT


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", [TWO_VIOS, TWO_VIOS[::-1]])
async def test_st16_selects_the_vios_that_lists_the_configured_group(with_iso, listing):
    state, hmc = with_iso
    hmc.replies["hmc_list_vios"] = ("PASS", listing)
    before = hmc.snapshot()

    await _run(state, *WHOLE_ARM)

    assert state.artifacts.vios_uuid == VIOS
    assert state.artifacts.vios_partition_id == 1
    writes = _mutations(hmc)
    assert {"hmc_upload_iso", "hmc_mount_optical_media"} <= {t for t, _ in writes}
    assert {k.get("vios_name_or_uuid", VIOS) for _, k in writes} == {VIOS}
    assert hmc.snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"hmc_list_vios": ("PASS", [])}, "lists no VIOS"),
        ({"hmc_list_vios": UNREADABLE}, "VIOS listing could not be read"),
        ({"hmc_list_vios": ("PASS", [*TWO_VIOS, None])}, "listing could not be read"),
        ({"hmc_list_vios": ("PASS", [_vios_entry("x", "1")])}, "no usable UUID"),
        (
            {
                "hmc_list_vios": (
                    "PASS",
                    {"entries": TWO_VIOS, "unreadable_systems": [1]},
                )
            },
            "listing could not be read",
        ),
        ({"hmc_list_vios": ("PASS", [_vios_entry(VIOS, None)])}, "no usable UUID"),
        ({"other_groups": UNREADABLE}, "volume groups of VIOS 2"),
        ({"other_groups": ("PASS", [{"uuid": "vg-other"}])}, "volume groups of VIOS 2"),
        ({"other_groups": ("PASS", [None])}, "volume groups of VIOS 2"),
        ({"other_groups": "both"}, "2 of the system's 2 VIOSs"),
        ({"configured_name": "elsewhere"}, "0 of the system's 2 VIOSs"),
        ({"hmc_get_lpar": UNREADABLE}, "test partition"),
        ({"hmc_get_lpar": ("PASS", None)}, "test partition"),
        ({"hmc_get_lpar": ("PASS", _lpar_entry("sys-A-lp4"))}, "test partition"),
        ({"root_uuid": None, "repository_vg": None}, "incomplete"),
        (
            {
                "hmc_list_vios": ("PASS", TWO_VIOS[1:]),
                "hmc_list_volume_groups": ("PASS", [None]),
            },
            "incomplete",
        ),
    ],
)
async def test_no_write_without_one_confirmed_target(with_iso, change, reason):
    state, hmc = with_iso
    hmc.replies["hmc_list_vios"] = ("PASS", TWO_VIOS)
    for name, value in change.items():
        if value == "both":
            value = ("PASS", [{"uuid": "vg-2", "name": hmc.configured_name}])
        if name.startswith("hmc_"):
            hmc.replies[name] = value
        else:
            setattr(hmc, name, value)

    await _run(state, *WHOLE_ARM)

    assert _mutations(hmc) == []
    assert reason in str(state.results)
    assert state.vmedia_targets_confirmed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("subtasks", [(16, 17, 18, 19, 20), (18,), (19,), (20,)])
@pytest.mark.parametrize("key", ["vios_uuid", "lp3_uuid"])
@pytest.mark.parametrize("value", [OTHER_VIOS, None])
async def test_a_stale_restored_identity_stops_every_write(
    with_iso, key, value, subtasks
):
    state, hmc = with_iso
    restored = {"vios_uuid": VIOS, "lp3_uuid": LPAR_UUID, "vmedia_vg_uuid": ROOTVG}
    for name, uuid in (restored | {key: value}).items():
        setattr(state.artifacts, name, uuid)
    # What makes a missing identity a lost marker rather than a first run.
    state.artifacts.vmedia_orig_boot_order = [BOOT_DISK]

    await _run(state, *subtasks)

    assert _mutations(hmc) == []
    assert value is None or "test-results-round2.json" in str(state.results)
    named = "by hand, whatever recovery reports" in str(state.results)
    assert named is (key == "lp3_uuid" and value is not None)
    # Recovery can confirm a file without a partition UUID, but not one without a VIOS.
    assert key == "vios_uuid" or "always exits 2" not in str(state.results)
    # The record stays: recovery needs it to find what the earlier run left.
    assert getattr(state.artifacts, key) == value


@pytest.mark.asyncio
@pytest.mark.parametrize("subtask", [18, 19, 20])
@pytest.mark.parametrize("repository_reads", [True, False, None])
async def test_a_subtask_alone_confirms_what_it_restored(
    with_iso, subtask, repository_reads
):
    state, hmc = with_iso
    state.artifacts.vios_uuid = VIOS.lower()
    state.artifacts.lp3_uuid = LPAR_UUID.lower()
    state.artifacts.vmedia_vg_uuid = ROOTVG
    hmc.repository_read_fails = repository_reads is None
    if repository_reads is False:
        hmc.repository_vg = None

    await _run(state, subtask)

    assert bool(_mutations(hmc)) is bool(repository_reads)


@pytest.mark.asyncio
@pytest.mark.parametrize("subtask", [18, 19, 20])
@pytest.mark.parametrize("complete", [True, False])
async def test_a_name_not_known_to_be_free_is_never_recorded(
    with_iso, monkeypatch, subtask, complete
):
    state, hmc = with_iso
    monkeypatch.setattr(vmedia, "_run_tag", lambda: "0a1b2c3d")
    hmc.media |= {LEFT: 1024, "install_0a1b2c3d.iso": 1024}
    before = hmc.snapshot()
    if not complete:
        hmc.replies["hmc_list_optical_media"] = ("PASS", [{}])

    await _run(state, 16, subtask)
    assert vmedia.run_media_names(state) == set()
    await _run(state, 22)

    assert _mutations(hmc) == []
    assert hmc.snapshot() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("subtask", [18, 20])
async def test_a_name_taken_during_the_upload_is_left_alone(
    with_iso, monkeypatch, subtask
):
    state, hmc = with_iso
    original = hmc.call

    async def call(_self, client, tool, **kwargs):
        if tool == "hmc_upload_iso":
            hmc.media[kwargs["media_name"]] = 7
        return await original(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    await _run(state, 16, subtask, 22)

    assert [tool for tool, _ in _mutations(hmc)] == ["hmc_upload_iso"]
    assert 7 in hmc.media.values()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subtask", "tool"),
    [
        (18, "hmc_upload_iso"),
        (19, "hmc_create_optical_media"),
        (20, "hmc_upload_iso"),
    ],
)
async def test_a_medium_that_appears_after_a_failed_reply_is_removed(
    with_iso, subtask, tool
):
    state, hmc = with_iso
    hmc.replies[tool] = ("FAIL", _failure("HMCError: HTTP 500"))
    await _run(state, 16, subtask)
    (late,) = vmedia.run_media_names(state)
    assert late in str(_manual(state))
    hmc.media[late] = 1024

    await _run(state, 22)

    assert hmc.media == {OPERATOR_MEDIA: 2048}
    assert vmedia.run_media_names(state) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["foreign", "unreadable", "unnamed"])
@pytest.mark.parametrize("mount_fails", [True, False])
async def test_st19_keeps_a_medium_that_may_be_mapped_elsewhere(
    arm, monkeypatch, lost, mount_fails
):
    state, hmc = arm
    hmc.mount_fails_leaving_adapter = mount_fails
    original = hmc.call

    async def call(_self, client, tool, **kwargs):
        status, data = await original(client, tool, **kwargs)
        # The last read before the delete is the one after the adapter comparison.
        rows = [r["tool"] for r in state.results]
        last = "post-mount" if mount_fails else "post-unmount"
        if tool == "hmc_list_storage_mappings" and any(
            f"{last} adapters" in row for row in rows
        ):
            if lost == "unreadable":
                return UNREADABLE
            name = state.artifacts.vmedia_blank_name if lost == "foreign" else None
            data.append(
                {
                    "id": "vhost9/vtopt9",
                    "lpar_uuid": OTHER_LPAR,
                    "backing_kind": "VirtualOpticalMedia",
                    "backing_name": name,
                }
            )
        return status, data

    monkeypatch.setattr(runner.RunState, "call", call)
    await _run(state, 16, 19)

    name = state.artifacts.vmedia_blank_name
    assert name in hmc.media
    deletes = [t for t, _ in _mutations(hmc)].count("hmc_delete_optical_media")
    assert deletes == (0 if mount_fails else 1)  # the guarded one, while mounted
    assert "not deleted" in str(_manual(state))


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_st16", [False, True])
async def test_st22_cleans_an_interrupted_run_on_the_second_vios(arm, refused_st16):
    """Alone, or after an ST16 that another VIOS's unreadable rows made refuse."""
    state, hmc = arm
    before = hmc.snapshot()
    _left_behind(state, hmc)
    hmc.replies["hmc_list_vios"] = (
        "PASS",
        [_vios_entry(None, None), _vios_entry(VIOS, "1")],
    )

    await _run(state, *((16, 22) if refused_st16 else (22,)))

    assert hmc.snapshot() == before
    assert [t for t, _ in _mutations(hmc)] == [
        "hmc_unmount_optical_media",
        "hmc_delete_optical_media",
    ]
    assert state.artifacts.vmedia_blank_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "row"),
    [
        (
            {"hmc_list_vios": ("PASS", [_vios_entry(OTHER_VIOS, "2")])},
            "not on the system",
        ),
        ({"hmc_list_vios": UNREADABLE}, "listing could not be read"),
        ({"hmc_get_lpar": UNREADABLE}, "not to the confirmed test partition"),
        ({"foreign": True}, OTHER_LPAR),
        ({"hmc_list_optical_mappings": UNREADABLE}, "mappings could not be read"),
        ({"hmc_list_optical_mappings": ("PASS", [{}])}, "names no medium"),
    ],
)
async def test_st22_leaves_what_it_cannot_confirm(arm, change, row):
    state, hmc = arm
    _left_behind(state, hmc)
    state.artifacts.vmedia_orig_boot_order = [] if "foreign" in change else [BOOT_DISK]
    if change.pop("foreign", False):
        hmc.mappings.remove(LEFT_MAPPING)
        hmc.mappings.add((LEFT_MAPPING[0], OTHER_LPAR, *LEFT_MAPPING[2:]))
    hmc.replies.update(change)
    await _run(state, 22)

    assert not {"hmc_unmount_optical_media", "hmc_delete_optical_media"} & {
        t for t, _ in _mutations(hmc)
    }
    boot = [t for t, _ in hmc.calls].count("hmc_set_lpar_boot_order")
    assert boot == (0 if "hmc_get_lpar" in change or OTHER_LPAR == row else 1)
    assert row in " ".join(_refusal(state).split())
    assert state.artifacts.vmedia_blank_name == LEFT


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["unmount", "delete", "remount"])
async def test_a_failed_cleanup_keeps_the_record(arm, monkeypatch, failing):
    state, hmc = arm
    _left_behind(state, hmc)
    hmc.unmount_fails = failing == "unmount"
    unmount = hmc._unmount

    def remounted(name):
        # Another writer maps the medium again before the delete.
        result = unmount(name)
        hmc.mappings.add((LEFT_MAPPING[0], OTHER_LPAR, *LEFT_MAPPING[2:]))
        return result

    if failing == "remount":
        monkeypatch.setattr(hmc, "_unmount", remounted)
    if failing == "delete":
        hmc.replies["hmc_delete_optical_media"] = ("FAIL", _failure("500"))

    await _run(state, 22)

    assert LEFT in hmc.media
    assert state.artifacts.vmedia_blank_name == LEFT
    deletes = [t for t, _ in _mutations(hmc)].count("hmc_delete_optical_media")
    assert deletes == (1 if failing == "delete" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["targets", "repository", "unclaimed"])
async def test_a_failed_st16_keeps_the_group_of_recorded_media(arm, cause):
    """The group is for ST22; restored ownership of the repository is not acted on."""
    state, hmc = arm
    hmc.repository_vg = hmc.configured_vg
    hmc.media.clear()
    _left_behind(state, hmc, group=hmc.configured_vg)
    state.artifacts.vmedia_repo_created = claimed = cause != "unclaimed"
    state.artifacts.vg_uuid = hmc.configured_vg
    state.artifacts.vdisk_vg_name = hmc.configured_name
    if cause == "targets":
        hmc.replies["hmc_list_vios"] = (
            "PASS",
            [_vios_entry(None, "2"), _vios_entry(VIOS, "1")],
        )
    else:
        hmc.repository_read_fails = True

    await _run(state, 16)
    hmc.repository_read_fails = False
    await _run(state, 17, 18, 19, 20)

    assert _mutations(hmc) == []
    assert state.artifacts.vmedia_vg_uuid == hmc.configured_vg
    assert state.artifacts.vmedia_repo_created is claimed

    await _run(state, 22)

    assert LEFT not in hmc.media
    assert hmc.repository_vg == hmc.configured_vg


@pytest.mark.asyncio
@pytest.mark.parametrize("left", ["medium", "repository"])
async def test_a_record_without_a_vios_does_not_end_clean(arm, left):
    state, hmc = arm
    if left == "medium":
        _left_behind(state, hmc)
    state.artifacts.vmedia_repo_created = left == "repository"
    state.artifacts.vios_uuid = None

    await _run(state, 22)

    assert "names no VIOS" in _refusal(state)  # a FAIL row, so the runner exits 1
    assert _mutations(hmc) == []
    if left == "medium":
        await _run(state, 16)
        assert f"look for {LEFT} on every VIOS" in _refusal(state)
        assert state.artifacts.vmedia_blank_name == LEFT


@pytest.mark.asyncio
async def test_st22_keeps_the_repository_when_the_recorded_vios_is_gone(arm):
    state, hmc = arm
    hmc.repository_vg = None
    await _run(state, 16)
    assert state.artifacts.vmedia_repo_created
    hmc.replies["hmc_list_vios"] = ("PASS", [_vios_entry(OTHER_VIOS, "2")])

    await _run(state, 22)

    assert "hmc_delete_media_repository" not in {t for t, _ in hmc.calls}


# ---------------------------------------------------------------------------
# The release route: an existing repository, one upload, one blank medium (#2526)
# ---------------------------------------------------------------------------

CORE = "vmedia-core"
NEVER_IN_CORE = {
    "hmc_create_media_repository",
    "hmc_delete_media_repository",
    "hmc_power_on_lpar",
    "hmc_power_off_lpar",
    "hmc_set_lpar_boot_order",
}


@pytest.fixture
def core(with_iso):
    state, hmc = with_iso
    state.group = CORE
    return state, hmc


def _failed(state) -> list[str]:
    return [r["tool"] for r in state.results if r["status"] != "PASS"]


@pytest.mark.asyncio
async def test_core_writes_one_iso_and_one_blank_medium_in_order(core):
    state, hmc = core
    before = hmc.snapshot()

    await _run(state, *runner.SUBTASK_GROUPS[CORE])

    writes = _mutations(hmc)
    iso, blank = writes[0][1]["media_name"], writes[3][1]["media_name"]
    assert [(tool, kwargs["media_name"]) for tool, kwargs in writes] == [
        ("hmc_upload_iso", iso),
        ("hmc_upload_iso", iso),  # the same-name upload that must be refused
        ("hmc_delete_optical_media", iso),
        ("hmc_create_optical_media", blank),
        ("hmc_mount_optical_media", blank),
        ("hmc_delete_optical_media", blank),  # refused while mounted
        ("hmc_unmount_optical_media", blank),
        ("hmc_delete_optical_media", blank),
    ]
    assert vmedia.is_run_media_name(iso, "install.iso") and iso.endswith(".iso")
    assert vmedia.is_run_media_name(blank, "install.iso") and blank != iso
    assert hmc.snapshot() == before
    assert _failed(state) == []
    assert 22 not in {row["subtask"] for row in state.results}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"repository_vg": None}, "0 volume groups"),
        ({"second_holder": True}, "2 volume groups"),
        ({"repository_read_fails": True}, "repository could not be read"),
        ({"repository_size": "0"}, "no usable name and size"),
        ({"root_uuid": None}, "volume groups could not be read"),
        ({"hmc_list_volume_groups": UNREADABLE}, "volume groups"),
        ({"hmc_list_vios": UNREADABLE}, "VIOS listing could not be read"),
        ({"hmc_get_lpar": UNREADABLE}, "test partition"),
        ({"iso_path": "absent.iso"}, "no ISO at LIVE_TEST_ISO_PATH"),
        ({"protected_lpar_names": (LPAR,)}, "protected by operator config"),
    ],
)
async def test_core_refuses_before_any_write(core, change, reason):
    state, hmc = core
    for name, value in change.items():
        if name.startswith("hmc_"):
            hmc.replies[name] = value
        elif hasattr(hmc, name):
            setattr(hmc, name, value)
        else:
            state.config = replace(state.config, **{name: value})

    await _run(state, *runner.SUBTASK_GROUPS[CORE])

    assert _mutations(hmc) == []
    assert reason in _refusal(state)
    assert {r["status"] for r in state.results if r["subtask"] in (18, 19)} == {"SKIP"}
    assert 22 not in {row["subtask"] for row in state.results}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "cleanup"),
    [
        ({"mount_fails_leaving_adapter": True}, []),
        ({"unmount_fails": True}, ["hmc_unmount_optical_media"]),
        ({"hmc_list_optical_mappings": UNREADABLE}, []),
    ],
)
async def test_core_failures_touch_only_run_media(core, change, cleanup):
    state, hmc = core
    for name, value in change.items():
        if name.startswith("hmc_"):
            hmc.replies[name] = value
        else:
            setattr(hmc, name, value)
    await _run(state, 16, 18, 19)
    left = vmedia.run_media_names(state)
    hmc.calls.clear()

    await _run(state, 22)

    assert [tool for tool, _ in _mutations(hmc)] == cleanup
    # What is still there is still named, so recovery can look for it.
    assert {n for n in hmc.media if n != OPERATOR_MEDIA} <= vmedia.run_media_names(
        state
    )
    assert left or not vmedia.run_media_names(state)
    assert _failed(state)
    assert not NEVER_IN_CORE & {tool for tool, _ in hmc.calls}


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["", "hmc_list_vios", "hmc_get_lpar"])
async def test_core_teardown_removes_a_leftover_medium_and_nothing_else(core, lost):
    state, hmc = core
    before = hmc.snapshot()
    _left_behind(state, hmc)
    # A record can claim both; this route must still leave them alone.
    state.artifacts.vmedia_orig_boot_order = [BOOT_DISK]
    state.artifacts.vmedia_repo_created = True
    if lost:
        hmc.replies[lost] = UNREADABLE

    await _run(state, 22)

    assert [tool for tool, _ in _mutations(hmc)] == (
        [] if lost else ["hmc_unmount_optical_media", "hmc_delete_optical_media"]
    )
    assert vmedia.run_media_names(state) == ({LEFT} if lost else set())
    assert (hmc.snapshot() == before) is not bool(lost)
    assert bool(_failed(state)) is bool(lost)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["passes", "skips", "is-cancelled"])
async def test_core_exit_status_and_saved_record(core, tmp_path, monkeypatch, ending):
    state, hmc = core
    results = tmp_path / vmedia.CORE_RESULT
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner.evidence, "destination_is_ignored", lambda _path: True)
    monkeypatch.setattr(http_fixture.IsoHttpServer, "start", lambda self, config: None)
    if ending == "skips":
        hmc.lpar_state = "Running"
    hmc.unmount_fails = ending == "is-cancelled"

    async def call(_state, client, tool, **kwargs):
        unmounts = [t for t, _ in hmc.calls].count("hmc_unmount_optical_media")
        if ending == "is-cancelled" and tool == "hmc_get_lpar" and unmounts:
            raise asyncio.CancelledError  # ST22's first call
        return await hmc.call(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    run = runner.main(
        None,
        str(results),
        group=CORE,
        config=state.config,
        hmc_config=offline_hmc_config(),
    )
    if ending == "is-cancelled":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        assert await run == (0 if ending == "passes" else 1)

    saved = json.loads(results.read_text())
    assert saved["run"]["group"] == CORE
    assert saved["run"]["partial"] is (ending == "is-cancelled")
    name = saved["artifacts"]["vmedia_blank_name"]
    assert (name in hmc.media) is (ending == "is-cancelled")


def test_the_core_route_has_one_selection_and_fresh_results(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.evidence, "destination_is_ignored", lambda _path: True)
    result = tmp_path / "test-results-vmedia-core.json"
    # No earlier file is restored, so no other run's media can be in the record.
    assert runner._prepare_selection(None, CORE, str(result)) == ([16, 18, 19, 22], [])
    for subtask, group, name in (
        (22, None, result.name),
        (None, vmedia.BOOT_GROUP, result.name),
        (None, CORE, "test-results-vmedia.json"),
        (18, CORE, result.name),
    ):
        with pytest.raises(ValueError):
            runner._prepare_selection(subtask, group, str(tmp_path / name))
    result.with_name("test-results-vmedia-core-observations.json").write_text("{}")
    with pytest.raises(ValueError, match="Preserve prior"):
        runner._prepare_selection(None, CORE, str(result))


# ---------------------------------------------------------------------------
# Two integration groups, and a claim only for a create that passed (#2527)
# ---------------------------------------------------------------------------

REPOSITORY, BOOT = vmedia.REPOSITORY_GROUP, vmedia.BOOT_GROUP
CREATE, DELETE = "hmc_create_media_repository", "hmc_delete_media_repository"
READ = "hmc_get_media_repository"


def _without_repository(hmc) -> None:
    hmc.repository_vg = None
    hmc.media.clear()
    hmc.mappings = {DISK_MAPPING}


def _at_call(monkeypatch, hmc, tool: str, number: int, *, reply=None, done=False):
    """Answer the *number*th call of *tool* with *reply*, or cancel the run there.

    With *done* the HMC carries the call out first.
    """
    seen = 0

    async def call(_state, client, name, **kwargs):
        nonlocal seen
        seen += name == tool
        if name != tool or seen != number:
            return await hmc.call(client, name, **kwargs)
        if done:
            await hmc.call(client, name, **kwargs)
        else:
            hmc.calls.append((name, kwargs))
        if reply is None:
            raise asyncio.CancelledError
        return reply

    monkeypatch.setattr(runner.RunState, "call", call)


def _saved_run(
    state, hmc, monkeypatch, tmp_path, group: str, task: int | None = None
) -> tuple[int, Path]:
    """Run *group*, or *task* on its file; the exit status (130 for cancelled) and file."""
    results = tmp_path / f"test-results-{group}.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner.evidence, "destination_is_ignored", lambda _path: True)
    monkeypatch.setattr(http_fixture.IsoHttpServer, "start", lambda self, config: None)
    run = runner.main(
        task,
        str(results),
        group=None if task else group,
        config=state.config,
        hmc_config=offline_hmc_config(),
    )
    try:
        return asyncio.run(run), results
    except asyncio.CancelledError:
        return 130, results


def _recovered(hmc, monkeypatch, results: Path, capsys) -> tuple[int, str]:
    """The exit status and the report of the recovery check on *results*."""
    import live_test_recovery as recovery

    async def call(tool, **arguments):
        recovery.guard_read_only(tool, arguments)
        return await hmc.call(None, tool, **arguments)

    async def run_checks(checks, *, users=False):
        return await recovery.check_run(call, checks, users=users)

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", run_checks)
    capsys.readouterr()
    return recovery.main(["--results", str(results)]), capsys.readouterr().out


def test_the_whole_arm_is_no_group_and_its_parts_have_one_selection():
    groups = runner.SUBTASK_GROUPS
    assert vmedia.GROUP not in groups
    assert groups[REPOSITORY] == [16, 17, 22]
    assert groups[BOOT] == [16, 20, 21, 22]
    assert groups["vmedia-media-change"] == [16, 71, 22]
    assert groups["all"][16:23] == list(WHOLE_ARM)
    assert runner._selected_tasks(None, None)[16:23] == list(WHOLE_ARM)


@pytest.mark.parametrize("exists", [False, True])
def test_the_repository_group_needs_a_vios_without_one(
    arm, monkeypatch, tmp_path, capsys, exists
):
    state, hmc = arm
    if not exists:
        _without_repository(hmc)
    before = hmc.snapshot()

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)

    assert status == int(exists)
    assert hmc.snapshot() == before
    assert [tool for tool, _ in _mutations(hmc)] == (
        [] if exists else [CREATE, DELETE] * 3
    )
    # The operator's repository, or one made later in the same group, is not the run's.
    hmc.repository_vg = CONFIGURED_VG
    assert _recovered(hmc, monkeypatch, results, capsys)[0] == 0


@pytest.mark.parametrize("powered", ["off", "on"])
def test_the_boot_group_boots_and_leaves_the_partition_off(
    with_iso, monkeypatch, tmp_path, capsys, powered
):
    state, hmc = with_iso
    before = hmc.snapshot(), hmc.boot_order
    if powered == "on":
        hmc.lpar_state = "Running"

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)

    assert status == 0
    assert (hmc.snapshot(), hmc.boot_order) == before
    tools = [tool for tool, _ in _mutations(hmc)]
    assert "hmc_power_on_lpar" in tools and not {CREATE, DELETE} & set(tools)
    saved = json.loads(results.read_text())
    operations = {row["tool"] for row in saved["results"] if row["subtask"] == 21}
    assert {"hmc_list_storage_mappings", "hmc_list_optical_mappings"} <= {
        name.split(" ")[0] for name in operations
    }
    assert not saved["artifacts"]["vmedia_powered_on"]
    assert _recovered(hmc, monkeypatch, results, capsys)[0] == 0


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"repository_vg": None}, "0 volume groups"),
        ({"second_holder": True}, "2 volume groups"),
        ({"repository_read_fails": True}, "could not be read"),
        ({"iso_path": "absent.iso"}, "no ISO"),
        ({"protected_lpar_names": (LPAR,)}, "is protected"),
        ({"media": {}, "listing_fails": True}, "cannot confirm the ISO name"),
    ],
)
def test_a_boot_group_that_cannot_boot_writes_nothing_and_fails(
    with_iso, monkeypatch, tmp_path, change, reason
):
    state, hmc = with_iso
    for name, value in change.items():
        if hasattr(hmc, name):
            setattr(hmc, name, value)
        else:
            state.config = replace(state.config, **{name: value})

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)

    assert status == 1
    assert _mutations(hmc) == []
    assert reason in results.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("made", [False, True])
@pytest.mark.parametrize("passed", [False, True])
async def test_only_a_create_that_passed_claims_the_repository(
    arm, monkeypatch, made, passed
):
    state, hmc = arm
    _without_repository(hmc)
    if not passed:
        reply = ("FAIL", _failure("HMCError: HTTP 500"))
        _at_call(monkeypatch, hmc, CREATE, 1, reply=reply, done=made)
    elif not made:
        # The create passed, and the read after it fails.
        _at_call(monkeypatch, hmc, "hmc_get_media_repository", 4, reply=UNREADABLE)

    await _run(state, 16)

    assert state.artifacts.vmedia_repo_created is passed
    assert state.artifacts.vmedia_repo_pending == (None if passed else CONFIGURED_VG)
    assert state.vmedia_targets_confirmed is (passed and made)
    (row,) = [r for r in state.results if r["tool"] == CREATE]
    assert ("list-optical-media" in row.get("note", "")) is not passed

    await _run(state, 17, 18, 19, 20, 22)

    assert (hmc.repository_vg is None) is (passed or not made)
    if not passed:
        assert [tool for tool, _ in _mutations(hmc)] == [CREATE]


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["shows-one", "unreadable"])
async def test_one_wrong_discovery_read_does_not_claim_the_operators_repository(
    arm, monkeypatch, before
):
    """The product's create passes, and writes nothing, for one of the same size."""
    state, hmc = arm
    _without_repository(hmc)
    hmc.repository_vg = CONFIGURED_VG
    if before == "unreadable":
        hmc.replies["hmc_get_media_repository"] = ("PASS", None)
        _at_call(monkeypatch, hmc, "hmc_get_media_repository", 3, reply=UNREADABLE)
    else:
        reply = ("PASS", None)
        _at_call(monkeypatch, hmc, "hmc_get_media_repository", 2, reply=reply)

    await _run(state, 16, 17, 22)

    assert _mutations(hmc) == []
    assert hmc.repository_vg == CONFIGURED_VG
    assert not state.artifacts.vmedia_repo_created
    assert state.artifacts.vmedia_repo_pending is None
    assert "before create" in str(_failed(state))
    assert "the read after the delete failed" not in str(state.results)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "number", "left", "claimed"),
    [
        (DELETE, 1, [CREATE], True),
        (CREATE, 2, [CREATE, DELETE], False),
        (DELETE, 2, [CREATE, DELETE, CREATE], True),
        ("hmc_get_media_repository", 6, [CREATE, DELETE, CREATE, DELETE], False),
        (CREATE, 3, [CREATE, DELETE, CREATE, DELETE], False),
    ],
)
async def test_st17_stops_at_the_first_failed_write(
    arm, monkeypatch, tool, number, left, claimed
):
    state, hmc = arm
    _without_repository(hmc)
    _at_call(monkeypatch, hmc, tool, number, reply=UNREADABLE)

    await _run(state, 16, 17)

    tools = [name for name, _ in _mutations(hmc)]
    assert tools == [*left, *([tool] if tool in MUTATIONS else [])]
    artifacts = state.artifacts
    assert artifacts.vmedia_repo_created is claimed
    assert artifacts.vmedia_vg_uuid == (CONFIGURED_VG if claimed else None)
    assert artifacts.vmedia_repo_pending == (None if claimed else CONFIGURED_VG)
    rows = [r["tool"] for r in state.results if r["subtask"] == 17]
    read_back = [vmedia._READ_MAIN] if (tool, number) == (DELETE, 1) else []
    assert sorted(rows) == sorted([*vmedia._ST17_ROWS, *read_back])

    await _run(state, 18, 20, 22)

    assert (DELETE in [name for name, _ in _mutations(hmc)][len(tools) :]) is claimed
    assert hmc.repository_vg is None


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, BOOT])
@pytest.mark.parametrize(
    ("claim", "holder", "pending"),
    [
        (CONFIGURED_VG, CONFIGURED_VG, CONFIGURED_VG),
        (CONFIGURED_VG.lower(), CONFIGURED_VG, CONFIGURED_VG.lower()),
        (CONFIGURED_VG, ROOTVG, None),
        (None, ROOTVG, ROOTVG),
    ],
)
@pytest.mark.parametrize("claimed", [True, False])
async def test_st16_settles_a_restored_claim_in_its_own_group(
    with_iso, group, claim, holder, pending, claimed
):
    state, hmc = with_iso
    state.group = group
    hmc.repository_vg = holder
    if claimed:
        state.artifacts.vmedia_repo_created = True
        state.artifacts.vmedia_vg_uuid = claim
    else:
        state.artifacts.vmedia_repo_pending = claim
        # An older file can leave the group open, as "" (#2527).
        pending = pending and (claim if claim is not None else ROOTVG)
        state.artifacts.vmedia_repo_pending = claim or ""

    await _run(state, 16)

    assert not state.artifacts.vmedia_repo_created
    assert state.artifacts.vmedia_repo_pending == pending
    assert state.artifacts.vmedia_vg_uuid == holder
    assert bool(_manual(state)) is bool(pending)

    await _run(state, 22)

    assert not {CREATE, DELETE} & {tool for tool, _ in hmc.calls}


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["hmc_list_volume_groups", "hmc_get_media_repository"])
async def test_an_interrupted_st16_keeps_the_group_of_recorded_media(
    arm, monkeypatch, tool
):
    state, hmc = arm
    _left_behind(state, hmc)
    _at_call(monkeypatch, hmc, tool, 1)

    with pytest.raises(asyncio.CancelledError):
        await _run(state, 16)

    assert state.artifacts.vmedia_vg_uuid == ROOTVG


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("record", "reason"),
    [
        ({}, "did not create the repository"),
        ({"vmedia_repo_created": True}, "could not be confirmed"),
        ({"vmedia_repo_pending": CONFIGURED_VG}, "may be the run's"),
        ({"vmedia_repo_pending": ""}, "<each volume group of the VIOS>"),
        (
            {"vmedia_repo_created": True, "vmedia_vg_uuid": CONFIGURED_VG}
            | {"vmedia_repo_pending": CONFIGURED_VG},
            "may be the run's",
        ),
    ],
)
async def test_st22_says_why_it_kept_the_repository(arm, record, reason):
    state, hmc = arm
    hmc.repository_vg = CONFIGURED_VG
    state.artifacts.vios_uuid = VIOS
    state.artifacts.vg_uuid = CONFIGURED_VG
    state.artifacts.vdisk_vg_name = hmc.configured_name
    for name, value in record.items():
        setattr(state.artifacts, name, value)

    await _run(state, 22)

    (row,) = [r for r in state.results if r["tool"] == DELETE]
    assert row["status"] == "SKIP" and reason in row["note"]
    assert ("by hand" in row["note"]) is ("vmedia_repo_pending" in record)
    assert _mutations(hmc) == []


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize(
    ("tool", "number"),
    [(CREATE, 1), (DELETE, 1), (CREATE, 2), (DELETE, 2), (CREATE, 3)],
)
def test_recovery_reads_an_interrupted_repository_change(
    arm, monkeypatch, tmp_path, capsys, tool, number, done
):
    state, hmc = arm
    _without_repository(hmc)
    _at_call(monkeypatch, hmc, tool, number, done=done)

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    assert status == 130

    code, report = _recovered(hmc, monkeypatch, results, capsys)
    assert code == 2 and "file is damaged" not in report
    # Either way the file cannot show whose repository a later reader finds.
    assert "delete-media-repo" not in report
    assert ("media repository unconfirmed" in report) is (done is (tool == CREATE))


@pytest.mark.parametrize(
    ("tool", "number"),
    [(DELETE, 1), (DELETE, 2), (READ, 6), (DELETE, 3), (READ, 7)],
)
def test_a_stopped_delete_never_leads_to_the_delete_of_a_later_repository(
    arm, monkeypatch, tmp_path, capsys, tool, number
):
    """#2560. The run stops in a delete that the HMC did, or before the read after it."""
    state, hmc = arm
    _without_repository(hmc)
    _at_call(monkeypatch, hmc, tool, number, done=True)
    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    assert status == 130 and hmc.repository_vg is None
    hmc.repository_vg = CONFIGURED_VG  # Someone else makes one.

    for _ in range(2):
        report = _recovered(hmc, monkeypatch, results, capsys)[1]
        assert "media repository unconfirmed" in report
        assert "delete-media-repo" not in report
        _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
        assert hmc.repository_vg == CONFIGURED_VG


@pytest.mark.parametrize(
    ("number", "reply", "done", "read", "end"),
    [
        *((number, UNREADABLE, False, None, "claimed") for number in (1, 2, 3)),
        *((number, UNREADABLE, True, None, "gone") for number in (1, 2, 3)),
        *((number, UNREADABLE, False, UNREADABLE, "unknown") for number in (1, 2, 3)),
        *((number, UNREADABLE, True, UNREADABLE, "unknown") for number in (1, 2, 3)),
        # ST17 does not read after a first delete that passed.
        *((number, ("PASS", {}), True, UNREADABLE, "unknown") for number in (2, 3)),
    ],
)
def test_only_a_listing_settles_a_delete_that_gave_no_clear_success(
    arm, monkeypatch, tmp_path, capsys, number, reply, done, read, end
):
    """#2570. The *number*th delete of ST17 and ST22, and the read after it."""
    state, hmc = arm
    _without_repository(hmc)
    deletes, answers = 0, []

    async def call(_state, client, name, **kwargs):
        nonlocal deletes
        if name == READ and answers:
            return answers.pop() or await hmc.call(client, name, **kwargs)
        deletes += name == DELETE
        if name != DELETE or deletes != number:
            return await hmc.call(client, name, **kwargs)
        answers.append(read)
        if done:
            await hmc.call(client, name, **kwargs)
        return reply

    monkeypatch.setattr(runner.RunState, "call", call)
    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    assert status == 1 and not answers
    record = json.loads(results.read_text())["artifacts"]
    assert record["vmedia_repo_pending"] == (
        CONFIGURED_VG if end == "unknown" else None
    )
    if end == "claimed":
        if number == 3:
            assert record["vmedia_repo_created"]
            _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
        assert hmc.repository_vg is None and deletes == max(number, 2) + (number > 1)
        return

    assert not record["vmedia_repo_created"]
    # Nothing is made or deleted after it: each delete comes after one create.
    assert deletes == [tool for tool, _ in hmc.calls].count(CREATE) == number
    assert ("the read after the delete failed" in results.read_text()) is (
        end == "unknown"
    )
    hmc.repository_vg = CONFIGURED_VG  # Its own, or one that someone made later.
    for _ in range(2):
        code, report = _recovered(hmc, monkeypatch, results, capsys)
        assert "delete-media-repo" not in report
        if end == "unknown":
            assert code and "CLEAN" not in report
            assert "a delete that was interrupted or gave no clear result" in report
        _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
        assert hmc.repository_vg == CONFIGURED_VG


@pytest.mark.parametrize("alone", [False, True])
def test_the_file_holds_no_claim_when_a_delete_is_sent(
    arm, monkeypatch, tmp_path, alone
):
    """#2560. A process that is killed in the call leaves the file as it is then."""
    state, hmc = arm
    _without_repository(hmc)
    if alone:
        _at_call(monkeypatch, hmc, READ, 4)
        assert _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)[0] == 130
    saved = []

    async def call(_state, client, name, **kwargs):
        if name == DELETE:
            file = tmp_path / f"test-results-{REPOSITORY}.json"
            record = json.loads(file.read_text())["artifacts"]
            saved.append((record["vmedia_repo_created"], record["vmedia_repo_pending"]))
        return await hmc.call(client, name, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    task = 22 if alone else None
    status, _ = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, task)

    assert status == 0 and hmc.repository_vg is None
    assert saved == [(False, CONFIGURED_VG)] * (1 if alone else 3)


@pytest.mark.parametrize("record", [{}, {"vmedia_repo_created": True}])
def test_subtask_22_keeps_the_doubt_about_an_older_repository(
    arm, monkeypatch, tmp_path, capsys, record
):
    """The rows that show it are not in the file that subtask 22 writes."""
    state, hmc = arm
    _without_repository(hmc)
    reply = ("FAIL", _failure("HMCError: HTTP 500"))
    _at_call(monkeypatch, hmc, CREATE, 1, reply=reply, done=True)
    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    saved = json.loads(results.read_text())
    saved["artifacts"] |= {"vmedia_vg_uuid": None} | record
    del (
        saved["artifacts"]["vmedia_repo_pending"],
        saved["artifacts"]["vmedia_powered_on"],
    )
    saved["run"]["group"] = "vmedia"
    results.write_text(json.dumps(saved))

    for _ in range(2):
        code, report = _recovered(hmc, monkeypatch, results, capsys)
        assert code == 1 and "media repository unconfirmed" in report
        assert "delete-media-repo" not in report
        _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
    assert hmc.repository_vg == CONFIGURED_VG
    hmc.repository_vg = None
    assert _recovered(hmc, monkeypatch, results, capsys)[0] == 0


def test_a_boot_group_that_skips_its_boot_fails_without_a_failed_row(
    with_iso, monkeypatch, tmp_path
):
    state, hmc = with_iso
    _at_call(monkeypatch, hmc, "hmc_upload_iso", 1, done=True)
    assert _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)[0] == 130

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)

    rows = json.loads(results.read_text())["results"]
    assert status == 1 and not [row for row in rows if row["status"] == "FAIL"]


@pytest.mark.parametrize(
    ("task", "off_fails"), [(None, False), (22, False), (22, True)]
)
def test_a_later_run_on_the_file_keeps_the_running_partition(
    with_iso, monkeypatch, tmp_path, capsys, task, off_fails
):
    state, hmc = with_iso
    if off_fails:
        _at_call(monkeypatch, hmc, "hmc_power_off_lpar", 1, reply=UNREADABLE)
    else:
        _at_call(monkeypatch, hmc, "hmc_power_on_lpar", 1, done=True)
    status = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)[0]
    assert status == (1 if off_fails else 130)

    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT, task)

    assert "test partition running" in _recovered(hmc, monkeypatch, results, capsys)[1]
    # A run with another file does not take the record.
    results.rename(tmp_path / "test-results-vmedia.json")
    _, other = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
    assert not json.loads(other.read_text())["artifacts"]["vmedia_powered_on"]


def test_a_claim_copied_from_another_file_never_deletes_a_repository(
    arm, monkeypatch, tmp_path, capsys
):
    state, hmc = arm
    _without_repository(hmc)
    _at_call(monkeypatch, hmc, READ, 4)  # The create passed; its read is cancelled.
    _, made = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    made.rename(tmp_path / "test-results-vmedia.json")

    _, copy = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 21)
    # The file that claims the repository still removes it.
    _saved_run(state, hmc, monkeypatch, tmp_path, "vmedia", 22)
    assert hmc.repository_vg is None
    hmc.repository_vg = CONFIGURED_VG  # Someone else makes one.

    report = _recovered(hmc, monkeypatch, copy, capsys)[1]
    assert "media repository unconfirmed" in report and "is damaged" not in report
    assert "delete-media-repo" not in report
    _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, 22)
    assert hmc.repository_vg == CONFIGURED_VG


@pytest.mark.parametrize("holder", [CONFIGURED_VG, ROOTVG])
@pytest.mark.parametrize("claimed", [CONFIGURED_VG, " "])
@pytest.mark.parametrize(("copied", "task"), [(False, 16), (True, 16), (True, 22)])
def test_a_claim_beside_a_pending_mark_restores_as_a_doubt_about_either_group(
    arm, monkeypatch, tmp_path, capsys, copied, task, claimed, holder
):
    """#2560. The repository can be in the claimed or in the marked group."""
    state, hmc = arm
    _without_repository(hmc)
    _at_call(monkeypatch, hmc, READ, 4)
    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)
    saved = json.loads(results.read_text())
    assert saved["artifacts"]["vmedia_repo_created"]
    saved["artifacts"]["vmedia_vg_uuid"] = claimed
    if claimed.strip():
        saved["artifacts"]["vmedia_repo_pending"] = ROOTVG
    hmc.repository_vg = holder
    results.write_text(json.dumps(saved))
    if copied:
        results.rename(tmp_path / "test-results-vmedia.json")

    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY, task)

    code, report = _recovered(hmc, monkeypatch, results, capsys)
    assert "delete-media-repo" not in report and "CLEAN" not in report
    if task == 16:
        assert code == 1 and "media repository unconfirmed" in report
        assert f"--vg {holder}" in report
    else:
        assert code == 2 and "in every volume group" in report


def test_a_delete_is_not_sent_when_the_file_cannot_be_saved(arm, monkeypatch, tmp_path):
    """#2560. The file on disk could still hold the claim."""
    state, hmc = arm
    _without_repository(hmc)
    write, failures = runner.evidence.write_results, [OSError("disk full")]

    def failing(*args, **kwargs):
        if failures:
            raise failures.pop()
        return write(*args, **kwargs)

    monkeypatch.setattr(runner.evidence, "write_results", failing)
    with pytest.raises(OSError, match="disk full"):
        _saved_run(state, hmc, monkeypatch, tmp_path, REPOSITORY)

    assert DELETE not in {tool for tool, _ in hmc.calls}
    (file,) = tmp_path.glob("test-results-*.json")
    record = json.loads(file.read_text())["artifacts"]
    assert record["vmedia_repo_pending"] == CONFIGURED_VG
    assert not record["vmedia_repo_created"]


@pytest.mark.parametrize(
    ("group", "task"), [(REPOSITORY, None), (BOOT, None), (BOOT, 22)]
)
def test_a_boot_order_of_another_runs_file_is_named_and_never_written(
    with_iso, monkeypatch, tmp_path, capsys, group, task
):
    """#2560. The operator chose a newer order after the run that saved this one."""
    state, hmc = with_iso
    media = dict(hmc.media)
    hmc.boot_order = hmc.boot_order | {"pending_boot_string": BOOT_LAN}
    _at_call(monkeypatch, hmc, "hmc_set_lpar_boot_order", 1, done=True)
    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)
    saved = json.loads(results.read_text())
    assert saved["artifacts"]["vmedia_orig_boot_order"] == [BOOT_LAN]
    # Its medium is gone, so nothing else holds back the boot test.
    saved["artifacts"]["vmedia_iso_name"] = None
    hmc.media, hmc.mappings = media, {DISK_MAPPING}
    other = tmp_path / "test-results-vmedia.json"
    other.write_text(json.dumps(saved))
    results.unlink()
    hmc.boot_order = hmc.boot_order | {"pending_boot_string": BOOT_DISK}
    hmc.calls.clear()
    capsys.readouterr()

    _, results = _saved_run(state, hmc, monkeypatch, tmp_path, group, task)

    out = capsys.readouterr().out
    assert f"{other.name} holds a saved boot order" in out
    written = [k["devices"] for t, k in hmc.calls if t == "hmc_set_lpar_boot_order"]
    assert [BOOT_LAN] not in written
    assert bool(written) is (group == BOOT and task is None)
    assert hmc.boot_order["pending_boot_string"] == BOOT_DISK
    assert json.loads(other.read_text()) == saved
    # The file that saved it still restores it.
    _saved_run(state, hmc, monkeypatch, tmp_path, "vmedia", 22)
    assert hmc.boot_order["pending_boot_string"] == BOOT_LAN


@pytest.mark.asyncio
async def test_st20_never_replaces_a_boot_order_that_is_not_restored(with_iso):
    state, hmc = with_iso
    await _run(state, 16)
    state.artifacts.vmedia_orig_boot_order = [BOOT_LAN]

    await _run(state, 20)

    assert state.artifacts.vmedia_orig_boot_order == [BOOT_LAN]
    assert _mutations(hmc) == []
    notes = {row["note"] for row in state.results if row["subtask"] == 20}
    assert len(notes) == 1 and "boot order of an earlier" in notes.pop()


@pytest.mark.asyncio
async def test_st22_reports_a_pending_repository_without_a_vios(arm):
    state, _hmc = arm
    state.artifacts.vmedia_repo_pending = CONFIGURED_VG
    await _run(state, 22)
    assert "names no VIOS" in str(_manual(state))


@pytest.mark.parametrize(
    ("tool", "number", "done", "found"),
    [
        ("hmc_upload_iso", 1, True, set()),
        ("hmc_power_on_lpar", 1, True, {"test partition running", "boot string drift"}),
        (
            "hmc_power_off_lpar",
            1,
            False,
            {"test partition running", "boot string drift"},
        ),
        ("hmc_set_lpar_boot_order", 1, True, {"boot string drift"}),
        ("hmc_set_lpar_boot_order", 2, False, {"boot string drift"}),
        ("hmc_set_lpar_boot_order", 2, True, set()),
    ],
)
def test_recovery_reads_an_interrupted_boot_test(
    with_iso, monkeypatch, tmp_path, capsys, tool, number, done, found
):
    state, hmc = with_iso
    hmc.boot_order = hmc.boot_order | {"pending_boot_string": BOOT_LAN}
    _at_call(monkeypatch, hmc, tool, number, done=done)

    status, results = _saved_run(state, hmc, monkeypatch, tmp_path, BOOT)
    assert status == 130

    code, report = _recovered(hmc, monkeypatch, results, capsys)
    assert code == 2 and "file is damaged" not in report
    classes = {"test partition running", "boot string drift"}
    assert {name for name in classes if name in report} == found
    assert "run media left" in report  # The ISO is there until subtask 22.
    assert "media repository" not in report


def test_every_registered_vmedia_stage_is_covered_here():
    covered = {
        runner.vmedia_bootstrap_and_create_repo,
        runner.vmedia_short_repo_lifecycle,
        runner.vmedia_upload_iso,
        runner.vmedia_mount_unmount,
        runner.vmedia_boot_verification,
        runner.vmedia_mapping_crossvalidation,
        runner.vmedia_teardown,
    }

    assert {runner.SUBTASKS[number] for number in WHOLE_ARM} == covered


def test_iso_http_fixture_serves_only_the_iso_once_and_releases_socket(
    tmp_path, monkeypatch
):
    for name in list(os.environ):
        if name.lower() == "hmc_iso_url_allowlist":
            monkeypatch.delenv(name)
    monkeypatch.setenv("HMC_ISO_URL_ALLOWLIST", "existing.example.test:80")
    image = tmp_path / "fixture.iso"
    image.write_bytes(b"synthetic ISO fixture")
    (tmp_path / "result.json").write_text('{"mac": "private"}', encoding="utf-8")
    config = replace(
        live_config.LiveTestConfig(),
        iso_path=str(image),
        iso_bind_host="runner.example.test",
        iso_advertised_host="published.example.test",
        iso_http_port=0,
    )
    real_server = http_fixture.http.server.HTTPServer

    def resolve(host):
        assert host == config.iso_bind_host
        return "127.0.0.1"

    def bind(address, handler):
        assert address == ("127.0.0.1", 0)
        return real_server(address, handler)

    monkeypatch.setattr(socket, "gethostbyname", resolve)
    monkeypatch.setattr(http_fixture.http.server, "HTTPServer", bind)
    fixture = http_fixture.IsoHttpServer()
    try:
        fixture.start(config)
        first = fixture._server
        assert first is not None
        address = first.server_address
        fixture.start(config)
        assert fixture._server is first
        connection = http.client.HTTPConnection(address[0], address[1], timeout=2)
        try:
            connection.request("GET", "/fixture.iso")
            response = connection.getresponse()
            assert response.status == 200
            assert response.read() == image.read_bytes()
            for path in ("/result.json", "/", "/fixture.iso/../result.json"):
                connection.request("GET", path)
                refused = connection.getresponse()
                refused.read()
                assert refused.status == 404, path
        finally:
            connection.close()
        assert os.environ["HMC_ISO_URL_ALLOWLIST"].split(",") == [
            "existing.example.test:80",
            config.iso_host,
        ]
        fixture.close()
        fixture.close()
        assert fixture._server is None
        assert first.socket.fileno() == -1
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(address)
        fixture.start(config)
        assert fixture._server is not None and fixture._server is not first
    finally:
        fixture.close()


@pytest.mark.parametrize(
    ("stage", "error_type"),
    [
        ("construct", RuntimeError),
        ("start", RuntimeError),
        ("started", RuntimeError),
        ("late", KeyboardInterrupt),
        ("start", KeyboardInterrupt),
        ("construct", MemoryError),
    ],
)
def test_iso_http_fixture_releases_resources_after_thread_start_failure(
    tmp_path,
    monkeypatch,
    stage,
    error_type,
):
    fixture = http_fixture.IsoHttpServer()
    config = replace(
        live_config.LiveTestConfig(),
        iso_path=str(tmp_path / "fixture.iso"),
        iso_bind_host="127.0.0.1",
        iso_http_port=0,
    )
    servers, workers, delayed_starts, serving = [], [], [], []
    real_server = http_fixture.http.server.HTTPServer
    real_thread = http_fixture.threading.Thread

    def server(*args, **kwargs):
        raw = real_server(*args, **kwargs)
        servers.append(raw)
        serve = raw.serve_forever

        def serve_forever():
            serving.append(raw)
            serve()

        monkeypatch.setattr(raw, "serve_forever", serve_forever)
        return raw

    def thread(*args, **kwargs):
        if stage == "construct":
            raise error_type("thread startup refused")
        worker = real_thread(*args, **kwargs)
        workers.append(worker)
        start = worker.start

        def fail_start():
            if stage == "started":
                start()
            elif stage == "late":
                delayed_starts.append(start)
            raise error_type("thread startup refused")

        monkeypatch.setattr(worker, "start", fail_start)
        return worker

    monkeypatch.setattr(http_fixture, "_allow_iso_host", lambda _config: None)
    monkeypatch.setattr(http_fixture.http.server, "HTTPServer", server)
    monkeypatch.setattr(http_fixture.threading, "Thread", thread)
    try:
        with pytest.raises(error_type, match="thread startup refused"):
            fixture.start(config)
        for start in delayed_starts:
            start()
        assert fixture._server is None
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=2)
            assert not worker.is_alive()
        assert serving == []
        assert servers and all(raw.socket.fileno() == -1 for raw in servers)
        fixture.close()
    finally:
        # Failed assertions must also release a half-started fixture on the old code.
        for worker in workers:
            if worker.is_alive():
                for raw in serving:
                    raw.shutdown()
                worker.join(timeout=2)
                if worker.is_alive():
                    for raw in serving:
                        raw.shutdown()
                    worker.join(timeout=2)
                assert not worker.is_alive()
        for raw in servers:
            raw.server_close()
        fixture._server = None


@pytest.mark.parametrize(
    "bind_host",
    [
        "",
        " ",
        "0.0.0.0",
        "0",
        "255.255.255.255",
        "any.test",
        "bad.test",
        "x\0",
        "a" * 65,
    ],
)
def test_iso_bind_refuses_before_socket_or_allowlist(monkeypatch, bind_host):
    original = "existing.example.test:80"
    monkeypatch.setattr(os, "environ", {"HMC_ISO_URL_ALLOWLIST": original})
    monkeypatch.setattr(
        http_fixture.http.server,
        "HTTPServer",
        lambda *_a: pytest.fail("opened listener"),
    )
    if bind_host.endswith(".test"):

        def resolve(host):
            assert host == bind_host
            if host == "bad.test":
                raise socket.gaierror("unknown host")
            return "0.0.0.0"

        monkeypatch.setattr(socket, "gethostbyname", resolve)
    fixture = http_fixture.IsoHttpServer()
    with pytest.raises(ValueError, match="LIVE_TEST_ISO_BIND_HOST"):
        fixture.start(replace(live_config.LiveTestConfig(), iso_bind_host=bind_host))
    assert os.environ["HMC_ISO_URL_ALLOWLIST"] == original


def test_iso_bind_socket_failure_keeps_allowlist(monkeypatch):
    original = "existing.example.test:80"
    monkeypatch.setattr(os, "environ", {"HMC_ISO_URL_ALLOWLIST": original})

    def occupied(address, _handler):
        assert address[0] == "127.0.0.1"
        raise OSError("socket occupied")

    monkeypatch.setattr(http_fixture.http.server, "HTTPServer", occupied)
    with pytest.raises(OSError, match="socket occupied"):
        http_fixture.IsoHttpServer().start(
            replace(live_config.LiveTestConfig(), iso_bind_host="127.0.0.1")
        )
    assert os.environ["HMC_ISO_URL_ALLOWLIST"] == original


def test_iso_bind_arm_reports_an_unsafe_address(monkeypatch):
    config = replace(live_config.LiveTestConfig(), iso_bind_host="0.0.0.0")
    state = runner.RunState(config=config)
    monkeypatch.setattr(
        http_fixture.http.server,
        "HTTPServer",
        lambda *_a: pytest.fail("opened listener"),
    )
    monkeypatch.setattr(os, "environ", {"HMC_ISO_URL_ALLOWLIST": "old.test:80"})
    assert vmedia._start_iso_server(state, 18)
    assert state.results[-1]["status"] == "FAIL"
    assert "LIVE_TEST_ISO_BIND_HOST" in str(state.results[-1])


async def _upload_and_remove_once(client, state):
    assert vmedia._start_iso_server(state, 18) is None
    status, _ = await vmedia._upload_iso(client, state, 18, "http", "once.iso")
    assert status == "PASS"
    assert await vmedia._delete_run_media(client, state, 18, "once.iso")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["roundtrip", "return", "error", "cancel"])
@pytest.mark.parametrize("source", ["absent", "export", "file"])
async def test_st18_upload_restores_original_iso_policy(
    with_iso, tmp_path, monkeypatch, outcome, source
):
    from hmcpctl import config as policy
    from hmcpctl.operations.storage.iso_upload import require_allowlisted_iso_url

    seed, backend = with_iso
    config = replace(
        seed.config, iso_bind_host="127.0.0.1", iso_advertised_host="upload.test"
    )
    for key in list(os.environ):
        if key.lower().startswith("hmc_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(policy, "config_dir", lambda: tmp_path)
    supplement = tmp_path / ".env"
    monkeypatch.setattr(live_config, "ENV_FILE", supplement)
    name = "HMC_ISO_URL_ALLOWLIST"
    explicit = offline_hmc_config()
    if source == "export":
        monkeypatch.setenv(name, "first.test")
        monkeypatch.setenv(name.lower(), "last.test")
    if source == "file":
        monkeypatch.setenv("HMC_HOST", "hmc.test")
        monkeypatch.setenv("HMC_USER", "operator")
        monkeypatch.setenv("HMC_PASSWORD", "fixture")
        supplement.touch(mode=0o600)
        supplement.write_text(f"{name}=from-file.test\n")
    original = [(k, v) for k, v in os.environ.items() if k.lower() == name.lower()]
    original_policy = policy.HMCConfig().iso_url_allowlist_entries
    entered = asyncio.Event()
    finish = asyncio.Event()

    @asynccontextmanager
    async def served():
        yield None

    def prepare(subtask, group, path, *, state):
        state.artifacts.vios_uuid = VIOS
        state.artifacts.vmedia_vg_uuid = ROOTVG
        return [subtask], []

    async def call(_state, client, tool, **kwargs):
        if tool == "hmc_upload_iso":
            allowed = policy.HMCConfig().iso_url_allowlist_entries
            assert (
                require_allowlisted_iso_url(kwargs["iso_source"], allowed)
                == config.iso_url
            )
            if not entered.is_set():
                entered.set()
                await finish.wait()
                if outcome == "error":
                    raise RuntimeError("offline upload error")
        return await backend.call(client, tool, **kwargs)

    if outcome == "return":
        monkeypatch.setitem(runner.SUBTASKS, 18, _upload_and_remove_once)
    monkeypatch.setattr(runner, "_prepare_selection", prepare)
    monkeypatch.setattr(runner.RunState, "call", call)
    monkeypatch.setattr(runner, "served_client", served)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    monkeypatch.setattr(runner.evidence, "repository_root", lambda: None)
    monkeypatch.setattr(http_fixture.http.server, "HTTPServer", Mock())
    task = asyncio.create_task(
        runner.main(
            subtask_filter=18,
            config=config,
            hmc_config=None if source == "file" else explicit,
            results_path=str(tmp_path / "results.json"),
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert (
            await runner.main(subtask_filter=1, config=config, hmc_config=explicit) == 1
        )
    finally:
        finish.set()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "error":
            with pytest.raises(RuntimeError, match="offline upload error"):
                await task
        elif outcome == "roundtrip":
            await task
            rows = json.loads((tmp_path / "results.json").read_text())["results"]
            assert rows[-1]["tool"] == "hmc_upload_iso (round trip)"
            assert rows[-1]["status"] == "PASS"
        else:
            assert await task == 0
    assert [
        (k, v) for k, v in os.environ.items() if k.lower() == name.lower()
    ] == original
    assert policy.HMCConfig().iso_url_allowlist_entries == original_policy


@pytest.mark.asyncio
async def test_restored_media_has_no_phantom_core_skips(with_iso):
    state, _ = with_iso
    await _run(state, *WHOLE_ARM)
    assert any(
        "uploaded-media-listed" in o["observation"]["assertions"]
        for o in state.observations
    )
    assert not [
        r for r in state.results if r["tool"] == "hmc_power_off_lpar (pre-boot)"
    ]
    assert not [
        row
        for row in state.results
        if row["subtask"] == 22
        and row["status"] == "SKIP"
        and ("restore guard" in row["tool"] or "run media" in row["tool"])
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "power", ["not activated", "Not Activated", None, "", "Running"]
)
async def test_st20_requires_confirmed_or_successfully_restored_inactive_state(
    with_iso, monkeypatch, power
):
    state, hmc = with_iso
    hmc.lpar_state = power
    actual = state.call

    async def call(client, tool, **kwargs):
        if tool == "hmc_power_off_lpar" and power == "Running":
            assert kwargs["system_name_or_uuid"] == SYSTEM
            return "FAIL", _failure("denied")
        return await actual(client, tool, **kwargs)

    monkeypatch.setattr(state, "call", call)
    await _run(state, 16, 20, 22)
    assert any(tool == "hmc_mount_optical_media" for tool, _ in hmc.calls) is (
        power in {"not activated", "Not Activated"}
    )
    assert any(r["tool"] == "hmc_power_off_lpar (pre-boot)" for r in state.results) is (
        power == "Running"
    )
    if power in {None, "", "Running"}:
        assert any(
            r["status"] == "FAIL" and "(pre-boot)" in r["tool"] for r in state.results
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("subtask", [18, 19])
@pytest.mark.parametrize("diagnostic", ["GET failed (HTTP 500): ", "mixed message: "])
async def test_quoted_media_guard_does_not_prove_a_refusal(
    with_iso, monkeypatch, subtask, diagnostic
):
    state, hmc = with_iso

    async def call(_state, client, tool, **kwargs):
        status, data = await hmc.call(client, tool, **kwargs)
        if status == "FAIL" and tool in {"hmc_upload_iso", "hmc_delete_optical_media"}:
            message = data.message.split(f"'{tool}': ")[1]
            return status, _local_refusal(tool, diagnostic + message)
        return status, data

    monkeypatch.setattr(runner.RunState, "call", call)
    await _run(state, 16, subtask)
    label = "(while mounted)" if subtask == 19 else "(same-name reupload)"
    (guard,) = [row for row in state.results if row["tool"].endswith(label)]
    assert guard["status"] == "FAIL"


@pytest.mark.asyncio
async def test_guard_refusal_for_foreign_medium_does_not_count(arm):
    state, hmc = arm
    hmc.guarded_delete_error = (
        "Cannot delete optical media 'other': it is mounted on 1 LPAR(s)"
    )
    await _run(state, 16, 19)
    assert _while_mounted(state)["status"] == "FAIL"
    assert _observations(state)["media.delete"][0]["result"] == "failed"


@pytest.mark.parametrize(
    ("claimed", "owned"),
    [
        (CONFIGURED_VG, True),
        (CONFIGURED_VG.lower(), True),
        (ROOTVG, False),
        ("", False),
        (None, False),
    ],
)
def test_a_repository_is_owned_only_in_the_configured_group(claimed, owned):
    state = runner.RunState(config=live_config.LiveTestConfig(), group="vmedia")
    artifacts = state.artifacts
    artifacts.vdisk_vg_name = state.config.vdisk_volume_group_name
    artifacts.vg_uuid = CONFIGURED_VG if claimed else claimed
    artifacts.vmedia_repo_created, artifacts.vmedia_vg_uuid = True, claimed
    assert vmedia._owns_repository(state) is owned
