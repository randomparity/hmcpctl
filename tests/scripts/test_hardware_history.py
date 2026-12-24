"""Behavioral contracts for standalone offline hardware history."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "scripts/hardware_history.py"


def test_command_accepts_empty_history(tmp_path: Path) -> None:
    inventory = tmp_path / "docs/capabilities"
    inventory.mkdir(parents=True)
    (inventory / "operations.json").write_text(
        json.dumps({"format_version": 1, "operations": []}), encoding="utf-8"
    )
    (inventory / "hardware-history.json").write_text(
        json.dumps({"format_version": 1, "observations": []}), encoding="utf-8"
    )
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "hardware history: 0 validated observations\n"


def forget_script_modules(loaded: set[str]) -> None:
    """Drop modules imported from scripts/ since ``loaded`` was taken."""
    scripts = f"{SCRIPT.parent}{os.sep}"
    for name in sorted(set(sys.modules) - loaded, reverse=True):
        if str(getattr(sys.modules[name], "__file__", "")).startswith(scripts):
            del sys.modules[name]
            parent, _, child = name.rpartition(".")
            if parent in sys.modules:
                vars(sys.modules[parent]).pop(child, None)


@pytest.fixture
def history(monkeypatch):
    import importlib.util

    loaded = set(sys.modules)
    # validate_provenance imports its sibling hardware_matrix by name.
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("hardware_history", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    yield module
    forget_script_modules(loaded)


@pytest.fixture
def context(history):
    return history.context_at(ROOT)


def manual_record(history):
    reference = (
        "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015489662"
    )
    return {
        "id": history.record_identity(reference, "pmem-create-volume"),
        "operation": "pmem.create_volume",
        "observed_at": "2026-11-19",
        "tested_commit": "d360978386a91940ae223f467d98219bf8ee9525",
        "scenario": "manual-vpmem-lifecycle",
        "provenance": {
            "kind": "legacy-manual",
            "reference": reference,
            "source_sha256": "f0174ad74c1cb2e87f42ebffa032bd589095c328b6099965c778fe5efc87beb5",
            "event": "pmem-create-volume",
            "limitations": ["date-only", "manual-observation", "matrix-unavailable"],
            "recovery_reference": None,
        },
    }


def test_repeat_import_preserves_bytes(history, context):
    record = manual_record(history)
    history.validate_record(record, context)
    assert history.merge_observations([record], [copy.deepcopy(record)], []) == [record]


def test_source_conflict(history, context):
    record = manual_record(history)
    changed = copy.deepcopy(record)
    changed["observed_at"] = "2026-11-18"
    with pytest.raises(history.HistoryError, match="conflict"):
        history.merge_observations([record], [changed], [])
    failed = {
        "id": record["id"],
        "operation": record["operation"],
        "provenance": record["provenance"],
        "reason": "failed",
    }
    with pytest.raises(history.HistoryError, match="source outcome"):
        history.make_gap(record, "failed", context)
    with pytest.raises(history.HistoryError, match="conflict"):
        history.project_source_rows(
            [
                {"result": "passed", "observation": record},
                {"result": "failed", "observation": record},
            ],
            context,
        )
    with pytest.raises(history.HistoryError, match="conflict"):
        history.merge_observations([record], [], [failed])


def test_insufficient_row_becomes_gap(history, context):
    record = manual_record(history)
    insufficient = copy.deepcopy(record)
    insufficient.pop("tested_commit")
    insufficient["provenance"]["event"] = "pmem-get-volume"
    insufficient["operation"] = "pmem.get_volume"
    insufficient.pop("id")
    baseline = {
        "operation": None,
        "provenance": {
            "kind": "generated-matrix",
            "reference": "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015477110",
            "source_sha256": "995dc551832928b85cc826d0cab5ded9c7c2a65509fe2610731eff16a6b9448b",
            "event": "row-3",
            "limitations": [],
            "recovery_reference": None,
        },
    }
    positives, gaps = history.project_source_rows(
        [
            {"result": "passed", "observation": record},
            {"result": "insufficient", "observation": insufficient},
            {"result": "not-operation", "observation": baseline},
        ],
        context,
    )
    assert positives == [record]
    gap = next(row for row in gaps if row["reason"] == "insufficient")
    assert gap["operation"] == "pmem.get_volume"
    assert "tested_commit" not in gap and "observed_at" not in gap
    assert (
        next(row for row in gaps if row["reason"] == "not-operation")["operation"]
        is None
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation", []),
        ("operation", "private-canary"),
        ("tested_commit", "a" * 39),
        ("tested_commit", "private-canary"),
        ("observed_at", "2026-02-30"),
        ("observed_at", "2026-11-19T24:00:00Z"),
        ("observed_at", "2026-11-19T00:00:00+00:00"),
        ("observed_at", None),
        ("scenario", "private-canary"),
        ("id", "a" * 64),
        ("note", "private-canary"),
    ],
)
def test_reject_malformed_without_disclosure(history, context, field, value):
    record = manual_record(history)
    record[field] = value
    with pytest.raises(history.HistoryError) as raised:
        history.validate_record(record, context)
    assert "private-canary" not in str(raised.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("reference", "https://secret.example.test/?token=private-canary"),
        (
            "reference",
            "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015489662?x=y",
        ),
        ("kind", "generated-matrix"),
        ("kind", []),
        ("source_sha256", "a" * 64),
        ("event", "private-canary"),
        ("event", []),
        ("limitations", []),
        ("limitations", ["manual-observation", "manual-observation"]),
        ("limitations", ["private-canary"]),
        ("recovery_reference", "private-canary"),
        ("data", "private-canary"),
    ],
)
def test_provenance_is_source_bound(history, context, field, value):
    record = manual_record(history)
    record["provenance"][field] = value
    with pytest.raises(history.HistoryError) as raised:
        history.validate_record(record, context)
    assert "private-canary" not in str(raised.value)


@pytest.mark.parametrize(
    "document",
    [
        None,
        [],
        {},
        {"format_version": True, "observations": []},
        {"format_version": 1, "observations": {}},
        {"format_version": 1, "observations": [], "data": "private-canary"},
    ],
)
def test_history_root_is_closed(history, context, document):
    with pytest.raises(history.HistoryError):
        history.validate_history(document, context)


def test_duplicate_records_and_json_keys_rejected(history, context):
    record = manual_record(history)
    with pytest.raises(history.HistoryError, match="repeated"):
        history.validate_history(
            {"format_version": 1, "observations": [record, record]}, context
        )
    with pytest.raises(history.HistoryError) as raised:
        history.parse_json('{"private-canary":1,"private-canary":2}')
    assert "private-canary" not in str(raised.value)
    for value in ("{", "[]"):
        with pytest.raises(history.HistoryError):
            history.parse_json(value)


def test_gap_source_coordinates_are_closed(history, context):
    gap = history.make_gap(manual_record(history), "insufficient", context)
    history.validate_gaps({"format_version": 1, "gaps": [gap]}, context)
    gap["provenance"]["event"] = "private-canary"
    with pytest.raises(history.HistoryError) as raised:
        history.validate_gap(gap, context)
    assert "private-canary" not in str(raised.value)


def test_views_use_available_precision(history):
    def row(identity, timestamp):
        return {"id": identity, "operation": "system.list", "observed_at": timestamp}

    early = row("early", "2026-11-19T01:00:00Z")
    late = row("late", "2026-11-19T23:00:00Z")
    unknown = row("unknown", "2026-11-19")
    equal = row("equal", "2026-11-19T01:00:00.000000Z")
    result = history.observation_views([late, early])["system.list"]
    assert result == {"first": [early], "last": [late]}
    result = history.observation_views([late, unknown, early, equal])["system.list"]
    assert {row["id"] for row in result["first"]} == {"early", "equal", "unknown"}
    assert {row["id"] for row in result["last"]} == {"late", "unknown"}
    tomorrow = row("tomorrow", "2026-11-20")
    result = history.observation_views([late, unknown, early, tomorrow])["system.list"]
    assert {row["id"] for row in result["last"]} == {"tomorrow"}
    assert history.observation_views([]) == {}


def test_st4_requires_run_specific_recovery(history, context):
    provenance = {
        "kind": "generated-matrix",
        "reference": "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015638943",
        "source_sha256": "76b352235189df8a69b157f8b4655d7d9f048da207f3cd89a796d259a377b3f7",
        "event": "row-7",
        "limitations": ["st4-manual-recovery-run-specific"],
        "recovery_reference": "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7016327030",
    }
    record = {
        "id": history.record_identity(provenance["reference"], "row-7"),
        "operation": "processor_pool.list",
        "observed_at": "2026-11-19T16:42:02.078966Z",
        "tested_commit": "d360978386a91940ae223f467d98219bf8ee9525",
        "scenario": "st4-read-only-selection",
        "provenance": provenance,
    }
    history.validate_record(record, context)
    record["provenance"]["limitations"] = []
    with pytest.raises(history.HistoryError, match="recovery"):
        history.validate_record(record, context)


def test_unasserted_event_cannot_be_positive(history, context):
    provenance = {
        "kind": "generated-matrix",
        "reference": "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7015477110",
        "source_sha256": "995dc551832928b85cc826d0cab5ded9c7c2a65509fe2610731eff16a6b9448b",
        "event": "row-2",
        "limitations": [],
        "recovery_reference": None,
    }
    record = {
        "id": history.record_identity(provenance["reference"], "row-2"),
        "operation": "lpar.delete",
        "observed_at": "2026-11-19T16:34:19.973043Z",
        "tested_commit": "d360978386a91940ae223f467d98219bf8ee9525",
        "scenario": "st74-vscsi-client",
        "provenance": provenance,
    }
    with pytest.raises(history.HistoryError, match="asserted"):
        history.validate_record(record, context)


def test_failed_catalog_evidence_cannot_be_positive(history, context):
    failed = next(
        row["observation"]
        for row in history.catalog_rows(context)
        if row["result"] == "failed"
    )
    evidence = context.catalog_observations[failed["provenance"]["event"]]
    failed.update(
        {key: evidence[key] for key in ("observed_at", "tested_commit", "scenario")}
    )
    with pytest.raises(history.HistoryError, match="success"):
        history.validate_record(failed, context)


def write_fixture_root(tmp_path, *, record=None):
    inventory = tmp_path / "docs/capabilities"
    inventory.mkdir(parents=True)
    (inventory / "operations.json").write_bytes(
        (ROOT / "docs/capabilities/operations.json").read_bytes()
    )
    for name, key, rows in (
        ("hardware-history.json", "observations", [] if record is None else [record]),
        ("hardware-history-gaps.json", "gaps", []),
        (
            "hardware-history-sources.json",
            "records",
            json.loads(
                (ROOT / "docs/capabilities/hardware-history-sources.json").read_text()
            )["records"],
        ),
    ):
        (inventory / name).write_text(
            json.dumps({"format_version": 1, key: rows}), encoding="utf-8"
        )
    return inventory


def test_repeat_import_preserves_artifact_bytes(history, tmp_path):
    inventory = write_fixture_root(tmp_path)
    # The object reader is the external boundary, not the import or merge logic.
    raw = subprocess.run(
        ["git", "show", f"{history.CATALOG_COMMIT}:{history.CATALOG_PATH}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            history.subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(stdout=raw),
        )
        assert history.main(["--root", str(tmp_path), "--backfill"]) == 0
        before = {path.name: path.read_bytes() for path in inventory.iterdir()}
        assert history.main(["--root", str(tmp_path), "--backfill"]) == 0
        assert {path.name: path.read_bytes() for path in inventory.iterdir()} == before


def test_malformed_existing_gaps_prevents_write(history, tmp_path, capsys):
    inventory = write_fixture_root(tmp_path)
    path = inventory / "hardware-history.json"
    before = path.read_bytes()
    (inventory / "hardware-history-gaps.json").write_text(
        "private-canary", encoding="utf-8"
    )
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    assert path.read_bytes() == before
    assert "private-canary" not in capsys.readouterr().err


def test_failed_replace_preserves_file(history, tmp_path, monkeypatch):
    path = tmp_path / "history.json"
    path.write_text("original", encoding="utf-8")

    def fail(*args):
        raise OSError("private-canary")

    monkeypatch.setattr(history.os, "replace", fail)
    with pytest.raises(history.HistoryError) as raised:
        history.atomic_write(path, {"format_version": 1, "observations": []})
    assert "private-canary" not in str(raised.value)
    assert path.read_text() == "original"
    assert list(tmp_path.iterdir()) == [path]


def test_replay_repairs_stale_derived_gaps(history, tmp_path, monkeypatch, capsys):
    inventory = write_fixture_root(tmp_path)
    raw = subprocess.run(
        ["git", "show", f"{history.CATALOG_COMMIT}:{history.CATALOG_PATH}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    monkeypatch.setattr(
        history.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=raw)
    )
    replace = history.os.replace
    calls = []

    def second_replace_fails(source, destination):
        calls.append(destination)
        if len(calls) == 2:
            raise OSError("private-canary")
        replace(source, destination)

    monkeypatch.setattr(history.os, "replace", second_replace_fails)
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    retained = (inventory / "hardware-history.json").read_bytes()
    assert json.loads(retained)["observations"]
    assert (
        json.loads((inventory / "hardware-history-gaps.json").read_bytes())["gaps"]
        == []
    )
    assert "private-canary" not in capsys.readouterr().err
    monkeypatch.setattr(history.os, "replace", replace)
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 0
    assert (inventory / "hardware-history.json").read_bytes() == retained
    assert json.loads((inventory / "hardware-history-gaps.json").read_bytes())["gaps"]
    assert not list(inventory.glob(".hardware-history-*"))


def test_reclassification_conflicts_with_history(history, context):
    record = manual_record(history)
    gap = history.make_gap(record, "insufficient", context)
    with pytest.raises(history.HistoryError, match="conflict"):
        history.merge_observations([record], [], [gap])
    source = {
        "operation": None,
        "provenance": dict(record["provenance"], event="source"),
    }
    compatible = history.make_gap(source, "matrix-unavailable", context)
    assert history.merge_observations([record], [], [compatible]) == [record]


@pytest.mark.parametrize("field", ["scenario", "event"])
def test_private_identifiers_blocked_before_views(history, tmp_path, field):
    record = manual_record(history)
    if field == "scenario":
        record[field] = "private-canary"
    else:
        record["provenance"][field] = "private-canary"
        record["id"] = history.record_identity(
            record["provenance"]["reference"], "private-canary"
        )
    inventory = write_fixture_root(tmp_path, record=record)
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(tmp_path), "--views"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "private-canary" not in result.stdout + result.stderr
    assert result.stdout == ""
    assert "private-canary" in (inventory / "hardware-history.json").read_text()


def test_snapshot_cannot_disclose_extra_fields(history, context):
    record = manual_record(history)
    record["provenance"]["data"] = "private-canary"
    with pytest.raises(history.HistoryError) as raised:
        history.project_source_rows(
            [{"result": "passed", "observation": record}], context
        )
    assert "private-canary" not in str(raised.value)


def test_backfill_matches_public_sources(history, context):
    positives, gaps = history.backfill(ROOT)
    observed = history.validate_history(
        history.load_json(ROOT / "docs/capabilities/hardware-history.json"), context
    )
    assert history.merge_observations(observed, positives, gaps) == observed
    assert (
        history.validate_gaps(
            history.load_json(ROOT / "docs/capabilities/hardware-history-gaps.json"),
            context,
        )
        == gaps
    )
    prefix = "https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-"
    by_source = {}
    for record in positives:
        by_source.setdefault(record["provenance"]["reference"], []).append(record)
    # These expectations are taken from the two public manual procedure records.
    pmem = by_source[prefix + "7015489662"]
    assert {(row["provenance"]["event"], row["operation"]) for row in pmem} == {
        ("pmem-create-volume", "pmem.create_volume"),
        ("pmem-rename-volume", "pmem.rename_volume"),
        ("pmem-delete-volume", "pmem.delete_volume"),
        ("pmem-get-volume", "pmem.get_volume"),
        ("pmem-list-volumes", "pmem.list_volumes"),
    }
    adapters = by_source[prefix + "7015593356"]
    assert {(row["provenance"]["event"], row["operation"]) for row in adapters} == {
        ("add-vscsi", "adapter.add_vscsi"),
        ("add-vfc", "adapter.add_vfc"),
        ("get-vscsi", "adapter.get"),
        ("get-vfc", "adapter.get"),
        ("delete-vscsi", "adapter.delete"),
        ("delete-vfc", "adapter.delete"),
    }
    for record in pmem + adapters:
        assert record["observed_at"] == "2026-11-19"
        assert record["tested_commit"] == "d360978386a91940ae223f467d98219bf8ee9525"
        assert record["provenance"]["kind"] == "legacy-manual"
        assert set(record["provenance"]["limitations"]) == {
            "matrix-unavailable",
            "date-only",
            "manual-observation",
        }
    # ST74's aggregate create is asserted; its delete and descriptive labels are observed.
    st74 = by_source[prefix + "7015477110"]
    assert [
        (row["operation"], row["provenance"]["event"], row["observed_at"])
        for row in st74
    ] == [("lpar.create", "row-4", "2026-11-19T16:34:24.343882Z")]
    st4 = by_source[prefix + "7015638943"]
    assert {row["operation"] for row in st4} == {
        "lpar.get_description",
        "lpar.get_msp",
        "system.get_proc_compat_modes",
        "lpar.get_proc_compat",
        "memory_pool.list",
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
    }
    assert len(st4) == 15
    for record in st4:
        assert record["tested_commit"] == "d360978386a91940ae223f467d98219bf8ee9525"
        assert record["provenance"]["limitations"] == [
            "st4-manual-recovery-run-specific"
        ]
        assert record["provenance"]["recovery_reference"] == prefix + "7016327030"
        assert record["provenance"]["kind"] == "generated-matrix"
    negatives = {
        (gap["provenance"]["reference"], gap["provenance"]["event"]): gap
        for gap in gaps
    }
    assert negatives[prefix + "7015638943", "row-6"]["reason"] == "unasserted"
    assert negatives[prefix + "7015477110", "row-2"]["reason"] == "unasserted"
    for event in ("row-1", "row-3"):
        assert negatives[prefix + "7015477110", event]["operation"] is None
        assert negatives[prefix + "7015477110", event]["reason"] == "not-operation"
    assert {gap["operation"] for gap in gaps if gap["reason"] == "failed"} == {
        "lpar_profile.restore",
        "lpar.set_msp",
        "user.modify",
        "provision.lpar",
    }


def test_missing_artifact_and_git_failures_are_safe(
    history, tmp_path, monkeypatch, capsys
):
    assert history.main(["--root", str(tmp_path)]) == 1
    assert "cannot read artifact" in capsys.readouterr().err
    write_fixture_root(tmp_path)

    def fail(*args, **kwargs):
        raise subprocess.TimeoutExpired("private-canary", 30)

    monkeypatch.setattr(history.subprocess, "run", fail)
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    error = capsys.readouterr().err
    assert "pinned catalog" in error and "private-canary" not in error


def test_invalid_utf8_is_safe(history, tmp_path):
    path = tmp_path / "input.json"
    path.write_bytes(b"\xffprivate-canary")
    with pytest.raises(history.HistoryError) as raised:
        history.load_json(path)
    assert "private-canary" not in str(raised.value)


def test_cleanup_error_is_safe_and_fixture_cleans_own_temp(
    history, tmp_path, monkeypatch
):
    path = tmp_path / "history.json"
    path.write_text("original", encoding="utf-8")

    def fail(*args):
        raise OSError("private-canary")

    with monkeypatch.context() as patch:
        patch.setattr(history.os, "replace", fail)
        patch.setattr(history.os, "unlink", fail)
        with pytest.raises(history.HistoryError) as raised:
            history.atomic_write(path, {"format_version": 1, "observations": []})
        assert "private-canary" not in str(raised.value)
        assert "clean own temporary" in str(raised.value)
    assert path.read_text() == "original"
    # Only this invocation's failed temporary file remains; tmp_path owns cleanup.
    assert len(list(tmp_path.glob(".hardware-history-*"))) == 1


def test_temporary_creation_error_preserves_existing_file(
    history, tmp_path, monkeypatch
):
    path = tmp_path / "history.json"
    path.write_text("original", encoding="utf-8")

    def fail(*args, **kwargs):
        raise PermissionError("private-canary")

    monkeypatch.setattr(history.tempfile, "NamedTemporaryFile", fail)
    with pytest.raises(history.HistoryError) as raised:
        history.atomic_write(path, {"format_version": 1, "observations": []})
    assert "private-canary" not in str(raised.value)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_text() == "original"


def test_malformed_snapshot_cannot_write_or_disclose(history, tmp_path, capsys):
    inventory = write_fixture_root(tmp_path)
    original = (inventory / "hardware-history.json").read_bytes()
    (inventory / "hardware-history-sources.json").write_text(
        json.dumps({"format_version": 1, "records": [], "data": "private-canary"}),
        encoding="utf-8",
    )
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    assert "private-canary" not in capsys.readouterr().err
    assert (inventory / "hardware-history.json").read_bytes() == original


@pytest.fixture
def missing_promised_catalog(tmp_path, monkeypatch, history):
    with tempfile.TemporaryDirectory(dir=tmp_path) as temporary:
        base = Path(temporary)
        repository = base / "repository"
        repository.mkdir()
        helpers = base / "helpers"
        helpers.mkdir()
        marker = base / "transport-marker"
        local_variables = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            check=True,
            text=True,
            capture_output=True,
        ).stdout.splitlines()
        for variable in local_variables:
            monkeypatch.delenv(variable, raising=False)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "history-probe")
        monkeypatch.setenv("GIT_NO_LAZY_FETCH", "0")
        monkeypatch.setenv("HISTORY_TRANSPORT_MARKER", str(marker))
        monkeypatch.setenv("PATH", str(helpers) + os.pathsep + os.environ["PATH"])
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", "HistoryFixture")
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "history@example.test")

        def git(*arguments):
            return subprocess.run(
                ["git", "-C", str(repository), *arguments],
                check=True,
                text=True,
                capture_output=True,
                timeout=30,
            ).stdout.strip()

        git("init", "-q")
        inventory = write_fixture_root(repository)
        (inventory / "maturity.json").write_text(
            json.dumps({"format_version": 4, "operations": []}), encoding="utf-8"
        )
        git("add", ".")
        git("-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        commit = git("rev-parse", "HEAD")
        blob = git("rev-parse", "HEAD:docs/capabilities/maturity.json")
        for name, value in (
            ("core.repositoryformatversion", "1"),
            ("extensions.partialClone", "origin"),
            ("remote.origin.url", "history-probe::fixture"),
            ("remote.origin.promisor", "true"),
            ("remote.origin.partialclonefilter", "blob:none"),
            ("protocol.history-probe.allow", "always"),
        ):
            git("config", name, value)
        helper = helpers / "git-remote-history-probe"
        helper.write_text(
            "#!/usr/bin/env python3\nimport os\nfrom pathlib import Path\n"
            'Path(os.environ["HISTORY_TRANSPORT_MARKER"]).write_text("attempted")\n'
            "raise SystemExit(1)\n",
            encoding="utf-8",
        )
        helper.chmod(0o700)
        loose = repository / ".git/objects" / blob[:2] / blob[2:]
        held = base / "held-blob"
        loose.rename(held)
        monkeypatch.setattr(history, "CATALOG_COMMIT", commit)
        try:
            yield repository, inventory, marker, commit
        finally:
            held.rename(loose)


def test_missing_promised_blob_never_contacts_transport(
    history, missing_promised_catalog, capsys
):
    repository, inventory, marker, commit = missing_promised_catalog
    before = {
        path.name: path.read_bytes()
        for path in inventory.glob("hardware-history*.json")
    }
    control = subprocess.run(
        ["git", "show", f"{commit}:docs/capabilities/maturity.json"],
        cwd=repository,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert control.returncode != 0 and marker.is_file()
    marker.rename(marker.with_name("control-marker"))
    assert history.main(["--root", str(repository), "--backfill"]) == 1
    assert "pinned catalog" in capsys.readouterr().err
    assert not marker.exists()
    assert {
        path.name: path.read_bytes()
        for path in inventory.glob("hardware-history*.json")
    } == before


def test_catalog_backfill_is_complete(history):
    raw = subprocess.run(
        ["git", "show", f"{history.CATALOG_COMMIT}:{history.CATALOG_PATH}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        env=dict(os.environ, GIT_ALLOW_PROTOCOL=""),
        timeout=30,
    ).stdout
    source = json.loads(raw)
    expected = {
        (operation["operation"], evidence["id"])
        for operation in source["operations"]
        for evidence in operation["evidence"]
        if evidence["channel"] == "live"
        and evidence["result"] == "passed"
        and evidence["assertions"]
        and evidence["cleanup"] in {"passed", "not-required"}
    }
    positives, _ = history.backfill(ROOT)
    actual = {
        (record["operation"], record["provenance"]["event"])
        for record in positives
        if record["provenance"]["kind"] == "legacy-catalog"
    }
    assert actual == expected


@pytest.mark.parametrize("field", ["scenario", "tested_commit", "observed_at"])
def test_negative_source_optional_attribution_is_public(history, context, field):
    snapshot = history.load_json(
        ROOT / "docs/capabilities/hardware-history-sources.json"
    )
    row = copy.deepcopy(
        next(row for row in snapshot["records"] if row["result"] == "not-operation")
    )
    row["observation"][field] = "private-canary"
    with pytest.raises(history.HistoryError) as raised:
        history.project_source_rows([row], context)
    assert "private-canary" not in str(raised.value)


def test_derived_gap_collision_prevents_all_writes(history, tmp_path, monkeypatch):
    inventory = write_fixture_root(tmp_path)
    snapshot = history.load_json(
        ROOT / "docs/capabilities/hardware-history-sources.json"
    )
    provenance = copy.deepcopy(manual_record(history)["provenance"])
    provenance["event"] = "source"
    snapshot["records"].append(
        {
            "result": "insufficient",
            "observation": {"operation": None, "provenance": provenance},
        }
    )
    (inventory / "hardware-history-sources.json").write_text(json.dumps(snapshot))
    retained = {
        name: (inventory / name).read_bytes()
        for name in ("hardware-history.json", "hardware-history-gaps.json")
    }
    raw = subprocess.run(
        ["git", "show", f"{history.CATALOG_COMMIT}:{history.CATALOG_PATH}"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    monkeypatch.setattr(
        history.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=raw)
    )
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    assert {name: (inventory / name).read_bytes() for name in retained} == retained
    assert history.main(["--root", str(tmp_path)]) == 0


@pytest.mark.parametrize("arguments", [[], ["--views"]])
def test_read_commands_reject_changed_matrix_time(history, tmp_path, capsys, arguments):
    snapshot = history.load_json(
        ROOT / "docs/capabilities/hardware-history-sources.json"
    )
    record = copy.deepcopy(
        next(
            row["observation"]
            for row in snapshot["records"]
            if row["result"] == "passed"
            and row["observation"]["provenance"]["kind"] == "generated-matrix"
        )
    )
    record["observed_at"] = "2026-11-19T00:00:00Z"
    inventory = write_fixture_root(tmp_path, record=record)
    (inventory / "hardware-history-sources.json").write_text(json.dumps(snapshot))
    retained = (inventory / "hardware-history.json").read_bytes()
    assert history.main(["--root", str(tmp_path), *arguments]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "timestamp" in output.err
    assert (inventory / "hardware-history.json").read_bytes() == retained


@pytest.mark.parametrize(
    "damage", ["duplicate", "missing", "shape", "identity", "timestamp", "provenance"]
)
def test_read_commands_reject_bad_matrix_mapping(history, tmp_path, capsys, damage):
    snapshot = history.load_json(
        ROOT / "docs/capabilities/hardware-history-sources.json"
    )
    row = next(
        row
        for row in snapshot["records"]
        if row["result"] == "passed"
        and row["observation"]["provenance"]["kind"] == "generated-matrix"
    )
    inventory = write_fixture_root(tmp_path, record=copy.deepcopy(row["observation"]))
    if damage == "duplicate":
        snapshot["records"].append(copy.deepcopy(row))
    elif damage == "missing":
        snapshot["records"].remove(row)
    elif damage == "shape":
        row["observation"].pop("scenario")
    elif damage == "provenance":
        row["observation"]["provenance"]["data"] = "private-canary"
    else:
        field = "id" if damage == "identity" else "observed_at"
        row["observation"][field] = "private-canary"
    (inventory / "hardware-history-sources.json").write_text(json.dumps(snapshot))
    assert history.main(["--root", str(tmp_path)]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "private-canary" not in output.err


@pytest.mark.parametrize(
    "kind", ["generated-matrix", "legacy-manual", "legacy-catalog"]
)
@pytest.mark.parametrize("source_wide", [False, True])
def test_missing_matrix_gaps_require_source_limitations(
    history, context, kind, source_wide
):
    records = history.load_json(ROOT / "docs/capabilities/hardware-history.json")[
        "observations"
    ]
    observation = copy.deepcopy(
        next(row for row in records if row["provenance"]["kind"] == kind)
    )
    provenance = observation["provenance"]
    if source_wide:
        provenance["event"] = "source"
    gap = {
        "id": history.record_identity(provenance["reference"], provenance["event"]),
        "operation": None if source_wide else observation["operation"],
        "provenance": provenance,
        "reason": "matrix-unavailable",
    }
    if source_wide and kind != "generated-matrix":
        assert history.validate_gap(gap, context) == gap
    else:
        with pytest.raises(history.HistoryError, match="missing.matrix"):
            history.validate_gap(gap, context)


@pytest.mark.parametrize(
    "source,reason",
    [
        ("not-operation", "unasserted"),
        ("not-operation", "failed"),
        ("unasserted", "not-operation"),
        ("unasserted", "failed"),
        ("unasserted", "insufficient"),
        ("manual-passed", "failed"),
        ("manual-passed", "unasserted"),
        ("manual-passed", "not-operation"),
        ("catalog-failed", "unasserted"),
        ("catalog-failed", "insufficient"),
        ("catalog-failed", "not-operation"),
        ("catalog-passed", "failed"),
        ("catalog-passed", "unasserted"),
        ("catalog-passed", "not-operation"),
    ],
)
@pytest.mark.parametrize("hide_operation", [False, True])
def test_negative_reason_matches_reviewed_source(
    history, context, source, reason, hide_operation
):
    if source.startswith("catalog-"):
        result = source.removeprefix("catalog-")
        row = next(
            row for row in history.catalog_rows(context) if row["result"] == result
        )
    else:
        snapshot = history.load_json(
            ROOT / "docs/capabilities/hardware-history-sources.json"
        )
        result = "passed" if source == "manual-passed" else source
        row = next(
            row
            for row in snapshot["records"]
            if row["result"] == result
            and (
                source != "manual-passed"
                or row["observation"]["provenance"]["kind"] == "legacy-manual"
            )
        )
    observation = copy.deepcopy(row["observation"])
    if hide_operation:
        observation["operation"] = None
    with pytest.raises(history.HistoryError, match="source outcome"):
        history.project_source_rows(
            [{"result": reason, "observation": observation}], context
        )
    provenance = observation["provenance"]
    gap = {
        "id": history.record_identity(provenance["reference"], provenance["event"]),
        "operation": observation.get("operation"),
        "provenance": provenance,
        "reason": reason,
    }
    with pytest.raises(history.HistoryError, match="source outcome"):
        history.validate_gap(gap, context)


@pytest.mark.parametrize("hide_operation", [False, True])
def test_partial_positive_attribution_remains_insufficient(
    history, context, hide_operation
):
    record = manual_record(history)
    record.pop("tested_commit")
    if hide_operation:
        record["operation"] = None
    positives, gaps = history.project_source_rows(
        [{"result": "insufficient", "observation": record}], context
    )
    assert positives == []
    assert gaps[0]["reason"] == "insufficient"
    assert gaps[0]["operation"] == record["operation"]


@pytest.mark.parametrize("arguments", [[], ["--views"], ["--backfill"]])
@pytest.mark.parametrize("hide_operation", [False, True])
def test_false_non_operation_gap_fails_before_cli_writes(
    history, tmp_path, capsys, arguments, hide_operation
):
    snapshot = history.load_json(
        ROOT / "docs/capabilities/hardware-history-sources.json"
    )
    observation = next(
        row["observation"]
        for row in snapshot["records"]
        if row["result"] == "unasserted"
    )
    provenance = observation["provenance"]
    gap = {
        "id": history.record_identity(provenance["reference"], provenance["event"]),
        "operation": None if hide_operation else observation["operation"],
        "provenance": provenance,
        "reason": "not-operation",
    }
    inventory = write_fixture_root(tmp_path)
    (inventory / "hardware-history-gaps.json").write_text(
        json.dumps({"format_version": 1, "gaps": [gap]})
    )
    before = {path.name: path.read_bytes() for path in inventory.iterdir()}
    assert history.main(["--root", str(tmp_path), *arguments]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "source outcome" in output.err
    assert {path.name: path.read_bytes() for path in inventory.iterdir()} == before


@pytest.mark.parametrize("source", ["unasserted", "catalog-failed"])
def test_established_negative_operations_cannot_be_hidden(history, context, source):
    if source == "catalog-failed":
        row = next(
            row for row in history.catalog_rows(context) if row["result"] == "failed"
        )
    else:
        snapshot = history.load_json(
            ROOT / "docs/capabilities/hardware-history-sources.json"
        )
        row = next(row for row in snapshot["records"] if row["result"] == "unasserted")
    row = copy.deepcopy(row)
    row["observation"]["operation"] = None
    with pytest.raises(history.HistoryError, match="source outcome"):
        history.project_source_rows([row], context)


@pytest.mark.parametrize("field", ["tested_commit", "assertions"])
def test_incomplete_catalog_admission_stays_insufficient(
    history, context, monkeypatch, field
):
    catalog = copy.deepcopy(context.catalog[0])
    evidence = next(
        evidence
        for operation in catalog["operations"]
        for evidence in operation["evidence"]
        if evidence["channel"] == "live" and evidence["result"] == "passed"
    )
    event = evidence["id"]
    evidence.pop(field)
    raw = json.dumps(catalog).encode()
    monkeypatch.setattr(
        history.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=raw)
    )
    selected = history.context_at(ROOT)
    row = next(
        row
        for row in history.catalog_rows(selected)
        if row["observation"]["provenance"]["event"] == event
    )
    assert row["result"] == "insufficient"
    positives, gaps = history.project_source_rows([row], selected)
    assert positives == [] and gaps[0]["reason"] == "insufficient"
    gaps[0]["reason"] = "failed"
    with pytest.raises(history.HistoryError, match="source outcome"):
        history.validate_gap(gaps[0], selected)


def test_missing_unasserted_snapshot_row_preserves_both_outputs(
    history, tmp_path, monkeypatch, capsys
):
    inventory = write_fixture_root(tmp_path)
    for name in ("hardware-history.json", "hardware-history-gaps.json"):
        (inventory / name).write_bytes((ROOT / "docs/capabilities" / name).read_bytes())
    source = inventory / "hardware-history-sources.json"
    snapshot = history.load_json(source)
    retained_rows = [
        row
        for row in snapshot["records"]
        if not (
            row["observation"]["provenance"]["reference"].endswith("7015477110")
            and row["observation"]["provenance"]["event"] == "row-2"
        )
    ]
    assert len(retained_rows) == len(snapshot["records"]) - 1
    snapshot["records"] = retained_rows
    source.write_text(json.dumps(snapshot))
    before = {
        name: (inventory / name).read_bytes()
        for name in ("hardware-history.json", "hardware-history-gaps.json")
    }
    raw = subprocess.run(
        ["git", "show", f"{history.CATALOG_COMMIT}:{history.CATALOG_PATH}"],
        cwd=ROOT,
        env=dict(os.environ, GIT_ALLOW_PROTOCOL=""),
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout
    monkeypatch.setattr(
        history.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=raw)
    )
    assert history.main(["--root", str(tmp_path), "--backfill"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and "source snapshot" in output.err
    assert {name: (inventory / name).read_bytes() for name in before} == before
