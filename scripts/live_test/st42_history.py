"""Classify private ST42 evidence before dispatch or standalone verification."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import asdict
from itertools import groupby
from pathlib import Path

from . import evidence, private_files, st42_output
from . import st42_reservation as reservation
from .arms import storage_lifecycle as disks
from .arms import storage_volume_group as legacy
from .config import decode_saved_config

STANDARD = {
    "test-results-storage.json": "storage",
    "test-results-vg-if-match.json": "vg-if-match",
    "test-results-vg-lifecycle.json": reservation.GROUP,
}
LEGACY = {"storage": [0, 3, 40, 42], "vg-if-match": [0, 42]}
DISABLED = "storage or vg-if-match arm and both valid scratch PV/VG settings required"
NO_TARGET = "resolved VIOS and plain managed-system name required"
NOT_FREE = "named PV must be free, identified, in no VG; scratch VG must be absent in REST and VIOS"
MAX_RESULT = 64 * 1024 * 1024
# Rows a dispatcher records under another subtask number than its own.
CHILD_ROWS = {
    23: range(24, 29),
    24: (*range(29, 35), 36),
    # The bare-CEC arm shares the dedicated arm's selection, creation and cleanup.
    25: (29, 30, 34, 35),
    39: (47, 48),
    59: (5901,),
    65: (6501, 6502),
    # These two share the lpar-power arm's abandon, teardown and comparison.
    72: (41,),
    73: (41,),
}


class CustodyError(ValueError):
    """A bounded, parsed report whose named custody cannot be trusted."""

    def __init__(self, message, document):
        super().__init__(message)
        self.document = document


def read_result(path):
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RESULT:
            raise ValueError(f"ST42 expected a bounded regular report at {path}")
        raw = stream.read(MAX_RESULT + 1)
    if len(raw) > MAX_RESULT:
        raise ValueError(f"ST42 report grew beyond its limit at {path}")
    routes = [
        name
        for result in disks.ROUTE_RESULTS.values()
        for name in (result, evidence.observations_path(result).name)
    ]
    if path.name.casefold() in routes:
        from capability_evidence import schema

        try:
            document = json.loads(raw, object_pairs_hook=schema.unique_pairs)
        except schema.InventoryError as error:
            # Keep the parsed inputs solely for the independent read-only probes.
            raise CustodyError(
                "Duplicate fields in the evidence of a storage route", json.loads(raw)
            ) from error
    else:
        document = json.loads(raw)
    if named(path, document):
        parent = path.parent.lstat()
        if (
            not path.is_absolute()
            or path.resolve() != path
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or not stat.S_ISDIR(parent.st_mode)
            or parent.st_uid != os.geteuid()
            or stat.S_IMODE(parent.st_mode) != 0o700
        ):
            raise CustodyError(
                f"ST42 saved result lacks private custody: {path}", document
            )
    return document


def conventional(path):
    path = Path(path)
    if path.name in STANDARD:
        return STANDARD[path.name]
    for name, group in STANDARD.items():
        try:
            if path.samefile(path.with_name(name)):
                return group
        except FileNotFoundError:
            continue
    return None


def named(path, document):
    run = document.get("run") if isinstance(document, dict) else None
    artifacts = document.get("artifacts") if isinstance(document, dict) else None
    return (
        conventional(path) == reservation.GROUP
        or isinstance(run, dict)
        and run.get("group") == reservation.GROUP
        or isinstance(artifacts, dict)
        and (artifacts.get("st42_attempt") or artifacts.get("st42_connection"))
    )


def _provenance(run, hmc):
    return (
        type(run.get("partial")) is bool
        and isinstance(run.get("tested_commit"), str)
        and re.fullmatch("[0-9a-f]{40}", run["tested_commit"]) is not None
        and isinstance(hmc, dict)
        and isinstance(hmc.get("host"), str)
        and bool(hmc["host"].strip())
        and isinstance(hmc.get("user"), str)
        and bool(hmc["user"].strip())
        and type(hmc.get("port")) is int
        and 1 <= hmc["port"] <= 65535
        and type(hmc.get("verify_ssl")) is bool
    )


# The ST40 rows of a complete route. Before #2603 `storage-core` ran both cycles.
_COMPLETE_ROWS = {
    disks.CORE_GROUP: (disks.DISK_ROWS[disks.CORE_GROUP], disks.TWO_CYCLE_ROWS),
    disks.ATTACH_GROUP: (disks.DISK_ROWS[disks.ATTACH_GROUP],),
}
_STORAGE_ROW = {"subtask", "tool", "status", "result", "timestamp", "note", "data"}


def _no_group_activity(artifacts):
    return (
        artifacts.get("storage_volume_group_name") is None
        and "storage_volume_group_witness" not in artifacts
        and "st42_attempt" in artifacts
        and artifacts["st42_attempt"] is None
        and artifacts.get("st42_connection") == {}
        and artifacts.get("st42_checkpoint") == {}
    )


def _ordinary_storage_row(row):
    """Reject ST42 evidence even under a different subtask number."""
    valid = {"PASS": ("observed", "passed"), "FAIL": ("failed",), "SKIP": ("skipped",)}
    tool = row["tool"]
    if row["subtask"] == disks.SUBTASK:
        valid["PASS"] = ("passed",) if tool in disks.VERIFIED_TOOLS else ("observed",)
    elif tool in disks.VERIFIED_TOOLS:
        return False
    return (
        row.get("result") in valid[row["status"]]
        and row.keys() == _STORAGE_ROW
        and not tool.startswith(("ST42 ", "scratch ", "If-Match probe"))
        and not tool.endswith(
            (
                "(before create)",
                f"({legacy.LOCKED_SNAPSHOT})",
                "(after create)",
                "(cleanup membership)",
                "(cleanup volumes)",
                "(scratch group cleanup)",
                "(after cleanup)",
            )
        )
    )


def _disk_skip(document, selected):
    """Only a terminal pre-dispatch skip can hand recovery back to ST40."""
    rows = document["results"]
    artifacts = document["artifacts"]
    if (
        document["run"].get("group") != disks.GROUP
        or document.keys() != {"run", "hmc", "config", "artifacts", "results"}
        or len(selected) != 1
        or rows[-1] is not selected[0]
        or not _no_group_activity(artifacts)
    ):
        return False
    skip = selected[0]
    expected = {
        "tool": "scratch volume group",
        "status": "SKIP",
        "result": "skipped",
        "data": "None",
        "note": disks.DISK_INCOMPLETE,
    }
    if skip.keys() != _STORAGE_ROW or not expected.items() <= skip.items():
        return False
    disk = artifacts.get("storage_disk_name")
    order = [n for n, _ in groupby(row["subtask"] for row in rows)]
    return (
        order == LEGACY[disks.GROUP]
        and "storage_disk_name" in artifacts
        and (disk is None or disks.is_run_disk_name(disk))
        and all(_ordinary_storage_row(row) for row in rows[:-1])
        and not disks.disk_lifecycle_complete(rows, disk)
    )


def _legacy_skip(group, config, artifacts, selected):
    if (
        not selected
        or artifacts.get("storage_volume_group_name")
        or artifacts.get("st42_attempt")
        or artifacts.get("st42_connection")
        or artifacts.get("storage_volume_group_witness")
    ):
        return False
    final = selected[-1]
    settings = legacy.configured_scratch(
        config.get("scratch_pv_name"), config.get("scratch_vg_name")
    )
    number = artifacts.get("vios_partition_id")
    valid_target = bool(
        artifacts.get("vios_uuid")
        and type(number) is int
        and number > 0
        and isinstance(config.get("system_name"), str)
        and legacy._NAME.fullmatch(config["system_name"])
    )
    if (
        final.get("status") == "FAIL"
        and final.get("tool") == legacy.RESERVATION_REFUSED
    ):
        return bool(
            group in LEGACY
            and settings
            and valid_target
            and _reservation_refusal(
                selected[:-1], config["scratch_pv_name"], config["scratch_vg_name"]
            )
        )
    if final.get("status") != "SKIP" or final.get("tool") != "scratch volume group":
        return False
    note = final.get("note")
    if note == DISABLED:
        return len(selected) == 1 and (group not in LEGACY or not settings)
    if note == NO_TARGET:
        return len(selected) == 1 and group in LEGACY and settings and not valid_target
    return (
        note == NOT_FREE
        and group in LEGACY
        and settings
        and valid_target
        and _refused_snapshot(
            selected[:-1], config["scratch_pv_name"], config["scratch_vg_name"]
        )
    )


def _snapshot_tools(label):
    return [
        f"hmc_list_volume_groups ({label})",
        *([f"hmc_run_command ({label})"] * 3),
    ]


def _reservation_refusal(rows, pv, group):
    """A disk-reservation refusal after an admissible baseline, before any create."""
    baseline, locked = rows[:4], rows[4:]
    if [row.get("tool") for row in baseline] != _snapshot_tools("before create") or any(
        row.get("status") != "PASS" or not isinstance(row.get("data"), str)
        for row in baseline[1:]
    ):
        return False
    raw = [row.get("data") for row in baseline]
    if baseline[0].get("status") != "PASS" or any(
        len(value) >= 2000 for value in raw[1:]
    ):
        return False
    rest = legacy.rest_group_names(raw[0])
    inventory = legacy.physical_volumes(raw[1])
    free = legacy.physical_volumes(raw[2], free=True)
    groups = legacy.volume_group_names(raw[3])
    locked_label = legacy.LOCKED_SNAPSHOT
    allowed = {*_snapshot_tools(locked_label), f"scratch snapshot ({locked_label})"}
    return (
        all(value is not None for value in (rest, inventory, free, groups))
        and rest == groups
        and legacy.create_guard(pv, group, inventory, free, groups)
        and len(locked) <= 5
        and all(row.get("tool") in allowed for row in locked)
    )


def _refused_snapshot(rows, pv, group):
    expected = _snapshot_tools("before create")
    if [row["tool"] for row in rows[:4]] != expected or any(
        "data" not in row or row["status"] not in ("FAIL", "PASS") for row in rows[:4]
    ):
        return False
    raw = [row["data"] if row["status"] == "PASS" else None for row in rows[:4]]
    if any(
        (not isinstance(row["data"], str) or not row["data"])
        for row in rows[:4]
        if row["status"] == "FAIL"
    ) or not isinstance(rows[0]["data"], (dict, list, str)):
        return False
    if any(
        row["status"] == "PASS" and not isinstance(row["data"], str)
        for row in rows[1:4]
    ):
        return False
    has_read_failure = any(
        row["status"] == "FAIL" and isinstance(row["data"], str) and row["data"]
        for row in rows[:4]
    )
    if not has_read_failure and any(
        isinstance(value, str) and len(value) >= 2000 for value in raw[1:]
    ):
        return False
    rest = legacy.rest_group_names(raw[0])
    inventory = legacy.physical_volumes(raw[1])
    free = legacy.physical_volumes(raw[2], free=True)
    groups = legacy.volume_group_names(raw[3])
    if any(value is None for value in (rest, inventory, free, groups)):
        return (
            len(rows) == 5
            and rows[4]["tool"] == "scratch snapshot (before create)"
            and rows[4]["status"] == "FAIL"
            and rows[4].get("note")
            == "authoritative physical-volume or group snapshot could not be validated"
        )
    return len(rows) == 4 and (
        rest != groups or not legacy.create_guard(pv, group, inventory, free, groups)
    )


def _identified_rows(rows, tasks):
    reported = set(tasks)
    for task in tasks:
        reported.update(CHILD_ROWS.get(task, ()))
    return all(
        isinstance(row, dict)
        and type(row.get("subtask")) is int
        and row["subtask"] in reported
        and isinstance(row.get("tool"), str)
        and bool(row["tool"].strip())
        and row.get("status") in ("PASS", "FAIL", "SKIP")
        and (row["tool"] != "hmc_create_volume_group" or row["subtask"] == 42)
        for row in rows
    )


def core_selection(path, document):
    """Recognize a one-cycle route by either end of the path/group binding."""
    run = document.get("run")
    # Tuples and lists: a damaged group can be a value that has no hash.
    return (
        path.name.casefold() in disks.ROUTE_RESULTS.values()
        or document.get("group") in disks.ROUTES
        or isinstance(run, dict)
        and run.get("group") in disks.ROUTES
    )


def _check_core_sidecar(path, document):
    """A failed run may lack a sidecar. An existing one belongs to this run."""
    sidecar = evidence.observations_path(str(path))
    if not os.path.lexists(sidecar):
        return
    from hardware_matrix import _project_run_observations, source_time

    observed = read_result(sidecar)
    if not isinstance(observed, list):
        raise TypeError("Expected the observations of a storage route")
    run = document["run"]
    _project_run_observations(
        document["results"], observed, run, source_time(run.get("finished"))
    )


def _private_core_files(path):
    for output in (path, evidence.observations_path(str(path))):
        if st42_output._receipt(output) is not None:
            return False
        try:
            info = output.lstat()
        except FileNotFoundError:
            return output != path
        if not (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.geteuid()
        ):
            return False
    return True


def validate_core_storage(path, document):
    """Reject contradictory custody without requiring completion for recovery."""
    run = document.get("run")
    artifacts = document.get("artifacts")
    rows = document.get("results")
    group = run.get("group") if isinstance(run, dict) else None
    if not (
        group in disks.ROUTES
        and path.name == disks.ROUTE_RESULTS[group]
        and _private_core_files(path)
        and conventional(path) is None
        and set(document) == {"run", "config", "hmc", "artifacts", "results"}
        and isinstance(document["config"], dict)
        and isinstance(document["hmc"], dict)
        and isinstance(run, dict)
        and run.get("subtasks") == list(disks.CORE_TASKS)
        and all(type(n) is int for n in run["subtasks"])
        and type(run.get("partial")) is bool
        and run.get("detach_probe", False) is False
        and isinstance(artifacts, dict)
        and "storage_volume_group_name" in artifacts
        and "storage_disk_name" in artifacts
        and _no_group_activity(artifacts)
        and isinstance(rows, list)
        and _identified_rows(rows, disks.CORE_TASKS)
        and all(_ordinary_storage_row(r) and _core_tool(r, group) for r in rows)
    ):
        raise ValueError(
            "Conflicting storage route report, preserve the original results"
        )
    if not run["partial"] and all(row["status"] == "PASS" for row in rows):
        labels = tuple(r["tool"] for r in rows if r["subtask"] == disks.SUBTASK)
        if labels not in _COMPLETE_ROWS[group]:
            raise ValueError(f"Inconsistent {group} disk cycle")
    volume_group = artifacts.get("vdisk_vg_name")
    if volume_group is None:
        # Recovery can inspect an interruption before the volume group resolved.
        if artifacts["storage_disk_name"] is not None or any(
            row["tool"].partition(" ")[0] in disks.VERIFIED_TOOLS for row in rows
        ):
            raise ValueError(f"Missing resolved {group} volume group")
    elif not (
        isinstance(volume_group, str)
        and disks.LISTING_NAME.fullmatch(volume_group)
        and volume_group == document["config"].get("vdisk_volume_group_name")
    ):
        raise ValueError(f"Configured and resolved {group} volume groups disagree")
    order = tuple(n for n, _ in groupby(row["subtask"] for row in rows))
    if (
        order != disks.CORE_TASKS[: len(order)]
        or not run["partial"]
        and order != disks.CORE_TASKS
    ):
        raise ValueError(f"Inconsistent {group} result order")


def _core_tool(row, group):
    task, tool = row["subtask"], row["tool"]
    if row["status"] != "PASS" and (task, tool) in {
        (3, "select configured volume group"),
        (disks.SUBTASK, "storage lifecycle"),
    }:
        return True
    allowed = (
        disks.READ_TOOLS[task]
        if task != disks.SUBTASK
        else set().union(*map(disks.row_tools, _COMPLETE_ROWS[group]))
    )
    return tool.partition(" ")[0] in allowed


def kind(path, document):
    """Return named/legacy-skip/other; ambiguous storage history raises."""
    implied = conventional(path)
    if not isinstance(document, dict):
        raise TypeError("ST42 result is not a document")
    if core_selection(path, document):
        validate_core_storage(path, document)
        _check_core_sidecar(path, document)
        return "other"
    run = document.get("run")
    run = run if isinstance(run, dict) else {}
    group = run.get("group")
    tasks = run.get("subtasks")
    artifacts = document.get("artifacts")
    rows = document.get("results")
    selected = (
        [r for r in rows if isinstance(r, dict) and r.get("subtask") == 42]
        if isinstance(rows, list)
        else []
    )
    marker = isinstance(artifacts, dict) and any(
        artifacts.get(k)
        for k in (
            "storage_volume_group_name",
            "storage_volume_group_witness",
            "st42_attempt",
        )
    )
    if (
        group == "storage"
        and tasks == [0, 3, 40]
        and not selected
        and not marker
        and not named(path, document)
        and not implied
        and isinstance(rows, list)
        and _identified_rows(rows, tasks)
    ):
        return "other"
    if not (
        implied
        or named(path, document)
        or group in (*LEGACY, reservation.GROUP)
        or selected
        or marker
        or isinstance(tasks, list)
        and 42 in tasks
    ):
        return "other"
    if not (
        isinstance(artifacts, dict)
        and isinstance(rows, list)
        and isinstance(tasks, list)
        and all(type(n) is int for n in tasks)
        and _identified_rows(rows, tasks)
        and isinstance(document.get("config"), dict)
        and _provenance(run, document.get("hmc"))
    ):
        raise ValueError(
            "ST42 report is missing selection, configuration, artifacts or results"
        )
    if implied and implied != group:
        raise ValueError("ST42 conventional result name and selection disagree")
    if named(path, document) and group != reservation.GROUP:
        raise ValueError("ST42 named custody disagrees with reported selection")
    if group == reservation.GROUP:
        if (
            tasks == [0, 42]
            and not run["partial"]
            and not artifacts.get("st42_attempt")
            and not artifacts.get("st42_connection")
            and not artifacts.get("storage_volume_group_name")
            and not artifacts.get("storage_volume_group_witness")
            and document.get("group") in (None, reservation.GROUP)
            and reservation.release_absent(decode_saved_config(document["config"]))
            and len(selected) == 1
            and selected[0]["tool"] == "ST42 release disabled"
            and selected[0]["status"] == "SKIP"
            and selected[0].get("note") == reservation.NO_RELEASE
            and st42_output.disabled_claim(path)
        ):
            return "named-skip"
        if (
            tasks != [0, 42]
            or not artifacts.get("st42_attempt")
            or document.get("group") not in (None, reservation.GROUP)
        ):
            raise ValueError(
                "ST42 named result lacks exact dispatch or reserved attempt"
            )
        return "named"
    from .runner import _selected_tasks

    if (
        (
            (group in LEGACY and tasks == LEGACY[group])
            or (group is None and tasks in ([42], _selected_tasks(None, None)))
        )
        and run.get("partial") is False
        and {"scratch_pv_name", "scratch_vg_name", "system_name"}
        <= document["config"].keys()
        and {"storage_volume_group_name", "vios_uuid", "vios_partition_id"}
        <= artifacts.keys()
        and (
            _legacy_skip(group, document["config"], artifacts, selected)
            or _disk_skip(document, selected)
        )
    ):
        return "legacy-skip"
    raise ValueError(
        "ST42 historical storage result lacks proven pre-write or independently restored evidence"
    )


def matching(path, document, *, journal=None):
    release = reservation.release_from(decode_saved_config(document["config"]))
    attempt = document["artifacts"]["st42_attempt"]
    slot, row = reservation.lookup(release, attempt, journal)
    binding = row["connection"]
    counts, completed = reservation.terminal_dispatch(document["results"])
    fields = (
        "phase",
        "target",
        "native_ids",
        "baseline",
        "group",
        "counts",
        "completed",
        "owner",
    )
    checkpoint = {key: row[key] for key in fields}
    claim = st42_output._receipt(path)
    sidecar = evidence.observations_path(str(path))
    if (
        not isinstance(claim, dict)
        or claim != st42_output._receipt(sidecar)
        or claim.get("owner") != row["owner"]
        or claim.get("result") != str(path)
        or claim.get("observations") != str(sidecar)
        or claim.get("disabled") is not False
        or reservation.digest(document["artifacts"].get("st42_checkpoint"))
        != reservation.digest(checkpoint)
        or row["result"] != str(path)
        or document["artifacts"].get("st42_connection") != binding
        or row["release"] != asdict(release)
        or row.get("second") != _saved_second(document["config"], release)
        or row["completed"] is not completed
        or (not completed and not document["run"]["partial"])
        or (document["run"]["partial"] and counts == {"PUT": 0, "POST": 0, "DELETE": 0})
        or reservation.digest(row["counts"]) != reservation.digest(counts)
        or document.get("hmc")
        != {key: binding[key] for key in ("host", "port", "user", "verify_ssl")}
    ):
        raise ValueError("ST42 result and private reservation disagree")
    return slot, row, release


def _saved_second(config, release):
    second = reservation.second_from(decode_saved_config(config), release)
    return None if second is None else asdict(second)


def protect(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"Cannot inspect prior ST42 result {path}") from exc
    try:
        document = read_result(path)
        if kind(path, document) == "named":
            _, row, _ = matching(path, document)
            if row["disposition"] not in ("pre-write", "restored"):
                raise ValueError("ST42 reservation is still unresolved")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise ValueError(f"Preserve prior ST42 result {path}: {exc}") from exc


def protect_existing_output(path):
    """Preserve a storage result even when another selection reuses its destination."""
    if not os.path.lexists(path):
        return
    try:
        doc = read_result(path)
    except (ValueError, OSError) as exc:
        raise ValueError(f"Preserve unreadable prior result {path}: {exc}") from exc
    if named(path, doc):
        raise ValueError(
            f"Preserve reserved ST42 result {path}; choose a fresh destination"
        )
    if isinstance(doc, dict) or path.name in STANDARD:
        try:
            kind(path, doc)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Preserve prior ST42 result {path}: {exc}") from exc


def protect_history():
    listing = evidence._git(private_files.ROOT, "worktree", "list", "--porcelain", "-z")
    if listing.returncode:
        raise ValueError("ST42 cannot locate standard results in registered worktrees")
    roots = {
        Path.cwd(),
        *(Path(s[9:]) for s in listing.stdout.split("\0") if s.startswith("worktree ")),
    }
    for root in roots:
        for name in (*STANDARD, "test-results-round2.json"):
            protect(root / name)
