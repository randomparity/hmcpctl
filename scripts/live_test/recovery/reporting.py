"""Render generic recovery findings and partial-run disposition."""

from __future__ import annotations

from typing import Any

from ..inventory import ROUND2_CORE
from .common import Finding, NotChecked


def is_partial(document: dict[str, Any]) -> bool:
    """Whether the file does not confirm that its run completed."""
    return is_unmarked(document) or document["run"]["partial"] is not False


def is_unmarked(document: dict[str, Any]) -> bool:
    """Whether the file has no completion marker, as files from before #1336 do."""
    run = document.get("run")
    return not isinstance(run, dict) or "partial" not in run


def report(
    document: dict[str, Any],
    findings: list[Finding],
    unwitnessed: list[int],
    unread: list[str],
) -> None:
    run = value if isinstance(value := document.get("run"), dict) else {}
    artifacts = document.get("artifacts")
    notes = [finding for finding in findings if isinstance(finding, NotChecked)]
    findings = [finding for finding in findings if finding not in notes]
    partial = is_partial(document)
    unconfirmed = is_unmarked(document) or (partial and run.get("group") == ROUND2_CORE)
    phase = "interrupted" if partial else "finished"
    if unconfirmed:
        phase = "completion unconfirmed at"
    print(
        f"{'PARTIAL ' if partial else ''}recovery check for the "
        f"{run.get('group') or '(no group)'} run at "
        f"{run.get('tested_commit') or '(no commit)'}, "
        f"{phase} "
        f"{run.get('finished') or '(unknown)'}"
    )
    marker = artifacts.get("pcie_run_marker") if isinstance(artifacts, dict) else None
    if marker:
        print(f"PCIe run marker {marker}")
    print("=" * 60)
    for finding in findings:
        print(f"STRANDED  {finding.what}")
        print(f"          {finding.detail}")
        print(f"  clear with:  {finding.remedy}")
    for message in unread:
        print(f"NOT READ  {message}")
    for note in notes:
        print(f"NOT CHECKED  {note.what}: {note.detail}")
    if unwitnessed:
        print(
            f"NOT WITNESSED  subtasks {', '.join(map(str, unwitnessed))}: check what "
            "they change by hand (docs/live-testing.md, step 4)"
        )
    if findings:
        print(
            "\nThis script issues no mutating call. Run the commands above "
            "yourself, then re-run this check."
        )
    if unconfirmed:
        print(
            "PARTIAL  Inspect the saved rows and independent checks before proceeding "
            "(docs/live-testing.md). An interrupted call may have no row."
        )
    elif partial:
        print(
            "PARTIAL  the run was interrupted: the call in flight has no row, so "
            "inspect its partial evidence and independent checks (docs/live-testing.md)"
        )
    elif not findings and not unwitnessed and not unread:
        print(
            "CLEAN  nothing left behind was found in what was checked"
            if notes
            else "CLEAN  nothing this run dispatched was left behind"
        )
