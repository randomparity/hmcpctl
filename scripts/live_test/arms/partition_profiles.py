"""Finite saved-profile lifecycle and independent read-only recovery confirmation."""

from __future__ import annotations

import asyncio
import json
import secrets
from copy import deepcopy
from dataclasses import replace
from typing import Any
from xml.etree.ElementTree import tostring

from defusedxml.ElementTree import fromstring

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_profiles import (
    NativeProfile,
    _profile_entry,
    _profile_fields,
    _validate_parent,
    require_fresh_profile,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.partition_profile import (
    ProfilePatch,
    _parse_profile_document,
    apply_profile_patch,
    compare_profiles,
    parse_profile,
)
from hmcpctl.operations.lpar.ownership import parse_lpar_ownership_owner
from hmcpctl.operations.lpar.profiles import core as domain
from hmcpctl.resource_identity import is_uuid

from ..config import decode_saved_config, hmc_identity
from ..observation import Assertion
from ..results import comparable_xml, same_resource

SUBTASK = 46
GROUP = "partition-profiles"
CORE_GROUP = "partition-profiles-core"
CORE_RESULT = f"test-results-{CORE_GROUP}.json"
CORE_STAGES = ("create", "delete-scratch")
PREFIX = "hmcpctl-live-partprof-"
SCENARIO = "st46-partition-profile-lifecycle"
STAGES = (
    "create",
    "patch",
    "overwrite",
    "default-scratch",
    "default-original",
    "delete-scratch",
    "delete-recovery",
)


def boundary(config):
    return (
        f"{CORE_GROUP}: ST46 only on system {config.system_name}, "
        f"exclusive writer for owned inactive disposable LPAR {config.partition_profile_target}, "
        "two writes maximum: one fresh random save and guarded deletion of that profile only, "
        "no patch, overwrite, copy, default change, activation or retry"
    )


def configured(config, *, core=False):
    if (
        not isinstance(config.partition_profile_target, str)
        or not config.partition_profile_target.strip()
    ):
        raise ValueError("partition-profiles requires an explicit disposable partition")
    if config.partition_profile_kind not in {"LogicalPartition", "VirtualIOServer"}:
        raise ValueError("partition-profiles requires a recognized partition kind")
    if config.partition_profile_writer_window is not True:
        raise ValueError("partition-profiles requires coordinated exclusive writers")
    if core:
        if config.partition_profile_kind != "LogicalPartition":
            raise ValueError("select an owned inactive disposable LogicalPartition")
        return
    if (
        type(config.partition_profile_memory_mib) is not int
        or config.partition_profile_memory_mib <= 0
    ):
        raise ValueError("partition-profiles requires positive patch memory")


def _matches(selector, uuid, name):
    if is_uuid(selector):
        return same_resource(uuid, selector)
    return selector == name


def _check_target(hmc_config, config, target, *, core):
    if not (
        _matches(config.system_name, target.system, target.cli)
        and _matches(config.partition_profile_target, target.uuid, target.name)
    ):
        raise ValueError("ST46 resolved target differs from authorized selection")
    description = domain._text(target.resource.get("Description"))
    if not core and "[hmcpctl" not in description:
        return
    if (
        core and (not description.isprintable() or description.count("[hmcpctl") != 1)
    ) or parse_lpar_ownership_owner(description) != (hmc_config.agent_id or "hmcpctl"):
        raise ValueError("ST46 requires a matching ownership stamp")


async def snapshot(hmc_config, config, *, core=False):
    configured(config, core=core)
    pinned = hmc_config.model_copy(update={"port": hmc_config.port})
    async with asyncio.timeout(300), HMCClient(pinned) as hmc:
        target = await domain._target(
            hmc,
            config.system_name,
            config.partition_profile_target,
            config.partition_profile_kind,
            True,
        )
        if (
            domain._text(target.resource.get("PartitionState")) != "not activated"
            or target.name in config.protected_lpar_names
        ):
            raise ValueError(
                "partition-profiles requires an inactive unprotected target"
            )
        _check_target(hmc_config, config, target, core=core)
        if domain._text(target.resource.get("CurrentProfileSync")) not in {
            "Disabled",
            "Suspended",
        }:
            raise ValueError(
                "partition-profiles requires disabled profile synchronization"
            )
        await domain._empty_system_profiles(hmc, target)
        profiles = await domain._inventory(hmc, target)
        for name in ("DefaultProfileName", "LastActivatedProfile"):
            domain._choose(profiles, domain._text(target.resource.get(name)))
        if any(not p.etag for p in profiles):
            raise ValueError(
                "partition-profiles requires complete original profile ETags"
            )
        if not core:
            default = domain._choose(
                profiles, domain._text(target.resource.get("DefaultProfileName"))
            )
            apply_profile_patch(
                default.element,
                ProfilePatch(desired_memory=config.partition_profile_memory_mib),
            )
        result = {
            "system": target.system,
            "system_name": target.cli,
            "partition": target.uuid,
            "kind": target.kind,
            "resource": domain._partition_snapshot(target.resource),
            "profiles": [
                {
                    "uuid": p.uuid,
                    "name": p.name,
                    "setting_id": p.setting_id,
                    "etag": p.etag,
                    "raw": p.raw,
                }
                for p in profiles
            ],
        }
        if len(json.dumps(result).encode()) > domain.LIMIT:
            raise ValueError("partition-profile baseline exceeds bound")
        return result


def _native(row, source=None):
    return NativeProfile(
        row["uuid"],
        row["name"],
        row["setting_id"],
        row["etag"],
        parse_profile(row["raw"]) if source is None else source,
        row["raw"],
        {},
    )


def _require_same_profile(before, after):
    """Compare two saved rows, ignoring letter case in the UUIDs of their XML."""
    left, right = (
        replace(
            _native(row),
            raw=tostring(comparable_xml(fromstring(row["raw"])), encoding="unicode"),
        )
        for row in (before, after)
    )
    require_fresh_profile(left, right)


def _same_copy(journal):
    return compare_profiles(
        comparable_xml(parse_profile(journal["copy_source"])),
        comparable_xml(parse_profile(journal["copy_witness"])),
        recovery=True,
    )


def _differs(found, expected):
    """Whether any expected field differs; UUID fields ignore letter case."""
    return any(
        not same_resource(found.get(key), value)
        if key.endswith("_uuid")
        else found.get(key) != value
        for key, value in expected.items()
    )


def _baseline(before, current, owned, default):
    expected = dict(before["resource"], DefaultProfileName=default)
    if (
        any(not same_resource(current[k], before[k]) for k in ("system", "partition"))
        or any(before[k] != current[k] for k in ("system_name", "kind"))
        or current["resource"] != expected
    ):
        raise ValueError(
            "partition original identity/current/default/sync baseline changed"
        )
    old = {resource_uuid_key(p["uuid"]): p for p in before["profiles"]}
    new = {resource_uuid_key(p["uuid"]): p for p in current["profiles"]}
    if len(old) != len(before["profiles"]) or len(new) != len(current["profiles"]):
        raise ValueError("ambiguous profile list")
    for key, row in old.items():
        if key not in new or any(row[k] != new[key][k] for k in ("name", "setting_id")):
            raise ValueError("original profile missing or changed")
        _require_same_profile(row, new[key])
    if {p["name"] for key, p in new.items() if key not in old} != set(owned):
        raise ValueError("unexpected or missing scratch profile")


def successful(outcome):
    return (
        isinstance(outcome, dict)
        and outcome.get("execution") == "completed"
        and outcome.get("requested_change") == "verified"
        and outcome.get("preservation") in {"verified", "not-applicable"}
        and not outcome.get("error")
        and (
            outcome.get("preservation") != "verified"
            or outcome.get("comparison_complete") is True
        )
        and (
            outcome.get("recovery_profile") is None
            or outcome.get("recovery_verified") is True
        )
    )


def _require_created(journal, current, name):
    created = {journal["name"]: journal["steps"][0]["outcome"]["profile_uuid"]}
    if "recovery" in journal:
        created[journal["recovery"]["name"]] = journal["recovery"]["uuid"]
    found = next(p["uuid"] for p in current["profiles"] if p["name"] == name)
    if not same_resource(found, created[name]):
        raise ValueError(f"{name} is not the profile this run created")


def _delete_uuid(journal, current, name):
    saved = journal["created"]
    selected = next(p for p in current["profiles"] if p["name"] == name)
    _require_same_profile(saved, selected)
    if selected["setting_id"] != saved["setting_id"]:
        raise ValueError("scratch profile setting changed")
    return saved["uuid"]


def _request(config, journal, current, stage):
    suffix = (
        "vios_partition_profile"
        if config.partition_profile_kind == "VirtualIOServer"
        else "partition_profile"
    )
    args = {
        "system_name_or_uuid": current["system"],
        (
            "vios_name_or_uuid"
            if config.partition_profile_kind == "VirtualIOServer"
            else "lpar_name_or_uuid"
        ): current["partition"],
    }
    action = {
        "create": "save_current",
        "patch": "update",
        "overwrite": "save_current",
        "default-scratch": "set_default",
        "default-original": "set_default",
        "delete-scratch": "delete",
        "delete-recovery": "delete",
    }[stage]
    args["exclusive_writer_window"] = True
    name = journal["name"]
    if stage == "delete-recovery":
        name = journal["recovery"]["name"]
    if stage == "default-original":
        name = journal["before"]["resource"]["DefaultProfileName"]
    if stage not in {"create", "default-original"}:
        _require_created(journal, current, name)
    if action == "save_current":
        args["name"] = name
        args["overwrite"] = stage == "overwrite"
    else:
        args["profile_selector"] = name
    if stage in {"patch", "overwrite", "delete-scratch", "delete-recovery"}:
        args["expected_etag"] = next(
            p["etag"] for p in current["profiles"] if p["name"] == name
        )
    if stage == "delete-scratch" and journal["group"] == CORE_GROUP:
        args["profile_selector"] = _delete_uuid(journal, current, name)
    if stage == "patch":
        args["patch"] = {"desired_memory": config.partition_profile_memory_mib}
        source = parse_profile(
            next(p["raw"] for p in current["profiles"] if p["name"] == name)
        )
        if compare_profiles(
            source, apply_profile_patch(source, ProfilePatch(**args["patch"]))
        ).equal:
            raise ValueError("configured profile memory patch would be a no-op")
    return f"hmc_{action}_{suffix}", args


def _read_identity(row):
    return resource_uuid_key(row["uuid"]), row["name"], row["setting_id"], row["etag"]


def check_read(before, action, data):
    if not isinstance(data, dict):
        raise TypeError("profile read returned no structured identity")
    if action == "list":
        expected = {
            "system_uuid": before["system"],
            "partition_uuid": before["partition"],
            "partition_type": before["kind"],
        }
        if (
            _differs(data, expected)
            or len(data.get("profiles", [])) != len(before["profiles"])
            or {_read_identity(p) for p in data["profiles"]}
            != {_read_identity(p) for p in before["profiles"]}
        ):
            raise ValueError("product profile list identity differs from baseline")
    elif _read_identity(data) != _read_identity(before["profiles"][0]):
        raise ValueError("product profile read identity differs from baseline")


async def _reads(client, state, before):
    suffix = (
        "vios_partition_profile"
        if before["kind"] == "VirtualIOServer"
        else "partition_profile"
    )
    args = {
        "system_name_or_uuid": before["system"],
        (
            "vios_name_or_uuid"
            if before["kind"] == "VirtualIOServer"
            else "lpar_name_or_uuid"
        ): before["partition"],
    }
    values = []
    for action in ("list", "read"):
        tool = f"hmc_{action}_{suffix}" + ("s" if action == "list" else "")
        if action == "read":
            args["profile_selector"] = before["profiles"][0]["name"]
        status, data = await dispatch(client, state, tool, args)
        if status != "PASS":
            raise ValueError("initial product profile reads failed")
        check_read(before, action, data)
        values.append((tool, action, data))
    return values


def _check_fresh_save(before, after, name, outcome):
    expected = {
        "action": "save",
        "partition_type": "LogicalPartition",
        "system_uuid": before["system"],
        "partition_uuid": before["partition"],
        "profile_name": name,
        "preservation": "not-applicable",
        "recovery_profile": None,
    }
    fresh = [row["uuid"] for row in after["profiles"] if row["name"] == name]
    if (
        _differs(outcome, expected)
        or len(fresh) != 1
        or not same_resource(fresh[0], outcome.get("profile_uuid"))
        or any(same_resource(fresh[0], row["uuid"]) for row in before["profiles"])
    ):
        raise ValueError("save did not identify one fresh scratch profile")


def _check_copy(journal, after, outcome, owned):
    journal["recovery"] = outcome["recovery_profile"]
    owned.add(journal["recovery"]["name"])
    journal["copy_witness"] = next(
        p["raw"] for p in after["profiles"] if p["name"] == journal["recovery"]["name"]
    )
    if not _same_copy(journal).equal:
        raise ValueError("recovery witness equality failed")


async def _track_changes(state, journal, after, owned, default):
    before = journal["before"]
    step = journal["steps"][-1]
    stage, outcome = step["stage"], step["outcome"]
    if stage == "create":
        owned.add(journal["name"])
        if before["kind"] == "LogicalPartition":
            _check_fresh_save(before, after, journal["name"], outcome)
            journal["created"] = next(
                row for row in after["profiles"] if row["name"] == journal["name"]
            )
            state.checkpoint()
            async with HMCClient(
                state.hmc_config.model_copy(update={"port": state.hmc_config.port})
            ) as hmc:
                _check_create_witness(hmc, journal, outcome)
                await _confirm_create(hmc, journal, outcome)
    elif stage == "overwrite":
        _check_copy(journal, after, outcome, owned)
    elif stage.startswith("default-"):
        default = (
            journal["name"]
            if stage == "default-scratch"
            else before["resource"]["DefaultProfileName"]
        )
    elif stage.startswith("delete-"):
        owned.remove(
            journal["name"]
            if stage == "delete-scratch"
            else journal["recovery"]["name"]
        )
    return default


async def _exercise(client, state):
    core = state.group == CORE_GROUP
    before = await snapshot(state.hmc_config, state.config, core=core)
    if any(p["name"].startswith((PREFIX, "hmcprec-")) for p in before["profiles"]):
        raise ValueError("reserved scratch/recovery namespace is not empty")
    journal: dict[str, Any] = {
        "before": before,
        "group": state.group,
        "name": PREFIX + secrets.token_hex(4),
        "steps": [],
        "phase": "prepared",
    }
    state.artifacts.partition_profile_lifecycle = journal
    state.checkpoint()
    evidence = await _reads(client, state, before)
    owned = set()
    jobs = set()
    default = before["resource"]["DefaultProfileName"]
    for stage in CORE_STAGES if core else STAGES:
        current = await snapshot(state.hmc_config, state.config, core=core)
        _baseline(before, current, owned, default)
        tool, args = _request(state.config, journal, current, stage)
        if stage == "overwrite":
            journal["copy_source"] = next(
                p["raw"] for p in current["profiles"] if p["name"] == journal["name"]
            )
        journal["phase"] = "pending:" + stage
        state.checkpoint()
        status, outcome = await dispatch(client, state, tool, args)
        journal["steps"].append({"stage": stage, "outcome": outcome})
        state.checkpoint()
        if status != "PASS" or not successful(outcome):
            raise ValueError(
                f"uncertain ST46 {stage}; preserve results and reconcile manually"
            )
        _check_stage(journal, stage, outcome, jobs)
        after = await snapshot(state.hmc_config, state.config, core=core)
        default = await _track_changes(state, journal, after, owned, default)
        _baseline(before, after, owned, default)
        save_stage = "create" if before["kind"] == "LogicalPartition" else "overwrite"
        delete_stage = "delete-scratch" if core else "delete-recovery"
        if stage in {"patch", save_stage, "default-original", delete_stage}:
            action = {
                "patch": "update",
                save_stage: "save_current",
                "default-original": "set_default",
                delete_stage: "delete",
            }[stage]
            evidence.append((tool, action, outcome))
        journal["phase"] = "confirmed:" + stage
        state.checkpoint()
    journal["phase"] = "complete"
    state.checkpoint()
    for tool, action, data in evidence:
        if before["kind"] == "VirtualIOServer":
            record_vios(state, tool, action, data)
        else:
            record_lpar(state, tool, action, data)


async def exercise_partition_profiles(client, state):
    if state.group not in (GROUP, CORE_GROUP):
        return
    configured(state.config, core=state.group == CORE_GROUP)
    if state.hmc_config is None or state.checkpoint is None:
        raise ValueError(
            "partition-profiles requires transport and a durable checkpoint"
        )
    async with asyncio.timeout(600):
        await _exercise(client, state)


def _check_profile_witness(hmc, before, row):
    root, source = _parse_profile_document(row["raw"])
    _validate_parent(hmc, source, before["kind"], before["partition"], before["system"])
    uuid = _profile_entry(root, source)["UUID"]
    if (
        not same_resource(row["uuid"], uuid)
        or not isinstance(row["etag"], str)
        or not row["etag"].strip()
        or _profile_fields(source) != (row["name"], row["setting_id"])
    ):
        raise ValueError("saved profile identity or ETag is inconsistent")
    return root, _native(row, source)


def _check_create_witness(hmc, journal, outcome):
    before = journal["before"]
    created = journal["created"]
    root, profile = _check_profile_witness(hmc, before, created)
    name = journal["name"]
    uuid = profile.uuid
    if (
        not name.startswith(PREFIX)
        or profile.name != name
        or profile.etag != outcome.get("after_etag")
        or any(row["name"] == name for row in before["profiles"])
        or outcome.get("before_etag") is not None
    ):
        raise ValueError("Unconfirmed fresh profile job")
    domain._check_fresh_profile_entry(
        hmc, before["partition"], before["system"], uuid, root
    )
    _check_fresh_save(
        before, {"profiles": [{"name": name, "uuid": uuid}]}, name, outcome
    )


class _StandaloneSave(domain._FreshSave):
    """Check the standalone CLI result fields separately from the fresh save binding."""

    def inspect_root(self, root):
        super().inspect_root(root)
        if self.matched or not self.correlated or not self.consistent:
            return
        # Validate the original three fields before projecting a copy for the
        # existing one-field classifier. Keep the actual job readback intact.
        copy = deepcopy(root)
        web = f"{{{domain.WEB_NS}}}"
        results = copy.find(
            f"{{{domain.ATOM_NS}}}content/{web}JobResponse/{web}Results"
        )
        if results is None:
            return
        domain.require_element_content(results)
        parameters = domain._prior_result_parameters(results, domain.WEB_NS)
        if len(parameters) != 3:
            return
        for item in parameters:
            if any(
                not node.tag.startswith(web)
                or node.attrib.keys() - {"kb", "kxe", "schemaVersion"}
                for node in item.iter()
            ):
                raise ValueError("unexpected standalone profile result metadata")
            if item.findtext(web + "ParameterName") in {"result", "detailedStatus"}:
                results.remove(item)
        super().inspect_root(copy)


async def _confirm_create(hmc, journal, outcome):
    ident = outcome["job"]["job_id"]
    reader = _StandaloneSave if journal["group"] == GROUP else domain._FreshSave
    fresh = reader(ident, journal["before"]["partition"], journal["name"])
    entry = await fresh.read(hmc)
    domain._job_identity(hmc, entry, ident)
    if not fresh.matched:
        raise ValueError("fresh profile job does not confirm this partition and name")


def _check_stage(journal, stage, outcome, jobs):
    before = journal["before"]
    job = outcome.get("job")
    if stage in {"create", "overwrite", "default-scratch", "default-original"}:
        if not (
            isinstance(job, dict)
            and isinstance(job.get("job_id"), str)
            and job["job_id"].strip()
            and job.get("status") == "COMPLETED_OK"
            and job.get("found") is True
            and job.get("timed_out") is False
            and job.get("error") is None
            and outcome.get("return_code") == "0"
        ):
            raise ValueError("uncertain ST46 job")
        if job["job_id"] in jobs:
            raise ValueError("ST46 job identity repeated")
        jobs.add(job["job_id"])
    elif job is not None:
        raise ValueError("unexpected ST46 job")
    if journal["group"] == CORE_GROUP and stage == "delete-scratch":
        created = journal["created"]
        expected = {
            "action": "delete",
            "profile_uuid": created["uuid"],
            "profile_name": created["name"],
            "partition_uuid": before["partition"],
            "system_uuid": before["system"],
            "partition_type": "LogicalPartition",
            "before_etag": created["etag"],
            "preservation": "verified",
            "recovery_profile": None,
        }
        if _differs(outcome, expected):
            raise ValueError("ST46 deletion does not match the saved profile")


def completed_steps(document):
    run = document.get("run", {})
    if (
        run.get("group") not in (GROUP, CORE_GROUP)
        or run.get("subtasks") != [SUBTASK]
        or run.get("partial") is not False
    ):
        raise ValueError(
            "partition-profile recovery requires complete named-arm evidence"
        )
    config = decode_saved_config(document.get("config"))
    core = run["group"] == CORE_GROUP
    configured(config, core=core)
    journal = document["artifacts"]["partition_profile_lifecycle"]
    steps = journal.get("steps", [])
    if (
        journal.get("phase") != "complete"
        or journal.get("group") != run["group"]
        or [s.get("stage") for s in steps] != list(CORE_STAGES if core else STAGES)
        or not all(successful(s.get("outcome")) for s in steps)
    ):
        raise ValueError("partition-profile lifecycle is incomplete or uncertain")
    jobs = set()
    for step in steps:
        _check_stage(journal, step["stage"], step["outcome"], jobs)
    return config, journal, steps


def _check_saved_baseline(hmc, before):
    resource = before["resource"]
    if (
        not isinstance(before["system_name"], str)
        or not before["system_name"].strip()
        or domain._partition_snapshot(resource) != resource
        or len(json.dumps(before).encode()) > domain.LIMIT
    ):
        raise ValueError("invalid partition-profile baseline")
    profiles = tuple(
        _check_profile_witness(hmc, before, row)[1] for row in before["profiles"]
    )
    domain._profile_ids([{"UUID": p.uuid} for p in profiles])
    for profile in profiles:
        domain._check_profile_identity_fields(profile.element, profile.uuid)
    if len({p.name for p in profiles}) != len(profiles) or any(
        p.name.startswith((PREFIX, "hmcprec-")) for p in profiles
    ):
        raise ValueError("ambiguous or reserved original profile name")
    for key in ("DefaultProfileName", "LastActivatedProfile"):
        domain._choose(profiles, resource[key])


def _check_recovery_inputs(hmc, config, journal, steps):
    before = journal["before"]
    resource = before["resource"]
    target = domain._Target(
        before["system"],
        before["system_name"],
        before["partition"],
        resource["PartitionName"],
        before["kind"],
        resource,
    )
    if (
        target.kind != config.partition_profile_kind
        or not is_uuid(target.system)
        or not is_uuid(target.uuid)
        or target.name in config.protected_lpar_names
        or resource["CurrentProfileSync"] not in {"Disabled", "Suspended"}
    ):
        raise ValueError("invalid saved ST46 target")
    _check_target(hmc.config, config, target, core=journal["group"] == CORE_GROUP)
    _check_saved_baseline(hmc, before)

    if target.kind == "LogicalPartition":
        _check_create_witness(hmc, journal, steps[0]["outcome"])
    if journal["group"] == GROUP:
        comparison = _same_copy(journal)
        if not comparison.equal or not comparison.complete:
            raise ValueError("retained recovery witness does not match original")
        if target.kind == "LogicalPartition":
            source = _parse_profile_document(journal["copy_source"])
            domain._check_fresh_profile_entry(
                hmc,
                target.uuid,
                target.system,
                journal["created"]["uuid"],
                source[0],
            )


async def recover_document(hmc_config, document):
    if document.get("hmc") != hmc_identity(hmc_config):
        raise ValueError("partition-profile recovery HMC identity differs")
    config, journal, steps = completed_steps(document)
    core = journal["group"] == CORE_GROUP
    pinned = hmc_config.model_copy(update={"port": hmc_config.port})
    # Construct the origin for local XML checks. Only context entry logs on.
    hmc = HMCClient(pinned)
    try:
        _check_recovery_inputs(hmc, config, journal, steps)
        _baseline(
            journal["before"],
            await snapshot(hmc_config, config, core=core),
            set(),
            journal["before"]["resource"]["DefaultProfileName"],
        )
    except BaseException:
        await hmc._http.aclose()
        raise
    async with asyncio.timeout(300), hmc:
        if core:
            await _confirm_create(hmc, journal, steps[0]["outcome"])
        else:
            await _confirm_jobs(hmc, journal, steps)


async def _confirm_jobs(hmc, journal, steps):
    jobs = {
        s["stage"]: s["outcome"]["job"]["job_id"]
        for s in steps
        if s["outcome"].get("job")
    }
    before = journal["before"]
    for stage, ident in jobs.items():
        if stage == "create" and before["kind"] == "LogicalPartition":
            await _confirm_create(hmc, journal, steps[0]["outcome"])
            continue
        entry = await hmc.get_job_entry(ident)
        domain._job_identity(hmc, entry, ident)
        values = domain._result_values(entry)
        if not isinstance(entry, dict):
            raise TypeError("native job readback missing")
        resource = entry["Resource"]
        if (
            resource.get("Status") != "COMPLETED_OK"
            or values["returnCode"] != "0"
            or values["detailedStatus"]
            or any(values.get(k) or resource.get(k) for k in ("ErrorData", "errorData"))
        ):
            raise ValueError(
                "native profile job is not independently confirmed complete"
            )


async def dispatch_lpar(client, state, tool, args):
    """Literal tool calls keep the served-schema dispatch gate effective."""
    if tool == "hmc_list_partition_profiles":
        return await state.call(
            client,
            "hmc_list_partition_profiles",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
        )
    if tool == "hmc_read_partition_profile":
        return await state.call(
            client,
            "hmc_read_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
            profile_selector=args["profile_selector"],
        )
    if tool == "hmc_update_partition_profile":
        return await state.call(
            client,
            "hmc_update_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
            profile_selector=args["profile_selector"],
            expected_etag=args["expected_etag"],
            patch=args["patch"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_save_current_partition_profile":
        return await state.call(
            client,
            "hmc_save_current_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
            name=args["name"],
            overwrite=args.get("overwrite", False),
            expected_etag=args.get("expected_etag"),
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_set_default_partition_profile":
        return await state.call(
            client,
            "hmc_set_default_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
            profile_selector=args["profile_selector"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_delete_partition_profile":
        return await state.call(
            client,
            "hmc_delete_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            lpar_name_or_uuid=args["lpar_name_or_uuid"],
            profile_selector=args["profile_selector"],
            expected_etag=args["expected_etag"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    raise ValueError("unknown finite profile tool")


def record_lpar(state, tool, action, data):
    assertions = [Assertion("original-baseline-restored", True)]
    if action == "list":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.list",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "read":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.read",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "update":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.update",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "save_current":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.save_current",
            scenario=SCENARIO,
            assertions=[*assertions, Assertion("fresh-profile-saved", True)],
            cleanup="passed",
            data=data,
        )
        return
    if action == "set_default":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.set_default",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "delete":
        state.record_verified(
            SUBTASK,
            tool,
            operation="lpar_profile.delete",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    raise ValueError("unknown finite profile observation")


async def dispatch_vios(client, state, tool, args):
    """Literal tool calls keep the served-schema dispatch gate effective."""
    if tool == "hmc_list_vios_partition_profiles":
        return await state.call(
            client,
            "hmc_list_vios_partition_profiles",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
        )
    if tool == "hmc_read_vios_partition_profile":
        return await state.call(
            client,
            "hmc_read_vios_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
            profile_selector=args["profile_selector"],
        )
    if tool == "hmc_update_vios_partition_profile":
        return await state.call(
            client,
            "hmc_update_vios_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
            profile_selector=args["profile_selector"],
            expected_etag=args["expected_etag"],
            patch=args["patch"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_save_current_vios_partition_profile":
        return await state.call(
            client,
            "hmc_save_current_vios_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
            name=args["name"],
            overwrite=args.get("overwrite", False),
            expected_etag=args.get("expected_etag"),
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_set_default_vios_partition_profile":
        return await state.call(
            client,
            "hmc_set_default_vios_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
            profile_selector=args["profile_selector"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    if tool == "hmc_delete_vios_partition_profile":
        return await state.call(
            client,
            "hmc_delete_vios_partition_profile",
            system_name_or_uuid=args["system_name_or_uuid"],
            vios_name_or_uuid=args["vios_name_or_uuid"],
            profile_selector=args["profile_selector"],
            expected_etag=args["expected_etag"],
            exclusive_writer_window=args["exclusive_writer_window"],
        )
    raise ValueError("unknown finite profile tool")


def record_vios(state, tool, action, data):
    assertions = [Assertion("original-baseline-restored", True)]
    if action == "list":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.list",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "read":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.read",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "update":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.update",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "save_current":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.save_current",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "set_default":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.set_default",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    if action == "delete":
        state.record_verified(
            SUBTASK,
            tool,
            operation="vios_profile.delete",
            scenario=SCENARIO,
            assertions=assertions,
            cleanup="passed",
            data=data,
        )
        return
    raise ValueError("unknown finite profile observation")


async def dispatch(client, state, tool, args):
    if state.config.partition_profile_kind == "VirtualIOServer":
        return await dispatch_vios(client, state, tool, args)
    return await dispatch_lpar(client, state, tool, args)
