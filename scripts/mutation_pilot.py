"""Measure a committed two-module mutation pilot in a disposable source snapshot."""

from __future__ import annotations

import difflib
import json
import os
import platform
import subprocess
import sys
import tarfile
import time
from collections import Counter
from collections.abc import Callable
from contextlib import chdir
from importlib.metadata import version
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from defusedxml import ElementTree
from mutmut.mutation.file_mutation import create_mutations

ROOT = Path(__file__).resolve().parents[1]
REPORT = Path("build/mutation-pilot.json")
MODULES = {
    "authorization/target_scope.py": (
        'return "present"',
        'return "pilot-control"',
        (
            "tests/unit/test_target_scope.py",
            "tests/app/test_target_authorization.py::test_any_selector_outside_the_table_denies",
        ),
    ),
    "client/client_parse.py": (
        'f"Failed to parse {context} response: {str(exc)[:500]}"',
        'f"Pilot control {context} response: {str(exc)[:500]}"',
        (
            "tests/unit/test_client_parse.py",
            "tests/unit/test_client.py::test_parse_failure_names_failing_call",
            "tests/unit/test_client.py::test_discovery_classifies_with_one_parse",
        ),
    ),
}
# The isolated interpreter has access to installed development dependencies.
# Give imports from the snapshot precedence over the editable installation.
PYTEST = """
import importlib.util, pathlib, sys
root = pathlib.Path.cwd()
sys.path[:0] = [str(root / 'src'), str(root)]
name = sys.argv.pop(1)
expected = root / 'src' / (name.replace('.', '/') + '.py')
spec = importlib.util.find_spec(name)
if spec is None or pathlib.Path(spec.origin).resolve() != expected:
    raise RuntimeError('pytest imported the pilot module outside the snapshot')
try:
    importlib.import_module(name)
except Exception:
    raise SystemExit(80)
import pytest
raise SystemExit(pytest.main(sys.argv[1:]))
"""


def pytest_result(code: int, report: Path) -> dict:
    counts = Counter(passed=0, failed=0, errors=0, skipped=0)
    if report.is_file():
        for case in ElementTree.parse(report).iter("testcase"):
            for tag, field in (
                ("error", "errors"),
                ("failure", "failed"),
                ("skipped", "skipped"),
            ):
                if case.find(tag) is not None:
                    counts[field] += 1
                    break
            else:
                counts["passed"] += 1
    outcome = "error"
    if code == 1 and counts["failed"] and not counts["errors"]:
        outcome = "killed"
    elif code == 0 and counts["passed"] and not (counts["failed"] or counts["errors"]):
        outcome = "survived"
    elif code == 5 or (code == 0 and counts["skipped"] == counts.total() > 0):
        outcome = "skipped"
    result = {"outcome": outcome, "exit_code": code, **counts}
    if outcome == "error":
        result["stage"] = "module-import" if code == 80 else "pytest"
    return result


def run_tests(root: Path, relative: Path, tests: tuple[str, ...]) -> dict:
    report = root / "pytest.xml"
    report.unlink(missing_ok=True)
    module = ".".join(relative.relative_to("src").with_suffix("").parts)
    args = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        PYTEST,
        module,
        "--no-cov",
        "--junitxml",
        str(report),
        "-q",
        *tests,
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTEST_ADDOPTS", "PYTEST_PLUGINS"}
    }
    try:
        result = subprocess.run(
            args, cwd=root, env=env, capture_output=True, timeout=120, check=False
        )
    except subprocess.TimeoutExpired:
        return {"outcome": "timeout"}
    return pytest_result(result.returncode, report)


def generated_complete(rows: list[dict]) -> bool:
    determined = any(row["outcome"] in {"killed", "survived"} for row in rows)
    harness_failed = any(row.get("stage") == "pytest" for row in rows)
    return determined and not harness_failed


def measure(root: Path, name: str, data: dict, checkpoint: Callable[[], None]) -> None:
    old, new, tests = MODULES[name]
    relative = Path("src/hmcpctl") / name
    path = root / relative
    original = path.read_text()
    data["original"] = run_tests(root, relative, tests)
    checkpoint()
    if original.count(old) != 1:
        raise ValueError(f"Known-control source changed in {relative}")
    path.write_text(original.replace(old, new))
    data["known_kill"] = run_tests(root, relative, tests)
    path.write_text(original)
    controls_pass = (
        data["original"]["outcome"] == "survived"
        and data["known_kill"]["outcome"] == "killed"
    )
    if controls_pass:
        module, mutations, _, _ = create_mutations(str(relative), original)
        data["generated"] = len(mutations)
        checkpoint()
        for index, mutation in enumerate(mutations, 1):
            changed = module.code_for_node(
                module.deep_replace(mutation.original_node, mutation.mutated_node)
            )
            if changed == original:
                raise ValueError(f"Mutation {index} did not change {relative}")
            path.write_text(changed)
            row = {"id": f"{relative.stem}-{index}", **run_tests(root, relative, tests)}
            if row["outcome"] == "survived":
                row["diff"] = "".join(
                    difflib.unified_diff(
                        original.splitlines(True),
                        changed.splitlines(True),
                        fromfile=str(relative),
                        tofile=str(relative),
                    )
                )
            data["mutants"].append(row)
            checkpoint()
    path.write_text(original)
    if any(row.get("stage") == "module-import" for row in data["mutants"]):
        data["restored_original"] = run_tests(root, relative, tests)
        controls_pass = (
            controls_pass and data["restored_original"]["outcome"] == "survived"
        )
    data["complete"] = controls_pass and generated_complete(data["mutants"])


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    os.replace(stream.name, path)


def main() -> int:
    if sys.version_info[:2] != (3, 11):
        raise SystemExit(
            "Run just mutation-pilot with the locked Python 3.11 environment."
        )
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    output = ROOT / REPORT
    modules: list[dict] = [
        {
            "module": f"src/hmcpctl/{name}",
            "tests": list(tests),
            "complete": False,
            "mutants": [],
        }
        for name, (_, _, tests) in MODULES.items()
    ]
    report = {
        "schema_version": 1,
        "tested_commit": sha,
        "python": platform.python_version(),
        "mutmut": version("mutmut"),
        "pytest": version("pytest"),
        "operators": ["string.wrap", "string.lower", "string.upper"],
        "modules": modules,
    }

    def checkpoint() -> None:
        write_report(output, report)

    checkpoint()
    with TemporaryDirectory(prefix="mutation-pilot-") as directory:
        root = Path(directory)
        archive = root / "snapshot.tar"
        subprocess.run(
            [
                "git",
                "archive",
                "-o",
                str(archive),
                sha,
                "src",
                "tests",
                "pyproject.toml",
            ],
            cwd=ROOT,
            check=True,
        )
        with tarfile.open(archive) as bundle:
            bundle.extractall(root, filter="data")
        # Load the operator selection from the snapshot's pyproject.
        with chdir(root):
            for name, data in zip(MODULES, modules, strict=True):
                print(f"Measuring {name}", file=sys.stderr, flush=True)
                started = time.monotonic()
                try:
                    measure(root, name, data, checkpoint)
                finally:
                    data["elapsed_seconds"] = round(time.monotonic() - started, 3)
                    checkpoint()
    print(f"Report written to {REPORT}")
    return int(not all(module["complete"] for module in modules))


if __name__ == "__main__":
    raise SystemExit(main())
