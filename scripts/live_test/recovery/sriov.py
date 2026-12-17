"""Independent effective-port and profile witnesses for the SR-IOV arm."""

from __future__ import annotations

import csv
import re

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


def conflicting_dispatch(document, subtasks) -> bool:
    """Prevent a named selection from bypassing the independent witness."""
    run = document.get("run")
    group = run.get("group") if isinstance(run, dict) else None
    if group == "sriov":
        return subtasks != [SUBTASK]
    if subtasks and SUBTASK in subtasks:
        return False
    rows = document.get("results")
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("tool") == _BASELINE for row in rows
    )


def _complete(document):
    run = document["run"]
    rows = document.get("results")
    if run.get("group") not in (None, "sriov"):
        return False
    if run.get("partial") is not False or run["subtasks"].count(SUBTASK) != 1:
        return False
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    labels = [
        (row.get("subtask"), row.get("tool"))
        for row in rows
        if row.get("status") in ("PASS", "FAIL")
    ]
    completed = (
        "lp3 profile final check",
        "sriov cleanup: owner mismatch",
        "sriov cleanup: unassign failed",
        "sriov cleanup: effective removal failed",
    )
    return labels.count((SUBTASK, _BASELINE)) == 1 and any(
        (28, label) in labels for label in completed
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


async def _port(call, config):
    adapter = str(config.sriov_adapter_id)
    logical = config.sriov_logical_port_id
    system = config.system_name
    selector = {"adapter_id": adapter, "logical_port_id": logical}
    status, data = await call(
        "hmc_list_sriov_logical_ports", system_name_or_uuid=system, **selector
    )
    if (
        status != "PASS"
        or data["capability"] != "available"
        or data["resource_kind"] != "sriov_logical_port"
        or data["system"] != system
        or data["selector"] != selector | {"physical_port_id": None}
        or data["unavailable_reason"] is not None
    ):
        raise ValueError("unavailable or mismatched inventory")
    # Filtering by the parent would hide a conflicting second row.
    (row,) = data["items"]
    if (
        row["system"],
        row["adapter_id"],
        row["physical_port_id"],
        row["logical_port_id"],
    ) != (system, adapter, str(config.sriov_physical_port_id), logical):
        raise ValueError("unexpected logical port")
    return _assigned(row)


def _assigned(row):
    owner = row["owner_lpar"], row["owner_lpar_id"]
    capacities = row["capacity_percent"], row["maximum_capacity_percent"]
    if row["availability"] == "unconfigured":
        if owner == capacities == (None, None):
            return False
        raise ValueError("conflicting unconfigured port")
    if all(
        isinstance(value, str) and value.strip()
        for value in (*owner, row["availability"])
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
    for label, read in (("logical port", _port), ("profile", _profile)):
        try:
            if await read(call, config):
                findings.append(
                    Finding(
                        f"SR-IOV {label}",
                        "Assignment remains",
                        "Inspect ownership and reconcile manually.",
                    )
                )
        except (KeyError, TypeError, ValueError, csv.Error):
            unread.append(f"ST23 {label} unreadable")
    if unread:
        raise StateUnreadable(", ".join(unread), findings)
    return findings
