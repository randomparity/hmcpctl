"""Generate filtered hardware matrices and validate exact-candidate coverage offline."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import hardware_history as history
from capability_evidence import registry, schema
from live_test import profile_evidence
from live_test.arms import (
    dedicated_pcie,
    lpar_power,
    network,
    running_guest,
    storage,
    vmedia,
)
from live_test.arms import partition_profiles as profiles
from live_test.arms import storage_lifecycle as disks
from live_test.inventory import ROUND2_CORE

CORE_SOURCE = "docs/adr/0454-consumer-driven-release-verification.md"
ROOT = Path(__file__).resolve().parents[1]
PUBLIC_REFERENCE = re.compile(
    r"https://github\.com/randomparity/hmcpctl/(?:issues/\d+#issuecomment-\d+|"
    r"pull/\d+#issuecomment-\d+|releases/(?:tag|download)/v[0-9A-Za-z.+_-]+(?:/[0-9A-Za-z._-]+)?)"
)
TAG = re.compile(r"v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?")


class MatrixError(ValueError):
    """A filtered artifact cannot support the requested evidence claim."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise MatrixError(message)


def fields(value: object, names: set[str], label: str) -> dict[str, Any]:
    require(
        isinstance(value, dict) and set(value) == names,
        f"{label}: invalid fields; correct the input",
    )
    assert isinstance(value, dict)
    return value


def git(root: Path, *arguments: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("GIT_")
                },
                # A partial clone must fail offline instead of fetching missing evidence.
                "GIT_ALLOW_PROTOCOL": "",
                "GIT_NO_REPLACE_OBJECTS": "1",
            },
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise MatrixError(
            "cannot inspect candidate/tag; fetch the tested commit and annotated tag locally"
        ) from error
    return result.stdout.strip()


def load(path: Path) -> Any:
    try:
        with path.open("rb") as stream:
            raw = stream.read(16 * 1024 * 1024 + 1)
        require(
            len(raw) <= 16 * 1024 * 1024,
            "input exceeds 16 MiB; select a bounded artifact",
        )
        return json.loads(raw, object_pairs_hook=schema.unique_pairs)
    except (OSError, UnicodeError, ValueError, RecursionError) as error:
        raise MatrixError(
            "cannot parse artifact; correct its JSON, encoding or selected file"
        ) from error


def encoded(document: object) -> bytes:
    return (json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n").encode()


def digest(document: object) -> str:
    return hashlib.sha256(encoded(document)).hexdigest()


def core_operations(root: Path, candidate: str) -> set[str]:
    require(schema.matches(schema.SHA_1, candidate), "candidate must be a full SHA")
    source = git(root, "show", f"{candidate}:{CORE_SOURCE}")
    status = re.search(r"(?ms)^## Status\s*\n(.*?)(?=^## |\Z)", source)
    require(
        status
        and re.match(r"\s*Accepted\b", status[1])
        and "superseded" not in status[1].lower(),
        "candidate core ADR must be accepted",
    )
    tables = list(
        re.finditer(
            r"(?m)^\| Need \| Core operations \|\s*\n\|[^\n]+\|\s*\n((?:\|[^\n]+\|\s*\n)+)",
            source + "\n",
        )
    )
    require(
        len(tables) == 1,
        "candidate core table is missing or ambiguous; restore its canonical ADR",
    )
    operations = re.findall(r"`([^`]+)`", tables[0][1])
    require(
        all(
            re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", operation)
            for operation in operations
        ),
        "candidate core table has an invalid operation ID",
    )
    require(
        operations and len(operations) == len(set(operations)),
        "candidate core table is empty or ambiguous",
    )
    return set(operations)


def tokens(value: object, pattern: re.Pattern[str], label: str) -> list[str]:
    require(
        isinstance(value, list) and value, f"{label} must be a nonempty token array"
    )
    assert isinstance(value, list)
    require(
        all(schema.matches(pattern, item) for item in value),
        f"{label} contains an invalid token",
    )
    require(len(value) == len(set(value)), f"{label} contains duplicates")
    return value


_RELEASE_PROOFS = {
    **{
        operation: (
            identifier,
            "lpar-config",
            "st39-lpar-config",
            (*assertions, running_guest.RECOVERY)
            if operation.startswith("lpar.dlpar_")
            else assertions,
        )
        for operation, (identifier, assertions) in running_guest.PROOFS.items()
    },
    "lpar_profile.save_current": (
        "st46-hmc-save-current-partition-profile",
        "partition-profiles",
        "st46-partition-profile-lifecycle",
        ("fresh-profile-saved",),
    ),
    "lpar.power_on": (
        "st77-hmc-power-on-lpar",
        "lpar-netboot",
        "st77-product-netboot",
        ("network-boot-started",),
    ),
}


_STORAGE_PROOFS = {
    "storage.list_volume_groups": (
        "st3-hmc-list-volume-groups",
        storage.INVENTORY_SCENARIO,
        "not-required",
        {"configured-group-listed", "groups-match-vios", "no-free-space-diagnostic"},
    ),
    "storage.create_disk": (
        "st40-hmc-create-virtual-disk",
        disks.LIFECYCLE_SCENARIO,
        "passed",
        {
            "create-accepted",
            "volume-listed",
            "free-space-reduced",
            "baseline-volumes-kept",
        },
    ),
    "storage.map": (
        "st40-hmc-map-storage-to-lpar",
        disks.LIFECYCLE_SCENARIO,
        "passed",
        {"map-accepted", "mapping-listed", "baseline-mappings-kept"},
    ),
    "storage.detach_mapping": (
        "st40-hmc-detach-storage-mapping",
        disks.LIFECYCLE_SCENARIO,
        "not-required",
        {
            "detach-accepted",
            "mapping-absent",
            "mappings-equal-baseline",
            "adapters-equal-baseline",
            "volume-survives",
        },
    ),
    "storage.delete_disk": (
        "st40-hmc-delete-virtual-disk",
        disks.LIFECYCLE_SCENARIO,
        "not-required",
        {
            "refused-while-mapped",
            "delete-accepted",
            "volume-absent",
            "volumes-equal-baseline",
            "free-space-restored",
        },
    ),
}
# Attach is no core claim, so its own route proves it outside the release (#2603).
_ROUTE_PROOFS = {
    disks.CORE_GROUP: _STORAGE_PROOFS,
    disks.ATTACH_GROUP: {
        "storage.list_volume_groups": _STORAGE_PROOFS["storage.list_volume_groups"],
        "storage.attach_disk": (
            "st40-hmc-attach-disk-to-lpar",
            disks.ATTACH_SCENARIO,
            "passed",
            {"workflow-completed", "volume-listed", "mapping-listed"},
        ),
    },
}


def _validate_core_storage(value):
    from itertools import groupby

    from hmcpctl.tool_catalog import TOOL_SECURITY

    group, outcomes = value["group"], value["outcomes"]
    rows = disks.DISK_ROWS[group]
    tools = {**disks.READ_TOOLS, disks.SUBTASK: disks.row_tools(rows)}
    expected = {
        (task, TOOL_SECURITY[tool].operation)
        for task, names in tools.items()
        for tool in names
    }
    require(
        tuple(n for n, _ in groupby(row["subtask"] for row in outcomes))
        == disks.CORE_TASKS
        and all(row["status"] == "PASS" for row in outcomes)
        and {(row["subtask"], row["operation"]) for row in outcomes} == expected,
        f"inconsistent {group} activity",
    )
    require(
        [row["operation"] for row in outcomes if row["subtask"] == disks.SUBTASK]
        == [TOOL_SECURITY[label.partition(" ")[0]].operation for label in rows],
        f"inconsistent {group} disk cycle",
    )
    required = _ROUTE_PROOFS[group]
    require(
        sorted(
            row["operation"]
            for row in value["observations"]
            if row["id"].startswith(f"st{disks.SUBTASK}-")
        )
        == sorted(
            operation
            for operation, proof in required.items()
            if proof[0].startswith(f"st{disks.SUBTASK}-")
        ),
        f"{group} has missing, repeated or foreign disk proofs",
    )
    proofs = {row["operation"]: row for row in value["observations"]}
    for operation, (
        identifier,
        scenario,
        cleanup,
        assertions,
    ) in required.items():
        proof = proofs.get(operation)
        require(
            proof
            and proof["id"] == identifier
            and proof["scenario"] == scenario
            and proof["result"] == "passed"
            and proof["cleanup"] == cleanup
            and assertions <= set(proof["assertions"]),
            f"{group} lacks complete proof for {operation}",
        )


def validate_plan(document: object, root: Path, candidate: str) -> dict[str, Any]:
    from run_release_window import ARMS

    value = fields(
        document, {"format_version", "candidate", "arms", "requirements"}, "plan"
    )
    require(
        type(value["format_version"]) is int and value["format_version"] == 1,
        "unsupported plan version",
    )
    require(
        value["candidate"] == candidate,
        "plan candidate differs; obtain candidate-bound authorization",
    )
    arms = tokens(value["arms"], re.compile(r"[a-z][a-z0-9-]*"), "arms")
    require(set(arms) <= ARMS.keys(), "plan selects an unsupported named arm")
    require(
        isinstance(value["requirements"], list) and value["requirements"],
        "plan requirements are empty",
    )
    seen: set[tuple[str, str]] = set()
    for item in value["requirements"]:
        row = fields(item, {"operation", "scenario", "assertions"}, "requirement")
        require(
            schema.matches(re.compile(r"[a-z0-9_]+\.[a-z0-9_]+"), row["operation"]),
            "invalid required operation",
        )
        require(
            schema.matches(schema.SCENARIO_ID, row["scenario"]),
            "invalid required scenario",
        )
        tokens(row["assertions"], schema.ASSERTION_ID, "required assertions")
        key = row["operation"], row["scenario"]
        require(key not in seen, "duplicate requirement")
        seen.add(key)
    core = core_operations(root, candidate)
    require(
        {operation for operation, _ in seen} == core,
        "plan must exactly cover candidate core",
    )
    if core.intersection(_STORAGE_PROOFS):
        require("storage" in arms, "plan needs storage for core disk verification")
    for operation, (_, arm, scenario, assertions) in _RELEASE_PROOFS.items():
        if operation in core:
            require(
                arm in arms
                and any(
                    row["operation"] == operation
                    and row["scenario"] == scenario
                    and set(assertions) <= set(row["assertions"])
                    for row in value["requirements"]
                ),
                f"plan needs {arm} and {', '.join(assertions)} for {scenario}",
            )
    return value


def timestamp(value: object) -> datetime:
    require(
        schema.matches(schema.TIMESTAMP, value),
        "matrix timestamp must be canonical UTC",
    )
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError as error:
        raise MatrixError("invalid matrix calendar timestamp") from error
    require(parsed <= datetime.now(UTC), "matrix timestamp is in the future")
    return parsed


def _validate_outcomes(outcomes: list[Any]) -> Counter[tuple[str | None, str, str]]:
    coordinates: Counter[tuple[str | None, str, str]] = Counter()
    for item in outcomes:
        row = fields(item, {"operation", "subtask", "status"}, "outcome")
        require(
            row["operation"] is None
            or schema.matches(re.compile(r"[a-z0-9_]+\.[a-z0-9_]+"), row["operation"]),
            "invalid outcome operation",
        )
        require(
            type(row["subtask"]) is int and row["subtask"] >= 0,
            "invalid outcome subtask",
        )
        require(
            schema.one_of(row["status"], {"PASS", "FAIL", "SKIP"}),
            "invalid outcome status",
        )
        coordinates[(row["operation"], f"st{row['subtask']}", row["status"])] += 1
    return coordinates


def _validate_observation_outcomes(value: dict[str, Any]) -> None:
    from live_test import cli

    coordinates = _validate_outcomes(value["outcomes"])
    for row in sorted(
        value["observations"], key=lambda row: row["scenario"] == cli.SCENARIO
    ):
        subtask = row["id"].split("-", 1)[0]
        status = "PASS" if row["result"] == "passed" else "FAIL"
        coordinate = (row["operation"], subtask, status)
        if (
            not coordinates[coordinate]
            and row["scenario"] == cli.SCENARIO
            and row["operation"] in cli.LABELS
        ):
            coordinate = (None, subtask, status)
        require(
            coordinates[coordinate] > 0,
            "observation lacks a matching operation/subtask/status outcome",
        )
        coordinates[coordinate] -= 1


_ROUND2_ACTIVITY = {
    0: ("lpar.get", "lpar.get_description", "lpar.get_proc_compat", "vios.list"),
    1: (
        "console.list_resources",
        "system.list",
        "system.get",
        "lpar.list",
        "lpar.get",
        "vios.list",
        "capacity.report",
        "lpar.list_ownership",
        "boot_order.read",
        "lpar.get_state",
        "lpar.list_refcodes",
    ),
    4: ("lpar.get_description",),
    8: (
        "lpar.create",
        "lpar.get",
        "lpar.power_on",
        "job.wait",
        "lpar.get_state",
        "lpar.power_off",
        "job.wait",
        "lpar.delete",
        "lpar.list",
    ),
    10: (
        "lpar.get_description",
        "lpar.set_description",
        "lpar.get_description",
        "lpar.set_description",
    ),
    12: ("job.get", "job.wait"),
}


def _check_round2_job(rows):
    from live_test.arms import lpar, metrics

    expected = [
        "hmc_power_on_lpar",
        "hmc_wait_for_job (power on)",
        "hmc_get_lpar_state (activation)",
        "hmc_power_off_lpar",
        "hmc_wait_for_job (power off)",
    ]
    power = [
        row for row in rows if row.get("subtask") == 8 and row.get("tool") in expected
    ]
    checks = [row for row in rows if row.get("subtask") == 12]
    require(
        [row.get("tool") for row in power] == expected
        and [row.get("tool") for row in checks] == ["hmc_get_job", "hmc_wait_for_job"],
        "missing or misordered ST8 power or ST12 job checks",
    )
    on, activated, state, off, stopped = (row.get("data") for row in power)
    original = lpar.core_submission_id(on, power_on=True)
    shutdown = lpar.core_submission_id(off, power_on=False)
    require(
        original
        and shutdown
        and original != shutdown
        and metrics.confirms_core_job(activated, original)
        and lpar.scratch_activated(state)
        and metrics.confirms_core_job(stopped, shutdown)
        and all(metrics.confirms_core_job(row.get("data"), original) for row in checks),
        "ST8 needs distinct successful power jobs, activation and matching ST12 replies",
    )


def _validate_core_round2(value):
    require(
        value["outcomes"]
        == [
            {"subtask": task, "operation": operation, "status": "PASS"}
            for task, operations in _ROUND2_ACTIVITY.items()
            for operation in operations
        ],
        "inconsistent round2-core activity",
    )
    proofs = {row["operation"]: row for row in value["observations"]}
    witnesses = _GROUP_WITNESSES["round2"]
    require(
        len(value["observations"]) == len(witnesses),
        "incomplete round2-core observations",
    )
    for task, operation, assertion in witnesses:
        proof = proofs.get(operation)
        required = {assertion}
        if task == 10:
            required.add("probe-description-read-back")
        if task == 12:
            required.update(("job-found", "job-status-successful"))
        require(
            proof
            and proof["id"].startswith(f"st{task}-")
            and proof["result"] == "passed"
            and proof["cleanup"] == ("passed" if task == 10 else "not-required")
            and required <= set(proof["assertions"]),
            f"round2-core lacks complete proof for {operation}",
        )


def _validate_core_profiles(value):
    from live_test import runner

    expected = profile_evidence.CORE_OPERATIONS
    require(
        value["outcomes"]
        == [{"operation": op, "subtask": 46, "status": "PASS"} for op in expected]
        and [r["operation"] for r in value["observations"]] == list(expected),
        "inconsistent core profile activity",
    )
    for row in value["observations"]:
        operation = row["operation"]
        action = operation.split(".")[1]
        tool = f"hmc_{action}_partition_profile" + ("s" if action == "list" else "")
        required = {"original-baseline-restored"}
        if action == "save_current":
            required.add("fresh-profile-saved")
        require(
            row["scenario"] == profiles.SCENARIO
            and row["id"] == runner._observation_id(46, tool)
            and row["result"] == "passed"
            and row["cleanup"] == "passed"
            and set(row["assertions"]) == required,
            "inconsistent core profile assertions",
        )


#: Every ST29 inventory read in route order, with all the assertions it can hold.
_INVENTORY_PROOFS = {
    "hmc_list_dedicated_pcie_slots": (
        "pcie.list_dedicated_slots",
        {"slot-rows-identified", "owners-normalized"},
    ),
    "hmc_list_io_slots": (
        "io_slot.list",
        {"slot-rows-identified", "matches-dedicated-inventory", "class-filter-exact"},
    ),
    "hmc_list_sriov_adapters": (
        "pcie.list_sriov_adapters",
        {"capability-available", "adapter-rows-parsed", "adapter-filter-selects-one"},
    ),
    "hmc_list_sriov_physical_ports": (
        "pcie.list_sriov_physical_ports",
        {
            "capability-available",
            "ports-listed",
            "granularity-positive",
            "adapter-required-refused",
        },
    ),
    "hmc_list_sriov_logical_ports": (
        "pcie.list_sriov_logical_ports",
        {
            "capability-available",
            "ports-belong-to-adapter",
            "parents-are-listed-ports",
            "configured-capacity-bounded",
        },
    ),
    "hmc_list_vnics": ("vnic.list", {"vnic-rows-parsed"}),
}


def _validate_core_inventory(value):
    from live_test import runner

    task = dedicated_pcie.INVENTORY_SUBTASK
    expected = [
        {
            "operation": operation,
            "id": runner._observation_id(task, tool),
            "scenario": "st29-pcie-inventory",
            "result": "passed",
            "cleanup": "not-required",
            "assertions": assertions,
        }
        for tool, (operation, assertions) in _INVENTORY_PROOFS.items()
    ]
    observed = [
        {key: row[key] for key in expected[0]} | {"assertions": set(row["assertions"])}
        for row in value["observations"]
    ]
    require(
        value["outcomes"]
        == [
            {"operation": row["operation"], "subtask": task, "status": "PASS"}
            for row in expected
        ]
        # A system where no partition has a vNIC passes without a vNIC observation.
        and observed in (expected, expected[:-1]),
        "incomplete dedicated-core inventory: a required read failed or was skipped",
    )


#: Every ST41 proof of the release route in order, with all the assertions it can hold.
_POWER_PROOFS = {
    "hmc_create_lpar": (
        "lpar.create",
        {
            "units-over-vcpus-refused",
            "memory-over-configurable-refused",
            "resources-read-back",
            "ownership-stamped",
            "duplicate-name-refused",
        },
    ),
    "hmc_power_on_lpar": (
        "lpar.power_on",
        {
            "profile-activation-reached-firmware",
            "running-reported-without-job",
            "current-configuration-reached-firmware",
        },
    ),
    "hmc_capture_lpar_console": (
        "lpar.capture_console",
        {"console-captured", "console-released"},
    ),
    "hmc_power_off_lpar": (
        "lpar.power_off",
        {"delayed-shutdown-not-activated", "immediate-shutdown-not-activated"},
    ),
    "hmc_power_lpar": (
        "lpar.power",
        {
            "start-completed-activated",
            "restart-immediate-completed-activated",
            "stop-immediate-completed-not-activated",
            "repeat-stop-already-in-state",
            "same-request-replays",
        },
    ),
    "hmc_delete_lpar": (
        "lpar.delete",
        {
            "activated-delete-refused",
            "partition-kept",
            "delete-call-succeeded",
            "lpar-name-absent",
        },
    ),
}
#: The steps before those proofs. A baseline row names no operation, so it is None.
_POWER_STEPS = (
    None,
    *["lpar.create"] * 4,
    *["lpar.power_on"] * 2,
    "lpar.delete",
    "lpar.capture_console",
    "lpar.power_off",
    "lpar.power_on",
    "lpar.power_off",
    *["lpar.power", "operation.status"] * 5,
    "lpar.delete",
    None,
)


def _validate_core_power(value):
    from live_test import runner

    task = lpar_power.SUBTASK
    proofs = [
        {
            "operation": operation,
            "id": runner._observation_id(task, tool),
            "scenario": lpar_power.SCENARIO,
            "result": "passed",
            "cleanup": "passed",
            "assertions": assertions,
        }
        for tool, (operation, assertions) in _POWER_PROOFS.items()
    ]
    observed = [
        {key: row[key] for key in proofs[0]} | {"assertions": set(row["assertions"])}
        for row in value["observations"]
    ]
    require(
        value["outcomes"]
        == [
            {"operation": operation, "subtask": task, "status": "PASS"}
            for operation in (*_POWER_STEPS, *(row["operation"] for row in proofs))
        ]
        and observed == proofs,
        "incomplete lpar-power-core route: a required step failed or was skipped",
    )


#: Every ST16, ST18 and ST19 proof of the release media route in order, with its cleanup
#: and all the assertions it can hold.
_MEDIA_PROOFS = (
    (
        16,
        "hmc_get_media_repository",
        "media.get_repository",
        "not-required",
        {"repository-named", "repository-size-positive"},
    ),
    (
        18,
        "hmc_list_optical_media",
        "media.list",
        "not-required",
        {"uploaded-media-listed"},
    ),
    (
        18,
        "hmc_upload_iso",
        "media.upload_iso",
        "passed",
        {"upload-accepted", "media-listed", "reupload-refused"},
    ),
    (
        19,
        "hmc_list_optical_media",
        "media.list",
        "not-required",
        {"media-entries-named"},
    ),
    (
        19,
        "hmc_list_optical_mappings",
        "media.list_mappings",
        "not-required",
        {"mounted-media-listed"},
    ),
    (
        19,
        "hmc_unmount_optical_media",
        "media.unmount",
        "not-required",
        {
            "unmount-accepted",
            "mapping-absent",
            "mappings-equal-baseline",
            "adapters-equal-baseline",
        },
    ),
    (
        19,
        "hmc_mount_optical_media",
        "media.mount",
        "passed",
        {"mount-accepted", "mapping-listed", "baseline-mappings-kept"},
    ),
    (
        19,
        "hmc_delete_optical_media",
        "media.delete",
        "not-required",
        {
            "refused-while-mounted",
            "delete-accepted",
            "media-absent",
            "media-equal-baseline",
        },
    ),
    (
        19,
        "hmc_create_optical_media",
        "media.create",
        "passed",
        {"create-accepted", "media-listed", "size-matches", "baseline-media-kept"},
    ),
)
#: ST16 reads the groups of every VIOS when there are several, then the repository of
#: each group on the chosen one.
_MEDIA_DISCOVERY = re.compile(
    r"vios\.list(?: storage\.list_volume_groups)* lpar\.get "
    r"storage\.list_volume_groups(?: media\.get_repository)+"
)
_MEDIA_STEPS = [
    (
        18,
        (
            "media.list media.upload_iso media.list media.list media.list "
            "media.upload_iso media.delete media.list media.upload_iso"
        ),
    ),
    (
        19,
        (
            "lpar.get_state media.get_repository media.list media.list "
            "storage.list_mappings command.run command.run media.create media.list "
            "media.mount media.list_mappings media.list_mappings storage.list_mappings "
            "media.list media.delete media.unmount media.list_mappings "
            "storage.list_mappings command.run command.run media.unmount media.mount "
            "storage.list_mappings media.delete media.list media.get_repository "
            "media.delete media.create"
        ),
    ),
]


def _validate_core_media(value):
    from live_test import runner

    scenarios = {
        16: vmedia.REPOSITORY_SCENARIO,
        18: vmedia.UPLOAD_SCENARIO,
        19: vmedia.ROUND_TRIP_SCENARIO,
    }
    expected = [
        {
            "operation": operation,
            "id": runner._observation_id(task, tool),
            "scenario": scenarios[task],
            "result": "passed",
            "cleanup": cleanup,
            "assertions": assertions,
        }
        for task, tool, operation, cleanup, assertions in _MEDIA_PROOFS
    ]
    observed = [
        {key: row[key] for key in expected[0]} | {"assertions": set(row["assertions"])}
        for row in value["observations"]
    ]
    (first, discovery), *steps = [
        (task, " ".join(str(row["operation"]) for row in rows))
        for task, rows in itertools.groupby(
            value["outcomes"], key=lambda row: row["subtask"]
        )
    ] or [(None, "")]
    require(
        all(row["status"] == "PASS" for row in value["outcomes"])
        and first == 16
        and _MEDIA_DISCOVERY.fullmatch(discovery)
        and steps == _MEDIA_STEPS
        # An empty repository proves no entry, so its listing leaves no observation.
        and observed in (expected, expected[:3] + expected[4:]),
        "incomplete vmedia-core route: a required step failed or was skipped",
    )


#: Every ST2 proof of the Ethernet route in order. An empty listing proves nothing, so
#: each but the switches may be absent.
_NETWORK_READS = (
    ("hmc_list_virtual_switches", "network.list_switches", "switch-ids-integral"),
    ("hmc_list_virtual_networks", "network.list_networks", "vlan-ids-in-range"),
    ("hmc_list_network_bridges", "network.list_bridges", "bridge-entries-identified"),
    ("hmc_list_sea_adapters", "network.list_sea", "eth-rows-parsed"),
    ("hmc_list_fc_ports", "network.list_fc_ports", "fc-rows-parsed"),
    (
        "hmc_list_vios_fc_port_labels",
        "vios_label.list_fc_ports",
        "fc-port-rows-parsed",
    ),
    (
        "hmc_list_vios_vfc_group_labels",
        "vios_label.list_vfc_groups",
        "group-rows-parsed",
    ),
    ("hmc_list_adapters", "adapter.list", "adapter-entries-identified"),
)
#: Every ST9 proof of the Ethernet route in order, with all the assertions it can hold.
_NETWORK_PROOFS = (
    (
        "hmc_add_network_adapter",
        "adapter.add_network",
        "st9-client-network-adapter",
        {"adapter-added", "pvid-matches"},
    ),
    (
        "hmc_delete_adapter",
        "adapter.delete",
        "st9-client-network-adapter",
        {"delete-accepted", "adapters-equal-baseline"},
    ),
    (
        "hmc_create_virtual_network",
        "network.create_network",
        "st9-virtual-network-round-trip",
        {"create-accepted", "network-listed"},
    ),
    (
        "hmc_delete_virtual_network",
        "network.delete_network",
        "st9-virtual-network-round-trip",
        {"delete-accepted", "networks-equal-baseline"},
    ),
)
#: The operations of each subtask's rows. A row that sums up a check names none.
_NETWORK_STEPS = [
    (
        2,
        (
            "network.list_switches network.list_networks network.list_bridges "
            "network.list_sea network.list_fc_ports vios_label.list_fc_ports "
            "vios_label.list_vfc_groups adapter.list adapter.list adapter.list "
            "adapter.list adapter.list console.info system.get command.run lpar.get "
            "lpar.list vios.list network.list_switches network.list_networks None"
        ),
    ),
    (
        9,
        (
            "command.run system.get lpar.get network.list_networks "
            "network.list_switches vios.list adapter.list console.info lpar.list "
            "network.list_switches network.create_network network.list_networks "
            "network.list_switches adapter.add_network adapter.list command.run "
            "lpar.get adapter.list adapter.delete adapter.list command.run lpar.get "
            "adapter.add_network adapter.delete network.list_networks "
            "network.delete_network network.list_networks network.create_network "
            "network.delete_network network.list_networks None adapter.list None"
        ),
    ),
]


def _validate_core_network(value):
    from live_test import runner

    proofs = [
        (network.INVENTORY_SUBTASK, tool, operation, "not-required")
        + (network.INVENTORY_SCENARIO, {assertion})
        for tool, operation, assertion in _NETWORK_READS
    ] + [
        (network.SUBTASK, tool, operation, "passed", scenario, assertions)
        for tool, operation, scenario, assertions in _NETWORK_PROOFS
    ]
    expected = [
        {
            "operation": operation,
            "id": runner._observation_id(task, tool),
            "scenario": scenario,
            "result": "passed",
            "cleanup": cleanup,
            "assertions": assertions,
        }
        for task, tool, operation, cleanup, scenario, assertions in proofs
    ]
    observed = [
        {key: row[key] for key in expected[0]} | {"assertions": set(row["assertions"])}
        for row in value["observations"]
    ]
    steps = [
        (task, " ".join(str(row["operation"]) for row in rows))
        for task, rows in itertools.groupby(
            value["outcomes"], key=lambda row: row["subtask"]
        )
    ]
    optional = expected[1 : len(_NETWORK_READS)]
    require(
        all(row["status"] == "PASS" for row in value["outcomes"])
        and steps == _NETWORK_STEPS
        and observed
        == [row for row in expected if row in observed or row not in optional],
        "incomplete network-core route: a required step failed or was skipped",
    )


def validate_matrix(document: object) -> dict[str, Any]:
    value = fields(
        document,
        {
            "format_version",
            "tested_commit",
            "tree_clean",
            "partial",
            "group",
            "finished",
            "observations",
            "outcomes",
        },
        "matrix",
    )
    require(
        type(value["format_version"]) is int and value["format_version"] == 1,
        "unsupported matrix version",
    )
    require(
        schema.matches(schema.SHA_1, value["tested_commit"]),
        "matrix tested commit must be a full SHA",
    )
    require(
        type(value["tree_clean"]) is bool and type(value["partial"]) is bool,
        "matrix attribution flags must be booleans",
    )
    require(
        schema.matches(re.compile(r"[a-z][a-z0-9-]*"), value["group"]),
        "invalid matrix group",
    )
    finished = timestamp(value["finished"])
    require(
        isinstance(value["observations"], list) and isinstance(value["outcomes"], list),
        "matrix rows must be arrays",
    )
    seen: set[str] = set()
    for item in value["observations"]:
        row = fields(
            item,
            {
                "operation",
                "id",
                "scenario",
                "observed_at",
                "result",
                "cleanup",
                "assertions",
            },
            "observation",
        )
        for key, pattern in (
            ("operation", re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")),
            ("id", schema.OBSERVATION_ID),
            ("scenario", schema.SCENARIO_ID),
        ):
            require(schema.matches(pattern, row[key]), f"invalid observation {key}")
        require(row["id"] not in seen, "duplicate matrix observation identity")
        seen.add(row["id"])
        require(
            timestamp(row["observed_at"]) <= finished,
            "observation is after run completion",
        )
        require(
            schema.one_of(row["result"], {"passed", "failed"}),
            "invalid observation result",
        )
        require(
            schema.one_of(row["cleanup"], schema.CLEANUP), "invalid observation cleanup"
        )
        require(
            isinstance(row["assertions"], list)
            and all(
                schema.matches(schema.ASSERTION_ID, token)
                for token in row["assertions"]
            ),
            "invalid held assertions",
        )
        require(
            len(row["assertions"]) == len(set(row["assertions"])),
            "duplicate held assertions",
        )
        require(
            row["result"] != "passed"
            or (row["assertions"] and row["cleanup"] in {"passed", "not-required"}),
            "passed observation lacks asserted postconditions or cleanup",
        )
    _validate_observation_outcomes(value)
    if value["group"] == ROUND2_CORE:
        _validate_core_round2(value)
    if value["group"] in disks.ROUTES:
        _validate_core_storage(value)
    if value["group"] == profiles.CORE_GROUP:
        _validate_core_profiles(value)
    if value["group"] == dedicated_pcie.CORE_GROUP:
        _validate_core_inventory(value)
    if value["group"] == lpar_power.CORE_GROUP:
        _validate_core_power(value)
    if value["group"] == vmedia.CORE_GROUP:
        _validate_core_media(value)
    if value["group"] == network.CORE_GROUP:
        _validate_core_network(value)
    return value


def _candidate_operations(root: Path, candidate: str) -> set[str]:
    try:
        document = json.loads(
            git(root, "show", f"{candidate}:docs/capabilities/operations.json"),
            object_pairs_hook=schema.unique_pairs,
        )
    except (ValueError, RecursionError) as error:
        raise MatrixError(
            "candidate operation inventory is invalid; restore its canonical file"
        ) from error
    value = fields(
        document, {"format_version", "operations"}, "candidate operation inventory"
    )
    require(
        type(value["format_version"]) is int and value["format_version"] == 1,
        "invalid candidate operation inventory version",
    )
    require(
        isinstance(value["operations"], list),
        "candidate operation inventory must be an array",
    )
    operations = []
    for row in value["operations"]:
        require(
            isinstance(row, dict)
            and schema.matches(
                re.compile(r"[a-z0-9_]+\.[a-z0-9_]+"), row.get("operation")
            ),
            "invalid candidate inventory operation",
        )
        operations.append(row["operation"])
    require(
        operations and len(operations) == len(set(operations)),
        "candidate operation inventory is empty or ambiguous",
    )
    return set(operations)


def _require_named_proofs(value):
    for proof in value["observations"]:
        if proof["operation"] in _RELEASE_PROOFS:
            identifier, arm, scenario, assertions = _RELEASE_PROOFS[proof["operation"]]
            if proof["scenario"] == scenario:
                require(
                    value["group"]
                    == (profiles.CORE_GROUP if arm == profiles.GROUP else arm)
                    and proof["id"] == identifier
                    and proof["cleanup"] == "passed"
                    and set(assertions) <= set(proof["assertions"]),
                    "missing named release proof",
                )


def _require_assertions(requirements, observations):
    by_scenario: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in observations:
        by_scenario.setdefault((row["operation"], row["scenario"]), []).append(row)
    for requirement in requirements:
        matches = by_scenario.get(
            (requirement["operation"], requirement["scenario"]), []
        )
        require(
            matches and all(row["result"] == "passed" for row in matches),
            "required scenario is missing or failed",
        )
        assertions = set(requirement["assertions"])
        require(
            any(assertions <= set(row["assertions"]) for row in matches),
            "required asserted postconditions are missing",
        )


# Recording sites, not dispatch numbers, identify the required scenario. In
# particular ST41 and ST77 both exercise power_on with different witnesses.
_GROUP_WITNESSES = {
    "round2": (
        (1, "system.list", "system-list-non-empty"),
        (1, "system.get", "system-uuid-present"),
        (1, "lpar.list", "lpar-list-non-empty"),
        (1, "lpar.get", "lpar-uuid-present"),
        (1, "capacity.report", "boundary-system-reported"),
        (1, "vios.list", "vios-list-non-empty"),
        (1, "lpar.list_ownership", "test-partition-listed"),
        (1, "boot_order.read", "boot-order-names-partition"),
        (1, "lpar.get_state", "partition-state-returned"),
        (1, "lpar.list_refcodes", "partition-refcodes-returned"),
        (4, "lpar.get_description", "description-is-text"),
        (10, "lpar.set_description", "baseline-description-restored"),
        (12, "job.get", "job-identity-matches"),
        (12, "job.wait", "job-identity-matches"),
    ),
    "network": (
        (2, "network.list_switches", "switch-ids-integral"),
        (9, "adapter.add_network", "adapter-added"),
    ),
    "dedicated": (
        (29, "pcie.list_sriov_adapters", "adapter-rows-parsed"),
        (29, "pcie.list_sriov_logical_ports", "ports-belong-to-adapter"),
    ),
    "sriov": (
        (25, "sriov.assign_logical_port", "logical-port-configured"),
        (26, "sriov.unassign_logical_port", "profile-ports-cleared"),
    ),
    "storage": (
        (3, "storage.list_volume_groups", "groups-match-vios"),
        (40, "storage.create_disk", "volume-listed"),
        (40, "storage.map", "mapping-listed"),
        (40, "storage.detach_mapping", "mapping-absent"),
        (40, "storage.delete_disk", "volume-absent"),
    ),
    "vmedia": (
        (18, "media.upload_iso", "upload-accepted"),
        (18, "media.list", "uploaded-media-listed"),
        (19, "media.mount", "mapping-listed"),
        (19, "media.unmount", "mapping-absent"),
        (19, "media.delete", "media-absent"),
        (19, "media.list_mappings", "mounted-media-listed"),
    ),
    "lpar-power": (
        (41, "lpar.create", "ownership-stamped"),
        (41, "lpar.power_on", "profile-activation-reached-firmware"),
        (41, "lpar.power_off", "immediate-shutdown-not-activated"),
        (41, "lpar.capture_console", "console-released"),
        (41, "lpar.delete", "lpar-name-absent"),
    ),
    "logical-workflow": (
        (73, "provision.lpar", "workflow-completed"),
        (73, "lpar.inspect", "reports-the-owned-mapping"),
        (73, "lpar.prepare_host_handoff", "hold-placed"),
        (73, "lpar.power", "started-with-the-change"),
        (73, "lpar.decommission", "resource-deleted"),
    ),
}


def _group_requirements(plan, arm):
    sites = registry.discover_observation_sites()
    route = {}
    for group, witnesses in _GROUP_WITNESSES.items():
        for task, operation, assertion in witnesses:
            scenario = sites.get((operation, task))
            require(scenario, "release recording site is missing")
            route[operation, scenario] = group, {assertion}
    for operation, (_, group, scenario, assertions) in _RELEASE_PROOFS.items():
        route[operation, scenario] = group, set(assertions)
    require(
        {owner for owner, _ in route.values()} == set(plan["arms"]),
        "use the full release group plan",
    )
    requirements = {
        (row["operation"], row["scenario"]): row for row in plan["requirements"]
    }
    require(
        requirements.keys() == route.keys(), "full release scenario coverage required"
    )
    for key, (_, assertions) in route.items():
        require(
            assertions == set(requirements[key]["assertions"]),
            "release plan assertions differ",
        )
    return [row for key, row in requirements.items() if route[key][0] == arm]


def check_group(plan: dict, arm: str, matrix: dict, root: Path) -> None:
    """Verify one arm's witnesses in the context of the entire candidate plan."""
    from run_release_window import _release_group

    candidate = git(root, "rev-parse", "HEAD")
    validate_plan(plan, root, candidate)
    required = _group_requirements(plan, arm)
    value = validate_matrix(matrix)
    require(
        required
        and value["group"] == _release_group(arm)
        and value["tested_commit"] == candidate
        and value["tree_clean"]
        and not value["partial"]
        and not git(root, "status", "--porcelain", "--untracked-files=all"),
        "check original clean candidate and group",
    )
    registered = _candidate_operations(root, candidate)
    require(
        all(
            row["status"] == "PASS"
            and (row["operation"] is None or row["operation"] in registered)
            for row in value["outcomes"]
        )
        and all(
            row["result"] == "passed" and row["operation"] in registered
            for row in value["observations"]
        ),
        "failed, skipped or unregistered group result",
    )
    _require_named_proofs(value)
    _require_assertions(required, value["observations"])


def qualify(
    plan: dict[str, Any], matrices: list[dict[str, Any]], root: Path
) -> dict[str, Any]:
    validate_plan(plan, root, plan.get("candidate", ""))
    arms: set[str] = set()
    required = {row["operation"] for row in plan["requirements"]}
    registered = _candidate_operations(root, plan["candidate"])
    require(required <= registered, "candidate core contains an unregistered operation")
    observations = []
    for document in matrices:
        value = validate_matrix(document)
        require(
            value["tested_commit"] == plan["candidate"]
            and value["tree_clean"] is True
            and value["partial"] is False,
            "matrix is not complete clean exact-candidate evidence",
        )
        require(value["group"] != "storage", "full storage cannot qualify a release")
        require(
            value["group"] != disks.ATTACH_GROUP,
            "storage-attach cannot qualify a release",
        )
        require(
            value["group"] != profiles.GROUP,
            "full profile lifecycle cannot qualify a release",
        )
        require(value["group"] != "round2", "full round2 cannot qualify a release")
        require(
            value["group"] != "dedicated", "full dedicated cannot qualify a release"
        )
        require(
            value["group"] != lpar_power.GROUP,
            "full lpar-power cannot qualify a release",
        )
        require(
            value["group"]
            not in (vmedia.GROUP, vmedia.REPOSITORY_GROUP, vmedia.BOOT_GROUP),
            f"{value['group']} cannot qualify a release",
        )
        require(
            value["group"] != network.GROUP, "full network cannot qualify a release"
        )
        arm = {
            ROUND2_CORE: "round2",
            lpar_power.CORE_GROUP: lpar_power.GROUP,
            vmedia.CORE_GROUP: vmedia.GROUP,
            network.CORE_GROUP: network.GROUP,
            disks.CORE_GROUP: "storage",
            dedicated_pcie.CORE_GROUP: "dedicated",
            profiles.CORE_GROUP: profiles.GROUP,
        }.get(value["group"], value["group"])
        require(
            arm in plan["arms"] and arm not in arms,
            "matrix arm is unselected or repeated",
        )
        arms.add(arm)
        require(
            all(
                row["operation"] is None or row["operation"] in registered
                for row in value["outcomes"]
            )
            and all(row["operation"] in registered for row in value["observations"]),
            "matrix operation is not registered in the tested candidate",
        )
        require(
            not any(
                row["status"] != "PASS"
                and (row["operation"] is None or row["operation"] in required)
                for row in value["outcomes"]
            ),
            "required or unattributed result failed/skipped",
        )
        _require_named_proofs(value)
        observations.extend(value["observations"])
    require(arms == set(plan["arms"]), "selected arm matrix is missing")
    _require_assertions(plan["requirements"], observations)
    return {"format_version": 1, "plan": plan, "matrices": matrices}


def bind_release(
    coverage: dict[str, Any], tag: str, reference: str, root: Path
) -> dict[str, Any]:
    fields(coverage, {"format_version", "plan", "matrices"}, "coverage")
    require(
        type(coverage["format_version"]) is int and coverage["format_version"] == 1,
        "invalid coverage version",
    )
    qualify(coverage["plan"], coverage["matrices"], root)
    require(
        schema.matches(TAG, tag) and schema.matches(PUBLIC_REFERENCE, reference),
        "invalid tag or public matrix reference",
    )
    tag_ref = f"refs/tags/{tag}"
    tag_objects = []
    for line in git(
        root, "for-each-ref", "--format=%(refname)%09%(objectname)", tag_ref
    ).split("\n"):
        name, separator, object_id = line.partition("\t")
        if separator and name == tag_ref:
            tag_objects.append(object_id)
    require(
        len(tag_objects) == 1 and schema.matches(schema.SHA_1, tag_objects[0]),
        "release requires the exact tag ref; fetch its annotated tag locally",
    )
    tag_object = tag_objects[0]
    require(
        git(root, "cat-file", "-t", tag_object) == "tag",
        "release requires an annotated tag",
    )
    require(
        git(root, "rev-parse", f"{tag_object}^{{commit}}")
        == coverage["plan"]["candidate"],
        "tag targets a different tested commit",
    )
    return {
        "format_version": 1,
        "tag": tag,
        "reference": reference,
        "coverage": coverage,
    }


def _tag_order(value: dict[str, Any]) -> tuple[Any, ...]:
    version, separator, prerelease = value["tag"][1:].split("+", 1)[0].partition("-")
    identifiers = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease.split(".")
    )
    return (*map(int, version.split(".")), not separator, identifiers)


def release_evidence(root: Path, inventory: Path) -> dict[str, Any]:
    records = []
    for path in sorted((inventory / "releases").glob("*.json")):
        value = fields(
            load(path),
            {"format_version", "tag", "reference", "coverage"},
            "release evidence",
        )
        require(
            type(value["format_version"]) is int
            and value["format_version"] == 1
            and path.stem == value["tag"],
            "invalid retained release identity",
        )
        require(
            value
            == bind_release(value["coverage"], value["tag"], value["reference"], root),
            "retained release evidence differs",
        )
        records.append(value)
    result: dict[str, Any] = {}
    for value in sorted(records, key=_tag_order):
        matrix_digests = [digest(item) for item in value["coverage"]["matrices"]]
        for requirement in value["coverage"]["plan"]["requirements"]:
            result[requirement["operation"]] = {
                "tag": value["tag"],
                "tested_commit": value["coverage"]["plan"]["candidate"],
                "reference": value["reference"],
                "matrix_sha256": list(matrix_digests),
            }
    return result


def append_history(root: Path, matrix: dict[str, Any], reference: str) -> int:
    value = validate_matrix(matrix)
    require(
        value["tree_clean"] is True and value["partial"] is False,
        "history requires complete clean attribution",
    )
    require(
        schema.matches(PUBLIC_REFERENCE, reference),
        "history requires a public matrix reference",
    )
    context = history.context_at(root)
    path = root / "docs/capabilities/hardware-history.json"
    existing = history.validate_history(history.load_json(path), context)
    candidates = []
    existing_ids = {row["id"] for row in existing}
    matrix_digest = digest(value)
    for row in value["observations"]:
        event = "row-" + row["id"]
        if row["result"] != "passed":
            require(
                history.record_identity(reference, event) not in existing_ids,
                "source outcome conflicts with positive history",
            )
            continue
        record = {key: row[key] for key in ("operation", "scenario", "observed_at")}
        record.update(
            id=history.record_identity(reference, event),
            tested_commit=value["tested_commit"],
            provenance={
                "kind": "generated-matrix",
                "reference": reference,
                "source_sha256": matrix_digest,
                "event": event,
                "limitations": [],
                "recovery_reference": None,
            },
        )
        candidates.append(history.validate_record(record, context))
    try:
        merged = history.merge_observations(existing, candidates, [])
    except history.HistoryError as error:
        raise MatrixError(str(error)) from error
    if merged != existing:
        history.atomic_write(path, {"format_version": 1, "observations": merged})
    return len(merged) - len(existing)


def source_time(value: object) -> datetime:
    try:
        require(isinstance(value, str), "invalid source timestamp")
        assert isinstance(value, str)
        parsed = datetime.fromisoformat(value)
        offset = parsed.utcoffset()
        require(
            offset is not None and offset.total_seconds() == 0,
            "source timestamp must be UTC",
        )
        return parsed
    except (ValueError, TypeError) as error:
        raise MatrixError("invalid source recording timestamp") from error


def _recording_tool(
    record: dict[str, Any],
    result: dict[str, Any],
    sites: dict[tuple[str, int], str],
    labels: dict[tuple[str, int], set[str]],
    *,
    is_cli: bool,
) -> str | None:
    from live_test import cli, runner

    tool, operation = result["tool"], record["operation"]
    scenario = record["observation"].get("scenario")
    if is_cli:
        if (
            result["subtask"] != 35
            or tool != cli.LABELS.get(operation)
            or scenario != cli.SCENARIO
        ):
            return None
        return tool.lower().replace(" ", "-")
    security = runner.TOOL_SECURITY.get(tool.split(" (")[0])
    if security is not None:
        if security.operation != operation:
            return None
    elif tool not in labels.get((operation, result["subtask"]), set()):
        return None
    if sites.get((operation, result["subtask"])) != scenario:
        return None
    return tool


def validate_invocation(
    record: dict[str, Any],
    run: dict[str, Any],
    sites: dict[tuple[str, int], str],
    *,
    is_cli: bool = False,
    labels: dict[tuple[str, int], set[str]] | None = None,
    owner: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Associate an asserted observation with its actual result and recording site."""
    from live_test import runner

    results = run["results"]
    require(isinstance(results, list) and results, "invocation lacks recorded results")
    finished = run["finished_time"]
    times = [source_time(row.get("timestamp")) for row in results]
    require(
        times == sorted(times) and times[-1] <= finished,
        "invocation recording order is invalid",
    )
    observation = record["observation"]
    require(
        isinstance(observation, dict)
        and schema.matches(
            re.compile(r"[a-z0-9_]+\.[a-z0-9_]+"), record.get("operation")
        ),
        "invalid asserted source coordinate",
    )
    observed = source_time(observation.get("observed_at"))
    if labels is None:
        labels = registry.discover_observation_labels()
    matches = []
    for index, result in enumerate(results):
        require(
            type(result.get("subtask")) is int
            and result["subtask"] >= 0
            and isinstance(result.get("tool"), str),
            "invalid invocation recording coordinate",
        )
        if owner is not None and result is not owner:
            continue
        if observation.get("result") == "failed" and not str(
            result.get("note", "")
        ).startswith("unmet:"):
            continue
        end = times[index + 1] if index + 1 < len(times) else finished
        if not times[index].replace(microsecond=0) <= observed <= end:
            continue
        tool = _recording_tool(record, result, sites, labels, is_cli=is_cli)
        if tool is None:
            continue
        if (
            observation.get("id") == runner._observation_id(result["subtask"], tool)
            and result.get("result") == observation.get("result")
            and result.get("status")
            == ("PASS" if observation.get("result") == "passed" else "FAIL")
        ):
            matches.append(result)
    require(
        len(matches) == 1, "observation does not match exactly one actual invocation"
    )
    return matches[0]


def _project_observation(
    item: dict[str, Any],
    result: dict[str, Any],
    run: dict[str, Any],
    sites: dict[tuple[str, int], str],
    *,
    is_cli: bool,
) -> dict[str, Any]:
    from live_test import cli

    operation, observation = item.get("operation"), item.get("observation")
    require(isinstance(observation, dict), "malformed asserted row")
    assert isinstance(observation, dict)
    require(
        observation.get("channel") == "live",
        "only asserted live observations are hardware evidence",
    )
    expected_scenario = (
        cli.SCENARIO if is_cli else sites.get((operation, result.get("subtask")))
    )
    require(
        expected_scenario is not None
        and observation.get("scenario") == expected_scenario,
        "observation scenario disagrees with its source",
    )
    if is_cli:
        require(
            result.get("tool") == cli.LABELS.get(operation)
            and result.get("subtask") == 35,
            "CLI observation label mismatch",
        )
    else:
        errors: list[str] = []
        schema.validate_observation(observation, str(operation), set(), errors)
        require(
            not errors,
            "live sidecar schema differs; regenerate from the tested candidate",
        )
        require(
            observation.get("tested_commit") == run["tested_commit"]
            and observation.get("schema_version") == run.get("schema_version"),
            "sidecar attribution mismatch",
        )
    require(
        result.get("result") == observation.get("result")
        and result.get("status")
        == ("PASS" if observation.get("result") == "passed" else "FAIL"),
        "result and observation disagree",
    )
    require(
        timestamp(str(result.get("timestamp", ""))[:19] + "Z")
        <= timestamp(observation.get("observed_at")),
        "observation precedes its result",
    )
    return {
        "operation": operation,
        **{
            key: observation.get(key)
            for key in (
                "id",
                "scenario",
                "observed_at",
                "result",
                "cleanup",
                "assertions",
            )
        },
    }


def _project_run_observations(
    rows: list[dict[str, Any]],
    observations: list[Any],
    run: dict[str, Any],
    finished_time: datetime,
) -> tuple[list[dict[str, Any]], dict[int, str]]:
    require(all(isinstance(row, dict) for row in rows), "malformed result row")
    sites = registry.discover_observation_sites()
    labels = registry.discover_observation_labels()
    pending = [(item, False, None) for item in observations]
    pending.extend(
        (row["cli_observation"], True, row) for row in rows if "cli_observation" in row
    )
    projected = []
    recordings: dict[int, str] = {}
    for item, is_cli, owner in pending:
        fields(item, {"operation", "observation"}, "asserted source")
        require(isinstance(item["observation"], dict), "malformed asserted row")
        result = validate_invocation(
            item,
            {"results": rows, "finished_time": finished_time},
            sites,
            is_cli=is_cli,
            labels=labels,
            owner=owner,
        )
        require(
            owner is None or result is owner,
            "inline observation belongs to another result",
        )
        require(id(result) not in recordings, "assertions share one recorded result")
        value = _project_observation(item, result, run, sites, is_cli=is_cli)
        projected.append(value)
        recordings[id(result)] = value["operation"]
    return projected, recordings


def _project_guest_recovery(results, document, observations, projected):
    reserved = {*running_guest.RUNTIME, running_guest.RECOVERY}
    if "dlpar_attempt" not in document:
        require(
            not any(reserved.intersection(row["assertions"]) for row in projected),
            "activated ST39 assertions require an independently recovered guest attempt",
        )
        return
    try:
        running_guest.verify_receipt(results, document, observations)
    except running_guest.ERRORS as error:
        raise MatrixError(
            "ST39 requires a matching independent recovery receipt"
        ) from error
    for row in projected:
        if row["operation"] in {"lpar.dlpar_mem", "lpar.dlpar_proc"}:
            row["assertions"] = [*row["assertions"], running_guest.RECOVERY]


def _applied_clients(document):
    name = document["config"].get("lp3_name")
    uuid = document["artifacts"].get("lp3_uuid")
    listings = [
        row["data"]
        for row in document["results"]
        if row["subtask"] == disks.SUBTASK and row["tool"] == disks.CLIENT_ROW
    ]
    expected = disks.DISK_ROWS[document["run"]["group"]].count(disks.CLIENT_ROW)
    return (
        isinstance(uuid, str)
        and len(listings) == expected
        and all(disks.applied_client(listing, name, uuid) for listing in listings)
    )


def _check_core_network(document, projected):
    """Check what the matrix leaves out: the approved target and the empty listings."""
    try:
        target = network.saved_target(document)
        held = document["artifacts"]
        clean = (
            held["test_vlan_id"] == target.vlan_id
            and held["test_vswitch_id"] == target.switch_id
            and held["test_network_uuid"] is None
        )
        empty = [
            row["tool"].split(" (")[0]
            for row in document["results"]
            if row["subtask"] == network.INVENTORY_SUBTASK
            and row["tool"].endswith(" (empty)")
            and row["data"] == []
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        # The refusal can name private values, so it is not chained.
        raise MatrixError(
            "network-core results do not show their approved target"
        ) from None
    require(clean, "network-core names another VLAN or switch, or left a test network")
    proved = {row["operation"] for row in projected if row["id"].startswith("st2-")}
    require(
        empty
        == [tool for tool, operation, _ in _NETWORK_READS if operation not in proved],
        "network-core has a listing that is neither proved nor empty",
    )


def generate_matrix(results: Path, root: Path) -> dict[str, Any]:
    from live_test import runner, st42_history

    document = load(results)
    require(
        isinstance(document, dict) and isinstance(document.get("run"), dict),
        "results lack run attribution",
    )
    run = document["run"]
    require(
        run.get("detach_probe", False) is False,
        "detach probes cannot supply ordinary hardware evidence",
    )
    require(
        run.get("tested_commit") == git(root, "rev-parse", "HEAD")
        and not git(root, "status", "--porcelain", "--untracked-files=all"),
        "generate from the clean tested candidate checkout",
    )
    require(
        isinstance(run.get("group"), str)
        and run.get("group") in runner.SUBTASK_GROUPS
        and run.get("subtasks") == runner.SUBTASK_GROUPS[run["group"]]
        and all(type(task) is int for task in run["subtasks"]),
        "results lack complete named-arm selection",
    )
    finished_time = source_time(run.get("finished"))
    require(finished_time <= datetime.now(UTC), "run completion is in the future")
    rows = document.get("results")
    require(isinstance(rows, list), "results rows must be an array")
    sidecar = results.with_name(results.stem + "-observations.json")
    if profile_evidence.selected(results, document):
        try:
            profile_evidence.check_files(results, recovered=True)
        except (
            KeyError,
            IndexError,
            AttributeError,
            OSError,
            TypeError,
            ValueError,
        ) as exc:
            raise MatrixError("incomplete ST46 profile proof") from exc
    if st42_history.core_selection(results, document):
        try:
            st42_history.validate_core_storage(results, document)
        except (OSError, ValueError) as exc:
            raise MatrixError(f"conflicting {run['group']} evidence") from exc
        require(
            disks.storage_targets_match(document["config"], document["artifacts"], rows)
            and _applied_clients(document)
            and run.get("partial") is False
            and run.get("tree_clean") is True
            and disks.route_complete(
                run["group"], rows, document["artifacts"]["storage_disk_name"]
            ),
            f"incomplete {run['group']} lifecycle or custody",
        )
    observations = load(sidecar) if sidecar.exists() else []
    require(isinstance(observations, list), "sidecar must be an array")
    projected, recordings = _project_run_observations(
        rows, observations, run, finished_time
    )
    if run["group"] == ROUND2_CORE:
        _check_round2_job(rows)
    if run["group"] == dedicated_pcie.CORE_GROUP:
        # The matrix drops row labels, so the one empty listing allowed is read here.
        require(
            any(row["operation"] == "vnic.list" for row in projected)
            or any(row.get("tool") == "hmc_list_vnics (empty)" for row in rows),
            "dedicated-core lacks vNIC proof",
        )
    if run["group"] == vmedia.CORE_GROUP:
        # The same for the one listing that an empty repository leaves unproved.
        require(
            any(
                row["id"].startswith("st19-hmc-list-optical-media") for row in projected
            )
            or any(row.get("tool") == "hmc_list_optical_media (empty)" for row in rows),
            "vmedia-core lacks its baseline media listing",
        )
    if run["group"] == network.CORE_GROUP:
        _check_core_network(document, projected)
    if run["group"] == "lpar-config":
        _project_guest_recovery(results, document, observations, projected)
    outcomes = []
    for result in rows:
        tool = str(result.get("tool", "")).split(" (")[0]
        if run["group"] in disks.ROUTES:
            # ST0 and ST3 also label plain reads before the parenthesized detail.
            tool = tool.partition(" ")[0]
        security = runner.TOOL_SECURITY.get(tool)
        outcomes.append(
            {
                "operation": recordings.get(
                    id(result), security.operation if security else None
                ),
                "subtask": result.get("subtask"),
                "status": result.get("status"),
            }
        )
    finished = finished_time.strftime("%Y-%m-%dT%H:%M:%SZ")
    return validate_matrix(
        {
            "format_version": 1,
            "tested_commit": run.get("tested_commit"),
            "tree_clean": run.get("tree_clean"),
            "partial": run.get("partial"),
            "group": run.get("group"),
            "finished": finished,
            "observations": projected,
            "outcomes": outcomes,
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    matrix = commands.add_parser("matrix")
    matrix.add_argument("input", type=Path)
    matrix.add_argument("--output", type=Path, required=True)
    qualify_parser = commands.add_parser("qualify")
    qualify_parser.add_argument("--plan", type=Path, required=True)
    qualify_parser.add_argument("--matrix", type=Path, action="append", required=True)
    qualify_parser.add_argument("--output", type=Path, required=True)
    append = commands.add_parser("append")
    append.add_argument("--matrix", type=Path, required=True)
    append.add_argument("--reference", required=True)
    bind = commands.add_parser("bind-release")
    bind.add_argument("--coverage", type=Path, required=True)
    bind.add_argument("--tag", required=True)
    bind.add_argument("--reference", required=True)
    bind.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "append":
            print(
                f"hardware history: {append_history(args.root, load(args.matrix), args.reference)} appended"
            )
            return 0
        if args.command == "matrix":
            output = generate_matrix(args.input, args.root)
        elif args.command == "qualify":
            output = qualify(
                load(args.plan), [load(path) for path in args.matrix], args.root
            )
        else:
            output = bind_release(
                load(args.coverage), args.tag, args.reference, args.root
            )
        if args.command != "bind-release":
            from live_test.evidence import _physical_destination

            invocation_root = _physical_destination(args.root)
            require(
                git(invocation_root, "rev-parse", "--is-inside-work-tree") == "true",
                "filtered output requires a worktree; select the tested checkout",
            )
            candidate_root = _physical_destination(
                invocation_root / git(invocation_root, "rev-parse", "--show-cdup")
            )
            destination = _physical_destination(args.output)
            require(
                destination != candidate_root
                and candidate_root not in destination.parents,
                "filtered output must remain outside the tested checkout",
            )
        with args.output.open("xb") as stream:
            stream.write(encoded(output))
    except (
        MatrixError,
        history.HistoryError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
    ) as error:
        message = (
            str(error)
            if isinstance(error, (MatrixError, history.HistoryError))
            else "malformed input or unavailable output; correct the selected artifact"
        )
        print(f"hardware matrix: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
