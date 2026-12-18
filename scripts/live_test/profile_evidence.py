"""Private ST46 selection, completed activity and first recovery proof."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import sys
from dataclasses import asdict
from pathlib import Path

from live_test import evidence, st42_output
from live_test.arms import partition_profiles as arm
from live_test.artifacts import LiveTestArtifacts

GROUPS = (arm.GROUP, arm.CORE_GROUP)
RECEIPT = Path(arm.CORE_RESULT).stem + "-recovery.json"
RESERVED = (arm.CORE_RESULT, evidence.observations_path(arm.CORE_RESULT).name, RECEIPT)
CORE_OPERATIONS = (
    "lpar_profile.list",
    "lpar_profile.read",
    "lpar_profile.save_current",
    "lpar_profile.delete",
)


def selection(group, subtask, result, tasks):
    paths = (result, evidence.observations_path(str(result)))
    if group != arm.CORE_GROUP and any(p.name.casefold() in RESERVED for p in paths):
        raise ValueError("Use partition-profiles-core for its reserved outputs")
    if group not in GROUPS:
        return False
    if tasks != [arm.SUBTASK]:
        raise ValueError("select ST46 only for partition profiles")
    if group == arm.CORE_GROUP:
        if result.name != arm.CORE_RESULT or subtask is not None:
            raise ValueError(
                "Use exact partition-profiles-core selection and destination"
            )
        paths += (result.with_name(RECEIPT),)
    if any(
        os.path.lexists(p)
        or st42_output._receipt(p)
        or not evidence.destination_is_ignored(p)
        for p in paths
    ):
        raise ValueError("Preserve prior ST46 outputs and select fresh private results")
    return True


def selected(path, document):
    run = document.get("run")
    artifacts = document.get("artifacts")
    return (
        path.name.casefold() in RESERVED
        or document.get("group") in GROUPS
        or isinstance(run, dict)
        and (run.get("group") in GROUPS or run.get("subtasks") == [arm.SUBTASK])
        or isinstance(artifacts, dict)
        and bool(artifacts.get("partition_profile_lifecycle"))
    )


def _private(path):
    info = path.lstat()
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and stat.S_IMODE(info.st_mode) == 0o600
        and not st42_output._receipt(path)
    ):
        raise ValueError("preserve private ST46 outputs")


def _check_stages(journal, core, vios, rows, run):
    steps = {s["stage"]: s["outcome"] for s in journal["steps"]}
    stages = (
        list(arm.CORE_STAGES)
        if core
        else ["create", "patch", "default-original", "delete-recovery"]
    )
    if vios:
        stages[:2] = ["patch", "overwrite"]
    if [r["data"] for r in rows[2:]] != [steps[stage] for stage in stages]:
        raise ValueError("ST46 records differ from journal")
    if core and (
        set(journal)
        != {
            "before",
            "name",
            "steps",
            "group",
            "created",
            "phase",
            "observations_sha256",
        }
        or vios
        or run.get("tree_clean") is not True
    ):
        raise ValueError("unexpected core lifecycle")


def _check_records(document, observed):
    from hardware_matrix import _project_run_observations, source_time

    run = document["run"]
    rows = document["results"]
    journal = document["artifacts"]["partition_profile_lifecycle"]
    core = run["group"] == arm.CORE_GROUP
    if (
        set(document) != {"run", "config", "hmc", "artifacts", "results"}
        or document["artifacts"]
        != asdict(LiveTestArtifacts(partition_profile_lifecycle=journal))
        or run["group"] not in GROUPS
        or run.get("detach_probe", False) is not False
        or type(run["subtasks"][0]) is not int
    ):
        raise ValueError("conflicting profile selection")
    arm.completed_steps(document)
    projected, _ = _project_run_observations(
        rows, observed, run, source_time(run["finished"])
    )
    actions = (
        ["list", "read", "save_current", "delete"]
        if core
        else ["list", "read", "save_current", "update", "set_default", "delete"]
    )
    vios = journal["before"]["kind"] == "VirtualIOServer"
    if vios:
        actions[2:4] = ["update", "save_current"]
    prefix = "vios_profile." if vios else "lpar_profile."
    if len(rows) != len(actions) or [item["operation"] for item in projected] != [
        prefix + a for a in actions
    ]:
        raise ValueError("incomplete profile observations")
    for action, row in zip(actions[:2], rows[:2], strict=True):
        arm.check_read(journal["before"], action, row["data"])
    _check_stages(journal, core, vios, rows, run)
    for row, action, proof in zip(rows, actions, projected, strict=True):
        suffix = "vios_partition_profile" if vios else "partition_profile"
        tool = f"hmc_{action}_{suffix}" + ("s" if action == "list" else "")
        if (
            row["tool"] != tool
            or row["subtask"] != arm.SUBTASK
            or row["status"] != "PASS"
            or proof["cleanup"] != "passed"
            or "original-baseline-restored" not in proof["assertions"]
            or proof["operation"] == "lpar_profile.save_current"
            and "fresh-profile-saved" not in proof["assertions"]
        ):
            raise ValueError("inconsistent profile proof")


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_files(path, *, recovered=False):
    from hardware_matrix import load

    sidecar = evidence.observations_path(str(path))
    _private(path)
    _private(sidecar)
    document, observed = load(path), load(sidecar)
    core = document["run"]["group"] == arm.CORE_GROUP
    if (
        core != (path.name.casefold() in RESERVED)
        or core
        and path.name != arm.CORE_RESULT
    ):
        raise ValueError("wrong ST46 results path")
    _check_records(document, observed)
    proof = {"results": file_digest(path), "observations": file_digest(sidecar)}
    if (
        core
        and proof["observations"]
        != document["artifacts"]["partition_profile_lifecycle"]["observations_sha256"]
    ):
        raise ValueError("ST46 sidecar differs from completed run")
    if core and recovered:
        receipt = path.with_name(RECEIPT)
        _private(receipt)
        if load(receipt) != proof:
            raise ValueError("core profile recovery not established")
    return document, proof


def _mark_held(output):
    output.write(b'{"held":true}')
    output.flush()
    os.fsync(output.fileno())


def reserve_recovery(path):
    receipt = path.with_name(RECEIPT)
    with st42_output.publish(receipt) as destination, destination.open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        _mark_held(output)
        directory = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def finish_report(path, write_results, *, core):
    try:
        write_results(partial=False)
        check_files(path)
    except BaseException:
        # A failed directory sync can leave a complete report visible. Hold
        # core recovery before the release window runs its independent check.
        if core:
            try:
                reserve_recovery(path)
            except (OSError, ValueError):
                if not os.path.lexists(path.with_name(RECEIPT)):
                    write_results(partial=True)
                raise
        else:
            write_results(partial=True)
        raise


def _publish_recovery(receipt, proof):
    try:
        evidence.write_results(receipt, json.dumps(proof), durable=True)
    except BaseException:
        # A directory sync can fail after replacement. Invalidate the visible
        # digests before reporting failure, even if another sync fails.
        with st42_output.publish(receipt) as destination:
            _private(destination)
            fd = os.open(destination, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
            with os.fdopen(fd, "wb") as output:
                _mark_held(output)
        raise


def recover(path, document):
    from live_test import runner

    receipt = path.with_name(RECEIPT)
    try:
        core = path.name == arm.CORE_RESULT
        saved, proof = check_files(path)
        config = runner._bootstrap_config()
        if saved != document or config is None:
            raise ValueError("ST46 report or connection unavailable")
        asyncio.run(arm.recover_document(config, document))
        if core:
            if check_files(path) != (saved, proof):
                raise ValueError("ST46 files changed during recovery")
            _publish_recovery(receipt, proof)
    except Exception as exc:  # noqa: BLE001 - an unreadable independent proof cannot attest restoration
        print(
            f"ST46 recovery unconfirmed ({type(exc).__name__}). "
            "Preserve the attempt for manual read-only reconciliation.",
            file=sys.stderr,
        )
        return 2
    print("CLEAN: partition-profile original baseline and terminal sequence confirmed")
    return 0
