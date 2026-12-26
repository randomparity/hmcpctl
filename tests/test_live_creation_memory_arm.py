"""ST65 fixed cases and single-use mutation boundaries."""

import re
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from hmcpctl.config import HMCConfig
from hmcpctl.documents.common import UOM_NS
from hmcpctl.xmlutil import ATOM_NS

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import artifacts as live_artifacts
from live_test import config, runner


def armed(case="shared-lpar", **kwargs):
    return config.LiveTestConfig(
        creation_memory_case=case,
        creation_memory_primary_vios_name="paging-a" if "lpar" in case else "",
        creation_memory_fresh_delete_authorized=True,
        **kwargs,
    )


@pytest.mark.parametrize(
    "case,kind,pairs",
    [
        (
            "shared-lpar",
            "LogicalPartition",
            {
                "mem_mode": "shared",
                "desired_io_entitled_mem": "auto",
                "mem_weight": 0,
                "primary_paging_vios_name": "paging-a",
                "secondary_paging_vios_id": "none",
            },
        ),
        ("ame-zero-vios", "VirtualIOServer", {"mem_mode": "ded", "mem_expansion": "0"}),
        (
            "ame-positive-vios",
            "VirtualIOServer",
            {"mem_mode": "ded", "mem_expansion": "1.1"},
        ),
    ],
)
def test_fixed_cases(case, kind, pairs):
    from live_test.arms import creation_memory as arm

    actual_kind, memory = arm.configured(armed(case))
    assert actual_kind == kind
    assert dict(memory.pairs()) == pairs


@pytest.mark.parametrize(
    "changes",
    [
        {"creation_memory_case": ""},
        {"creation_memory_case": "unknown"},
        {"creation_memory_primary_vios_name": ""},
        {"creation_memory_secondary_vios_name": "unexpected"},
        {"creation_memory_fresh_delete_authorized": False},
        {"creation_memory_case": "ame-zero-vios"},
        {
            "creation_memory_case": "redundant-lpar",
            "creation_memory_secondary_vios_name": "paging-a",
        },
    ],
)
def test_invalid_configuration_refuses(changes):
    from live_test.arms import creation_memory as arm

    with pytest.raises((ValueError, TypeError)):
        arm.configured(replace(armed(), **changes))


def test_redundant_is_explicit_and_decimal_json_is_number():
    from live_test.arms import creation_memory as arm

    _, memory = arm.configured(
        armed("redundant-lpar", creation_memory_secondary_vios_name="paging-b")
    )
    assert dict(memory.pairs())["secondary_paging_vios_name"] == "paging-b"
    assert "secondary_paging_vios_id" not in dict(memory.pairs())
    _, memory = arm.configured(armed("ame-positive-vios"))
    assert memory.mem_expansion == Decimal("1.1")
    assert arm._tool_memory(memory) == {"mem_mode": "ded", "mem_expansion": 1.1}


@pytest.mark.asyncio
async def test_unarmed_skip_before_effects():
    from live_test.arms import creation_memory as arm

    from hmcpctl.config import HMCConfig

    state = runner.RunState(group=arm.GROUP, hmc_config=HMCConfig.from_mapping({}))
    state.checkpoint = lambda: pytest.fail("unarmed checkpoint")
    await arm.exercise_creation_memory(None, state)
    assert len(state.results) == 1
    assert state.results[0]["status"] == "SKIP"
    assert state.artifacts.creation_memory == {}


# Synthetic raw Atom/UOM bodies follow the retained schemas in ADR 0299's spec.
# No fixture is a copied native capture and no product verifier supplies the oracle.
SYSTEM = "aaaaaaaa-1111-4111-8111-111111111111"
FRESH = "bbbbbbbb-2222-4222-8222-222222222222"
PRIMARY = "cccccccc-3333-4333-8333-333333333333"
SECONDARY = "dddddddd-4444-4444-8444-444444444444"
PROFILE = "eeeeeeee-5555-4555-8555-555555555555"


def xml_entry(identity, name, kind, fields=""):
    environment = "AIX/Linux" if kind == "LogicalPartition" else "Virtual IO Server"
    return (
        f'<entry xmlns="{ATOM_NS}"><id>urn:uuid:{identity}</id><content>'
        f'<{kind} xmlns="{UOM_NS}"><PartitionName>{name}</PartitionName>'
        f"<PartitionID>7</PartitionID><PartitionType>{environment}</PartitionType>"
        f"<PartitionState>not activated</PartitionState>{fields}</{kind}>"
        "</content></entry>"
    )


def feed(rows):
    return f'<feed xmlns="{ATOM_NS}">' + "".join(rows) + "</feed>"


@pytest.fixture
def native_target(monkeypatch):
    from live_test.arms import creation_memory as arm

    state = runner.RunState(
        group=arm.GROUP,
        config=replace(armed(), system_name=SYSTEM),
        hmc_config=HMCConfig.from_mapping({"host": "hmc.test", "user": "test"}),
    )
    state.schemas = {
        name: {}
        for name in (
            "hmc_run_command",
            "hmc_create_lpar",
            "hmc_create_vios",
            "hmc_delete_lpar",
            "hmc_delete_vios",
            "hmc_get_lpar_description",
        )
    }
    env = SimpleNamespace(
        state=state,
        arm=arm,
        fault="",
        calls=[],
        checkpoints=[],
        exists=False,
        name="",
        token="",
        mode_reads=0,
    )

    def row(identity, name, kind):
        xml = xml_entry(identity, name, kind)
        if identity == FRESH:
            if env.fault == "active":
                xml = xml.replace("not activated", "running")
            if env.fault == "wrong-name":
                xml = xml.replace(name, "foreign")
            if env.fault == "wrong-kind":
                xml = xml.replace("AIX/Linux", "OS400")
        return xml

    def vios_rows():
        rows = [
            row(PRIMARY, "paging-a", "VirtualIOServer"),
            row(SECONDARY, "paging-b", "VirtualIOServer"),
        ]
        if env.exists and "vios" in state.config.creation_memory_case:
            rows.append(row(FRESH, env.name, "VirtualIOServer"))
        return rows

    async def raw(path, **kwargs):
        assert kwargs["uuid_path_arguments"]
        if path.endswith("VirtualIOServer"):
            result = feed(vios_rows())
        elif path.endswith("LogicalPartition"):
            result = feed(
                [row(FRESH, env.name, "LogicalPartition")]
                if env.exists and "lpar" in state.config.creation_memory_case
                else []
            )
        elif path.endswith(PRIMARY):
            result = row(PRIMARY, "paging-a", "VirtualIOServer")
        elif path.endswith(SECONDARY):
            result = row(SECONDARY, "paging-b", "VirtualIOServer")
        else:
            assert path.endswith(FRESH)
            kind = (
                "VirtualIOServer"
                if "vios" in state.config.creation_memory_case
                else "LogicalPartition"
            )
            fields = "<PartitionMemoryConfiguration><SharedMemoryEnabled>true</SharedMemoryEnabled><AutoEntitledMemoryEnabled>true</AutoEntitledMemoryEnabled><CurrentMemoryWeight>0</CurrentMemoryWeight></PartitionMemoryConfiguration>"
            result = xml_entry(FRESH, env.name, kind, fields)
            if env.fault in {"active", "wrong-name", "wrong-kind"}:
                result = row(FRESH, env.name, kind)
        if env.fault == "continuation":
            result = result.replace(
                "</feed>", '<link rel="next" href="https://foreign.test/next"/></feed>'
            )
        if env.fault == "oversized-feed":
            result = "x" * (arm.LIMIT + 1)
        if (
            env.fault == "foreign-system"
            and env.exists
            and path.endswith("LogicalPartition")
        ):
            result = feed([])
        return result

    hmc = SimpleNamespace(
        config=state.hmc_config,
        _get=AsyncMock(side_effect=raw),
        list_system_summaries=AsyncMock(
            return_value=[{"UUID": SYSTEM, "SystemName": "system-test"}]
        ),
        get_managed_system=AsyncMock(
            return_value={
                "UUID": SYSTEM,
                "Resource": {
                    "SystemName": "system-test",
                    "IsClassicHMCManagement": "true",
                    "IsHMCPowerVMManagementController": "false",
                    "IsPowerVMManagementController": "false",
                },
            }
        ),
    )
    env.hmc = hmc

    @asynccontextmanager
    async def session(config):
        assert config is state.hmc_config
        yield hmc

    monkeypatch.setattr(arm, "HMCClient", session)
    monkeypatch.setattr(arm, "_candidate", lambda: "b" * 40)

    async def mode(config, command):
        assert command == "lscomgmt -m system-test -F is_controller"
        env.mode_reads += 1
        if env.fault == "unknown-mode":
            return "unknown"
        if state.config.creation_memory_case == "controller-shared-lpar" or (
            env.fault == "mode-drift" and env.mode_reads > 1
        ):
            return "1"
        return "null"

    monkeypatch.setattr("hmcpctl.operations.lpar.linux_roles.run_hmc_command", mode)

    async def inventory(hmc, lpar_name_or_uuid, *, system_name_or_uuid, partition_type):
        assert system_name_or_uuid == SYSTEM and lpar_name_or_uuid == FRESH
        selected = SimpleNamespace(uuid=PROFILE, name="default_profile")
        return SimpleNamespace(
            system_uuid=system_name_or_uuid,
            partition_uuid=lpar_name_or_uuid,
            partition_type=partition_type,
            profiles=(selected, selected)
            if env.fault == "ambiguous-profile"
            else (selected,),
        )

    monkeypatch.setattr(arm.profiles, "list_partition_profiles", inventory)

    async def native(hmc, kind, parent, profile, system):
        assert (parent, profile, system) == (FRESH, PROFILE, SYSTEM)
        request = state.artifacts.creation_memory["requested"]
        if "mem_expansion" in request:
            enabled = "false" if request["mem_expansion"] == "0" else "true"
            fields = f"<ActiveMemorySharingEnabled>false</ActiveMemorySharingEnabled><ActiveMemoryExpansionEnabled>{enabled}</ActiveMemoryExpansionEnabled><ExpansionFactor>1.100</ExpansionFactor>"
            if request["mem_expansion"] == "0":
                fields = fields.replace("1.100", "stale-ignored")
        else:
            fields = "<ActiveMemorySharingEnabled>true</ActiveMemorySharingEnabled><ManualEntitledModeEnabled>false</ManualEntitledModeEnabled><MemoryWeight>0</MemoryWeight>"
            fields += f'<PrimaryPagingServicePartition><link href="https://hmc.test/rest/api/uom/VirtualIOServer/{PRIMARY}"/></PrimaryPagingServicePartition>'
            fields += (
                f'<SecondaryPagingServicePartition><link href="https://hmc.test/rest/api/uom/ManagedSystem/{SYSTEM}/VirtualIOServer/{SECONDARY}"/></SecondaryPagingServicePartition>'
                if request.get("secondary_paging_vios_name")
                else "<SecondaryPagingServicePartition/>"
            )
        if env.fault == "scalar-mismatch":
            fields = fields.replace("<MemoryWeight>0", "<MemoryWeight>1")
        if env.fault == "missing-leaf":
            fields = fields.replace("<MemoryWeight>0</MemoryWeight>", "")
        if env.fault == "absent-secondary":
            fields = fields.replace("<SecondaryPagingServicePartition/>", "")
        if env.fault == "foreign-provider":
            fields = fields.replace("https://hmc.test", "https://foreign.test")
        if env.fault == "zero-port-provider":
            fields = fields.replace("https://hmc.test", "https://hmc.test:0")
        if env.fault == "whitespace-provider":
            fields = fields.replace("https://hmc.test", " https://hmc.test")
        if env.fault == "direct-link":
            fields = fields.replace(
                f'<PrimaryPagingServicePartition><link href="https://hmc.test/rest/api/uom/VirtualIOServer/{PRIMARY}"/></PrimaryPagingServicePartition>',
                f'<PrimaryPagingServicePartition href="https://hmc.test/rest/api/uom/VirtualIOServer/{PRIMARY}"/>',
            )
        if env.fault == "duplicate-leaf":
            fields += "<MemoryWeight>0</MemoryWeight>"
        if env.fault == "ame-mismatch":
            fields = fields.replace("1.100", "1.2")
        if env.fault == "wrong-provider":
            fields = fields.replace(PRIMARY, SECONDARY)
        xml = f'<LogicalPartitionProfile xmlns="{UOM_NS}"><ProfileMemory>{fields}</ProfileMemory></LogicalPartitionProfile>'
        found = PRIMARY if env.fault == "other-profile" else PROFILE
        return SimpleNamespace(uuid=found, name="default_profile", raw=xml)

    monkeypatch.setattr(arm.client_profiles, "read_native_profile", native)

    def checkpoint():
        j = state.artifacts.creation_memory
        env.checkpoints.append(deepcopy(j))
        live_artifacts.decode_artifacts(asdict(state.artifacts))
        if env.fault == "checkpoint" or env.fault == "checkpoint-" + j["phase"]:
            raise OSError("checkpoint fault")

    state.checkpoint = checkpoint

    async def call(client, tool, **args):
        env.calls.append((tool, deepcopy(args)))
        if tool == "hmc_run_command":
            names = ["paging-a", "paging-b"] + ([env.name] if env.exists else [])
            if args["cmd"].endswith("-F name"):
                return "PASS", "\n".join(names)
            if args["cmd"].endswith("curr_avail_sys_proc_units"):
                return "PASS", "10.0"
            return (
                "PASS",
                "4096,256"
                if env.fault == "baseline-drift" and env.name and not env.exists
                else "8192,256",
            )
        if tool.startswith("hmc_create_"):
            assert env.checkpoints[-1]["phase"] == "create-pending"
            env.name, env.token = args["name"], args.get("caller_token")
            env.exists = env.fault != "refusal"
            if env.fault in {"refusal", "timeout"}:
                return "FAIL", "unknown or rejected private diagnostic"
            if tool == "hmc_create_lpar":
                if state.config.creation_memory_case == "controller-shared-lpar":
                    entry = {"UUID": FRESH} if env.fault != "no-uuid" else {}
                    return "PASS", {
                        "resource_created": True,
                        "workflow_completed": False,
                        "lpar": entry,
                        "ownership_stamped": True,
                        "steps": [
                            {"step": "create", "status": "ok", "result": entry},
                            {
                                "step": "creation_memory",
                                "status": "error",
                                "result": {
                                    "saved": None,
                                    "current": {
                                        "status": "unavailable",
                                        "observed": {
                                            "mem_mode": "shared",
                                            "desired_io_entitled_mem": "auto",
                                            "mem_weight": 0,
                                        },
                                        "unavailable": [
                                            "primary_paging_vios_name",
                                            "secondary_paging_vios_id",
                                        ],
                                    },
                                },
                            },
                            {"step": "apply_profile", "status": "skipped"},
                        ],
                    }
                return "PASS", {
                    "lpar": {"UUID": FRESH} if env.fault != "no-uuid" else {},
                    "workflow_completed": env.fault != "incomplete",
                    "ownership_stamped": True,
                    "creation_memory_step": {
                        "status": "ok",
                        "result": {"fabricated": "not-an-oracle"},
                    },
                }
            return "PASS", {"UUID": FRESH}
        if tool == "hmc_get_lpar_description":
            token = "foreign" if env.fault == "foreign-token" else env.token
            return "PASS", f"[hmcpctl owner:test created:2026-01-01] [caller {token}]"
        if tool.startswith("hmc_delete_"):
            assert env.checkpoints[-1]["phase"] == "delete-pending"
            if env.fault == "delete-timeout":
                return "FAIL", "unknown"
            env.exists = env.fault == "residual"
            return "PASS", None
        pytest.fail(tool)

    state.call = call
    return env


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,operation,row,scenario,other_scenario",
    [
        ("shared-lpar", "lpar.create", 65, "st65-shared-lpar", "st65-redundant-lpar"),
        (
            "redundant-lpar",
            "lpar.create",
            6501,
            "st65-redundant-lpar",
            "st65-shared-lpar",
        ),
        (
            "ame-zero-vios",
            "vios.create",
            65,
            "st65-ame-zero-vios",
            "st65-ame-positive-vios",
        ),
        (
            "ame-positive-vios",
            "vios.create",
            6502,
            "st65-ame-positive-vios",
            "st65-ame-zero-vios",
        ),
    ],
)
async def test_one_fixed_case_independent_oracle_cleanup_and_no_runtime(
    native_target, case, operation, row, scenario, other_scenario
):
    e = native_target
    e.state.config = replace(
        armed(
            case,
            **(
                {"creation_memory_secondary_vios_name": "paging-b"}
                if case == "redundant-lpar"
                else {}
            ),
        ),
        system_name=SYSTEM,
    )
    await e.arm.exercise_creation_memory(None, e.state)
    journal = e.state.artifacts.creation_memory
    assert journal["phase"] == "complete"
    assert journal["deletion"] == "confirmed-absent"
    creates = [(t, a) for t, a in e.calls if t.startswith("hmc_create_")]
    deletes = [(t, a) for t, a in e.calls if t.startswith("hmc_delete_")]
    assert len(creates) == len(deletes) == 1
    tool, args = creates[0]
    assert args["resources"] == e.arm.RESOURCES
    if tool == "hmc_create_lpar":
        assert args["apply_partition_profile"] is False
        assert args["caller_token"] == journal["token"]
        assert args["creation_memory"]["mem_weight"] == 0
        assert deletes[0][1]["lpar_name_or_uuid"] == FRESH
    else:
        assert "apply_partition_profile" not in args and "caller_token" not in args
        assert type(args["creation_memory"]["mem_expansion"]) in {int, float}
        assert deletes[0][1]["vios_name_or_uuid"] == FRESH
    assert len(e.state.observations) == 1
    assert e.state.observations[0]["observation"]["cleanup"] == "passed"
    import hardware_matrix as matrix
    from capability_evidence import registry as capability_registry

    sites = capability_registry.discover_observation_sites()
    assert sites[(operation, row)] == scenario
    assert e.state.results[-1]["subtask"] == row
    assert runner.SUBTASK_GROUPS[e.arm.GROUP] == [65]
    run = {
        "group": e.arm.GROUP,
        "subtasks": runner.SUBTASK_GROUPS[e.arm.GROUP],
        "results": e.state.results,
        "finished_time": datetime.now(UTC),
    }
    observation = e.state.observations[0]
    assert observation["operation"] == operation
    assert observation["observation"]["scenario"] == scenario
    matrix.validate_invocation(observation, run, sites)
    relabelled = deepcopy(observation)
    relabelled["observation"]["scenario"] = other_scenario
    with pytest.raises(matrix.MatrixError, match="invocation"):
        matrix.validate_invocation(relabelled, run, sites)
    assert all(
        c["phase"]
        in {
            "prepared",
            "create-pending",
            "create-returned",
            "delete-pending",
            "deleted",
            "complete",
        }
        for c in e.checkpoints
    )
    assert not any("apply" in t or "activate" in t or "stamp" in t for t, _ in e.calls)


def respelled(value):
    """A copy of an HMC reply with every UUID in upper case."""
    if isinstance(value, str):
        pattern = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
        return re.sub(pattern, lambda found: found[0].upper(), value)
    if isinstance(value, dict):
        return {key: respelled(item) for key, item in value.items()}
    if isinstance(value, list):
        return [respelled(item) for item in value]
    return value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "shared-lpar",
        "redundant-lpar",
        "ame-zero-vios",
        "ame-positive-vios",
        "controller-shared-lpar",
    ],
)
async def test_uuid_letter_case_in_every_reply_changes_no_step(
    native_target, monkeypatch, case
):
    e = native_target
    secondary = "paging-b" if case == "redundant-lpar" else ""
    e.state.config = replace(
        armed(case, creation_memory_secondary_vios_name=secondary),
        system_name=SYSTEM.upper(),
    )
    get, call = e.hmc._get.side_effect, e.state.call
    inventory = e.arm.profiles.list_partition_profiles
    native = e.arm.client_profiles.read_native_profile

    async def upper_get(path, **kwargs):
        return respelled(await get(path, **kwargs))

    async def upper_call(client, tool, **args):
        status, data = await call(client, tool, **args)
        if case == "controller-shared-lpar" and tool == "hmc_create_lpar":
            # The two copies of one reply differ in letter case.
            return status, {**data, "lpar": respelled(data["lpar"])}
        return status, respelled(data)

    async def upper_inventory(*args, **kwargs):
        found = await inventory(*args, **kwargs)
        found.partition_uuid = found.partition_uuid.upper()
        found.system_uuid = found.system_uuid.upper()
        return found

    async def upper_native(hmc, kind, parent, profile, system):
        assert (parent, system) == (FRESH.upper(), SYSTEM.upper())
        found = await native(hmc, kind, parent.lower(), profile, system.lower())
        found.uuid, found.raw = found.uuid.upper(), respelled(found.raw)
        return found

    e.hmc._get = AsyncMock(side_effect=upper_get)
    e.state.call = upper_call
    monkeypatch.setattr(e.arm.profiles, "list_partition_profiles", upper_inventory)
    monkeypatch.setattr(e.arm.client_profiles, "read_native_profile", upper_native)
    await e.arm.exercise_creation_memory(None, e.state)
    j = e.state.artifacts.creation_memory
    assert (j["system_uuid"], j["uuid"]) == (SYSTEM, FRESH)
    assert [row["uuid"] for row in j["baseline"]["vios"]] == [PRIMARY, SECONDARY]
    if case == "controller-shared-lpar":
        assert j["outcome"] == "unavailable"
        return
    assert j["phase"] == "complete"
    deleted = [args for tool, args in e.calls if tool.startswith("hmc_delete_")]
    selector = "vios" if "vios" in case else "lpar"
    assert deleted == [
        {"system_name_or_uuid": SYSTEM, f"{selector}_name_or_uuid": FRESH}
    ]


async def ready_to_delete(e, case):
    """Create one fixture and mark it verified, as the arm does before cleanup."""
    e.state.config = replace(armed(case), system_name=SYSTEM)
    kind, memory = e.arm.configured(e.state.config)
    await e.arm._prepare(None, e.state, e.hmc, kind, memory)
    assert await e.arm._create(None, e.state, e.hmc, memory)
    e.state.artifacts.creation_memory["outcome"] = "created-verified"
    return kind, e.state.artifacts.creation_memory


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["shared-lpar", "ame-zero-vios"])
async def test_ambiguous_uuid_case_pair_refuses_the_deletion(native_target, case):
    e = native_target
    kind, j = await ready_to_delete(e, case)
    rows = [
        xml_entry(FRESH, j["name"], kind),
        xml_entry(FRESH.upper(), "second", kind),
    ]
    e.hmc._get = AsyncMock(return_value=feed(rows))
    with pytest.raises(ValueError, match="ambiguous"):
        await e.arm._delete(None, e.state, e.hmc)
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)
    assert j["deletion"] == "not-attempted"


@pytest.mark.asyncio
async def test_a_vios_of_the_baseline_is_never_deleted(native_target):
    e = native_target
    _, j = await ready_to_delete(e, "ame-zero-vios")
    j["baseline"]["vios"].insert(0, {"uuid": FRESH, "name": "earlier"})
    with pytest.raises(ValueError, match="overlaps baseline"):
        await e.arm._delete(None, e.state, e.hmc)
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)


@pytest.mark.asyncio
async def test_a_renamed_leftover_in_another_letter_case_is_not_gone(native_target):
    e = native_target
    _, j = await ready_to_delete(e, "shared-lpar")
    get = e.hmc._get.side_effect

    async def leftover(path, **kwargs):
        if any(t == "hmc_delete_lpar" for t, _ in e.calls):
            row = xml_entry(FRESH.upper(), "renamed", "LogicalPartition")
            return feed([row])
        return await get(path, **kwargs)

    e.hmc._get = AsyncMock(side_effect=leftover)
    assert not await e.arm._delete(None, e.state, e.hmc)
    assert (j["deletion"], j["phase"]) == ("unknown", "stopped-uncertain")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["", "residual", "pair", "malformed", "other-system"])
async def test_recovery_ignores_only_the_letter_case_of_uuids(
    native_target, monkeypatch, fault
):
    from live_test.recovery import memory as recovery
    from live_test.recovery.common import StateUnreadable

    e = native_target
    await e.arm.exercise_creation_memory(None, e.state)
    j = e.state.artifacts.creation_memory
    assert j["phase"] == "complete"
    monkeypatch.setattr(recovery, "HMCConfig", lambda: e.state.hmc_config)
    rows = {"paging-a": PRIMARY.upper(), "paging-b": SECONDARY.upper()}
    leftover = {"renamed": FRESH.upper()} if fault in {"residual", "pair"} else {}
    if fault == "pair":
        leftover["second"] = FRESH
    if fault == "malformed":
        leftover["second"] = "not-a-uuid"

    async def call(tool, **args):
        if tool == "hmc_get_system":
            found = PRIMARY if fault == "other-system" else SYSTEM
            resource = {"SystemName": "system-test"}
            return "PASS", {"UUID": found.upper(), "Resource": resource}
        listed = leftover if tool == "hmc_list_lpars" else rows
        if tool.startswith("hmc_list_"):
            return "PASS", [
                {"UUID": found, "Resource": {"PartitionName": name}}
                for name, found in listed.items()
            ]
        if args["cmd"].endswith("-F name"):
            # Only the UUID can show that the run's own partition is still there.
            j["baseline"]["pools"]["partitions"] = sorted([*rows, *leftover])
            return "PASS", "\n".join([*rows, *leftover])
        return "PASS", "10.0" if "proc" in args["cmd"] else "8192,256"

    inputs = recovery.CreationMemoryInputs(SYSTEM, j)
    if fault in {"pair", "malformed", "other-system"}:
        with pytest.raises(StateUnreadable):
            await recovery.check_creation_memory(call, inputs)
        return
    findings = await recovery.check_creation_memory(call, inputs)
    assert bool(findings) is (fault == "residual")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "refusal",
        "timeout",
        "no-uuid",
        "incomplete",
        "active",
        "wrong-name",
        "wrong-kind",
        "foreign-system",
        "foreign-token",
        "scalar-mismatch",
        "missing-leaf",
        "absent-secondary",
        "foreign-provider",
        "zero-port-provider",
        "whitespace-provider",
        "wrong-provider",
        "duplicate-leaf",
        "ambiguous-profile",
        "other-profile",
        "mode-drift",
        "checkpoint-create-returned",
        "checkpoint-delete-pending",
    ],
)
async def test_incomplete_or_uncertain_creation_never_deletes_retries_or_promotes(
    native_target, fault
):
    e = native_target
    e.fault = fault
    await e.arm.exercise_creation_memory(None, e.state)
    assert len([t for t, _ in e.calls if t.startswith("hmc_create_")]) == 1
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)
    assert not e.state.observations
    assert any(r["status"] == "FAIL" for r in e.state.results)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["checkpoint", "unknown-mode", "continuation", "oversized-feed"]
)
async def test_pre_effect_failures_stop(native_target, fault):
    e = native_target
    e.fault = fault
    await e.arm.exercise_creation_memory(None, e.state)
    assert not any(t.startswith(("hmc_create_", "hmc_delete_")) for t, _ in e.calls)
    assert not e.state.observations


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["delete-timeout", "residual", "baseline-drift"])
async def test_cleanup_or_baseline_uncertainty_never_promotes(native_target, fault):
    e = native_target
    e.fault = fault
    await e.arm.exercise_creation_memory(None, e.state)
    assert len([t for t, _ in e.calls if t.startswith("hmc_create_")]) == 1
    assert len([t for t, _ in e.calls if t.startswith("hmc_delete_")]) == 1
    assert e.state.artifacts.creation_memory["phase"] == "stopped-uncertain"
    assert not e.state.observations


@pytest.mark.asyncio
async def test_controller_retains_current_facts_without_designation_or_cleanup(
    native_target,
):
    e = native_target
    e.state.config = replace(armed("controller-shared-lpar"), system_name=SYSTEM)
    await e.arm.exercise_creation_memory(None, e.state)
    j = e.state.artifacts.creation_memory
    assert j["outcome"] == "unavailable" and j["phase"] == "stopped-uncertain"
    assert j["create_returned"] is True and j["uuid"] == FRESH
    assert e.checkpoints[-1]["uuid"] == FRESH
    assert j["deletion"] == "not-attempted"
    assert len([t for t, _ in e.calls if t.startswith("hmc_create_")]) == 1
    assert not any("apply" in t or "activate" in t or "stamp" in t for t, _ in e.calls)
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)
    assert not e.state.observations
    observation = next(
        r["data"]
        for r in e.state.results
        if isinstance(r["data"], dict) and "observed" in r["data"]
    )
    assert observation["observed"]["mem_weight"] == "0"
    assert observation["unavailable"] == [
        "PrimaryPagingServicePartition",
        "SecondaryPagingServicePartition",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "refusal",
        "timeout",
        "no-uuid",
        "nonack",
        "create-error",
        "other-error",
        "memory-mismatch",
        "missing-steps",
        "different-uuid",
        "completed",
        "malformed-memory",
        "failed-status",
    ],
)
async def test_controller_requires_acknowledged_expected_partial_result(
    native_target, fault
):
    e = native_target
    e.state.config = replace(armed("controller-shared-lpar"), system_name=SYSTEM)
    e.fault = fault
    original_call = e.state.call

    async def call(client, tool, **args):
        status, data = await original_call(client, tool, **args)
        if tool == "hmc_create_lpar" and isinstance(data, dict):
            if fault == "nonack":
                data["resource_created"] = False
            elif fault == "create-error":
                data["steps"][0]["status"] = "error"
            elif fault == "other-error":
                data["steps"].append({"step": "other", "status": "error"})
            elif fault == "memory-mismatch":
                data["steps"][1]["result"]["current"]["status"] = "mismatch"
            elif fault == "missing-steps":
                data["steps"] = None
            elif fault == "different-uuid":
                data["steps"][0]["result"] = {"UUID": PRIMARY}
            elif fault == "completed":
                data["workflow_completed"] = True
                data["steps"][1]["status"] = "ok"
            elif fault == "malformed-memory":
                del data["steps"][1]["result"]["current"]["unavailable"]
        return (
            ("FAIL", data)
            if tool == "hmc_create_lpar" and fault == "failed-status"
            else (status, data)
        )

    e.state.call = call
    await e.arm.exercise_creation_memory(None, e.state)
    j = e.state.artifacts.creation_memory
    assert j["outcome"] == "unknown" and j["uuid"] is None
    assert j["create_returned"] is False
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)
    assert not e.state.observations
    assert not any(
        isinstance(r["data"], dict) and "observed" in r["data"] for r in e.state.results
    )
    assert len([t for t, _ in e.calls if t.startswith("hmc_create_")]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["candidate", "connection", "invocation", "grant", "request"]
)
async def test_mutation_checkpoint_binding_refuses_changed_context(
    native_target, fault
):
    e = native_target
    kind, memory = e.arm.configured(e.state.config)
    await e.arm._prepare(None, e.state, e.hmc, kind, memory)
    if fault == "candidate":
        e.state.artifacts.creation_memory["candidate_commit"] = "c" * 40
    elif fault == "connection":
        e.state.artifacts.creation_memory["hmc_identity"]["host"] = "foreign.test"
    elif fault == "invocation":
        e.state.creation_memory_invocation = "d" * 32
    elif fault == "grant":
        e.state.config = replace(
            e.state.config, creation_memory_fresh_delete_authorized=False
        )
    else:
        e.state.config = replace(
            e.state.config, creation_memory_primary_vios_name="changed"
        )
    with pytest.raises(ValueError):
        await e.arm._create(None, e.state, e.hmc, memory)
    assert not any(t.startswith("hmc_create_") for t, _ in e.calls)


@pytest.mark.asyncio
async def test_missing_current_policy_and_repeated_invocation_never_mutate(
    native_target,
):
    e = native_target
    e.state.schemas.pop("hmc_delete_lpar")
    await e.arm.exercise_creation_memory(None, e.state)
    assert not any(t.startswith("hmc_create_") for t, _ in e.calls)
    e.state.schemas["hmc_delete_lpar"] = {}
    await e.arm.exercise_creation_memory(None, e.state)
    before = deepcopy(e.calls)
    await e.arm.exercise_creation_memory(None, e.state)
    assert e.calls == before
    assert e.state.results[-1]["status"] == "SKIP"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["grant", "token", "system", "candidate", "invocation"]
)
async def test_fresh_delete_authority_rechecked_after_verified_oracle(
    native_target, fault
):
    e = native_target
    kind, memory = e.arm.configured(e.state.config)
    await e.arm._prepare(None, e.state, e.hmc, kind, memory)
    assert await e.arm._create(None, e.state, e.hmc, memory)
    j = e.state.artifacts.creation_memory
    j["outcome"] = "created-verified"
    if fault == "grant":
        e.state.config = replace(
            e.state.config, creation_memory_fresh_delete_authorized=False
        )
    elif fault == "token":
        e.fault = "foreign-token"
    elif fault == "system":
        e.state.config = replace(e.state.config, system_name=SECONDARY)
    elif fault == "candidate":
        j["candidate_commit"] = "f" * 40
    else:
        e.state.creation_memory_invocation = None
    with pytest.raises(ValueError):
        await e.arm._delete(None, e.state, e.hmc)
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)


@pytest.mark.asyncio
async def test_ame_factor_mismatch_cannot_trust_product_success(native_target):
    e = native_target
    e.state.config = replace(armed("ame-positive-vios"), system_name=SYSTEM)
    e.fault = "ame-mismatch"
    await e.arm.exercise_creation_memory(None, e.state)
    assert e.state.artifacts.creation_memory["outcome"] == "mismatch"
    assert not e.state.observations
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)


@pytest.mark.asyncio
async def test_incomplete_created_uuid_is_not_cleanup_authority(native_target):
    e = native_target
    kind, memory = e.arm.configured(e.state.config)
    await e.arm._prepare(None, e.state, e.hmc, kind, memory)
    assert await e.arm._create(None, e.state, e.hmc, memory)
    e.state.artifacts.creation_memory["outcome"] = "unavailable"
    with pytest.raises(ValueError, match="incomplete creation"):
        await e.arm._delete(None, e.state, e.hmc)
    assert not any(t.startswith("hmc_delete_") for t, _ in e.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        "<feed/>",
        feed([xml_entry(PRIMARY, "paging-a", "VirtualIOServer")]),
        feed([xml_entry(FRESH, "duplicate", "LogicalPartition")] * 2),
        f'<entry xmlns="{ATOM_NS}"><content/></entry>',
    ],
)
async def test_raw_partition_inventory_requires_complete_unique_typed_atom(
    native_target, raw
):
    e = native_target
    e.hmc._get = AsyncMock(return_value=raw)
    with pytest.raises(ValueError):
        await e.arm._feed(e.hmc, SYSTEM, "LogicalPartition")


@pytest.mark.asyncio
@pytest.mark.parametrize("controller", [False, True])
async def test_a_detail_reply_for_another_partition_is_refused(
    native_target, controller
):
    e = native_target
    other = xml_entry(PRIMARY, "other", "LogicalPartition")
    e.hmc._get = AsyncMock(return_value=feed([other]))
    journal = {"kind": "LogicalPartition", "system_uuid": SYSTEM, "uuid": FRESH}
    with pytest.raises(ValueError, match="identity differs"):
        if controller:
            await e.arm._oracle(e.hmc, journal, controller=True)
        else:
            await e.arm._feed(e.hmc, SYSTEM, "LogicalPartition", FRESH)


@pytest.mark.asyncio
async def test_direct_native_provider_href_is_independently_resolved(native_target):
    e = native_target
    e.fault = "direct-link"
    await e.arm.exercise_creation_memory(None, e.state)
    assert e.state.artifacts.creation_memory["phase"] == "complete"
    assert e.state.observations[0]["observation"]["result"] == "passed"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
@pytest.mark.parametrize("fault", [None, "partition", "system", "parent", "origin"])
async def test_saved_oracle_preserves_verified_uuid_spelling(monkeypatch, kind, fault):
    from live_test.arms import creation_memory as arm

    parent = "abcdefab-abcd-4abc-8abc-abcdefabcdef"
    system = "fedcbafe-fedc-4fed-8fed-fedcbafedcba"
    raw_parent, raw_system = parent.upper(), system.upper()
    inventory = SimpleNamespace(
        partition_uuid=raw_parent if fault != "partition" else PRIMARY,
        system_uuid=raw_system if fault != "system" else SECONDARY,
        partition_type=kind,
        profiles=[SimpleNamespace(name="default_profile", uuid=PROFILE)],
    )
    monkeypatch.setattr(
        arm.profiles, "list_partition_profiles", AsyncMock(return_value=inventory)
    )
    href_parent = PRIMARY if fault == "parent" else raw_parent
    host = "foreign.test" if fault == "origin" else "hmc.test"
    href = f"https://{host}:443/rest/api/uom/ManagedSystem/{raw_system}/{kind}/{href_parent}"
    raw = f"""<entry xmlns="{ATOM_NS}"><id>urn:uuid:{PROFILE}</id><content>
      <LogicalPartitionProfile xmlns="{UOM_NS}">
      <Metadata><Atom><AtomID>{PROFILE}</AtomID><AtomCreated>created</AtomCreated></Atom></Metadata>
      <AssociatedPartition href="{href}"/><ProfileName>default_profile</ProfileName>
      <SettingID>7</SettingID><ProfileMemory>
      <ActiveMemorySharingEnabled>false</ActiveMemorySharingEnabled>
      </ProfileMemory></LogicalPartitionProfile></content></entry>"""
    request = AsyncMock(return_value=httpx.Response(200, text=raw))
    hmc = SimpleNamespace(
        config=HMCConfig.from_mapping({"host": "hmc.test", "user": "test"}),
        _request_with_uuid_path_arguments=request,
    )
    journal = {
        "kind": kind,
        "system_uuid": system,
        "uuid": parent,
        "requested": {"mem_mode": "dedicated"},
    }
    if fault:
        with pytest.raises(
            ValueError, match="identity unavailable|different partition or HMC"
        ):
            await arm._oracle(hmc, journal, controller=False)
        if fault in {"partition", "system"}:
            request.assert_not_awaited()
    else:
        result = await arm._oracle(hmc, journal, controller=False)
        assert result == {
            "status": "verified",
            "observed": {"mem_mode": "false"},
            "unavailable": [],
        }
        assert request.await_args.args == (
            "GET",
            f"/rest/api/uom/{kind}/{raw_parent}/LogicalPartitionProfile/{PROFILE}",
        )
