"""MCP tool for curated fleet-health issues."""

from __future__ import annotations

from typing import Any

from ..._app import serialize_tool_result, with_client
from ...operations.systems.health import fetch_fleet_health
from ...tool_registry import tool_module

tool, register_tools, tool_security = tool_module()


@tool
def hmc_fleet_health(profile: str | None = None) -> dict[str, Any]:
    """Return issue-only health across managed systems and partitions.

    Args:
        profile: TOML profile name, or the environment-default HMC when omitted.
    """

    async def health(hmc):
        return serialize_tool_result(await fetch_fleet_health(hmc))

    return with_client(health, profile=profile)
