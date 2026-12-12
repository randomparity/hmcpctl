"""Validate or backfill hardware history offline; history does not qualify a release."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import cached_property
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
CATALOG_COMMIT = "99fe229a34aee7bfea6bcdb9ff151e4664582c0d"
CATALOG_PATH = "docs/capabilities/maturity.json"
CATALOG_REFERENCE = (
    f"https://github.com/randomparity/hmcpctl/blob/{CATALOG_COMMIT}/{CATALOG_PATH}"
)
ISSUE_REFERENCE = "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-"
TESTED_COMMIT = "d360978386a91940ae223f467d98219bf8ee9525"
RECOVERY_REFERENCE = f"{ISSUE_REFERENCE}7016327030"
OBSERVATION_FIELDS = {
    "id",
    "operation",
    "observed_at",
    "tested_commit",
    "scenario",
    "provenance",
}
PROVENANCE_FIELDS = {
    "kind",
    "reference",
    "source_sha256",
    "event",
    "limitations",
    "recovery_reference",
}
GAP_FIELDS = {"id", "operation", "provenance", "reason"}
GAP_REASONS = {
    "failed",
    "unasserted",
    "insufficient",
    "not-operation",
    "matrix-unavailable",
}
SHA = r"[0-9a-f]{40}"
TIMESTAMP = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z"


@dataclass(frozen=True)
class SourceRule:
    kind: str
    digest: str
    scenario: str
    events: dict[str, str | None]
    limitations: frozenset[str] = frozenset()
    recovery_reference: str | None = None


SOURCE_RULES = {
    f"{ISSUE_REFERENCE}7015477110": SourceRule(
        "generated-matrix",
        "995dc551832928b85cc826d0cab5ded9c7c2a65509fe2610731eff16a6b9448b",
        "st74-vscsi-client",
        {"row-1": None, "row-2": "lpar.delete", "row-3": None, "row-4": "lpar.create"},
    ),
    f"{ISSUE_REFERENCE}7015638943": SourceRule(
        "generated-matrix",
        "76b352235189df8a69b157f8b4655d7d9f048da207f3cd89a796d259a377b3f7",
        "st4-read-only-selection",
        dict(
            zip(
                (f"row-{number}" for number in range(1, 17)),
                (
                    "lpar.get_description",
                    "lpar.get_msp",
                    "system.get_proc_compat_modes",
                    "lpar.get_proc_compat",
                    "memory_pool.list",
                    "vnic.list",
                    "processor_pool.list",
                    "processor_pool.get",
                    "lpar.get_memopt_score",
                    "lpar.list_memopt_scores",
                    "system.get_memopt_score",
                    "lpar.plan_memopt_scores",
                    "system.plan_memopt_score",
                    "resource_group.list_memopt_scores",
                    "resource_group.plan_memopt_scores",
                    "lpar.get_minimum_affinity_policy",
                ),
                strict=True,
            )
        ),
        frozenset({"st4-manual-recovery-run-specific"}),
        RECOVERY_REFERENCE,
    ),
    f"{ISSUE_REFERENCE}7015489662": SourceRule(
        "legacy-manual",
        "f0174ad74c1cb2e87f42ebffa032bd589095c328b6099965c778fe5efc87beb5",
        "manual-vpmem-lifecycle",
        {
            f"pmem-{verb}-volume": f"pmem.{verb}_volume"
            for verb in ("create", "rename", "delete", "get")
        }
        | {"pmem-list-volumes": "pmem.list_volumes"},
        frozenset({"matrix-unavailable", "manual-observation", "date-only"}),
    ),
    f"{ISSUE_REFERENCE}7015593356": SourceRule(
        "legacy-manual",
        "7d9244024b36d7396f8b226c40156d7b4d979db2804a7402304bd2d388654dda",
        "manual-client-adapters",
        {
            "add-vscsi": "adapter.add_vscsi",
            "add-vfc": "adapter.add_vfc",
            "get-vscsi": "adapter.get",
            "get-vfc": "adapter.get",
            "delete-vscsi": "adapter.delete",
            "delete-vfc": "adapter.delete",
        },
        frozenset({"matrix-unavailable", "manual-observation", "date-only"}),
    ),
}


UNASSERTED_EVENTS = {
    f"{ISSUE_REFERENCE}7015477110": {"row-2"},
    f"{ISSUE_REFERENCE}7015638943": {"row-6"},
}


class HistoryError(ValueError):
    """An artifact cannot safely become public history."""


def require(condition: object, message: str) -> None:
    if not condition:
        raise HistoryError(message)


def matches(pattern: str, value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def exact_fields(value: object, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HistoryError(
            f"{label} fields differ from the closed schema; correct the document"
        )
    require(
        set(value) == fields,
        f"{label} fields differ from the closed schema; correct the document",
    )
    return value


def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key; correct the document")
        result[key] = value
    return result


def parse_json(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text, object_pairs_hook=unique_pairs)
    except (ValueError, TypeError) as error:
        raise HistoryError("invalid JSON; correct the document") from error
    require(
        isinstance(value, dict), "JSON root must be an object; correct the document"
    )
    return value


def load_json(path: Path) -> dict[str, Any]:
    try:
        return parse_json(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise HistoryError(
            "cannot read artifact; check the selected input file"
        ) from error


def document_rows(document: object, key: str) -> list[Any]:
    value = exact_fields(document, {"format_version", key}, "document")
    require(
        type(value["format_version"]) is int and value["format_version"] == 1,
        "format_version must be integer 1; correct the document",
    )
    require(
        isinstance(value[key], list),
        "document records must be an array; correct the document",
    )
    return value[key]


@dataclass
class HistoryContext:
    root: Path
    operations: set[str]

    @cached_property
    def catalog(self) -> tuple[dict[str, Any], str]:
        try:
            raw = subprocess.run(
                ["git", "show", f"{CATALOG_COMMIT}:{CATALOG_PATH}"],
                cwd=self.root,
                check=True,
                capture_output=True,
                timeout=30,
                env=dict(os.environ, GIT_ALLOW_PROTOCOL=""),
            ).stdout
            document = parse_json(raw.decode("utf-8"))
        except (subprocess.SubprocessError, OSError, UnicodeError) as error:
            raise HistoryError(
                "cannot read pinned catalog; prepare its commit and blob locally "
                "before offline import"
            ) from error
        require(
            type(document.get("format_version")) is int
            and document["format_version"] == 4,
            "pinned catalog format is unsupported; inspect the selected source",
        )
        return document, hashlib.sha256(raw).hexdigest()

    @cached_property
    def catalog_observations(self) -> dict[str, dict[str, Any]]:
        document, _ = self.catalog
        return {
            evidence["id"]: evidence
            for operation in document["operations"]
            for evidence in operation["evidence"]
            if evidence["channel"] == "live"
        }

    @cached_property
    def catalog_classifications(self) -> dict[str, str]:
        return {
            row["observation"]["provenance"]["event"]: row["result"]
            for row in catalog_rows(self)
        }

    @cached_property
    def matrix_timestamps(self) -> dict[str, str]:
        snapshot = load_json(
            self.root / "docs/capabilities/hardware-history-sources.json"
        )
        timestamps = {}
        for item in document_rows(snapshot, "records"):
            row = exact_fields(item, {"result", "observation"}, "source row")
            if row["result"] != "passed":
                continue
            observation = exact_fields(
                row["observation"], OBSERVATION_FIELDS, "observation"
            )
            provenance = exact_fields(
                observation["provenance"], PROVENANCE_FIELDS, "provenance"
            )
            if provenance["kind"] != "generated-matrix":
                continue
            identity, observed = observation["id"], observation["observed_at"]
            require(
                matches(r"[0-9a-f]{64}", identity) and matches(TIMESTAMP, observed),
                "matrix snapshot identity or timestamp is malformed",
            )
            require(identity not in timestamps, "matrix snapshot repeats an identity")
            timestamps[identity] = observed
        return timestamps

    @cached_property
    def catalog_events(self) -> dict[str, tuple[str, str]]:
        document, _ = self.catalog
        return {
            evidence["id"]: (operation["operation"], evidence["scenario"])
            for operation in document["operations"]
            for evidence in operation["evidence"]
            if evidence["channel"] == "live"
        }


def context_at(root: Path) -> HistoryContext:
    document = load_json(root / "docs/capabilities/operations.json")
    rows = document_rows(document, "operations")
    require(
        all(
            isinstance(row, dict) and isinstance(row.get("operation"), str)
            for row in rows
        ),
        "operation registry is malformed; correct its records",
    )
    return HistoryContext(root, {row["operation"] for row in rows})


def record_identity(reference: str, event: str) -> str:
    coordinates = json.dumps([reference, event], separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(coordinates).hexdigest()


def date_interval(value: object) -> tuple[datetime, datetime]:
    if not isinstance(value, str):
        raise HistoryError("observation date must be a string; correct the record")
    try:
        if matches(r"\d{4}-\d{2}-\d{2}", value):
            day = date.fromisoformat(value)
            return datetime.combine(day, time.min, UTC), datetime.combine(
                day, time.max, UTC
            )
        require(
            matches(TIMESTAMP, value), "observation timestamp must be canonical UTC"
        )
        instant = datetime.fromisoformat(value)
        return instant, instant
    except ValueError as error:
        raise HistoryError(
            "invalid calendar date; correct the source observation"
        ) from error


def validate_provenance(
    value: object,
    context: HistoryContext,
    operation: str | None,
) -> tuple[dict[str, Any], str | None]:
    provenance = exact_fields(value, PROVENANCE_FIELDS, "provenance")
    reference, event = provenance["reference"], provenance["event"]
    require(
        isinstance(reference, str) and isinstance(event, str),
        "source reference/event must be strings; correct the record",
    )
    limitations = provenance["limitations"]
    require(
        isinstance(limitations, list)
        and all(isinstance(item, str) for item in limitations),
        "limitations must be a string array; correct the record",
    )
    require(
        len(limitations) == len(set(limitations)),
        "repeated limitation; correct the record",
    )
    if reference == CATALOG_REFERENCE:
        return validate_catalog_provenance(provenance, context, operation)
    rule = SOURCE_RULES.get(reference)
    if rule is None:
        # New run matrices retain the existing format and source/event identity.
        # Review establishes source truth; the append command validates the matrix.
        from hardware_matrix import PUBLIC_REFERENCE

        require(
            provenance["kind"] == "generated-matrix"
            and matches(PUBLIC_REFERENCE.pattern, reference)
            and matches(r"[0-9a-f]{64}", provenance["source_sha256"])
            and matches(r"row-[a-z0-9][a-z0-9-]*", event)
            and limitations == []
            and provenance["recovery_reference"] is None,
            "source reference is not a reviewed legacy source or generated matrix",
        )
        return provenance, None
    require(
        provenance["kind"] == rule.kind and provenance["source_sha256"] == rule.digest,
        "source class/digest conflicts with reviewed provenance",
    )
    require(
        set(limitations) == rule.limitations
        and provenance["recovery_reference"] == rule.recovery_reference,
        "source limitations/recovery conflict with reviewed provenance",
    )
    require(
        event in rule.events or (event == "source" and operation is None),
        "source event is not a reviewed public coordinate",
    )
    require(
        operation is None or rule.events.get(event) == operation,
        "source operation conflicts with its reviewed event",
    )
    return provenance, rule.scenario


def validate_catalog_provenance(
    provenance: dict[str, Any],
    context: HistoryContext,
    operation: str | None,
) -> tuple[dict[str, Any], str | None]:
    require(
        provenance["kind"] == "legacy-catalog"
        and provenance["source_sha256"] == context.catalog[1],
        "catalog class/digest conflicts with the pinned source",
    )
    require(
        provenance["limitations"] == ["matrix-unavailable"]
        and provenance["recovery_reference"] is None,
        "catalog requires its missing-matrix limitation",
    )
    event = provenance["event"]
    require(
        event in context.catalog_events or (event == "source" and operation is None),
        "catalog event is not in the pinned public source",
    )
    expected = context.catalog_events.get(event)
    require(
        operation is None or (expected is not None and operation == expected[0]),
        "catalog operation conflicts with its source event",
    )
    return provenance, expected[1] if expected else None


def validate_coordinate(
    record: dict[str, Any], context: HistoryContext, *, positive: bool
) -> str | None:
    operation = record["operation"]
    require(
        isinstance(operation, str) or (operation is None and not positive),
        "operation must be a registered identifier; correct the record",
    )
    require(
        operation is None or operation in context.operations,
        "operation is not registered; correct the source mapping",
    )
    provenance, scenario = validate_provenance(record["provenance"], context, operation)
    require(
        record["id"] == record_identity(provenance["reference"], provenance["event"]),
        "observation identity conflicts with its source coordinate",
    )
    return scenario


def validate_record(record: object, context: HistoryContext) -> dict[str, Any]:
    value = exact_fields(record, OBSERVATION_FIELDS, "observation")
    scenario = validate_coordinate(value, context, positive=True)
    require(
        value["scenario"] == scenario
        if scenario is not None
        else matches(r"st[0-9]+-[a-z0-9-]+", value["scenario"]),
        "scenario is not the reviewed public scenario",
    )
    require(
        matches(SHA, value["tested_commit"]),
        "tested commit must be a full lowercase SHA",
    )
    observed, _ = date_interval(value["observed_at"])
    reference = value["provenance"]["reference"]
    event = value["provenance"]["event"]
    if reference != CATALOG_REFERENCE and reference not in SOURCE_RULES:
        require(
            matches(TIMESTAMP, value["observed_at"]) and observed <= datetime.now(UTC),
            "new generated matrix history requires a precise past UTC timestamp",
        )
    if reference == CATALOG_REFERENCE:
        source = context.catalog_observations[event]
        require(
            catalog_result(source) == "passed",
            "catalog source does not assert a success",
        )
        require(
            all(
                value[field] == source[field]
                for field in ("observed_at", "tested_commit")
            ),
            "catalog observation attribution conflicts with the pinned source",
        )
    if reference in SOURCE_RULES:
        require(
            event not in UNASSERTED_EVENTS.get(reference, set()),
            "source event has no asserted success; retain it as a gap",
        )
        require(
            value["tested_commit"] == TESTED_COMMIT
            and value["observed_at"][:10] == "2026-11-19",
            "observation attribution conflicts with the reviewed run",
        )
        rule = SOURCE_RULES[value["provenance"]["reference"]]
        require(
            (len(value["observed_at"]) == 10) == (rule.kind == "legacy-manual"),
            "observation precision conflicts with its reviewed source",
        )
        if rule.kind == "generated-matrix":
            require(
                value["observed_at"] == context.matrix_timestamps.get(value["id"]),
                "matrix timestamp conflicts with its reviewed snapshot",
            )
    return value


def validate_history(document: object, context: HistoryContext) -> list[dict[str, Any]]:
    records = [
        validate_record(row, context) for row in document_rows(document, "observations")
    ]
    require(
        len(records) == len({row["id"] for row in records}),
        "history has a repeated identity; preserve one immutable observation",
    )
    return records


def validate_gap(record: object, context: HistoryContext) -> dict[str, Any]:
    value = exact_fields(record, GAP_FIELDS, "gap")
    validate_coordinate(value, context, positive=False)
    require(
        isinstance(value["reason"], str) and value["reason"] in GAP_REASONS,
        "gap reason is unsupported; use a documented reason",
    )
    require(
        value["provenance"]["event"] != "source"
        or value["reason"] in {"matrix-unavailable", "insufficient"},
        "source-wide gap has an incompatible reason",
    )
    require(
        value["reason"] != "matrix-unavailable"
        or (
            value["provenance"]["event"] == "source"
            and value["operation"] is None
            and "matrix-unavailable" in value["provenance"]["limitations"]
        ),
        "missing-matrix gap requires a source-wide missing-matrix limitation",
    )
    provenance = value["provenance"]
    reference, event = provenance["reference"], provenance["event"]
    if event != "source":
        if reference == CATALOG_REFERENCE:
            expected_reason = context.catalog_classifications[event]
            expected_operation = context.catalog_events[event][0]
        else:
            expected_operation = SOURCE_RULES[reference].events[event]
            if expected_operation is None:
                expected_reason = "not-operation"
            elif event in UNASSERTED_EVENTS.get(reference, set()):
                expected_reason = "unasserted"
            else:
                expected_reason = "passed"
        if expected_reason == "passed":
            expected_reason = "insufficient"
        require(
            value["reason"] == expected_reason,
            "gap reason conflicts with its reviewed source outcome; "
            "correct the source classification",
        )
        require(
            expected_reason == "insufficient"
            or value["operation"] == expected_operation,
            "gap operation conflicts with its reviewed source outcome; "
            "preserve the attributable operation",
        )
    return value


def validate_gaps(document: object, context: HistoryContext) -> list[dict[str, Any]]:
    gaps = [validate_gap(row, context) for row in document_rows(document, "gaps")]
    require(
        len(gaps) == len({row["id"] for row in gaps}),
        "gap report has repeated identities",
    )
    return gaps


def merge_observations(
    existing: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    negative_gaps: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged = list(existing)
    known = {record["id"]: record for record in existing}
    for record in candidates:
        prior = known.get(record["id"])
        require(
            prior is None or prior == record,
            "conflicting observation identity; inspect source mapping",
        )
        if prior is None:
            known[record["id"]] = record
            merged.append(record)
    for gap in negative_gaps:
        require(
            gap["id"] not in known,
            "source outcome conflicts with positive history; inspect the evidence",
        )
    return merged


def observation_views(records: list[dict[str, Any]]) -> dict[str, Any]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        grouped.setdefault(record["operation"], []).append(record)
    result = {}
    for operation, rows in sorted(grouped.items()):
        intervals = [(row, *date_interval(row["observed_at"])) for row in rows]
        earliest_end = min(end for _, _, end in intervals)
        latest_start = max(start for _, start, _ in intervals)
        result[operation] = {
            "first": [row for row, start, _ in intervals if start <= earliest_end],
            "last": [row for row, _, end in intervals if end >= latest_start],
        }
        for selected in result[operation].values():
            selected.sort(key=lambda row: (row["observed_at"], row["id"]))
    return result


def make_gap(
    observation: dict[str, Any], reason: str, context: HistoryContext
) -> dict[str, Any]:
    require(
        set(observation) <= OBSERVATION_FIELDS and "provenance" in observation,
        "insufficient observation has unsupported fields; correct the source document",
    )
    provenance = observation["provenance"]
    require(
        isinstance(provenance, dict),
        "insufficient observation requires safe provenance",
    )
    reference, event = provenance.get("reference"), provenance.get("event")
    require(
        isinstance(reference, str) and isinstance(event, str),
        "gap requires a safe source coordinate",
    )
    gap = {
        "id": record_identity(reference, event),
        "operation": observation.get("operation"),
        "provenance": provenance,
        "reason": reason,
    }
    require(
        "id" not in observation or observation["id"] == gap["id"],
        "gap identity conflicts with its source coordinate",
    )
    validate_gap(gap, context)
    scenario = validate_coordinate(gap, context, positive=False)
    if observation.get("scenario") is not None:
        require(
            observation["scenario"] == scenario,
            "gap scenario is not the reviewed public scenario",
        )
    if observation.get("tested_commit") is not None:
        expected_commit = (
            TESTED_COMMIT
            if reference in SOURCE_RULES
            else context.catalog_observations.get(event, {}).get("tested_commit")
        )
        require(
            matches(SHA, observation["tested_commit"])
            and observation["tested_commit"] == expected_commit,
            "gap tested commit conflicts with its reviewed source",
        )
    if observation.get("observed_at") is not None:
        observed = observation["observed_at"]
        date_interval(observed)
        if reference in SOURCE_RULES:
            require(
                observed[:10] == "2026-11-19"
                and (len(observed) == 10)
                == (SOURCE_RULES[reference].kind == "legacy-manual"),
                "gap date or precision conflicts with its reviewed source",
            )
        else:
            require(
                observed
                == context.catalog_observations.get(event, {}).get("observed_at"),
                "gap date conflicts with the pinned source",
            )
    return gap


def catalog_rows(context: HistoryContext) -> list[dict[str, Any]]:
    document, digest = context.catalog
    rows = []
    for operation in document["operations"]:
        for evidence in operation["evidence"]:
            if evidence["channel"] != "live":
                continue
            provenance = {
                "kind": "legacy-catalog",
                "reference": CATALOG_REFERENCE,
                "source_sha256": digest,
                "event": evidence["id"],
                "limitations": ["matrix-unavailable"],
                "recovery_reference": None,
            }
            record = {
                field: evidence.get(field)
                for field in ("observed_at", "tested_commit", "scenario")
            }
            record.update(
                operation=operation["operation"],
                provenance=provenance,
                id=record_identity(CATALOG_REFERENCE, evidence["id"]),
            )
            result = catalog_result(evidence)
            if result == "passed":
                try:
                    validate_record(record, context)
                except HistoryError:
                    result = "insufficient"
            if result != "passed":
                record = {key: record[key] for key in ("id", "operation", "provenance")}
            rows.append({"result": result, "observation": record})
    return rows


def catalog_result(evidence: dict[str, Any]) -> str:
    if evidence.get("result") == "failed":
        return "failed"
    assertions = evidence.get("assertions")
    if (
        evidence.get("result") == "passed"
        and isinstance(assertions, list)
        and assertions
        and all(isinstance(value, str) and value for value in assertions)
        and evidence.get("cleanup") in {"passed", "not-required"}
    ):
        return "passed"
    return "insufficient"


def project_source_rows(
    rows: list[Any],
    context: HistoryContext,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    positives, gaps = [], []
    outcomes: dict[str, tuple[str, dict[str, Any]]] = {}
    source_gaps: dict[str, dict[str, Any]] = {}
    for item in rows:
        row = exact_fields(item, {"result", "observation"}, "source row")
        require(
            isinstance(row["result"], str)
            and row["result"] in GAP_REASONS | {"passed"},
            "source result is unsupported; correct the source classification",
        )
        require(
            row["result"] != "matrix-unavailable",
            "missing matrix is derived from source limitations",
        )
        record = (
            validate_record(row["observation"], context)
            if row["result"] == "passed"
            else make_gap(row["observation"], row["result"], context)
        )
        identity = record["id"]
        outcome = row["result"], record
        require(
            identity not in outcomes or outcomes[identity] == outcome,
            "source classifications/content conflict at one event",
        )
        if identity in outcomes:
            continue
        outcomes[identity] = outcome
        if row["result"] != "passed":
            gaps.append(record)
            continue
        positives.append(record)
        if "matrix-unavailable" in record["provenance"]["limitations"]:
            provenance = dict(record["provenance"], event="source")
            gap = make_gap(
                {"operation": None, "provenance": provenance},
                "matrix-unavailable",
                context,
            )
            source_gaps[gap["id"]] = gap
    gaps.extend(source_gaps.values())
    validate_gaps({"format_version": 1, "gaps": gaps}, context)
    merge_observations([], positives, gaps)
    return positives, gaps


def backfill(root: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    context = context_at(root)
    snapshot = load_json(root / "docs/capabilities/hardware-history-sources.json")
    rows = document_rows(snapshot, "records")
    projected = project_source_rows(catalog_rows(context) + rows, context)
    reviewed = {
        (reference, event)
        for reference, rule in SOURCE_RULES.items()
        for event in rule.events
    }
    supplied = {
        (
            row["observation"]["provenance"]["reference"],
            row["observation"]["provenance"]["event"],
        )
        for row in rows
    }
    require(
        supplied == reviewed,
        "source snapshot does not match the reviewed source/event set; "
        "restore the complete reviewed snapshot before backfill",
    )
    return projected


def atomic_write(path: Path, document: dict[str, Any]) -> None:
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".hardware-history-",
            delete=False,
        ) as handle:
            temporary = handle.name
            json.dump(document, handle, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    except OSError as error:
        raise HistoryError(
            "cannot write artifact; check output directory permissions and replay"
        ) from error
    finally:
        if temporary is not None and os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError as error:
                raise HistoryError(
                    "cannot clean own temporary artifact; check directory permissions"
                ) from error


def import_artifacts(
    root: Path, records: list[dict[str, Any]], old_gaps: list[dict[str, Any]]
) -> None:
    candidates, gaps = backfill(root)
    merged = merge_observations(records, candidates, old_gaps + gaps)
    inventory = root / "docs/capabilities"
    if merged != records:
        atomic_write(
            inventory / "hardware-history.json",
            {"format_version": 1, "observations": merged},
        )
    if gaps != old_gaps or not (inventory / "hardware-history-gaps.json").exists():
        atomic_write(
            inventory / "hardware-history-gaps.json",
            {"format_version": 1, "gaps": gaps},
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--backfill", action="store_true")
    group.add_argument("--views", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    try:
        context = context_at(args.root)
        inventory = args.root / "docs/capabilities"
        records = validate_history(
            load_json(inventory / "hardware-history.json"), context
        )
        gap_path = inventory / "hardware-history-gaps.json"
        gaps = validate_gaps(load_json(gap_path), context) if gap_path.exists() else []
        merge_observations(records, [], gaps)
        if args.backfill:
            import_artifacts(args.root, records, gaps)
        elif args.views:
            print(json.dumps(observation_views(records), indent=2))
        else:
            print(f"hardware history: {len(records)} validated observations")
    except (HistoryError, KeyError, TypeError, AttributeError) as error:
        message = (
            str(error)
            if isinstance(error, HistoryError)
            else "malformed source shape; correct the document"
        )
        print(f"hardware history: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
