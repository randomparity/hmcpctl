"""Cold-import contracts for the installed library."""

import subprocess
import sys
from textwrap import dedent


def test_package_defers_metadata_until_version_lookup():
    script = """
        import sys
        import hmcpctl

        assert "importlib.metadata" not in sys.modules
        assert not hasattr(hmcpctl, "unknown_attribute")
        assert "importlib.metadata" not in sys.modules
        observed = hmcpctl.__version__
        from importlib.metadata import version
        assert observed == version("hmcpctl")
    """
    subprocess.run([sys.executable, "-I", "-c", dedent(script)], check=True)


def test_network_client_defers_storage_documents():
    script = """
        import sys
        import hmcpctl.client.client_network

        assert "hmcpctl.documents.storage" not in sys.modules
    """
    subprocess.run([sys.executable, "-I", "-c", dedent(script)], check=True)
