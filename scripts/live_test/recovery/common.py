"""Recovery findings and failures shared by independent witnesses."""

from __future__ import annotations

import re
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from functools import cache
from typing import Any


@dataclass(frozen=True)
class Finding:
    """One thing a run left behind, and the command that clears it."""

    what: str
    detail: str
    remedy: str


@dataclass(frozen=True)
class NotChecked(Finding):
    """What a check did not look for: reported, but neither residue nor damage."""

    remedy: str = ""


class StateUnreadable(RuntimeError):
    """Raised when a check could not read the state it is there to judge.

    Distinct from "nothing stranded". A check that cannot see the system has
    not found it clean, and the caller turns this into exit 2 rather than the
    exit 0 that a returned empty list would mean.

    It carries the findings already confirmed so an operator still sees what
    was found before the read failed.
    """

    def __init__(self, message: str, findings: list[Finding] | None = None) -> None:
        super().__init__(message)
        self.findings: list[Finding] = findings or []


#: The HMC refuses `rmsyscfg` on a partition outside this state; a survivor
#: found in any other state needs a shutdown first (#950).
NOT_ACTIVATED = "Not Activated"
#: The labels `system_profile_activation_source` gives its rows.
_SOURCE_ROW = re.compile(r"source-(calibration|negative-[0-9]+)")


@cache
def _known_subtasks() -> frozenset[int]:
    """Every number the live runner puts in a row."""
    # Imported here because the runner's arms import this module.
    from live_test import runner, st42_history

    return frozenset(runner.SUBTASKS).union(*st42_history.CHILD_ROWS.values())


def is_damaged(row: Any) -> bool:
    """Whether a saved row cannot say which subtask wrote it."""
    subtask = row.get("subtask") if isinstance(row, dict) else None
    return type(subtask) is not int or subtask not in _known_subtasks()


def _is_source_row(row: Any) -> bool:
    label = row.get("subtask") if isinstance(row, dict) else None
    return isinstance(label, str) and bool(_SOURCE_ROW.fullmatch(label))


def _explained(tasks: Any) -> set[int]:
    """The row numbers that a dispatch list accounts for; none for an unreadable list."""
    from live_test.st42_history import CHILD_ROWS

    if not isinstance(tasks, list) or any(type(task) is not int for task in tasks):
        return set()
    return set(tasks).union(*(CHILD_ROWS.get(task, ()) for task in tasks))


def _is_source_file(run: dict[str, Any]) -> bool:
    """Whether the one arm that labels its rows with text, and dispatches nothing, ran."""
    from live_test.arms.system_profile_activation_source import GROUP

    return run.get("group") == GROUP and run.get("subtasks") == []


def saved_name(document: dict[str, Any], key: str) -> str:
    """The name saved as ``config.<key>``, or empty text for a lost one."""
    config = document.get("config")
    value = config.get(key) if isinstance(config, dict) else None
    return value if isinstance(value, str) and value.strip() else ""


def require_names(
    document: dict[str, Any], label: str, unchecked: str, *keys: str
) -> None:
    """Raise ValueError when a run that needs *keys* saved no such name.

    Every run records its names, so an absent one is damage and not a reason to
    leave the check out.
    """
    if lost := [f"config.{key}" for key in keys if not saved_name(document, key)]:
        raise ValueError(
            f"{label} recovery requires a readable nonempty {' and '.join(lost)}, so "
            f"{unchecked} not checked; check the system by hand"
        )


def row_problem(document: dict[str, Any]) -> str:
    """Name by position the rows no check can be trusted to have covered, if any.

    A row is unusable when its subtask is not a number the runner writes, and
    unexplained when the dispatch list holds nothing that writes it.
    """
    run, rows = document.get("run"), document.get("results")
    run = run if isinstance(run, dict) else {}
    if not isinstance(rows, list):
        state = "not a list" if "results" in document else "missing"
        return f"results is {state}, so no step can be read; check the system by hand"
    numbered = dict(enumerate(rows, start=1))
    if _is_source_file(run):
        numbered = {n: row for n, row in numbered.items() if not _is_source_row(row)}
    explained = _explained(run.get("subtasks"))
    unusable = [str(n) for n, row in numbered.items() if is_damaged(row)]
    unexplained = [
        str(n)
        for n, row in numbered.items()
        if not is_damaged(row) and row["subtask"] not in explained
    ]
    problems = []
    if unusable:
        problems.append(
            f"results row {', '.join(unusable)}: the subtask is not a number that the live "
            "runner writes, so what that step changed is unknown; check the system by hand"
        )
    if unexplained:
        problems.append(
            f"results row {', '.join(unexplained)}: run.subtasks lists nothing that writes "
            "this row, so its check may not have run; check the system by hand for what "
            "its subtask can leave"
        )
    return "; ".join(problems)


def recorded_calls(
    document: dict[str, Any], subtasks: AbstractSet[int], tools: AbstractSet[str]
) -> list[dict]:
    """Rows in *subtasks* recording a call to one of *tools*.

    A row's label opens with the tool it called. A `SKIP` row is a call never
    made, or one answered with a declared expected outcome, which by declaration
    changed nothing. `row_problem` reports the rows skipped here as damaged.
    """
    rows = document.get("results")
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if not is_damaged(row)
        and row["subtask"] in subtasks
        and row.get("status") != "SKIP"
        and str(row.get("tool", "")).split(" ", 1)[0] in tools
    ]


#: The one VIOS command admitted: a volume group's `lsvg -lv` listing, read by the
#: storage and lpar-power arms' checks. A `viosvrcmd` prefix would admit any VIOS
#: command (`rmlv` included), so the whole shape must match, built from a closed
#: character set.
VOLUME_LISTING = re.compile(
    r"viosvrcmd -m [A-Za-z0-9_.-]+ --id [0-9]+ -c 'lsvg -lv [A-Za-z0-9_.-]+'"
)
