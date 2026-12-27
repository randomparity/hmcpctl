"""The Ethernet-only network group (#2541), from the runner to recovery, over mocked HTTP."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import test_live_network_switch
from live_connection import offline_hmc_config
from storage.volume_group_fixtures import feed
from test_live_network_arm import FOREIGN, LPAR, SYSTEM, network, runner
from test_live_network_rest import FRAME, OWNER
from test_live_network_switch import HTTP, ROUND_TRIP
from test_live_network_target import APPROVED

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
from live_test import config as live_config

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
    commands: list[str] = field(default_factory=list)

    def writes(self) -> list[tuple[str, str]]:
        return [(method, path) for method, path, _ in self.http.writes]

    def run(self, *, group: str = CORE, target: Any = APPROVED) -> int:
        """Run *group* as the wrapper does, after the credentials are known."""
        config = live_config.LiveTestConfig(
            system_name=SYSTEM,
            lp3_name=LPAR,
            network_target_json=json.dumps(target) if target else "",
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
    monkeypatch.setattr(runner.evidence, "destination_is_ignored", lambda _path: True)
    monkeypatch.chdir(tmp_path)
    return served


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
