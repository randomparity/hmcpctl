"""ST9's state rereads and its separate refusal tests (#2506), over mocked HTTP."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
import test_live_network_switch
from storage.volume_group_fixtures import feed
from test_live_network_arm import FOREIGN, LPAR, LPAR_ID, FakeHMC, _run
from test_live_network_rest import OWNER, _partition
from test_live_network_switch import (
    ADAPTERS,
    ADD,
    CREATE,
    DUPLICATE_TEST,
    HTTP,
    REMOVE_ADAPTER,
    REMOVE_NETWORK,
    ROUND_TRIP,
    RUN_ADAPTER,
    RUN_NETWORK,
    SECOND,
    VLAN,
    Row,
    _failed,
    _manual,
    _recovered,
    _refusal,
    _skipped,
    _st9,
    network,
)

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
import hardware_matrix
from live_test import evidence

pytestmark = pytest.mark.asyncio
#: The shared fixture: an HMC that keeps its networks and adapters.
hmc = test_live_network_switch.hmc

#: What the partition's row of `lssyscfg` or its REST entry shows instead.
LISTED = {
    "running": f"{LPAR},3,Running,1\n",
    "not applied": f"{LPAR},3,Not Activated,0\n",
    "another ID": f"{LPAR},4,Not Activated,1\n",
    "no row": "No results were found.\n",
}
FETCHED = {
    "another UUID": lambda: _get(_partition("LogicalPartition", FOREIGN, LPAR, 3)),
    "another REST ID": lambda: _get(_partition("LogicalPartition", LPAR_ID, LPAR, 4)),
    "unreadable": lambda: _refusal(500, "unavailable"),
}
NOT_SHOWN = "stopped after the partition was not shown inactive and applied"
REVERSAL = "stopped after a reversal was not confirmed"


def _get(text: str) -> httpx.Response:
    return httpx.Response(200, text=text)


def _change(monkeypatch, hmc: HTTP, moment: str, fault: str) -> None:
    """Make every later read of the partition show `fault` once `moment` has come."""

    def changed() -> bool:
        return (ADD if moment == "after add" else REMOVE_ADAPTER) in hmc.sent()

    async def command(_config, cmd, **_options):
        if "resource_config" in cmd:
            usual = f"{LPAR},3,Not Activated,1\n"
            return LISTED.get(fault, usual) if changed() else usual
        return "No results were found.\n" if "--rsubtype scsi" in cmd else ""

    get = hmc._get

    def answer(path, kind, request):
        if path == OWNER and fault in FETCHED and changed():
            return FETCHED[fault]()
        return get(path, kind, request)

    for module in ("hmcpctl.ssh.profiles", "hmcpctl.server_tools.command"):
        monkeypatch.setattr(f"{module}.run_hmc_command", AsyncMock(side_effect=command))
    monkeypatch.setattr(hmc, "_get", answer)


async def _alone(monkeypatch):
    """Run ST9 up to the round trip only, as a caller without the refusal tests would."""
    outcome = []
    round_trip = network._Arm.vlan_round_trip

    async def only(arm):
        outcome.append(await round_trip(arm))
        raise network._Stop("the round trip ran alone")

    monkeypatch.setattr(network._Arm, "vlan_round_trip", only)
    return await _st9(), outcome


@pytest.mark.parametrize("alone", [False, True])
@pytest.mark.parametrize("fault", [*LISTED, *FETCHED])
@pytest.mark.parametrize("moment", ["after add", "after removal"])
async def test_a_partition_that_changes_stops_every_later_write_to_it(
    hmc, monkeypatch, moment, fault, alone
):
    before = dict(hmc.networks), dict(hmc.adapters)
    _change(monkeypatch, hmc, moment, fault)

    state = (await _alone(monkeypatch))[0] if alone else await _st9()

    assert f"network partition ({moment})" in _failed(state)
    recorded = {entry["operation"] for entry in state.observations}
    assert not {"adapter.add_network", "adapter.delete"} & recorded
    if moment == "after add":
        assert hmc.sent() == [CREATE, ADD]
        assert RUN_ADAPTER in hmc.adapters and RUN_NETWORK in hmc.networks
        (text,) = _manual(state)
        assert RUN_ADAPTER in text and f"hmcpctl-live-vlan{VLAN}-" in text
        assert _skipped(state) == REVERSAL
        findings = await _recovered(hmc, state)
        assert any(RUN_NETWORK in str(finding) for finding in findings)
        assert any(
            "adapter that was not deleted" in str(finding) for finding in findings
        )
    else:
        assert hmc.sent() == ROUND_TRIP and _manual(state) == []
        assert (hmc.networks, hmc.adapters) == before
        assert _skipped(state) == NOT_SHOWN


@pytest.mark.parametrize("moment", ["add", "delete"])
async def test_a_changed_partition_stops_st9_without_an_approved_target(
    monkeypatch, moment
):
    hmc = FakeHMC()
    tool = "hmc_add_network_adapter" if moment == "add" else "hmc_delete_adapter"
    write = getattr(hmc, f"_{tool}")

    def start(kwargs):
        hmc.state = "Running"
        return write(kwargs)

    monkeypatch.setattr(hmc, f"_{tool}", start)

    state = await _run(monkeypatch, hmc)

    moment = "after add" if moment == "add" else "after removal"
    assert _failed(state)[0] == f"network partition ({moment})"
    sent = ["hmc_create_virtual_network", "hmc_add_network_adapter"]
    if moment == "after removal":
        sent += ["hmc_delete_adapter", "hmc_delete_virtual_network"]
    assert hmc.mutations() == sent


async def test_an_adapter_on_the_network_keeps_it_after_a_failed_reread(
    hmc, monkeypatch
):
    _change(monkeypatch, hmc, "after removal", "running")
    hmc.events["GET", "ClientNetworkAdapter", 5] = lambda: hmc.adapters.update(
        {SECOND: Row(VLAN)}
    )

    state = await _st9()

    assert hmc.counts["GET", "ClientNetworkAdapter"] >= 5
    assert hmc.sent() == ROUND_TRIP[:3] and RUN_NETWORK in hmc.networks
    assert f"hmcpctl-live-vlan{VLAN}-" in _manual(state)[0]


async def test_the_round_trip_runs_and_is_verified_alone(hmc, monkeypatch):
    before = dict(hmc.networks), dict(hmc.adapters)

    state, outcome = await _alone(monkeypatch)

    assert outcome == [(VLAN, 1)] and _failed(state) == []
    # No write but these four, so no delete of a random UUID either.
    assert [(method, path) for method, path, _ in hmc.writes] == ROUND_TRIP
    assert (hmc.networks, hmc.adapters) == before
    assert {
        (entry["operation"], assertion)
        for entry in state.observations
        for assertion in entry["observation"]["assertions"]
    } == {
        ("network.create_network", "create-accepted"),
        ("network.create_network", "network-listed"),
        ("network.delete_network", "delete-accepted"),
        ("network.delete_network", "networks-equal-baseline"),
        ("adapter.add_network", "adapter-added"),
        ("adapter.add_network", "pvid-matches"),
        ("adapter.delete", "delete-accepted"),
        ("adapter.delete", "adapters-equal-baseline"),
    }


async def test_an_add_that_added_nothing_removes_the_network(hmc, monkeypatch):
    hmc.replies["PUT", "ClientNetworkAdapter", 1] = lambda: _refusal(500, "refused")
    hmc.events["GET", "ClientNetworkAdapter", 2] = lambda: hmc.adapters.pop(RUN_ADAPTER)

    state = await _st9()

    assert hmc.sent() == [CREATE, ADD, REMOVE_NETWORK] and _manual(state) == []
    assert _skipped(state) == "stopped after the adapter add failed and added nothing"


@pytest.mark.parametrize("removed", ["run", "existing"])
async def test_an_unknown_delete_that_removes_an_adapter_stops_st9(hmc, removed):
    existing = next(iter(hmc.adapters))
    if removed == "existing":
        # The refused delete of the random UUID follows the run's own delete.
        hmc.events["DELETE", "ClientNetworkAdapter", 2] = lambda: hmc.adapters.pop(
            existing
        )
    else:
        hmc.replies["DELETE", "ClientNetworkAdapter", 2] = lambda: httpx.Response(204)

    state = await _st9()

    assert "unknown_uuid_test" in _failed(state)
    assert hmc.sent() == ROUND_TRIP + DUPLICATE_TEST
    assert "unknown delete changed" in _manual(state)[0]
    cleanup = state.observations[-1]["observation"]["cleanup"]
    assert cleanup == ("failed" if removed == "existing" else "not-required")
    assert _skipped(state) == REVERSAL


@pytest.mark.parametrize("fault", ["create refused", "VLAN taken", "unread"])
async def test_a_duplicate_is_not_sent_without_the_tests_own_network(hmc, fault):
    if fault == "create refused":
        hmc.replies["PUT", "VirtualNetwork", 2] = lambda: _refusal(500, "refused")
        hmc.events["GET", "VirtualNetwork", 6] = lambda: hmc.networks.pop(RUN_NETWORK)
    elif fault == "VLAN taken":
        hmc.events["GET", "VirtualNetwork", 5] = lambda: hmc.networks.update(
            {SECOND: Row(VLAN, name="foreign")}
        )
    else:
        hmc.replies["GET", "VirtualNetwork", 5] = lambda: _refusal(500, "unavailable")

    state = await _st9()

    assert hmc.sent() == ROUND_TRIP + [CREATE] * (fault == "create refused")
    if fault == "create refused":
        assert "duplicate_vlan_test" in _failed(state)
    else:
        assert _skipped(state, "duplicate_vlan_test")
    # Nothing of the run is left, so the next test still runs.
    assert "unknown_uuid_test" in [row["tool"] for row in state.results]
    assert _manual(state) == []


@pytest.mark.parametrize("fault", ["unread", "another partition"])
async def test_an_unusable_adapter_listing_sends_no_unknown_delete(hmc, fault):
    foreign = Row(1).xml("ClientNetworkAdapter", SECOND)
    foreign = foreign.replace(
        "<PortVLANID>", "<LocalPartitionID>4</LocalPartitionID><PortVLANID>"
    )
    hmc.replies["GET", "ClientNetworkAdapter", 5] = lambda: (
        _refusal(500, "unavailable")
        if fault == "unread"
        else _get(feed(ADAPTERS, foreign))
    )

    state = await _st9()

    assert len([m for m, _, _ in hmc.writes if m == "DELETE"]) == 3
    if fault == "unread":
        assert _skipped(state, "unknown_uuid_test")
    else:
        assert "contradicts the target partition" in _manual(state)[0]


async def test_a_refused_create_skips_both_refusal_tests(monkeypatch):
    hmc = FakeHMC(create_status="FAIL")

    state = await _run(monkeypatch, hmc)

    assert hmc.mutations().count("hmc_create_virtual_network") == 1
    assert _skipped(state, "refusal tests")


async def test_the_matrix_accepts_the_evidence_of_the_normal_arm(tmp_path, monkeypatch):
    state = await _run(monkeypatch, FakeHMC())
    monkeypatch.setattr(evidence, "_tree_is_clean", lambda _root: True)
    monkeypatch.setattr(evidence, "destination_is_ignored", lambda _path: True)
    path = tmp_path / "observations.json"
    assert evidence.emit_observations(
        state, path, ("V10R3M1060", "POWER10"), "V1_0", hardware_matrix.ROOT
    )
    written = json.loads(path.read_text())
    run = {
        "tested_commit": written[0]["observation"]["tested_commit"],
        "schema_version": "V1_0",
    }

    projected, _ = hardware_matrix._project_run_observations(
        state.results, written, run, datetime.now(UTC)
    )

    ids = [row["id"] for row in projected]
    assert len(ids) == len(set(ids)) == len(state.observations)
    refused = {
        row["id"]: (row["operation"], row["scenario"], *row["assertions"])
        for row in projected
        if row["id"] in ("st9-duplicate-vlan-test", "st9-unknown-uuid-test")
    }
    assert refused == {
        "st9-duplicate-vlan-test": (
            "network.create_network",
            "st9-virtual-network-round-trip",
            "duplicate-vlan-refused",
        ),
        "st9-unknown-uuid-test": (
            "adapter.delete",
            "st9-client-network-adapter",
            "unknown-uuid-refused",
        ),
    }
