"""Independent pcie recovery admission and read-only witnesses."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
from typing import Any

from hmcpctl.documents.lpar_io import DRC_INDEX_PATTERN
from hmcpctl.documents.native_records import build_attribute_record
from hmcpctl.operations.lpar.ownership import parse_lpar_ownership_caller_token
from hmcpctl.ssh.profiles import parse_profile_io_slots, profile_io_slot_rows_command
from hmcpctl.ssh.transport import HMCCLIError
from live_test.arms.dedicated_pcie import (
    _DEFAULT_DEDICATED_PROFILE,
    CORE_GROUP,
    CORE_TASKS,
    INVENTORY_ROWS,
    INVENTORY_SUBTASK,
    _io_slots_contains,
    partition_not_found,
    probe_lpar_name,
    select_profile_io_slots,
)
from live_test.recovery.common import NOT_ACTIVATED, Finding, StateUnreadable


@dataclass(frozen=True)
class RecoveryInputs:
    """What one run created, as recorded in its results document."""

    system_name: str
    run_marker: str
    fixture_lpar: str
    drc_index: str | None
    baseline_io_slots: str | None
    profile_name: str


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def inputs_from_document(document: Any) -> RecoveryInputs | None:
    """Read a run's recovery inputs, or `None` when it recorded none.

    A run that never reached ST29 created nothing, so an absent marker means
    there is nothing to look for — not that the check could not run.
    """
    if not isinstance(document, dict):
        return None
    artifacts = document.get("artifacts")
    config = document.get("config")
    if not isinstance(artifacts, dict) or not isinstance(config, dict):
        return None
    marker = _text(artifacts.get("pcie_run_marker"))
    fixture = _text(artifacts.get("pcie_fixture_lpar"))
    system = config.get("dedicated_pcie_system_name")
    baseline = artifacts.get("pcie_baseline_io_slots")
    if not marker or not fixture or not system:
        return None
    return RecoveryInputs(
        system_name=str(system).strip(),
        run_marker=marker,
        fixture_lpar=fixture,
        drc_index=_text(artifacts.get("pcie_drc_index")),
        baseline_io_slots=baseline if isinstance(baseline, str) else None,
        # The arm's own default, imported rather than restated: a run that
        # left the key unset records an empty string here, and a second
        # spelling of the fallback would query and remediate a profile name
        # the arm never used.
        profile_name=str(config.get("dedicated_pcie_profile_name") or "").strip()
        or _DEFAULT_DEDICATED_PROFILE,
    )


#: Rows the slot arms write only after they selected a slot.
_SLOT_PHASES = (30, 31, 32, 33, 34, 36)
#: `dedicated_pcie._new_run_marker`; the fixture's name ends in it.
_RUN_MARKER = re.compile(r"pcie-[0-9a-f]{8}")
_BY_HAND = "check the system by hand for a fixture partition or an assigned slot"


def _selected_a_slot(row: Any) -> bool:
    return not isinstance(row, dict) or (
        row.get("subtask") in _SLOT_PHASES
        # The bare-CEC arm skips under 35 when it stops before it selects a slot.
        or (row.get("subtask") == 35 and row.get("status") != "SKIP")
        # The arm records only PASS or SKIP; any other status may hide a selection.
        or (
            row.get("tool") == "dedicated slot selection"
            and row.get("status") != "SKIP"
        )
    )


def _wrong_baseline(baseline: str | None) -> bool:
    if baseline is None:
        return False
    try:
        parse_profile_io_slots(baseline)
    except HMCCLIError:
        return True
    return False


def _malformed(markers: dict[str, str], config: Any) -> list[str]:
    """The markers whose text no slot run writes, so no check could match them."""
    marker = markers.get("pcie_run_marker", "")
    fixture = markers.get("pcie_fixture_lpar", "")
    slot = markers.get("pcie_drc_index", "")
    settings = config if isinstance(config, dict) else {}
    # The arm strips the prefix it reads, and stops before the slot without one.
    prefix = str(settings.get("dedicated_pcie_lpar_prefix") or "").strip()
    return [
        name
        for name, wrong in (
            ("pcie_run_marker", marker and not _RUN_MARKER.fullmatch(marker)),
            (
                "pcie_fixture_lpar",
                fixture and marker and fixture != f"{prefix}{marker}",
            ),
            ("pcie_drc_index", slot and not DRC_INDEX_PATTERN.fullmatch(slot)),
            (
                "pcie_baseline_io_slots",
                _wrong_baseline(markers.get("pcie_baseline_io_slots")),
            ),
        )
        if wrong
    ]


def _damaged(row: Any) -> bool:
    return isinstance(row, dict) and any(
        isinstance(row.get(key), (list, dict)) for key in ("subtask", "tool")
    )


def without_damaged_rows(document: dict[str, Any]) -> dict[str, Any]:
    """The file without rows whose labels the other checks cannot read."""
    rows = document.get("results")
    if not isinstance(rows, list):
        return document
    return document | {"results": [row for row in rows if not _damaged(row)]}


def custody_problem(document: dict[str, Any], subtasks: list[int]) -> str | None:
    """Why this file cannot show that its run left no slot or partition behind.

    A slot-changing file that lost its markers must not read as clean, neither as a
    read-only run nor as one that stopped before it selected a slot. A recorded marker
    or slot row makes it such a file even when its group and dispatch list are lost.
    None for every other arm's file.
    """
    run, artifacts, rows = (document.get(k) for k in ("run", "artifacts", "results"))
    group = run.get("group") if isinstance(run, dict) else None
    core = group == CORE_GROUP or INVENTORY_SUBTASK in subtasks
    markers = {
        name: value
        for name, value in (artifacts if isinstance(artifacts, dict) else {}).items()
        if name.startswith("pcie_") and value is not None
    }
    if wrong := [name for name, value in markers.items() if type(value) is not str]:
        return "; ".join([*(f"{name!r} is not text" for name in wrong), _BY_HAND])
    if wrong := _malformed(markers, document.get("config")):
        return f"{' and '.join(wrong)} is not in the form a slot run writes; {_BY_HAND}"
    if not (
        core
        or {24, 25} & set(subtasks)
        or group in ("dedicated", "bare-cec")
        or markers
        or any(
            isinstance(row, dict) and _selected_a_slot(row)
            for row in (rows if isinstance(rows, list) else [])
        )
    ):
        return None
    if isinstance(group, (list, dict)) or (
        isinstance(rows, list) and any(map(_damaged, rows))
    ):
        return (
            "the file's group or a row label is a list or an object, so what the run "
            "changed is not fully known; check the system by hand for what its "
            "subtasks can leave (docs/live-testing.md, step 4)"
        )
    marked = not isinstance(artifacts, dict) or bool(markers)
    if core:
        read_only = (
            group == CORE_GROUP
            and tuple(subtasks) == CORE_TASKS
            and not marked
            and isinstance(rows, list)
            and rows
            and all(
                isinstance(row, dict)
                and row.get("subtask") == INVENTORY_SUBTASK
                and row.get("tool") in INVENTORY_ROWS
                for row in rows
            )
        )
        return (
            None
            if read_only
            else f"the file does not agree that this was a read-only {CORE_GROUP} run; "
            f"{_BY_HAND}"
        )
    inputs = inputs_from_document(document)
    if (inputs is None or inputs.drc_index is None) and (
        marked or not isinstance(rows, list) or any(map(_selected_a_slot, rows))
    ):
        return (
            "the file does not show that the run stopped before it selected a slot, and "
            f"its run marker, partition name or slot is missing; {_BY_HAND}"
        )
    return None


def _profile_change(system: str, attributes: list[tuple[str, str]]) -> str:
    """The `chsyscfg` for *attributes*, or why no safe command can be printed."""
    try:
        record = build_attribute_record(attributes, quoted=("io_slots",))
    except HMCCLIError as error:
        return f"no command can be printed, change the profile by hand: {error}"
    command = f"hmc chsyscfg -m {shlex.quote(system)} -r prof"
    if shlex.quote(record) == record:
        return f'{command} -i "{record}"'
    return f"{command} -i {shlex.quote(record)}"


async def _read_slots(call, inputs: RecoveryInputs) -> list[dict[str, Any]]:
    """The system's dedicated slots, and the reachability probe for every check.

    This runs first and raises rather than returning empty. It proves the HMC is
    answering, but not that every later lookup will succeed: a later check still
    reads only the HMC's "no such partition" answer as absent, and any other
    failure as unreadable.
    """
    status, data = await call(
        "hmc_list_dedicated_pcie_slots", system_name_or_uuid=inputs.system_name
    )
    if status != "PASS" or not isinstance(data, dict):
        raise StateUnreadable(
            f"could not list dedicated slots on {inputs.system_name} ({status})"
        )
    return [item for item in (data.get("items") or []) if isinstance(item, dict)]


async def _marked_partition(call, inputs: RecoveryInputs) -> bool:
    """Whether a partition this run created is still there.

    Ownership is confirmed by the run marker before reporting, so a partition
    that merely shares the name is never attributed to this run — the same rule
    the arm applies before it will delete anything.

    Only HSCL8012, the HMC's "no such partition" answer, reads as gone (see
    `partition_not_found`). Any other failure -- an authentication refusal, a
    lost connection, a different HSCL code -- or an answer that is not a
    description says nothing about whether the partition survives, so it raises
    rather than reporting the system clean. So does a description carrying this
    run's marker in a stamp this code cannot parse.
    """
    status, data = await call(
        "hmc_get_lpar_description",
        system_name_or_uuid=inputs.system_name,
        lpar_name_or_uuid=inputs.fixture_lpar,
    )
    if partition_not_found(status, data):
        return False
    if status != "PASS" or not isinstance(data, str):
        raise StateUnreadable(
            f"could not look up {inputs.fixture_lpar} on {inputs.system_name} "
            f"({status}): {getattr(data, 'message', data)!s}"
        )
    if parse_lpar_ownership_caller_token(data) != inputs.run_marker:
        # The marker is per-run random, so a description that names it came
        # from this run even when its stamp does not parse — typically a run on
        # pre-rename code, whose `[hmc-mcp ...]` stamp this code reads as unowned.
        if f"[caller {inputs.run_marker}]" in data:
            raise StateUnreadable(
                f"{inputs.fixture_lpar} on {inputs.system_name} carries this run's "
                f"marker {inputs.run_marker} in a stamp this checkout cannot read; "
                "re-run the check from the run's tested commit"
            )
        return False
    return True


async def _partition_finding(call, inputs: RecoveryInputs, *, probe: bool) -> Finding:
    name = inputs.fixture_lpar
    detail = (
        f"{name} on {inputs.system_name} carries this run's marker {inputs.run_marker}"
    )
    kind = "surviving probe partition" if probe else "surviving partition"
    state_status, state = await call(
        "hmc_get_lpar_state",
        system_name_or_uuid=inputs.system_name,
        lpar_name_or_uuid=name,
    )
    if state_status != "PASS" or not _text(state):
        raise StateUnreadable(
            f"could not read the state of {name} on "
            f"{inputs.system_name} ({state_status}), so its remedy cannot be chosen",
            [Finding(kind, detail, "check the state and slot by hand before cleanup")],
        )
    detail += f" and is in state {state!r}"
    target = f"-m {shlex.quote(inputs.system_name)} -r lpar -n {shlex.quote(name)}"
    remedy = f"hmc rmsyscfg {target}"
    if probe:
        try:
            if not inputs.drc_index:
                raise StateUnreadable(
                    f"cannot check the slot of {name} without its index"
                )
            listed = _io_slots_contains(
                await _profile_slots(call, inputs), inputs.drc_index
            )
        except StateUnreadable as error:
            error.findings = [
                Finding(kind, detail, "check the profile by hand before cleanup")
            ]
            raise
        membership = "listed" if listed else "not listed"
        detail += f"; slot {inputs.drc_index} is {membership} in profile {inputs.profile_name}"
        if listed:
            remedy = f"{_slot_removal(inputs, name)}, then {remedy}"
    # REST's PartitionState is lower case ("not activated"); only the CLI title-cases it.
    if state.strip().lower() != NOT_ACTIVATED.lower():
        # The HMC refuses to delete a partition outside Not Activated (#950): a
        # run interrupted while its fixture is running needs a shutdown first.
        remedy = (
            f"hmc chsysstate {target} -o shutdown --immed; "
            f"once it is {NOT_ACTIVATED}, {remedy}"
        )
    return Finding(kind, detail, remedy)


def _slot_removal(inputs: RecoveryInputs, owner: str) -> str:
    return _profile_change(
        inputs.system_name,
        [
            ("name", inputs.profile_name),
            ("lpar_name", owner),
            ("io_slots-", f"{inputs.drc_index}//0"),
        ],
    )


def _stranded_slot(
    slots: list[dict[str, Any]], inputs: RecoveryInputs, *, main_marked: bool
) -> Finding | None:
    """Whether the dedicated slot is still owned rather than back in the pool."""
    if inputs.drc_index is None:
        return None
    for item in slots:
        if item.get("drc_index") != inputs.drc_index:
            continue
        owner = (item.get("owner_lpar") or "").strip()
        if not owner or owner == "null":
            return None
        return Finding(
            "stranded slot",
            f"dedicated slot {inputs.drc_index} on {inputs.system_name} is owned "
            f"by {owner}",
            "verify the owner by hand. A matching name alone does not prove ownership"
            if owner == probe_lpar_name(inputs.fixture_lpar)
            or (owner == inputs.fixture_lpar and not main_marked)
            else _slot_removal(inputs, owner),
        )
    return None


async def _profile_slots(call, inputs: RecoveryInputs) -> str:
    status, data = await call(
        "hmc_run_command",
        cmd=profile_io_slot_rows_command(inputs.system_name),
    )
    if status != "PASS" or not isinstance(data, str):
        raise StateUnreadable(
            f"could not read profile io_slots for {inputs.fixture_lpar} ({status})"
        )
    try:
        return select_profile_io_slots(data, inputs.fixture_lpar, inputs.profile_name)
    except HMCCLIError as error:
        raise StateUnreadable(
            f"profile io_slots for {inputs.fixture_lpar} is unreadable: {error}"
        ) from error


async def _profile_drift(call, inputs: RecoveryInputs) -> Finding | None:
    """Whether the fixture profile's io_slots still differs from its baseline."""
    if inputs.baseline_io_slots is None or inputs.drc_index is None:
        return None
    observed = await _profile_slots(call, inputs)
    if observed == inputs.baseline_io_slots:
        return None
    still_assigned = _io_slots_contains(observed, inputs.drc_index)
    return Finding(
        "profile drift",
        f"profile io_slots for {inputs.fixture_lpar} is {observed!r}, not the "
        f"captured baseline {inputs.baseline_io_slots!r}"
        + (f"; slot {inputs.drc_index} is still listed" if still_assigned else ""),
        _profile_change(
            inputs.system_name,
            [
                ("name", inputs.profile_name),
                ("lpar_name", inputs.fixture_lpar),
                ("io_slots", inputs.baseline_io_slots),
            ],
        ),
    )


async def check(call, inputs: RecoveryInputs) -> list[Finding]:
    """Every stranded condition, in the order an operator should clear them."""
    slots = await _read_slots(call, inputs)
    findings = []
    unread = []
    main_marked = False
    try:
        main_marked = await _marked_partition(call, inputs)
        if main_marked:
            findings.append(await _partition_finding(call, inputs, probe=False))
            if drift := await _profile_drift(call, inputs):
                findings.append(drift)
    except StateUnreadable as error:
        findings.extend(error.findings)
        unread.append(str(error))

    if stranded := _stranded_slot(slots, inputs, main_marked=main_marked):
        findings.insert(1, stranded)

    probe = replace(inputs, fixture_lpar=probe_lpar_name(inputs.fixture_lpar))
    try:
        if await _marked_partition(call, probe):
            findings.append(await _partition_finding(call, probe, probe=True))
    except StateUnreadable as error:
        findings.extend(error.findings)
        unread.append(str(error))
    if unread:
        raise StateUnreadable("; ".join(unread), findings)
    return findings
