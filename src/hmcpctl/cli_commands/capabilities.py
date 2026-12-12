"""Local operation-maturity discovery for the CLI."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import cast

import typer

from hmcpctl.operation_maturity import OperationMaturity, operation_maturity_catalog
from hmcpctl.tool_catalog import TOOL_SECURITY
from hmcpctl.tool_security import ToolSecurity

from .output import VerbatimTable, console, print_json


def _capability_entries(
    tool_security: Mapping[str, ToolSecurity],
) -> list[tuple[dict[str, object], OperationMaturity]]:
    """Group tools by operation and project each operation's maturity once."""
    tools_by_operation: dict[str, list[str]] = defaultdict(list)
    for tool_name, security in tool_security.items():
        tools_by_operation[security.operation].append(tool_name)

    catalog = operation_maturity_catalog()
    fallback = OperationMaturity(
        "unrecorded", "never-on-hardware", "existing-runtime-guards"
    )
    rows: list[tuple[dict[str, object], OperationMaturity]] = []
    for operation in sorted(tools_by_operation):
        maturity = catalog.get(operation, fallback)
        row: dict[str, object] = {
            "operation": operation,
            "tools": sorted(tools_by_operation[operation]),
            **maturity.metadata(),
        }
        rows.append((row, maturity))
    return rows


def capability_rows(
    tool_security: Mapping[str, ToolSecurity],
) -> list[dict[str, object]]:
    """Return sorted public metadata rows from one packaged catalog read."""
    return [row for row, _ in _capability_entries(tool_security)]


def capabilities(
    as_json: bool = typer.Option(False, "--json", help="Output JSON"),
) -> None:
    """Show the packaged operation-maturity projection for registered tools."""
    entries = _capability_entries(TOOL_SECURITY)
    if as_json:
        print_json([row for row, _ in entries])
        return

    table = VerbatimTable()
    table.add_column("Operation")
    table.add_column("Tools")
    table.add_column("Implementation")
    table.add_column("Verification")
    table.add_column("Runtime eligibility")
    for row, maturity in entries:
        table.add_row(
            str(row["operation"]),
            ", ".join(cast(list[str], row["tools"])),
            str(row["implementation"]),
            maturity.label,
            str(row["runtime_eligibility"]),
        )
    console.print(table)
