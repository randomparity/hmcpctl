"""Round2 producer/recovery integration at offline hardware boundaries."""

from __future__ import annotations

import copy
import json
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, make_dataclass
from pathlib import Path

import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED, NIL, NON_STRING_UUIDS

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import live_test_recovery as recovery
from live_test import baseline, inventory, runner
from live_test import config as live_config
from live_test.arms import provisioning
from live_test.config import hmc_identity
from live_test.observation import plain_data
from live_test.recovery import baseline as baseline_recovery

from hmcpctl.config import HMCConfig

LPAR_UUID = "66666666-7777-8888-9999-00000000abcd"
VIOS_UUID = "00000000-0000-4000-8000-000000000007"
CONFIG = HMCConfig.from_mapping({"host": "hmc.test", "user": "fixture"})


def snapshot(state):
    tables = {name: [] for name in baseline.TABLES}
    tables["system"] = [
        {
            "name": state.config.system_name,
            "type_model": "9009-42A",
            "serial_num": "anonymous",
        }
    ]
    tables["partitions"] = [
        {
            "lpar_id": "7",
            "name": "vios-R1",
            "lpar_env": "vioserver",
            "state": "Running",
        },
        {
            "lpar_id": "8",
            "name": state.config.lp3_name,
            "lpar_env": "aixlinux",
            "state": "Not Activated",
        },
    ]
    tables["vios"] = [{"id": "7", "name": "vios-R1", "uuid": VIOS_UUID}]
    return {
        "version": 1,
        "scope": {
            "host": CONFIG.host,
            "system": state.config.system_name,
            "vios_ids": [7],
        },
        "tables": tables,
    }


@pytest.fixture
def state():
    value = runner.RunState(
        config=live_config.LiveTestConfig(partition_profile_writer_window=True),
        group="round2",
    )
    value.artifacts.vios_uuid = VIOS_UUID
    value.artifacts.vios_partition_id = 7
    value.artifacts.vg_uuid = "volume-group"
    value.artifacts.vdisk_vg_name = value.config.vdisk_volume_group_name
    value.artifacts.lp3_baseline = {
        "description": "original",
        "proc_compat": {"profile": "default", "profile_mode": "default"},
        "state": "Not Activated",
    }
    return value


class Hardware:
    """MCP boundary preserving original objects and emulating owned temporary ones."""

    def __init__(self, state):
        self.state = state
        self.calls = []
        self.partitions = {state.config.lp3_name: ("original-uuid", "original")}
        self.disks = {state.config.vdisk_name}
        self.mappings = []
        self.fail = None
        self.foreign = False
        self.raw_mappings = []

    async def call(self, _client, tool, **kw):
        self.calls.append((tool, kw))
        if tool == "hmc_list_virtual_networks":
            return "PASS", [
                {"Resource": {"NetworkVLANID": self.state.config.provision_vlan_id}}
            ]
        if tool == "hmc_run_command":
            if kw["cmd"].startswith("viosvrcmd"):
                header = f"{self.state.config.vdisk_volume_group_name}:\nLV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT\n"
                return "PASS", header + "".join(
                    f"{name} jfs2 1 1 1 closed/syncd N/A\n"
                    for name in sorted(self.disks)
                )
            if kw["cmd"].endswith("-F name,lpar_id --header"):
                rows = [
                    f"{name},{number}"
                    for number, name in enumerate(self.partitions, start=8)
                ]
                return "PASS", "name,lpar_id\nvios-R1,7\n" + "\n".join(rows)
            if kw["cmd"].endswith("-F name --header"):
                return "PASS", "name\n" + "\n".join(self.partitions)
            return "PASS", ""
        if tool == "hmc_get_lpar_description":
            name = kw["lpar_name_or_uuid"]
            return "PASS", self.partitions[name][1]
        if tool == "hmc_list_lpars":
            return "PASS", [
                {"UUID": identity, "Resource": {"PartitionName": name}}
                for name, (identity, _) in self.partitions.items()
            ]
        if tool == "hmc_create_virtual_disk":
            self.disks.add(kw["disk_name"])
            return "PASS", {}
        if tool == "hmc_provision_lpar" and "continuation" in kw:
            return "PASS", {"operation": {"state": "terminal"}}
        if tool == "hmc_provision_lpar":
            name = kw["name"]
            token = "foreign" if self.foreign else kw.get("caller_token", "")
            self.partitions[name] = (
                "new-uuid",
                f"[hmcpctl owner:hmcpctl created:2026-10-14] [caller {token}]",
            )
            self.mappings = [
                {
                    "id": "vhost1/vtscsi1",
                    "lpar_uuid": "new-uuid",
                    "backing_kind": "VirtualDisk",
                    "backing_name": kw["storage"]["storage_name"],
                }
            ]
            if self.fail == "interrupt":
                raise KeyboardInterrupt
            if self.fail == "lost-response":
                return "FAIL", "transport lost after mutation"
            paused = self.fail == "paused"
            return "PASS", {
                "resource_created": True,
                "workflow_completed": not paused,
                "lpar_uuid": "new-uuid",
                "steps": [],
                "operation": {"state": "paused" if paused else "terminal"},
            }
        if tool in {"hmc_decommission_lpar", "hmc_delete_lpar"}:
            name = kw["lpar_name_or_uuid"]
            if self.fail == "cleanup":
                return "FAIL", "cleanup refused"
            self.partitions.pop(name, None)
            self.mappings = []
            return "PASS", {"resource_deleted": True, "workflow_completed": True}
        if tool == "hmc_list_storage_mappings":
            from hmcpctl.operations.storage.resources import storage_mapping

            return "PASS", [
                *self.mappings,
                *(asdict(storage_mapping(row)) for row in self.raw_mappings),
            ]
        if tool == "hmc_get_vios_storage_detail":
            return "PASS", {
                "Resource": {
                    "VirtualSCSIMappings": {"VirtualSCSIMapping": self.raw_mappings}
                }
            }
        if tool == "hmc_delete_virtual_disk":
            self.disks.discard(kw["disk_name"])
            return "PASS", {}
        return "PASS", {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "lost-response", "interrupt"])
async def test_st14_preserves_originals_and_cleans_owned_resources(
    state, monkeypatch, failure
):
    hardware = Hardware(state)
    hardware.fail = failure
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    try:
        await provisioning.exercise_storage_provisioning(None, state)
    except KeyboardInterrupt:
        assert failure == "interrupt"
    assert hardware.partitions == {state.config.lp3_name: ("original-uuid", "original")}
    assert hardware.disks == {state.config.vdisk_name}
    provisions = [kw for tool, kw in hardware.calls if tool == "hmc_provision_lpar"]
    assert len(provisions) == 1
    assert provisions[0]["name"] != state.config.lp3_name
    assert provisions[0]["storage"]["storage_name"] != state.config.vdisk_name
    assert provisions[0]["caller_token"]
    assert not any(kw.get("ownership_override") for _, kw in hardware.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("paused", [False, True])
async def test_st14_abandons_a_provision_it_left_open(state, monkeypatch, paused):
    """A paused operation would hold its partition guard past teardown (ADR 0313)."""
    hardware = Hardware(state)
    hardware.fail = "paused" if paused else None
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    await provisioning.exercise_storage_provisioning(None, state)
    abandons = [
        kw
        for tool, kw in hardware.calls
        if tool == "hmc_provision_lpar" and kw.get("continuation") == "abandon"
    ]
    request = next(
        kw["request_id"] for tool, kw in hardware.calls if tool == "hmc_provision_lpar"
    )
    assert abandons == (
        [{"request_id": request, "continuation": "abandon"}] if paused else []
    )


@pytest.mark.asyncio
async def test_st14_refuses_foreign_cleanup(state, monkeypatch):
    hardware = Hardware(state)
    hardware.foreign = True
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    await provisioning.exercise_storage_provisioning(None, state)
    assert not any(tool == "hmc_decommission_lpar" for tool, _ in hardware.calls)
    assert any(row["status"] == "FAIL" for row in state.results)
    assert hardware.partitions[state.config.lp3_name] == ("original-uuid", "original")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "state",
        "vios-identity",
        "selection",
        "description",
        "profile",
        "missing",
        "scope",
        "partial",
        "missing-disposition",
        "unreadable",
    ],
)
@pytest.mark.parametrize("group", ["round2", "round2-core"])
def test_actual_round2_recovery_has_independent_witness(
    state, monkeypatch, tmp_path, capsys, fault, group
):
    before = snapshot(state)
    state.artifacts.lp3_uuid = LPAR_UUID
    state.artifacts.lp3_baseline["lpars"] = {
        "UUID": LPAR_UUID,
        "Resource": {"PartitionName": state.config.lp3_name},
    }
    state.artifacts.lp3_baseline["round2_snapshot"] = before
    document = {
        "run": {
            "group": group,
            "subtasks": runner.SUBTASK_GROUPS[group],
            "partial": False,
        },
        "config": asdict(state.config),
        "hmc": hmc_identity(CONFIG),
        "artifacts": asdict(state.artifacts),
        "results": [],
    }
    if fault == "missing":
        document["artifacts"]["lp3_baseline"].pop("round2_snapshot")
    if fault == "selection":
        document["run"]["subtasks"] = document["run"]["subtasks"][:-1]
    if fault == "scope":
        document["hmc"]["host"] = "other.example.test"
    if fault == "partial":
        document["run"]["partial"] = True
    if fault == "missing-disposition":
        del document["run"]["partial"]
    reads = []

    async def capture(config, system, ids):
        reads.append((system, ids))
        result = copy.deepcopy(before)
        if fault == "state":
            result["tables"]["partitions"][1]["state"] = "Running"
        if fault == "vios-identity":
            result["tables"]["vios"][0]["uuid"] = "00000000-0000-4000-8000-000000000009"
        if fault == "unreadable":
            result["tables"].pop("partitions")
        return result

    async def call(_state, _client, tool, **kwargs):
        recovery.guard_read_only(tool, kwargs)
        if tool == "hmc_list_lpars":
            assert kwargs == {"system_name_or_uuid": state.config.system_name}
            return "PASS", {
                "entries": [state.artifacts.lp3_baseline["lpars"]],
                "unreadable_systems": [],
            }
        if tool == "hmc_get_lpar_description":
            return "PASS", "changed" if fault == "description" else "original"
        if tool == "hmc_get_lpar_proc_compat":
            return "PASS", {
                "profile": "default",
                "profile_mode": "POWER9" if fault == "profile" else "default",
            }
        raise AssertionError(f"unexpected hardware read {tool}")

    @asynccontextmanager
    async def served():
        yield None

    monkeypatch.setattr(baseline, "capture", capture)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(runner, "served_client", served)
    monkeypatch.setattr(runner.RunState, "call", call)
    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: CONFIG)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))
    if fault in {
        *("missing", "missing-disposition"),
        *("scope", "partial", "unreadable", "selection"),
    }:
        expected = 2
    else:
        expected = 0 if fault is None else 1
    assert recovery.main(["--results", str(path)]) == expected
    if fault == "missing-disposition" or (
        group == "round2-core" and fault == "partial"
    ):
        report = capsys.readouterr().out
        assert report.startswith("PARTIAL ")
        assert "completion unconfirmed" in report
        assert "finished" not in report
        assert "in flight" not in report
        assert "CLEAN" not in report
    assert reads == (
        []
        if fault in {"missing", "scope", "selection"}
        else [(state.config.system_name, [7])]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"), [(False, True), (True, True), (True, False)]
)
async def test_recovery_compares_scratch_against_original(
    monkeypatch, state, before, after
):
    from unittest.mock import AsyncMock

    original = snapshot(state)
    scratch = state.config.scratch_name
    if before:
        original["tables"]["partitions"].append(
            {
                "name": scratch,
                "lpar_id": "9",
                "lpar_env": "aixlinux",
                "state": "Not Activated",
            }
        )
    hardware = Round2Core()
    if before and after:
        hardware.responses["hmc_run_command"] += f"{scratch}\n"
    state = await core_run(monkeypatch, hardware, original)
    assert ("hmc_create_lpar" in hardware.calls) != before
    document = json.loads(
        json.dumps(
            {
                "run": {"group": state.group},
                "config": asdict(state.config),
                "hmc": hmc_identity(CONFIG),
                "artifacts": asdict(state.artifacts),
            }
        )
    )
    inputs = baseline_recovery.round2_inputs_from_document(
        document, runner.SUBTASK_GROUPS[state.group]
    )
    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: CONFIG)
    monkeypatch.setattr(baseline, "capture", AsyncMock(return_value=original))

    async def call(tool, **kwargs):
        recovery.guard_read_only(tool, kwargs)
        if tool == "hmc_list_lpars":
            entries = [
                {**hardware.responses["hmc_get_lpar"], "UUID": LPAR_UUID.upper()}
            ]
            if after:
                entries.append(
                    {"UUID": hardware.scratch, "Resource": {"PartitionName": scratch}}
                )
            return "PASS", {"entries": entries, "unreadable_systems": []}
        return (
            "PASS",
            inputs.description if "description" in tool else inputs.compatibility,
        )

    if before == after:
        assert await baseline_recovery.check_round2(call, inputs) == []
    else:
        with pytest.raises(baseline_recovery.StateUnreadable, match="partition"):
            await baseline_recovery.check_round2(call, inputs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved", "found", "admitted"),
    [
        (MIXED, MIXED.upper(), True),
        (MIXED, NIL, False),
        *((MIXED, value, False) for value in (*INVALID_UUIDS, *NON_STRING_UUIDS)),
        *((value, MIXED, False) for value in (*INVALID_UUIDS, *NON_STRING_UUIDS)),
        *((value, value, False) for value in (*INVALID_UUIDS, *NON_STRING_UUIDS)),
    ],
)
async def test_round2_core_recovery_compares_uuid_keys(
    monkeypatch, saved, found, admitted
):
    state = await core_run(monkeypatch, Round2Core())
    state.artifacts.lp3_baseline["lpars"] = {
        "UUID": saved,
        "Resource": {"PartitionName": state.config.lp3_name},
    }
    state.artifacts.lp3_uuid = found
    document = {
        "run": {"group": state.group},
        "config": json.loads(json.dumps(asdict(state.config))),
        "hmc": hmc_identity(CONFIG),
        "artifacts": asdict(state.artifacts),
    }
    tasks = runner.SUBTASK_GROUPS[state.group]
    if admitted:
        inputs = baseline_recovery.round2_inputs_from_document(document, tasks)
        assert inputs is not None and inputs.core_uuid == MIXED
        return
    with pytest.raises(ValueError, match="partition identity differs"):
        baseline_recovery.round2_inputs_from_document(document, tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["missing", "name", "saved", "replacement", "ambiguous", "unreadable", "malformed"],
)
async def test_round2_core_recovery_requires_original_partition(monkeypatch, fault):
    from unittest.mock import AsyncMock

    state = await core_run(monkeypatch, Round2Core())
    document = {
        "run": {"group": state.group},
        "config": json.loads(json.dumps(asdict(state.config))),
        "hmc": hmc_identity(CONFIG),
        "artifacts": asdict(state.artifacts),
    }
    tasks = runner.SUBTASK_GROUPS[state.group]
    if fault == "missing":
        del document["artifacts"]["lp3_uuid"]
    if fault == "name":
        document["config"]["lp3_name"] = "other"
    if fault == "saved":
        document["artifacts"]["lp3_uuid"] = VIOS_UUID
    if fault in ("missing", "name", "saved"):
        with pytest.raises(ValueError, match="partition"):
            baseline_recovery.round2_inputs_from_document(document, tasks)
        return
    inputs = baseline_recovery.round2_inputs_from_document(document, tasks)
    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: CONFIG)
    monkeypatch.setattr(baseline, "capture", AsyncMock(return_value=snapshot(state)))
    target = {
        "UUID": VIOS_UUID if fault == "replacement" else LPAR_UUID,
        "Resource": {"PartitionName": state.config.lp3_name},
    }

    async def call(tool, **kwargs):
        if tool == "hmc_list_lpars":
            assert kwargs == {"system_name_or_uuid": state.config.system_name}
            return "PASS", {
                "entries": [target, None]
                if fault == "malformed"
                else [target] * (2 if fault == "ambiguous" else 1),
                "unreadable_systems": ["unknown"] if fault == "unreadable" else [],
            }
        return (
            "PASS",
            inputs.description if "description" in tool else inputs.compatibility,
        )

    with pytest.raises(baseline_recovery.StateUnreadable, match="partition"):
        await baseline_recovery.check_round2(call, inputs)


@pytest.mark.asyncio
async def test_st8_refuses_existing_scratch(state, monkeypatch):
    hardware = Hardware(state)
    hardware.partitions[state.config.scratch_name] = ("foreign-uuid", "foreign")
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    await runner.exercise_lpar_lifecycle(None, state)
    assert not any(tool == "hmc_create_lpar" for tool, _ in hardware.calls)
    assert hardware.partitions[state.config.scratch_name] == ("foreign-uuid", "foreign")


@pytest.mark.asyncio
@pytest.mark.parametrize("served", [False, True])
async def test_st0_captures_fresh_round2_witness(state, monkeypatch, served):
    expected = snapshot(state)
    seen = []

    async def capture(config, system, ids):
        seen.append((system, ids))
        return copy.deepcopy(expected)

    async def call(_state, _client, tool, **kwargs):
        if tool == "hmc_get_lpar_description":
            return "PASS", "original"
        if tool == "hmc_get_lpar_proc_compat":
            return "PASS", plain_data(
                make_dataclass("Compatibility", ["profile", "profile_mode"])(
                    "default", "default"
                )
                if served
                else {"profile": "default", "profile_mode": "default"}
            )
        if tool == "hmc_list_vios":
            return "PASS", [{"UUID": VIOS_UUID, "Resource": {"PartitionID": "7"}}]
        if tool == "hmc_run_command":
            return "PASS", "1,Not Activated"
        return "PASS", {}

    monkeypatch.setattr(baseline, "capture", capture)
    monkeypatch.setattr(runner.RunState, "call", call)
    await inventory.capture_lpar_baseline(None, state)
    assert state.artifacts.lp3_baseline.get("round2_snapshot") == expected
    assert seen == [(state.config.system_name, [7])]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["partition", "disk", "inventory", "cleanup"])
async def test_fixture_admission_and_cleanup_fail_closed(state, monkeypatch, fault):
    hardware = Hardware(state)
    monkeypatch.setattr(provisioning.secrets, "token_hex", lambda _: "deadbeef")
    if fault == "partition":
        hardware.partitions["hmcpctl-live-round2-deadbeef"] = ("foreign", "foreign")
    if fault == "disk":
        hardware.disks.add("hp14deadbeef")
    if fault == "cleanup":
        hardware.fail = fault
    original = hardware.call

    async def call(_state, client, tool, **kwargs):
        if fault == "inventory" and tool == "hmc_run_command":
            return "PASS", "unparseable listing"
        return await original(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    await provisioning.exercise_storage_provisioning(None, state)
    assert any(row["status"] == "FAIL" for row in state.results)
    assert hardware.partitions[state.config.lp3_name] == ("original-uuid", "original")
    assert state.config.vdisk_name in hardware.disks
    if fault != "cleanup":
        assert not any(
            tool
            in {
                "hmc_provision_lpar",
                "hmc_create_virtual_disk",
                "hmc_delete_virtual_disk",
                "hmc_decommission_lpar",
            }
            for tool, _ in hardware.calls
        )
    else:
        assert "hp14deadbeef" in hardware.disks
        assert not any(tool == "hmc_delete_virtual_disk" for tool, _ in hardware.calls)


@pytest.mark.asyncio
async def test_round2_property_reader_enforces_readonly(state, monkeypatch):
    inputs = baseline_recovery.Round2Inputs(
        snapshot(state),
        hmc_identity(CONFIG),
        state.config.lp3_name,
        "original",
        {"profile": "default", "profile_mode": "default"},
    )
    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: CONFIG)

    async def capture(*args):
        return snapshot(state)

    monkeypatch.setattr(baseline, "capture", capture)
    calls = []

    async def remote(_state, _client, tool, **kw):
        calls.append(tool)
        return "PASS", "original" if "description" in tool else inputs.compatibility

    monkeypatch.setattr(runner.RunState, "call", remote)
    guarded = recovery._read_only_caller(None, state)
    assert await baseline_recovery.check_round2(guarded, inputs) == []
    assert calls == ["hmc_get_lpar_description", "hmc_get_lpar_proc_compat"]
    with pytest.raises(recovery.MutatingCallRefused):
        await guarded("hmc_set_lpar_description", description="changed")
    assert len(calls) == 2


def test_producer_to_recovery_composes_real_baseline_parsers(
    state, monkeypatch, tmp_path
):
    """Real producer, serializer, recovery main and baseline over only transport doubles."""
    import asyncio
    import shlex

    from hmcpctl.ssh import io_inventory, profiles, sriov
    from hmcpctl.ssh.commands import HMC_NO_RESULTS
    from hmcpctl.xmlutil import ATOM_NS

    uom = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"

    hardware = Hardware(state)
    group_uuid = "00000000-0000-4000-8000-000000000008"
    state.artifacts.vg_uuid = group_uuid
    transport_reads = []

    async def ssh(config, command):
        transport_reads.append(command)
        recovery.guard_read_only("hmc_run_command", {"cmd": command})
        if command.startswith("viosvrcmd "):
            return (await hardware.call(None, "hmc_run_command", cmd=command))[1]
        fields = shlex.split(command)[shlex.split(command).index("-F") + 1]
        if "-r sys " in command:
            return fields + f"\n{state.config.system_name},9009-42A,anonymous\n"
        if "-r lpar " in command:
            return (
                fields
                + f"\n7,vios-R1,vioserver,Running\n8,{state.config.lp3_name},aixlinux,Not Activated\n"
            )
        return fields + "\n"

    class ReadOnlyHMC:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def list_system_summaries(self):
            return [
                {
                    "UUID": "00000000-0000-4000-8000-000000000010",
                    "SystemName": state.config.system_name,
                }
            ]

        async def find_vios_by_name(self, name, **kwargs):
            assert name == "vios-R1"
            return {"UUID": VIOS_UUID}

        async def _get(self, path, kind, **kwargs):
            transport_reads.append(path)
            if kind == "VirtualIOServer":
                assert not hardware.mappings
                resource = "<VirtualIOServer><VirtualSCSIMappings><Metadata><Atom/></Metadata></VirtualSCSIMappings></VirtualIOServer>"
                identity = VIOS_UUID
            else:
                assert kind == "VolumeGroup"
                resource = f"<VolumeGroup><GroupName>{state.config.vdisk_volume_group_name}</GroupName></VolumeGroup>"
                identity = group_uuid
            resource = resource.replace(f"<{kind}>", f'<{kind} xmlns="{uom}">')
            return f'<feed xmlns="{ATOM_NS}"><entry><id>{identity}</id><content>{resource}</content></entry></feed>'

        def __getattr__(self, name):
            raise AssertionError(f"unapproved HMC transport {name}")

    for module in (baseline, io_inventory, profiles, sriov):
        monkeypatch.setattr(module, "run_hmc_command", ssh)
    monkeypatch.setattr(baseline, "HMCClient", lambda _: ReadOnlyHMC())
    before = asyncio.run(baseline.capture(CONFIG, state.config.system_name, [7]))
    state.artifacts.lp3_baseline["round2_snapshot"] = before
    original_call = hardware.call

    async def call(_state, client, tool, **kwargs):
        if tool == "hmc_get_lpar_proc_compat":
            return "PASS", {"profile": "default", "profile_mode": "default"}
        if tool == "hmc_run_command" and kwargs["cmd"].startswith("lshwres "):
            return "PASS", HMC_NO_RESULTS
        return await original_call(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    asyncio.run(provisioning.exercise_storage_provisioning(None, state))
    document = {
        "run": {
            "group": "round2",
            "subtasks": runner.SUBTASK_GROUPS["round2"],
            "partial": False,
        },
        "config": asdict(state.config),
        "hmc": hmc_identity(CONFIG),
        "artifacts": asdict(state.artifacts),
        "results": state.results,
    }
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document))

    @asynccontextmanager
    async def served():
        yield None

    monkeypatch.setattr(runner, "served_client", served)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(baseline_recovery, "HMCConfig", lambda: CONFIG)
    assert recovery.main(["--results", str(path)]) == 0
    assert len(transport_reads) >= 16


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["scratch", "provision"])
async def test_malformed_partition_admission_never_mutates(
    state, monkeypatch, scenario
):
    hardware = Hardware(state)
    original = hardware.call

    async def call(_state, client, tool, **kwargs):
        if tool == "hmc_run_command" and kwargs["cmd"].startswith("lssyscfg "):
            return "PASS", "not a partition inventory"
        return await original(client, tool, **kwargs)

    monkeypatch.setattr(runner.RunState, "call", call)
    if scenario == "scratch":
        await runner.exercise_lpar_lifecycle(None, state)
    else:
        await provisioning.exercise_storage_provisioning(None, state)
    assert not any(
        tool in {"hmc_create_lpar", "hmc_create_virtual_disk", "hmc_provision_lpar"}
        for tool, _ in hardware.calls
    )


def test_restored_context_drops_prior_round2_witnesses(state, tmp_path):
    state.artifacts.lp3_baseline.update(
        round2_snapshot=snapshot(state), round2_fixture={"name": "old"}
    )
    path = tmp_path / "prior.json"
    path.write_text(
        json.dumps(
            {
                "config": asdict(state.config),
                "hmc": hmc_identity(CONFIG),
                "artifacts": asdict(state.artifacts),
                "results": [],
            }
        )
    )
    restored = runner.RunState(config=state.config)
    assert runner._restore_artifacts_from_results(restored, CONFIG, str(path))
    assert "round2_snapshot" not in restored.artifacts.lp3_baseline
    assert "round2_fixture" not in restored.artifacts.lp3_baseline
    assert restored.artifacts.lp3_baseline["description"] == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["bare", "optical", "malformed", "fixture"])
async def test_st14_cleanup_classifies_complete_unbacked_mapping_inventory(
    state, monkeypatch, shape
):
    hardware = Hardware(state)
    mapping = {
        "ServerAdapter": {
            "AdapterName": "vhost9",
            "VirtualSlotNumber": "19",
            "RemoteLogicalPartitionID": "9",
            "RemoteSlotNumber": "3",
        }
    }
    if shape == "optical":
        mapping["TargetDevice"] = {
            "VirtualOpticalTargetDevice": {"TargetName": "vtopt9"}
        }
    elif shape == "malformed":
        mapping["Storage"] = {}
    elif shape == "fixture":
        mapping["TargetDevice"] = {"VirtualDiskTargetDevice": {"TargetName": "vtscsi9"}}
        mapping["Storage"] = {"VirtualDisk": {"DiskName": "hp14deadbeef"}}
    hardware.raw_mappings = [mapping]
    monkeypatch.setattr(provisioning.secrets, "token_hex", lambda _: "deadbeef")
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    await provisioning.exercise_storage_provisioning(None, state)
    assert hardware.partitions == {state.config.lp3_name: ("original-uuid", "original")}
    if shape in {"bare", "optical"}:
        assert hardware.disks == {state.config.vdisk_name}
        assert not any(row["status"] == "FAIL" for row in state.results)
    else:
        assert "hp14deadbeef" in hardware.disks
        assert not any(tool == "hmc_delete_virtual_disk" for tool, _ in hardware.calls)
        assert any(row["status"] == "FAIL" for row in state.results)


class Round2Core:
    """Stateful offline MCP boundary. Reject calls outside the core route."""

    def __init__(self, fault=""):
        from test_live_runner import _st1_responses

        self.fault = fault
        self.calls = []
        self.description = "" if fault == "empty" else "original"
        if fault == "same":
            self.description = "MCP live-test probe R2 safe to clear"
        if fault == "caller":
            self.description = "[caller T-1] notes"
        if fault == "unwritable":
            self.description = "two\nlines"
        self.scratch = "00000000-0000-4000-8000-000000000009"
        if fault == "bad-uuid":
            self.scratch = "foreign-lpar-name"
        if fault == "original-uuid":
            self.scratch = _st1_responses()["hmc_get_lpar"]["UUID"]
        if fault == "original-uuid-case":
            self.scratch = LPAR_UUID.upper()
        self.waits = []
        self.job = {"Resource": {"JobID": "power", "Status": "COMPLETED_OK"}}
        self.shutdown = {"Resource": {"JobID": "shutdown", "Status": "COMPLETED_OK"}}
        self.responses = {
            **_st1_responses(),
            "hmc_get_lpar": {
                "UUID": LPAR_UUID,
                "Resource": {"PartitionName": live_config.LiveTestConfig().lp3_name},
            },
            "hmc_get_lpar_proc_compat": {
                "profile": "default",
                "profile_mode": "default",
            },
            "hmc_list_vios": [{"UUID": VIOS_UUID, "Resource": {"PartitionID": "7"}}],
            "hmc_list_lpars": [{"UUID": "original"}],
            "hmc_get_lpar_state": "Not Activated",
            "hmc_read_lpar_refcodes": [
                {
                    "lpar_name": live_config.LiveTestConfig().lp3_name,
                    "refcode": "CA000001",
                }
            ],
            "hmc_run_command": "name\nvios-R1\nexample-lt-609-lpar\n",
            "hmc_create_lpar": {
                "resource_created": True,
                "workflow_completed": fault != "create",
                "ownership_stamped": True,
                "lpar": {"UUID": self.scratch},
            },
            "hmc_power_on_lpar": {"already_activated": False, "job": self.job},
            "hmc_power_off_lpar": self.shutdown,
            "hmc_delete_lpar": {},
        }

    async def call(self, client, tool, **kwargs):
        self.calls.append(tool)
        if tool in ("hmc_power_on_lpar", "hmc_power_off_lpar"):
            assert kwargs["wait"] is False
        if tool == "hmc_power_off_lpar":
            assert kwargs["immediate"] is True
        if tool == "hmc_get_lpar_state" and self.calls.count(tool) == 2:
            assert kwargs == {
                "system_name_or_uuid": live_config.LiveTestConfig().system_name,
                "lpar_name_or_uuid": self.scratch,
            }
            return (
                "PASS",
                "Not Activated" if self.fault == "inactive" else "Open Firmware",
            )

        if tool == "hmc_list_lpars" and self.calls.count(tool) == 2:
            assert kwargs == {
                "system_name_or_uuid": live_config.LiveTestConfig().system_name
            }
            entries = [self.responses["hmc_get_lpar"]]
            if self.fault == "residue":
                entries.append(
                    {
                        "UUID": self.scratch,
                        "Resource": {
                            "PartitionName": live_config.LiveTestConfig().scratch_name
                        },
                    }
                )
            return "PASS", {"entries": entries, "unreadable_systems": []}
        if tool in ("hmc_power_on_lpar", "hmc_power_off_lpar", "hmc_delete_lpar"):
            assert kwargs["lpar_name_or_uuid"] == self.scratch
        if (
            tool == "hmc_get_lpar"
            and self.fault == "substitution"
            and self.calls.count(tool) == 2
        ):
            return "PASS", {
                "UUID": VIOS_UUID,
                "Resource": {"PartitionName": live_config.LiveTestConfig().lp3_name},
            }
        if tool == "hmc_get_lpar_description":
            if self.fault == "malformed":
                return "PASS", {}
            if self.fault == "conflict" and self.calls.count(tool) == 2:
                return "PASS", "different"
            return "PASS", self.description + "\r\n"
        if tool == "hmc_set_lpar_description":
            if self.fault != "restore" or self.calls.count(tool) == 1:
                self.description = kwargs["description"]
            if self.fault == "interrupt":
                raise KeyboardInterrupt
            return "PASS", "ok"
        if (
            tool == "hmc_get_lpar"
            and kwargs["lpar_name_or_uuid"] == live_config.LiveTestConfig().scratch_name
        ):
            return "PASS", {
                "UUID": "foreign" if self.fault == "foreign" else self.scratch
            }
        if tool in {"hmc_get_job", "hmc_wait_for_job"}:
            assert "job_href" not in kwargs
            return self._job_result(tool, kwargs["job_id"])
        return "PASS", plain_data(self.responses[tool])

    def _job_result(self, tool, identifier):
        from hmcpctl.jobs import job_outcome

        if tool == "hmc_wait_for_job":
            self.waits.append(identifier)
        if "hmc_delete_lpar" not in self.calls:
            assert tool == "hmc_wait_for_job"
            raw = self.shutdown if "hmc_power_off_lpar" in self.calls else self.job
            outcome = plain_data(job_outcome(identifier, raw))
            if self.fault == "timeout":
                outcome["timed_out"] = True
            if self.fault == "shutdown-wait" and raw is self.shutdown:
                outcome["job"]["Resource"]["Status"] = "COMPLETED_WITH_ERROR"
            return "PASS", outcome

        assert identifier == "power"
        raw = copy.deepcopy(self.job)
        if self.fault == tool:
            del raw["Resource"]["JobID"]
            raw["link"] = "/unrelated/power"
        if self.fault == "mismatch":
            raw["Resource"]["JobID"] = "other"
        outcome = plain_data(job_outcome(identifier, raw))
        if self.fault == "status":
            outcome["job"]["Resource"]["Status"] = "COMPLETED_WITH_ERROR"
        return "FAIL" if self.fault == "failed" else "PASS", outcome


async def core_run(monkeypatch, hardware, original=None):
    from unittest.mock import AsyncMock

    state = runner.RunState(group="round2-core", hmc_config=CONFIG)
    state.call = hardware.call
    with monkeypatch.context() as patch:
        patch.setattr(
            baseline, "capture", AsyncMock(return_value=original or snapshot(state))
        )
        for task in runner.SUBTASK_GROUPS[state.group]:
            await runner.SUBTASKS[task](None, state)
            if any(row["status"] != "PASS" for row in state.results):
                break
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "waits"),
    [
        ("missing", []),
        ("link-only", []),
        ("already", []),
        ("failed-submission", []),
        ("timeout", ["power"]),
        ("inactive", ["power"]),
        ("missing-shutdown", ["power"]),
        ("duplicate-shutdown", ["power"]),
        ("shutdown-wait", ["power", "shutdown"]),
    ],
)
async def test_round2_core_holds_uncertain_power(monkeypatch, fault, waits):
    hardware = Round2Core(fault)
    if fault == "missing":
        hardware.responses["hmc_power_on_lpar"] = {}
    elif fault == "link-only":
        hardware.responses["hmc_power_on_lpar"]["job"] = {"link": "/unrelated/power"}
    elif fault == "already":
        hardware.responses["hmc_power_on_lpar"]["already_activated"] = True
    elif fault == "failed-submission":
        hardware.responses["hmc_power_on_lpar"]["job"] = {
            "Resource": {"JobID": "power", "Status": "FAILED_TO_START"}
        }
    elif fault == "missing-shutdown":
        hardware.responses["hmc_power_off_lpar"] = {}
    elif fault == "duplicate-shutdown":
        hardware.responses["hmc_power_off_lpar"] = hardware.job
    state = await core_run(monkeypatch, hardware)
    assert hardware.waits == waits
    assert state.results[-1]["subtask"] == 8
    assert state.results[-1]["status"] == "FAIL"
    assert state.artifacts.scratch_uuid == hardware.scratch
    assert not state.artifacts.job_uuid_sample
    assert "hmc_delete_lpar" not in hardware.calls
    assert "hmc_get_job" not in hardware.calls
    if fault in {
        "missing",
        "link-only",
        "already",
        "failed-submission",
        "timeout",
        "inactive",
    }:
        assert "hmc_power_off_lpar" not in hardware.calls


@pytest.mark.asyncio
async def test_round2_core_waits_by_submission_even_with_conflicting_link(monkeypatch):
    from hmcpctl.client.core import HMCClient
    from hmcpctl.operations.lpar.activation import power_on_lpar

    class Offline:
        config = HMCConfig.from_mapping(
            {"host": "hmc.test", "user": "fixture", "authorize_power_operations": False}
        )
        wait_for_job_entry = HMCClient.wait_for_job_entry
        get_job_entry = HMCClient.get_job_entry
        entered = False

        async def get_quick_property(self, *args):
            return "Running" if self.entered else "Not Activated"

        async def submit_job(self, path, document):
            self.entered = True
            return {
                "Resource": {"JobID": "submitted-A"},
                "link": "/rest/api/uom/jobs/power",
            }

        async def _web_get(self, path):
            assert path == "/rest/api/uom/jobs/power"
            return (
                b'<entry xmlns="http://www.w3.org/2005/Atom"><id>urn:uuid:power</id>'
                b"<content><JobResponse><JobID>power</JobID><Status>COMPLETED_OK</Status>"
                b"</JobResponse></content></entry>"
            )

    hardware = Round2Core()
    waited = await power_on_lpar(Offline(), hardware.scratch, wait=True)
    assert waited.job["Resource"]["JobID"] == "power"
    submitted = await power_on_lpar(Offline(), hardware.scratch, wait=False)
    hardware.responses["hmc_power_on_lpar"] = plain_data(submitted)
    state = await core_run(monkeypatch, hardware)
    assert hardware.waits == ["submitted-A"]
    assert state.results[-1]["status"] == "FAIL"
    assert "hmc_power_off_lpar" not in hardware.calls
    assert "hmc_delete_lpar" not in hardware.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "empty",
        "hmc_get_job",
        "hmc_wait_for_job",
        "mismatch",
        "status",
        "failed",
        "same",
        "unwritable",
        "caller",
        "restore",
        "residue",
    ],
)
async def test_round2_core_evidence(monkeypatch, fault):
    hardware = Round2Core(fault)
    state = await core_run(monkeypatch, hardware)
    errors = {row["subtask"] for row in state.results if row["status"] != "PASS"}
    if fault in {"same", "unwritable", "caller"}:
        assert errors == {10}
        assert "hmc_set_lpar_description" not in hardware.calls
    elif fault == "residue":
        assert errors == {8}
    elif fault == "restore":
        assert errors == {10}
        assert hardware.description != "original"
    elif fault in ("", "empty"):
        assert not errors
        assert hardware.waits == ["power", "shutdown", "power"]
        assert hardware.calls.count("hmc_get_lpar_state") == 2
        assert len(state.observations) == 14
        assert hardware.description == ("" if fault == "empty" else "original")
    else:
        assert errors == {12}
    assert "hmc_create_lpar" in hardware.calls
    assert "hmc_delete_lpar" in hardware.calls
    assert "hmc_create_virtual_disk" not in hardware.calls
    assert "hmc_provision_lpar" not in hardware.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "malformed",
        "conflict",
        "foreign",
        "create",
        "interrupt",
        "bad-uuid",
        "original-uuid",
        "original-uuid-case",
        "substitution",
        "mismatch",
    ],
)
async def test_round2_core_stops_before_unsafe_writes(monkeypatch, tmp_path, fault):
    from unittest.mock import AsyncMock

    hardware = Round2Core(fault)

    @asynccontextmanager
    async def served():
        yield None

    monkeypatch.setattr(runner, "served_client", served)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    monkeypatch.setattr(runner.RunState, "call", hardware.call)
    monkeypatch.setattr(
        baseline, "capture", AsyncMock(return_value=snapshot(runner.RunState()))
    )
    path = tmp_path / "test-results-round2-core.json"
    attempt = runner._execute_run(
        subtask_filter=None,
        group="round2-core",
        config=live_config.LiveTestConfig(),
        hmc_config=CONFIG,
        environment=None,
        results_path=str(path),
        detach_probe=False,
    )
    if fault == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            await attempt
        doc = json.loads(path.read_text())
        assert doc["run"]["partial"]
        assert doc["artifacts"]["lp3_baseline"]["description"] == "original"
        assert doc["artifacts"]["lp3_baseline"]["round2_snapshot"]
        return
    assert await attempt == 1
    from live_test_evidence import render

    doc = json.loads(path.read_text())
    run = doc["run"]
    assert run["subtasks"] == [0, 1, 4, 8, 10, 12]
    report = render(doc)
    if fault == "mismatch":
        assert doc["results"][-1]["subtask"] == 12
        assert run["partial"] is False
        assert "Subtasks dispatched" in report
        return
    assert run["partial"] is True
    assert "Subtasks selected" in report
    assert "completion unconfirmed" in report
    assert "in flight" not in report
    assert "hmc_power_on_lpar" not in hardware.calls
    assert "hmc_delete_lpar" not in hardware.calls
    assert "hmc_set_lpar_description" not in hardware.calls
    if fault in {"conflict", "malformed", "substitution"}:
        assert "hmc_create_lpar" not in hardware.calls


def test_round2_core_requires_fresh_exact_selection(tmp_path):
    result = tmp_path / "test-results-round2-core.json"
    group = "round2-core"
    assert runner._prepare_selection(None, group, str(result)) == (
        [0, 1, 4, 8, 10, 12],
        [],
    )
    for task, selected, path in (
        (14, group, result),
        (None, "round2", result),
        (None, group, tmp_path / "other.json"),
    ):
        with pytest.raises(ValueError):
            runner._prepare_selection(task, selected, str(path))
    result.with_name("test-results-round2-core-observations.json").touch()
    with pytest.raises(ValueError):
        runner._prepare_selection(None, group, str(result))


@pytest.mark.asyncio
async def test_round2_core_matches_uuids_in_another_letter_case(monkeypatch):
    class Respelled(Round2Core):
        async def call(self, client, tool, **kwargs):
            status, data = await super().call(client, tool, **kwargs)
            if "hmc_create_lpar" not in self.calls:
                return status, data
            if tool == "hmc_get_lpar":
                data = {**data, "UUID": data["UUID"].upper()}
            if tool == "hmc_list_lpars":
                (entry,) = data["entries"]
                data["entries"] = [{**entry, "UUID": entry["UUID"].upper()}]
            return status, data

    hardware = Respelled()
    hardware.scratch = "0000000a-abcd-4000-8000-000000000009"
    hardware.responses["hmc_create_lpar"]["lpar"]["UUID"] = hardware.scratch
    state = await core_run(monkeypatch, hardware)
    assert not [row for row in state.results if row["status"] != "PASS"]
    assert "hmc_delete_lpar" in hardware.calls
    assert state.artifacts.scratch_uuid is None


@pytest.mark.parametrize(
    ("found", "saved", "name", "matches"),
    [
        (MIXED.upper(), MIXED, "lpar-A", True),
        (NIL, MIXED, "lpar-A", False),
        ("malformed", "malformed", "lpar-A", False),
        (None, None, "lpar-A", False),
        (MIXED, MIXED, "LPAR-A", False),
    ],
)
def test_core_partition_matches_uuid_key_and_exact_name(found, saved, name, matches):
    entry = {"UUID": found, "Resource": {"PartitionName": name}}

    def match(*entries):
        listing = {"entries": list(entries), "unreadable_systems": []}
        return inventory.core_partitions_match(
            listing, "lpar-A", saved, "scratch", scratch_present=False
        )

    assert match(entry) is matches
    assert not match(entry, entry)
