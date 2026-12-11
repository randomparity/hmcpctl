"""Project independent implementation, historical hardware and exact-tag evidence."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Any

import hardware_history

from capability_evidence.registry import RegistryTool


def render_runtime_projection(
    records: Sequence[Mapping[str, object]],
    registry: Collection[RegistryTool],
    history: list[dict[str, Any]],
    release: Mapping[str, Mapping[str, object]] | None = None,
) -> str:
    """Derive immutable packaged presentation without currency or admission rules."""
    registered = {tool.operation for tool in registry}
    views = hardware_history.observation_views(history)
    releases = release or {}
    operations = []
    for record in sorted(records, key=lambda row: str(row["operation"])):
        operation = str(record["operation"])
        if operation not in registered:
            continue
        implementation = record["implementation"]
        assert isinstance(implementation, dict)
        observed = views.get(operation, {"first": [], "last": []})
        exact = releases.get(operation)
        state = (
            f"verified-at-{exact['tag']}"
            if exact
            else "hardware-verified"
            if observed["last"]
            else "never-on-hardware"
        )
        operations.append(
            {
                "operation": operation,
                "implementation": implementation["state"],
                "verification": state,
                **observed,
                "release": exact,
            }
        )
    return (
        json.dumps(
            {
                "format_version": 2,
                "runtime_eligibility": "existing-runtime-guards",
                "operations": operations,
            },
            indent=2,
        )
        + "\n"
    )


def write_runtime_projection(path: Path, document: str) -> None:
    """Atomically replace the generated runtime projection."""
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", text=True
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(document)
        temporary.replace(path)
    except OSError:
        temporary.unlink(missing_ok=True)
        raise
