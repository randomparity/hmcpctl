"""Named lifecycle exercise, durable intent and independent read-only recovery proof."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from lpar.test_partition_profile_operations import (
    F,
    G,
    NativeService,
    P,
    S,
    conflicting_profile,
    fresh_xml,
)
from lpar.test_partition_profiles import field

from hmcpctl.documents.partition_profile import ProfilePatch
from hmcpctl.operations.lpar.profiles import core as domain

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import runner
from live_test.arms import partition_profiles as arm
from live_test.config import hmc_identity


def config():
    return runner.LiveTestConfig(
        system_name=S,
        partition_profile_target=P,
        partition_profile_kind="LogicalPartition",
        partition_profile_writer_window=True,
        partition_profile_memory_mib=512,
    )


@pytest.fixture(params=["LogicalPartition", "VirtualIOServer"])
def environment(monkeypatch, request):
    service = NativeService(request.param)
    service.parent["PartitionState"] = "not activated"
    service.hmc.__aenter__.return_value = service.hmc
    service.hmc.__aexit__.return_value = False
    monkeypatch.setattr(arm, "HMCClient", lambda *args, **kwargs: service.hmc)
    monkeypatch.setattr(
        domain, "run_hmc_command", AsyncMock(return_value="No results were found.\n")
    )
    state = runner.RunState(
        config=replace(config(), partition_profile_kind=request.param),
        group=arm.GROUP,
        hmc_config=service.hmc.config,
    )
    saved = []
    state.checkpoint = lambda: saved.append(deepcopy(asdict(state.artifacts)))

    async def call(_client, tool, **args):
        functions = {
            "hmc_list_partition_profiles": domain.list_partition_profiles,
            "hmc_read_partition_profile": domain.read_partition_profile,
            "hmc_update_partition_profile": domain.update_partition_profile,
            "hmc_save_current_partition_profile": domain.save_current_partition_profile,
            "hmc_set_default_partition_profile": domain.set_default_partition_profile,
            "hmc_delete_partition_profile": domain.delete_partition_profile,
        }
        tool = tool.replace("vios_partition_profile", "partition_profile")
        if "vios_name_or_uuid" in args:
            args["lpar_name_or_uuid"] = args.pop("vios_name_or_uuid")
            args["partition_type"] = "VirtualIOServer"
        args.pop("profile", None)
        if tool == "hmc_save_current_partition_profile":
            args["overwrite"] = domain.profile_overwrite(
                args.pop("overwrite", False),
                args.pop("expected_etag", None),
                args.pop("recovery_profile_selector", None),
            )
        if "patch" in args:
            args["patch"] = ProfilePatch.model_validate(args["patch"])
        try:
            result = await functions[tool](service.hmc, **args)
            return "PASS", asdict(result)
        except (ValueError, TypeError, PermissionError) as error:
            return "FAIL", str(error)

    state.call = call
    return service, state, saved


def document(state):
    return json.loads(
        json.dumps(
            {
                "run": {
                    "group": arm.GROUP,
                    "subtasks": [arm.SUBTASK],
                    "partial": False,
                },
                "hmc": hmc_identity(state.hmc_config),
                "config": asdict(state.config),
                "artifacts": asdict(state.artifacts),
            }
        )
    )


@pytest.mark.asyncio
async def test_finite_profile_arm_restores_originals_and_independent_proof_requeries(
    environment,
):
    service, state, saved = environment
    await arm.exercise_partition_profiles(None, state)
    journal = state.artifacts.partition_profile_lifecycle
    assert journal["phase"] == "complete"
    assert [s["stage"] for s in journal["steps"]] == list(arm.STAGES)
    assert (
        set(service.docs) == {F, G} and service.parent["DefaultProfileName"] == "other"
    )
    assert (
        len([c for c in service.calls if c[0] in {"POST", "PUT", "DELETE", "JOB"}]) == 8
    )
    pending = [v["partition_profile_lifecycle"]["phase"] for v in saved]
    for stage in arm.STAGES:
        assert "pending:" + stage in pending
    assert len(state.observations) == 6
    if state.config.partition_profile_kind == "LogicalPartition":
        (save,) = [
            r
            for r in state.results
            if r["tool"] == "hmc_save_current_partition_profile"
        ]
        assert save["data"] == journal["steps"][0]["outcome"]
        (proof,) = [
            r["observation"]
            for r in state.observations
            if r["operation"] == "lpar_profile.save_current"
        ]
        assert set(proof["assertions"]) == {
            "original-baseline-restored",
            "fresh-profile-saved",
        }
    assert len(journal["steps"][0]["outcome"]["profile_name"]) <= 31
    service.hmc.get_job_entry.reset_mock()
    service.hmc._request.reset_mock()
    await arm.recover_document(state.hmc_config, document(state))
    reads = service.hmc.get_job_entry.await_count
    if service.kind == "LogicalPartition":
        reads += service.hmc._request.await_count
    assert reads == 4


@pytest.mark.asyncio
async def test_failed_patch_stops_without_cleanup_or_later_mutation(environment):
    service, state, _ = environment
    service.post_status = 500
    await arm.exercise_partition_profiles(None, state)
    journal = state.artifacts.partition_profile_lifecycle
    assert journal["phase"] != "complete"
    assert len([c for c in service.calls if c[0] == "JOB"]) == 1
    assert not [c for c in service.calls if c[0] in {"PUT", "DELETE"}]
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, document(state))
    assert not state.observations


@pytest.mark.asyncio
async def test_checkpoint_failure_prevents_first_effect(environment):
    service, state, _ = environment
    state.checkpoint = lambda: (_ for _ in ()).throw(OSError("checkpoint refused"))
    with pytest.raises(OSError):
        await arm.exercise_partition_profiles(None, state)
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["original", "job", "partial", "identity"])
async def test_independent_proof_does_not_trust_saved_success_flags(environment, fault):
    service, state, _ = environment
    await arm.exercise_partition_profiles(None, state)
    doc = document(state)
    if fault == "original":
        field(service.docs[F], "ProfileMemory/DesiredMemory").text = "999"
    elif fault == "job":
        next(iter(service.jobs.values()))["Resource"]["Status"] = "RUNNING"
    elif fault == "partial":
        doc["run"]["partial"] = True
    else:
        doc["hmc"] = {"host": "different-target"}
    with pytest.raises((ValueError, TypeError)):
        await arm.recover_document(state.hmc_config, doc)


@pytest.mark.asyncio
async def test_arm_requires_explicit_group_config_and_checkpoint_before_io(environment):
    service, state, _ = environment
    state.group = "all"
    await arm.exercise_partition_profiles(None, state)
    assert not service.calls
    state.group = arm.GROUP
    state.checkpoint = None
    with pytest.raises(ValueError):
        await arm.exercise_partition_profiles(None, state)
    assert not service.calls
    with pytest.raises(ValueError):
        arm.configured(runner.LiveTestConfig())


@pytest.mark.asyncio
async def test_arm_refuses_noop_patch_and_retains_created_profile(environment):
    service, state, _ = environment
    state.config = replace(state.config, partition_profile_memory_mib=1024)
    with pytest.raises(ValueError, match="no-op"):
        await arm.exercise_partition_profiles(None, state)
    assert len([c for c in service.calls if c[0] == "JOB"]) == 1
    assert not [c for c in service.calls if c[0] in {"POST", "PUT", "DELETE"}]
    assert not state.observations


@pytest.mark.asyncio
async def test_arm_refuses_foreign_product_list_before_effects(environment):
    service, state, _ = environment
    state.call = AsyncMock(return_value=("PASS", {"partition_uuid": "foreign"}))
    with pytest.raises(ValueError, match="identity differs"):
        await arm.exercise_partition_profiles(None, state)
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_inactive_admission_accepts_the_captured_native_state(environment):
    from hmcpctl.client.client_parse import parse_hmc_feed

    service, state, _ = environment
    capture = json.loads(
        (
            Path(__file__).parent
            / "fixtures/live"
            / (
                "rest-vios-create.json"
                if state.config.partition_profile_kind == "VirtualIOServer"
                else "rest-lpar-create-ok.json"
            )
        ).read_text()
    )
    resource = parse_hmc_feed(capture["body"], "/rest/api/uom/LogicalPartition")[0][
        "Resource"
    ]
    service.parent["PartitionState"] = resource["PartitionState"]
    result = await arm.snapshot(state.hmc_config, state.config)
    assert result["partition"] == P


@pytest.mark.asyncio
@pytest.mark.parametrize("state_value", ["Not Activated", "running", None, "unknown"])
async def test_live_arm_refuses_unknown_or_active_partition_state(
    environment, state_value
):
    service, state, _ = environment
    service.parent["PartitionState"] = state_value
    error = TypeError if state_value is None else ValueError
    message = "scalar is unavailable" if state_value is None else "inactive unprotected"
    with pytest.raises(error, match=message):
        await arm.snapshot(state.hmc_config, state.config)
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", ["LogicalPartition"], indirect=True)
async def test_captured_create_recovery(environment):
    service, state, _ = environment
    await arm.exercise_partition_profiles(None, state)
    doc = document(state)
    journal = doc["artifacts"]["partition_profile_lifecycle"]
    service.terminal_xml = fresh_xml(journal["name"])
    from hmcpctl.client.client_parse import parse_hmc_feed

    service.jobs["job-1"] = parse_hmc_feed(service.terminal_xml, "job")[0]
    await arm.recover_document(state.hmc_config, doc)
    for key in (
        "partition_uuid",
        "profile_name",
        "profile_uuid",
        "before_etag",
        "return_code",
    ):
        bad = deepcopy(doc)
        bad["artifacts"]["partition_profile_lifecycle"]["steps"][0]["outcome"][key] = (
            "wrong"
        )
        with pytest.raises(ValueError):
            await arm.recover_document(state.hmc_config, bad)
    bad = deepcopy(doc)
    bad["artifacts"]["partition_profile_lifecycle"]["steps"][0]["outcome"]["job"][
        "error"
    ] = "failed"
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, bad)
    bad = deepcopy(doc)
    damaged = bad["artifacts"]["partition_profile_lifecycle"]
    uuid = damaged["steps"][0]["outcome"]["profile_uuid"]
    damaged["copy_source"] = damaged["copy_source"].replace(
        "AtomID>" + uuid + "<", "AtomID>" + F + "<"
    )
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, bad)
    path = f"/rest/api/uom/LogicalPartition/{P}/LogicalPartitionProfile/{F}"
    for extra in (
        f'<link rel="SELF" href="{path}"/>',
        f"<entry><id>urn:uuid:{F}</id></entry>",
    ):
        bad = deepcopy(doc)
        damaged = bad["artifacts"]["partition_profile_lifecycle"]
        damaged["copy_source"] = damaged["copy_source"].replace(
            "<content>", extra + "<content>"
        )
        with pytest.raises(ValueError):
            await arm.recover_document(state.hmc_config, bad)
    bad = deepcopy(doc)
    damaged = bad["artifacts"]["partition_profile_lifecycle"]
    for key in ("copy_source", "copy_witness"):
        damaged[key] = conflicting_profile(damaged[key], "mixed")
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, bad)
    for ident in ("job-2", "job-3", "job-4"):
        original = service.jobs[ident]
        service.jobs[ident] = parse_hmc_feed(
            service.terminal_xml.replace("job-1", ident), "job"
        )[0]
        with pytest.raises(ValueError):
            await arm.recover_document(state.hmc_config, doc)
        service.jobs[ident] = original
