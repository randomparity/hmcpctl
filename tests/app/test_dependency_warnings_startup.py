"""CLI startup hides asyncssh's DSA deprecation warnings and nothing else (#2252, ADR 0453)."""

import os
import subprocess
import sys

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


def test_library_import_leaves_the_dsa_warning_to_the_consumer() -> None:
    """Importing the package, the helper module and the server installs no filter."""
    script = "import hmcpctl, hmcpctl._dependency_warnings, hmcpctl.server"
    result = _run("-c", script)

    assert result.returncode == 0, result.stderr
    assert DSA_WARNING in result.stderr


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
