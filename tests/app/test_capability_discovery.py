"""Operation-maturity discovery through the local CLI and MCP ``tools/list``."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import mcp_types as mt
import pytest
from fastmcp import Client
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool
from typer.testing import CliRunner

from hmcpctl import cli, operation_maturity
from hmcpctl.authorization.access_policy import compile_access_policy
from hmcpctl.cli_commands import capabilities as capability_commands
from hmcpctl.cli_commands import runtime
from hmcpctl.operation_maturity import OperationMaturity, operation_maturity_meta
from hmcpctl.server import TOOL_SECURITY, create_mcp
from hmcpctl.tool_catalog import CORE_OPERATIONS
from hmcpctl.tool_security import ToolSecurity

MATURITY_META_KEY = "io.github.randomparity.hmcpctl/operation-maturity"
_SOURCE = "test-capability-discovery.toml"
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _policy(*tool_names: str):
    return compile_access_policy(
        {
            "policies": {
                "test": {
                    "grants": [
                        {
                            "tools": list(tool_names),
                            "connections": ["<default>"],
                            "targets": "all-targets",
                        }
                    ]
                }
            }
        },
        "test",
        TOOL_SECURITY,
        _SOURCE,
    )


def _without_hmc_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HMC_AGENT_ID",
        "HMC_AUDIT_MEMENTO",
        "HMC_AUTHORIZE_POWER_OPERATIONS",
        "HMC_HOST",
        "HMC_ISO_URL_ALLOWLIST",
        "HMC_PASSWORD",
        "HMC_PORT",
        "HMC_PROFILE",
        "HMC_SCHEMA_VERSION",
        "HMC_SSH_KEY_FILE",
        "HMC_SSH_TIMEOUT",
        "HMC_SSH_VERIFY_HOST_KEY",
        "HMC_TIMEOUT",
        "HMC_USER",
        "HMC_VERIFY_SSL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_cli_capability_rows_group_sorted_tools_and_read_one_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def read_projection():
        nonlocal calls
        calls += 1
        return {
            "format_version": 2,
            "runtime_eligibility": "existing-runtime-guards",
            "operations": [
                {
                    "operation": operation,
                    "implementation": "implemented",
                    "verification": "never-on-hardware",
                    "first": [],
                    "last": [],
                    "release": None,
                }
                for operation in ("alpha.read", "zeta.read")
            ],
        }

    monkeypatch.setattr(
        operation_maturity, "_read_projection_document", read_projection
    )
    security = {
        "tool_z": ToolSecurity("read", "zeta.read", "none"),
        "tool_b": ToolSecurity("read", "alpha.read", "none"),
        "tool_a": ToolSecurity("read", "alpha.read", "none"),
    }

    assert capability_commands.capability_rows(security) == [
        {
            "operation": "alpha.read",
            "tools": ["tool_a", "tool_b"],
            "implementation": "implemented",
            "verification": "never-on-hardware",
            "runtime_eligibility": "existing-runtime-guards",
            "first": [],
            "last": [],
            "release": None,
        },
        {
            "operation": "zeta.read",
            "tools": ["tool_z"],
            "implementation": "implemented",
            "verification": "never-on-hardware",
            "runtime_eligibility": "existing-runtime-guards",
            "first": [],
            "last": [],
            "release": None,
        },
    ]
    assert calls == 1


def test_cli_capabilities_table_and_json_share_sorted_rows_without_hmc_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_hmc_settings(monkeypatch)

    def unexpected_client(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("capabilities must not create an HMC client")

    monkeypatch.setattr(runtime, "HMCClient", unexpected_client)
    monkeypatch.setattr(runtime, "build_config", unexpected_client)
    reads = []
    read_projection = operation_maturity._read_projection_document

    def read_once():
        reads.append(None)
        return read_projection()

    monkeypatch.setattr(operation_maturity, "_read_projection_document", read_once)
    runner = CliRunner()

    json_result = runner.invoke(cli.app, ["capabilities", "--json"])
    table_result = runner.invoke(cli.app, ["capabilities"])

    assert json_result.exit_code == 0, json_result.output
    assert table_result.exit_code == 0, table_result.output
    assert json_result.stderr == table_result.stderr == ""
    assert len(reads) == 2
    rows = json.loads(json_result.stdout)
    assert rows == capability_commands.capability_rows(TOOL_SECURITY)
    operations = [row["operation"] for row in rows]
    assert operations == sorted(operations)
    assert "Operation" in table_result.stdout
    assert "Tools" in table_result.stdout
    assert "Implementation" in table_result.stdout
    assert "Verification" in table_result.stdout
    assert "Runtime eligibility" in table_result.stdout
    positions = [table_result.stdout.index(operation) for operation in operations]
    assert positions == sorted(positions)


def test_cli_sparse_projection_keeps_defaults_with_one_resource_read(monkeypatch):
    reads = []

    def read_projection():
        reads.append(None)
        return {
            "format_version": 2,
            "runtime_eligibility": "existing-runtime-guards",
            "operations": [],
        }

    monkeypatch.setattr(
        operation_maturity, "_read_projection_document", read_projection
    )
    rows = capability_commands.capability_rows(
        {
            "tool_b": ToolSecurity("read", "beta.read", "none"),
            "tool_a": ToolSecurity("read", "alpha.read", "none"),
        }
    )
    assert len(reads) == 1
    assert [row["operation"] for row in rows] == ["alpha.read", "beta.read"]
    for row in rows:
        assert {
            key: value
            for key, value in row.items()
            if key not in {"operation", "tools"}
        } == OperationMaturity(
            "unrecorded", "never-on-hardware", "existing-runtime-guards"
        ).metadata()


def test_cli_metadata_commands_do_not_load_mcp_adapters(tmp_path) -> None:
    script = """
import importlib.abc
import json
import re
import sys

class RefuseMCPAdapters(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in {
            "hmcpctl.server", "hmcpctl.tool_registry", "hmcpctl.server_tools"
        } or fullname.startswith("hmcpctl.server_tools."):
            raise AssertionError(f"CLI metadata imported {fullname}")

sys.meta_path.insert(0, RefuseMCPAdapters())

from typer.testing import CliRunner
from hmcpctl.cli import app

def invoke(*arguments):
    result = CliRunner().invoke(app, list(arguments), catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.stdout

policy = sys.argv[1]
rows = json.loads(invoke("capabilities", "--json"))
assert any("hmc_power_off_lpar" in row["tools"] for row in rows)
invoke("config", "init-access-policy", "--output", policy)
invoke("config", "diff-access-policy", policy)
help_text = invoke("lpars", "power-off", "--help")
assert "--hold-id" in re.sub(r"\x1b\\[[0-9;]*m", "", help_text)
"""
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("HMC_")
    }
    environment.update(
        HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path), APPDATA=str(tmp_path)
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(tmp_path / "access-policy.toml")],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_cli_capabilities_preserves_root_rejection_of_malformed_hmc_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HMC_VERIFY_SSL", "not-a-boolean")

    result = CliRunner().invoke(cli.app, ["capabilities"])

    assert result.exit_code == 2
    assert "Invalid value for '--verify-ssl'" in _ANSI.sub("", result.output)


class _ExistingMetadata(Middleware):
    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        return [
            tool.model_copy(update={"meta": {"existing": "kept"}})
            if tool.name == "hmc_list_systems"
            else tool
            for tool in tools
        ]


def _listed_tools(application) -> dict[str, Any]:
    async def discover() -> dict[str, Any]:
        async with Client(application) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    return asyncio.run(discover())


def test_default_catalog_matches_core():
    source = (
        Path(__file__).resolve().parents[2]
        / "docs/adr/0454-consumer-driven-release-verification.md"
    )
    table = (
        source.read_text().split("| Need | Core operations |")[1].split("\n\n", 1)[0]
    )
    core = set(re.findall(r"`([^`]+)`", table))
    assert CORE_OPERATIONS == core
    expected = {
        name for name, security in TOOL_SECURITY.items() if security.operation in core
    }
    assert {TOOL_SECURITY[name].operation for name in expected} == core
    assert set(_listed_tools(create_mcp(_policy(*TOOL_SECURITY)))) == expected


def test_mcp_discovery_adds_shared_maturity_after_ceiling_filtering() -> None:
    permitted = ("hmc_list_systems", "hmc_set_sriov_adapter_mode")
    application = create_mcp(_policy(*permitted), catalog="registered")
    before = {
        tool.name: tool
        for tool in asyncio.run(application.list_tools(run_middleware=False))
    }
    application.add_middleware(_ExistingMetadata())

    discovered = _listed_tools(application)

    assert set(discovered) == set(permitted)
    for name, tool in discovered.items():
        operation = TOOL_SECURITY[name].operation
        assert tool.meta[MATURITY_META_KEY] == operation_maturity_meta(operation)
        assert tool.annotations == before[name].annotations
    assert discovered["hmc_list_systems"].meta["existing"] == "kept"
    assert "hmc_delete_lpar" not in discovered


def test_mcp_discovery_reads_one_fresh_projection_per_listing(monkeypatch):
    application = create_mcp(
        _policy("hmc_list_systems", "hmc_list_lpars"), catalog="registered"
    )
    document = {
        "format_version": 2,
        "runtime_eligibility": "existing-runtime-guards",
        "operations": [],
    }
    read = Mock(return_value=document)
    monkeypatch.setattr(operation_maturity, "_read_projection_document", read)

    first = _listed_tools(application)
    assert read.call_count == 1
    assert set(first) == {"hmc_list_systems", "hmc_list_lpars"}
    for tool in first.values():
        assert tool.meta[MATURITY_META_KEY]["implementation"] == "unrecorded"

    document["operations"].append(
        {
            "operation": "system.list",
            "implementation": "implemented",
            "verification": "never-on-hardware",
            "first": [],
            "last": [],
            "release": None,
        }
    )
    second = _listed_tools(application)
    assert read.call_count == 2
    assert (
        second["hmc_list_systems"].meta[MATURITY_META_KEY]["implementation"]
        == "implemented"
    )
    assert (
        second["hmc_list_lpars"].meta[MATURITY_META_KEY]["implementation"]
        == "unrecorded"
    )


def test_mcp_only_requires_a_valid_projection_for_visible_tools(monkeypatch):
    policy = _policy("hmc_operation_status")
    read = Mock(return_value={})
    monkeypatch.setattr(operation_maturity, "_read_projection_document", read)

    assert _listed_tools(create_mcp(policy)) == {}
    read.assert_not_called()
    with pytest.raises(
        operation_maturity.OperationMaturityError, match="projection root"
    ):
        asyncio.run(create_mcp(policy, catalog="registered").list_tools())


@pytest.mark.parametrize(
    "verification", ["never-on-hardware", "hardware-verified", "verified-at-v0.1.0"]
)
def test_cli_and_mcp_keep_historical_verification(tmp_path, monkeypatch, verification):
    document = {
        "format_version": 2,
        "runtime_eligibility": "existing-runtime-guards",
        "operations": [
            {
                "operation": "system.list",
                "implementation": "implemented",
                "verification": verification,
                "first": [],
                "last": [],
                "release": None,
            }
        ],
    }
    if verification == "hardware-verified":
        row = {
            "id": "a" * 64,
            "operation": "system.list",
            "observed_at": "2000-01-01T00:00:00Z",
            "tested_commit": "b" * 40,
            "scenario": "st1-system-inventory",
            "provenance": {
                "kind": "generated-matrix",
                "reference": "https://github.com/randomparity/hmcpctl/issues/2264#issuecomment-123",
                "source_sha256": "c" * 64,
                "event": "row-system",
                "limitations": [],
                "recovery_reference": None,
            },
        }
        document["operations"][0].update(first=[row], last=[row])
    if verification.startswith("verified-at-"):
        document["operations"][0]["release"] = {
            "tag": "v0.1.0",
            "tested_commit": "b" * 40,
            "reference": "https://github.com/randomparity/hmcpctl/releases/tag/v0.1.0",
            "matrix_sha256": ["c" * 64],
        }
    (tmp_path / "_operation_maturity.json").write_text(json.dumps(document))
    monkeypatch.setattr(operation_maturity.resources, "files", lambda _: tmp_path)
    name = "hmc_list_systems"
    rows = capability_commands.capability_rows({name: TOOL_SECURITY[name]})
    assert rows[0]["verification"] == verification
    application = create_mcp(_policy(name), catalog="registered")
    for _ in range(2):
        assert (
            _listed_tools(application)[name].meta[MATURITY_META_KEY]["verification"]
            == verification
        )


def test_mcp_and_cli_discovery_use_the_same_operation_evidence() -> None:
    name = "hmc_list_systems"
    operation = TOOL_SECURITY[name].operation
    row = next(
        row
        for row in capability_commands.capability_rows({name: TOOL_SECURITY[name]})
        if row["operation"] == operation
    )
    tool = _listed_tools(create_mcp(_policy(name), catalog="registered"))[name]

    assert tool.meta[MATURITY_META_KEY] == {
        key: value for key, value in row.items() if key not in {"operation", "tools"}
    }
