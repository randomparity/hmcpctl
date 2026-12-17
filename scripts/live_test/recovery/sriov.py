"""Independent effective-port and profile witnesses for the SR-IOV arm."""

from __future__ import annotations

import csv
import re

from hmcpctl import api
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
_TERMINALS = (
    "lp3 profile final check",
    "sriov cleanup: owner mismatch",
    "sriov cleanup: unassign failed",
    "sriov cleanup: effective removal failed",
)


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


# Each result label occurs at most once. Early exits skip stages, and the
# producer waits until cleanup to grade the two assignments.
_PRE_CLEANUP = "sriov pre-cleanup state"
_STAGES = (
    (23, _BASELINE),
    (23, "baseline-abort"),
    (23, "hmc_list_sriov_adapters (capability)"),
    (23, "hmc_list_sriov_adapters (health check)"),
    (23, "hmc_list_sriov_physical_ports (baseline)"),
    (23, "sriov physical port check"),
    (23, "sriov capacity check (pre-test)"),
    (23, "sriov assign arm"),
    (23, "hmc_list_sriov_logical_ports (baseline)"),
    (23, "sriov logical port baseline"),
    (23, "sriov logical port precondition"),
    (23, "lp3 profile sriov_eth_logical_ports (baseline)"),
    (23, "lp3 profile precondition"),
    (24, "hmc_assign_sriov_logical_port"),
    (25, "sriov post-assign state"),
    (25, "sriov owner check"),
    (25, "sriov capacity check"),
    (25, "sriov profile readback (informational)"),
    (26, "hmc_unassign_sriov_logical_port"),
    (26, "sriov post-unassign profile verify"),
    (26, "sriov post-unassign effective (informational)"),
    (26, "hmc_unassign_sriov_logical_port (verified)"),
    (27, "hmc_assign_sriov_logical_port (reassign)"),
    (27, "sriov post-reassign verify"),
    (28, _PRE_CLEANUP),
    (28, "sriov cleanup: port already unconfigured"),
    (28, "hmc_unassign_sriov_logical_port (cleanup)"),
    (28, "chhwres -o r (effective cleanup)"),
    (28, "hmc_list_sriov_logical_ports (final)"),
    (28, "sriov final inventory check"),
    *((28, label) for label in _TERMINALS),
    (28, "hmc_unassign_sriov_logical_port (cleanup verified)"),
    (25, "hmc_assign_sriov_logical_port (verified)"),
    (27, "hmc_assign_sriov_logical_port (reassign verified)"),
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
    return _ordered_markers([row for row in rows if row["subtask"] in _ARM_ROWS])


def _ordered_markers(rows):
    events = [(row["subtask"], row["tool"]) for row in rows]
    seen = set(events)
    if events != [event for event in _STAGES if event in seen]:
        return False
    checked = {row["tool"] for row in rows if row["status"] != "SKIP"}
    return (
        {_BASELINE, _PRE_CLEANUP} <= checked
        and sum((28, label) in seen for label in _TERMINALS) == 1
        and not checked.isdisjoint(_TERMINALS)
    )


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
    if (
        re.match(r"[0-9]+:[0-9]+:[0-9]+:[0-9a-f]+:", ports)
        and len(ports.split(":")) >= 14
    ):
        return True
    raise ValueError("unknown profile assignment")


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
