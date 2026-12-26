"""Render a citable PASS/SKIP/FAIL matrix from a live-run results document.

PR #869's matrix was hand-copied from a terminal. It carried no commit, so
nothing contradicted it when the branch moved two weeks and the arm stopped
being able to import. A matrix that cannot be falsified is not evidence.

Usage:
    uv run --no-sync python scripts/live_test_evidence.py test-results-round2.json

Output is Markdown, meant to be pasted into a pull request, issue or ADR.

**Refuses a document it cannot attribute.** A generic results document needs
`run.tested_commit`; a source-only record needs its group's own route, which
accepts only a validated commit. Anything else gets no matrix and a non-zero
exit, because an unattributed matrix is the failure this script exists to
prevent. A run whose tree was dirty is rendered with that stated: the sha names
a tree nobody exercised.

**Marks incomplete runs PARTIAL.** A run can stop between tasks or during a
call. Its rows remain attributable and `run.subtasks` records the selection.
The round2 core group requires explicit `run.partial=false` to report completion.
Older groups may omit the marker. A non-boolean marker fails closed as partial.

**Renders through a closed allowlist.** Result rows are HMC-derived and are
*not* uniformly redacted — `RunState.record` applies its redaction pass only
when `status == "FAIL"`, and the `tool` label on no path at all. So this emits
only numeric subtasks, known statuses and results, UTC timestamps and registered
tool, CLI or observation labels without parenthetical detail. Unknown labels become `?`.
It withholds row `data` and `note` and the document's `hmc` block, which
carries the HMC hostname and account name.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from functools import cache
from pathlib import Path
from typing import Any

from capability_evidence import registry, schema
from live_test import cli
from live_test.inventory import ROUND2_CORE
from live_test.recovery.reporting import is_partial, is_unmarked

from hmcpctl.tool_catalog import TOOL_SECURITY

#: Everything this script will print from a result row. Adding a field here is
#: a deliberate act with a redaction question attached; the default is silence.
_ROW_ALLOWLIST = ("subtask", "tool", "status", "result", "timestamp")

_COLUMN_TITLES = {
    "subtask": "Subtask",
    "tool": "Tool",
    "status": "Status",
    "result": "Result",
    "timestamp": "Timestamp",
}

_STATUSES = ("PASS", "FAIL", "SKIP")

_PARTIAL_HEADING = (
    "**PARTIAL run** — interrupted before it finished. Its rows end where it "
    "stopped, and the call in flight then has no row."
)


def _cell(key: str, value: str) -> str:
    """One table cell, with `|` escaped so a value cannot forge a column."""
    escaped = value.replace("|", "\\|")
    return f"`{escaped}`" if key == "tool" else escaped


@cache
def _observation_labels() -> frozenset[str]:
    # Discovery reads all recording sites. Cache only source literals, never input.
    labels = registry.discover_observation_labels()
    return frozenset(label for group in labels.values() for label in group)


def sanitise_tool(label: Any) -> str:
    """The tool identifier alone, with any HMC-derived parenthetical dropped.

    `vmedia.py` builds labels like `hmc_delete_optical_media (<name>)` straight
    from an HMC response, and nothing redacts a `tool` value on any path. The
    identifier before the first `(` is the part this repository writes.
    """
    if not isinstance(label, str):
        return "?"
    name = label.partition("(")[0].strip()
    if (
        name in TOOL_SECURITY
        or name in cli.LABELS.values()
        or label in _observation_labels()
    ):
        return name
    return "?"


def _timestamp(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        value,
    ):
        return value
    return "?"


def allowlisted_row(row: Any) -> dict[str, str]:
    """One result row reduced to the fields that may be published."""
    if not isinstance(row, dict):
        return dict.fromkeys(_ROW_ALLOWLIST, "?")
    subtask = row.get("subtask")
    status = row.get("status")
    result = row.get("result")
    return {
        "subtask": str(subtask) if type(subtask) is int else "?",
        "tool": sanitise_tool(row.get("tool")),
        "status": status if status in _STATUSES else "?",
        "result": result
        if result in ("observed", "skipped", "failed", "passed")
        else "?",
        "timestamp": _timestamp(row.get("timestamp")),
    }


def _provenance(document: dict[str, Any]) -> tuple[str, str] | None:
    """The run's commit and a qualifier, or `None` when it cannot be attributed."""
    run = document.get("run")
    if not isinstance(run, dict):
        return None
    commit = run.get("tested_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    if run.get("tree_clean") is False:
        return commit, (
            " — **tree was dirty**: `src/` or `scripts/` had uncommitted changes, "
            "so this sha does not name the code that ran"
        )
    if run.get("tree_clean") is None:
        return commit, " — clean-tree state unknown"
    return commit, ""


def _schema_version(run: dict[str, Any]) -> str:
    """The recorded `HMC_SCHEMA_VERSION`, on one line, or a placeholder for older documents."""
    recorded = run.get("schema_version")
    if isinstance(recorded, str) and schema.SCHEMA_VERSION.fullmatch(recorded):
        return recorded
    return "(not recorded)"


def _selection(run: dict[str, Any], partial: bool) -> str:
    from live_test import runner

    group = run.get("group")
    if not isinstance(group, str) or group not in runner.SUBTASK_GROUPS:
        group = "(none)" if group is None else "?"
    tasks = run.get("subtasks")
    if not isinstance(tasks, list) or not all(type(task) is int for task in tasks):
        tasks = "?"
    subtasks_label = (
        "Subtasks selected (not all ran)" if partial else "Subtasks dispatched"
    )
    finished_label = "Interrupted" if partial else "Finished"
    if partial and (group == ROUND2_CORE or "partial" not in run):
        subtasks_label = "Subtasks selected"
        finished_label = "Recorded"
    return (
        f"Group: `{group}` · Schema version: `{_schema_version(run)}` · "
        f"{subtasks_label}: `{tasks}` · {finished_label}: `{_timestamp(run.get('finished'))}`"
    )


def _render_vios_ame_source(document: dict[str, Any]) -> str | None:
    run = document.get("run")
    if (
        not isinstance(run, dict)
        or document.get("source_only") is not True
        or run.get("group") != "vios-ame-source"
        or run.get("subtasks") != []
        or run.get("tree_clean") is not True
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
    ):
        return None
    commit = run.get("tested_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    cases = document.get("cases")
    if not isinstance(cases, list) or len(cases) > 2:
        return None
    outcomes = {
        "observed-accepted",
        "observed-rejected",
        "unavailable",
        "mismatch",
        "unknown",
    }
    cleanup = {"not-attempted", "pending", "submitted", "confirmed-absent"}
    lines = [
        "SOURCE ONLY — inactive VIOS configuration observations",
        "",
        f"Source revision: `{commit}`",
        "",
        "This is not product maturity or guest compression evidence.",
        "",
        "| Case | Observation | Cleanup |",
        "| --- | --- | --- |",
    ]
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            return None
        outcome, deleted = case.get("outcome"), case.get("deletion")
        if (
            not isinstance(outcome, str)
            or outcome not in outcomes
            or not isinstance(deleted, str)
            or deleted not in cleanup
        ):
            return None
        lines.append(f"| {index} | {outcome} | {deleted} |")
    lines.extend(
        [
            "",
            "Interrupted/held"
            if run.get("partial") is not False
            else "Source observations completed",
            "Independent recovery and session closeout remain private prerequisites.",
        ]
    )
    return "\n".join(lines)


def _render_vios_boot_source(document: dict[str, Any]) -> str | None:
    run = document.get("run")
    if (
        not isinstance(run, dict)
        or document.get("source_only") is not True
        or run.get("group") != "vios-boot-source"
        or run.get("subtasks") != []
        or run.get("tree_clean") is not True
        or type(run.get("partial")) is not bool
        or type(document.get("schema_version")) is not int
        or document["schema_version"] != 1
    ):
        return None
    commit = run.get("tested_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    cases = document.get("cases")
    deletion = document.get("deletion")
    outcomes = {"unobserved", "exact", "rejected", "mismatch", "unavailable", "unknown"}
    executions = {"not-attempted", "intent", "acknowledged", "rejected", "unknown"}
    if not isinstance(cases, list) or len(cases) > 8 or not isinstance(deletion, dict):
        return None
    observation = deletion.get("observation")
    if (
        not isinstance(observation, dict)
        or not isinstance(observation.get("outcome"), str)
        or observation["outcome"] not in outcomes
        or not isinstance(deletion.get("execution"), str)
        or deletion["execution"] not in executions
    ):
        return None
    lines = [
        "SOURCE ONLY — fixed VIOS pending-boot observations",
        "",
        f"Source revision: `{commit}`",
        "",
        "| Case | Observation |",
        "| --- | --- |",
    ]
    for index, case in enumerate(cases):
        if (
            not isinstance(case, dict)
            or type(case.get("index")) is not int
            or case["index"] != index
            or not isinstance(case.get("observation"), str)
            or case["observation"] not in outcomes
        ):
            return None
        lines.append(f"| {index + 1} | {case['observation']} |")
    lines += [
        "",
        f"Cleanup: {deletion['execution']} / {observation['outcome']}",
        "Interrupted/held" if run["partial"] else "Source observations completed",
        "Independent recovery and session closeout remain private prerequisites.",
    ]
    return "\n".join(lines)


def _render_boot_start(document: dict[str, Any]) -> str | None:
    run = document.get("run")
    if (
        not isinstance(run, dict)
        or run.get("group") != "lpar-boot-start"
        or document.get("group") != "lpar-boot-start"
        or document.get("source_only") is not False
        or run.get("tree_clean") is not True
    ):
        return None
    commit, case = run.get("tested_commit"), document.get("case")
    pattern = (
        r"(?:create-(?:omitted|auto-[01]|monitor-[01]|"
        r"mode-(?:norm|dd|ds|of|sms)|power-(?:ids|names))|boot-(?:raw|devices))"
    )
    if (
        not isinstance(commit, str)
        or not re.fullmatch(r"[0-9a-f]{40}", commit)
        or not isinstance(case, str)
        or not re.fullmatch(pattern, case)
    ):
        return None
    session = document.get("session")
    clean = (
        document.get("mode") == "recover"
        and document.get("complete") is True
        and document.get("clean") is True
        and document.get("history_verified") is True
        and isinstance(session, dict)
        and session.get("closed") is True
        and session.get("local_closed") is True
        and isinstance(document.get("original_results_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", document["original_results_sha256"])
        is not None
    )
    return (
        f"ST68 bounded boot/start observation on `{commit}`\n\n"
        f"| Case | Independent recovery |\n| --- | --- |\n| {case} | {'CLEAN' if clean else 'HELD'} |\n\n"
        "One configured case; no runtime bootability or universal platform claim."
    )


def _render_ethernet_update(document: dict[str, Any]) -> str | None:
    from live_test.arms import ethernet_update

    try:
        ethernet_update.validate_document(document)
        if document["phase"] != "recover" or not document["complete"]:
            return None
        bound, intent, submission = (
            document["binding"],
            document["intent"],
            document["submission"],
        )
        if intent is None or submission is None:
            return None
        commit = bound["candidate"]["commit"]
        case = intent["case"]
        # Only fixed enum values and validated Git SHA are public. Raw snapshots stay private.
        return (
            f"ST69 stored-field observation on `{commit}`\n\n"
            "| Case | Submission | Verification | Preservation | Read-only recovery |\n"
            "| --- | --- | --- | --- | --- |\n"
            f"| {case} | {submission['submission']} | {submission['verification']['status']} | "
            f"{submission['preservation']['status']} | {document['result']} |\n\n"
            "One retained change or explicit no-write observation; no runtime traffic or saved-profile claim."
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _render_vnic_source(document: dict[str, Any]) -> str | None:
    from live_test.arms import vnic_creation_policy

    try:
        vnic_creation_policy.validate_source_recovery(document)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    # Only the fixed case token, validated commit and packet digest are public.
    # CLEAN restates the owner's recovery predicate (ADR 0371); nothing is read
    # from a capture journal.
    cells = (
        ("completed", "verified", "unchanged", "CLEAN")
        if document["status"] == "CLEAN"
        else ("not established",) * 3 + ("HELD",)
    )
    return (
        "SOURCE ONLY — vNIC update-mode observation on "
        f"`{document['expected_commit']}`\n\n"
        f"Packet: sha256 `{document['packet_sha256']}`\n\n"
        "| Case | Submission | Readback | Preservation | Independent recovery |\n"
        "| --- | --- | --- | --- | --- |\n"
        f"| {document['case']} | {' | '.join(cells)} |\n\n"
        "One owned-fixture case. Finite-update operands, snapshots and HMC text "
        "stay private.\nNo public updater, traffic or failover claim."
    )


def render(document: dict[str, Any]) -> str | None:
    """The Markdown matrix, or `None` when the document cannot be attributed."""
    run = document.get("run")
    if document.get("group") == "vnic-creation-policy":
        return _render_vnic_source(document)
    if document.get("group") == "client-ethernet-update":
        return _render_ethernet_update(document)
    if document.get("group") == "lpar-boot-start" or (
        isinstance(run, dict) and run.get("group") == "lpar-boot-start"
    ):
        return _render_boot_start(document)
    if (isinstance(run, dict) and run.get("group") == "vios-boot-source") or (
        document.get("source_only") is True
        and isinstance(run, dict)
        and run.get("group") != "vios-ame-source"
    ):
        return _render_vios_boot_source(document)
    if document.get("source_only") is True or (
        isinstance(run, dict) and run.get("group") == "vios-ame-source"
    ):
        return _render_vios_ame_source(document)
    attribution = _provenance(document)
    if attribution is None:
        return None
    commit, qualifier = attribution
    run = document["run"]
    rows = [allowlisted_row(row) for row in document.get("results", [])]
    counts = {
        status: sum(1 for row in rows if row["status"] == status)
        for status in _STATUSES
    }

    partial = is_partial(document)
    totals = (
        f"**TOTAL {len(rows)}** · PASS {counts['PASS']} · "
        f"FAIL {counts['FAIL']} · SKIP {counts['SKIP']}"
    )
    provenance_note = (
        "Rendered by `scripts/live_test_evidence.py` from the run's own results "
        "document. Row `data` and `note` fields and the document's `hmc` block "
        "are withheld: they carry HMC-derived text that is redacted only on "
        "FAIL rows."
    )

    heading = _PARTIAL_HEADING
    if run.get("group") == ROUND2_CORE or is_unmarked(document):
        heading = "**PARTIAL run** — completion unconfirmed. An interrupted call may have no row."
    interruption = [heading, ""] if partial else []
    lines = [
        *interruption,
        f"Live run on `{commit}`{qualifier}",
        "",
        _selection(run, partial),
        "",
        totals,
        "",
        "| " + " | ".join(_COLUMN_TITLES[key] for key in _ROW_ALLOWLIST) + " |",
        "|" + "---|" * len(_ROW_ALLOWLIST),
    ]
    # Columns are generated from the allowlist rather than written out, so the
    # allowlist is the single control: a field added to it is published, and a
    # field absent from it cannot be published by a second list drifting.
    lines.extend(
        "| " + " | ".join(_cell(key, row[key]) for key in _ROW_ALLOWLIST) + " |"
        for row in rows
    )
    lines.extend(["", provenance_note])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("results", type=Path, help="a test-results-*.json document")
    args = parser.parse_args(argv)

    try:
        document = json.loads(args.results.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(f"ERROR: cannot read {args.results}: {error}", file=sys.stderr)
        return 1
    if not isinstance(document, dict):
        print(f"ERROR: {args.results} is not a results document", file=sys.stderr)
        return 1

    from live_test import profile_evidence, st42_history

    if st42_history.core_selection(args.results, document) or profile_evidence.selected(
        args.results, document
    ):
        import hardware_matrix

        try:
            hardware_matrix.generate_matrix(args.results, hardware_matrix.ROOT)
        except hardware_matrix.MatrixError as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1

    matrix = render(document)
    if matrix is None:
        print(
            f"ERROR: {args.results} cannot be attributed to a commit through any "
            "accepted route, and an unattributed matrix is not evidence.\n"
            "       Generic results need the live runner's run.tested_commit; "
            "source records need their own complete recovery record.",
            file=sys.stderr,
        )
        return 1

    print(matrix)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
