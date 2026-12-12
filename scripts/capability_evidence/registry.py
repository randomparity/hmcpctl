"""Lazy discovery of capability handlers and source observation routes."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import ModuleType
from typing import cast

from capability_evidence import schema as capability_schema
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


def _source_value(node: ast.AST | None, constants: Mapping[str, object]) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    return None


def _module_observation_sites(
    module: ModuleType | None,
) -> set[tuple[str, int, str, str | None]]:
    if module is None:
        raise InventoryError("cannot resolve observation source module")
    tree = ast.parse(inspect.getsource(module))
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    sites: set[tuple[str, int, str, str | None]] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "record_verified"
        ):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        operation = keywords.get("operation")
        if not isinstance(operation, ast.Constant) or not isinstance(
            operation.value, str
        ):
            raise InventoryError("observation operation must be a literal")
        values = []
        arguments = [*node.args, None, None]
        for field in (
            arguments[0],
            keywords.get("scenario"),
            arguments[1],
        ):
            values.append(_source_value(field, constants))
        row, scenario, label = values
        if (
            type(row) is not int
            or row < 0
            or not capability_schema.matches(capability_schema.SCENARIO_ID, scenario)
        ):
            raise InventoryError(
                "observation row and scenario must resolve from source constants"
            )
        sites.add(
            (
                operation.value,
                row,
                cast(str, scenario),
                label if isinstance(label, str) else None,
            )
        )
    return sites


def discover_observation_sites() -> dict[tuple[str, int], str]:
    """Associate result-row identities with scenarios, independently of dispatch IDs."""
    from live_test.runner import _SCENARIO_MODULES

    sites: dict[tuple[str, int], str] = {}
    for module in _SCENARIO_MODULES:
        for operation, row, scenario, _ in _module_observation_sites(module):
            key = (operation, row)
            if key in sites and sites[key] != scenario:
                raise InventoryError(
                    "observation result-row identity has ambiguous scenarios"
                )
            sites[key] = scenario
    return sites


def discover_observation_labels() -> dict[tuple[str, int], set[str]]:
    """Resolve literal recording labels for observations without a registry tool."""
    from live_test.runner import _SCENARIO_MODULES

    labels: dict[tuple[str, int], set[str]] = {}
    for module in _SCENARIO_MODULES:
        for operation, row, _, label in _module_observation_sites(module):
            if label is not None:
                labels.setdefault((operation, row), set()).add(label)
    return labels
