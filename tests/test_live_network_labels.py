"""ST9 integration label ownership at the live producer boundary."""

import json

import pytest
import test_live_network_arm as arm
from resource_uuid_cases import INVALID_UUIDS
from test_live_network_arm import (
    FOREIGN,
    MUTATIONS,
    VIOS,
    VIOS_ID,
    FakeHMC,
    _manual,
    _results,
    _run,
    network,
    runner,
)

pytestmark = pytest.mark.asyncio
PORTS = "hmc_list_vios_fc_port_labels"
GROUPS = "hmc_list_vios_vfc_group_labels"
SET, REMOVE, CREATE, RENAME, DROP = MUTATIONS[-5:]
WRITE_ORDER = [SET, SET, REMOVE, SET, CREATE, CREATE, RENAME, DROP]
TAG = "0123abcd"
NAME = f"hmcl-{TAG}"


def _writes(hmc):
    return [tool for tool in hmc.mutations() if tool in WRITE_ORDER]


def _change_read(monkeypatch, hmc, tool, change, *, number=1):
    original = getattr(hmc, "_" + tool)
    reads = 0

    def read(kwargs):
        nonlocal reads
        reads += 1
        status, data = original(kwargs)
        if reads == number:
            return change(data)
        return status, data

    monkeypatch.setattr(hmc, "_" + tool, read)


@pytest.mark.parametrize("original", ["", "prod A"])
async def test_restored(monkeypatch, original):
    hmc = FakeHMC(fc_labels={"fcs0": original, "fcs1": "keep"}, groups=set())

    def uppercase(data):
        data["entries"][0]["UUID"] = VIOS_ID.upper()
        return "PASS", data

    _change_read(monkeypatch, hmc, "hmc_list_vios", uppercase, number=2)
    state = await _run(monkeypatch, hmc)
    expected = WRITE_ORDER.copy()
    if not original:
        expected.pop(3)
    assert _writes(hmc) == expected
    start = next(i for i, (tool, _) in enumerate(hmc.calls) if tool == PORTS)
    since = []
    for tool, _ in hmc.calls[start:]:
        if tool in expected:
            assert {PORTS, GROUPS, "hmc_list_vios", "hmc_run_command"} <= set(since)
            since = []
        else:
            since.append(tool)
    assert hmc.fc_labels == {"fcs0": original, "fcs1": "keep"}
    assert not hmc.groups and not _manual(state)
    assert set(_results(state).values()) == {"passed"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("UUID", FOREIGN),
        ("PartitionName", VIOS.lower()),
        ("PartitionID", "2"),
    ],
)
async def test_disputed_owner(monkeypatch, field, value):
    hmc = FakeHMC()

    def altered(data):
        row = data["entries"][0]
        (row if field == "UUID" else row["Resource"])[field] = value
        return "PASS", data

    _change_read(monkeypatch, hmc, "hmc_list_vios", altered)
    await _run(monkeypatch, hmc)
    assert not _writes(hmc)


@pytest.mark.parametrize("server", [None, FOREIGN, INVALID_UUIDS[1]])
async def test_mapping_owner(monkeypatch, server):
    hmc = FakeHMC(mapping_server=server)
    await _run(monkeypatch, hmc)
    assert not _writes(hmc)


@pytest.mark.parametrize(
    "ports,groups",
    [
        ({}, set()),
        ({"fcs0": "", network.ABSENT_PORT: ""}, set()),
        ({network.ABSENT_PORT: "prod"}, set()),
        ({"fcs0": NAME}, set()),
        ({"fcs0": ""}, {NAME}),
        ({"fcs0": ""}, {NAME + "-r"}),
    ],
)
async def test_unsafe_baseline(monkeypatch, ports, groups):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: TAG)
    hmc = FakeHMC(fc_labels=ports, groups=groups)
    state = await _run(monkeypatch, hmc)
    assert not _writes(hmc)
    assert (
        sum(
            row["tool"].startswith("network baseline compare")
            and "labels" in row["tool"]
            for row in state.results
        )
        == 2
    )


@pytest.mark.parametrize(
    "tool,change",
    [
        (PORTS, {"name": VIOS.lower()}),
        (PORTS, {"lpar_id": "2"}),
        (PORTS, {"port_label": None}),
        (PORTS, {"port_label": "x\n"}),
        (PORTS, {"name": ""}),
        (PORTS, {"port_phys_loc": ""}),
        (PORTS, {"vios_uuid": FOREIGN}),
        (GROUPS, {"name": ""}),
        (GROUPS, {"vios": "unknown/2"}),
        (GROUPS, {"vios_names": "other"}),
        (GROUPS, {"vios_ids": "2"}),
        (GROUPS, {"type": "exclude"}),
        (GROUPS, {"vios": f"{VIOS}/1,{VIOS}/1"}),
    ],
)
async def test_conflicting_fields(monkeypatch, tool, change):
    hmc = FakeHMC()
    _change_read(monkeypatch, hmc, tool, lambda data: ("PASS", [data[0] | change]))
    await _run(monkeypatch, hmc)
    assert not _writes(hmc)


@pytest.mark.parametrize("tool", [PORTS, GROUPS])
@pytest.mark.parametrize(
    "damage",
    [
        lambda rows: ("FAIL", "lost"),
        lambda rows: ("PASS", rows * 2),
        lambda rows: ("PASS", rows + [None]),
        lambda rows: (
            "PASS",
            [{k: v for k, v in rows[0].items() if k not in {"port_label", "vios"}}],
        ),
    ],
)
async def test_disputed_inventory(monkeypatch, tool, damage):
    hmc = FakeHMC()
    _change_read(monkeypatch, hmc, tool, damage)
    await _run(monkeypatch, hmc)
    assert not _writes(hmc)


@pytest.mark.parametrize("read", range(2, 12))
@pytest.mark.parametrize("tool", [PORTS, GROUPS, "hmc_list_vios"])
async def test_transition_drift(monkeypatch, read, tool):
    hmc = FakeHMC(fc_labels={"fcs0": "prod", "fcs1": "keep"})

    def changed(rows):
        if tool == GROUPS:
            return "FAIL", "lost"
        if tool == PORTS:
            rows[1]["port_label"] = "drift"
        else:
            rows["entries"][0]["UUID"] = FOREIGN
        return "PASS", rows

    _change_read(
        monkeypatch, hmc, tool, changed, number=read + (tool == "hmc_list_vios")
    )
    state = await _run(monkeypatch, hmc)
    assert _writes(hmc) == WRITE_ORDER[: read - 1 - (read >= 9)]
    assert _manual(state)


@pytest.mark.parametrize("at", range(1, 9))
async def test_rejected_change_or_accepted_probe(monkeypatch, at):
    hmc = FakeHMC(fc_labels={"fcs0": "prod"})
    tool = WRITE_ORDER[at - 1]
    original = getattr(hmc, "_" + tool)

    def change(kwargs):
        if len(_writes(hmc)) == at:
            return ("PASS", {}) if at in (2, 6) else ("FAIL", "unconfirmed")
        return original(kwargs)

    monkeypatch.setattr(hmc, "_" + tool, change)
    state = await _run(monkeypatch, hmc)
    assert _writes(hmc) == WRITE_ORDER[:at]
    assert any("fcs0" in text and "labelvios" not in text for text in _manual(state))
    assert "failed" in _results(state).values()


@pytest.mark.parametrize("vios", [VIOS, "vios.prod"])
async def test_large_saved_comparisons(monkeypatch, tmp_path, vios):
    monkeypatch.setattr(arm, "VIOS", vios)
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: TAG)
    hmc = FakeHMC(
        groups={f"group-{i}" for i in range(400)},
        group_remove_fails=True,
        other_groups=("other,msp",),
    )
    hmc.scsi = (
        "".join(f"{vios},1,{n},server,any,any\n" for n in range(100, 200)) + hmc.scsi
    )
    hmc.scsi = hmc.scsi.replace(VIOS, vios)
    hmc.fc[0]["lpar_name"] = vios
    state = await _run(monkeypatch, hmc)
    path = tmp_path / "private.json"
    runner.evidence.write_results(
        path, json.dumps({"results": state.results}, default=str)
    )
    rows = json.loads(path.read_text())["results"]
    by_tool = {row["tool"]: row for row in rows}
    for phase, count in (("baseline", 400), ("final", 401)):
        names = by_tool[f"hmc_run_command (group names, {phase})"]["data"]
        assert len(names) == count + 1 and names[-1] == "other,msp"
        serving = by_tool[f"hmc_run_command (vSCSI adapters, label owners, {phase})"][
            "data"
        ]
        assert "".join(serving) == hmc.scsi
        assert len(by_tool[f"{GROUPS} (vFC group labels, {phase})"]["data"]) == count
        assert (
            by_tool[f"{PORTS} (FC-port labels, {phase})"]["data"][0]["port_label"] == ""
        )
    assert by_tool["network baseline compare (vFC group labels)"]["status"] == "FAIL"
    assert (
        by_tool[f"network baseline compare ({vios} FC-port labels)"]["status"] == "PASS"
    )
    warning = by_tool["network round trip"]["data"]
    for part in (
        "MANUAL RECOVERY REQUIRED",
        "VIOS partition 1",
        "fcs0",
        "fcs9999",
        NAME,
        NAME + "-r",
    ):
        assert part in warning
    assert "labelvios" not in warning
    if vios == VIOS:
        assert VIOS in warning


@pytest.mark.parametrize("at", [0, 2, 5])
@pytest.mark.parametrize("fault", ["client", "names"])
async def test_disputed_cli(monkeypatch, at, fault):
    hmc = FakeHMC(groups=set())
    cli = hmc._hmc_run_command

    def reply(kwargs):
        status, data = cli(kwargs)
        if len(_writes(hmc)) == at and any(t == PORTS for t, _ in hmc.calls):
            if fault == "client" and "--rsubtype scsi" in kwargs["cmd"]:
                data = data.replace(arm.LPAR, "other-client")
            if fault == "names" and kwargs["cmd"].startswith("lslabelvios"):
                data = "unreadable response"
        return status, data

    monkeypatch.setattr(hmc, "_hmc_run_command", reply)
    state = await _run(monkeypatch, hmc)
    assert len(_writes(hmc)) == at
    assert bool(_manual(state)) == bool(at)


@pytest.mark.parametrize("other", ["other,msp", f"{NAME},vscsi", f"{NAME}-r,vnic"])
async def test_non_vfc_groups(monkeypatch, other):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: TAG)
    hmc = FakeHMC(groups=set(), other_groups=(other,))
    state = await _run(monkeypatch, hmc)
    assert len(_writes(hmc)) == (7 if other == "other,msp" else 0)
    assert not _manual(state)


@pytest.mark.parametrize("at", [0, 2, 5])
@pytest.mark.parametrize("fault", ["remote", "slot", "member", "missing", None])
async def test_serving_relationship(monkeypatch, at, fault):
    hmc = FakeHMC()
    cli = hmc._hmc_run_command
    vioses = hmc._hmc_list_vios
    groups = hmc._hmc_list_vios_vfc_group_labels

    def scoped(kwargs):
        status, data = vioses(kwargs)
        resource = {"PartitionID": "2", "PartitionName": "vios-B"}
        data["entries"].append({"UUID": FOREIGN, "Resource": resource})
        return status, data

    def members(kwargs):
        status, rows = groups(kwargs)
        for row in rows:
            if row["name"] == arm.PRE_EXISTING_GROUP:
                row["vios"] += ",vios-B/2"
        return status, rows

    def inventory(kwargs):
        status, data = cli(kwargs)
        if "--rsubtype scsi" not in kwargs["cmd"]:
            return status, data
        data += "vios-B,2,10,server,any,any\n"
        if len(_writes(hmc)) == at and any(t == PORTS for t, _ in hmc.calls):
            if fault == "remote":
                data = data.replace("client,1,11", "client,2,11")
            if fault == "slot":
                data = data.replace("client,1,11", "client,1,12")
            if fault == "member":
                data = data.replace("vios-B", "other-vios")
            if fault == "missing":
                data = data.replace(f"{arm.LPAR},3,2,client,1,11\n", "")
        return status, data

    monkeypatch.setattr(hmc, "_hmc_run_command", inventory)
    monkeypatch.setattr(hmc, "_hmc_list_vios", scoped)
    monkeypatch.setattr(hmc, "_" + GROUPS, members)
    state = await _run(monkeypatch, hmc)
    assert len(_writes(hmc)) == (at if fault else 7)
    assert bool(_manual(state)) == bool(at and fault)


@pytest.mark.parametrize("digits", [200, 2100])
async def test_unreportable_port(monkeypatch, digits):
    port = "fcs" + "1" * digits
    hmc = FakeHMC(fc_labels={port: ""})
    state = await _run(monkeypatch, hmc)
    assert not _writes(hmc)
    baseline = next(
        r for r in state.results if r["tool"] == f"{PORTS} (FC-port labels, baseline)"
    )
    assert baseline["data"][0]["port_name"] == port
