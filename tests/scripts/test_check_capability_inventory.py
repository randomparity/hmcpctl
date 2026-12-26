"""Contract tests for the capability-inventory validator."""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
MODULE_PATH = ROOT / "scripts" / "check_capability_inventory.py"
sys.path.insert(0, str(MODULE_PATH.parent))
# Script imports follow the explicit source-root setup above.
from capability_evidence import registry as capability_registry  # noqa: E402
from capability_evidence import schema as capability_schema  # noqa: E402
from capability_evidence import verification as capability_verification  # noqa: E402

SPEC = importlib.util.spec_from_file_location("check_capability_inventory", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
inventory = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = inventory
SPEC.loader.exec_module(inventory)


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _digest(character: str) -> str:
    return "-".join([character * 8] * 8)


def _minimal_inventory(root: Path) -> None:
    root.mkdir(exist_ok=True)
    _write_json(
        root / "hardware-history.json", {"format_version": 1, "observations": []}
    )
    _write_json(
        root / "corpora.json",
        {
            "format_version": 1,
            "corpora": [
                {
                    "id": "commands-p10",
                    "source_url": "https://example.test/commands",
                    "archive_sha256": _digest("a"),
                    "captured_pages": 1,
                    "navigation_pages": 0,
                }
            ],
            "topics": [
                {
                    "id": "commands-p10:alpha",
                    "corpus": "commands-p10",
                    "path": "alpha.md",
                    "source_url": "https://example.test/alpha",
                    "captured": "2026-08-23T00:00:00Z",
                    "sha256": _digest("b"),
                    "classification": "operation",
                    "reason": "command reference",
                }
            ],
            "source_units": [
                {
                    "id": "commands-p10:alpha:L10",
                    "topic": "commands-p10:alpha",
                    "kind": "command-option",
                    "line": 10,
                    "sha256": _digest("c"),
                    "text": "--name | resource name",
                    "accounting": {"kind": "row", "id": "cli:alpha"},
                }
            ],
        },
    )
    _write_json(
        root / "rows.json",
        {
            "format_version": 1,
            "rows": [
                {
                    "id": "cli:alpha",
                    "kind": "cli-command",
                    "name": "alpha",
                    "modes": [],
                    "parameters": ["commands-p10:alpha:L10"],
                    "source_units": ["commands-p10:alpha:L10"],
                    "releases": ["power10"],
                    "disposition": {"kind": "coverage-child", "issue": 637},
                }
            ],
        },
    )
    _write_json(
        root / "operations.json",
        {"format_version": 1, "operations": []},
    )
    _write_json(
        root / "maturity.json",
        {
            "format_version": capability_schema.MATURITY_FORMAT_VERSION,
            "admission_policy": "existing-runtime-guards",
            "operations": [],
        },
    )


def _scope(
    variant: str = "default", parameters: list[dict[str, str]] | None = None
) -> dict[str, object]:
    return {"variant": variant, "parameters": parameters or []}


def _operation(
    operation: str = "system.list", state: str = "implemented"
) -> dict[str, object]:
    scope = _scope()
    return {
        "operation": operation,
        "implementation": {
            "state": state,
            "implemented_scope": [] if state == "absent" else [scope],
            "missing_scope": [scope] if state == "absent" else [],
        },
    }


@pytest.mark.parametrize(
    ("operation", "direct_tests"),
    [
        (
            "lpar.dlpar_proc",
            {
                "tests/lpar/test_lpar_rmw.py",
                "tests/lpar/test_dlpar_operations.py",
                "tests/test_live_processor_sharing_weight_arm.py",
            },
        ),
        (
            "lpar.modify",
            {
                "tests/lpar/test_lpar_rmw.py",
                "tests/unit/test_lpar_modify_workflow.py",
                "tests/app/test_cli_commands.py",
            },
        ),
    ],
)
def test_sharing_weight_implemented_variant_has_direct_contract_tests(
    operation, direct_tests
):
    maturity = json.loads((ROOT / "docs/capabilities/maturity.json").read_text())
    records = json.loads((ROOT / "docs/capabilities/operations.json").read_text())
    record = next(
        row for row in maturity["operations"] if row["operation"] == operation
    )
    assert {
        "variant": "sharing-and-uncapped-weight-current-configuration",
        "parameters": [],
    } in record["implementation"]["implemented_scope"]
    binding = next(
        row for row in records["operations"] if row["operation"] == operation
    )
    assert direct_tests <= set(binding["tests"])


def _write_maturity(root: Path, records: list[dict[str, object]]) -> None:
    _write_json(
        root / "maturity.json",
        {
            "format_version": capability_schema.MATURITY_FORMAT_VERSION,
            "admission_policy": "existing-runtime-guards",
            "operations": records,
        },
    )


@pytest.fixture
def registered_inventory(
    tmp_path: Path,
) -> tuple[capability_registry.RegistryTool, ...]:
    _minimal_inventory(tmp_path)
    tool = next(
        tool
        for tool in capability_registry.discover_registry()
        if tool.operation == "system.list"
    )
    _write_json(
        tmp_path / "operations.json",
        {
            "format_version": 1,
            "operations": [
                {
                    "tool": tool.tool,
                    "operation": tool.operation,
                    "handler": tool.handler,
                    "signature": tool.signature,
                    "surfaces": list(tool.surfaces),
                    "row_ids": [],
                    "composite_reason": "anonymous fixture operation",
                    "tests": ["tests/scripts/test_check_capability_inventory.py"],
                }
            ],
        },
    )
    (tmp_path / "tests/scripts").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tests/scripts/test_check_capability_inventory.py").touch()
    _write_maturity(tmp_path, [_operation(tool.operation)])
    return (tool,)


def _maturity_report(
    root: Path,
    registry: tuple[capability_registry.RegistryTool, ...],
    records: list[dict[str, object]],
) -> inventory.Report:
    _write_maturity(root, records)
    return inventory.validate_inventory(root, registry, repo_root=root)


def test_load_json_rejects_duplicate_keys(tmp_path: Path) -> None:
    path = tmp_path / "duplicate.json"
    path.write_text('{"format_version":1,"format_version":1}', encoding="utf-8")
    with pytest.raises(
        capability_schema.InventoryError, match="duplicate key.*format_version"
    ):
        capability_schema.load_json(path)


def test_validation_detects_dangling_and_double_accounted_units(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    rows = json.loads((tmp_path / "rows.json").read_text())
    rows["rows"][0]["source_units"].append("missing-unit")
    rows["rows"].append({**rows["rows"][0], "id": "cli:beta"})
    _write_json(tmp_path / "rows.json", rows)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert any("missing-unit" in error for error in report.errors)
    assert any("accounted by more than one row" in error for error in report.errors)


def test_unknowns_and_proposed_exclusions_prevent_completeness(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    rows = json.loads((tmp_path / "rows.json").read_text())
    rows["rows"][0]["disposition"] = {
        "kind": "unknown",
        "question": "Source does not state whether this is supported.",
    }
    _write_json(tmp_path / "rows.json", rows)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert not report.complete
    assert report.unknown_ids == ("cli:alpha",)
    assert not report.errors


def _write_adr(repo_root: Path, name: str, status: str) -> None:
    adr_dir = repo_root / "docs" / "adr"
    adr_dir.mkdir(parents=True, exist_ok=True)
    (adr_dir / name).write_text(
        f"# Fixture decision\n\n## Status\n\n{status}\n\n## Context\n\nFixture.\n",
        encoding="utf-8",
    )


def _set_disposition(root: Path, disposition: dict[str, object]) -> None:
    rows = json.loads((root / "rows.json").read_text())
    rows["rows"][0]["disposition"] = disposition
    _write_json(root / "rows.json", rows)


def test_approved_exclusion_with_accepted_adr_is_complete(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    _write_adr(tmp_path, "0042-skip-fixture-job.md", "Accepted (2026-12-08).")
    _set_disposition(
        tmp_path,
        {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
    )

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert report.errors == ()
    assert report.complete
    assert report.pending_ids == ()
    assert report.proposed_exclusion_ids == ()
    assert report.unknown_ids == ()


@pytest.mark.parametrize(
    ("disposition", "adr_files", "message"),
    [
        pytest.param(
            {"kind": "approved-exclusion", "reason": "  ", "adr": 42},
            {"0042-skip-fixture-job.md": "Accepted"},
            "approved exclusion requires reason",
            id="blank-reason",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "adr": 42},
            {"0042-skip-fixture-job.md": "Accepted"},
            "approved exclusion requires reason",
            id="missing-reason",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed."},
            {},
            "approved exclusion requires a positive integer adr",
            id="missing-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": True},
            {"0001-skip-fixture-job.md": "Accepted"},
            "approved exclusion requires a positive integer adr",
            id="bool-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": "42"},
            {"0042-skip-fixture-job.md": "Accepted"},
            "approved exclusion requires a positive integer adr",
            id="string-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 0},
            {"0000-skip-fixture-job.md": "Accepted"},
            "approved exclusion requires a positive integer adr",
            id="zero-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {},
            "ADR 0042 must match exactly one docs/adr/0042-*.md, found 0",
            id="absent-adr-file",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {"0042-first.md": "Accepted", "0042-second.md": "Accepted"},
            "ADR 0042 must match exactly one docs/adr/0042-*.md, found 2",
            id="duplicate-adr-file",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {"0042-skip-fixture-job.md": "Proposed for a fixture issue."},
            "ADR 0042 status is not Accepted",
            id="proposed-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {"0042-skip-fixture-job.md": "> **Superseded by [0043]**\n\nAccepted"},
            "ADR 0042 status is not Accepted",
            id="superseded-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {"0042-skip-fixture-job.md": "Accepted\n\n> **Superseded by [0043]**"},
            "ADR 0042 status is not Accepted",
            id="accepted-then-superseded-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {
                "0042-skip-fixture-job.md": "Accepted\n\n> **Partially superseded by [0043]**"
            },
            "ADR 0042 status is not Accepted",
            id="partially-superseded-adr",
        ),
        pytest.param(
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            {"0042-skip-fixture-job.md": "Accepted-pending-review"},
            "ADR 0042 status is not Accepted",
            id="hyphenated-accepted-adr",
        ),
    ],
)
def test_approved_exclusion_rejects_invalid_record(
    tmp_path: Path,
    disposition: dict[str, object],
    adr_files: dict[str, str],
    message: str,
) -> None:
    _minimal_inventory(tmp_path)
    for name, status in adr_files.items():
        _write_adr(tmp_path, name, status)
    _set_disposition(tmp_path, disposition)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert report.errors == (f"row cli:alpha: {message}",)
    assert not report.complete


@pytest.mark.parametrize("shape", ["symlink", "directory"])
def test_approved_exclusion_rejects_non_regular_adr(tmp_path: Path, shape: str) -> None:
    _minimal_inventory(tmp_path)
    _write_adr(tmp_path, "0007-real-decision.md", "Accepted")
    target = tmp_path / "docs" / "adr" / "0042-skip-fixture-job.md"
    if shape == "symlink":
        target.symlink_to(target.with_name("0007-real-decision.md"))
    else:
        target.mkdir()
    _set_disposition(
        tmp_path,
        {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
    )

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert report.errors == ("row cli:alpha: ADR 0042 is not a regular file",)


def test_approved_exclusion_reports_unreadable_adr(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    adr_dir = tmp_path / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    (adr_dir / "0042-skip-fixture-job.md").write_bytes(b"## Status\n\n\xffAccepted\n")
    _set_disposition(
        tmp_path,
        {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
    )

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert len(report.errors) == 1
    assert report.errors[0].startswith("row cli:alpha: ADR 0042 cannot be read: ")


def test_approved_exclusion_rejects_adr_without_status_heading(
    tmp_path: Path,
) -> None:
    _minimal_inventory(tmp_path)
    adr_dir = tmp_path / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    (adr_dir / "0042-skip-fixture-job.md").write_text(
        "# Fixture decision\n\nStatus: accepted\n", encoding="utf-8"
    )
    _set_disposition(
        tmp_path,
        {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
    )

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert report.errors == ("row cli:alpha: ADR 0042 status is not Accepted",)


def test_registry_evidence_checks_signature_and_paths(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    operations = {
        "format_version": 1,
        "operations": [
            {
                "tool": "hmc_alpha",
                "operation": "alpha.read",
                "handler": "example.handler",
                "signature": "(name: str)",
                "surfaces": ["mcp"],
                "row_ids": ["cli:alpha"],
                "composite_reason": None,
                "tests": ["tests/missing.py"],
            }
        ],
    }
    _write_json(tmp_path / "operations.json", operations)
    discovered = (
        capability_registry.RegistryTool(
            tool="hmc_alpha",
            operation="alpha.read",
            handler="example.handler",
            signature="(other: str)",
            surfaces=("mcp",),
        ),
    )

    report = inventory.validate_inventory(tmp_path, discovered, repo_root=tmp_path)

    assert any("signature" in error for error in report.errors)
    assert any("tests/missing.py" in error for error in report.errors)


UNBACKED_ALPHA = "row cli:alpha: supported row has no operation listing it in row_ids"


@pytest.mark.parametrize(
    ("disposition", "row_ids", "unbacked"),
    [
        ({"kind": "supported"}, [], True),
        ({"kind": "supported"}, ["cli:alpha"], False),
        ({"kind": "coverage-child", "issue": 637}, [], False),
    ],
)
def test_supported_rows_require_a_backing_operation(
    tmp_path: Path,
    registered_inventory: tuple[capability_registry.RegistryTool, ...],
    disposition: dict[str, object],
    row_ids: list[str],
    unbacked: bool,
) -> None:
    rows = json.loads((tmp_path / "rows.json").read_text())
    rows["rows"][0]["disposition"] = disposition
    _write_json(tmp_path / "rows.json", rows)
    operations = json.loads((tmp_path / "operations.json").read_text())
    operations["operations"][0]["row_ids"] = row_ids
    _write_json(tmp_path / "operations.json", operations)

    report = inventory.validate_inventory(
        tmp_path, registered_inventory, repo_root=tmp_path
    )

    assert (UNBACKED_ALPHA in report.errors) is unbacked
    assert not [error for error in report.errors if error != UNBACKED_ALPHA]


@pytest.mark.parametrize(
    ("entry", "type_name"),
    [(["cli:alpha"], "list"), ({"id": "cli:alpha"}, "dict"), (7, "int")],
    ids=["list", "object", "int"],
)
def test_non_string_row_ids_entry_is_a_row_error(
    tmp_path: Path,
    registered_inventory: tuple[capability_registry.RegistryTool, ...],
    entry: object,
    type_name: str,
) -> None:
    rows = json.loads((tmp_path / "rows.json").read_text())
    rows["rows"][0]["disposition"] = {"kind": "supported"}
    _write_json(tmp_path / "rows.json", rows)
    operations = json.loads((tmp_path / "operations.json").read_text())
    operations["operations"][0]["row_ids"] = [entry]
    _write_json(tmp_path / "operations.json", operations)

    report = inventory.validate_inventory(
        tmp_path, registered_inventory, repo_root=tmp_path
    )

    assert (
        f"operation evidence hmc_list_systems: row_ids[0] must be a string, not {type_name}"
        in report.errors
    )
    assert UNBACKED_ALPHA in report.errors


def test_write_runtime_projection_is_atomic(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "projection.json"
    path.write_text("old\n", encoding="utf-8")

    def fail_replace(_temporary, _path):
        raise OSError("replacement failed")

    monkeypatch.setattr(Path, "replace", fail_replace)

    with pytest.raises(OSError, match="replacement failed"):
        capability_verification.write_runtime_projection(path, "new\n")

    assert path.read_text(encoding="utf-8") == "old\n"
    assert not list(tmp_path.glob(".projection.json.*.tmp"))


@pytest.mark.parametrize("contents", [None, "not json\n", "{}\n"])
def test_default_gate_rejects_missing_malformed_and_drifted_projection(
    tmp_path: Path, monkeypatch, capsys, contents: str | None
) -> None:
    inventory_root = tmp_path / "inventory"
    _minimal_inventory(inventory_root)
    projection = tmp_path / "_operation_maturity.json"
    if contents is not None:
        projection.write_text(contents, encoding="utf-8")
    monkeypatch.setattr(inventory, "DEFAULT_RUNTIME_PROJECTION", projection)
    monkeypatch.setattr(capability_registry, "discover_registry", tuple)

    assert inventory.main(["--inventory", str(inventory_root)]) == 1
    assert "just capability-metadata" in capsys.readouterr().err


def _run_main_summary(root: Path, monkeypatch, capsys) -> str:
    monkeypatch.setattr(capability_registry, "discover_registry", tuple)
    monkeypatch.setattr(inventory, "DEFAULT_RUNTIME_PROJECTION", root / "p.json")
    assert (
        inventory.main(
            [
                "--inventory",
                str(root),
                "--write-runtime-projection",
                str(root / "p.json"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert inventory.main(["--inventory", str(root)]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize(
    ("disposition", "expected"),
    [
        (
            {"kind": "approved-exclusion", "reason": "Not needed.", "adr": 42},
            "capability coverage: complete; 1 approved exclusions\n",
        ),
        (
            {"kind": "unknown", "question": "Which?"},
            (
                "capability coverage: incomplete; 0 coverage children, 1 unknowns, "
                "0 proposed exclusions, 0 approved exclusions\n"
            ),
        ),
    ],
    ids=["complete", "incomplete"],
)
def test_summary_reports_approved_exclusion_count(
    tmp_path: Path,
    monkeypatch,
    capsys,
    disposition: dict[str, object],
    expected: str,
) -> None:
    _minimal_inventory(tmp_path)
    _write_adr(tmp_path, "0042-skip-fixture-job.md", "Accepted (2026-12-08).")
    _set_disposition(tmp_path, disposition)

    assert _run_main_summary(tmp_path, monkeypatch, capsys).endswith(expected)


def test_verify_corpora_detects_changed_and_extra_files(tmp_path: Path) -> None:
    data = tmp_path / "data"
    source = tmp_path / "source"
    data.mkdir()
    source.mkdir()
    page = source / "alpha.md"
    page.write_text(
        "---\nsource: https://example.test/alpha\ncaptured: now\n---\n",
        encoding="utf-8",
    )
    digest = inventory.format_sha256(page.read_bytes())
    _write_json(
        data / "corpora.json",
        {
            "format_version": 1,
            "corpora": [{"id": "commands-p10"}],
            "topics": [
                {
                    "id": "commands-p10:alpha",
                    "corpus": "commands-p10",
                    "path": "alpha.md",
                    "sha256": digest,
                }
            ],
            "source_units": inventory.extract_source_units(
                "commands-p10:alpha", page.read_text()
            ),
        },
    )

    assert inventory.verify_corpora(data, {"commands-p10": source}) == []
    page.write_text("changed\n", encoding="utf-8")
    (source / "extra.md").write_text("extra\n", encoding="utf-8")
    errors = inventory.verify_corpora(data, {"commands-p10": source})
    assert any("hash mismatch" in error for error in errors)
    assert any("unexpected source file" in error for error in errors)


def test_extract_source_units_preserves_both_capture_forms() -> None:
    lower = "---\ncaptured: 2026-08-23T00:00:00Z\n---\n## SYNOPSIS\nalpha --name X\n"
    capital = "# Index\n\nCaptured: 2026-08-23T00:00:00Z\n"

    assert inventory.extract_capture_time(lower) == "2026-08-23T00:00:00Z"
    assert inventory.extract_capture_time(capital) == "2026-08-23T00:00:00Z"
    assert inventory.extract_capture_time("# Overview\n") is None
    units = inventory.extract_source_units("commands-p10:alpha", lower)
    assert any(unit["kind"] == "command-synopsis" for unit in units)


def test_source_unit_summaries_do_not_publish_example_payload_values() -> None:
    source = """# Resource

```
{"HostName": "private.example", "IPAddress": "192.0.2.1"}
```
"""

    units = inventory.extract_source_units("rest-p10:resource", source)

    assert units[0]["text"] == "payload-root:HostName"
    assert "private.example" not in json.dumps(units)
    assert "192.0.2.1" not in json.dumps(units)


def test_management_console_row_accounts_for_both_reference_snapshots() -> None:
    catalog = ROOT / "docs" / "capabilities"
    rows = json.loads((catalog / "rows.json").read_text())["rows"]
    row = next(row for row in rows if row["id"] == "rest:management-console")
    units = json.loads((catalog / "corpora.json").read_text())["source_units"]
    console_units = [
        unit
        for unit in units
        if unit["topic"]
        in {"rest-p10:management-console", "rest-p11:management-console"}
    ]

    assert len(console_units) == 6
    assert row["kind"] == "rest-operation"
    assert row["releases"] == ["power10", "power11"]
    assert row["parameters"] == []
    assert row["disposition"] == {"kind": "supported"}
    assert set(row["source_units"]) == {unit["id"] for unit in console_units}
    assert set(row["modes"]) == {
        unit["id"] for unit in console_units if unit["kind"] == "rest-resource"
    }
    assert all(
        unit["accounting"] == {"kind": "row", "id": row["id"]} for unit in console_units
    )


@pytest.mark.parametrize(
    ("operation", "row_ids"),
    [
        ("console.info", ["rest:management-console"]),
        ("console.list_resources", []),
        ("command.run", []),
    ],
)
def test_console_operations_bind_fixed_resources_or_explain_generic_dispatch(
    operation: str, row_ids: list[str]
) -> None:
    catalog = ROOT / "docs" / "capabilities" / "operations.json"
    operations = json.loads(catalog.read_text())["operations"]
    record = next(record for record in operations if record["operation"] == operation)

    assert record["row_ids"] == row_ids
    if row_ids:
        assert record["composite_reason"] is None
    else:
        assert isinstance(record["composite_reason"], str)
        assert record["composite_reason"].strip()


@pytest.mark.parametrize(
    ("operation", "job_names", "ownership"),
    [
        ("lpar.migrate", ["migrate", "migratevalidate"], True),
        ("lpar.migrate_affinity", ["migrate", "migratevalidate"], True),
        ("lpar.migrate_validate", ["migratevalidate"], False),
        ("lpar.migrate_abort", ["migrateabort"], True),
        ("lpar.migrate_recover", ["migraterecover"], True),
        ("lpar.remote_restart", ["remote_restart"], True),
    ],
)
def test_migration_operations_bind_reachable_jobs_and_support_reads(
    operation: str, job_names: list[str], ownership: bool
) -> None:
    catalog = ROOT / "docs" / "capabilities"
    operations = json.loads((catalog / "operations.json").read_text())["operations"]
    record = next(record for record in operations if record["operation"] == operation)
    expected = {
        "rest:managed-system",
        "rest:managed-system/logical-partition",
        "rest:jobs",
        "rest:job-status",
    }
    expected.update(
        "rest:jobs/managedsystem-jobs/logicalpartition_remoterestart-job"
        if job == "remote_restart"
        else f"rest:jobs/logicalpartition-jobs/{job}_logicalpartition-job"
        for job in job_names
    )
    if ownership:
        expected.add("cli:commands/lssyscfg")

    assert set(record["row_ids"]) == expected
    assert len(record["row_ids"]) == len(expected)
    assert record["composite_reason"] is None
    rows = {
        row["id"]: row
        for row in json.loads((catalog / "rows.json").read_text())["rows"]
    }
    units = {
        unit["id"]: unit
        for unit in json.loads((catalog / "corpora.json").read_text())["source_units"]
    }
    for row_id in expected:
        row = rows[row_id]
        assert row["source_units"]
        assert all(
            units[unit_id]["accounting"] == {"kind": "row", "id": row_id}
            for unit_id in row["source_units"]
        )


def test_sparse_maturity_allows_unknown_operations(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert not report.errors
    assert report.maturity_operation_count == 0


def test_maturity_rejects_extra_root_keys(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    maturity = capability_schema.load_json(tmp_path / "maturity.json")
    maturity["unexpected"] = None
    _write_json(tmp_path / "maturity.json", maturity)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert any("maturity.json: expected exactly" in error for error in report.errors)


def test_maturity_rejects_boolean_format_version(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    maturity = capability_schema.load_json(tmp_path / "maturity.json")
    maturity["format_version"] = True
    _write_json(tmp_path / "maturity.json", maturity)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert "maturity.json: format_version must be integer 5" in report.errors


def test_maturity_rejects_unknown_and_duplicate_operation_ids(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    _write_maturity(
        tmp_path, [_operation("unknown.operation"), _operation("unknown.operation")]
    )

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert any("unknown operation" in error for error in report.errors)
    assert any("duplicate operation" in error for error in report.errors)


@pytest.mark.parametrize(
    ("state", "implemented", "missing", "expected"),
    [
        ("absent", [], [_scope()], False),
        ("partial", [_scope()], [_scope("missing")], False),
        ("implemented", [_scope()], [], False),
        ("absent", [_scope()], [_scope("missing")], True),
        ("partial", [_scope()], [], True),
        ("implemented", [_scope()], [_scope("missing")], True),
        ("partial", [_scope()], [_scope()], True),
    ],
)
def test_maturity_enforces_implementation_scope(
    tmp_path: Path,
    registered_inventory: tuple[capability_registry.RegistryTool, ...],
    state: str,
    implemented: list[dict[str, object]],
    missing: list[dict[str, object]],
    expected: bool,
) -> None:
    record = _operation(state=state)
    record["implementation"] = {
        "state": state,
        "implemented_scope": implemented,
        "missing_scope": missing,
    }
    report = _maturity_report(tmp_path, registered_inventory, [record])

    assert (
        any("contradictory implementation scope" in error for error in report.errors)
        is expected
    )
    if not expected:
        assert not report.errors


def test_sriov_catalog_separates_confirmation_from_mode_changes() -> None:
    catalog = capability_schema.load_json(
        ROOT / "docs" / "capabilities" / "maturity.json"
    )
    record = next(
        row for row in catalog["operations"] if row["operation"] == "sriov.set_mode"
    )

    assert record["implementation"]["state"] == "partial"
    assert [
        scope["variant"] for scope in record["implementation"]["implemented_scope"]
    ] == ["current-mode-confirmation"]
    assert [
        scope["variant"] for scope in record["implementation"]["missing_scope"]
    ] == ["adapter-mode-transition"]
    assert set(record) == {"operation", "implementation"}


@pytest.mark.parametrize("value", [[], {}, 1, None])
@pytest.mark.parametrize("field", ["operation", "state"])
def test_maturity_reports_invalid_identity_and_state_types(
    tmp_path: Path,
    registered_inventory: tuple[capability_registry.RegistryTool, ...],
    field: str,
    value: object,
) -> None:
    record = _operation()
    assert not _maturity_report(tmp_path, registered_inventory, [record]).errors

    if field == "state":
        record["implementation"][field] = value
        diagnostic = "invalid implementation state or scope lists"
    else:
        record[field] = value
        diagnostic = "operation must be a non-empty string"

    errors = _maturity_report(tmp_path, registered_inventory, [record]).errors

    assert any(
        error.startswith("maturity operation ") and diagnostic in error
        for error in errors
    )


_NOW = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)


def test_lpar_modify_binds_assignment_delegate_rows():
    catalog = json.loads((ROOT / "docs/capabilities/operations.json").read_text())
    operation = next(
        row for row in catalog["operations"] if row["operation"] == "lpar.modify"
    )
    assert set(operation["row_ids"]) == {
        "cli:commands/chhwres",
        "cli:commands/chsyscfg",
        "cli:commands/lshmc",
        "cli:commands/lshwres",
        "cli:commands/lssyscfg",
        "rest:managed-system/logical-partition",
    }


def test_registered_operation_requires_maturity_record(registered_inventory, tmp_path):
    report = _maturity_report(tmp_path, registered_inventory, [])

    assert "maturity operation system.list: missing maturity record" in report.errors


def test_maturity_record_validation_accepts_sparse_catalog():
    errors: list[str] = []

    capability_schema.validate_maturity(
        [_operation("system.list")], {"system.list", "system.get"}, errors
    )

    assert errors == []


def test_registered_operation_requires_automated_test_links(
    registered_inventory, tmp_path
):
    document = capability_schema.load_json(tmp_path / "operations.json")
    document["operations"][0]["tests"] = []
    errors: list[str] = []

    inventory._validate_operations(
        document["operations"], {}, registered_inventory, tmp_path, errors
    )

    assert errors == ["operation evidence hmc_list_systems: tests must not be empty"]


def test_baseline_scope_distinguishes_fixed_serialization_and_carried_assignment():
    records = capability_schema.load_json(ROOT / "docs/capabilities/maturity.json")[
        "operations"
    ]
    by_operation = {record["operation"]: record for record in records}
    user = by_operation["user.modify"]["implementation"]
    assert user["state"] == "implemented"
    assert user["missing_scope"] == []
    assert "verify-session-timeout-minutes" in {
        row["variant"] for row in user["implemented_scope"]
    }
    provision = by_operation["provision.lpar"]["implementation"]
    assert provision["state"] == "partial"
    assert {row["variant"] for row in provision["missing_scope"]} == {
        "c12-positive-virtual-slot-linkage",
    }
    assert {"dedicated-assignment", "installer-boot"} <= {
        row["variant"] for row in provision["implemented_scope"]
    }


def test_configured_host_inventory_has_no_hmc_reference_claim():
    records = capability_schema.load_json(ROOT / "docs/capabilities/operations.json")[
        "operations"
    ]
    record = next(row for row in records if row["operation"] == "config.list_hosts")
    assert record["row_ids"] == []
    assert record["composite_reason"]
    assert "tests/unit/test_server_hosts.py" in record["tests"]


@pytest.mark.parametrize("operation", ["lpar.create", "vios.create"])
def test_hardware_memory_creation_catalog_contract(operation: str) -> None:
    catalog = ROOT / "docs" / "capabilities"
    record = next(
        row
        for row in capability_schema.load_json(catalog / "operations.json")[
            "operations"
        ]
        if row["operation"] == operation
    )
    registered = next(
        tool
        for tool in capability_registry.discover_registry()
        if tool.operation == operation
    )
    module, name = registered.handler.rsplit(".", 1)
    handler = getattr(importlib.import_module(module), name)
    signature = inspect.signature(handler)
    fields = {
        name: parameter
        for name, parameter in signature.parameters.items()
        if name.startswith("hardware_mem_")
    }
    assert len(fields) == 2
    assert all(parameter.default is None for parameter in fields.values())
    assert record["signature"] == registered.signature == str(signature)
    maturity = next(
        row
        for row in capability_schema.load_json(catalog / "maturity.json")["operations"]
        if row["operation"] == operation
    )
    variants = [
        row
        for row in maturity["implementation"]["implemented_scope"]
        if row["variant"] == "c10-hardware-memory-access-creation"
    ]
    assert len(variants) == 1
    declared = [
        name
        for parameter in variants[0]["parameters"]
        for name in parameter["name"].split(",")
    ]
    assert sorted(declared) == sorted(fields)
    required_tests = {
        "tests/unit/test_lpar_hardware_memory.py",
        "tests/lpar/test_hardware_memory_creation.py",
        "tests/app/test_app_lpar_hardware_memory.py",
    }
    if operation == "lpar.create":
        required_tests.add("tests/test_live_lpar_hardware_memory_arm.py")
    assert all((ROOT / path).is_file() for path in required_tests)
    assert required_tests <= set(record["tests"])


@pytest.mark.parametrize("operation", ["lpar.create", "vios.create"])
def test_c07_creation_memory_catalog_bindings(operation):
    fields = {
        "mem_mode",
        "desired_io_entitled_mem",
        "mem_weight",
        "primary_paging_vios_name",
        "primary_paging_vios_id",
        "secondary_paging_vios_name",
        "secondary_paging_vios_id",
        "mem_expansion",
    }
    catalog = ROOT / "docs/capabilities"
    record = next(
        row
        for row in capability_schema.load_json(catalog / "operations.json")[
            "operations"
        ]
        if row["operation"] == operation
    )
    registered = next(
        tool
        for tool in capability_registry.discover_registry()
        if tool.operation == operation
    )
    assert record["signature"] == registered.signature
    assert "cli:commands/mksyscfg" in record["row_ids"]
    assert "tests/app/test_app_creation_memory.py" in record["tests"]
    maturity = next(
        row
        for row in capability_schema.load_json(catalog / "maturity.json")["operations"]
        if row["operation"] == operation
    )
    variants = [
        row
        for row in maturity["implementation"]["implemented_scope"]
        if row["variant"] == "c07-creation-memory"
    ]
    assert len(variants) == 1
    parameters = variants[0]["parameters"]
    assert {item["name"] for item in parameters} == {
        f"creation_memory.{field}" for field in fields
    }
    for item in parameters:
        field = item["name"].split(".")[1]
        for generation in ("p10", "p11"):
            assert (
                f"{generation}:mksyscfg:partition-create:{field}" in item["constraint"]
            )
    assert set(maturity) == {"operation", "implementation"}


@pytest.mark.parametrize("operation", ["lpar.create", "vios.create"])
def test_affinity_group_creation_catalog_contract(operation: str) -> None:
    catalog = ROOT / "docs" / "capabilities"
    record = next(
        row
        for row in capability_schema.load_json(catalog / "operations.json")[
            "operations"
        ]
        if row["operation"] == operation
    )
    maturity = next(
        row
        for row in capability_schema.load_json(catalog / "maturity.json")["operations"]
        if row["operation"] == operation
    )
    scope = [
        row
        for row in maturity["implementation"]["implemented_scope"]
        if row["variant"] == "c08-affinity-group-creation"
    ]
    assert len(scope) == 1
    assert [parameter["name"] for parameter in scope[0]["parameters"]] == [
        "affinity_group_id"
    ]
    required = {
        "tests/unit/test_lpar_affinity_group.py",
        "tests/lpar/test_affinity_group_creation.py",
        "tests/app/test_app_lpar_affinity_group.py",
    }
    if operation == "lpar.create":
        required.add("tests/test_live_lpar_affinity_group_arm.py")
    assert required <= set(record["tests"])
    assert all((ROOT / path).is_file() for path in required)
    registry = capability_registry.discover_registry()
    assert record["signature"] == next(
        tool.signature for tool in registry if tool.operation == operation
    )
    # Implemented input scope alone never supplies a hardware verification snapshot.
    projection = json.loads(
        capability_verification.render_runtime_projection([maturity], registry, [])
    )["operations"]
    assert projection[0]["implementation"] == maturity["implementation"]["state"]
    assert projection[0]["verification"] == "never-on-hardware"
    assert projection[0]["last"] == []


def test_implementation_catalog_retires_embedded_evidence_and_confirmations():
    record = _operation()
    record["evidence"] = []
    errors = []
    capability_schema.validate_maturity([record], {"system.list"}, errors)
    assert errors, "the implementation catalog still accepts obsolete evidence"


def test_history_projection_keeps_legacy_class_and_never_promotes_a_tag():
    import hardware_history

    history = hardware_history.validate_history(
        hardware_history.load_json(ROOT / "docs/capabilities/hardware-history.json"),
        hardware_history.context_at(ROOT),
    )
    legacy = [row for row in history if row["provenance"]["kind"] == "legacy-catalog"]
    records = [{"operation": "system.list", "implementation": {"state": "implemented"}}]
    tools = [
        tool
        for tool in capability_registry.discover_registry()
        if tool.operation == "system.list"
    ]
    value = json.loads(
        capability_verification.render_runtime_projection(records, tools, legacy)
    )
    row = value["operations"][0]
    assert value["format_version"] == 2
    assert row["verification"] == "hardware-verified"
    assert row["last"][0]["provenance"]["kind"] == "legacy-catalog"
    assert row["release"] is None


def test_validation_reports_non_string_source_unit_refs(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    rows = json.loads((tmp_path / "rows.json").read_text())
    rows["rows"][0]["source_units"].insert(0, ["commands-p10:alpha:L10"])
    _write_json(tmp_path / "rows.json", rows)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert "row cli:alpha: source unit refs must be strings" in report.errors


def test_validation_reports_non_string_accounting_row_id(tmp_path: Path) -> None:
    _minimal_inventory(tmp_path)
    corpora = json.loads((tmp_path / "corpora.json").read_text())
    corpora["source_units"][0]["accounting"]["id"] = ["cli:alpha"]
    _write_json(tmp_path / "corpora.json", corpora)

    report = inventory.validate_inventory(tmp_path, (), repo_root=tmp_path)

    assert (
        "source unit commands-p10:alpha:L10: accounting row id must be a string"
        in report.errors
    )
