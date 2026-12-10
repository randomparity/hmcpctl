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


def test_console_import_and_text_classification_defer_rest_client():
    script = """
        import sys
        from hmcpctl.ssh import console

        assert "hmcpctl.client.core" not in sys.modules
        assert console._acquisition_outcome(console.ACQUIRED_SENTINEL) == "acquired"
        assert "hmcpctl.client.core" not in sys.modules
    """
    subprocess.run([sys.executable, "-I", "-c", dedent(script)], check=True)


def test_ssh_selector_import_and_borrowed_lookup_defer_rest_client():
    script = """
        import asyncio
        import sys
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from hmcpctl.ssh.selectors import resolve_ssh_names
        from hmcpctl.resource_identity import PartitionGuard, guarding_partitions

        assert "hmcpctl.client.core" not in sys.modules
        identity = "aaaaaaaa-0000-0000-0000-000000000001"
        summaries = AsyncMock(return_value=[{"UUID": identity, "SystemName": "frame"}])
        client = SimpleNamespace(list_system_summaries=summaries)
        assert asyncio.run(resolve_ssh_names(client, identity, None)) == ("frame", None)
        summaries.assert_awaited_once_with()

        lookup = AsyncMock(return_value={"UUID": identity})
        client.find_partition_by_name = lookup
        checked = []
        with guarding_partitions(PartitionGuard(checked.append, lambda: True)):
            assert asyncio.run(resolve_ssh_names(client, None, "guest")) == (None, "guest")
        lookup.assert_awaited_once_with("guest")
        assert checked == [identity]
        assert "hmcpctl.client.core" not in sys.modules
    """
    subprocess.run([sys.executable, "-I", "-c", dedent(script)], check=True)
