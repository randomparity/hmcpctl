"""Finite metadata effects, durable intent and independent baseline requirements."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from resource_uuid_cases import INVALID_UUIDS
from respelled_uuids import Respelled

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import runner
from live_test.arms import system_profiles as arm

from hmcpctl.config import HMCConfig
from hmcpctl.operations.systems import profiles as domain

SYSTEM = "00000001-0000-4000-8000-000000000001"
PARTITIONS = [f"0000000{i}-0000-4000-8000-00000000000{i}" for i in (2, 3)]
PROFILES = [f"0000000{i}-0000-4000-8000-00000000000{i}" for i in (4, 5)]
UNSELECTED = "00000006-0000-4000-8000-000000000006"
FOREIGN = "00000009-0000-4000-8000-000000000009"


def config():
    return runner.LiveTestConfig(
        system_profile_members_json=json.dumps(
            [
                {"partition": "a", "profile": "base"},
                {"partition": "b", "profile": "base"},
            ]
        ),
        system_profile_writer_window=True,
    )


def snapshot():
    return {
        "system_uuid": SYSTEM,
        "stable": [SYSTEM, "mtms", [], {}],
        "records": [],
        "selected": [{"partition_uuid": uuid} for uuid in PARTITIONS],
    }


def outcome(action, name, number):
    from hmcpctl.jobs import JobOutcome
    from hmcpctl.operations.systems.profiles import SystemProfileOutcome

    cli = action in {"delete", "validate", "validate-and-activate"}
    job = (
        None
        if cli
        else JobOutcome(
            str(number),
            "COMPLETED_OK",
            False,
            None,
            None,
            True,
            f"/rest/api/uom/jobs/{number}",
        )
    )
    result = SystemProfileOutcome(
        SYSTEM,
        name,
        action,
        "ssh-command" if cli else "rest-job",
        "completed",
        job,
        None if cli else "0",
        "completed" if cli else None,
        "complete" if action in {"activate", "validate-and-activate"} else None,
        "not-applicable" if action == "validate" else "verified",
        (),
        (),
        None,
    )
    return json.loads(json.dumps(asdict(result)))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "reverse", "checkpoint", "failed", "drift"])
async def test_system_profiles_arm(monkeypatch, fault):
    state = runner.RunState(config=config(), group=arm.GROUP, hmc_config=object())
    current = snapshot()
    saved = []
    calls = []

    def checkpoint():
        saved.append(deepcopy(state.artifacts))
        if fault == "checkpoint":
            raise OSError("private destination unwritable")

    state.checkpoint = checkpoint

    async def observe(*_):
        return deepcopy(current)

    async def call(_client, tool, **args):
        if tool == "hmc_list_system_profiles":
            return "PASS", {
                "system_uuid": SYSTEM,
                "source": "ssh-command",
                "job": None,
                "command_status": "completed",
                "error": None,
                "records": deepcopy(
                    list(reversed(current["records"]))
                    if fault == "reverse"
                    else current["records"]
                ),
            }
        assert saved[-1].system_profile_phase.startswith("pending:")
        calls.append(tool)
        name = args["name"]
        action = tool.removeprefix("hmc_").split("_system_profile")[0]
        rows = {r["name"]: r for r in current["records"]}
        if action == "create":
            rows[name] = {
                "name": name,
                "members": current["selected"]
                if len(calls) == 1
                else current["selected"][:1],
            }
        if action == "update":
            row = rows.pop(name)
            row["name"] = args.get("new_name") or name
            if args.get("members") is not None:
                row["members"] = (
                    current["selected"]
                    if len(args["members"]) == 2
                    else current["selected"][1:2]
                )
            rows[row["name"]] = row
        if action == "delete":
            rows.pop(name)
        current["records"] = [rows[n] for n in sorted(rows)]
        current["stable"][2] = sorted(rows)
        if fault == "drift":
            current["stable"][1] = "other"
        result = outcome(action, (args.get("new_name") or name), len(calls))
        if fault == "failed":
            result["state"] = "uncertain"
        return "PASS", result

    monkeypatch.setattr(arm, "snapshot", observe)
    state.call = call
    if fault in {"checkpoint", "drift"}:
        with pytest.raises((OSError, ValueError)):
            await arm.exercise_system_profiles(None, state)
    else:
        await arm.exercise_system_profiles(None, state)
    if fault == "checkpoint":
        assert not calls
    elif fault in {"failed", "drift"}:
        assert len(calls) == 1
    else:
        assert len(calls) == 7
        assert state.artifacts.system_profile_phase == "finished"
        assert (
            await arm.reconcile(object(), state.config, state.artifacts) == snapshot()
        )
        permuted = deepcopy(state.artifacts)
        permuted.system_profile_baseline["listing"]["records"].reverse()
        arm.validate_finished(permuted, state.config)
        for fault_name in (
            "route",
            "system",
            "job",
            "phase",
            "listing",
            "baseline",
            "duplicate",
            "missing",
            "pair-order",
        ):
            bad = deepcopy(state.artifacts)
            if fault_name == "route":
                bad.system_profile_jobs[0]["outcome"]["backend"] = "ssh-command"
            elif fault_name == "system":
                bad.system_profile_jobs[0]["outcome"]["system_uuid"] = "foreign"
            elif fault_name == "job":
                bad.system_profile_jobs[1]["outcome"]["job"] = deepcopy(
                    bad.system_profile_jobs[0]["outcome"]["job"]
                )
            elif fault_name == "phase":
                bad.system_profile_phase = "pending:delete-d"
            elif fault_name == "listing":
                bad.system_profile_baseline["listing"]["records"] = []
            elif fault_name == "duplicate":
                rows = bad.system_profile_baseline["listing"]["records"]
                rows[1] = deepcopy(rows[0])
            elif fault_name == "missing":
                bad.system_profile_baseline["listing"]["records"].pop()
            elif fault_name == "pair-order":
                row = next(
                    r
                    for r in bad.system_profile_baseline["listing"]["records"]
                    if len(r["members"]) == 2
                )
                row["members"].reverse()
            else:
                bad.system_profile_baseline["before"]["stable"][1] = "foreign"
            with pytest.raises(ValueError):
                await arm.reconcile(object(), state.config, bad)
        state.artifacts.system_profile_jobs.pop()
        with pytest.raises(ValueError):
            await arm.reconcile(object(), state.config, state.artifacts)


@pytest.mark.asyncio
async def test_system_profiles_recovery_reads_before_partial_refusal(monkeypatch):
    state = runner.RunState(config=config())
    observed = AsyncMock(return_value=snapshot())
    monkeypatch.setattr(arm, "snapshot", observed)
    with pytest.raises(ValueError):
        await arm.reconcile(object(), state.config, state.artifacts)
    observed.assert_awaited_once()


def test_system_profiles_configuration_and_dispatch():
    assert runner.SUBTASK_GROUPS[arm.GROUP] == [44]
    assert 44 not in runner.SUBTASK_GROUPS["all"] + runner.SUBTASK_GROUPS["round2"]
    with pytest.raises((ValueError, json.JSONDecodeError)):
        arm.configured(runner.LiveTestConfig())


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [False, True])
async def test_system_profiles_snapshot_normal_policy(monkeypatch, foreign):
    system = "11111111-1111-4111-8111-111111111111"
    ids = [
        "22222222-2222-4222-8222-222222222222",
        "33333333-3333-4333-8333-333333333333",
    ]
    profile_ids = [
        "44444444-4444-4444-8444-444444444444",
        "55555555-5555-4555-8555-555555555555",
    ]
    native = [
        {
            "UUID": uuid,
            "Resource": {
                "PartitionID": str(i + 1),
                "PartitionName": name,
                "PartitionState": "not activated",
                "Description": "[hmcpctl owner:foreign created:2026-10-19]"
                if foreign
                else "",
            },
        }
        for i, (uuid, name) in enumerate(zip(ids, ("a", "b"), strict=True))
    ]
    hmc_config = HMCConfig.from_mapping(
        {"host": "hmc.test", "user": "test", "agent_id": "test"}
    )
    hmc = SimpleNamespace(
        config=hmc_config,
        get_managed_system=AsyncMock(
            return_value={
                "UUID": system,
                "Resource": {
                    "MachineTypeModelAndSerialNumber": {
                        "MachineType": "9009",
                        "Model": "42A",
                        "SerialNumber": "TEST",
                    }
                },
            }
        ),
        list_logical_partitions=AsyncMock(return_value=native),
        list_vios=AsyncMock(return_value=[]),
    )

    async def profiles(kind, uuid, child):
        return [
            {
                "UUID": profile_ids[ids.index(uuid)],
                "Resource": {
                    "ProfileName": "base",
                    "AssociatedPartition": {
                        "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{uuid}"
                    },
                },
            }
        ]

    hmc.list_child = profiles

    class Session:
        def __init__(self, cfg):
            assert "port" in cfg.model_fields_set

        async def __aenter__(self):
            return hmc

        async def __aexit__(self, *_):
            return False

    monkeypatch.setattr(arm, "HMCClient", Session)
    monkeypatch.setattr(arm, "resolve_system_uuid", AsyncMock(return_value=system))
    monkeypatch.setattr(
        domain, "run_hmc_command", AsyncMock(return_value="No results were found.")
    )
    monkeypatch.setattr(
        "hmcpctl.ssh.profiles.run_hmc_command",
        AsyncMock(return_value="No results were found."),
    )
    if foreign:
        with pytest.raises(PermissionError):
            await arm.snapshot(hmc_config, config())
    else:
        actual = await arm.snapshot(hmc_config, config())
        assert [m["partition_uuid"] for m in actual["selected"]] == ids
        assert hmc.list_logical_partitions.await_count == 2


class FakeHmc:
    """An HMC whose replies change the case of UUIDs and links from read to read."""

    def __init__(self, monkeypatch):
        self.config = HMCConfig.from_mapping(
            {"host": "hmc.test", "user": "test", "agent_id": "test"}
        )
        self.spelling, self.state = Respelled(), "not activated"
        self.profiles, self.damage = {"keep": [0]}, {}
        self.effects, self.reads, self.plan = [], 0, (99, {})
        monkeypatch.setattr(arm, "HMCClient", lambda _config: self)
        for module in (arm, domain):
            monkeypatch.setattr(module, "resolve_system_uuid", self.resolve)
        for module in ("hmcpctl.ssh.profiles", domain.__name__):
            monkeypatch.setattr(f"{module}.run_hmc_command", self.command)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def reply(self, value):
        self.spelling.turn += 1
        return self.spelling.reply(value)

    def uuid(self, value):
        return self.damage.get(value, value)

    async def resolve(self, *_):
        # Every inventory starts here; the run's first one is never damaged.
        # The extra turn gives each inventory another spelling than the one before it.
        self.reads += 1
        self.spelling.turn += 1
        if self.reads > 1 and len(self.effects) >= self.plan[0]:
            self.damage = self.plan[1]
        return self.reply(self.uuid(SYSTEM))

    async def get_managed_system(self, _uuid):
        mtms = {"MachineType": "9009", "Model": "42A", "SerialNumber": "TEST"}
        resource = {"MachineTypeModelAndSerialNumber": mtms}
        return self.reply({"UUID": self.uuid(SYSTEM), "Resource": resource})

    async def list_vios(self, _uuid):
        return []

    async def list_logical_partitions(self, _uuid):
        base = "https://hmc.test/rest/api/uom/LogicalPartition"
        return self.reply(
            [
                {
                    "UUID": self.uuid(uuid),
                    "Resource": {
                        "PartitionID": str(i + 1),
                        "PartitionName": "ab"[i],
                        "PartitionState": self.state,
                        "Description": "",
                        "AssociatedPartitionProfile": {
                            "href": f"{base}/{uuid}/LogicalPartitionProfile/{PROFILES[i]}"
                        },
                    },
                }
                for i, uuid in enumerate(PARTITIONS)
            ]
        )

    async def list_child(self, _kind, uuid, _child):
        uuid = self.spelling.request(uuid)
        i = [self.uuid(p) for p in PARTITIONS].index(uuid)
        link = {"href": f"https://hmc.test/rest/api/uom/LogicalPartition/{uuid}"}
        resource = {"ProfileName": "base", "AssociatedPartition": link}
        # The product compares a nested UUID key as text, so it changes only between inventories.
        nested = "abcdef07-0000-4000-8000-000000000007"
        nested = nested.upper() if self.reads % 2 else nested
        resource["Nested"] = dict.fromkeys(("UUID", "PartitionUUID", "AtomID"), nested)
        extra = {
            "UUID": self.uuid(UNSELECTED),
            "Resource": {**resource, "ProfileName": "extra"},
        }
        return self.reply(
            [{"UUID": self.uuid(PROFILES[i]), "Resource": resource}, extra]
        )

    async def command(self, _config, command, **_):
        rows = [
            [name, ",".join(str(i + 1) for i in ids), ",".join(["base"] * len(ids))]
            for name, ids in self.profiles.items()
        ]
        if "name:lpar_ids" in command:
            return "\n".join(
                ["name:lpar_ids:profile_names", *(":".join(r) for r in rows)]
            )
        return "\n".join(["name", *self.profiles])

    async def call(self, _client, tool, **args):
        if tool == "hmc_list_system_profiles":
            listing = await domain.list_system_profiles(self, SYSTEM)
            return "PASS", json.loads(json.dumps(asdict(listing)))
        self.effects.append(tool)
        action = tool.removeprefix("hmc_").split("_system_profile")[0]
        name = args["name"]
        members = ["ab".index(m["partition"]) for m in args.get("members") or []]
        if action == "create":
            self.profiles[name] = members
        elif action == "update":
            members = members or self.profiles[name]
            del self.profiles[name]
            name = args["new_name"] or name
            self.profiles[name] = members
        elif action == "delete":
            del self.profiles[name]
        else:
            action, self.state = args["action"], "running"
        return "PASS", self.reply(outcome(action, name, len(self.effects)))


def respelled_run(hmc, action="none"):
    configuration = replace(config(), system_profile_activation_action=action)
    state = runner.RunState(
        config=configuration, group=arm.GROUP, hmc_config=hmc.config
    )
    state.checkpoint, state.call = lambda: None, hmc.call
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["none", "validate-and-activate"])
async def test_system_profiles_survive_replies_that_change_uuid_case(
    monkeypatch, action
):
    hmc = FakeHmc(monkeypatch)
    state = respelled_run(hmc, action)
    activation = arm.activation_baseline

    def respelled(before, current, owned):
        assert before["system_uuid"] != current["system_uuid"]
        return activation(before, current, owned)

    monkeypatch.setattr(arm, "activation_baseline", respelled)
    await arm.exercise_system_profiles(None, state)
    assert len(hmc.effects) == (7 if action == "none" else 8)
    assert hmc.profiles == {"keep": [0]}
    saved = json.loads(json.dumps(state.artifacts.system_profile_baseline))
    for _ in range(3):
        hmc.spelling.turn += 1
        if action == "none":
            assert await arm.reconcile(hmc.config, state.config, state.artifacts)
        else:
            with pytest.raises(ValueError, match="known activation observations"):
                await arm.reconcile(hmc.config, state.config, state.artifacts)
    assert state.artifacts.system_profile_baseline == saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "action"),
    [*((n, "none") for n in (0, 1, 6, 7)), (6, "activate")],
)
@pytest.mark.parametrize("damaged", [SYSTEM, PARTITIONS[0], PROFILES[1], UNSELECTED])
@pytest.mark.parametrize("value", [FOREIGN, None, *INVALID_UUIDS[1:3]])
async def test_system_profiles_stop_when_a_reply_names_another_resource(
    monkeypatch, damaged, value, after, action
):
    hmc = FakeHmc(monkeypatch)
    state = respelled_run(hmc, action)
    hmc.plan = (after, {damaged: value})
    with pytest.raises((ValueError, TypeError, KeyError)):
        await arm.exercise_system_profiles(None, state)
    assert len(hmc.effects) == after


@pytest.mark.asyncio
async def test_system_profiles_recovery_reads_older_and_refuses_damaged_files(
    monkeypatch,
):
    hmc = FakeHmc(monkeypatch)
    state = respelled_run(hmc)
    await arm.exercise_system_profiles(None, state)
    baseline = state.artifacts.system_profile_baseline

    async def recovered(change):
        saved = deepcopy(state.artifacts)
        change(saved.system_profile_baseline["before"])
        saved.system_profile_baseline = json.loads(
            json.dumps(saved.system_profile_baseline)
        )
        return await arm.reconcile(hmc.config, state.config, saved)

    def spelled(before):
        before["stable"][0] = before["stable"][0].upper()
        rows = reversed(before["stable"][3].items())
        members = {}
        for key, (kind, resource, profiles) in rows:
            # One uppercase sibling reverses the order in which older files list them.
            profiles[-1][0] = profiles[-1][0].upper()
            text = json.dumps([kind, resource, sorted(profiles, key=lambda p: p[0])])
            assert json.loads(text)[2] != profiles
            members[key.upper()] = json.loads(text.replace("/abcdef", "/ABCDEF"))
        before["stable"][3] = members

    assert await recovered(spelled)
    key = next(iter(baseline["before"]["stable"][3]))
    for value in (FOREIGN, INVALID_UUIDS[1], None, 5):

        def partition(before, value=value):
            members = before["stable"][3]
            members[value] = members.pop(key)

        def profile(before, value=value):
            before["stable"][3][key][2][0][0] = value

        def record(before, value=value):
            before["records"][0]["members"][0]["profile_uuid"] = value

        def system(before, value=value):
            before["stable"][0] = value

        for change in (partition, profile, record, system):
            with pytest.raises(ValueError, match="baseline differs"):
                await recovered(change)

    def duplicate(before):
        before["stable"][3][key.upper()] = before["stable"][3][key]

    with pytest.raises(ValueError, match="baseline differs"):
        await recovered(duplicate)
    for value in (FOREIGN, INVALID_UUIDS[1], None):
        saved = deepcopy(state.artifacts)
        saved.system_profile_baseline["listing"]["system_uuid"] = value
        with pytest.raises(ValueError, match="whole-list reader proof"):
            await arm.reconcile(hmc.config, state.config, saved)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [FOREIGN, None, INVALID_UUIDS[1]])
@pytest.mark.parametrize("field", ["system_uuid", "profile_uuid"])
async def test_system_profiles_stop_on_a_listing_that_names_another_resource(
    monkeypatch, field, value
):
    hmc = FakeHmc(monkeypatch)
    state = respelled_run(hmc)

    async def call(client, tool, **args):
        status, data = await hmc.call(client, tool, **args)
        if tool == "hmc_list_system_profiles":
            row = data
            if field == "profile_uuid":
                row = data["records"][0]["members"][0]
            row[field] = value
        return status, data

    state.call = call
    await arm.exercise_system_profiles(None, state)
    assert len(hmc.effects) == 2
    assert state.artifacts.system_profile_phase == "confirmed:create-b"
