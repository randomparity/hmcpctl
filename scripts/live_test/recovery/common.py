"""Recovery findings and failures shared by independent witnesses."""

from __future__ import annotations

import re
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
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


def is_damaged(row: Any) -> bool:
    """Whether a saved row cannot say which subtask wrote it."""
    return isinstance(row, dict) and isinstance(row.get("subtask"), (list, dict))


def damaged_rows(document: dict[str, Any]) -> str:
    """A message naming the rows whose subtask is a list or an object, if any."""
    rows = document.get("results")
    damaged = [
        str(index)
        for index, row in enumerate(rows if isinstance(rows, list) else [], start=1)
        if is_damaged(row)
    ]
    if not damaged:
        return ""
    return (
        f"results row {', '.join(damaged)}: the subtask is a list or an object, so what "
        "that step changed is unknown; check it by hand"
    )


def recorded_calls(
    document: dict[str, Any], subtasks: AbstractSet[int], tools: AbstractSet[str]
) -> list[dict]:
    """Rows in *subtasks* recording a call to one of *tools*.

    A row's label opens with the tool it called. A `SKIP` row is a call never
    made, or one answered with a declared expected outcome, which by declaration
    changed nothing. Raises `ValueError` for a row that cannot say whose call it is.
    """
    if damage := damaged_rows(document):
        raise ValueError(damage)
    rows = document.get("results")
    return [
        row
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("subtask") in subtasks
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
