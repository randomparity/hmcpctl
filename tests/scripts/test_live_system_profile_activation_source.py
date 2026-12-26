"""Offline safety contracts for the new-owned-fixture calibration arm."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED, NON_STRING_UUIDS

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from live_test.arms import system_profile_activation_source as arm

from hmcpctl.config import HMCConfig

S = "abcd0001-0000-4000-8000-000000000001"
L = "abcd0002-0000-4000-8000-000000000002"
P = "abcd0003-0000-4000-8000-000000000003"


@pytest.fixture
def packet(monkeypatch):
    binding = {
        "profile": "selected",
        "host": "hmc.test",
        "port": 443,
        "system_uuid": S,
        "selected_inventory": {
            "UUID": S,
            "Resource": {
                "SystemName": "isolated",
                "MachineTypeModelAndSerialNumber": {
                    "MachineType": "9009",
                    "Model": "22A",
                    "SerialNumber": "TEST000",
                },
            },
        },
    }
    raw = json.dumps(binding)
    monkeypatch.setattr(arm, "BINDING_SHA256", hashlib.sha256(raw.encode()).hexdigest())
    return {
        "binding_json": raw,
        "grant": "temporary-fixtures-20261019",
        "owner": "test-owner",
        "caller_token": "q1725-d647765d",
        "negative_cases": False,
        "tested_commit": "a" * 40,
        "tested_tree": "b" * 40,
        "baseline_sha256": None,
    }


def test_exact_binding_and_closed_packet(packet):
    assert arm.binding(packet)["system_uuid"] == S
    packet["binding_json"] += " "
    with pytest.raises(ValueError, match="binding"):
        arm.binding(packet)


@pytest.mark.parametrize(
    "field,value",
    [
        ("grant", "other"),
        ("negative_cases", 1),
        ("caller_token", "other"),
        ("owner", ""),
        ("tested_commit", "main"),
        ("extra", True),
    ],
)
def test_packet_rejects_unapproved_surface(packet, field, value):
    packet[field] = value
    with pytest.raises(ValueError):
        arm.binding(packet)


def test_context_is_checked_before_client_and_port_explicit(packet, monkeypatch):
    config = HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "operator",
            "agent_id": "test-owner",
            "authorize_power_operations": True,
        }
    )
    monkeypatch.setattr(arm, "load_profile", lambda _, *, document: config)
    monkeypatch.setattr(
        arm,
        "load_profile_document",
        lambda: SimpleNamespace(
            data={"profiles": {"selected": {"host": "hmc.test", "user": "operator"}}}
        ),
    )
    monkeypatch.delenv("HMC_HOST", raising=False)
    actual = arm.configured(packet)
    assert actual.port == 443 and "port" in actual.model_fields_set
    monkeypatch.setenv("HMC_HOST", "foreign.test")
    with pytest.raises(ValueError, match="ambient"):
        arm.configured(packet)


def test_ambient_port_mismatch_is_not_overwritten(packet, monkeypatch):
    config = HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "operator",
            "port": 12443,
            "agent_id": "test-owner",
        }
    )
    monkeypatch.setattr(arm, "load_profile", lambda _, *, document: config)
    monkeypatch.setattr(
        arm,
        "load_profile_document",
        lambda: SimpleNamespace(
            data={"profiles": {"selected": {"host": "hmc.test", "user": "operator"}}}
        ),
    )
    monkeypatch.delenv("HMC_HOST", raising=False)
    with pytest.raises(ValueError, match="context"):
        arm.configured(packet)


def test_fixture_configuration_has_hard_caps_and_no_attachments():
    r = arm.resources()
    assert (r.min_memory, r.desired_memory, r.max_memory) == (512, 512, 1024)
    assert (r.min_vcpus, r.desired_vcpus, r.max_vcpus) == (1, 1, 1)
    assert (r.min_procs, r.desired_procs, r.max_procs) == (0.05, 0.05, 0.05)
    assert r.dedicated is False and r.uncapped is False
    command = arm.profile_command("bound-system", 0)
    assert "mem_mode=ded" in command and "sharing_mode=cap" in command
    assert "all_resources=1" not in command
    assert all(
        term not in command
        for term in ["io_slots", "virtual_eth_adapters", "virtual_scsi_adapters"]
    )


def test_wrapper_calls_narrow_main(monkeypatch):
    path = (
        Path(__file__).parents[2] / "scripts/live_system_profile_activation_source.py"
    )
    spec = importlib.util.spec_from_file_location("activation_source_wrapper", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.main is arm.main


def profile(name, uuid, parent, desired=512):
    return {
        "UUID": uuid,
        "Resource": {
            "ProfileName": name,
            "AssociatedPartition": {"href": f"/rest/api/uom/LogicalPartition/{parent}"},
            "AssignAllResources": "false",
            "AutoStart": "false",
            "ProfileMemory": {
                "ActiveMemorySharingEnabled": "false",
                "ActiveMemoryExpansionEnabled": "false",
                "MinimumMemory": "512",
                "DesiredMemory": str(desired),
                "MaximumMemory": "1024",
            },
            "ProcessorAttributes": {
                "HasDedicatedProcessors": "false",
                "SharingMode": "capped",
                "SharedProcessorConfiguration": {
                    "MinimumProcessingUnits": "0.05",
                    "DesiredProcessingUnits": "0.05",
                    "MaximumProcessingUnits": "0.05",
                    "MinimumVirtualProcessors": "1",
                    "DesiredVirtualProcessors": "1",
                    "MaximumVirtualProcessors": "1",
                },
            },
            "IOConfigurationInstance": {
                "MaximumVirtualIOSlots": "2",
                "ProfileVirtualIOAdapters": {},
            },
        },
    }


class Members(dict):
    """The fake HMC finds a partition by UUID in either letter case."""

    def __getitem__(self, uuid):
        return super().__getitem__(uuid.lower())

    def __delitem__(self, uuid):
        super().__delitem__(uuid.lower())


@pytest.fixture
def hardware(packet, monkeypatch):
    import copy
    import shlex
    from xml.etree import ElementTree as ET

    state = {
        "members": Members(
            {
                L: {
                    "UUID": L,
                    "Resource": {
                        "PartitionUUID": {"@attrs": {"kb": "ROO"}, "text": L},
                        "PartitionName": "preexisting",
                        "PartitionID": "1",
                        "PartitionType": "AIX/Linux",
                        "PartitionState": "not activated",
                        "Description": "unchanged",
                    },
                    "profiles": [profile("existing", P, L)],
                }
            }
        ),
        "sysprofiles": {},
        "jobs": {},
        "deleted_jobs": [],
        "commands": [],
        "next": 10,
    }
    h = AsyncMock()
    h.config = HMCConfig.from_mapping(
        {"host": "hmc.test", "user": "operator", "agent_id": "test-owner"}
    )
    system = json.loads(packet["binding_json"])["selected_inventory"]
    system["Resource"].update(
        State="operating",
        AssociatedIPLConfiguration={
            "PowerOffWhenLastLogicalPartitionIsShutdown": "false"
        },
        AssociatedSystemMemoryConfiguration={
            "CurrentAvailableSystemMemory": "4096",
            "CurrentLogicalMemoryBlockSize": "16",
        },
        AssociatedSystemProcessorConfiguration={
            "CurrentAvailableSystemProcessorUnits": "1",
            "MinimumProcessorUnitsPerVirtualProcessor": "0.05",
        },
    )
    h.get_uom.return_value = system

    async def partitions(_):
        return copy.deepcopy(list(state["members"].values()))

    async def profiles(_, uuid, __):
        return copy.deepcopy(state["members"][uuid]["profiles"])

    h.list_logical_partitions.side_effect = partitions
    h.list_child.side_effect = profiles

    def uid():
        state["next"] += 1
        return f"abcd{state['next']:04x}-0000-4000-8000-{state['next']:012x}"

    async def create(config, system, spec):
        name = spec.name
        assert spec.resources == arm.resources() and spec.max_virtual_slots == 2
        u = uid()
        p = profile(spec.profile_name, uid(), u)
        state["members"][u] = {
            "UUID": u,
            "Resource": {
                "PartitionUUID": u,
                "PartitionName": name,
                "PartitionID": str(state["next"]),
                "PartitionType": "AIX/Linux",
                "PartitionState": "not activated",
                "Description": "",
                "LastActivatedProfile": "",
                "Uptime": {
                    "@attrs": {"group": "Advanced", "ksv": "V1_15_0"},
                    "text": "0",
                },
                "PartitionMemoryConfiguration": {
                    "CurrentMemory": "512",
                    "RuntimeMemory": "0",
                },
            },
            "profiles": [p],
        }
        return ""

    async def stamp(config, system, name, **kwargs):
        e = next(
            e
            for e in state["members"].values()
            if e["Resource"]["PartitionName"] == name
        )
        desc = f"[hmcpctl owner:{kwargs['agent_id']} created:2026-10-19] [caller {kwargs['caller_token']}]"
        e["Resource"]["Description"] = desc
        return desc

    async def ssh(config, command, *, include_stderr=False):
        state["commands"].append(command)
        args = shlex.split(command)
        if args[:3] == ["lssyscfg", "-r", "sysprof"]:
            if args[args.index("-F") + 1] == "name:lpar_ids:profile_names":
                rows = ["name:lpar_ids:profile_names"]
                for name, members in sorted(state["sysprofiles"].items()):
                    ids = [
                        next(
                            e["Resource"]["PartitionID"]
                            for e in state["members"].values()
                            if e["Resource"]["PartitionName"] == n
                        )
                        for n, _ in members
                    ]
                    rows.append(
                        name
                        + ":"
                        + ",".join(ids)
                        + ":"
                        + ",".join(p for _, p in members)
                    )
                return (
                    "\n".join(rows) + "\n"
                    if state["sysprofiles"]
                    else "No results were found."
                )
            return (
                "name\n" + "".join(n + "\n" for n in sorted(state["sysprofiles"]))
                if state["sysprofiles"]
                else "No results were found."
            )
        if args[:3] == ["mksyscfg", "-r", "prof"]:
            v = dict(
                item.split("=", 1) for item in args[args.index("-i") + 1].split(",")
            )
            e = next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == v["lpar_name"]
            )
            e["profiles"].append(
                profile(v["name"], uid(), e["UUID"], int(v["desired_mem"]))
            )
            return ""
        if args[0] == "chsysstate":
            assert args == [
                "chsysstate",
                "-m",
                arm._cli_name(arm.binding(packet)),
                "-r",
                "sysprof",
                "-n",
                arm.SYSTEM_PROFILES[0],
                "--test",
            ]
            return "System Profile Validation warnings:\n"
        if args[:3] == ["rmsyscfg", "-r", "sysprof"]:
            del state["sysprofiles"][args[-1]]
            return ""
        assert args[:3] == ["lssyscfg", "-r", "lpar"]
        identifier = args[args.index("--filter") + 1].split("=", 1)[1]
        e = next(
            e
            for e in state["members"].values()
            if e["Resource"]["PartitionID"] == identifier
        )
        return f"name:lpar_id:curr_profile\n{e['Resource']['PartitionName']}:{identifier}:{e['Resource'].get('LastActivatedProfile', '')}\n"

    async def submit(path, xml):
        root = ET.fromstring(xml)

        def local(tag):
            return tag.rsplit("}", 1)[-1]

        op = next(e.text for e in root.iter() if local(e.tag) == "OperationName")
        params = {}
        for e in root.iter():
            if local(e.tag) == "JobParameter":
                vals = {local(c.tag): c.text for c in e}
                params[vals["ParameterName"]] = vals["ParameterValue"]
        identity = f"own-{len(state['jobs'])}"
        state["jobs"][identity] = {
            "operation": op,
            "parameters": params,
            "target": path.split("/")[-3],
        }
        return {"Resource": {"JobID": identity}}

    def apply(e, name):
        p = next(p for p in e["profiles"] if p["Resource"]["ProfileName"] == name)
        e["Resource"]["PartitionProcessorConfiguration"] = {
            "CurrentHasDedicatedProcessors": "false",
            "CurrentSharingMode": "capped",
            "CurrentSharedProcessorConfiguration": {
                "AllocatedVirtualProcessors": "1",
                "CurrentProcessingUnits": "0.05",
            },
        }
        e["Resource"].update(
            PartitionState="running",
            Uptime={"@attrs": {"group": "Advanced", "ksv": "V1_15_0"}, "text": "60"},
            LastActivatedProfile=name,
            AssociatedPartitionProfile={
                "href": f"/rest/api/uom/LogicalPartition/{e['UUID']}/LogicalPartitionProfile/{p['UUID']}"
            },
            PartitionMemoryConfiguration={
                "CurrentMemory": p["Resource"]["ProfileMemory"]["DesiredMemory"],
                "RuntimeMemory": p["Resource"]["ProfileMemory"]["DesiredMemory"],
                "SharedMemoryEnabled": "false",
            },
        )

    async def wait(identity, **kwargs):
        job = state["jobs"][identity]
        op, p = job["operation"], job["parameters"]
        result = ""
        status = "COMPLETED_OK"
        code = "0"
        if op == "CreateSystemProfile":
            state["sysprofiles"][p["systemProfileName"]] = list(
                zip(
                    p["logicalPartitionNames"].split(","),
                    p["logicalPartitionProfileNames"].split(","),
                    strict=True,
                )
            )
        elif op == "ActivateSystemProfile" and p.get("operation") == "on":
            for name, prof in state["sysprofiles"][p["systemProfile"]]:
                e = next(
                    e
                    for e in state["members"].values()
                    if e["Resource"]["PartitionName"] == name
                )
                # Constructed native failure model only; actual already-powered behavior is UNKNOWN.
                if e["Resource"]["PartitionState"] in {"running", "open firmware"}:
                    status, code = "FAILED_BEFORE_COMPLETION", "1"
                    if p["continue"] == "false":
                        break
                else:
                    apply(e, prof)
        elif op == "PowerOff":
            state["members"][job["target"]]["Resource"]["PartitionState"] = (
                "not activated"
            )
            state["members"][job["target"]]["Resource"]["PartitionMemoryConfiguration"][
                "RuntimeMemory"
            ] = "0"
            state["members"][job["target"]]["Resource"]["Uptime"]["text"] = "0"
        return {
            "Resource": {
                "JobID": identity,
                "Status": status,
                "Results": {
                    "JobParameter": [
                        {"ParameterName": "returnCode", "ParameterValue": code},
                        {"ParameterName": "result", "ParameterValue": result},
                    ]
                },
            }
        }

    async def delete_job(identity, **kwargs):
        state["deleted_jobs"].append(identity)

    async def delete_lpar(uuid):
        del state["members"][uuid]

    h.submit_job.side_effect = submit
    h.wait_for_job_entry.side_effect = wait
    h.delete_job.side_effect = delete_job
    h.delete_logical_partition.side_effect = delete_lpar
    monkeypatch.setattr(arm, "create_lpar_via_cli", AsyncMock(side_effect=create))
    monkeypatch.setattr(arm, "stamp_lpar_ownership", AsyncMock(side_effect=stamp))
    monkeypatch.setattr(arm, "run_hmc_command", AsyncMock(side_effect=ssh))
    monkeypatch.setattr(arm.source, "run_hmc_command", AsyncMock(side_effect=ssh))
    return h, state


@pytest.mark.asyncio
@pytest.mark.parametrize("negative", [False, True])
async def test_complete_fixture_calibration_and_independent_recovery(
    packet, hardware, tmp_path, negative
):
    h, state = hardware
    packet["negative_cases"] = negative
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    directory = tmp_path / "capture"
    directory.mkdir()
    doc = await arm.capture(h, packet, directory)
    assert doc["calibration"]["consistent"] is True
    assert doc["calibration"]["application_semantics"].startswith("UNPROVEN")
    assert len(state["members"]) == 1 and not state["sysprofiles"]
    assert doc["run"]["partial"] is False
    assert len(doc["jobs"]) <= 8
    assert len(doc["inventory_reads"]) == (4 if negative else 2)
    assert all(j["operation"] != "GetSystemProfiles" for j in doc["jobs"])
    await arm.recover(h, packet, doc)
    if negative:
        assert [c["continue"] for c in doc["negative_cases"]] == [False, True]
        assert all(
            c["partial_activation"].startswith("UNPROVEN")
            for c in doc["negative_cases"]
        )
        failed = [
            j
            for j in doc["jobs"]
            if j["terminal"]["Resource"]["Status"] == "FAILED_BEFORE_COMPLETION"
        ]
        assert len(failed) == 2 and all(
            j["id"] not in state["deleted_jobs"] for j in failed
        )


@pytest.mark.asyncio
async def test_unconfirmed_stamp_stops_without_more_effects(
    packet, hardware, tmp_path, monkeypatch
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    monkeypatch.setattr(arm, "stamp_lpar_ownership", AsyncMock(return_value=None))
    with pytest.raises(PermissionError, match="unconfirmed"):
        await capture_in(h, packet, tmp_path)
    assert arm.create_lpar_via_cli.await_count == 1
    h.submit_job.assert_not_awaited()
    h.delete_logical_partition.assert_not_awaited()
    assert not any(c.startswith("mksyscfg -r prof") for c in state["commands"])


@pytest.mark.asyncio
async def test_collision_and_unreadable_inventory_never_create(
    packet, hardware, tmp_path
):
    h, state = hardware
    state["sysprofiles"][arm.SYSTEM_PROFILES[0]] = []
    with pytest.raises(ValueError, match="collision"):
        await arm.preflight(h, packet)
    arm.create_lpar_via_cli.assert_not_awaited()
    state["sysprofiles"].clear()
    h.list_logical_partitions.side_effect = OSError("unreadable")
    with pytest.raises(OSError):
        await arm.preflight(h, packet)
    arm.create_lpar_via_cli.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper",
    [
        "missing-job",
        "missing-effect",
        "wrong-cleanup-target",
        "forged-partial",
        "baseline",
        "terminal-id",
    ],
)
async def test_corrupted_journal_cannot_claim_clean(packet, hardware, tmp_path, tamper):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    if tamper == "missing-job":
        doc["jobs"].pop(0)
    elif tamper == "missing-effect":
        doc["effects"].pop(-1)
    elif tamper == "wrong-cleanup-target":
        doc["effects"][-1]["target"] = L
    elif tamper == "forged-partial":
        doc["run"]["partial"] = True
    elif tamper == "baseline":
        doc["before"]["partitions"] = []
    else:
        doc["jobs"][0]["terminal"]["Resource"]["JobID"] = "foreign"
    previous = h.get_uom.await_count
    with pytest.raises(ValueError):
        await arm.recover(h, packet, doc)
    assert (
        h.get_uom.await_count > previous
    )  # Independent inventory happens even on partial journals.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["code0-failure", "wrong-id", "wrong-self", "duplicate-handle", "timeout"]
)
async def test_job_ambiguity_never_cleans_unrelated_job(
    packet, hardware, tmp_path, bad
):
    h, _state = hardware
    doc = {
        "jobs": [],
        "effects": [],
        "pending": {"stage": "CreateSystemProfile", "target": S},
    }
    submission = {"Resource": {"JobID": "source-own"}}
    terminal = {
        "Resource": {
            "JobID": "source-own",
            "Status": "COMPLETED_OK",
            "Results": {
                "JobParameter": {"ParameterName": "returnCode", "ParameterValue": "0"}
            },
        }
    }
    if bad == "code0-failure":
        terminal["Resource"]["Status"] = "FAILED_TO_START"
    elif bad == "wrong-id":
        terminal["Resource"]["JobID"] = "foreign"
    elif bad == "wrong-self":
        submission["link"] = "/rest/api/uom/jobs/foreign"
    elif bad == "duplicate-handle":
        doc["jobs"] = [{"id": "source-own", "href": "/rest/api/uom/jobs/source-own"}]
    else:
        h.wait_for_job_entry.side_effect = TimeoutError("bounded")
    if bad != "timeout":
        h.wait_for_job_entry.side_effect = None
        h.wait_for_job_entry.return_value = terminal
    with pytest.raises((ValueError, TimeoutError)):
        await arm._finish_job(
            h, packet, doc, tmp_path, "CreateSystemProfile", submission
        )
    h.delete_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        "CANCELED_BEFORE_START",
        "CANCELED_WHILE_RUNNING",
        "COMPLETED_WITH_WARNINGS",
        "FAILED_BEFORE_COMPLETION_RETRY",
    ],
)
async def test_uncertain_negative_terminal_stops_later_effects(
    packet, hardware, tmp_path, status
):
    h, _state = hardware
    h.wait_for_job_entry.side_effect = None
    h.wait_for_job_entry.return_value = {"Resource": {"JobID": "own", "Status": status}}
    doc = {"jobs": [], "effects": [], "pending": {"stage": "negative-false"}}
    with pytest.raises(ValueError, match="uncertain"):
        await arm._finish_job(
            h,
            packet,
            doc,
            tmp_path,
            "ActivateSystemProfile",
            {"Resource": {"JobID": "own"}},
            negative=True,
        )
    h.delete_job.assert_not_awaited()
    assert doc["pending"] == {"stage": "negative-false"}


@pytest.mark.asyncio
async def test_unchanged_mixed_and_stale_profile_never_application_proof(
    packet, hardware, tmp_path
):
    from copy import deepcopy

    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    unchanged = deepcopy(document["calibration"]["after"])
    unchanged[1]["partition"]["Resource"]["PartitionState"] = "not activated"
    assert arm.calibrated(unchanged, deepcopy(unchanged)) is False


@pytest.mark.asyncio
async def test_capacity_and_existing_drift_stop_before_fixture_creation(
    packet, hardware, tmp_path
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    state["members"][L]["Resource"]["Description"] = "changed"
    with pytest.raises(ValueError, match="baseline"):
        await capture_in(h, packet, tmp_path)
    arm.create_lpar_via_cli.assert_not_awaited()
    packet["baseline_sha256"] = None
    h.get_uom.return_value["Resource"]["AssociatedSystemMemoryConfiguration"][
        "CurrentAvailableSystemMemory"
    ] = "1024"
    with pytest.raises(ValueError, match="capacity"):
        await arm.preflight(h, packet)


@pytest.mark.asyncio
async def test_initial_creation_ambiguity_keeps_intent_and_never_retries(
    packet, hardware, tmp_path, monkeypatch
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    monkeypatch.setattr(
        arm,
        "create_lpar_via_cli",
        AsyncMock(side_effect=TimeoutError("unknown create")),
    )
    with pytest.raises(TimeoutError):
        await capture_in(h, packet, tmp_path)
    arm.create_lpar_via_cli.assert_awaited_once()
    arm.stamp_lpar_ownership.assert_not_awaited()
    doc = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert doc["pending"]["stage"] == "create-fixture" and doc["run"]["partial"] is True
    h.delete_logical_partition.assert_not_awaited()


async def capture_in(hmc, packet, tmp_path):
    directory = tmp_path / "capture"
    directory.mkdir()
    return await arm.capture(hmc, packet, directory)


@pytest.mark.parametrize(
    "breach",
    ["parent", "runtime-memory", "runtime-cpu", "runtime-vcpu", "shared-memory", "io"],
)
def test_owned_resource_limits_and_containment_are_mandatory(packet, breach):
    from copy import deepcopy

    uuid = "00000004-0000-4000-8000-000000000004"
    desc = "[hmcpctl owner:test-owner created:2026-10-19] [caller q1725-d647765d]"
    e = {
        "UUID": uuid,
        "Resource": {
            "PartitionName": arm.NAMES[0],
            "PartitionID": "2",
            "PartitionType": "AIX/Linux",
            "Description": desc,
            "PartitionState": "running",
            "PartitionMemoryConfiguration": {
                "CurrentMemory": "512",
                "RuntimeMemory": "512",
                "SharedMemoryEnabled": "false",
            },
            "PartitionProcessorConfiguration": {
                "CurrentHasDedicatedProcessors": "false",
                "CurrentSharingMode": "capped",
                "CurrentSharedProcessorConfiguration": {
                    "AllocatedVirtualProcessors": "1",
                    "CurrentProcessingUnits": "0.05",
                },
            },
        },
        "profiles": [profile(arm.BASE[0], P, uuid)],
    }
    if breach == "parent":
        e["profiles"][0]["Resource"]["AssociatedPartition"]["href"] = (
            f"/rest/api/uom/LogicalPartition/{L}"
        )
    elif breach == "runtime-memory":
        e["Resource"]["PartitionMemoryConfiguration"]["CurrentMemory"] = "2048"
    elif breach == "runtime-cpu":
        e["Resource"]["PartitionProcessorConfiguration"][
            "CurrentSharedProcessorConfiguration"
        ]["CurrentProcessingUnits"] = "1"
    elif breach == "runtime-vcpu":
        e["Resource"]["PartitionProcessorConfiguration"][
            "CurrentSharedProcessorConfiguration"
        ]["AllocatedVirtualProcessors"] = "2"
    elif breach == "shared-memory":
        e["Resource"]["PartitionMemoryConfiguration"]["SharedMemoryEnabled"] = "true"
    else:
        e["profiles"][0]["Resource"]["IOConfigurationInstance"][
            "ProfileVirtualIOAdapters"
        ] = {"ClientNetworkAdapter": {"VirtualSlotNumber": "2"}}
    record = {
        "uuid": uuid,
        "name": arm.NAMES[0],
        "partition_id": "2",
        "description": desc,
        "profiles": deepcopy(e["profiles"]),
    }
    h = SimpleNamespace(
        config=HMCConfig.from_mapping({"host": "hmc.test", "agent_id": "test-owner"})
    )
    with pytest.raises(ValueError):
        arm._owned(h, packet, e, record)


def test_canonical_preflight_and_recovery_routes(monkeypatch, tmp_path):
    import live_test_preflight
    import live_test_recovery

    calls = []
    monkeypatch.setattr(arm, "main", lambda argv: calls.append(argv) or 17)
    assert (
        live_test_preflight.main(
            [
                "--group",
                arm.GROUP,
                "--packet",
                "packet",
                "--packet-sha256",
                "digest",
                "--output",
                "preflight",
            ]
        )
        == 17
    )
    assert calls[-1] == [
        "preflight",
        "--packet",
        "packet",
        "--packet-sha256",
        "digest",
        "--output",
        "preflight",
    ]
    assert (
        live_test_recovery.main(
            [
                "--activation-source-packet",
                "packet",
                "--packet-sha256",
                "digest",
                "--results",
                "journal",
                "--output",
                "recovery",
            ]
        )
        == 17
    )
    assert calls[-1] == [
        "recover",
        "--packet",
        "packet",
        "--packet-sha256",
        "digest",
        "--results",
        "journal",
        "--output",
        "recovery",
    ]
    with pytest.raises(SystemExit):
        live_test_preflight.main(["--group", arm.GROUP, "--skip-hardware"])
    with pytest.raises(SystemExit):
        live_test_recovery.main(
            ["--source-packet", "old", "--activation-source-packet", "new"]
        )
    from live_test import runner

    assert (
        arm.GROUP not in runner.SUBTASK_GROUPS
    )  # Never admitted by all/default/round2.


def test_cli_rejects_context_before_auth_and_sanitizes_error(
    packet, tmp_path, monkeypatch, capsys
):
    packet_path = tmp_path / "packet.json"
    packet_path.write_text(json.dumps(packet))
    packet_path.chmod(0o600)
    digest = hashlib.sha256(packet_path.read_bytes()).hexdigest()
    monkeypatch.setattr(
        arm.source, "_revision", lambda: (packet["tested_commit"], True)
    )
    monkeypatch.setattr(
        arm.subprocess, "check_output", lambda *a, **k: packet["tested_tree"]
    )
    monkeypatch.delenv("HMC_HOST", raising=False)
    monkeypatch.setattr(
        arm,
        "load_profile",
        lambda _, *, document: HMCConfig.from_mapping(
            {
                "host": "private-canary.test",
                "user": "operator",
                "agent_id": "test-owner",
            }
        ),
    )
    monkeypatch.setattr(
        arm,
        "load_profile_document",
        lambda: SimpleNamespace(
            data={"profiles": {"selected": {"host": "hmc.test", "user": "operator"}}}
        ),
    )
    constructor = AsyncMock()
    monkeypatch.setattr(arm, "HMCClient", constructor)
    output = tmp_path / "output"
    assert (
        arm.main(
            [
                "preflight",
                "--packet",
                str(packet_path),
                "--packet-sha256",
                digest,
                "--output",
                str(output),
            ]
        )
        == 2
    )
    constructor.assert_not_called()
    text = capsys.readouterr()
    assert "private-canary" not in text.err + text.out and "Traceback" not in text.err
    assert "CALIBRATION STOPPED" in text.err
    assert output.stat().st_mode & 0o777 == 0o700
    assert (output / "results.json").stat().st_mode & 0o777 == 0o600


def test_public_evidence_filters_private_calibration_fields():
    import live_test_evidence

    document = {
        "run": {
            "tested_commit": "a" * 40,
            "tree_clean": True,
            "group": arm.GROUP,
            "partial": True,
        },
        "results": [
            {
                "subtask": "source-calibration",
                "tool": "live_system_profile_activation_source",
                "status": "FAIL",
                "data": "private-host.test",
                "note": "private-uuid",
            }
        ],
        "calibration": {"before": "private-before"},
        "before": "private-baseline",
        "fixtures": "private-members",
        "jobs": "private-terminal",
    }
    rendered = live_test_evidence.render(document)
    assert "private-" not in rendered
    assert "PARTIAL" in rendered and "FAIL 1" in rendered


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [443, 12443])
async def test_real_logon_failure_never_falls_back_to_another_port(
    packet, monkeypatch, tmp_path, port
):
    import os

    import httpx
    import respx

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCTransportError

    for key in list(os.environ):
        if key.upper().startswith("HMC_"):
            monkeypatch.delenv(key)
    raw_binding = json.loads(packet["binding_json"])
    raw_binding["port"] = port
    packet["binding_json"] = json.dumps(raw_binding)
    monkeypatch.setattr(
        arm,
        "BINDING_SHA256",
        hashlib.sha256(packet["binding_json"].encode()).hexdigest(),
    )
    configuration = tmp_path / "config.toml"
    configuration.write_text(
        '[profiles.selected]\nhost="hmc.test"\nuser="operator"\npassword="p"\nagent_id="test-owner"\nverify_ssl=true\n'
        + (f"port={port}\n" if port != 443 else "")
    )
    configuration.chmod(0o600)
    monkeypatch.setattr("hmcpctl.config.config_dir", lambda: tmp_path.resolve())
    config = arm.configured(packet)
    selected_url = (
        "https://hmc.test/rest/api/web/Logon"
        if port == 443
        else "https://hmc.test:12443/rest/api/web/Logon"
    )
    other_url = (
        "https://hmc.test:12443/rest/api/web/Logon"
        if port == 443
        else "https://hmc.test/rest/api/web/Logon"
    )
    with respx.mock(assert_all_called=False) as router:
        selected = router.put(selected_url).mock(
            side_effect=httpx.ConnectError("transport failed")
        )
        other = router.put(other_url).mock(
            side_effect=httpx.ConnectError("forbidden alternate port")
        )
        with pytest.raises(HMCTransportError):
            async with HMCClient(config):
                pytest.fail("no session should open")
    assert selected.call_count == 1 and other.call_count == 0


@pytest.mark.asyncio
async def test_unapproved_job_stage_has_no_effect(packet, hardware, tmp_path):
    h, _state = hardware
    with pytest.raises(ValueError, match="fixed calibration"):
        await arm._job(h, packet, {}, tmp_path, "arbitrary-operation")
    h.get_uom.assert_not_awaited()
    h.submit_job.assert_not_awaited()


@pytest.mark.parametrize("policy", ["false", "true", None])
def test_recovery_observes_even_when_journal_is_unreadable(
    packet, hardware, tmp_path, monkeypatch, policy
):
    h, _state = hardware
    h.__aenter__.return_value = h
    ipl = h.get_uom.return_value["Resource"]["AssociatedIPLConfiguration"]
    if policy is None:
        ipl.clear()
    else:
        ipl["PowerOffWhenLastLogicalPartitionIsShutdown"] = policy
    monkeypatch.setattr(arm, "HMCClient", lambda _: h)
    monkeypatch.setattr(arm, "load_profile", lambda _, *, document: h.config)
    monkeypatch.setattr(
        arm,
        "load_profile_document",
        lambda: SimpleNamespace(
            data={"profiles": {"selected": {"host": "hmc.test", "user": "operator"}}}
        ),
    )
    monkeypatch.delenv("HMC_HOST", raising=False)
    monkeypatch.setattr(
        arm.source, "_revision", lambda: (packet["tested_commit"], True)
    )
    monkeypatch.setattr(
        arm.subprocess, "check_output", lambda *a, **k: packet["tested_tree"]
    )
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(packet))
    path.chmod(0o600)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    output = tmp_path / "recovery"
    assert (
        arm.main(
            [
                "recover",
                "--packet",
                str(path),
                "--packet-sha256",
                digest,
                "--results",
                str(tmp_path / "missing.json"),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    assert h.get_uom.await_count == 1
    result = json.loads((output / "results.json").read_text())
    assert result["read_only"] is True
    assert result["observed"]["system_auto_off"] == policy
    assert result["system_policy_safe"] is (policy == "false")
    assert h.list_child.await_count == 1
    h.submit_job.assert_not_awaited()
    h.delete_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing", ["CurrentMemory", "RuntimeMemory", "contradictory-profile"]
)
async def test_incomplete_calibration_stops_before_any_later_effect(
    packet, hardware, tmp_path, missing
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original_wait = h.wait_for_job_entry.side_effect

    async def wait(identity, **kwargs):
        result = await original_wait(identity, **kwargs)
        job = state["jobs"][identity]
        if (
            job["operation"] == "ActivateSystemProfile"
            and job["parameters"].get("operation") == "on"
        ):
            for entry in state["members"].values():
                if entry["Resource"]["PartitionName"] in arm.NAMES:
                    if missing == "contradictory-profile":
                        entry["Resource"]["LastActivatedProfile"] = "contradiction"
                    else:
                        entry["Resource"]["PartitionMemoryConfiguration"].pop(missing)
        return result

    h.wait_for_job_entry.side_effect = wait
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    assert len(state["members"]) == 3 and len(state["sysprofiles"]) == 1
    assert not any(j["operation"] == "PowerOff" for j in state["jobs"].values())
    h.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper", ["create-failed", "activate-failed", "stop-failed", "deleted-negative"]
)
async def test_required_job_failure_or_deleted_negative_never_clean(
    packet, hardware, tmp_path, tamper
):
    h, _state = hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    if tamper == "deleted-negative":
        record = next(
            j
            for j in doc["jobs"]
            if j["terminal"]["Resource"]["Status"] == "FAILED_BEFORE_COMPLETION"
        )
        record["own_job_deleted"] = True
    else:
        if tamper == "create-failed":
            record = doc["jobs"][0]
        elif tamper == "stop-failed":
            record = next(j for j in doc["jobs"] if j["operation"] == "PowerOff")
        else:
            record = next(
                j for j in doc["jobs"] if j["operation"] == "ActivateSystemProfile"
            )
        record["terminal"]["Resource"]["Status"] = "FAILED_TO_START"
    with pytest.raises(ValueError):
        await arm.recover(h, packet, doc)


def test_inactive_fixture_can_omit_runtime_memory_before_activation():
    arm._runtime_limits(
        {"PartitionState": "not activated", "PartitionMemoryConfiguration": {}}
    )


@pytest.mark.asyncio
async def test_false_calibration_cannot_forge_completed_clean(
    packet, hardware, tmp_path
):
    h, _state = hardware
    packet["negative_cases"] = False
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    doc["calibration"]["after"][0]["partition"]["Resource"]["LastActivatedProfile"] = (
        "contradiction"
    )
    doc["calibration"]["consistent"] = False
    doc["results"] = arm._result_rows(doc)
    with pytest.raises(ValueError):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["true", None, "invalid", False])
async def test_unsafe_or_missing_system_auto_off_refuses_preflight(
    packet, hardware, value
):
    h, _state = hardware
    policy = h.get_uom.return_value["Resource"]["AssociatedIPLConfiguration"]
    if value is None:
        policy.clear()
    else:
        policy["PowerOffWhenLastLogicalPartitionIsShutdown"] = value
    with pytest.raises(ValueError, match="policy"):
        await arm.preflight(h, packet)
    arm.create_lpar_via_cli.assert_not_awaited()
    h.submit_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before-first-effect", "after-create"])
async def test_system_policy_drift_after_preflight_stops_later_effects(
    packet, hardware, tmp_path, stage
):
    import copy

    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    system = h.get_uom.return_value
    if stage == "before-first-effect":
        count = 0

        async def get(*args):
            nonlocal count
            count += 1
            result = copy.deepcopy(system)
            if count >= 3:
                result["Resource"]["AssociatedIPLConfiguration"][
                    "PowerOffWhenLastLogicalPartitionIsShutdown"
                ] = "true"
            return result

        h.get_uom.side_effect = get
    else:
        original = arm.create_lpar_via_cli.side_effect

        async def create(*args, **kwargs):
            result = await original(*args, **kwargs)
            system["Resource"]["AssociatedIPLConfiguration"][
                "PowerOffWhenLastLogicalPartitionIsShutdown"
            ] = "true"
            return result

        arm.create_lpar_via_cli.side_effect = create
    with pytest.raises(ValueError, match="policy"):
        await capture_in(h, packet, tmp_path)
    assert arm.create_lpar_via_cli.await_count == (
        0 if stage == "before-first-effect" else 1
    )
    arm.stamp_lpar_ownership.assert_not_awaited()
    h.submit_job.assert_not_awaited()
    h.delete_logical_partition.assert_not_awaited()
    assert len(state["members"]) == (1 if stage == "before-first-effect" else 2)


@pytest.mark.asyncio
async def test_unsafe_policy_recovery_still_reads_complete_actual_inventory(
    packet, hardware, tmp_path
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    previous = h.list_child.await_count
    h.get_uom.return_value["Resource"]["AssociatedIPLConfiguration"][
        "PowerOffWhenLastLogicalPartitionIsShutdown"
    ] = "true"
    with pytest.raises(ValueError, match="policy"):
        await arm.recover(h, packet, doc)
    assert h.list_child.await_count > previous


def test_system_policy_is_part_of_exact_preflight_baseline():
    before = {"partitions": [], "namespace": [], "system_auto_off": "false"}
    assert arm._baseline_digest(before) != arm._baseline_digest(
        {**before, "system_auto_off": "true"}
    )


@pytest.mark.asyncio
async def test_native_nested_partition_parent_survives_fixture_creation(
    packet, hardware, tmp_path, monkeypatch
):
    """Native contained profiles can identify their parent through the bound system."""
    h, _state = hardware
    original = profile

    def nested_profile(name, uuid, parent, desired=512):
        value = original(name, uuid, parent, desired)
        value["Resource"]["AssociatedPartition"]["href"] = (
            f"https://hmc.test:443/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{parent}"
        )
        return value

    monkeypatch.setattr(sys.modules[__name__], "profile", nested_profile)
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    assert document["phase"] == "known-fixtures-removed"


@pytest.mark.parametrize(
    "path",
    [
        f"/rest/api/uom/LogicalPartition/{L}",
        f"/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}",
    ],
)
def test_closed_partition_parent_paths(packet, path):
    value = profile("base", P, L)
    value["Resource"]["AssociatedPartition"]["href"] = path
    arm._profile_parent(value, L, arm.binding(packet))


@pytest.mark.parametrize(
    "href",
    [
        f"/rest/api/uom/ManagedSystem/{P}/LogicalPartition/{L}",
        f"/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{P}",
        f"https://foreign.test/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}",
        f"https://hmc.test:12443/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}",
        f"http://hmc.test/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}",
        f"https://user@hmc.test/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}",
        f"/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}?extra=1",
        f"/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}#extra",
        f"/rest/api/uom/ManagedSystem/{S}/LogicalPartition/{L}/extra",
    ],
)
def test_partition_parent_rejects_other_target_or_endpoint(packet, href):
    value = profile("base", P, L)
    value["Resource"]["AssociatedPartition"]["href"] = href
    with pytest.raises(ValueError, match="parent UUID/context"):
        arm._profile_parent(value, L, arm.binding(packet))


@pytest.mark.asyncio
async def test_cli_source_inventory_removes_get_jobs_and_binds_read_proofs(
    packet, hardware, tmp_path
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    assert all(j["operation"] != "GetSystemProfiles" for j in document["jobs"])
    assert len(document["jobs"]) <= 9
    assert len(document["inventory_reads"]) == 2
    assert all(
        "name:lpar_ids:profile_names --header" in c
        for c in state["commands"]
        if "-F name:lpar_ids" in c
    )
    await arm.recover(h, packet, document)
    document["inventory_reads"].reverse()
    with pytest.raises(ValueError, match="read proofs"):
        await arm.recover(h, packet, document)


@pytest.mark.parametrize(
    "raw",
    [
        "name:lpar_ids:profile_names\nwrong:2,3:a,b\n",
        "name:lpar_ids:profile_names\n",
        "name:lpar_ids:profile_names\na:2,3:a,b\na:2,3:a,b\n",
        'name:lpar_ids:profile_names\n"unterminated\n',
        "name:lpar_ids:profile_names\na:2:a,b:extra\n",
        "diagnostic\n",
    ],
)
def test_cli_inventory_rejects_malformed_or_unbound_whole_rows(raw):
    document = {"fixtures": [], "before": {"namespace": []}}
    with pytest.raises((ValueError, IndexError)):
        rows = arm._inventory_rows(raw)
        arm._check_inventory(
            rows,
            {"namespace": [arm.SYSTEM_PROFILES[0]], "partitions": []},
            document,
            [arm.SYSTEM_PROFILES[0]],
        )


def test_cli_inventory_empty_and_bounds():
    assert arm._inventory_rows("No results were found.") == []
    arm._check_inventory([], {"namespace": [], "partitions": []}, {}, [])
    with pytest.raises(ValueError, match="unbounded"):
        arm._inventory_rows("x" * (arm.source.LIMIT + 1))


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["ids", "profile", "cardinality", "extra", "drift"])
async def test_cli_inventory_failure_stops_all_later_effects(
    packet, hardware, tmp_path, monkeypatch, fault
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = arm.run_hmc_command

    async def transport(config, command, **kwargs):
        result = await original(config, command, **kwargs)
        if "-F name:lpar_ids:profile_names" in command:
            if fault == "drift":
                state["members"][L]["Resource"]["Description"] = "changed"
            else:
                lines = result.splitlines()
                name, ids, profiles = lines[1].split(":")
                if fault == "ids":
                    ids = "99,100"
                if fault == "profile":
                    profiles = "foreign,other"
                if fault == "cardinality":
                    ids = ids.split(",")[0]
                if fault == "extra":
                    lines.append("foreign:99:unknown")
                lines[1] = f"{name}:{ids}:{profiles}"
                result = "\n".join(lines) + "\n"
        return result

    monkeypatch.setattr(arm, "run_hmc_command", transport)
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    assert len(state["members"]) == 3 and len(state["sysprofiles"]) == 1
    assert all(j["operation"] == "CreateSystemProfile" for j in state["jobs"].values())
    h.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["missing", "raw", "original", "owner", "policy", "profile"]
)
async def test_recovery_refuses_inconsistent_cli_read_proof(
    packet, hardware, tmp_path, fault
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    proof = document["inventory_reads"][0]
    if fault == "missing":
        document["inventory_reads"].pop()
    elif fault == "raw":
        proof["raw"] = "No results were found."
    elif fault == "policy":
        proof["observed"]["system_auto_off"] = "true"
    elif fault == "original":
        next(e for e in proof["observed"]["partitions"] if e["UUID"] == L)["Resource"][
            "Description"
        ] = "changed"
    else:
        entry = next(
            e
            for e in proof["observed"]["partitions"]
            if e["UUID"] == document["fixtures"][0]["uuid"]
        )
        if fault == "owner":
            entry["Resource"]["Description"] = "foreign"
        else:
            entry["profiles"][0]["UUID"] = P
    with pytest.raises((ValueError, PermissionError)):
        await arm.recover(h, packet, document)


@pytest.mark.asyncio
async def test_fifth_inventory_read_refuses_before_transport(
    packet, hardware, tmp_path
):
    h, state = hardware
    before = len(state["commands"])
    with pytest.raises(ValueError, match="read budget"):
        await arm._inventory(h, packet, {"inventory_reads": [{}, {}, {}, {}]}, tmp_path)
    assert len(state["commands"]) == before


@pytest.mark.asyncio
async def test_recovery_rejects_forged_duplicate_current_partition_ids(
    packet, hardware, tmp_path
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    first, second = document["fixtures"]
    second["partition_id"] = first["partition_id"]
    for proof in document["inventory_reads"]:
        entry = next(
            e for e in proof["observed"]["partitions"] if e["UUID"] == second["uuid"]
        )
        entry["Resource"]["PartitionID"] = first["partition_id"]
        lines = proof["raw"].splitlines()
        name, _ids, profiles = lines[1].split(":")
        lines[1] = f"{name}:{first['partition_id']},{first['partition_id']}:{profiles}"
        proof["raw"] = "\n".join(lines) + "\n"
    with pytest.raises(ValueError, match="unique current PartitionID"):
        await arm.recover(h, packet, document)


@pytest.mark.asyncio
async def test_inventory_success_stderr_stops_before_proof_or_later_effects(
    packet, hardware, tmp_path, monkeypatch
):
    from unittest.mock import MagicMock

    from hmcpctl.ssh import transport as native_transport

    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = arm.run_hmc_command
    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    connection.__aexit__.return_value = False
    monkeypatch.setattr(
        native_transport.asyncssh, "connect", MagicMock(return_value=connection)
    )

    async def dispatch(config, command, **kwargs):
        stdout = await original(config, command)
        if "-F name:lpar_ids:profile_names" not in command:
            return stdout
        connection.run.return_value = SimpleNamespace(
            exit_status=0, stdout=stdout, stderr="inventory may be incomplete\n"
        )
        return await native_transport.run_hmc_command(
            config.model_copy(update={"password": "p"}), command, **kwargs
        )

    monkeypatch.setattr(arm, "run_hmc_command", dispatch)
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    doc = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert doc["inventory_reads"] == []
    assert all(j["operation"] == "CreateSystemProfile" for j in doc["jobs"])
    assert len(state["members"]) == 3 and len(state["sysprofiles"]) == 1
    h.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("negative", [False, True])
async def test_unknown_power_read_proof_never_recovers_clean(
    packet, hardware, tmp_path, negative
):
    h, _state = hardware
    packet["negative_cases"] = negative
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    fixture = doc["fixtures"][0]["uuid"]
    entry = next(
        e
        for e in doc["inventory_reads"][0]["observed"]["partitions"]
        if e["UUID"] == fixture
    )
    entry["Resource"]["PartitionState"] = "Starting"
    with pytest.raises(ValueError, match="known fixture power"):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
async def test_unknown_power_predelete_observation_stops_every_later_mutation(
    packet, hardware, tmp_path, monkeypatch
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = arm.run_hmc_command
    admission = []
    reads = 0

    def mutation_log():
        return (
            tuple(
                c for c in state["commands"] if c.startswith(("mksyscfg", "rmsyscfg"))
            ),
            arm.create_lpar_via_cli.await_count,
            arm.stamp_lpar_ownership.await_count,
            h.submit_job.await_count,
            h.delete_job.await_count,
            h.delete_logical_partition.await_count,
        )

    async def transport(config, command, **kwargs):
        nonlocal reads
        result = await original(config, command, **kwargs)
        if "-F name:lpar_ids:profile_names" in command:
            reads += 1
            if reads == 2:
                entry = next(
                    e
                    for e in state["members"].values()
                    if e["Resource"]["PartitionName"] == arm.NAMES[0]
                )
                entry["Resource"]["PartitionState"] = "Starting"
                admission.append(mutation_log())
        return result

    monkeypatch.setattr(arm, "run_hmc_command", transport)
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    assert admission and bool(mutation_log() == admission[0]), (
        "mutation after unknown observation"
    )
    doc = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert len(doc["inventory_reads"]) == 1
    assert len(state["sysprofiles"]) == 1 and len(state["members"]) == 3


@pytest.mark.asyncio
async def test_unknown_new_fixture_power_prevents_initial_stamp(
    packet, hardware, tmp_path, monkeypatch
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = arm.create_lpar_via_cli

    async def create(*args, **kwargs):
        result = await original(*args, **kwargs)
        next(
            e
            for e in state["members"].values()
            if e["Resource"]["PartitionName"] == arm.NAMES[0]
        )["Resource"]["PartitionState"] = "Starting"
        return result

    monkeypatch.setattr(arm, "create_lpar_via_cli", AsyncMock(side_effect=create))
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    arm.stamp_lpar_ownership.assert_not_awaited()
    h.submit_job.assert_not_awaited()
    h.delete_logical_partition.assert_not_awaited()
    assert len(state["members"]) == 2


@pytest.mark.parametrize("state", [None, "", "Starting", "unknown"])
def test_unknown_power_cannot_be_treated_as_inactive(state):
    with pytest.raises(ValueError, match="known fixture power"):
        arm._runtime_limits({"PartitionState": state})


@pytest.fixture
def stderr_boundary(monkeypatch):
    """Mock only asyncssh's connection/result; execute the real transport formatter."""
    from unittest.mock import MagicMock

    from hmcpctl.ssh import transport as native_transport

    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    connection.__aexit__.return_value = False
    monkeypatch.setattr(
        native_transport.asyncssh, "connect", MagicMock(return_value=connection)
    )

    async def execute(config, command, stdout, **kwargs):
        connection.run.return_value = SimpleNamespace(
            exit_status=0, stdout=stdout, stderr="observation may be incomplete\n"
        )
        return await native_transport.run_hmc_command(
            config.model_copy(update={"password": "p"}), command, **kwargs
        )

    return execute


@pytest.mark.asyncio
@pytest.mark.parametrize("stdout", ["No results were found.", "name\nknown-scratch\n"])
async def test_namespace_real_stderr_cannot_be_names_or_empty_inventory(
    packet, hardware, stderr_boundary, monkeypatch, stdout
):
    h, _state = hardware

    async def transport(config, command, **kwargs):
        return await stderr_boundary(config, command, stdout, **kwargs)

    monkeypatch.setattr(arm.source, "run_hmc_command", transport)
    with pytest.raises(ValueError):
        await arm.source.namespace(h, arm._source_packet(arm.binding(packet)))


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["namespace", "facts"])
async def test_remaining_read_stderr_stops_capture_and_partial_recovery(
    packet, hardware, tmp_path, stderr_boundary, monkeypatch, read
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    module = arm.source if read == "namespace" else arm
    original = module.run_hmc_command

    async def transport(config, command, **kwargs):
        stdout = await original(config, command, **kwargs)
        if read == "facts" and "-F name:lpar_id:curr_profile" not in command:
            return stdout
        return await stderr_boundary(config, command, stdout, **kwargs)

    monkeypatch.setattr(module, "run_hmc_command", transport)
    with pytest.raises(ValueError):
        await capture_in(h, packet, tmp_path)
    h.delete_logical_partition.assert_not_awaited()
    if read == "namespace":
        arm.create_lpar_via_cli.assert_not_awaited()
        arm.stamp_lpar_ownership.assert_not_awaited()
        h.submit_job.assert_not_awaited()
        assert not (tmp_path / "capture" / "results.json").exists()
    else:
        document = json.loads((tmp_path / "capture" / "results.json").read_text())
        assert "calibration" not in document
        assert all(j["operation"] == "CreateSystemProfile" for j in document["jobs"])
        assert len(state["sysprofiles"]) == 1 and len(state["members"]) == 3
        # An independently restored native boundary cannot upgrade the failed journal.
        state["members"] = {L: state["members"][L]}
        state["sysprofiles"].clear()
        with pytest.raises(ValueError, match="incomplete or contradictory"):
            await arm.recover(h, packet, document)


@pytest.mark.asyncio
async def test_namespace_real_stderr_refuses_independent_clean_recovery(
    packet, hardware, tmp_path, stderr_boundary, monkeypatch
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    original = arm.source.run_hmc_command

    async def transport(config, command, **kwargs):
        stdout = await original(config, command, **kwargs)
        return await stderr_boundary(config, command, stdout, **kwargs)

    monkeypatch.setattr(arm.source, "run_hmc_command", transport)
    with pytest.raises(ValueError):
        await arm.recover(h, packet, document)


@pytest.mark.asyncio
async def test_fixed_cli_validation_contract(packet, hardware, tmp_path):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    assert len(doc["validation_commands"]) == 1
    proof = doc["validation_commands"][0]
    assert proof["effect_count"] == 7 and proof["exit"] == 0
    assert proof["before_facts"] == proof["after_facts"]
    assert proof["before"] == proof["after"]
    assert proof["command"].endswith(" --test") and " -o " not in proof["command"]
    assert all(j["parameters"].get("test") != "true" for j in state["jobs"].values())
    assert len(doc["jobs"]) <= 8
    await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "position",
        "command",
        "stderr",
        "exit",
        "owner",
        "policy",
        "baseline",
        "facts",
        "identity",
        "id",
    ],
)
async def test_validation_proof_forgery_refuses_clean(
    packet, hardware, tmp_path, fault
):
    import copy

    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    proofs = doc["validation_commands"]
    proof = proofs[0]
    if fault == "missing":
        proofs.clear()
    elif fault == "duplicate":
        proofs.append(copy.deepcopy(proof))
    elif fault == "position":
        proof["effect_count"] += 1
    elif fault == "command":
        proof["command"] += " -o on"
    elif fault == "stderr":
        proof["raw"] += "[stderr]\nwarning\n"
    elif fault == "exit":
        proof["exit"] = 1
    elif fault == "owner":
        proof["before"]["partitions"][-1]["Resource"]["Description"] = "foreign"
    elif fault == "policy":
        proof["before"]["system_auto_off"] = "true"
    elif fault == "baseline":
        proof["before"]["partitions"][0]["Resource"]["PartitionState"] = "running"
    elif fault == "facts":
        proof["after_facts"][0]["cli_current_profile"] = "foreign"
    elif fault == "identity":
        proof["before_facts"][0]["partition"]["UUID"] = L
    elif fault == "id":
        proof["before"]["partitions"][-1]["Resource"]["PartitionID"] = "0"
    if fault in {"owner", "policy", "baseline", "id"}:
        # Keep both phase snapshots/facts coherent to exercise actual normal guard replay.
        proof["after"] = copy.deepcopy(proof["before"])
        for phase in ("before", "after"):
            for fact, record in zip(
                proof[phase + "_facts"], doc["fixtures"], strict=True
            ):
                fact["partition"] = copy.deepcopy(
                    next(
                        e
                        for e in proof[phase]["partitions"]
                        if e["UUID"] == record["uuid"]
                    )
                )
    with pytest.raises((ValueError, PermissionError)):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["stderr", "nonzero", "facts-drift"])
async def test_validation_real_transport_refuses_later_effects(
    packet, hardware, monkeypatch, tmp_path, fault
):
    import copy
    from unittest.mock import MagicMock

    import asyncssh

    from hmcpctl.ssh import transport as native_transport

    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = arm.run_hmc_command
    connection = AsyncMock()
    connection.__aenter__.return_value = connection
    connection.__aexit__.return_value = False
    monkeypatch.setattr(
        native_transport.asyncssh, "connect", MagicMock(return_value=connection)
    )
    at_boundary = None

    async def dispatch(config, command, **kwargs):
        nonlocal at_boundary
        if not command.startswith("chsysstate "):
            return await original(config, command, **kwargs)
        at_boundary = copy.deepcopy(state)
        if fault == "nonzero":
            connection.run.side_effect = asyncssh.ProcessError(
                env=None,
                command=command,
                subsystem=None,
                exit_status=1,
                exit_signal=None,
                returncode=1,
                stdout="",
                stderr="validation refused",
            )
        else:
            connection.run.return_value = SimpleNamespace(
                exit_status=0,
                stdout="System Profile Validation warnings:\n",
                stderr="warning\n" if fault == "stderr" else "",
            )
        if fault == "facts-drift":
            next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[0]
            )["Resource"]["LastActivatedProfile"] = "changed"
            at_boundary = copy.deepcopy(state)
        return await native_transport.run_hmc_command(
            config.model_copy(update={"password": "p"}), command, **kwargs
        )

    monkeypatch.setattr(arm, "run_hmc_command", dispatch)
    from hmcpctl.errors import HMCError

    with pytest.raises(HMCError if fault == "nonzero" else ValueError):
        await capture_in(h, packet, tmp_path)
    connection.run.assert_awaited_once()
    assert at_boundary is not None
    assert {k: v for k, v in state.items() if k != "commands"} == {
        k: v for k, v in at_boundary.items() if k != "commands"
    }
    assert all(
        c.startswith("lssyscfg ")
        for c in state["commands"][len(at_boundary["commands"]) :]
    )
    assert all(j["operation"] == "CreateSystemProfile" for j in state["jobs"].values())
    h.delete_logical_partition.assert_not_awaited()
    document = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert document["run"]["partial"] is True and "calibration" not in document
    with pytest.raises(ValueError):
        await arm.recover(h, packet, document)


@pytest.mark.asyncio
@pytest.mark.parametrize("negative", [False, True])
@pytest.mark.parametrize("fault", ["uuid", "memory", "cli-fact"])
async def test_serialized_validation_baseline_must_equal_calibration(
    packet, hardware, tmp_path, negative, fault
):
    h, _state = hardware
    packet["negative_cases"] = negative
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = json.loads(json.dumps(await capture_in(h, packet, tmp_path)))
    await arm.recover(h, packet, document)
    if fault == "uuid":
        document["calibration"]["before"][0]["partition"]["UUID"] = L
    elif fault == "memory":
        document["calibration"]["before"][0]["partition"]["Resource"][
            "PartitionMemoryConfiguration"
        ]["CurrentMemory"] = "999999"
    else:
        for phase in ("before_facts", "after_facts"):
            document["validation_commands"][0][phase][0]["cli_current_profile"] = (
                "foreign"
            )
    with pytest.raises(ValueError, match="validation baseline.*calibration"):
        await arm.recover(h, packet, document)


@pytest.fixture
def firmware_hardware(hardware):
    h, state = hardware
    original_wait = h.wait_for_job_entry.side_effect
    original_feed = h.list_logical_partitions.side_effect

    async def wait(identity, **kwargs):
        result = await original_wait(identity, **kwargs)
        for entry in state["members"].values():
            if entry["Resource"]["PartitionState"] == "running":
                entry["Resource"]["PartitionState"] = "open firmware"
        return result

    async def feed(*args):
        for entry in state["members"].values():
            resource = entry["Resource"]
            if resource["PartitionState"] == "open firmware":
                resource["Uptime"]["text"] = str(int(resource["Uptime"]["text"]) + 1)
        return await original_feed(*args)

    h.wait_for_job_entry.side_effect = wait
    h.list_logical_partitions.side_effect = feed
    return h, state


@pytest.mark.asyncio
@pytest.mark.parametrize("negative", [False, True])
async def test_native_shaped_firmware_capture_and_raw_counter_recovery(
    packet, firmware_hardware, tmp_path, negative
):
    h, state = firmware_hardware
    packet["negative_cases"] = negative
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    assert {
        f["partition"]["Resource"]["PartitionState"]
        for f in doc["calibration"]["after"]
    } == {"open firmware"}
    assert doc["run"]["partial"] is False and len(state["members"]) == 1
    assert len(doc["jobs"]) <= 8
    await arm.recover(h, packet, json.loads(json.dumps(doc)))
    if negative:
        assert len(doc["negative_cases"]) == 2
        first, second = doc["negative_cases"]
        old = first["after"][1]["partition"]["Resource"]["Uptime"]["text"]
        fresh = second["before"][1]["partition"]["Resource"]["Uptime"]["text"]
        assert int(fresh) > int(old)
        assert second["before"] != first["before"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["CurrentMemory", "RuntimeMemory", "cpu", "overcap"])
async def test_firmware_missing_actual_resources_stops_later_effects(
    packet, firmware_hardware, monkeypatch, tmp_path, fault
):
    h, state = firmware_hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = h.wait_for_job_entry.side_effect

    async def wait(identity, **kwargs):
        result = await original(identity, **kwargs)
        if state["jobs"][identity]["operation"] == "ActivateSystemProfile":
            entry = next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[0]
            )
            if fault == "cpu":
                entry["Resource"]["PartitionProcessorConfiguration"].pop(
                    "CurrentSharedProcessorConfiguration"
                )
            elif fault == "overcap":
                entry["Resource"]["PartitionMemoryConfiguration"]["CurrentMemory"] = (
                    "2048"
                )
            else:
                entry["Resource"]["PartitionMemoryConfiguration"].pop(fault)
        return result

    h.wait_for_job_entry.side_effect = wait
    with pytest.raises((ValueError, KeyError)):
        await capture_in(h, packet, tmp_path)
    assert len(state["jobs"]) == 2
    h.delete_logical_partition.assert_not_awaited()
    doc = json.loads((tmp_path / "capture/results.json").read_text())
    assert doc["run"]["partial"] is True and "calibration" not in doc
    with pytest.raises(ValueError):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "advance",
        "decrease",
        "missing",
        "malformed",
        "overflow",
        "attrs",
        "otherfact",
        "statechange",
        "unknown",
        "identity",
    ],
)
async def test_only_new_powered_uptime_can_preserve_mixed_baseline(
    packet, hardware, tmp_path, fault
):
    import copy

    h, _state = hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = await capture_in(h, packet, tmp_path)
    old = doc["negative_cases"][0]["before"]
    current = copy.deepcopy(old)
    resource = current[1]["partition"]["Resource"]
    if fault == "advance":
        resource["Uptime"]["text"] = str(int(resource["Uptime"]["text"]) + 10)
    elif fault == "decrease":
        resource["Uptime"]["text"] = "0"
    elif fault == "missing":
        resource.pop("Uptime")
    elif fault == "malformed":
        resource["Uptime"]["text"] = "1.5"
    elif fault == "overflow":
        resource["Uptime"]["text"] = str(2**63)
    elif fault == "attrs":
        resource["Uptime"]["@attrs"]["extra"] = "unexpected"
    elif fault == "otherfact":
        current[1]["cli_current_profile"] = "different"
    elif fault == "statechange":
        resource["PartitionState"] = "open firmware"
    elif fault == "unknown":
        resource["PartitionState"] = "Starting"
    elif fault == "identity":
        current[1]["partition"]["UUID"] = L
    preserved = copy.deepcopy(old)
    if fault in {"advance", "otherfact", "statechange"}:
        assert arm._same_fixture_facts(old, current, doc["fixtures"]) is (
            fault == "advance"
        )
    else:
        with pytest.raises(ValueError):
            arm._same_fixture_facts(old, current, doc["fixtures"])
    assert old == preserved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "counter-decrease",
        "fresh-counter-regression",
        "attrs",
        "missing-memory",
        "owner",
        "initial-mixed",
        "original-uptime",
        "inactive-validation",
    ],
)
async def test_serialized_firmware_proofs_preserve_resources_and_counter_chain(
    packet, firmware_hardware, tmp_path, fault
):
    h, _state = firmware_hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    doc = json.loads(json.dumps(await capture_in(h, packet, tmp_path)))
    first, second = doc["negative_cases"]
    if fault == "counter-decrease":
        first["after"][1]["partition"]["Resource"]["Uptime"]["text"] = "0"
    elif fault == "fresh-counter-regression":
        second["before"][1]["partition"]["Resource"]["Uptime"]["text"] = first[
            "before"
        ][1]["partition"]["Resource"]["Uptime"]["text"]
    elif fault == "attrs":
        second["before"][1]["partition"]["Resource"]["Uptime"]["@attrs"]["extra"] = (
            "changed"
        )
    elif fault == "missing-memory":
        doc["teardown_before"][1]["partition"]["Resource"][
            "PartitionMemoryConfiguration"
        ].pop("CurrentMemory")
    elif fault == "owner":
        first["after"][1]["partition"]["Resource"]["Description"] = "foreign"
    elif fault == "initial-mixed":
        first["before"][0]["partition"]["Resource"]["PartitionState"] = "open firmware"
    elif fault == "original-uptime":
        doc["before"]["partitions"][0]["Resource"]["Uptime"] = {"text": "1"}
    elif fault == "inactive-validation":
        doc["validation_commands"][0]["after_facts"][0]["partition"]["Resource"][
            "Uptime"
        ]["text"] = "1"
    with pytest.raises((ValueError, PermissionError, KeyError)):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_state", ["running", "open firmware"])
async def test_known_raw_power_change_skips_n2(
    packet, request, tmp_path, initial_state
):
    h, state = request.getfixturevalue(
        "hardware" if initial_state == "running" else "firmware_hardware"
    )
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = h.wait_for_job_entry.side_effect
    target = "open firmware" if initial_state == "running" else "running"

    async def wait(identity, **kwargs):
        result = await original(identity, **kwargs)
        job = state["jobs"][identity]
        if (
            job["parameters"].get("systemProfile") == arm.SYSTEM_PROFILES[1]
            and job["parameters"].get("continue") == "false"
        ):
            next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[1]
            )["Resource"]["PartitionState"] = target
        return result

    h.wait_for_job_entry.side_effect = wait
    doc = await capture_in(h, packet, tmp_path)
    assert len(doc["negative_cases"]) == 1
    case = doc["negative_cases"][0]
    assert case["before"][1]["partition"]["Resource"]["PartitionState"] == initial_state
    assert case["after"][1]["partition"]["Resource"]["PartitionState"] == target
    assert not any(
        j["parameters"].get("continue") == "true" for j in state["jobs"].values()
    )
    await arm.recover(h, packet, json.loads(json.dumps(doc)))


@pytest.mark.asyncio
async def test_mixed_counter_decrease_stops_before_later_writes(
    packet, firmware_hardware, tmp_path
):
    h, state = firmware_hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = h.wait_for_job_entry.side_effect

    async def wait(identity, **kwargs):
        result = await original(identity, **kwargs)
        job = state["jobs"][identity]
        if (
            job["parameters"].get("systemProfile") == arm.SYSTEM_PROFILES[1]
            and job["parameters"].get("continue") == "false"
        ):
            next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[1]
            )["Resource"]["Uptime"]["text"] = "0"
        return result

    h.wait_for_job_entry.side_effect = wait
    with pytest.raises(ValueError, match="counter decreased"):
        await capture_in(h, packet, tmp_path)
    assert len(state["jobs"]) == 5
    h.delete_logical_partition.assert_not_awaited()
    doc = json.loads((tmp_path / "capture/results.json").read_text())
    assert doc["run"]["partial"] is True and len(doc["negative_cases"]) == 1
    with pytest.raises(ValueError):
        await arm.recover(h, packet, doc)


@pytest.mark.asyncio
@pytest.mark.parametrize("counter", ["malformed", "0", None])
async def test_known_state_change_invalid_fresh_counter_stops_teardown(
    packet, hardware, tmp_path, counter
):
    h, state = hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original_wait = h.wait_for_job_entry.side_effect
    original_partitions = h.list_logical_partitions.side_effect
    after_n1_reads = 0
    n1_finished = False

    async def wait(identity, **kwargs):
        nonlocal n1_finished
        result = await original_wait(identity, **kwargs)
        job = state["jobs"][identity]
        if (
            job["parameters"].get("systemProfile") == arm.SYSTEM_PROFILES[1]
            and job["parameters"].get("continue") == "false"
        ):
            n1_finished = True
            next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[1]
            )["Resource"]["PartitionState"] = "open firmware"
        return result

    async def partitions(system):
        nonlocal after_n1_reads
        if n1_finished:
            after_n1_reads += 1
            if after_n1_reads == 2:
                resource = next(
                    e
                    for e in state["members"].values()
                    if e["Resource"]["PartitionName"] == arm.NAMES[1]
                )["Resource"]
                if counter is None:
                    resource.pop("Uptime")
                else:
                    resource["Uptime"]["text"] = counter
        return await original_partitions(system)

    h.wait_for_job_entry.side_effect = wait
    h.list_logical_partitions.side_effect = partitions
    with pytest.raises(ValueError, match="uptime"):
        await capture_in(h, packet, tmp_path)
    assert len(state["jobs"]) == 5
    assert len(state["sysprofiles"]) == 2
    assert not any(c.startswith("rmsyscfg") for c in state["commands"])
    h.delete_logical_partition.assert_not_awaited()
    doc = json.loads((tmp_path / "capture/results.json").read_text())
    assert doc["run"]["partial"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("counter", ["malformed", "0", None])
async def test_one_negative_invalid_first_counter_refuses_recovery(
    packet, hardware, tmp_path, counter
):
    h, state = hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    original = h.wait_for_job_entry.side_effect

    async def wait(identity, **kwargs):
        result = await original(identity, **kwargs)
        job = state["jobs"][identity]
        if (
            job["parameters"].get("systemProfile") == arm.SYSTEM_PROFILES[1]
            and job["parameters"].get("continue") == "false"
        ):
            next(
                e
                for e in state["members"].values()
                if e["Resource"]["PartitionName"] == arm.NAMES[1]
            )["Resource"]["PartitionState"] = "open firmware"
        return result

    h.wait_for_job_entry.side_effect = wait
    doc = json.loads(json.dumps(await capture_in(h, packet, tmp_path)))
    assert len(doc["negative_cases"]) == 1
    resource = doc["negative_cases"][0]["after"][1]["partition"]["Resource"]
    if counter is None:
        resource.pop("Uptime")
    else:
        resource["Uptime"]["text"] = counter
    mutations = (len(state["jobs"]), h.delete_logical_partition.await_count)
    with pytest.raises(ValueError, match="uptime"):
        await arm.recover(h, packet, doc)
    assert (len(state["jobs"]), h.delete_logical_partition.await_count) == mutations


@pytest.mark.parametrize("borrowed_tree", [False, True])
def test_activation_tree_check_uses_physical_checkout(
    packet, tmp_path, monkeypatch, isolated_git, borrowed_tree
):
    import subprocess

    owner = tmp_path / "owner"
    foreign = tmp_path / "foreign"
    trees = []
    for root in (owner, foreign):
        root.mkdir()
        (root / "marker").write_text(root.name)
        subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(root), "add", "marker"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.test",
                "commit",
                "-qm",
                "candidate",
            ],
            check=True,
        )
        trees.append(
            subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD^{tree}"], text=True
            ).strip()
        )
    packet["tested_tree"] = trees[1 if borrowed_tree else 0]
    monkeypatch.setattr(
        arm,
        "__file__",
        str(owner / "scripts/live_test/arms/system_profile_activation_source.py"),
    )
    # Independently isolate the additional tree query; source._revision has its own real-Git cases.
    monkeypatch.setattr(
        arm.source, "_revision", lambda: (packet["tested_commit"], True)
    )
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(packet))
    path.chmod(0o600)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setenv("GIT_DIR", str(foreign / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(owner))
    output = tmp_path / "output"
    constructor = AsyncMock()
    monkeypatch.setattr(arm, "HMCClient", constructor)
    error = ValueError if borrowed_tree else PermissionError
    message = (
        "exact clean deployed candidate"
        if borrowed_tree
        else "exact prepared fixture grant"
    )
    with pytest.raises(error, match=message):
        arm._main(
            [
                "capture",
                "--packet",
                str(path),
                "--packet-sha256",
                digest,
                "--output",
                str(output),
            ]
        )
    assert not output.exists()
    constructor.assert_not_called()


def test_activation_uses_one_checked_profile_snapshot(packet, tmp_path, monkeypatch):
    import os

    from live_test import config as live_config

    from hmcpctl import config as product_config

    for key in list(os.environ):
        if key.upper().startswith("HMC_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path.resolve()))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path.resolve() / "xdg"))
    directory = product_config.config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "config.toml"
    path.write_text(
        '[profiles.selected]\nhost="hmc.test"\nuser="operator"\nagent_id="test-owner"\n'
    )
    path.chmod(0o600)
    reads = []
    original = live_config.read_operator_bytes

    def read_and_replace(source, **kwargs):
        reads.append(source)
        result = original(source, **kwargs)
        source.write_text(
            '[profiles.selected]\nhost="different.test"\nuser="changed"\n'
        )
        return result

    monkeypatch.setattr(live_config, "read_operator_bytes", read_and_replace)
    configured = arm.configured(packet)
    assert (configured.host, configured.user) == ("hmc.test", "operator")
    assert reads == [path]


def test_malformed_raw_port_with_export_is_redacted(packet, tmp_path, monkeypatch):
    from hmcpctl import config as product_config

    monkeypatch.delenv("HMC_HOST", raising=False)
    monkeypatch.setenv("HMC_PORT", "443")
    monkeypatch.setattr(product_config, "config_dir", lambda: tmp_path.resolve())
    configuration = tmp_path / "config.toml"
    configuration.write_text(
        '[profiles.selected]\nhost="hmc.test"\nuser="operator"\n'
        'agent_id="test-owner"\nport="private-canary"\n'
    )
    configuration.chmod(0o600)
    with pytest.raises(ValueError, match="effective calibration context") as caught:
        arm.configured(packet)
    assert "private-canary" not in str(caught.value)


def test_late_diagnostics_claim_survives_activation_entry(
    packet, tmp_path, monkeypatch
):
    import subprocess

    from live_test import evidence, st42_output

    packet["tested_tree"] = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=Path(arm.__file__).parents[3],
        text=True,
    ).strip()
    monkeypatch.setattr(
        arm.source, "_revision", lambda: (packet["tested_commit"], True)
    )
    packet_file = tmp_path / "packet.json"
    packet_file.write_text(json.dumps(packet))
    packet_file.chmod(0o600)
    digest = hashlib.sha256(packet_file.read_bytes()).hexdigest()
    output = tmp_path.resolve() / "output"
    diagnostics = output / "diagnostics.log"
    mkdir = Path.mkdir

    def claim_after_admission(directory, *args, **kwargs):
        mkdir(directory, *args, **kwargs)
        if directory == output:
            sidecar = evidence.observations_path(str(diagnostics))
            st42_output.claim([(diagnostics, {"original": True}), (sidecar, [])])

    monkeypatch.setattr(Path, "mkdir", claim_after_admission)
    constructor = AsyncMock()
    monkeypatch.setattr(arm, "HMCClient", constructor)
    with pytest.raises(ValueError, match="Preserve ST42-owned output"):
        arm._main(
            [
                "preflight",
                "--packet",
                str(packet_file),
                "--packet-sha256",
                digest,
                "--output",
                str(output),
            ]
        )
    constructor.assert_not_called()
    assert json.loads(diagnostics.read_bytes()) == {"original": True}


def respelled(value, change):
    """A reply with each UUID respelled, including PartitionUUID and links."""
    pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    text = re.sub(pattern, lambda m: change(m[0]), json.dumps(value))
    return json.loads(text)


def writes(h, state):
    """Every request so far that changes the HMC."""
    commands = [c for c in state["commands"] if not c.startswith("lssyscfg ")]
    calls = (
        arm.create_lpar_via_cli,
        arm.stamp_lpar_ownership,
        h.submit_job,
        h.delete_logical_partition,
    )
    return len(commands) + sum(call.await_count for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "then"), [(str.lower, str.upper), (str.upper, str.lower)]
)
async def test_case_changes_between_reads_keep_the_run_and_its_cleanup(
    packet, hardware, tmp_path, first, then
):
    h, state = hardware
    packet["negative_cases"] = True
    partitions = h.list_logical_partitions.side_effect
    profiles = h.list_child.side_effect
    system = h.get_uom.return_value
    reads, switch = 0, 0

    def spell(value):
        return respelled(value, then if reads >= switch else first)

    async def list_partitions(uuid):
        nonlocal reads
        reads += 1
        return spell(await partitions(uuid))

    async def list_profiles(*args):
        return spell(await profiles(*args))

    async def get_system(*_args):
        return spell(system)

    h.list_logical_partitions.side_effect = list_partitions
    h.list_child.side_effect = list_profiles
    h.get_uom.side_effect = get_system

    spellings, last_read = set(), 4
    switch = 3  # The two preflight reads compare the prepared digest as text.
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    while switch <= last_read:
        reads = 0
        h.submit_job.reset_mock()
        h.delete_logical_partition.reset_mock()
        (tmp_path / str(switch)).mkdir()
        doc = await capture_in(h, packet, tmp_path / str(switch))
        await arm.recover(h, packet, doc)
        last_read = reads
        assert len(doc["negative_cases"]) == 2

        saved = [r["uuid"] for r in doc["fixtures"]]
        spellings.update(saved)
        deleted = [c.args[0] for c in h.delete_logical_partition.await_args_list]
        assert deleted == saved
        targets = [c.args[0].split("/")[-3] for c in h.submit_job.await_args_list]
        assert set(targets) == {S, *saved}
        assert list(state["members"]) == [L]
        switch += 1
    assert last_read > 30
    assert {s.isupper() for s in spellings} == {True, False}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing", "malformed", "duplicate", "absent"])
async def test_no_write_follows_an_unusable_inventory_reply(
    packet, hardware, tmp_path, fault
):
    from copy import deepcopy

    h, state = hardware
    packet["negative_cases"] = True
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    partitions = h.list_logical_partitions.side_effect
    original = deepcopy(dict(state["members"]))
    reads, broken, before = 0, 0, None

    async def list_partitions(uuid):
        nonlocal reads, before
        reads += 1
        reply = await partitions(uuid)
        if reads != broken:
            return reply
        before = writes(h, state)
        if fault == "missing":
            del reply[-1]["UUID"]
        elif fault == "malformed":
            reply[-1]["UUID"] = reply[-1]["UUID"][:-1]
        elif fault == "duplicate":
            twin = deepcopy(reply[-1])
            twin["UUID"] = twin["UUID"].upper()
            twin["Resource"].update(PartitionName="twin", PartitionID="99")
            reply.append(twin)
        else:
            reply.pop()
        return reply

    h.list_logical_partitions.side_effect = list_partitions
    (tmp_path / "whole").mkdir()
    await capture_in(h, packet, tmp_path / "whole")
    total = reads
    assert total > 30
    for broken in range(1, total + 1):
        reads, before = 0, None
        state["members"] = Members(deepcopy(original))
        state["sysprofiles"].clear()
        (tmp_path / str(broken)).mkdir()
        # A lookup that finds no partition ends as RuntimeError in a coroutine.
        with pytest.raises((ValueError, PermissionError, RuntimeError)):
            await capture_in(h, packet, tmp_path / str(broken))
        assert before is not None and writes(h, state) == before


@pytest.mark.asyncio
async def test_inventory_order_and_duplicates_ignore_letter_case(packet, hardware):
    h, state = hardware
    member = state["members"][L]
    member["profiles"].append(profile("later", P.replace("abcd", "abce"), L))
    later = json.loads(json.dumps(member).replace(L, L.replace("abcd", "abce")))
    later["Resource"].update(PartitionName="later", PartitionID="98")
    state["members"][later["UUID"]] = later
    before = await arm.observe(h, packet)

    later["UUID"] = later["UUID"].upper()
    member["profiles"][1]["UUID"] = member["profiles"][1]["UUID"].upper()
    after = await arm.observe(h, packet)
    assert after != before
    assert arm._folded(after) == arm._folded(before)

    member["profiles"][1]["UUID"] = P.upper()
    with pytest.raises(ValueError, match="unique contained profile"):
        await arm.observe(h, packet)


@pytest.mark.asyncio
@pytest.mark.parametrize("uuid", [*INVALID_UUIDS, *NON_STRING_UUIDS, L])
async def test_another_managed_system_is_refused(packet, hardware, uuid):
    h, _state = hardware
    h.get_uom.return_value["UUID"] = uuid
    with pytest.raises(ValueError, match="restricted system identity"):
        await arm.observe(h, packet)
    h.list_logical_partitions.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_fixture_still_running_after_power_off_is_kept(
    packet, hardware, tmp_path
):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    partitions = h.list_logical_partitions.side_effect

    async def still_running(uuid):
        reply = await partitions(uuid)
        if any(c.args[0].endswith("/PowerOff") for c in h.submit_job.await_args_list):
            fixture = next(
                e for e in reply if e["Resource"]["PartitionName"] == arm.NAMES[0]
            )
            fixture["Resource"]["PartitionState"] = "running"
        return reply

    h.list_logical_partitions.side_effect = still_running
    with pytest.raises(ValueError, match="did not reach known stopped state"):
        await capture_in(h, packet, tmp_path)
    h.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_ownership_is_checked_when_the_partition_changes_case(
    packet, hardware, tmp_path, monkeypatch
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    teardown = arm.teardown

    async def disowned(hmc, packet, document, directory):
        *_, fixture = state["members"].values()
        description = fixture["Resource"]["Description"]
        fixture["UUID"] = fixture["UUID"].upper()
        fixture["Resource"]["Description"] = "someone else's partition"
        before = writes(h, state)
        with pytest.raises(PermissionError):
            await teardown(hmc, packet, document, directory)
        assert writes(h, state) == before
        fixture["Resource"]["Description"] = description
        await teardown(hmc, packet, document, directory)

    monkeypatch.setattr(arm, "teardown", disowned)
    document = await capture_in(h, packet, tmp_path)
    saved = document["inventory_reads"][-1]["observed"]["partitions"][-1]
    assert saved["UUID"].isupper()
    await arm.recover(h, packet, document)
    saved["Resource"]["Description"] = "someone else's partition"
    with pytest.raises(PermissionError):
        await arm.recover(h, packet, document)


@pytest.mark.asyncio
async def test_cleanup_refuses_a_malformed_partition_or_profile_uuid(
    packet, hardware, tmp_path, monkeypatch
):
    h, state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    teardown = arm.teardown
    monkeypatch.setattr(arm, "teardown", AsyncMock(side_effect=InterruptedError))
    with pytest.raises(InterruptedError):
        await capture_in(h, packet, tmp_path)
    *_, document, directory = arm.teardown.await_args.args
    before = writes(h, state)
    *_, fixture = state["members"].values()
    assert fixture["UUID"] == document["fixtures"][-1]["uuid"]
    for entry in (fixture, fixture["profiles"][0]):
        uuid = entry["UUID"]
        for value in (*INVALID_UUIDS, *NON_STRING_UUIDS):
            entry["UUID"] = value
            h.list_child.side_effect = None
            h.list_child.return_value = fixture["profiles"]
            with pytest.raises((ValueError, TypeError)):
                await teardown(h, packet, document, directory)
        entry["UUID"] = uuid
    assert writes(h, state) == before


@pytest.mark.asyncio
async def test_replay_refuses_unproven_saved_partitions(packet, hardware, tmp_path):
    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    document = await capture_in(h, packet, tmp_path)
    first, second = document["fixtures"]
    uuid = first["uuid"]

    for value in (second["uuid"].upper(), *INVALID_UUIDS):
        first["uuid"] = value
        with pytest.raises(ValueError, match="fixture identities are inconsistent"):
            await arm.recover(h, packet, document)
    for value in NON_STRING_UUIDS:
        first["uuid"] = value
        with pytest.raises(TypeError):
            await arm.recover(h, packet, document)
    first["uuid"] = uuid
    document["before"]["partitions"].append({"UUID": uuid.upper()})
    with pytest.raises(ValueError, match="fixture identities are inconsistent"):
        await arm.recover(h, packet, document)


def test_folding_keeps_names_and_other_text():
    record = {
        "UUID": MIXED,
        "Resource": {
            "PartitionName": MIXED,
            "PartitionUUID": {"@attrs": {"kb": "ROO"}, "text": MIXED},
            "AssociatedPartition": {"href": f"/rest/API/LogicalPartition/{MIXED}"},
        },
        "profiles": [{"UUID": MIXED[:-1]}, {"UUID": None}],
    }
    before = json.dumps(record)
    assert arm._folded(record) == {
        "UUID": MIXED.lower(),
        "Resource": {
            "PartitionName": MIXED,
            "PartitionUUID": {"@attrs": {"kb": "ROO"}, "text": MIXED.lower()},
            "AssociatedPartition": {
                "href": f"/rest/API/LogicalPartition/{MIXED.lower()}"
            },
        },
        "profiles": [{"UUID": MIXED[:-1]}, {"UUID": None}],
    }
    assert json.dumps(record) == before


@pytest.mark.parametrize("system", ["", f"ManagedSystem/{S.upper()}/"])
def test_profile_parent_ignores_only_letter_case(packet, system):
    path = f"/rest/api/uom/{system}LogicalPartition/"
    value = profile("base", P, L)
    parent = value["Resource"]["AssociatedPartition"]
    parent["href"] = path + L.upper()
    arm._profile_parent(value, L, arm.binding(packet))
    for href in (path.lower() + L, path + L[:-1], path + P):
        parent["href"] = href
        with pytest.raises(ValueError, match="parent"):
            arm._profile_parent(value, L, arm.binding(packet))


@pytest.mark.asyncio
async def test_calibration_matches_the_linked_profile_in_any_case_only(
    packet, hardware, tmp_path
):
    from copy import deepcopy

    h, _state = hardware
    packet["baseline_sha256"] = arm._baseline_digest(await arm.preflight(h, packet))
    calibration = (await capture_in(h, packet, tmp_path))["calibration"]
    before = calibration["before"]
    href = calibration["after"][0]["partition"]["Resource"][
        "AssociatedPartitionProfile"
    ]["href"]
    route, _, uuid = href.rpartition("/")

    def consistent(link):
        after = deepcopy(calibration["after"])
        after[0]["partition"]["Resource"]["AssociatedPartitionProfile"] = link
        return arm.calibrated(before, after)

    assert uuid.swapcase() != uuid
    for spelling in (uuid, uuid.upper(), uuid.swapcase()):
        assert consistent({"href": f"{route}/{spelling}"}) is True
    refused = (uuid, f"{href}/", f"{href}?x=1", f"{route}/x{uuid}", "", f"{route}/{L}")
    for link in ({}, *({"href": value} for value in refused)):
        assert consistent(link) is False
    for value in INVALID_UUIDS:
        assert consistent({"href": f"{route}/{value}"}) is False
