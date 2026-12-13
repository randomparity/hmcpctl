"""Tests for the fresh-wheel consumer smoke harness."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).parents[2] / "scripts" / "smoke_release_wheel.py"
MODULE_SPEC = importlib.util.spec_from_file_location("smoke_release_wheel", MODULE_PATH)
assert MODULE_SPEC is not None and MODULE_SPEC.loader is not None
smoke_release_wheel = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(smoke_release_wheel)


def test_select_wheel_requires_exactly_one_artifact(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="exactly one wheel"):
        smoke_release_wheel.select_wheel(tmp_path)

    first = tmp_path / "hmcpctl-1-py3-none-any.whl"
    first.touch()
    assert smoke_release_wheel.select_wheel(tmp_path) == first

    (tmp_path / "hmcpctl-2-py3-none-any.whl").touch()
    with pytest.raises(ValueError, match="exactly one wheel"):
        smoke_release_wheel.select_wheel(tmp_path)


@pytest.mark.parametrize(
    ("platform", "python_path", "command_path"),
    [
        ("linux", "bin/python", "bin/hmcpctl"),
        ("darwin", "bin/python", "bin/hmcpctl"),
        ("win32", "Scripts/python.exe", "Scripts/hmcpctl.exe"),
    ],
)
def test_environment_paths_are_platform_native(
    tmp_path: Path, platform: str, python_path: str, command_path: str
) -> None:
    assert smoke_release_wheel.environment_python(tmp_path, platform) == (
        tmp_path / python_path
    )
    assert smoke_release_wheel.environment_command(tmp_path, "hmcpctl", platform) == (
        tmp_path / command_path
    )


@pytest.mark.parametrize("optimization", ["1", "2"])
def test_library_probe_still_rejects_app_dependencies_under_optimization(
    tmp_path, monkeypatch, optimization
):
    (tmp_path / "hmcpctl-1-py3-none-any.whl").touch()
    created = []

    def use_existing_app_environment(path, wheel, *, app):
        created.append(app)
        if app:
            pytest.fail(
                "The library probe accepted an environment with app dependencies"
            )
        return Path(sys.executable)

    monkeypatch.setattr(
        smoke_release_wheel, "_create_environment", use_existing_app_environment
    )
    monkeypatch.setenv("PYTHONOPTIMIZE", optimization)
    with pytest.raises(subprocess.CalledProcessError):
        smoke_release_wheel.smoke(tmp_path)
    assert created == [False]


def test_smoke_rejects_a_module_only_library_cli_failure(tmp_path, monkeypatch):
    (tmp_path / "hmcpctl-1-py3-none-any.whl").touch()
    library_python = str(tmp_path / "library-python")

    def fake_run(argv, **_kwargs):
        if argv == [library_python, "-m", "hmcpctl", "--help"]:
            return subprocess.CompletedProcess(argv, 1, "", "missing dependency")
        hint = 'The CLI requires the app extra. Run pip install "hmcpctl[app]"\n'
        return subprocess.CompletedProcess(argv, 2, "", hint)

    monkeypatch.setattr(
        smoke_release_wheel,
        "_create_environment",
        lambda path, wheel, *, app: Path(library_python),
    )
    monkeypatch.setattr(smoke_release_wheel, "_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(smoke_release_wheel.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="missing dependency"):
        smoke_release_wheel.smoke(tmp_path)


@pytest.mark.parametrize(
    "change",
    [
        "api.fetch_capacity_report = fetch_capacity_report",
        "api.HMCClient = None",
        "api.HMCConfig = None",
        "api.HMCTLSFingerprintError = api.HMCCLIError",
        "api.HMCCLIError = api.HMCTLSFingerprintError",
        "api.HMCValidationError = ValueError",
        "api.ResourceNotFoundError = api.HMCValidationError",
        "api.HoldRefused = type('Unrelated', (Exception,), {})",
        "api.LparState.__init__ = lambda self: None",
        "api.ResourceSnapshot.__init__ = lambda self, *args: None",
        "api.TLSVerificationDisabledWarning = None",
    ],
)
def test_library_probe_rejects_wrong_binding_with_unchanged_names(change):
    probe, marker, _ = smoke_release_wheel.LIBRARY_PROBE.partition("assert find_spec")
    assert marker
    command = [sys.executable, "-I", "-c"]
    subprocess.run([*command, probe], check=True)
    wrong_binding = (
        """
from hmcpctl import api
from hmcpctl.operations.inventory.capacity import fetch_capacity_report
"""
        + change
        + "\n"
    )
    result = subprocess.run(
        [*command, wrong_binding + probe], check=False, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "AssertionError" in result.stderr
