"""Independent effective-port and profile witnesses for the SR-IOV arm."""

from __future__ import annotations

import csv
import re
from collections import deque

from hmcpctl import api
from hmcpctl.documents.lpar_io import decimal_id
from live_test import runner, st42_history
from live_test.config import LiveTestConfig, hmc_identity
from live_test.recovery.common import Finding, StateUnreadable

SUBTASK = 23
_BASELINE = "hmc_list_sriov_adapters (baseline)"
_TARGET = (
    "system_name",
    "lp3_name",
    "sriov_profile_name",
    "sriov_adapter_id",
    "sriov_physical_port_id",
    "sriov_logical_port_id",
)
_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*")
_ARM_ROWS = range(23, 29)
_ASSIGN = "hmc_assign_sriov_logical_port"
_HALTED_PORT = "sriov halted port check"


def applies(document, subtasks) -> bool:
    """Include surviving arm rows when a damaged dispatch omits ST23."""
    run = document["run"]
    if SUBTASK in subtasks or run.get("group") == "sriov":
        return True
    # Dispatches 24 and 25 are other arms, but result rows 23–28 belong to ST23.
    rows = document.get("results")
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("subtask") in _ARM_ROWS for row in rows
    )


def _complete(document):
    run = document["run"]
    group, tasks = run.get("group"), run["subtasks"]
    if run.get("partial") is not False or SUBTASK not in tasks:
        return False
    if group not in (None, "sriov", "all"):
        return False
    if (group is not None or tasks != [SUBTASK]) and tasks != runner._selected_tasks(
        None, group
    ):
        return False
    rows = document.get("results")
    if not isinstance(rows, list) or not st42_history._identified_rows(rows, tasks):
        return False
    return _finished(deque(row for row in rows if row["subtask"] in _ARM_ROWS))


def _finished(history):
    try:
        passed = _baseline(history)
        if not passed and history[0]["tool"] == _HALTED_PORT:
            _halted(history)
            return not history
        grades = _assignments(history) if passed else []
        # A file saved before #2491 has these rows after a stopped baseline too.
        _cleanup(history)
        # Assignments are graded only after the producer attempts cleanup.
        for number, label in grades:
            _take(history, number, label)
    except (IndexError, ValueError):
        return False
    return not history


def _take(history, number, label, statuses=("PASS", "FAIL")):
    row = history.popleft()
    action = row["subtask"], row["tool"]
    if action != (number, label) or row["status"] not in statuses:
        raise ValueError("inconsistent SR-IOV dispatch")
    return row


def _baseline(history):
    if _take(history, 23, _BASELINE)["status"] == "FAIL":
        _take(history, 23, "baseline-abort", ("FAIL",))
        return False
    if history[0]["tool"] == "hmc_list_sriov_adapters (capability)":
        _take(history, 23, "hmc_list_sriov_adapters (capability)", ("SKIP",))
        return False
    health = _take(
        history, 23, "hmc_list_sriov_adapters (health check)", ("PASS", "SKIP")
    )
    if health["status"] == "SKIP":
        return False
    physical = _take(history, 23, "hmc_list_sriov_physical_ports (baseline)")
    if physical["status"] == "FAIL":
        _take(history, 23, "sriov physical port check", ("SKIP",))
        return False
    capacity = _take(history, 23, "sriov capacity check (pre-test)", ("PASS", "SKIP"))
    if capacity["status"] == "SKIP":
        _take(history, 23, "sriov assign arm", ("SKIP",))
        return False
    logical = _take(history, 23, "hmc_list_sriov_logical_ports (baseline)")
    if logical["status"] == "FAIL":
        _take(history, 23, "sriov logical port baseline", ("SKIP",))
        return False
    precondition = _take(
        history, 23, "sriov logical port precondition", ("PASS", "SKIP")
    )
    if precondition["status"] == "SKIP":
        return False
    _take(history, 23, "lp3 profile sriov_eth_logical_ports (baseline)", ("PASS",))
    return (
        _take(history, 23, "lp3 profile precondition", ("PASS", "SKIP"))["status"]
        == "PASS"
    )


def _changed(row):
    data = row.get("data")
    if not isinstance(data, dict) or type(data.get("changed")) is not bool:
        raise ValueError("unknown SR-IOV mutation outcome")
    return data["changed"]


def _assignments(history):
    grades = []
    # A bare label marks a file saved before #2482, whose arm assigned twice.
    twice = history[0]["tool"] == _ASSIGN
    assigned = _take(history, 24, _ASSIGN if twice else f"{_ASSIGN} (single)")
    if assigned["status"] == "PASS" and _changed(assigned):
        grades.append((25, "hmc_assign_sriov_logical_port (verified)"))
    checks = [
        _take(history, 25, label)["status"]
        for label in (
            "sriov post-assign state",
            "sriov owner check",
            "sriov capacity check",
        )
    ]
    _take(history, 25, "sriov profile readback (informational)", ("PASS",))
    verified = assigned["status"] == "PASS" and "FAIL" not in checks
    removed = _unassign(history, verified)
    if twice:
        grades += _reassignment(history, removed)
    return grades


def _reassignment(history, removed):
    statuses = ("PASS", "FAIL") if removed else ("SKIP",)
    again = _take(history, 27, f"{_ASSIGN} (reassign)", statuses)
    if again["status"] != "PASS":
        return []
    _take(history, 27, "sriov post-reassign verify")
    return [(27, f"{_ASSIGN} (reassign verified)")] if _changed(again) else []


def _unassign(history, verified):
    statuses = ("PASS", "FAIL") if verified else ("SKIP",)
    row = _take(history, 26, "hmc_unassign_sriov_logical_port", statuses)
    if row["status"] != "PASS":
        return False
    profile = _take(history, 26, "sriov post-unassign profile verify")
    _take(history, 26, "sriov post-unassign effective (informational)", ("PASS",))
    if _changed(row):
        # The arm takes both verdicts from one read, so a listed profile fails both.
        verdicts = ("PASS", "FAIL") if profile["status"] == "PASS" else ("FAIL",)
        _take(history, 26, "hmc_unassign_sriov_logical_port (verified)", verdicts)
    return profile["status"] == "PASS"


def _halted(history):
    _take(history, 28, _HALTED_PORT, ("PASS", "SKIP", "FAIL"))
    _take(history, 28, "sriov halted profile check")


def _cleanup(history):
    _take(history, 28, "sriov pre-cleanup state", ("PASS",))
    changed = False
    if history[0]["tool"] == "sriov cleanup: owner mismatch":
        _take(history, 28, "sriov cleanup: owner mismatch", ("FAIL",))
        return
    if history[0]["tool"] == "sriov cleanup: port already unconfigured":
        _take(history, 28, "sriov cleanup: port already unconfigured", ("PASS",))
    else:
        row = _take(history, 28, "hmc_unassign_sriov_logical_port (cleanup)")
        if row["status"] == "FAIL":
            _take(history, 28, "sriov cleanup: unassign failed", ("FAIL",))
            return
        changed = _changed(row)
        if _take(history, 28, "chhwres -o r (effective cleanup)")["status"] == "FAIL":
            _take(history, 28, "sriov cleanup: effective removal failed", ("FAIL",))
            return
    if _take(history, 28, "hmc_list_sriov_logical_ports (final)")["status"] == "PASS":
        _take(history, 28, "sriov final inventory check")
    _take(history, 28, "lp3 profile final check")
    if changed:
        _take(history, 28, "hmc_unassign_sriov_logical_port (cleanup verified)")


def _target(document, connection):
    config = LiveTestConfig.from_env_file()
    names = (config.system_name, config.lp3_name, config.sriov_profile_name)
    if not all(_NAME.fullmatch(name) for name in names):
        raise ValueError("unsafe SR-IOV selector")
    expected = {key: getattr(config, key) for key in _TARGET}
    for key, fields in (("config", expected), ("hmc", hmc_identity(connection))):
        saved = document[key]
        for field, value in fields.items():
            if type(saved[field]) is not type(value) or saved[field] != value:
                raise ValueError("SR-IOV target mismatch")
    return config


async def _port(connection, config):
    adapter = str(config.sriov_adapter_id)
    logical = config.sriov_logical_port_id
    system = config.system_name
    # The facade checks contradictions in raw unconfigured rows before
    # projecting owner and capacity fields. The MCP projection cannot prove that.
    async with api.HMCClient(connection) as client:
        try:
            data = await api.list_sriov_logical_ports(
                client, system, adapter_id=adapter, logical_port_id=logical
            )
        finally:
            await client.logoff()
    if (
        data.capability != "available"
        or data.resource_kind != "sriov_logical_port"
        or data.system != system
        or data.selector != api.InventorySelector(adapter, None, logical)
        or data.unavailable_reason is not None
    ):
        raise ValueError("unavailable or mismatched inventory")
    (row,) = data.items
    if (
        row.system,
        row.adapter_id,
        row.physical_port_id,
        row.logical_port_id,
    ) != (system, adapter, str(config.sriov_physical_port_id), logical):
        raise ValueError("unexpected logical port")
    return _assigned(row)


def _assigned(row):
    owner = row.owner_lpar, row.owner_lpar_id
    capacities = row.capacity_percent, row.maximum_capacity_percent
    if row.availability == "unconfigured":
        if owner == capacities == (None, None):
            return False
        raise ValueError("conflicting unconfigured port")
    if all(
        isinstance(value, str) and value.strip() for value in (*owner, row.availability)
    ):
        return True
    raise ValueError("ambiguous port ownership")


async def _profile(call, config):
    lpar, profile = config.lp3_name, config.sriov_profile_name
    status, data = await call(
        "hmc_run_command",
        cmd=(
            f"lssyscfg -r prof -m {config.system_name} "
            f"--filter 'lpar_names={lpar},profile_names={profile}' "
            "-F lpar_name,name,sriov_eth_logical_ports"
        ),
    )
    if status != "PASS" or not isinstance(data, str):
        raise ValueError("profile unavailable")
    (line,) = data.splitlines()
    partition, name, ports = next(csv.reader([line], strict=True))
    if (partition, name) != (lpar, profile):
        raise ValueError("unexpected profile")
    if ports == "none":
        return False
    _check_profile_entry(ports, config)
    return True


def _check_profile_entry(ports, config):
    fields = ports.split(":")
    if "," in ports or len(fields) < 14:
        raise ValueError("unknown or multiple profile assignments")
    decimal_id(fields[0])
    if fields[1:4] != [
        str(config.sriov_adapter_id),
        str(config.sriov_physical_port_id),
        config.sriov_logical_port_id,
    ]:
        raise ValueError("conflicting profile assignment")
    capacity, maximum = fields[12:14]
    if (
        not all(
            re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", value)
            for value in (capacity, maximum)
        )
        or not 0 < float(capacity) <= float(maximum) <= 100
    ):
        raise ValueError("invalid profile capacity")


async def check_sriov(call, inputs) -> list[Finding]:
    """Check both layers even after an interrupted run or one failed read."""
    document, connection = inputs
    try:
        config = _target(document, connection)
    except (KeyError, TypeError, ValueError, OSError) as error:
        raise StateUnreadable("ST23 target unavailable or mismatched") from error
    findings = []
    unread = [] if _complete(document) else ["ST23 incomplete dispatch evidence"]
    for label, read, source in (
        ("logical port", _port, connection),
        ("profile", _profile, call),
    ):
        try:
            if await read(source, config):
                findings.append(
                    Finding(
                        f"SR-IOV {label}",
                        "Assignment remains",
                        "Inspect ownership and reconcile manually.",
                    )
                )
        except (api.HMCError, OSError, KeyError, TypeError, ValueError, csv.Error):
            unread.append(f"ST23 {label} unreadable")
    if unread:
        raise StateUnreadable(", ".join(unread), findings)
    return findings
