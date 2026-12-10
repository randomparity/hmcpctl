"""Opt-in MCP escape hatch for arbitrary HMC CLI commands."""

from __future__ import annotations

from collections.abc import Callable

from fastmcp import FastMCP

from hmcpctl.tool_security import Authorize, ToolSecurity

from .._app import run_sync
from ..config import build_config
from ..ssh import _direct
from ..ssh.transport import run_hmc_command
from ..tool_registry import (
    annotations_for,
    authorized,
    validate_security,
)

_SERVED_OUTPUT_BYTES = 1024 * 1024


def hmc_run_command(cmd: str, profile: str | None = None) -> str:
    """Execute an arbitrary HMC CLI command over SSH.

    This operator escape hatch can change HMC state. Prefer a dedicated tool
    when one exists. SSH authentication comes from the selected HMC profile.
    Stdout and stderr together may contain up to 1 MiB. If output exceeds
    this limit, check the command outcome before retrying.

    Args:
        cmd: Complete HMC CLI command to execute without shell mediation.
        profile: TOML profile name, or the environment-default HMC when omitted.
    """
    config = _direct.admitted_config(profile) or build_config(profile=profile)
    return run_sync(
        lambda: run_hmc_command(config, cmd, max_output_bytes=_SERVED_OUTPUT_BYTES)
    )


HMC_RUN_COMMAND_SECURITY = ToolSecurity(
    effect="arbitrary-command",
    operation="command.run",
    target_kind="console",
)
validate_security(HMC_RUN_COMMAND_SECURITY, hmc_run_command)


async def configure_arbitrary_command_tool(
    enabled: bool,
    mcp: FastMCP,
    *,
    permits: Callable[[str], bool],
    authorize: Authorize,
) -> None:
    """Register the escape hatch only when both capability and policy gates allow it."""
    permitted = enabled and permits("hmc_run_command")
    registered = await mcp.local_provider.get_tool("hmc_run_command") is not None
    if permitted and not registered:
        mcp.tool(
            authorized(
                "hmc_run_command",
                HMC_RUN_COMMAND_SECURITY,
                hmc_run_command,
                authorize,
            ),
            annotations=annotations_for(HMC_RUN_COMMAND_SECURITY.effect),
        )
    elif not permitted and registered:
        mcp.local_provider.remove_tool("hmc_run_command")
