"""Exercise result classification at the boundary with the pytest subprocess."""

from importlib import import_module
from pathlib import Path

import pytest


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    return import_module("mutation_pilot")


@pytest.mark.parametrize(
    ("exit_code", "children", "outcome"),
    [
        (0, [""], "survived"),
        (1, ["<failure/>"], "killed"),
        (0, ["<skipped/>"], "skipped"),
        (1, ["<failure/>", "<error/>"], "error"),
        (3, ["<failure/>"], "error"),
        (5, [], "skipped"),
    ],
)
def test_counts_and_exit_code_determine_outcome(
    pilot, tmp_path, exit_code, children, outcome
):
    xml = tmp_path / "report.xml"
    cases = "".join(f"<testcase>{child}</testcase>" for child in children)
    xml.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")
    result = pilot.pytest_result(exit_code, xml)
    assert result["outcome"] == outcome
    assert result["failed"] == children.count("<failure/>")
    assert result["errors"] == children.count("<error/>")


def test_missing_pytest_evidence_is_an_error(pilot, tmp_path: Path):
    assert pilot.pytest_result(0, tmp_path / "absent.xml")["outcome"] == "error"


def test_each_invocation_reads_fresh_source_at_the_same_timestamp(pilot, tmp_path):
    import os

    source = Path("src/example.py")
    path = tmp_path / source
    path.parent.mkdir()
    (tmp_path / "test_example.py").write_text(
        'from example import value\ndef test_value():\n    assert value == "yes"\n'
    )
    outcomes = []
    for value in ("yes", "bad"):
        path.write_text(f'value = "{value}"\n')
        os.utime(path, (100, 100))
        result = pilot.run_tests(tmp_path, source, ("test_example.py",))
        outcomes.append(result["outcome"])
    assert outcomes == ["survived", "killed"]


def test_timeout_has_a_separate_outcome(pilot, tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise pilot.subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(pilot.subprocess, "run", timeout)
    result = pilot.run_tests(tmp_path, Path("src/module.py"), ("test_module.py",))
    assert result == {"outcome": "timeout"}


def test_report_checkpoints_replace_complete_documents(pilot, tmp_path):
    import json

    path = tmp_path / "dist/pilot.json"
    previous = {"modules": [{"complete": False}]}
    pilot.write_report(path, previous)
    with path.open() as retained:
        pilot.write_report(path, {"modules": [{"complete": True}]})
        assert json.load(retained) == previous
    assert json.loads(path.read_text())["modules"][0]["complete"]


def test_import_error_is_distinguished_from_harness_failure(pilot, tmp_path):
    relative = Path("src/example.py")
    path = tmp_path / relative
    path.parent.mkdir()
    path.write_text("raise AttributeError('intentionally invalid mutant')\n")
    result = pilot.run_tests(tmp_path, relative, ("test_example.py",))
    assert result["outcome"] == "error"
    assert result["stage"] == "module-import"
    assert result["passed"] == result["failed"] == 0


@pytest.mark.parametrize(
    ("rows", "complete"),
    [
        ([{"outcome": "error", "stage": "module-import"}, {"outcome": "killed"}], True),
        ([{"outcome": "error", "stage": "pytest"}, {"outcome": "survived"}], False),
        ([{"outcome": "skipped"}, {"outcome": "timeout"}], False),
        ([], False),
    ],
)
def test_module_needs_a_determined_result_and_a_working_harness(pilot, rows, complete):
    assert pilot.generated_complete(rows) is complete


def test_default_checkpoint_preserves_the_release_artifact_pair(pilot, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    names = {"project.whl", "project.tar.gz"}
    for name in names:
        (dist / name).touch()
    pilot.write_report(tmp_path / pilot.REPORT, {"modules": []})
    assert {p.name for p in dist.iterdir()} == names
