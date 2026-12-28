"""Offline candidate, matrix, history and post-tag binding contracts."""

from __future__ import annotations

import copy
import functools
import importlib
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from live_connection import offline_hmc_config
from lpar.test_processor_move import boundary  # noqa: F401 — offline REST fixture
from test_live_network_core import hmc, lab, script_run  # noqa: F401 — offline HMC
from test_live_network_target import APPROVED

ROOT = Path(__file__).parents[2]
REFERENCE = "https://github.com/randomparity/hmcpctl/issues/2264#issuecomment-123"


def _matrix(monkeypatch):
    assert (ROOT / "scripts/hardware_matrix.py").exists(), (
        "offline matrix command is missing"
    )
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    return importlib.import_module("hardware_matrix")


def git(root, *args):
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=fixture",
            "-c",
            "user.email=test@example.test",
            *args,
        ],
        text=True,
        env=environment,
    ).strip()


@pytest.fixture
def candidate(tmp_path):
    tmp_path = tmp_path / "candidate"
    tmp_path.mkdir()
    git(tmp_path, "init", "-q")
    adr = tmp_path / "docs/adr/0454-consumer-driven-release-verification.md"
    adr.parent.mkdir(parents=True)
    adr.write_text(
        "# ADR 0454\n\n## Status\n\nAccepted\n\n## Decision\n\n| Need | Core operations |\n|---|---|\n| Inventory | `system.list` |\n| Install | `lpar.power_on` (including network boot) |\n\nEnd.\n"
    )
    inventory = tmp_path / "docs/capabilities"
    inventory.mkdir()
    (inventory / "operations.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "operations": [
                    {"operation": "system.list"},
                    {"operation": "lpar.power_on"},
                    {"operation": "job.get"},
                    {"operation": "lpar.get_state"},
                ],
            }
        )
    )
    (inventory / "hardware-history.json").write_text(
        '{"format_version":1,"observations":[]}\n'
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "candidate")
    return tmp_path, git(tmp_path, "rev-parse", "HEAD")


def plan(sha):
    return {
        "format_version": 1,
        "candidate": sha,
        "arms": ["lpar-netboot"],
        "requirements": [
            {
                "operation": "system.list",
                "scenario": "st1-system-inventory",
                "assertions": ["systems-listed"],
            },
            {
                "operation": "lpar.power_on",
                "scenario": "st77-product-netboot",
                "assertions": ["network-boot-started"],
            },
        ],
    }


@pytest.fixture
def replaced_candidate(candidate):
    root, sha = candidate
    adr = root / "docs/adr/0454-consumer-driven-release-verification.md"
    adr.write_text(
        adr.read_text().replace(
            "| Install | `lpar.power_on` (including network boot) |\n", ""
        )
    )
    (root / "docs/capabilities/operations.json").write_text(
        json.dumps({"format_version": 1, "operations": [{"operation": "system.list"}]})
    )
    git(root, "add", ".")
    git(root, "commit", "-qm", "replacement tree")
    replacement = git(root, "rev-parse", "HEAD")
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    git(root, "replace", sha, replacement)
    return root, sha


def document(sha):
    return {
        "format_version": 1,
        "tested_commit": sha,
        "tree_clean": True,
        "partial": False,
        "group": "lpar-netboot",
        "finished": "2026-11-19T12:00:01Z",
        "outcomes": [
            {"operation": "system.list", "subtask": 1, "status": "PASS"},
            {"operation": "lpar.power_on", "subtask": 77, "status": "PASS"},
        ],
        "observations": [
            {
                "operation": "system.list",
                "id": "st1-system-list",
                "scenario": "st1-system-inventory",
                "observed_at": "2026-11-19T12:00:00Z",
                "result": "passed",
                "cleanup": "not-required",
                "assertions": ["systems-listed"],
            },
            {
                "operation": "lpar.power_on",
                "id": "st77-hmc-power-on-lpar",
                "scenario": "st77-product-netboot",
                "observed_at": "2026-11-19T12:00:00Z",
                "result": "passed",
                "cleanup": "passed",
                "assertions": ["network-boot-started"],
            },
        ],
    }


def test_candidate_core_is_read_from_original_git_object(monkeypatch, candidate):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    adr = root / "docs/adr/0454-consumer-driven-release-verification.md"
    adr.write_text("not the candidate core")
    assert matrix.core_operations(root, sha) == {"system.list", "lpar.power_on"}


def test_qualify_requires_every_asserted_scenario(monkeypatch, candidate):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    assert coverage == {
        "format_version": 1,
        "plan": plan(sha),
        "matrices": [document(sha)],
    }


@pytest.mark.parametrize(
    "problem",
    [
        "sha",
        "dirty",
        "partial",
        "missing",
        "failed",
        "skipped",
        "assertion",
        "repeat-arm",
        "unknown-negative",
    ],
)
def test_bad_evidence_cannot_qualify(monkeypatch, candidate, problem):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    if problem == "sha":
        value["tested_commit"] = "a" * 40
    if problem == "dirty":
        value["tree_clean"] = False
    if problem == "partial":
        value["partial"] = True
    if problem == "missing":
        value["observations"].pop()
    if problem == "failed":
        value["observations"][1]["result"] = "failed"
    if problem == "skipped":
        value["outcomes"] = [
            {"operation": "lpar.power_on", "subtask": 35, "status": "SKIP"}
        ]
    if problem == "unknown-negative":
        value["outcomes"] = [{"operation": None, "subtask": 35, "status": "FAIL"}]
    if problem == "assertion":
        value["observations"][1]["assertions"] = ["some-other-postcondition"]
    inputs = [value, copy.deepcopy(value)] if problem == "repeat-arm" else [value]
    with pytest.raises(matrix.MatrixError):
        matrix.qualify(plan(sha), inputs, root)


@pytest.mark.parametrize(
    "problem",
    [
        "missing-core",
        "extra-core",
        "network-boot",
        "empty",
        "duplicate",
        "unknown-field",
        "wrong-candidate",
    ],
)
def test_plan_refuses_incomplete_or_ambiguous_contract(monkeypatch, candidate, problem):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = plan(sha)
    if problem == "missing-core":
        value["requirements"].pop()
    if problem == "extra-core":
        value["requirements"][0]["operation"] = "other.read"
    if problem == "network-boot":
        value["requirements"][1]["assertions"] = ["power-started"]
    if problem == "empty":
        value["arms"] = []
    if problem == "duplicate":
        value["requirements"].append(value["requirements"][0])
    if problem == "unknown-field":
        value["host"] = "private.invalid"
    if problem == "wrong-candidate":
        value["candidate"] = "b" * 40
    with pytest.raises(matrix.MatrixError):
        matrix.validate_plan(value, root, sha)


def test_history_append_is_success_only_idempotent_and_attributed(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    value["observations"][1]["result"] = "failed"
    value["outcomes"][1]["status"] = "FAIL"
    assert matrix.append_history(root, value, REFERENCE) == 1
    history = json.loads((root / "docs/capabilities/hardware-history.json").read_text())
    assert history["observations"][0]["tested_commit"] == sha
    assert history["observations"][0]["provenance"]["kind"] == "generated-matrix"
    before = (root / "docs/capabilities/hardware-history.json").read_bytes()
    assert matrix.append_history(root, value, REFERENCE) == 0
    assert (root / "docs/capabilities/hardware-history.json").read_bytes() == before
    value["observations"][0]["observed_at"] = "2026-11-19T11:59:00Z"
    with pytest.raises(matrix.MatrixError, match="conflict"):
        matrix.append_history(root, value, REFERENCE)


def test_later_binding_requires_annotated_exact_tag_and_original_core(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    adr = root / "docs/adr/0454-consumer-driven-release-verification.md"
    adr.write_text("different future contract")
    git(root, "add", ".")
    git(root, "commit", "-qm", "later history")
    bound = matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    release = root / "docs/capabilities/releases/v0.0.1.json"
    release.parent.mkdir()
    release.write_text(json.dumps(bound))
    assert set(matrix.release_evidence(root, release.parent.parent)) == {
        "system.list",
        "lpar.power_on",
    }
    git(root, "tag", "-a", "v0.0.2", "-m", "wrong target")
    with pytest.raises(matrix.MatrixError):
        matrix.bind_release(coverage, "v0.0.2", REFERENCE, root)
    git(root, "tag", "v0.0.3", sha)
    with pytest.raises(matrix.MatrixError):
        matrix.bind_release(coverage, "v0.0.3", REFERENCE, root)

    inventory = importlib.import_module("check_capability_inventory")
    from capability_evidence.registry import RegistryTool

    monkeypatch.setattr(inventory, "ROOT", root)
    records = [
        {"operation": operation, "implementation": {"state": "implemented"}}
        for operation in ("system.list", "lpar.power_on")
    ]
    tools = [
        RegistryTool("fixture", row["operation"], "fixture.handler", "()", ("mcp",))
        for row in records
    ]
    output = root / "projection.json"
    assert (
        inventory._check_or_write_runtime_projection(
            records, tools, output, release.parent.parent
        )
        == []
    )
    projected = json.loads(output.read_text())["operations"]
    assert {row["verification"] for row in projected} == {"verified-at-v0.0.1"}
    assert {row["release"]["tested_commit"] for row in projected} == {sha}
    assert git(root, "rev-parse", "HEAD") != sha
    bad = dict(bound, tag="v0.0.2")
    release.with_name("v0.0.2.json").write_text(json.dumps(bad))
    before = output.read_bytes()
    assert inventory._check_or_write_runtime_projection(
        records, tools, output, release.parent.parent
    )
    assert output.read_bytes() == before


@pytest.mark.parametrize("reader", ["bind", "replay"])
def test_nested_tag_alias_cannot_replace_the_exact_release_ref(
    monkeypatch, candidate, reader
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    git(root, "tag", "-a", "refs/tags/v0.0.1", "-m", "fixture", sha)
    assert git(root, "tag", "--list") == "refs/tags/v0.0.1"
    with pytest.raises(matrix.MatrixError):
        if reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "tag": "v0.0.1",
                        "reference": REFERENCE,
                        "coverage": coverage,
                    }
                )
            )
            matrix.release_evidence(root, directory.parent)


@pytest.mark.parametrize("reader", ["bind", "replay"])
@pytest.mark.parametrize("stored_tag", ["V0.0.1", "v0.0.10"])
def test_release_binding_requires_the_stored_case_sensitive_full_tag_name(
    monkeypatch, candidate, reader, stored_tag
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    git(root, "tag", "-a", stored_tag, "-m", "fixture", sha)
    assert git(root, "for-each-ref", "--format=%(refname)", "refs/tags/") == (
        "refs/tags/" + stored_tag
    )
    with pytest.raises(matrix.MatrixError):
        if reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "tag": "v0.0.1",
                        "reference": REFERENCE,
                        "coverage": coverage,
                    }
                )
            )
            matrix.release_evidence(root, directory.parent)


def test_exact_release_tag_is_selected_among_other_matching_prefixes(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    for tag in ("v0.0.1", "v0.0.10"):
        git(root, "tag", "-a", tag, "-m", "fixture", sha)
    assert matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)["tag"] == "v0.0.1"


@pytest.mark.parametrize("reader", ["bind", "replay"])
@pytest.mark.parametrize(
    "separator", ["\u2028", "\u2029", "\u0085"], ids=["line", "paragraph", "next-line"]
)
def test_release_binding_preserves_git_lf_record_boundaries(
    monkeypatch, candidate, reader, separator
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    descendant = f"v0.0.1/{separator}refs/tags/v0.0.1"
    git(root, "tag", "-a", descendant, "-m", "fixture", sha)
    assert git(root, "for-each-ref", "--format=%(refname)", "refs/tags/v0.0.1") == (
        "refs/tags/" + descendant
    )
    with pytest.raises(matrix.MatrixError):
        if reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "tag": "v0.0.1",
                        "reference": REFERENCE,
                        "coverage": coverage,
                    }
                )
            )
            matrix.release_evidence(root, directory.parent)


@pytest.mark.parametrize("hostile", [False, True])
def test_git_fixtures_preserve_foreign_repository_and_ignore_config(
    tmp_path, monkeypatch, request, hostile
):
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def control_git(*arguments):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(foreign),
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=test@example.test",
                *arguments,
            ],
            text=True,
            env=environment,
        ).strip()

    control_git("init", "-q")
    (foreign / "sentinel").write_text("untouched\n")
    control_git("add", ".")
    control_git("commit", "-qm", "foreign sentinel")
    metadata = foreign / ".git"
    before = (
        control_git("rev-parse", "HEAD"),
        (metadata / "HEAD").read_bytes(),
        (metadata / "index").read_bytes(),
        control_git("for-each-ref", "--format=%(refname) %(objectname)"),
    )
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    if hostile:
        request.getfixturevalue("hostile_git_config")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.environ["GIT_CONFIG_SYSTEM"])
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "0")
    monkeypatch.setenv("GIT_DIR", str(metadata))
    try:
        root, sha = request.getfixturevalue("replaced_candidate")
        assert git(root, "rev-parse", "--absolute-git-dir") == str(root / ".git")
        assert git(root, "show-ref", "--verify", "refs/replace/" + sha)
    finally:
        after = (
            control_git("rev-parse", "HEAD"),
            (metadata / "HEAD").read_bytes(),
            (metadata / "index").read_bytes(),
            control_git("for-each-ref", "--format=%(refname) %(objectname)"),
        )
        assert after == before


def test_candidate_core_and_inventory_reads_ignore_replacement_objects(
    monkeypatch, replaced_candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = replaced_candidate
    assert matrix.core_operations(root, sha) == {"system.list", "lpar.power_on"}
    assert matrix._candidate_operations(root, sha) == {
        "system.list",
        "lpar.power_on",
        "job.get",
        "lpar.get_state",
    }


@pytest.mark.parametrize("reader", ["qualify", "bind", "replay"])
def test_replacement_tree_cannot_remove_required_candidate_evidence(
    monkeypatch, replaced_candidate, reader
):
    matrix = _matrix(monkeypatch)
    root, sha = replaced_candidate
    selected, observed = plan(sha), document(sha)
    selected["requirements"].pop()
    observed["observations"].pop()
    observed["outcomes"].pop()
    coverage = {"format_version": 1, "plan": selected, "matrices": [observed]}
    with pytest.raises(matrix.MatrixError):
        if reader == "qualify":
            matrix.qualify(selected, [observed], root)
        elif reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "tag": "v0.0.1",
                        "reference": REFERENCE,
                        "coverage": coverage,
                    }
                )
            )
            matrix.release_evidence(root, directory.parent)


@pytest.mark.parametrize(
    "probe,channel",
    [(False, "live"), (True, "live"), (False, "automated"), (False, "contract-review")],
)
def test_generated_matrix_keeps_cli_and_mcp_distinct_and_strips_raw_data(
    monkeypatch, candidate, tmp_path, probe, channel
):
    matrix = _matrix(monkeypatch)
    from live_test import cli, runner

    root, sha = candidate
    observed = {
        "id": "st35-hmc-get-job",
        "channel": channel,
        "hmc_release": "V10R3M1060",
        "hardware_family": "POWER10",
        "schema_version": "V1_0",
        "result": "passed",
        "scenario": "st35-bare-cec",
        "tested_commit": sha,
        "observed_at": "2026-11-19T12:00:00Z",
        "cleanup": "not-required",
        "assertions": ["job-status-successful"],
    }
    inline = dict(
        observed,
        id="st35-cli-jobs-show",
        scenario=cli.SCENARIO,
        assertions=["cli-job-matches-completed-activation"],
    )
    raw = {
        "run": {
            "tested_commit": sha,
            "tree_clean": True,
            "partial": False,
            "group": "bare-cec",
            "schema_version": "V1_0",
            "subtasks": runner.SUBTASK_GROUPS["bare-cec"],
            "finished": "2026-11-19T12:00:01Z",
            "detach_probe": probe,
        },
        "hmc": {"host": "private.invalid"},
        "results": [
            {
                "subtask": 35,
                "tool": "hmc_get_job",
                "timestamp": "2026-11-19T12:00:00Z",
                "status": "PASS",
                "result": "passed",
                "data": {"account": "private-account"},
            },
            {
                "subtask": 35,
                "tool": cli.LABELS["job.get"],
                "timestamp": "2026-11-19T12:00:00Z",
                "status": "PASS",
                "result": "passed",
                "cli_observation": {"operation": "job.get", "observation": inline},
            },
            {
                "subtask": 35,
                "tool": "hmc_wait_for_job",
                "timestamp": "2026-11-19T12:00:00Z",
                "status": "SKIP",
                "result": "skipped",
                "note": "private reason",
            },
        ],
    }
    # External raw artifacts must not become untracked candidate inputs.
    results = root.parent / "raw.json"
    results.write_text(json.dumps(raw))
    results.with_name("raw-observations.json").write_text(
        json.dumps([{"operation": "job.get", "observation": observed}])
    )
    if probe or channel != "live":
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(results, root)
        return
    value = matrix.generate_matrix(results, root)
    assert {row["scenario"] for row in value["observations"]} == {
        "st35-bare-cec",
        "st35-bare-cec-cli",
    }
    assert value["outcomes"][-1] == {
        "operation": "job.wait",
        "subtask": 35,
        "status": "SKIP",
    }
    assert "private" not in json.dumps(value)


def test_negative_reclassification_cannot_conflict_with_positive_history(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    matrix.append_history(root, value, REFERENCE)
    path = root / "docs/capabilities/hardware-history.json"
    before = path.read_bytes()
    for row in value["observations"]:
        row["result"] = "failed"
    for row in value["outcomes"]:
        row["status"] = "FAIL"
    with pytest.raises(matrix.MatrixError, match="conflict"):
        matrix.append_history(root, value, REFERENCE)
    assert path.read_bytes() == before


def test_candidate_reads_cannot_lazy_fetch_or_inherit_git_routing(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    observed = []

    def invoke(arguments, **kwargs):
        observed.append(
            {
                key: value
                for key, value in kwargs["env"].items()
                if key.startswith("GIT_")
            }
        )
        return subprocess.CompletedProcess(arguments, 0, sha, "")

    monkeypatch.setenv("GIT_DIR", "foreign-checkout")
    monkeypatch.setattr(matrix.subprocess, "run", invoke)
    assert matrix.git(root, "rev-parse", "HEAD") == sha
    assert "GIT_DIR" not in observed[0]
    assert observed[0].get("GIT_ALLOW_PROTOCOL") == ""
    assert observed[0].get("GIT_NO_REPLACE_OBJECTS") == "1"


@pytest.mark.parametrize("observed", ["2026-11-19", "2999-11-19T12:00:00Z"])
def test_new_generated_history_requires_precise_run_timestamp(
    monkeypatch, candidate, observed
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    matrix.append_history(root, document(sha), REFERENCE)
    value = json.loads((root / "docs/capabilities/hardware-history.json").read_text())
    value["observations"][0]["observed_at"] = observed
    with pytest.raises(matrix.history.HistoryError):
        matrix.history.validate_history(value, matrix.history.context_at(root))


def test_filtered_output_refuses_a_case_alias_inside_candidate(monkeypatch, candidate):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    alias = root.parent / root.name.upper()
    if not alias.exists() or not alias.samefile(root):
        pytest.skip("filesystem has no case alias for the candidate")
    monkeypatch.setattr(matrix, "generate_matrix", lambda *args: document(sha))
    output = alias / "matrix.json"
    assert (
        matrix.main(
            ["--root", str(root), "matrix", "unused.json", "--output", str(output)]
        )
        == 1
    )
    assert not output.exists()


@pytest.mark.parametrize("command", ["matrix", "qualify"])
@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("suffix", ["", " ", "\t"])
@pytest.mark.parametrize("symlink", [False, True])
def test_filtered_output_uses_checkout_boundary_from_nested_root(
    monkeypatch, candidate, command, external, suffix, symlink
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    root = root.rename(root.with_name(root.name + suffix))
    invocation = root / "docs"
    if symlink:
        alias = root.parent / "entry"
        alias.symlink_to(invocation, target_is_directory=True)
        invocation = alias
    monkeypatch.setattr(matrix, "generate_matrix", lambda *args: document(sha))
    plan_path, matrix_path = root.parent / "plan.json", root.parent / "matrix.json"
    plan_path.write_text(json.dumps(plan(sha)))
    matrix_path.write_text(json.dumps(document(sha)))
    arguments = (
        ["matrix", str(matrix_path)]
        if command == "matrix"
        else ["qualify", "--plan", str(plan_path), "--matrix", str(matrix_path)]
    )
    output = (root.parent if external else root) / "coverage.json"
    assert matrix.main(
        ["--root", str(invocation), *arguments, "--output", str(output)]
    ) == (0 if external else 1)
    assert output.exists() is external


def test_qualification_refuses_a_git_metadata_root(monkeypatch, candidate, capsys):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    metadata = git(root, "rev-parse", "--absolute-git-dir")
    plan_path, matrix_path = root.parent / "plan.json", root.parent / "matrix.json"
    plan_path.write_text(json.dumps(plan(sha)))
    matrix_path.write_text(json.dumps(document(sha)))
    output = root / "coverage.json"
    assert not output.exists()
    assert (
        matrix.main(
            [
                "--root",
                metadata,
                "qualify",
                "--plan",
                str(plan_path),
                "--matrix",
                str(matrix_path),
                "--output",
                str(output),
            ]
        )
        == 1
    )
    assert not output.exists()
    assert "select the tested checkout" in capsys.readouterr().err


@pytest.mark.parametrize("arm", ["vmedia-repository", "vmedia-boot"])
def test_a_release_plan_cannot_name_a_media_integration_group(
    monkeypatch, candidate, arm
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    selected = dict(plan(sha), arms=[arm])
    with pytest.raises(matrix.MatrixError, match="unsupported named arm"):
        matrix.validate_plan(selected, root, sha)


@pytest.mark.parametrize("target", ["plan", "matrix", "history", "live"])
def test_unicode_scenario_digits_are_rejected_before_persistence(
    monkeypatch, candidate, target
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    path = root / "docs/capabilities/hardware-history.json"
    before = path.read_bytes()
    value = document(sha)
    scenario = "st\uff11-system-inventory"
    if target == "plan":
        selected = plan(sha)
        selected["requirements"][0]["scenario"] = scenario
        with pytest.raises(matrix.MatrixError):
            matrix.validate_plan(selected, root, sha)
    elif target == "matrix":
        value["observations"][0]["scenario"] = scenario
        with pytest.raises(matrix.MatrixError):
            matrix.append_history(root, value, REFERENCE)
    elif target == "history":
        matrix.append_history(root, value, REFERENCE)
        persisted = json.loads(path.read_text())
        persisted["observations"][0]["scenario"] = scenario
        with pytest.raises(matrix.history.HistoryError):
            matrix.history.validate_history(persisted, matrix.history.context_at(root))
        return
    else:
        from live_test.observation import SCENARIO_ID

        assert SCENARIO_ID.fullmatch(scenario) is None
    assert path.read_bytes() == before


def test_appended_scenarios_remain_readable_in_installed_projection(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    from capability_evidence.registry import RegistryTool
    from capability_evidence.verification import render_runtime_projection

    from hmcpctl.operation_maturity import _parse_projection

    root, sha = candidate
    assert matrix.append_history(root, document(sha), REFERENCE) == 2
    records = [
        {"operation": row["operation"], "implementation": {"state": "implemented"}}
        for row in document(sha)["observations"]
    ]
    tools = [
        RegistryTool("fixture", row["operation"], "fixture.handler", "()", ("mcp",))
        for row in records
    ]
    observed = matrix.history.validate_history(
        json.loads((root / "docs/capabilities/hardware-history.json").read_text()),
        matrix.history.context_at(root),
    )
    projected = _parse_projection(
        json.loads(render_runtime_projection(records, tools, observed))
    )
    assert set(projected) == {"system.list", "lpar.power_on"}
    assert {row.verification for row in projected.values()} == {"hardware-verified"}


@pytest.mark.parametrize(
    "fault",
    [
        "missing-schema",
        "different-schema",
        "legacy-fingerprint",
        "unrecorded-schema",
        "boolean-subtask",
        "missing-result-time",
        "missing-observation-id",
        "invalid-operation-type",
    ],
)
def test_generator_rejects_malformed_or_mismatched_sidecar(
    monkeypatch, candidate, fault
):
    from datetime import UTC, datetime

    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.observation import Assertion

    root, sha = candidate
    state = runner.RunState()
    state.record_verified(
        1,
        "hmc_list_systems",
        operation="system.list",
        scenario="st1-system-inventory",
        assertions=[Assertion("systems-listed", True)],
        cleanup="not-required",
        data={},
    )
    observation = state.observations[0]["observation"]
    observation.update(
        tested_commit=sha,
        hmc_release="V10R3M1060",
        hardware_family="POWER10",
        schema_version="V1_0",
    )
    selected = list(runner.SUBTASK_GROUPS["round2"])
    if fault == "missing-schema":
        observation.pop("schema_version")
    if fault == "different-schema":
        observation["schema_version"] = "V1_17"
    if fault == "unrecorded-schema":
        observation["schema_version"] = "unrecorded"
    if fault == "legacy-fingerprint":
        observation["closure_fingerprint"] = "a" * 64
    if fault == "boolean-subtask":
        selected[1] = True
    if fault == "missing-result-time":
        state.results[0].pop("timestamp")
    if fault == "missing-observation-id":
        observation.pop("id")
    if fault == "invalid-operation-type":
        state.observations[0]["operation"] = {}
    raw = {
        "run": {
            "tested_commit": sha,
            "tree_clean": True,
            "partial": False,
            "group": "round2",
            "subtasks": selected,
            "schema_version": "V1_0",
            "finished": datetime.now(UTC).isoformat(),
        },
        "results": state.results,
    }
    path = root.parent / "raw.json"
    path.write_text(json.dumps(raw))
    path.with_name("raw-observations.json").write_text(json.dumps(state.observations))
    with pytest.raises(matrix.MatrixError):
        matrix.generate_matrix(path, root)


@pytest.mark.parametrize("fault", ["multiple-tables", "invalid-id", "superseded"])
def test_core_source_must_be_unambiguous_and_authoritative(
    monkeypatch, candidate, fault
):
    matrix = _matrix(monkeypatch)
    root, _ = candidate
    path = root / matrix.CORE_SOURCE
    text = path.read_text()
    if fault == "multiple-tables":
        text += (
            "\n| Need | Core operations |\n|---|---|\n| Inventory | `system.get` |\n\n"
        )
    if fault == "invalid-id":
        text = text.replace("system.list", "system/list")
    if fault == "superseded":
        text = text.replace("Accepted", "Accepted (superseded)")
    path.write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-qm", "malformed core")
    with pytest.raises(matrix.MatrixError):
        matrix.core_operations(root, git(root, "rev-parse", "HEAD"))


@pytest.mark.parametrize(
    "tags,expected",
    [
        (["v0.9.0", "v0.10.0"], "v0.10.0"),
        (["v0.10.0-rc.2", "v0.10.0-rc.10"], "v0.10.0-rc.10"),
        (["v0.10.0", "v0.10.0-rc.1"], "v0.10.0"),
    ],
)
def test_retained_tag_presentation_uses_version_order(
    monkeypatch, candidate, tags, expected
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    coverage = matrix.qualify(plan(sha), [document(sha)], root)
    directory = root / "docs/capabilities/releases"
    directory.mkdir()
    for tag in tags:
        git(root, "tag", "-a", tag, "-m", "fixture", sha)
        value = matrix.bind_release(coverage, tag, REFERENCE, root)
        (directory / (tag + ".json")).write_text(json.dumps(value))
    assert {
        value["tag"]
        for value in matrix.release_evidence(root, directory.parent).values()
    } == {expected}


@pytest.mark.parametrize("reader", ["append", "qualify", "bind", "replay"])
@pytest.mark.parametrize("fault", ["missing", "operation", "subtask", "status", "id"])
def test_every_reader_rejects_observations_without_matching_outcomes(
    monkeypatch, candidate, reader, fault
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    value["outcomes"] = [
        {"operation": "system.list", "subtask": 1, "status": "PASS"},
        {"operation": "lpar.power_on", "subtask": 77, "status": "PASS"},
    ]
    coverage = matrix.qualify(plan(sha), [value], root)
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    bound = matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    if fault == "missing":
        value["outcomes"] = []
    elif fault == "id":
        value["observations"][0]["id"] = "missing-recording-coordinate"
    else:
        value["outcomes"][0][fault] = {
            "operation": "job.wait",
            "subtask": 2,
            "status": "SKIP",
        }[fault]
    before = (root / "docs/capabilities/hardware-history.json").read_bytes()
    with pytest.raises(matrix.MatrixError):
        if reader == "append":
            matrix.append_history(root, value, REFERENCE)
        elif reader == "qualify":
            matrix.qualify(plan(sha), [value], root)
        elif reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(json.dumps(bound))
            matrix.release_evidence(root, directory.parent)
    assert (root / "docs/capabilities/hardware-history.json").read_bytes() == before


@pytest.mark.parametrize("scenario", ["st1-system-inventory", "st35-bare-cec-cli"])
def test_unmapped_outcome_only_matches_the_existing_inline_cli_scenario(
    monkeypatch, candidate, scenario
):
    matrix = _matrix(monkeypatch)
    _, sha = candidate
    value = document(sha)
    row = dict(
        value["observations"][0],
        id=scenario.split("-")[0] + "-job-get",
        operation="job.get",
        scenario=scenario,
    )
    value["observations"] = [row]
    value["outcomes"] = [
        {
            "operation": None,
            "subtask": int(scenario.split("-")[0][2:]),
            "status": "PASS",
        }
    ]
    if scenario == "st35-bare-cec-cli":
        assert matrix.validate_matrix(value) == value
    else:
        with pytest.raises(matrix.MatrixError, match="matching"):
            matrix.validate_matrix(value)


def test_outcome_uses_recording_subtask_instead_of_scenario_family(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    _, sha = candidate
    value = document(sha)
    value["observations"] = [
        dict(
            value["observations"][0],
            id="st5901-proc",
            scenario="st59-lpar-dedicated-sharing",
        )
    ]
    value["outcomes"] = [
        {"operation": "system.list", "subtask": 5901, "status": "PASS"}
    ]
    assert matrix.validate_matrix(value) == value


def _write_recorded_state(root, sha, state, group):
    from datetime import UTC, datetime

    from live_test import runner

    for item in state.observations:
        item["observation"].update(
            tested_commit=sha,
            hmc_release="V10R3M1060",
            hardware_family="POWER10",
            schema_version="V1_0",
        )
    path = root.parent / "recorded.json"
    path.write_text(
        json.dumps(
            {
                "run": {
                    "tested_commit": sha,
                    "tree_clean": True,
                    "partial": False,
                    "group": group,
                    "subtasks": runner.SUBTASK_GROUPS[group],
                    "schema_version": "V1_0",
                    "finished": datetime.now(UTC).isoformat(),
                },
                "results": state.results,
            }
        )
    )
    path.with_name("recorded-observations.json").write_text(
        json.dumps(state.observations)
    )
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["empty", "unpaired", "foreign", "duplicate_slot", "duplicate_mapping"]
    + ["no_server", "other_vios"],
)
@pytest.mark.parametrize(
    ("adapter_type", "servers", "operation"),
    [
        ("VirtualFibreChannelClientAdapter", [], "adapter.add_vfc"),
        ("VirtualSCSIClientAdapter", "No results were found.", "adapter.add_vscsi"),
        (
            "VirtualSCSIClientAdapter",
            'vios-A,1,12,server,any,"any\nvios-A,1,11,server,3,2\n',
            None,
        ),
    ],
)
async def test_st9_missing_slot_keeps_its_skip_and_never_qualifies(
    monkeypatch, candidate, mock_hmc, adapter_type, servers, operation, case
):
    from unittest.mock import AsyncMock

    from conftest import assert_no_mutating_requests
    from defusedxml import ElementTree as DET
    from live_connection import offline_hmc_config
    from storage import volume_group_fixtures as storage

    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.arms import network

    root, _ = candidate
    inventory = "docs/capabilities/operations.json"
    (root / inventory).write_bytes((ROOT / inventory).read_bytes())
    git(root, "commit", "-qm", "Register the actual network tools", inventory)
    sha = git(root, "rev-parse", "HEAD")
    state = runner.RunState(group="network")
    clients = []
    if case in {"unpaired", "foreign", "duplicate_slot"}:
        clients.append(
            {
                "UUID": "11111111-1111-4111-8111-111111111111",
                "Resource": {
                    "VirtualSlotNumber": "31",
                    "LocalPartitionID": "7" if case == "foreign" else "3",
                },
            }
        )
    if case == "duplicate_slot":
        clients.append(
            {
                "UUID": "22222222-2222-4222-8222-222222222222",
                "Resource": {"VirtualSlotNumber": "031"},
            }
        )
    other_vios = "00000009-abcd-4ef0-8abc-000000000009"
    if case in {"no_server", "other_vios"} and operation:
        # Both listings show the client; its server slot is absent or on another VIOS.
        peer = "1" if case == "no_server" else "2"
        lines = [f"{state.config.lp3_name},3,31,client,{peer},9"]
        lines += ["vios-B,2,9,server,3,31"] * (peer == "2")
        fields = network._SCSI_FIELDS.split(",")
        servers = [dict(zip(fields, line.split(","), strict=True)) for line in lines]
        if adapter_type == network.network_rest.SCSI:
            servers = "".join(f"{line}\n" for line in lines)
        number, slot = network.network_rest.REMOTE_FIELDS[adapter_type]
        uuid = storage.VIOS if peer == "1" else other_vios
        link = f"/rest/api/uom/ManagedSystem/{storage.SYSTEM}/VirtualIOServer/{uuid}"
        ends = {number: peer, slot: "9", "ConnectingPartition": {"href": link}}
        resource = {"VirtualSlotNumber": "31", "LocalPartitionID": "3", **ends}
        clients = [
            {"UUID": "11111111-1111-4111-8111-111111111111", "Resource": resource}
        ]
    state.call = AsyncMock(side_effect=[("PASS", servers), ("PASS", clients)])
    arm = network._Arm(None, state)
    arm.system_uuid = storage.SYSTEM
    arm.lpar_uuid = "00000004-abcd-4ef0-8abc-000000000004"
    scope = network._Boundary("3", "example", "1")
    arm.owners = network.network_rest.Owners(
        arm.system,
        arm.system_uuid,
        arm.lpar_uuid,
        3,
        {1: storage.VIOS, 2: other_vios},
        set(),
        {1: scope.vios, 2: "vios-B"},
    )
    xml = storage.optical_inventory(storage.VIOS, "other", arm.lpar_uuid)
    entry = DET.fromstring(xml)
    node = entry.find("{*}content/{*}VirtualIOServer")
    storage.change(node, "PartitionName", scope.vios)
    storage.change(node, "PartitionID", scope.vios_id)
    group = node.find("{*}VirtualSCSIMappings")
    optical = group.findall("{*}VirtualSCSIMapping")[-1]
    storage.change(optical.find("{*}ClientAdapter"), "RemoteLogicalPartitionID", "1")
    storage.change(optical.find("{*}ServerAdapter"), "LocalPartitionID", "1")
    group[:] = [optical]
    listing = storage.serialized(entry).replace("?group=ViosSCSIMapping", "")
    mock_hmc.get(storage.PEERS).respond(200, text=storage.feed(storage.PEERS, listing))

    extra = copy.deepcopy(optical)
    storage.change(extra.find("{*}ServerAdapter"), "BackingDeviceName", "second.iso")
    storage.change(extra.find("{*}Storage/*"), "MediaName", "second.iso")
    duplicate = case == "duplicate_mapping"
    if not duplicate:
        storage.change(extra.find("{*}TargetDevice/*"), "TargetName", "vtopt2")
    group.append(extra)
    detail = mock_hmc.get(storage.VIOS_PATH + "?group=ViosSCSIMapping").respond(
        200, text=storage.serialized(entry)
    )
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    malformed = operation is None
    if case in {"unpaired", "duplicate_slot", "foreign", "duplicate_mapping"}:
        operation = None
    if malformed:
        with pytest.raises(network._Stop, match="bad native adapter listing"):
            await arm.client_round_trip(adapter_type, scope)
        assert "MANUAL RECOVERY REQUIRED" in state.results[-1]["data"]
        assert state.call.await_count == 1
        expected = ["FAIL"]
    elif duplicate:
        with pytest.raises(network._Stop, match="unverified mapping baseline"):
            await arm.client_round_trip(adapter_type, scope)
        assert state.results[-1]["status"] == "FAIL"
        assert "MANUAL RECOVERY REQUIRED" in state.results[-1]["data"]
        expected = ["FAIL", "FAIL"]
    elif operation is None:
        reason = "listings disagree|identity is unavailable"
        with pytest.raises(network._Stop, match=reason):
            await arm.client_round_trip(adapter_type, scope)
        expected = ["FAIL"]
    else:
        await arm.client_round_trip(adapter_type, scope)
        assert len(arm.mapping_baseline["mappings"]) == 2
        expected = ["SKIP"]
    baseline = network.network_mappings.BASELINE
    reads = [row["status"] for row in state.results if row["tool"] == baseline]
    assert reads == ([] if malformed else ["FAIL" if duplicate else "PASS"])
    assert detail.call_count == (0 if malformed else 1)
    assert_no_mutating_requests(mock_hmc)
    value = matrix.generate_matrix(
        _write_recorded_state(root, sha, state, "network"), root
    )
    assert value["observations"] == []
    assert [row for row in value["outcomes"] if row["status"] != "PASS"] == [
        {"operation": operation, "subtask": 9, "status": status} for status in expected
    ]
    selected = dict(plan(sha), arms=["lpar-netboot", "network"])
    with pytest.raises(matrix.MatrixError, match="full network"):
        matrix.qualify(selected, [document(sha), value], root)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_full_generator_joins_st73_assertion_instead_of_plain_calls(
    monkeypatch, candidate, ambiguous
):
    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.observation import Assertion

    root, sha = candidate
    state = runner.RunState()
    state.record(73, "hmc_plan_lpar (partition A)", "PASS", {})
    state.record(73, "hmc_plan_lpar", "PASS", {})
    for _ in range(2 if ambiguous else 1):
        state.record_verified(
            73,
            "hmc_plan_lpar",
            operation="lpar.plan",
            scenario="st73-logical-workflow",
            assertions=[Assertion("plan-outcome-consistent", True)],
            cleanup="not-required",
            data={},
        )
    if ambiguous:
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(
                _write_recorded_state(root, sha, state, "logical-workflow"), root
            )
    else:
        value = matrix.generate_matrix(
            _write_recorded_state(root, sha, state, "logical-workflow"), root
        )
        assert len(value["observations"]) == 1
        assert len(value["outcomes"]) == 3


@pytest.mark.parametrize("label", ["chsyscfg-io-slots-remove", "invented-command"])
def test_full_generator_attributes_source_declared_st33_direct_commands(
    monkeypatch, candidate, label
):
    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.observation import Assertion

    root, sha = candidate
    state = runner.RunState()
    state.record_verified(
        33,
        label,
        operation="command.run",
        scenario="st29-dedicated-pcie",
        assertions=[
            Assertion("remove-command-succeeded", True),
            Assertion("profile-restored-to-baseline", True),
        ],
        cleanup="not-required",
        data={},
    )
    if label == "invented-command":
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(
                _write_recorded_state(root, sha, state, "dedicated"), root
            )
    else:
        value = matrix.generate_matrix(
            _write_recorded_state(root, sha, state, "dedicated"), root
        )
        assert value["outcomes"] == [
            {"operation": "command.run", "subtask": 33, "status": "PASS"}
        ]


@pytest.mark.parametrize("reader", ["append", "qualify", "bind", "replay"])
def test_distinct_cli_observations_cannot_reuse_one_filtered_outcome(
    monkeypatch, candidate, reader
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    for operation, label in [
        ("job.get", "jobs-show"),
        ("lpar.get_state", "lpars-state"),
    ]:
        value["observations"].append(
            dict(
                value["observations"][0],
                operation=operation,
                id="st35-cli-" + label,
                scenario="st35-bare-cec-cli",
            )
        )
        value["outcomes"].append({"operation": None, "subtask": 35, "status": "PASS"})
    coverage = matrix.qualify(plan(sha), [value], root)
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    bound = matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    value["outcomes"].pop()
    with pytest.raises(matrix.MatrixError, match="matching"):
        if reader == "append":
            matrix.append_history(root, value, REFERENCE)
        elif reader == "qualify":
            matrix.qualify(plan(sha), [value], root)
        elif reader == "bind":
            matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        else:
            directory = root / "docs/capabilities/releases"
            directory.mkdir()
            (directory / "v0.0.1.json").write_text(json.dumps(bound))
            matrix.release_evidence(root, directory.parent)


def test_mixed_assertion_and_pcm_skip_emit_only_assertions_but_keep_outcomes(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    from live_test import evidence, observation, runner
    from live_test.arms import metrics

    root, sha = candidate
    state = runner.RunState()
    state.record_verified(
        1,
        "hmc_list_systems",
        operation="system.list",
        scenario="st1-system-inventory",
        assertions=[observation.Assertion("systems-listed", True)],
        cleanup="not-required",
        data={},
    )
    state.record_with_expected(
        5,
        "hmc_get_pcm_preferences",
        "FAIL",
        observation.classify_failure(RuntimeError("HTTP 403")),
        [metrics._PREFERENCES_AUTHORITY],
    )
    path = _write_recorded_state(root, sha, state, "round2")
    monkeypatch.setattr(evidence, "destination_is_ignored", lambda path: True)
    assert evidence.emit_observations(
        state,
        path.with_name("recorded-observations.json"),
        ("V10R3M1060", "POWER10"),
        "V1_0",
        root,
    )
    value = matrix.generate_matrix(path, root)
    assert [row["operation"] for row in value["observations"]] == ["system.list"]
    assert value["outcomes"][-1] == {
        "operation": "pcm.get_preferences",
        "subtask": 5,
        "status": "SKIP",
    }
    assert matrix.append_history(root, value, REFERENCE) == 1


@pytest.mark.asyncio
async def test_failed_inline_cli_read_keeps_both_negative_results(
    monkeypatch, candidate
):
    from datetime import UTC, datetime

    matrix = _matrix(monkeypatch)
    from live_test import cli, runner

    fixed = datetime(2026, 11, 19, 12, 0, 0, 123456, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            return fixed

    monkeypatch.setattr(runner, "datetime", Clock)
    root, sha = candidate
    state = runner.RunState()
    await cli.observe_job(state, "fixture")
    assert len(state.results) == 2
    assert {row["timestamp"] for row in state.results} == {fixed.isoformat()}
    value = matrix.generate_matrix(
        _write_recorded_state(root, sha, state, "bare-cec"), root
    )
    assert [(row["operation"], row["result"]) for row in value["observations"]] == [
        ("job.get", "failed")
    ]
    assert [row["status"] for row in value["outcomes"]] == ["FAIL", "FAIL"]
    assert matrix.append_history(root, value, REFERENCE) == 0


@pytest.mark.parametrize("reader", ["qualify", "bind", "replay"])
@pytest.mark.parametrize("operation", ["system.lits", None, "job.get"])
@pytest.mark.parametrize("status", ["FAIL", "SKIP"])
def test_negative_outcomes_must_be_registered_or_hold_qualification(
    monkeypatch, candidate, reader, operation, status
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    coverage = matrix.qualify(plan(sha), [value], root)
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    bound = matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    value["outcomes"].append({"operation": operation, "subtask": 1, "status": status})

    def inspect():
        if reader == "qualify":
            return matrix.qualify(plan(sha), [value], root)
        if reader == "bind":
            return matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
        directory = root / "docs/capabilities/releases"
        directory.mkdir()
        (directory / "v0.0.1.json").write_text(json.dumps(bound))
        return matrix.release_evidence(root, directory.parent)

    if operation == "job.get":
        assert inspect()
    else:
        with pytest.raises(matrix.MatrixError):
            inspect()


def test_outcome_registration_reads_the_original_candidate_inventory(
    monkeypatch, candidate
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    path = root / "docs/capabilities/operations.json"
    inventory = json.loads(path.read_text())
    inventory["operations"] = [
        row for row in inventory["operations"] if row["operation"] != "job.get"
    ]
    inventory["operations"].append({"operation": "system.lits"})
    path.write_text(json.dumps(inventory))
    git(root, "add", ".")
    git(root, "commit", "-qm", "later inventory")
    value = document(sha)
    value["outcomes"].append({"operation": "job.get", "subtask": 1, "status": "FAIL"})
    assert matrix.qualify(plan(sha), [value], root)
    value["outcomes"][-1]["operation"] = "system.lits"
    with pytest.raises(matrix.MatrixError):
        matrix.qualify(plan(sha), [value], root)


@pytest.mark.parametrize(
    "fault",
    [
        "json",
        "nested",
        "version",
        "array",
        "record",
        "operation",
        "empty",
        "duplicate",
        "extra",
    ],
)
def test_candidate_inventory_must_be_valid_before_qualification(
    monkeypatch, candidate, fault
):
    matrix = _matrix(monkeypatch)
    root, _ = candidate
    path = root / "docs/capabilities/operations.json"
    value = json.loads(path.read_text())
    if fault == "version":
        value["format_version"] = True
    if fault == "array":
        value["operations"] = {}
    if fault == "record":
        value["operations"] = [None]
    if fault == "operation":
        value["operations"][0]["operation"] = {}
    if fault == "empty":
        value["operations"] = []
    if fault == "duplicate":
        value["operations"].append(value["operations"][0])
    if fault == "extra":
        value["unknown"] = True
    text = json.dumps(value)
    if fault == "json":
        text = "{"
    if fault == "nested":
        text = "[" * 3000 + "0" + "]" * 3000
    path.write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-qm", "invalid inventory")
    sha = git(root, "rev-parse", "HEAD")
    with pytest.raises(matrix.MatrixError):
        matrix.qualify(plan(sha), [document(sha)], root)


@pytest.mark.parametrize("action", ["append", "replay"])
def test_matrix_digests_are_computed_once_per_document(monkeypatch, candidate, action):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    value = document(sha)
    expected = matrix.digest(value)
    coverage = matrix.qualify(plan(sha), [value], root)
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    bound = matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    original = matrix.digest
    calls = []

    def counted(document):
        calls.append(document)
        return original(document)

    monkeypatch.setattr(matrix, "digest", counted)
    if action == "append":
        assert matrix.append_history(root, value, REFERENCE) == 2
        rows = json.loads(
            (root / "docs/capabilities/hardware-history.json").read_text()
        )["observations"]
        assert {row["provenance"]["source_sha256"] for row in rows} == {expected}
    else:
        directory = root / "docs/capabilities/releases"
        directory.mkdir()
        (directory / "v0.0.1.json").write_text(json.dumps(bound))
        projected = matrix.release_evidence(root, directory.parent)
        assert all(row["matrix_sha256"] == [expected] for row in projected.values())
    assert len(calls) == 1


@pytest.mark.parametrize("reader", ["qualify", "bind", "replay"])
def test_qualification_matching_cost_grows_with_input_rows(
    monkeypatch, candidate, reader
):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    reads = 0

    class CountedObservation(dict):
        def __getitem__(self, key):
            nonlocal reads
            if key in {"operation", "scenario"}:
                reads += 1
            return super().__getitem__(key)

    selected, observed = plan(sha), document(sha)
    requirement, observation = (
        selected["requirements"].pop(0),
        observed["observations"].pop(0),
    )
    outcome = observed["outcomes"].pop(0)
    for index in range(100):
        scenario = f"st1-inventory-{index}"
        selected["requirements"].append(dict(requirement, scenario=scenario))
        observed["observations"].append(
            CountedObservation(observation, scenario=scenario, id=f"st1-list-{index}")
        )
        observed["outcomes"].append(dict(outcome))
    coverage = {"format_version": 1, "plan": selected, "matrices": [observed]}
    git(root, "tag", "-a", "v0.0.1", "-m", "fixture", sha)
    directory = root / "docs/capabilities/releases"
    if reader == "replay":
        directory.mkdir()
        (directory / "v0.0.1.json").write_text(
            json.dumps(
                {
                    "format_version": 1,
                    "tag": "v0.0.1",
                    "reference": REFERENCE,
                    "coverage": coverage,
                }
            )
        )
        original_load = matrix.load

        def counted_load(path):
            loaded = original_load(path)
            rows = loaded["coverage"]["matrices"][0]["observations"]
            loaded["coverage"]["matrices"][0]["observations"] = [
                CountedObservation(row) for row in rows
            ]
            return loaded

        monkeypatch.setattr(matrix, "load", counted_load)
    reads = 0
    if reader == "qualify":
        assert matrix.qualify(selected, [observed], root)
    elif reader == "bind":
        assert matrix.bind_release(coverage, "v0.0.1", REFERENCE, root)
    else:
        assert matrix.release_evidence(root, directory.parent)
    assert reads < len(observed["observations"]) * 50


def test_required_assertions_must_hold_in_one_observation(monkeypatch, candidate):
    matrix = _matrix(monkeypatch)
    root, sha = candidate
    selected, observed = plan(sha), document(sha)
    selected["requirements"][0]["assertions"].append("systems-consistent")
    observed["observations"].append(
        dict(
            observed["observations"][0],
            id="st1-consistency",
            assertions=["systems-consistent"],
        )
    )
    observed["outcomes"].append(dict(observed["outcomes"][0]))
    with pytest.raises(matrix.MatrixError, match="postconditions"):
        matrix.qualify(selected, [observed], root)


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_st2_mixed_failures_preserve_independent_success(
    monkeypatch, candidate, ambiguous
):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.arms import network
    from live_test.observation import Assertion

    root, _ = candidate
    inventory_path = root / "docs/capabilities/operations.json"
    inventory = json.loads(inventory_path.read_text())
    inventory["operations"].extend(
        {"operation": operation}
        for operation in ("network.list_switches", "adapter.list")
    )
    inventory_path.write_text(json.dumps(inventory))
    git(root, "add", ".")
    git(root, "commit", "-qm", "network fixture inventory")
    sha = git(root, "rev-parse", "HEAD")
    fixed = datetime(2026, 11, 19, 12, 0, 0, 123456, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(tz):
            return fixed

    class Client:
        async def call_tool(self, tool, arguments):
            if (
                tool == "hmc_list_adapters"
                and arguments["adapter_type"] == "VirtualNICDedicated"
            ):
                raise RuntimeError("HTTP 403")
            return SimpleNamespace(
                data=[{"SwitchID": 1}] if tool == "hmc_list_virtual_switches" else []
            )

    monkeypatch.setattr(runner, "datetime", Clock)
    state = runner.RunState()
    state.artifacts.system_uuid = "system-uuid"
    await network.inventory_network(Client(), state)
    if ambiguous:
        state.record_verified(
            2,
            "hmc_list_adapters (extra)",
            operation="adapter.list",
            scenario=network.INVENTORY_SCENARIO,
            assertions=[Assertion("read-failed", False)],
            cleanup="not-required",
            data=[],
        )
    path = _write_recorded_state(root, sha, state, "round2")
    if ambiguous:
        with pytest.raises(matrix.MatrixError, match="exactly one"):
            matrix.generate_matrix(path, root)
    else:
        value = matrix.generate_matrix(path, root)
        assert [(row["operation"], row["result"]) for row in value["observations"]] == [
            ("network.list_switches", "passed"),
            ("adapter.list", "failed"),
        ]
        assert sum(row["status"] == "FAIL" for row in value["outcomes"]) == 2
        assert matrix.append_history(root, value, REFERENCE) == 1


# Recording subtasks can differ from dispatch numbers (e.g. dedicated's ST29).
_RELEASE_ROUTE = """\
round2 1 system.list system-list-non-empty
round2 1 system.get system-uuid-present
round2 1 lpar.list lpar-list-non-empty
round2 1 lpar.get lpar-uuid-present
round2 1 capacity.report boundary-system-reported
round2 1 vios.list vios-list-non-empty
round2 1 lpar.list_ownership test-partition-listed
round2 1 boot_order.read boot-order-names-partition
round2 1 lpar.get_state partition-state-returned
round2 1 lpar.list_refcodes partition-refcodes-returned
round2 4 lpar.get_description description-is-text
round2 10 lpar.set_description baseline-description-restored
round2 12 job.get job-identity-matches
round2 12 job.wait job-identity-matches
network 2 network.list_switches switch-ids-integral
network 9 adapter.add_network adapter-added
dedicated 29 pcie.list_sriov_adapters adapter-rows-parsed
dedicated 29 pcie.list_sriov_logical_ports ports-belong-to-adapter
sriov 25 sriov.assign_logical_port logical-port-configured
sriov 26 sriov.unassign_logical_port profile-ports-cleared
storage 3 storage.list_volume_groups groups-match-vios
storage 40 storage.create_disk volume-listed
storage 40 storage.map mapping-listed
storage 40 storage.detach_mapping mapping-absent
storage 40 storage.delete_disk volume-absent
vmedia 18 media.upload_iso upload-accepted
vmedia 18 media.list uploaded-media-listed
vmedia 19 media.mount mapping-listed
vmedia 19 media.unmount mapping-absent
vmedia 19 media.delete media-absent
vmedia 19 media.list_mappings mounted-media-listed
lpar-config 39 lpar.dlpar_mem small-change-read-back
lpar-config 39 lpar.dlpar_proc small-change-read-back
lpar-config 39 boot_order.set pending-boot-string-read-back
lpar-power 41 lpar.create ownership-stamped
lpar-power 41 lpar.power_on profile-activation-reached-firmware
lpar-power 41 lpar.power_off immediate-shutdown-not-activated
lpar-power 41 lpar.capture_console console-released
lpar-power 41 lpar.delete lpar-name-absent
logical-workflow 73 provision.lpar workflow-completed
logical-workflow 73 lpar.inspect reports-the-owned-mapping
logical-workflow 73 lpar.prepare_host_handoff hold-placed
logical-workflow 73 lpar.power started-with-the-change
logical-workflow 73 lpar.decommission resource-deleted
partition-profiles 46 lpar_profile.save_current fresh-profile-saved
lpar-netboot 77 lpar.power_on network-boot-started
"""


async def _record_release_media(monkeypatch, tmp_path, *, media=True, vioses=1):
    from dataclasses import replace

    from live_test import runner
    from test_live_vmedia_arm import TWO_VIOS, _make_arm, _run

    with monkeypatch.context() as patch:
        state, hmc = _make_arm(patch, tmp_path)
        iso = tmp_path / "install.iso"
        iso.write_bytes(b"iso")
        state.config = replace(state.config, iso_path=str(iso))
        state.group = "vmedia-core"
        if not media:
            hmc.media.clear()
        if vioses == 2:
            hmc.replies["hmc_list_vios"] = ("PASS", TWO_VIOS)
        before = hmc.snapshot()
        await _run(state, *runner.SUBTASK_GROUPS["vmedia-core"])
        assert hmc.snapshot() == before
        assert not [row["tool"] for row in state.results if row["status"] != "PASS"]
        return state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "field", "value"),
    [
        ("hmc_power_on_lpar", "JobID", "foreign-job"),
        ("hmc_power_off_lpar", "JobID", "power"),
        ("hmc_wait_for_job (power on)", "JobID", "foreign-job"),
        ("hmc_wait_for_job (power off)", "JobID", "foreign-job"),
        ("hmc_wait_for_job (power off)", "Status", "COMPLETED_WITH_ERROR"),
        ("hmc_get_lpar_state (activation)", "data", "Not Activated"),
        ("hmc_get_lpar_state (activation)", "data", None),
        ("hmc_wait_for_job (power on)", "JobID", None),
        ("hmc_power_on_lpar", "JobID", None),
        ("hmc_get_job", "JobID", None),
        ("hmc_get_job", "JobID", "foreign-job"),
        ("hmc_wait_for_job", "JobID", "foreign-job"),
        ("hmc_get_job", "Status", "COMPLETED_WITH_ERROR"),
        ("hmc_wait_for_job", "Status", "COMPLETED_WITH_ERROR"),
    ],
)
async def test_round2_projection_requires_same_original_job(
    monkeypatch, candidate, tool, field, value
):
    from test_live_round2_recovery import Round2Core, core_run

    matrix = _matrix(monkeypatch)
    root, sha = candidate
    state = await core_run(monkeypatch, Round2Core())
    row = next(row for row in state.results if row["tool"] == tool)
    if field == "data" and value is None:
        state.results.remove(row)
    elif field == "data":
        row["data"] = value
    else:
        job = row["data"].get("job", row["data"])
        job["Resource"][field] = value
        if value is None:
            job["link"] = "/unrelated/power"
    path = _write_recorded_state(root, sha, state, "round2-core")
    with pytest.raises(matrix.MatrixError, match="ST8"):
        matrix.generate_matrix(path, root)


@pytest.mark.asyncio
async def test_source_backed_release_route_qualifies_only_complete_generated_evidence(
    monkeypatch,
    candidate,
    boundary,  # noqa: F811 — pytest fixture
    lab,  # noqa: F811 — pytest fixture
):
    import asyncio

    matrix = _matrix(monkeypatch)
    from live_test import runner
    from live_test.observation import Assertion

    root, _ = candidate
    for name in (
        "docs/adr/0454-consumer-driven-release-verification.md",
        "docs/capabilities/operations.json",
    ):
        (root / name).write_bytes((ROOT / name).read_bytes())
    git(root, "add", "docs")
    git(root, "commit", "-qm", "Real core inventory")
    sha = git(root, "rev-parse", "HEAD")
    from test_live_lpar_config_arm import DedicatedHMC, _run_dedicated
    from test_live_lpar_power_arm import core_run as power_run
    from test_live_round2_recovery import Round2Core, core_run
    from test_pcie import collect_core_inventory

    sites = matrix.registry.discover_observation_sites()
    states = {"round2": await core_run(monkeypatch, Round2Core())}
    requirements = []
    for row in _RELEASE_ROUTE.splitlines():
        group, subtask, operation, assertion = row.split()
        if group not in states:
            states[group] = runner.RunState(group=group)
        scenario = sites[operation, int(subtask)]
        requirements.append(
            {"operation": operation, "scenario": scenario, "assertions": [assertion]}
        )
        if group in {
            "round2",
            "network",
            "dedicated",
            "lpar-power",
            "vmedia",
            "storage",
            "partition-profiles",
        } or int(subtask) in {
            10,
            12,
            39,
        }:
            continue
        tool = next(
            name
            for name, meta in runner.TOOL_SECURITY.items()
            if meta.operation == operation
        )
        states[group].record_verified(
            int(subtask),
            tool,
            operation=operation,
            scenario=scenario,
            assertions=[Assertion(assertion, True)],
            cleanup="passed",
            data={"private": "unfiltered"},
        )
    network = await asyncio.to_thread(
        script_run, lab, monkeypatch, "--core", candidate=root
    )
    states["dedicated"], _ = await collect_core_inventory()
    states["lpar-power"] = await power_run(monkeypatch)
    states["vmedia"] = await _record_release_media(monkeypatch, root.parent)
    states["lpar-config"] = await _run_dedicated(
        monkeypatch, DedicatedHMC(activated_dlpar_refused=False), drc=""
    )
    assert len({item["operation"] for item in requirements}) == 45
    selected = dict(plan(sha), arms=list(states), requirements=requirements)
    with pytest.raises(matrix.MatrixError):
        matrix.validate_plan(selected, root, sha)
    from test_live_running_guest import REQUIRED, attempt

    for item in requirements:
        if item["operation"] in {"lpar.dlpar_mem", "lpar.dlpar_proc"}:
            item["assertions"] = list(REQUIRED)
    assert len(requirements) == 46
    assert sum(len(row["assertions"]) for row in requirements) == 58
    guest = attempt(monkeypatch, root.parent, boundary, sha)
    await guest.preflight()
    assert await guest.run() == 0
    with pytest.raises(matrix.MatrixError):
        matrix.generate_matrix(guest.results, root)
    await guest.recover()
    storage = await _storage_route_matrix(monkeypatch, matrix, root, "storage-core")
    from test_live_partition_profiles_arm import release_profile_matrix

    profile = await release_profile_matrix(monkeypatch, matrix, root)
    matrices = [
        profile
        if group == "partition-profiles"
        else storage
        if group == "storage"
        else matrix.generate_matrix(
            guest.results
            if group == "lpar-config"
            else network
            if group == "network"
            else _write_recorded_state(root, sha, state, state.group),
            root,
        )
        for group, state in states.items()
    ]
    coverage = matrix.qualify(selected, matrices, root)
    assert coverage["matrices"] == matrices
    core = matrices[0]
    assert core["group"] == "round2-core"
    for field, value in (
        ("group", "round2"),
        ("outcomes", [row for row in core["outcomes"] if row["subtask"] != 8]),
        ("observations", core["observations"][:-1]),
    ):
        invalid = copy.deepcopy(matrices)
        invalid[0][field] = value
        with pytest.raises(matrix.MatrixError):
            matrix.qualify(selected, invalid, root)
    assert "unfiltered" not in json.dumps(coverage)

    for arm, group, reason in (
        ("network", "network", "full network"),
        ("dedicated", "dedicated", "full dedicated"),
        ("lpar-power", "lpar-power", "full lpar-power"),
        ("vmedia", "vmedia", "vmedia cannot"),
        ("vmedia", "vmedia-repository", "vmedia-repository cannot"),
        ("vmedia", "vmedia-boot", "vmedia-boot cannot"),
    ):
        full = copy.deepcopy(matrices)
        full[list(states).index(arm)]["group"] = group
        with pytest.raises(matrix.MatrixError, match=reason):
            matrix.qualify(selected, full, root)
    attach = copy.deepcopy(matrices)
    attach[list(states).index("storage")] = await _storage_route_matrix(
        monkeypatch, matrix, root, "storage-attach"
    )
    with pytest.raises(matrix.MatrixError, match="storage-attach cannot"):
        matrix.qualify(selected, attach, root)
    for field, value in (
        ("group", "partition-profiles"),
        ("outcomes", profile["outcomes"][:-1]),
        ("observations", profile["observations"][:-1]),
    ):
        invalid = copy.deepcopy(matrices)
        invalid[-2][field] = value
        with pytest.raises(matrix.MatrixError):
            matrix.qualify(selected, invalid, root)
    for arm, result in zip(selected["arms"], matrices, strict=True):
        matrix.check_group(selected, arm, result, root)
    _check_recovery_receipts(matrix, root, guest.results)
    _check_storage_requirements(matrix, root, selected, matrices)
    _check_storage_outcomes(matrix, root, selected, matrices)
    _check_guest_requirements(matrix, root, selected, matrices, guest.digest)
    standalone = matrices.copy()
    standalone[list(states).index("lpar-config")] = matrix.generate_matrix(
        _write_recorded_state(root, sha, states["lpar-config"], "lpar-config"), root
    )
    with pytest.raises(matrix.MatrixError):
        matrix.qualify(selected, standalone, root)
    refused = await _run_dedicated(
        monkeypatch, DedicatedHMC(activated_dlpar_refused=True), drc=""
    )
    rejected = matrices.copy()
    rejected[list(states).index("lpar-config")] = matrix.generate_matrix(
        _write_recorded_state(root, sha, refused, "lpar-config"),
        root,
    )
    with pytest.raises(matrix.MatrixError, match="failed/skipped"):
        matrix.qualify(selected, rejected, root)

    _check_profile_and_netboot_requirements(matrix, root, selected, matrices)


def _check_recovery_receipts(matrix, root, guest):
    preflight = guest.with_name("preflight.json")
    original = preflight.read_bytes()
    preflight.write_bytes(b"{}")
    with pytest.raises(matrix.MatrixError):
        matrix.generate_matrix(guest, root)
    preflight.write_bytes(original)
    profile = root.parent / matrix.profiles.CORE_RESULT
    guest_receipt = guest.with_name("recovery.json")
    profile_receipt = profile.with_name(matrix.profile_evidence.RECEIPT)
    originals = guest_receipt.read_bytes(), profile_receipt.read_bytes()
    for result, receipt, other in (
        (guest, guest_receipt, originals[1]),
        (profile, profile_receipt, originals[0]),
    ):
        original = receipt.read_bytes()
        receipt.write_bytes(other)
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(result, root)
        receipt.rename(receipt.with_suffix(".saved"))
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(result, root)
        receipt.with_suffix(".saved").rename(receipt)
        receipt.write_bytes(original)
        matrix.generate_matrix(result, root)


def _check_guest_requirements(matrix, root, selected, matrices, digest):
    requirements = selected["requirements"]
    sha = selected["candidate"]
    guest_index = selected["arms"].index("lpar-config")
    guest_matrix = matrices[guest_index]
    assert "source-R1" not in json.dumps(guest_matrix)
    assert digest not in json.dumps(guest_matrix)
    for operation in ("lpar.dlpar_mem", "lpar.dlpar_proc", "boot_order.set"):
        row = next(item for item in requirements if item["operation"] == operation)
        for assertion in row["assertions"]:
            weaker = copy.deepcopy(selected)
            weaker["requirements"][requirements.index(row)]["assertions"].remove(
                assertion
            )
            with pytest.raises(matrix.MatrixError):
                matrix.validate_plan(weaker, root, sha)
            altered = copy.deepcopy(matrices)
            proof = next(
                item
                for item in altered[guest_index]["observations"]
                if item["operation"] == operation
            )
            proof["assertions"].remove(assertion)
            with pytest.raises(matrix.MatrixError):
                matrix.qualify(selected, altered, root)


def _check_profile_and_netboot_requirements(matrix, root, selected, matrices):
    sha = selected["candidate"]
    for index in (-1, -2):
        for key, value in (
            ("assertions", ["original-baseline-restored"]),
            ("scenario", "st41-power"),
            ("id", "st41-hmc-power-on-lpar"),
            ("cleanup", "not-required"),
        ):
            altered = copy.deepcopy(matrices)
            altered[index]["observations"][-2 if index == -2 else 0][key] = value
            with pytest.raises(matrix.MatrixError):
                matrix.qualify(selected, altered, root)
        for key, value in (("tested_commit", "b" * 40), ("partial", True)):
            altered = copy.deepcopy(matrices)
            altered[index][key] = value
            with pytest.raises(matrix.MatrixError):
                matrix.qualify(selected, altered, root)
        weaker = copy.deepcopy(selected)
        weaker["requirements"][index]["assertions"] = ["original-baseline-restored"]
        with pytest.raises(matrix.MatrixError):
            matrix.validate_plan(weaker, root, sha)
    matrices[-1]["group"], matrices[-2]["group"] = (
        matrices[-2]["group"],
        matrices[-1]["group"],
    )
    with pytest.raises(matrix.MatrixError):
        matrix.qualify(selected, matrices, root)


def _empty(_arguments, _index):
    return {"capability": "available", "items": []}


def _dedicated_mode_only(_arguments, _index):
    return {
        "capability": "available",
        "items": [{"adapter_id": None, "mode": "dedicated"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        {"hmc_list_sriov_adapters": _empty},
        {"hmc_list_sriov_adapters": _dedicated_mode_only},
        {"hmc_list_sriov_physical_ports": _empty},
        {"hmc_list_sriov_logical_ports": _empty},
        {
            "hmc_list_sriov_logical_ports": lambda _k, _n: {
                "capability": "available",
                "items": [
                    {
                        "adapter_id": "1",
                        "physical_port_id": "7",
                        "capacity_percent": "2.0",
                        "maximum_capacity_percent": "100.0",
                    }
                ],
            }
        },
        {"hmc_list_io_slots": _empty},
        {"hmc_run_command": _empty},
        {"hmc_list_vnics": _empty},
    ],
)
async def test_core_inventory_matrix_refuses_a_skipped_or_failed_read(
    monkeypatch, candidate, fault
):
    from test_pcie import collect_core_inventory

    matrix = _matrix(monkeypatch)
    root, sha = candidate
    state, _ = await collect_core_inventory(fault)
    path = _write_recorded_state(root, sha, state, state.group)
    with pytest.raises(matrix.MatrixError, match="dedicated-core"):
        matrix.generate_matrix(path, root)


@pytest.mark.asyncio
async def test_core_inventory_matrix_is_exact_and_allows_only_an_absent_vnic(
    monkeypatch, candidate
):
    from test_pcie import collect_core_inventory

    matrix = _matrix(monkeypatch)
    root, sha = candidate
    state, _ = await collect_core_inventory()
    value = matrix.generate_matrix(
        _write_recorded_state(root, sha, state, state.group), root
    )
    assert len(value["observations"]) == len(value["outcomes"]) == 6
    for row in value["observations"]:
        for assertion in row["assertions"]:
            altered = copy.deepcopy(value)
            altered["observations"][value["observations"].index(row)][
                "assertions"
            ].remove(assertion)
            with pytest.raises(matrix.MatrixError):
                matrix.validate_matrix(altered)

    state, _ = await collect_core_inventory({"hmc_run_command": lambda _k, _n: ""})
    path = _write_recorded_state(root, sha, state, state.group)
    assert len(matrix.generate_matrix(path, root)["observations"]) == 5
    document = json.loads(path.read_text())
    document["results"][-1]["tool"] = "hmc_list_vnics"
    path.write_text(json.dumps(document))
    with pytest.raises(matrix.MatrixError, match="vNIC"):
        matrix.generate_matrix(path, root)


@pytest.mark.asyncio
async def test_core_power_matrix_is_exact(monkeypatch, candidate):
    from test_live_lpar_power_arm import core_run

    matrix = _matrix(monkeypatch)
    root, sha = candidate
    state = await core_run(monkeypatch)
    value = matrix.generate_matrix(
        _write_recorded_state(root, sha, state, state.group), root
    )
    assert (len(value["outcomes"]), len(value["observations"])) == (30, 6)
    _refuse_every_change(matrix, value)


def test_core_network_matrix_is_exact(monkeypatch, candidate, lab):  # noqa: F811
    matrix = _matrix(monkeypatch)
    root, _ = candidate
    path = script_run(lab, monkeypatch, "--core", candidate=root)
    saved = path.read_text()
    value = matrix.generate_matrix(path, root)
    # The mocked HMC has no bridge, shared adapter, Fibre Channel port or label.
    assert (len(value["outcomes"]), len(value["observations"])) == (54, 7)
    private = [value for value in APPROVED.values() if isinstance(value, str)]
    assert not any(name in json.dumps(value) for name in private)
    _refuse_every_change(matrix, value)

    def refuse(change, reason):
        document = json.loads(saved)
        change(document)
        path.write_text(json.dumps(document))
        with pytest.raises(matrix.MatrixError, match=reason) as refused:
            matrix.generate_matrix(path, root)
        assert not any(name in str(refused.value) for name in private)

    def retarget(**changes):
        text = json.dumps(APPROVED | changes)
        return lambda doc: doc["config"].update(network_target_json=text)

    def hold(**changes):
        return lambda doc: doc["artifacts"].update(changes)

    def relabel(tool, /, **changes):
        def change(document):
            row = next(r for r in document["results"] if r["tool"].startswith(tool))
            row.update(changes)

        return change

    target = "do not show their approved target"
    for key in ("hmc_uuid", "system_uuid", "partition_uuid"):
        refuse(retarget(**{key: "99999999-9999-4999-8999-999999999999"}), target)
    for key in ("system_name", "partition_name"):
        refuse(retarget(**{key: "other"}), target)
    refuse(retarget(switch_id=7), target)
    refuse(lambda doc: doc["config"].update(network_target_json=""), target)
    refuse(lambda doc: doc.pop("artifacts"), target)
    refuse(relabel("hmc_get_console_info", data=None), target)
    refuse(relabel("hmc_get_console_info", tool="hmc_get_console_info"), target)
    refuse(retarget(vlan_id=3151), "another VLAN")
    refuse(hold(test_vlan_id=3151), "another VLAN")
    refuse(hold(test_vswitch_id=0), "another VLAN")
    refuse(hold(test_network_uuid="left"), "left a test network")
    empty = "hmc_list_sea_adapters"
    refuse(relabel(empty, tool=empty), "neither proved nor empty")
    refuse(relabel(empty, data=["row"]), "neither proved nor empty")

    path.write_text(saved)
    sidecar = path.with_name("test-results-network-core-observations.json")
    sidecar.unlink()
    with pytest.raises(matrix.MatrixError):
        matrix.generate_matrix(path, root)
    path.unlink()
    with pytest.raises((matrix.MatrixError, OSError)):
        matrix.generate_matrix(path, root)


@pytest.mark.asyncio
async def test_core_media_matrix_is_exact(monkeypatch, candidate):
    from test_live_vmedia_arm import _make_arm, _run

    matrix = _matrix(monkeypatch)
    root, sha = candidate
    record = functools.partial(_record_release_media, monkeypatch, root.parent)

    def write(state):
        return _write_recorded_state(root, sha, state, "vmedia-core")

    assert matrix.generate_matrix(write(await record(vioses=2)), root)
    state = await record()
    value = matrix.generate_matrix(write(state), root)
    assert (len(value["outcomes"]), len(value["observations"])) == (42, 9)
    # ST16 reads each volume group, so one more or one fewer of those is the system's shape.
    reads = [
        index
        for index, row in enumerate(value["outcomes"])
        if (row["subtask"], row["operation"]) == (16, "media.get_repository")
    ]
    _refuse_every_change(matrix, value, variable=reads)

    # An empty repository leaves no entry to observe, and a row that says so.
    path = write(await record(media=False))
    assert len(matrix.generate_matrix(path, root)["observations"]) == 8
    document = json.loads(path.read_text())
    (empty,) = [r for r in document["results"] if r["tool"].endswith("(empty)")]
    empty["tool"] = "hmc_list_optical_media"
    path.write_text(json.dumps(document))
    with pytest.raises(matrix.MatrixError, match="media listing"):
        matrix.generate_matrix(path, root)

    # A full run under the release label, with its extra subtask 16 row.
    config = state.config
    state, _ = _make_arm(monkeypatch, root.parent)
    state.config = config
    await _run(state, 16, 18, 19)
    with pytest.raises(matrix.MatrixError, match="vmedia-core"):
        matrix.generate_matrix(write(state), root)


_LISTINGS_THAT_CAN_BE_EMPTY = {
    "st19-hmc-list-optical-media",
    "st2-hmc-list-virtual-networks",
    "st2-hmc-list-adapters",
}


def _refuse_every_change(matrix, value, variable=()):
    altered = []
    for index, row in enumerate(value["outcomes"]):
        for change in ("SKIP", "FAIL", "missing", "repeated"):
            if index in variable and change in ("missing", "repeated"):
                continue
            other = copy.deepcopy(value)
            if change == "missing":
                del other["outcomes"][index]
            elif change == "repeated":
                other["outcomes"].insert(index, dict(row))
            else:
                other["outcomes"][index]["status"] = change
            altered.append(other)
    for index, row in enumerate(value["observations"]):
        for assertion in row["assertions"]:
            other = copy.deepcopy(value)
            other["observations"][index]["assertions"].remove(assertion)
            altered.append(other)
        cleanup = {"passed": "not-required", "not-required": "passed"}[row["cleanup"]]
        for field, change in (("cleanup", cleanup), ("scenario", "st41-other")):
            other = copy.deepcopy(value)
            other["observations"][index][field] = change
            altered.append(other)
        if row["id"] in _LISTINGS_THAT_CAN_BE_EMPTY:
            continue  # Only the row labels tell whether it may be absent.
        other = copy.deepcopy(value)
        del other["observations"][index]
        altered.append(other)
    for other in altered:
        with pytest.raises(matrix.MatrixError):
            matrix.validate_matrix(other)


async def _storage_route_matrix(
    monkeypatch, matrix, root, group, check=None, *, multiple=False
):
    """Run a route and return its matrix; *check* gets the files while it is patched."""
    import asyncio

    import live_test_evidence
    from test_live_storage_arm import core_attempt

    with monkeypatch.context() as patch:
        patch.setattr(matrix, "ROOT", root)
        hmc, path, run, recover = core_attempt(patch, root.parent, root, group)
        hmc.second_vios = multiple
        before = hmc.snapshot()
        assert await asyncio.to_thread(run) == 0
        assert hmc.snapshot() == before
        assert await asyncio.to_thread(recover) == 0
        assert any("lsvg -lv" in str(args) for _, args in hmc.calls)
        assert any("lshwres" in str(args) for _, args in hmc.calls)
        assert live_test_evidence.main([str(path)]) == 0
        value = matrix.generate_matrix(path, root)
        assert value["group"] == group
        assert {row["subtask"] for row in value["outcomes"]} == {0, 3, 40}
        assert not any(
            "hpvg12345678" in json.dumps(row) for row in value["observations"]
        )
        if check is not None:
            await check(path, recover, hmc, value)
        return value


@pytest.mark.asyncio
@pytest.mark.parametrize("group", ["storage-core", "storage-attach"])
async def test_a_storage_route_matrix_is_exact(monkeypatch, candidate, group):
    matrix = _matrix(monkeypatch)
    root, _ = candidate
    other = {"storage-core": "storage-attach", "storage-attach": "storage-core"}[group]

    async def check(path, recover, vios, value):
        for operation in ("storage.extend_disk", "storage.create_disk"):
            altered = copy.deepcopy(value)
            altered["outcomes"].insert(
                0, {"operation": operation, "subtask": 0, "status": "PASS"}
            )
            with pytest.raises(matrix.MatrixError, match=f"{group} activity"):
                matrix.validate_matrix(altered)
        with pytest.raises(matrix.MatrixError, match=other):
            matrix.validate_matrix(value | {"group": other})
        proofs = {proof[0] for proof in matrix._ROUTE_PROOFS[group].values()}
        needed = value | {
            "observations": [r for r in value["observations"] if r["id"] in proofs]
        }
        assert len(needed["observations"]) == len(proofs)
        shared = [i for i, r in enumerate(value["outcomes"]) if r["subtask"] != 40]
        _refuse_every_change(matrix, needed, variable=shared)
        foreign = value["observations"][-1] | {"id": "st40-other-detach"}
        foreign["operation"] = "storage.detach_mapping"
        with pytest.raises(matrix.MatrixError, match="foreign disk proofs"):
            matrix.validate_matrix(
                value | {"observations": [*value["observations"], foreign]}
            )
        _reject_changed_rows(matrix, root, path, other)
        await _reject_foreign_label(matrix, root, path, recover)
        await _reject_duplicate_fields(matrix, root, path, recover, vios)
        await _reject_core_conflicts(matrix, root, path, recover)

    await _storage_route_matrix(monkeypatch, matrix, root, group, check)


@pytest.mark.asyncio
async def test_storage_targets_rechecked_before_projection(monkeypatch, candidate):
    from test_live_storage_arm import LPAR_UUID, OTHER_CLIENT, VIOS

    matrix = _matrix(monkeypatch)
    root, _ = candidate

    async def check(path, _recover, _hmc, value):
        assert VIOS.lower() not in json.dumps(value).lower()
        document = json.loads(path.read_text())
        saved = document["artifacts"]
        baseline = saved["lp3_baseline"]
        vioses = next(
            r for r in document["results"] if r["tool"] == "hmc_list_vios (baseline)"
        )
        vioses["data"]["entries"].reverse()
        saved["vios_uuid"] = VIOS.lower()
        path.write_text(json.dumps(document))
        assert matrix.generate_matrix(path, root) == value

        def refuse(record, key, replacement):
            with monkeypatch.context() as patch:
                patch.setitem(record, key, replacement)
                path.write_text(json.dumps(document))
                with pytest.raises(matrix.MatrixError, match="incomplete storage-core"):
                    matrix.generate_matrix(path, root)

        refuse(saved, "system_uuid", OTHER_CLIENT)
        refuse(saved, "vios_partition_id", True)
        refuse(saved, "vios_uuid", OTHER_CLIENT)
        refuse(saved, "lp3_uuid", VIOS)
        refuse(baseline, "lpars", {"UUID": LPAR_UUID, "uuid": VIOS})
        refuse(document, "results", [r for r in document["results"] if r is not vioses])
        refuse(vioses["data"]["entries"][0], "ManagedSystem", {"UUID": OTHER_CLIENT})
        assert "unrelated partition details" not in path.read_text()
        refuse(baseline, "storage_lpars", None)
        refuse(baseline, "storage_system", None)
        refuse(baseline["storage_system"]["Resource"], "SystemName", "another-system")
        refuse(vioses, "tool", "hmc_list_vios (unrelated)")
        refuse(document, "results", [vioses, *document["results"]])
        readings = baseline["storage_groups"]
        assert len(readings) == 2
        refuse(baseline, "storage_groups", readings[1:])
        refuse(readings[0], "vios", VIOS)
        refuse(readings[0], "groups", readings[1]["groups"])
        refuse(readings[0], "groups", None)
        refuse(readings[0], "groups", [{"name": ""}])
        refuse(readings[0], "groups", [{"name": "rootvg"}] * 2)
        refuse(readings[0], "groups", [{"name": "rootvg", "GroupName": "unexpected"}])
        refuse(readings[1], "groups", [])
        path.write_text(json.dumps(document))

    await _storage_route_matrix(
        monkeypatch, matrix, root, "storage-core", check, multiple=True
    )


@pytest.mark.asyncio
async def test_a_two_cycle_storage_file_supplies_no_matrix(monkeypatch, candidate):
    import asyncio

    from test_live_storage_arm import two_cycle_attempt

    matrix = _matrix(monkeypatch)
    root, _ = candidate
    # The run starts its own event loop.
    _, path, _ = await asyncio.to_thread(
        two_cycle_attempt, monkeypatch, root.parent, root
    )
    with pytest.raises(matrix.MatrixError, match="incomplete storage-core"):
        matrix.generate_matrix(path, root)


def _reject_changed_rows(matrix, root, path, other):
    from test_live_storage_arm import changed_disk_rows

    original = path.read_text()
    document = json.loads(original)
    foreign = document["results"][-1] | {
        "tool": next(
            label
            for label in matrix.disks.DISK_ROWS[other]
            if label.endswith(" (run disk)")
        ),
        "result": "observed",
    }
    for rows in changed_disk_rows(document, foreign):
        path.write_text(json.dumps(document | {"results": rows}))
        with pytest.raises(matrix.MatrixError, match="conflicting|incomplete"):
            matrix.generate_matrix(path, root)
    path.write_text(original)


async def _reject_foreign_label(matrix, root, path, recover):
    import asyncio

    import live_test_evidence

    original = path.read_text()
    document = json.loads(original)
    detach = next(
        row
        for row in document["results"]
        if row["tool"].startswith("hmc_detach_storage_mapping (")
    )
    labels = {"run disk": "attach cleanup", "attach cleanup": "run disk"}
    label = detach["tool"].split(" (")[1].rstrip(")")
    detach["tool"] = f"hmc_detach_storage_mapping ({labels[label]})"
    path.write_text(json.dumps(document))
    assert await asyncio.to_thread(recover) == 2
    assert live_test_evidence.main([str(path)]) == 1
    with pytest.raises(matrix.MatrixError):
        matrix.generate_matrix(path, root)
    path.write_text(original)


async def _reject_duplicate_fields(matrix, root, path, recover, hmc):  # noqa: F811
    import asyncio

    import live_test_evidence
    from live_test import evidence

    for target, field, conflict in (
        (path, "group", "storage"),
        (path, "subtasks", [0, 3, 40, 42]),
        (
            evidence.observations_path(str(path)),
            "operation",
            "storage.create_volume_group",
        ),
    ):
        original = target.read_text()
        key = f'"{field}":'
        assert key in original
        target.write_text(
            original.replace(key, f"{key} {json.dumps(conflict)}, {key}", 1)
        )
        assert await asyncio.to_thread(recover) == 2
        assert any("lsvg -lv" in str(args) for _, args in hmc.calls)
        assert live_test_evidence.main([str(path)]) == 1
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(path, root)
        target.write_text(original)


async def _reject_core_conflicts(matrix, root, path, recover):
    import asyncio

    import live_test_evidence
    from live_test import evidence

    original = json.loads(path.read_text())
    sidecar = evidence.observations_path(str(path))
    observations = json.loads(sidecar.read_text())
    assert path.stat().st_mode & 0o777 == sidecar.stat().st_mode & 0o777 == 0o600

    cleaned = {"storage.create_disk", "storage.attach_disk"}

    async def reject(document, *, check_recovery=True):
        path.write_text(json.dumps(document))
        if check_recovery:
            assert await asyncio.to_thread(recover) == 2
        assert live_test_evidence.main([str(path)]) == 1
        with pytest.raises(matrix.MatrixError):
            matrix.generate_matrix(path, root)

    for block, field, value in (
        ("config", "vdisk_volume_group_name", "other-group"),
        ("artifacts", "vdisk_vg_name", None),
        ("artifacts", "st42_checkpoint", {"group": "vg-lifecycle"}),
        ("run", "subtasks", [False, 3, 40]),
        ("run", "group", "storage"),
    ):
        doc = copy.deepcopy(original)
        doc[block][field] = value
        await reject(doc)
    for tool in (
        "hmc_create_volume_group",
        "hmc_extend_virtual_disk",
        "hmc_create_virtual_disk (create)",
    ):
        doc = copy.deepcopy(original)
        doc["results"][0]["tool"] = tool
        await reject(doc)

    doc = copy.deepcopy(original)
    doc["results"][-1]["subtask"] = 42
    await reject(doc)
    doc = copy.deepcopy(original)
    check = next(r for r in doc["results"] if r["tool"] == "hmc_run_command (client)")
    check["data"] = check["data"][:-1] + "0"
    await reject(doc, check_recovery=False)

    extra = {
        "operation": "storage.create_volume_group",
        "observation": {"id": "st42-hmc-create-volume-group"},
    }
    sidecar.write_text(json.dumps([*observations, extra]))
    await reject(original)
    sidecar.write_text(
        json.dumps([r for r in observations if r["operation"] not in cleaned])
    )
    await reject(original, check_recovery=False)


def _check_storage_outcomes(matrix, root, selected, matrices):
    for fault in (
        "deduplicate",
        "storage.detach_mapping",
        "storage.delete_disk",
        "command.run",
    ):
        altered = copy.deepcopy(matrices)
        arm = altered[selected["arms"].index("storage")]
        rows = arm["outcomes"]
        if fault == "deduplicate":
            arm["outcomes"] = list(
                {(r["subtask"], r["operation"]): r for r in rows}.values()
            )
        else:
            matches = [
                i
                for i, r in enumerate(rows)
                if r["subtask"] == 40 and r["operation"] == fault
            ]
            for index in reversed(
                matches[1:] if fault == "command.run" else matches[-1:]
            ):
                rows.pop(index)
        with pytest.raises(matrix.MatrixError, match="storage-core"):
            matrix.qualify(selected, altered, root)


def _check_storage_requirements(matrix, root, selected, matrices):
    for fault in ("full", "foreign", "missing", "cleanup", "guard"):
        altered = copy.deepcopy(matrices)
        arm = altered[selected["arms"].index("storage")]
        if fault == "full":
            arm["group"] = "storage"
        elif fault == "foreign":
            arm["outcomes"].append(
                {
                    "operation": "storage.create_volume_group",
                    "subtask": 40,
                    "status": "PASS",
                }
            )
        elif fault == "guard":
            delete = next(
                r
                for r in arm["observations"]
                if r["operation"] == "storage.delete_disk"
            )
            delete["assertions"].remove("refused-while-mapped")
        else:
            create = next(
                r
                for r in arm["observations"]
                if r["operation"] == "storage.create_disk"
            )
            if fault == "missing":
                arm["observations"].remove(create)
            else:
                create["cleanup"] = "not-required"
        with pytest.raises(matrix.MatrixError):
            matrix.qualify(selected, altered, root)


def _damage_profile_run(document, service, fault, sidecar, observed):
    from test_live_partition_profiles_arm import F, fresh_xml

    if fault == "job":
        service.terminal_xml = fresh_xml("wrong")
    elif fault == "baseline":
        service.etags[F] = "foreign"
    elif fault == "sidecar":
        sidecar.write_bytes(observed + b" ")
    else:
        _damage_saved_profile(document, fault)


_OTHER_UUID = "88888888-8888-4888-8888-888888888888"
_PROFILE_SELECTOR_FAULTS = {
    "target_uuid": {"partition_profile_target": _OTHER_UUID},
    "target_name": {"partition_profile_target": "other"},
    "system_uuid": {"system_name": _OTHER_UUID},
    "system_name": {"system_name": "other"},
    "kind": {"partition_profile_kind": "VirtualIOServer"},
}


def _damage_saved_profile(document, fault):
    from test_live_partition_profiles_arm import arm

    journal = document["artifacts"]["partition_profile_lifecycle"]
    if fault == "foreign":
        document["artifacts"]["st42_attempt"] = "foreign"
    elif fault == "group":
        document["run"]["group"] = "profiles"
    elif fault == "selection":
        journal["group"] = arm.GROUP
    elif fault == "activity":
        document["results"].pop()
    elif fault.startswith("original_"):
        _damage_profile_baseline(journal, fault)
    elif fault == "partial":
        document["run"]["partial"] = True
    else:
        _damage_saved_identity(document, fault)


def _damage_profile_baseline(journal, fault):
    before = journal["before"]
    if fault == "original_document":
        del before["profiles"][0]["raw"]
    elif fault == "original_identity":
        before["profiles"][0]["raw"] = journal["created"]["raw"]
    elif fault == "original_inner":
        _damage_profile_xml(before["profiles"][0], fault)
    elif fault == "original_system":
        before["system_name"] = " "
    elif fault == "original_default":
        del before["resource"]["DefaultProfileName"]
    else:
        before["resource"]["LastActivatedProfile"] = "unknown"


def _damage_profile_xml(row, fault):
    import xml.etree.ElementTree as ET

    from lpar.test_partition_profiles import field

    from hmcpctl.documents.partition_profile import _parse_profile_document

    root, profile = _parse_profile_document(row["raw"])
    if fault == "original_inner":
        field(profile, "Metadata/Atom/AtomID").text = _OTHER_UUID
    elif fault == "mixed_setting":
        setting = field(profile, "SettingID")
        ET.SubElement(setting, setting.tag).text = "other"
    else:
        atom = field(profile, "Metadata/Atom")
        atom.remove(field(atom, "AtomCreated"))
    row["raw"] = ET.tostring(root, encoding="unicode")


def _damage_saved_identity(document, fault):
    journal = document["artifacts"]["partition_profile_lifecycle"]
    if fault in _PROFILE_SELECTOR_FAULTS:
        document["config"].update(_PROFILE_SELECTOR_FAULTS[fault])
    elif fault == "owner":
        journal["before"]["resource"]["Description"] = ""
    elif fault in {"mixed_setting", "missing_created"}:
        _damage_profile_xml(journal["created"], fault)
    elif fault == "missing_document":
        del journal["created"]["raw"]
    elif fault == "list":
        profiles = document["results"][0]["data"]["profiles"]
        profiles.append(profiles[0])
    elif fault == "read":
        del document["results"][1]["data"]
    elif fault == "stale":
        document["results"][1]["data"]["etag"] = "foreign"
    else:
        assert fault == "readback"
        journal["created"]["setting_id"] = "different"


@pytest.mark.parametrize(
    "fault",
    [
        "list",
        "read",
        "stale",
        "foreign",
        "job",
        "baseline",
        "group",
        "selection",
        "activity",
        "partial",
        "readback",
        "original_document",
        "original_identity",
        "original_system",
        "original_inner",
        "original_default",
        "original_current",
        "missing_document",
        "missing_created",
        "mixed_setting",
        "target_uuid",
        "target_name",
        "system_uuid",
        "system_name",
        "kind",
        "owner",
        "sidecar",
    ],
)
def test_first_failed_recovery_stays_held(monkeypatch, tmp_path, fault, candidate):
    hardware_matrix = _matrix(monkeypatch)
    from live_test import evidence
    from test_live_partition_profiles_arm import F, wrapper_run

    root, _ = candidate
    service, path, run, recover = wrapper_run(monkeypatch, tmp_path, root)
    assert run() == 0
    raw = path.read_bytes()
    sidecar = evidence.observations_path(str(path))
    observed = sidecar.read_bytes()
    original = service.terminal_xml
    document = json.loads(raw)
    _damage_profile_run(document, service, fault, sidecar, observed)
    if document != json.loads(raw):
        path.write_text(json.dumps(document))
    service.hmc.reset_mock()
    assert recover() == 2
    if fault not in {"job", "baseline"}:
        assert not service.hmc.mock_calls
    path.write_bytes(raw)
    sidecar.write_bytes(observed)
    service.terminal_xml = original
    service.etags[F] = "e1"
    assert recover() == 2
    with pytest.raises(hardware_matrix.MatrixError):
        hardware_matrix.generate_matrix(path, root)


def _deny_profile_writes(patch):
    original_open = os.open
    original_path_open = Path.open

    def read_only(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC):
            raise OSError("read-only storage")
        return original_open(path, flags, *args, **kwargs)

    def read_only_path(path, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            raise OSError("read-only storage")
        return original_path_open(path, mode, *args, **kwargs)

    patch.setattr(os, "open", read_only)
    patch.setattr(Path, "open", read_only_path)


def _fail_profile_sync(patch, fault, path, receipt):
    sync = os.fsync
    failures = []

    def fail_after_replace(fd):
        if not stat.S_ISDIR(os.fstat(fd).st_mode) or not path.exists():
            return sync(fd)
        if fault == "receipt":
            complete = receipt.exists() and "results" in json.loads(receipt.read_text())
        else:
            complete = json.loads(path.read_text())["run"]["partial"] is False
        if complete:
            failures.append(fd)
            _deny_profile_writes(patch)
            raise OSError("directory sync failed after replacement")
        sync(fd)

    patch.setattr(os, "fsync", fail_after_replace)
    return failures


@pytest.mark.parametrize("fault", ["report", "receipt", "standalone"])
def test_failed_profile_receipt_sync(monkeypatch, tmp_path, candidate, fault):
    hardware_matrix = _matrix(monkeypatch)
    import live_test_evidence
    from live_test import profile_evidence
    from test_live_partition_profiles_arm import wrapper_run

    root, _ = candidate
    monkeypatch.setattr(hardware_matrix, "ROOT", root)
    kind = "LogicalPartition" if fault == "standalone" else None
    service, path, run, recover = wrapper_run(monkeypatch, tmp_path, root, kind)
    receipt = path.with_name(profile_evidence.RECEIPT)
    if fault == "receipt":
        assert run() == 0
    with monkeypatch.context() as patch:
        failures = _fail_profile_sync(patch, fault, path, receipt)
        if fault == "receipt":
            assert recover() == 2
        else:
            assert run() == 1
    assert failures
    service.hmc.reset_mock()
    assert recover() == 2
    assert not service.hmc.mock_calls
    pending = path.with_name(path.stem + "-st46-pending.json")
    assert json.loads(pending.read_text()) == {"held": True}
    assert json.loads(path.read_text())["run"]["partial"] is False
    with pytest.raises(hardware_matrix.MatrixError):
        hardware_matrix.generate_matrix(path, root)
    assert live_test_evidence.main([str(path)]) == 1


@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
def test_standalone_proof(monkeypatch, tmp_path, kind, candidate):
    _matrix(monkeypatch)
    from test_live_partition_profiles_arm import wrapper_run

    root, _ = candidate
    service, path, run, recover = wrapper_run(monkeypatch, tmp_path, root, kind)
    monkeypatch.delenv("HMC_SCHEMA_VERSION")
    assert run() == 0
    assert len(service.jobs) == 4
    assert recover() == 0
    document = json.loads(path.read_bytes())
    document["results"][2]["data"] = {}
    path.write_text(json.dumps(document))
    assert recover() == 2


@pytest.fixture
def release_plan(monkeypatch, candidate):
    from test_live_running_guest import REQUIRED

    matrix = _matrix(monkeypatch)
    root, _ = candidate
    for name in (matrix.CORE_SOURCE, "docs/capabilities/operations.json"):
        (root / name).write_bytes((ROOT / name).read_bytes())
    git(root, "add", "docs")
    git(root, "commit", "-qm", "Full release core")
    (root / ".git/info/exclude").write_text("test-results-*.json\n")
    sha = git(root, "rev-parse", "HEAD")
    sites = matrix.registry.discover_observation_sites()
    arms, requirements = [], []
    for line in _RELEASE_ROUTE.splitlines():
        arm, task, operation, assertion = line.split()
        if arm not in arms:
            arms.append(arm)
        requirements.append(
            {
                "operation": operation,
                "scenario": sites[operation, int(task)],
                "assertions": list(REQUIRED)
                if operation.startswith("lpar.dlpar_")
                else [assertion],
            }
        )
    return root, dict(plan(sha), arms=arms, requirements=requirements)


def _group_report(root, selected, failures=0, group="sriov"):
    import asyncio
    from dataclasses import asdict

    from live_test import runner
    from live_test.observation import Assertion
    from test_pcie import collect_core_inventory

    state = runner.RunState(group=group)
    for line, item in zip(
        _RELEASE_ROUTE.splitlines(), selected["requirements"], strict=True
    ):
        arm, task, *_ = line.split()
        if arm != group or group == "dedicated":
            continue
        tool = next(
            name
            for name, meta in runner.TOOL_SECURITY.items()
            if meta.operation == item["operation"]
        )
        state.record_verified(
            int(task),
            tool,
            operation=item["operation"],
            scenario=item["scenario"],
            assertions=[Assertion(item["assertions"][0], True)],
            cleanup="passed",
            data={},
        )
    if group == "dedicated":
        state, _ = asyncio.run(collect_core_inventory())
        group = state.group
    for i in range(failures):
        state.record(
            9,
            "diagnostic",
            "FAIL",
            {},
            "service unavailable" if i == 0 else "unmet: readback",
        )
    result = _write_recorded_state(root, selected["candidate"], state, group)
    report = json.loads(result.read_bytes())
    report.update(
        config=asdict(state.config),
        hmc={
            "host": "hmc.example.test",
            "user": "test",
            "port": 443,
            "verify_ssl": True,
        },
    )
    original = root / f"test-results-{group}.json"
    original.write_text(json.dumps(report))
    original.with_name(f"test-results-{group}-observations.json").write_bytes(
        result.with_name("recorded-observations.json").read_bytes()
    )
    return original


def test_group_requirements(monkeypatch, release_plan):
    matrix = _matrix(monkeypatch)
    assert hasattr(matrix, "check_group")
    root, selected = release_plan
    result = matrix.generate_matrix(_group_report(root, selected), root)
    matrix.check_group(selected, "sriov", result, root)
    for key, replacement in (
        ("group", "round2"),
        ("partial", True),
        ("tree_clean", False),
        ("observations", result["observations"][:1]),
        (
            "outcomes",
            [*result["outcomes"], {"operation": None, "subtask": 9, "status": "FAIL"}],
        ),
    ):
        with pytest.raises(matrix.MatrixError):
            matrix.check_group(selected, "sriov", result | {key: replacement}, root)
    for key, replacement in (
        ("assertions", ["other"]),
        ("assertions", [*selected["requirements"][0]["assertions"], "extra-claim"]),
        ("scenario", "st9-other"),
        ("operation", "lpar.power_on"),
    ):
        altered = copy.deepcopy(selected)
        altered["requirements"][0][key] = replacement
        with pytest.raises(matrix.MatrixError):
            matrix.check_group(altered, "sriov", result, root)
    with pytest.raises(matrix.MatrixError):
        matrix.check_group(
            selected | {"requirements": selected["requirements"][:-1]},
            "sriov",
            result,
            root,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("faults", "message"),
    [
        ({}, None),
        ({"assign_status": "FAIL"}, "failed, skipped or unregistered"),
        ({"unassign_status": "FAIL"}, "failed, skipped or unregistered"),
        ({"chhwres_status": "FAIL"}, "failed, skipped or unregistered"),
        ({"leaked": True}, "failed, skipped or unregistered"),
        ({"profile_prepopulated": False}, "required scenario is missing"),
    ],
)
async def test_sriov_arm_qualifies_only_when_every_step_passes(
    monkeypatch, release_plan, faults, message
):
    """An unassign from an empty profile dispatches nothing, so it has no witness."""
    from test_live_runner import _run_sriov_arm

    matrix = _matrix(monkeypatch)
    root, selected = release_plan
    state = await _run_sriov_arm(monkeypatch, **faults)
    result = matrix.generate_matrix(
        _write_recorded_state(root, selected["candidate"], state, "sriov"), root
    )
    if message is None:
        matrix.check_group(selected, "sriov", result, root)
    else:
        with pytest.raises(matrix.MatrixError, match=message):
            matrix.check_group(selected, "sriov", result, root)


def _vios_snapshot(output, baseline):
    tables = {name: [] for name in baseline.TABLES}
    tables.update(
        system=[{"name": "test", "type_model": "9009-42A", "serial_num": "anonymous"}],
        partitions=[
            {
                "lpar_id": "7",
                "lpar_env": "vioserver",
                "name": "vios",
                "state": "Running",
            }
        ],
    )
    snapshot = {
        "version": 1,
        "scope": {"host": "hmc.example.test", "system": "test", "vios_ids": []},
        "tables": tables,
    }
    (output / "baseline-0-discovery.json").write_text(json.dumps(snapshot))
    tables["vios"] = [
        {"id": "7", "name": "vios", "uuid": "00000000-0000-4000-8000-000000000007"}
    ]
    snapshot["scope"]["vios_ids"] = [7]
    before = output / "baseline-0-before.json"
    before.write_text(json.dumps(snapshot))

    return before, snapshot


def _group_attempt(
    root,
    selected,
    monkeypatch,
    *,
    failures=0,
    swap=False,
    group="sriov",
    result=None,
    entries=("target",),
):
    import tempfile

    import hardware_matrix as matrix
    import run_release_window as window
    from live_test import baseline

    output = Path(tempfile.mkdtemp(dir=root.parent))
    execution = window.Execution(root, output)
    result = result or _group_report(root, selected, failures, group)
    doc = json.loads(result.read_bytes())
    auth = {
        "candidate": selected["candidate"],
        "verification_plan": selected,
        "arms": [a for a in window.ARMS if a in selected["arms"]],
        "mutation_boundary": {a: list(entries) for a in selected["arms"]},
        "authorized": False,
        "vios_access": False,
    }
    grant = matrix.digest(dict(auth, authorized=True, vios_access=True))
    inputs = {"requested": auth, "systems": ["test"], "grant_sha256": grant}
    (output / "inputs.json").write_text(json.dumps(inputs))
    (output / "verification-plan.json").write_text(json.dumps(selected))
    before, snapshot = _vios_snapshot(output, baseline)

    def run(label, args, **options):
        if label == f"{group}-recovery" and swap:
            result.write_bytes(result.read_bytes() + b" ")
        if label.endswith("-after"):
            (output / (label + ".json")).write_text(json.dumps(snapshot))
        if label == f"{group}-matrix":
            (output / f"{group}-matrix.json").write_text(
                json.dumps(matrix.generate_matrix(result, root))
            )
        (output / (label + (".md" if options.get("markdown") else ".log"))).write_text(
            "offline"
        )
        passed = not (failures and label == f"{group}-arm")
        execution.phases.append(
            {
                "phase": label,
                "exit_code": 0 if passed else 1,
                "passed": passed,
                "output_truncated": False,
                "orphaned_output": False,
                "orchestration_error": None,
            }
        )
        return passed

    monkeypatch.setattr(execution, "run", run)
    current = {"root": root, "systems": ["test"], "authorization": auth}
    window._attempt(group, current, execution, [(0, "test", before, [7])])
    fields = {
        "host": doc["hmc"]["host"],
        "connection": matrix.digest(doc["hmc"]),
        "configuration": matrix.digest(doc["config"]),
        **{
            k: matrix.digest(k)
            for k in (
                "target",
                "ownership",
                "fixtures",
                "capabilities",
                "shared",
                "resources",
                "applied",
            )
        },
    }

    def reading(stage):
        return {
            "stage": stage,
            "arm": group,
            "window": str(output),
            "values": fields.copy(),
        }

    current.update(snapshots=[snapshot], readings={group: reading("current")})
    attempt = window.Attempt(
        arm=group,
        window=output,
        original=result,
        grant_sha256=grant,
        attempt_sha256=window.profile_evidence.file_digest(
            output / f"{group}-attempt.json"
        ),
        before=reading("before"),
        after=reading("after"),
        effects_clear=True,
        unavailable_rows=frozenset({2}) if failures else frozenset(),
    )
    return current, attempt


def test_group_eligibility(release_plan, monkeypatch):
    from dataclasses import replace

    import run_release_window as window

    assert hasattr(window, "assess_group")
    root, selected = release_plan
    current, attempt = _group_attempt(root, selected, monkeypatch)

    def assess(record=attempt, plan=current):
        return window.assess_group(root, "sriov", plan, [record])

    assert assess().eligible
    assert not assess(replace(attempt, grant_sha256="0" * 64)).eligible
    assert not assess(replace(attempt, after=attempt.before)).eligible
    assert not assess(
        replace(attempt, original=attempt.window / "sriov-results.json")
    ).eligible
    for key in current["readings"]["sriov"]["values"]:
        altered = copy.deepcopy(current)
        altered["readings"]["sriov"]["values"][key] = "b" * 64
        verdict = assess(plan=altered)
        assert not verdict.eligible
        if key in {"applied", "resources"}:
            assert "reconcile" in verdict.reasons
    for name in (
        "sriov-results.json",
        "sriov-observations.json",
        "sriov-recovery.log",
        "baseline-0-before.json",
        "baseline-0-sriov-after.json",
        "inputs.json",
        "sriov-matrix.json",
    ):
        path = attempt.window / name
        saved = path.read_bytes()
        path.write_bytes(saved + b" ")
        assert "reconcile" in assess().reasons
        path.write_bytes(saved)
        path.rename(path.with_suffix(".saved"))
        assert not assess().eligible
        path.with_suffix(".saved").rename(path)
    for field in ("serial_num", "uuid"):
        drift = copy.deepcopy(current)
        table = "system" if field == "serial_num" else "vios"
        drift["snapshots"][0]["tables"][table][0][field] = "other"
        assert not assess(plan=drift).eligible
    altered = copy.deepcopy(current)
    altered["authorization"]["mutation_boundary"]["sriov"] = ["other"]
    assert not assess(plan=altered).eligible
    (root / "dirty").touch()
    assert not assess().eligible
    git(root, "add", "dirty")
    git(root, "commit", "-qm", "Change candidate")
    assert not assess().eligible


def test_a_network_attempt_needs_the_authorized_target(
    release_plan,
    monkeypatch,
    lab,  # noqa: F811
    capsys,
):
    import run_release_window as window

    root, selected = release_plan
    monkeypatch.chdir(root)
    target = APPROVED | {"vlan_id": 350}
    result = script_run(lab, monkeypatch, "--core", target=target, candidate=root)
    document = json.loads(result.read_text())
    document["hmc"]["host"] = "hmc.example.test"  # As in the baseline snapshots.
    result.write_text(json.dumps(document))
    entry = window._network_approval(document["config"])
    assert entry.endswith('"vlan_id":350}')

    def attempt(text):
        # The window's own reading of the settings, which the run need not share.
        target = text.removeprefix("approved network target ")
        settings = window.live_config.LiveTestConfig(
            system_name=APPROVED["system_name"],
            lp3_name=APPROVED["partition_name"],
            network_target_json=target,
        )
        monkeypatch.setattr(
            window.live_config.LiveTestConfig, "from_env_file", lambda: settings
        )
        monkeypatch.setattr(window, "HMCConfig", offline_hmc_config)
        return _group_attempt(
            root,
            selected,
            monkeypatch,
            group="network",
            result=result,
            entries=("HMC", text),
        )

    current, approved = attempt(entry)
    assert window.assess_group(root, "network", current, [approved]).eligible
    capsys.readouterr()

    # Approved for VLAN 3500, of which the run's own is only the start.
    longer = entry.replace("}", "0}")
    _, other = attempt(longer)
    printed = capsys.readouterr().err
    assert "LIVE_TEST_NETWORK_TARGET_JSON" in printed
    assert APPROVED["system_name"] not in printed
    record = json.loads((other.window / "network-attempt.json").read_text())
    assert record["recovered"] and not record["proof_complete"]

    # An attempt whose window did not compare the target is refused by the replay.
    monkeypatch.setattr(window, "_confirm_target", lambda *_: True)
    plan, skipped = attempt(longer)
    assert "reconcile" in window.assess_group(root, "network", plan, [skipped]).reasons


def test_group_history(release_plan, monkeypatch):
    from dataclasses import replace

    import run_release_window as window

    assert hasattr(window, "assess_group")
    root, selected = release_plan
    current, good = _group_attempt(root, selected, monkeypatch)

    def assess(*history):
        return window.assess_group(root, "sriov", current, history)

    assert not assess().eligible
    assert "reconcile" in assess(good, good).reasons
    assert (
        "reconcile"
        in assess(replace(good, arm="storage", effects_clear=False), good).reasons
    )
    changed = copy.deepcopy(good.after)
    changed["values"]["applied"] = "a" * 64
    assert "reconcile" in assess(replace(good, after=changed)).reasons
    _, swapped = _group_attempt(root, selected, monkeypatch, swap=True)
    assert "reconcile" in assess(swapped).reasons
    _, outage = _group_attempt(root, selected, monkeypatch, failures=1)
    assert "unavailable" in assess(outage).reasons
    assert "product" not in assess(outage).reasons
    _, mixed = _group_attempt(root, selected, monkeypatch, failures=2)
    verdict = assess(mixed, good)
    assert not verdict.eligible
    assert {"unavailable", "product"} <= verdict.attempts[0]
    (mixed.window / "sriov-matrix.json").rename(mixed.window / "lost")
    assert {"reconcile", "unavailable", "product"} <= assess(mixed).reasons
    _, later = _group_attempt(root, selected, monkeypatch)
    assert {"reconcile", "unavailable", "product"} <= assess(mixed, later).reasons


def test_group_phases(release_plan, monkeypatch):
    from dataclasses import replace

    import run_release_window as window

    root, selected = release_plan
    current, attempt = _group_attempt(root, selected, monkeypatch)
    path = attempt.window / "sriov-attempt.json"
    record = json.loads(path.read_bytes())
    for field, value in (
        ("recovered", False),
        ("phases", record["phases"][::-1]),
        ("proof_complete", False),
        ("arm_passed", False),
    ):
        path.write_text(json.dumps(record | {field: value}))
        changed = replace(
            attempt, attempt_sha256=window.profile_evidence.file_digest(path)
        )
        assert not window.assess_group(root, "sriov", current, [changed]).eligible
    for key, value in (
        ("exit_code", False),
        ("passed", False),
        ("output_truncated", True),
        ("orphaned_output", True),
        ("orchestration_error", "error"),
    ):
        bad = copy.deepcopy(record)
        bad["phases"][2][key] = value
        path.write_text(json.dumps(bad))
        changed = replace(
            attempt, attempt_sha256=window.profile_evidence.file_digest(path)
        )
        assert (
            "reconcile"
            in window.assess_group(root, "sriov", current, [changed]).reasons
        )


def test_shared_history(release_plan, monkeypatch):
    from dataclasses import replace

    import run_release_window as window

    root, selected = release_plan
    plan, sriov = _group_attempt(root, selected, monkeypatch)
    other, dedicated = _group_attempt(root, selected, monkeypatch, group="dedicated")
    plan["readings"].update(other["readings"])
    for target, sibling in ((sriov, dedicated), (dedicated, sriov)):

        def assess(readings, sibling=sibling, target=target):
            return window.assess_group(
                root, target.arm, plan | {"readings": readings}, [sibling, target]
            )

        assert assess(plan["readings"]).eligible
        assert (
            "reconcile"
            in assess(plan["readings"], replace(sibling, effects_clear=False)).reasons
        )
        assert not assess({target.arm: plan["readings"][target.arm]}).eligible
        for key in ("applied", "ownership", "resources", "shared"):
            altered = copy.deepcopy(plan["readings"])
            altered[sibling.arm]["values"][key] = "c" * 64
            assert not assess(altered).eligible


def test_sibling_projection(release_plan, monkeypatch):
    from dataclasses import replace

    import run_release_window as window

    root, selected = release_plan
    plan, sriov = _group_attempt(root, selected, monkeypatch)
    other, dedicated = _group_attempt(root, selected, monkeypatch, group="dedicated")
    plan["readings"].update(other["readings"])
    # Independently captured files may still disagree, even when each pin is intact.
    saved = dedicated.window / "dedicated-matrix.json"
    saved.write_bytes((sriov.window / "sriov-matrix.json").read_bytes())
    path = dedicated.window / "dedicated-attempt.json"
    receipt = json.loads(path.read_bytes())
    receipt["files"][saved.name] = window.profile_evidence.file_digest(saved)
    path.write_text(json.dumps(receipt))
    changed = replace(
        dedicated, attempt_sha256=window.profile_evidence.file_digest(path)
    )
    for arm in ("sriov", "dedicated"):
        verdict = window.assess_group(root, arm, plan, [sriov, changed])
        assert "reconcile" in verdict.reasons
        assert "reconcile" in verdict.attempts[1]


def test_profile_baseline_refusal(release_plan, monkeypatch, capsys):
    import run_release_window as window

    root, selected = release_plan
    plan, sriov = _group_attempt(root, selected, monkeypatch)
    plan["snapshots"][0]["tables"]["profiles"] = [
        {"lpar_name": "test", "name": "test", "io_slots": "PRIVATE-MALFORMED-SLOT"}
    ]
    verdict = window.assess_group(root, "sriov", plan, [sriov, sriov])
    assert len(verdict.attempts) == 2
    assert all("reconcile" in reasons for reasons in verdict.attempts)
    assert "PRIVATE-MALFORMED-SLOT" not in str(capsys.readouterr())


def test_original_loop_keeps_verified_failures(release_plan, monkeypatch, capsys):
    from types import SimpleNamespace

    import run_release_window as window

    root, selected = release_plan
    plan, mixed = _group_attempt(root, selected, monkeypatch, failures=2)
    other, later = _group_attempt(root, selected, monkeypatch, group="dedicated")
    plan["readings"].update(other["readings"])
    mixed.original.unlink()
    mixed.original.symlink_to(mixed.original)
    # Exercise the pathlib reader even on Darwin's descriptor-based host.
    monkeypatch.setattr(window.evidence, "sys", SimpleNamespace(platform="linux"))
    verdict = window.assess_group(root, "sriov", plan, [mixed, later])
    expected = {"reconcile", "unavailable", "product"}
    assert verdict.attempts == (expected, set())
    assert verdict.reasons == expected
    assert not verdict.eligible
    assert mixed.original.name not in str(capsys.readouterr())


def test_original_loop_rejects_unverified_failures(release_plan, monkeypatch, capsys):
    from dataclasses import replace

    import run_release_window as window

    root, selected = release_plan
    plan, mixed = _group_attempt(root, selected, monkeypatch, failures=2)
    mixed.original.unlink()
    mixed.original.symlink_to(mixed.original)

    def assess(attempt):
        return window.assess_group(root, "sriov", plan, [attempt]).reasons

    wrong = mixed.window / "PRIVATE-LOOP"
    wrong.symlink_to(wrong)
    assert assess(replace(mixed, original=wrong)) == {"reconcile"}
    assert assess(replace(mixed, attempt_sha256="0" * 64)) == {"reconcile"}
    saved = mixed.window / "sriov-results.json"
    saved.write_bytes(saved.read_bytes() + b" ")
    assert assess(mixed) == {"reconcile"}
    assert "PRIVATE-LOOP" not in str(capsys.readouterr())
