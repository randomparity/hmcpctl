"""CLI startup hides asyncssh's DSA deprecation warnings and nothing else (#2252, ADR 0453)."""

import os
import subprocess
import sys

DSA_MESSAGE = (
    "DSA is deprecated and support will be removed in a future release. "
    "Use a more modern signature algorithm."
)
DSA_WARNING = "CryptographyDeprecationWarning: DSA is deprecated"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    environment = {
        key: value for key, value in os.environ.items() if key != "PYTHONWARNINGS"
    }
    return subprocess.run(
        [sys.executable, *args],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def test_bare_asyncssh_import_emits_the_dsa_warning() -> None:
    """Control: without the filter the warning exists, so the startup test can fail.

    When asyncssh stops touching the DSA types at import this fails: raise the asyncssh
    floor and remove the filter (ADR 0453).
    """
    result = _run("-c", "import asyncssh")

    assert result.returncode == 0, result.stderr
    assert DSA_WARNING in result.stderr


def test_library_import_and_composition_leave_the_dsa_warning_to_the_consumer() -> None:
    """Library import and ``create_mcp`` install no filter for the DSA warning."""
    script = (
        "import warnings\n"
        "import hmcpctl, hmcpctl._dependency_warnings\n"
        "from hmcpctl.authorization.access_policy import DEFAULT_CONNECTION_TOKEN\n"
        "from hmcpctl.cli_commands.legacy_policy import compile_legacy_policy\n"
        "from hmcpctl.server import TOOL_SECURITY, create_mcp\n"
        "create_mcp(compile_legacy_policy(TOOL_SECURITY, (DEFAULT_CONNECTION_TOKEN,)))\n"
        "from cryptography.utils import CryptographyDeprecationWarning\n"
        "for name in ('misc', 'dsa'):\n"
        f"    warnings.warn_explicit({DSA_MESSAGE!r}, CryptographyDeprecationWarning,\n"
        "        f'{name}_probe.py', 1, module=f'asyncssh.crypto.{name}')\n"
    )
    result = _run("-c", script)

    assert result.returncode == 0, result.stderr
    assert any(
        "asyncssh" in line and DSA_WARNING in line
        for line in result.stderr.splitlines()
    )
    for name in ("misc", "dsa"):
        assert f"{name}_probe.py:1: {DSA_WARNING}" in result.stderr


def test_cli_startup_stderr_carries_no_dsa_warning() -> None:
    result = _run("-m", "hmcpctl", "--help")

    assert result.returncode == 0, result.stderr
    assert "Usage:" in result.stdout
    assert DSA_WARNING not in result.stderr
    assert "Warning" not in result.stderr


def test_cli_startup_keeps_other_cryptography_deprecations_visible() -> None:
    script = (
        "import sys, warnings, hmcpctl\n"
        "from cryptography.utils import CryptographyDeprecationWarning\n"
        "sys.argv = ['hmcpctl', '--help']\n"
        "try:\n"
        "    hmcpctl.main()\n"
        "except SystemExit:\n"
        "    pass\n"
        "warnings.warn_explicit('Blowfish has been deprecated',\n"
        "    CryptographyDeprecationWarning, 'cipher.py', 1, module='asyncssh.crypto.cipher')\n"
    )
    result = _run("-c", script)

    assert (
        "CryptographyDeprecationWarning: Blowfish has been deprecated" in result.stderr
    )
    assert DSA_WARNING not in result.stderr
