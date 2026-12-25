"""Named lifecycle exercise, durable intent and independent read-only recovery proof."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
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
from resource_uuid_cases import INVALID_UUIDS, NON_STRING_UUIDS
from respelled_uuids import Respelled

from hmcpctl.documents.partition_profile import ProfilePatch
from hmcpctl.errors import HMCError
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
    return make_environment(monkeypatch, request.param)


def make_environment(monkeypatch, kind, create_xml=fresh_xml):
    service = NativeService(kind)
    service.parent["PartitionState"] = "not activated"
    service.hmc._http = AsyncMock(name="transport")
    service.hmc.__aenter__.return_value = service.hmc
    service.hmc.__aexit__.return_value = False
    monkeypatch.setattr(arm, "HMCClient", lambda *args, **kwargs: service.hmc)
    monkeypatch.setattr(
        domain, "run_hmc_command", AsyncMock(return_value="No results were found.\n")
    )
    state = runner.RunState(
        config=replace(config(), partition_profile_kind=kind),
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
        if tool == "hmc_save_current_partition_profile" and not args.get("overwrite"):
            service.terminal_xml = create_xml(args["name"])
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
                    "group": state.group,
                    "subtasks": [arm.SUBTASK],
                    "partial": False,
                },
                "hmc": hmc_identity(state.hmc_config),
                "config": asdict(state.config),
                "artifacts": asdict(state.artifacts),
                "results": state.results,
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
    with pytest.raises(ValueError, match="uncertain"):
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
        if service.kind == "LogicalPartition":
            service.terminal_xml = service.terminal_xml.replace(
                "COMPLETED_OK", "RUNNING"
            )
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


CORE = "partition-profiles-core"
RESULT = "test-results-partition-profiles-core.json"
OWNER = "[hmcpctl owner:hmcpctl created:2026-10-26]"


def core_environment(monkeypatch, create_xml=fresh_xml):
    service, state, saved = make_environment(
        monkeypatch, "LogicalPartition", create_xml
    )
    service.parent["Description"] = OWNER
    state.group = CORE
    state.config = replace(state.config, partition_profile_memory_mib=0)
    return service, state, saved


@pytest.mark.asyncio
async def test_core_only_saves_and_deletes_verified_uuid(monkeypatch):
    service, state, saved = core_environment(monkeypatch)
    invoke = state.call
    state.call = AsyncMock(side_effect=invoke)
    await arm.exercise_partition_profiles(None, state)
    journal = state.artifacts.partition_profile_lifecycle
    assert journal["group"] == CORE
    assert [s["stage"] for s in journal["steps"]] == ["create", "delete-scratch"]
    assert list(
        dict.fromkeys(
            v["partition_profile_lifecycle"]["phase"]
            for v in saved
            if v["partition_profile_lifecycle"]["phase"].startswith("pending:")
        )
    ) == ["pending:create", "pending:delete-scratch"]
    assert [c[0] for c in service.calls if c[0] != "GET"] == ["JOB", "DELETE"]
    assert set(service.docs) == {F, G}
    delete = state.call.await_args_list[-1].kwargs
    assert delete["profile_selector"] == journal["steps"][0]["outcome"]["profile_uuid"]
    assert delete["expected_etag"] == "saved"
    await arm.recover_document(state.hmc_config, document(state))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner", ["", OWNER + " " + OWNER, OWNER.replace(":hmcpctl", ":other")]
)
async def test_core_requires_positive_ownership(monkeypatch, owner):
    service, state, _ = core_environment(monkeypatch)
    service.parent["Description"] = owner
    with pytest.raises((ValueError, PermissionError)):
        await arm.exercise_partition_profiles(None, state)
    assert not [c for c in service.calls if c[0] != "GET"]


@pytest.mark.asyncio
async def test_core_rejects_stale_named_target(monkeypatch):
    service, state, _ = core_environment(monkeypatch)
    state.config = replace(state.config, partition_profile_target="authorized")
    service.hmc.list_logical_partitions = AsyncMock(
        return_value=[{"UUID": P, "Resource": {"PartitionName": "authorized"}}]
    )
    with pytest.raises(ValueError, match="authorized"):
        await arm.exercise_partition_profiles(None, state)
    assert not service.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["list", "read"])
@pytest.mark.parametrize("key", ["name", "setting_id", "etag"])
async def test_read_identity_before_write(monkeypatch, action, key):
    service, state, _ = core_environment(monkeypatch)
    invoke = state.call

    async def call(client, tool, **args):
        status, data = await invoke(client, tool, **args)
        if tool.startswith(f"hmc_{action}_"):
            row = data["profiles"][0] if action == "list" else data
            row[key] = "foreign"
        return status, data

    state.call = call
    with pytest.raises(ValueError, match="identity"):
        await arm.exercise_partition_profiles(None, state)
    assert not [c for c in service.calls if c[0] != "GET"]


def _change_scratch(service, fault):
    key = next(iter(set(service.docs) - {F, G}))
    if fault == "uuid":
        replacement = "77777777-7777-4777-8777-777777777777"
        service.docs[replacement] = service.docs.pop(key)
        service.etags[replacement] = service.etags.pop(key)
        field(service.docs[replacement], "Metadata/Atom/AtomID").text = replacement
    elif fault == "setting":
        field(service.docs[key], "SettingID").text = "replacement"
    elif fault == "etag":
        service.etags[key] = "newer"
    elif fault == "parent":
        field(service.docs[key], "AssociatedPartition").set(
            "href", f"https://hmc.test:443/rest/api/uom/LogicalPartition/{G}"
        )
    elif fault == "original":
        service.etags[F] = "changed"
    else:
        changes = {
            "default": {"DefaultProfileName": "source"},
            "sync": {"CurrentProfileSync": "On"},
            "owner": {"Description": ""},
        }
        service.parent.update(changes.get(fault, {}))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "uuid",
        "setting",
        "etag",
        "parent",
        "original",
        "default",
        "sync",
        "owner",
        "generic",
        "no-job",
        "wrong-name",
        "delete",
    ],
)
async def test_core_refuses_unsafe_cleanup_or_uncertain_result(monkeypatch, fault):
    service, state, _ = core_environment(monkeypatch)
    invoke = state.call
    original = arm.snapshot

    async def call(client, tool, **args):
        status, data = await invoke(client, tool, **args)
        if tool == "hmc_save_current_partition_profile":
            if fault in {"generic", "wrong-name"}:
                service.terminal_xml = (
                    None if fault == "generic" else fresh_xml("other")
                )
            if fault == "no-job":
                data["job"] = None
        return status, data

    async def snapshot(*a, **kw):
        if (
            state.artifacts.partition_profile_lifecycle.get("phase")
            == "confirmed:create"
        ):
            _change_scratch(service, fault)
        return await original(*a, **kw)

    if fault == "delete":
        service.delete_status = 202
    state.call = call
    monkeypatch.setattr(arm, "snapshot", snapshot)
    with pytest.raises((ValueError, PermissionError)):
        await arm.exercise_partition_profiles(None, state)
    assert len([c for c in service.calls if c[0] == "JOB"]) == 1
    assert len([c for c in service.calls if c[0] == "DELETE"]) == int(fault == "delete")
    assert not state.observations
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, document(state))


def test_standalone_refuses_storage_path(tmp_path):
    with pytest.raises(ValueError):
        runner._prepare_selection(
            None, arm.GROUP, str(tmp_path / "test-results-storage-core.json")
        )


def wrapper_run(patch, directory, candidate, kind=None):
    from contextlib import nullcontext

    import live_profiles
    import live_test_recovery
    from live_test import evidence

    service, state, _ = (
        make_environment(patch, kind) if kind else core_environment(patch)
    )
    patch.chdir(directory)
    patch.setenv("HMC_SCHEMA_VERSION", "V1_0")
    patch.setattr(runner.LiveTestConfig, "from_env_file", lambda: state.config)
    patch.setattr(evidence, "read_environment", lambda: ("V10R3M1060", "POWER10"))
    patch.setattr(evidence, "repository_root", lambda: candidate)
    patch.setattr(runner, "_bootstrap_config", lambda *_, **__: state.hmc_config)
    patch.setattr(runner, "served_client", nullcontext)
    patch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    patch.setattr(runner.RunState, "call", staticmethod(state.call))
    path = directory / ("test-results-partition-profiles.json" if kind else RESULT)

    def recover():
        return live_test_recovery.main(["--results", str(path)])

    return (
        service,
        path,
        lambda: live_profiles.main(["--partition-lifecycle" if kind else "--core"]),
        recover,
    )


async def release_profile_matrix(monkeypatch, matrix, root):
    import asyncio

    import live_test_evidence
    from live_test import evidence

    with monkeypatch.context() as patch:
        patch.setattr(matrix, "ROOT", root)
        service, path, run, recover = wrapper_run(patch, root.parent, root)
        assert await asyncio.to_thread(run) == 0
        assert await asyncio.to_thread(run) == 1
        assert set(service.docs) == {F, G}
        assert live_test_evidence.main([str(path)]) == 1
        assert await asyncio.to_thread(recover) == 0
        assert live_test_evidence.main([str(path)]) == 0
        value = matrix.generate_matrix(path, root)
        assert value["group"] == CORE
        assert [r["operation"] for r in value["observations"]] == [
            "lpar_profile." + a for a in ("list", "read", "save_current", "delete")
        ]
        assert P not in json.dumps(value)
        for target in (path, evidence.observations_path(str(path))):
            raw = target.read_bytes()
            target.write_bytes(raw + b" ")
            with pytest.raises(matrix.MatrixError):
                matrix.generate_matrix(path, root)
            target.write_bytes(raw)
        return value


@pytest.mark.parametrize("group", [arm.GROUP, CORE])
def test_empty_arm_fails(monkeypatch, tmp_path, group):
    import live_profiles

    wrapper_run(monkeypatch, tmp_path, None)
    monkeypatch.setitem(runner.SUBTASKS, 46, AsyncMock())
    assert (
        live_profiles.main(["--core" if group == CORE else "--partition-lifecycle"])
        == 1
    )


@pytest.mark.parametrize("suffix", ["", "-observations", "-recovery", "-st46-pending"])
def test_core_custody(monkeypatch, tmp_path, suffix):
    monkeypatch.chdir(tmp_path)
    path = Path(RESULT.replace(".json", suffix + ".json"))
    with pytest.raises(ValueError):
        runner._prepare_selection(None, "profiles", str(path))
    path.symlink_to("missing")
    with pytest.raises(ValueError):
        runner._prepare_selection(None, CORE, RESULT)


def test_publication_preserves_replaced_hold(tmp_path):
    from live_test import profile_evidence

    path = tmp_path / RESULT
    marker = path.with_name(path.stem + "-st46-pending.json")
    with (
        pytest.raises(ValueError, match="hold changed"),
        profile_evidence._publishing(path),
    ):
        marker.rename(tmp_path / "original")
        marker.write_text("replacement")
        marker.chmod(0o600)
    assert marker.read_text() == "replacement"


@pytest.mark.asyncio
async def test_repeated_default_job_stops_before_either_delete(environment):
    service, state, _ = environment
    original = service.hmc.submit_job.side_effect

    def repeated_job(path, payload):
        if service.job_number == 3:
            service.job_number -= 1
        return original(path, payload)

    service.hmc.submit_job.side_effect = repeated_job
    with pytest.raises(ValueError, match="job identity repeated"):
        await arm.exercise_partition_profiles(None, state)
    assert not [c for c in service.calls if c[0] == "DELETE"]
    assert not state.observations
    assert (
        state.artifacts.partition_profile_lifecycle["phase"]
        == "pending:default-original"
    )
    with pytest.raises(ValueError):
        await arm.recover_document(state.hmc_config, document(state))


@pytest.mark.parametrize("fault", ["kind", "writers", ""])
def test_explicit_core_preflight_status(monkeypatch, tmp_path, fault, capsys):
    import live_test_preflight

    service, _, _, _ = wrapper_run(monkeypatch, tmp_path, tmp_path)
    settings = replace(
        config(),
        partition_profile_kind="VirtualIOServer"
        if fault == "kind"
        else "LogicalPartition",
        partition_profile_writer_window=fault != "writers",
        protected_lpar_names=("keep-R1",),
    )
    monkeypatch.setattr(runner.LiveTestConfig, "from_env_file", lambda: settings)
    result = live_test_preflight.main(["--group", CORE, "--skip-hardware"])
    assert result == int(bool(fault))
    assert "HMC_SCHEMA_VERSION=set — required" in capsys.readouterr().out
    assert not service.calls


def test_missing_emission_fails_wrapper(monkeypatch, tmp_path, capsys):
    from live_test import evidence

    _, _, run, recover = wrapper_run(monkeypatch, tmp_path, tmp_path)
    monkeypatch.setattr(evidence, "emit_observations", lambda *_: False)
    assert run() == 1
    assert recover() == 2
    assert "manual read-only reconciliation" in capsys.readouterr().err


@pytest.mark.parametrize("kind", [None, "LogicalPartition"])
@pytest.mark.parametrize("fault", ["environment", "schema", "placeholder"])
def test_observation_configuration_precedes_st46(
    monkeypatch, tmp_path, kind, fault, capsys
):
    import live_test_preflight
    from live_test import evidence

    service, _, run, _ = wrapper_run(monkeypatch, tmp_path, tmp_path, kind)
    if fault == "environment":
        monkeypatch.setattr(evidence, "read_environment", lambda: None)
    else:
        monkeypatch.setenv(
            "HMC_SCHEMA_VERSION", "(not set)" if fault == "placeholder" else "invalid"
        )
    assert run() == 1
    assert not service.calls
    group = arm.GROUP if kind else CORE
    assert live_test_preflight.main(["--group", group, "--skip-hardware"]) == 1
    assert "ST46 observations" in capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("core", [True, False])
async def test_bound_three_field_create_is_standalone_only(monkeypatch, core):
    def three_fields(name):
        extra = "".join(
            f"<JobParameter><ParameterName>{key}</ParameterName><ParameterValue/></JobParameter>"
            for key in ("result", "detailedStatus")
        )
        return fresh_xml(name).replace("</Results>", extra + "</Results>")

    service, state, _ = (
        core_environment(monkeypatch, three_fields)
        if core
        else make_environment(monkeypatch, "LogicalPartition", three_fields)
    )
    if core:
        with pytest.raises(ValueError, match="fresh profile job"):
            await arm.exercise_partition_profiles(None, state)
        assert not [c for c in service.calls if c[0] == "DELETE"]
        return
    await arm.exercise_partition_profiles(None, state)
    doc = document(state)
    assert len(service.jobs) == 4
    assert set(service.docs) == {F, G}
    await arm.recover_document(state.hmc_config, doc)
    original = service.terminal_xml
    for old, new in (
        ("SaveCurrentConfig", "Other"),
        (state.artifacts.partition_profile_lifecycle["name"], "wrong"),
        ("<ParameterValue/>", '<ParameterValue errorData="failed"/>'),
        ("<TargetUuid>", "<TargetUuid>other"),
        ("<JobID>", "<JobID>other"),
        ("<ParameterValue/>", "<ParameterValue>failed</ParameterValue>"),
        (">0<", ">9<"),
    ):
        service.terminal_xml = original.replace(old, new)
        assert service.terminal_xml != original
        with pytest.raises((ValueError, HMCError)):
            await arm.recover_document(state.hmc_config, doc)


def respell(service, state):
    """Change the case of every UUID the HMC sends, at each session and tool call."""
    spelling = Respelled()

    def reply(value):
        if isinstance(value, httpx.Response):
            etag = {k: v for k, v in value.headers.items() if k == "etag"}
            return httpx.Response(
                value.status_code,
                text=spelling.reply(value.text),
                headers=etag,
                request=value._request,
            )
        return spelling.reply(value)

    def wrap(original):
        async def call(*args, **kwargs):
            args, kwargs = spelling.request(args), spelling.request(kwargs)
            return reply(await original(*args, **kwargs))

        return call

    calls = [n for n in dir(service.hmc) if not n.startswith("__")]
    for name in (n for n in calls if isinstance(getattr(service.hmc, n), AsyncMock)):
        setattr(
            service.hmc, name, AsyncMock(side_effect=wrap(getattr(service.hmc, name)))
        )

    async def enter(*_args):
        spelling.turn += 1
        return service.hmc

    service.hmc.__aenter__.side_effect = enter
    invoke = state.call

    async def call(client, tool, **args):
        spelling.turn += 1
        return await invoke(client, tool, **args)

    state.call = call
    state.config = replace(
        state.config,
        system_name=spelling.reply(S).upper(),
        partition_profile_target=spelling.reply(P).upper(),
    )
    return spelling


@pytest.fixture(params=["LogicalPartition", "VirtualIOServer", CORE])
def respelled(monkeypatch, request):
    if request.param == CORE:
        service, state, _ = core_environment(monkeypatch)
    else:
        service, state, _ = make_environment(monkeypatch, request.param)
    return service, state, respell(service, state)


@pytest.mark.asyncio
async def test_run_and_recovery_survive_case_changes_between_replies(respelled):
    service, state, spelling = respelled
    await arm.exercise_partition_profiles(None, state)
    journal = state.artifacts.partition_profile_lifecycle
    assert journal["phase"] == "complete"
    assert set(service.docs) == {F, G}
    # Saved values keep the spelling of the reply they came from.
    assert journal["before"]["partition"] != journal["before"]["partition"].lower()
    for _ in spelling.cases:
        spelling.turn += 1
        await arm.recover_document(state.hmc_config, document(state))


OTHER = "fedcba98-7654-4321-8fed-cba987654321"
BAD = [*INVALID_UUIDS, *NON_STRING_UUIDS, OTHER]


@pytest.fixture
def completed(monkeypatch):
    """A finished core run in letters, with the snapshot taken after its save."""
    service, state, _ = core_environment(monkeypatch)
    snapshots, take = [], arm.snapshot

    async def keep(*args, **kwargs):
        snapshots.append(await take(*args, **kwargs))
        return deepcopy(snapshots[-1])

    monkeypatch.setattr(arm, "snapshot", keep)
    respell(service, state)

    async def run():
        await arm.exercise_partition_profiles(None, state)
        doc = document(state)
        return state, doc, doc["artifacts"]["partition_profile_lifecycle"], snapshots[2]

    return run


def same_only(check, original, keys, match=None):
    """*check* accepts each key's UUID in another case and refuses anything else."""
    for key in keys:
        assert original[key].swapcase() != original[key]
        check(dict(original, **{key: original[key].swapcase()}))
        for value in BAD:
            with pytest.raises(ValueError, match=match):
                check(dict(original, **{key: value}))


def rows(profiles, name):
    return next(row for row in profiles if row["name"] == name)


def renamed(row, uuid):
    """The same profile row with another UUID everywhere, also in its XML."""
    return json.loads(json.dumps(row).replace(row["uuid"], uuid))


@pytest.mark.asyncio
async def test_baseline_matches_target_and_profiles_in_any_case_only(completed):
    _, _, journal, after = await completed()
    before, name = journal["before"], journal["name"]

    def check(current, owned=(name,)):
        arm._baseline(before, current, set(owned), "other")

    same_only(check, after, ("system", "partition"), "original identity")
    source, rest = after["profiles"][0], after["profiles"][1:]
    assert source["name"] == "source"
    same_only(lambda row: check(dict(after, profiles=[row, *rest])), source, ["uuid"])
    twin = dict(source, uuid=source["uuid"].swapcase())
    for profiles, match in (
        (rest, "missing or changed"),
        ([source, twin, *rest], "ambiguous"),
    ):
        with pytest.raises(ValueError, match=match):
            check(dict(after, profiles=profiles))
    with pytest.raises(ValueError, match="scratch profile"):
        check(after, owned=())
    for old in (f"AtomID>{source['uuid']}", f"Partition/{after['partition']}"):
        assert old in source["raw"]
        raw = source["raw"].replace(old, old[:-36] + OTHER)
        with pytest.raises(ValueError, match="content/identity"):
            check(dict(after, profiles=[dict(source, raw=raw), *rest]))


@pytest.mark.asyncio
async def test_core_delete_sends_the_saved_spelling_of_the_same_profile(completed):
    _, _, journal, after = await completed()
    name, saved = journal["name"], journal["created"]
    row = rows(after["profiles"], name)
    swapped = {"profiles": [renamed(row, row["uuid"].swapcase())]}
    assert arm._delete_uuid(journal, swapped, name) == saved["uuid"]
    with pytest.raises(ValueError, match="profile changed"):
        arm._delete_uuid(journal, {"profiles": [renamed(row, OTHER)]}, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
async def test_each_later_write_needs_the_profile_the_run_created(monkeypatch, kind):
    service, state, _ = make_environment(monkeypatch, kind)
    respell(service, state)
    await arm.exercise_partition_profiles(None, state)
    journal = state.artifacts.partition_profile_lifecycle
    steps, take = journal["steps"], await arm.snapshot(state.hmc_config, state.config)
    created, copied = steps[0]["outcome"]["profile_uuid"], journal["recovery"]["uuid"]
    source = next(iter(take["profiles"]))
    for stage, name, uuid in (
        *((s, journal["name"], created) for s in arm.STAGES[1:4] + arm.STAGES[5:6]),
        ("delete-recovery", journal["recovery"]["name"], copied),
    ):

        def request(row, stage=stage):
            current = dict(take, profiles=[row])
            return arm._request(state.config, journal, current, stage)

        row = dict(source, name=name, uuid=uuid)
        same_only(request, row, ["uuid"], "not the profile this run created")


@pytest.mark.asyncio
async def test_results_must_name_the_same_resources(completed):
    _, _, journal, after = await completed()
    before, name = journal["before"], journal["name"]
    saved, deleted = (step["outcome"] for step in journal["steps"])
    keys = ("system_uuid", "partition_uuid", "profile_uuid")

    def check(outcome, current=after):
        arm._check_fresh_save(before, current, name, outcome)

    same_only(check, saved, keys, "one fresh scratch profile")
    old = before["profiles"][0]["uuid"].swapcase()
    for uuids, outcome in (
        ([old], dict(saved, profile_uuid=old)),
        ([saved["profile_uuid"]] * 2, saved),
        ([], saved),
    ):
        current = {"profiles": [{"name": name, "uuid": uuid} for uuid in uuids]}
        with pytest.raises(ValueError, match="one fresh scratch profile"):
            check(outcome, current)
    same_only(
        lambda outcome: arm._check_stage(journal, "delete-scratch", outcome, set()),
        deleted,
        keys,
        "does not match",
    )

    first, *rest = before["profiles"]
    listed = {
        "system_uuid": before["system"],
        "partition_uuid": before["partition"],
        "partition_type": before["kind"],
        "profiles": before["profiles"],
    }
    same_only(
        lambda data: arm.check_read(before, "list", data),
        listed,
        keys[:2],
        "identity differs",
    )
    same_only(lambda row: arm.check_read(before, "read", row), first, ["uuid"])
    same_only(
        lambda row: arm.check_read(before, "list", dict(listed, profiles=[row, *rest])),
        first,
        ["uuid"],
    )


@pytest.mark.asyncio
async def test_recovery_checks_each_saved_profile_uuid(completed):
    state, doc, journal, _ = await completed()
    for row in (journal["created"], *journal["before"]["profiles"]):
        saved = row["uuid"]
        row["uuid"] = saved.swapcase()
        await arm.recover_document(state.hmc_config, doc)
        for value in (v for v in BAD if not isinstance(v, bytes)):
            row["uuid"] = value
            with pytest.raises(ValueError, match="saved profile"):
                await arm.recover_document(state.hmc_config, doc)
        row["uuid"] = saved


@pytest.mark.asyncio
async def test_retained_copy_matches_its_source_in_any_case_only(monkeypatch):
    service, state, _ = make_environment(monkeypatch, "LogicalPartition")
    respell(service, state)
    await arm.exercise_partition_profiles(None, state)
    doc = document(state)
    journal = doc["artifacts"]["partition_profile_lifecycle"]
    outcome, original = (
        {"recovery_profile": journal["recovery"]},
        journal["copy_witness"],
    )
    parent = original.split("/rest/api/uom/LogicalPartition/")[1][:36]

    def check(uuid):
        raw = journal["copy_witness"] = original.replace(parent, uuid)
        after = {"profiles": [{"name": journal["recovery"]["name"], "raw": raw}]}
        arm._check_copy(dict(journal), after, outcome, set())

    check(parent.swapcase())
    await arm.recover_document(state.hmc_config, doc)
    with pytest.raises(ValueError, match="witness equality"):
        check(OTHER)
    with pytest.raises(ValueError, match="retained recovery witness"):
        await arm.recover_document(state.hmc_config, doc)


@pytest.mark.parametrize(
    "selector,uuid,name,expected",
    [
        (OTHER.upper(), OTHER, "partition", True),
        (OTHER, F, OTHER, False),
        ("partition", OTHER, "partition", True),
        ("Partition", OTHER, "partition", False),
        (OTHER, None, OTHER, False),
    ],
)
def test_a_uuid_selector_never_matches_a_name(selector, uuid, name, expected):
    assert arm._matches(selector, uuid, name) is expected
