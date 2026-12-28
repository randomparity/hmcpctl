"""Lazy discovery of capability handlers."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass

from capability_evidence.schema import InventoryError


@dataclass(frozen=True)
class RegistryTool:
    tool: str
    operation: str
    handler: str
    signature: str
    surfaces: tuple[str, ...]


def _bound_handlers() -> dict[str, Callable[..., object]]:
    """The handlers built only by a factory: gateway, inventory, plan, power, provision,
    reconfigure, decommission, inspect, handoff."""
    from fastmcp import FastMCP

    from hmcpctl.authorization.access_policy import AccessPolicy
    from hmcpctl.server_tools.gateway import gateway_handlers
    from hmcpctl.server_tools.inventory.logical import (
        INVENTORY_TOOL_NAME,
        inventory_handler,
    )
    from hmcpctl.server_tools.lpar.decommission import (
        DECOMMISSION_TOOL_NAME,
        decommission_handler,
    )
    from hmcpctl.server_tools.lpar.handoff import HANDOFF_TOOL_NAME, handoff_handler
    from hmcpctl.server_tools.lpar.inspect import INSPECT_TOOL_NAME, inspect_handler
    from hmcpctl.server_tools.lpar.plan import PLAN_TOOL_NAME, plan_handler
    from hmcpctl.server_tools.lpar.power import POWER_TOOL_NAME, power_handler
    from hmcpctl.server_tools.lpar.provision import (
        PROVISION_TOOL_NAME,
        provision_handler,
    )
    from hmcpctl.server_tools.lpar.reconfigure import (
        RECONFIGURE_TOOL_NAME,
        reconfigure_handler,
    )
    from hmcpctl.tool_catalog import TOOL_SECURITY

    bound = gateway_handlers(FastMCP(name="capability-inventory"), TOOL_SECURITY)
    handlers = {name: handler for name, (handler, _security) in bound.items()}
    factories = (
        (INVENTORY_TOOL_NAME, inventory_handler),
        (PLAN_TOOL_NAME, plan_handler),
        (POWER_TOOL_NAME, power_handler),
        (PROVISION_TOOL_NAME, provision_handler),
        (DECOMMISSION_TOOL_NAME, decommission_handler),
        (INSPECT_TOOL_NAME, inspect_handler),
        (HANDOFF_TOOL_NAME, handoff_handler),
    )
    for name, factory in factories:
        handlers[name] = factory(
            TOOL_SECURITY, lambda _name: False, lambda *_args: None
        )
    handlers[RECONFIGURE_TOOL_NAME] = reconfigure_handler(
        TOOL_SECURITY,
        AccessPolicy("inventory", "inventory", (), frozenset()),
        lambda *_args: None,
    )
    return handlers


def discover_registry() -> tuple[RegistryTool, ...]:
    from hmcpctl.server_tools import command, permissions
    from hmcpctl.server_tools.catalog import TOOL_MODULES
    from hmcpctl.tool_catalog import TOOL_SECURITY

    modules = (*TOOL_MODULES, command, permissions)
    composed = _bound_handlers()
    result: list[RegistryTool] = []
    for tool, security in sorted(TOOL_SECURITY.items()):
        if tool == "hmc_effective_permissions":
            result.append(
                RegistryTool(
                    tool=tool,
                    operation=security.operation,
                    handler="hmcpctl.server_tools.permissions.<composed>",
                    signature="()",
                    surfaces=("mcp",),
                )
            )
            continue
        handlers = list(
            {
                id(handler): handler
                for module in modules
                if hasattr(module, tool)
                for handler in (getattr(module, tool),)
            }.values()
        ) + ([composed[tool]] if tool in composed else [])
        if len(handlers) != 1:
            raise InventoryError(
                f"registry tool {tool!r} resolves to {len(handlers)} handlers"
            )
        handler = inspect.unwrap(handlers[0])
        result.append(
            RegistryTool(
                tool=tool,
                operation=security.operation,
                handler=f"{handler.__module__}.{handler.__name__}",
                signature=str(inspect.signature(handler)),
                surfaces=("mcp",),
            )
        )
    return tuple(result)
