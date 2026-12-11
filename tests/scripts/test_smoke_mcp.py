"""Direct tests for the MCP stdio smoke script."""

import os
import runpy
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from hmcpctl.server import PRIMARY_TOOLS

ROOT = Path(__file__).parents[2]


def _main() -> Callable[[list[str] | None], None]:
    namespace = runpy.run_path(str(ROOT / "scripts" / "smoke_mcp.py"))
    return cast(Callable[[list[str] | None], None], namespace["main"])


def test_main_reports_only_the_tool_count_by_default(
    capsys: pytest.CaptureFixture[str],
) -> None:
    _main()([])

    output = capsys.readouterr().out
    lines = output.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("Connected. ")
    assert lines[0].endswith(" tools exposed.")
    assert "  - " not in output


def test_main_lists_the_default_listing_when_verbose(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The smoke leg serves what a client sees: the primary catalog (ADR 0330)."""
    _main()(["--verbose"])

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Connected. {len(PRIMARY_TOOLS)} tools exposed:"
    assert {line.removeprefix("  - ") for line in lines[1:]} == PRIMARY_TOOLS


def test_script_run_prints_no_dsa_deprecation_warning() -> None:
    """The script installs the process owner's filter before asyncssh loads (ADR 0453)."""
    environment = {
        key: value for key, value in os.environ.items() if key != "PYTHONWARNINGS"
    }
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "smoke_mcp.py")],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Connected. ")
    assert "DSA is deprecated" not in result.stderr
