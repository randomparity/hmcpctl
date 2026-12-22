"""Validation and work limits for ambiguous resource resolution."""

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from .._resource_uuid import is_uuid, resource_uuid_key
from ..discovery_limits import (
    MAX_PARENT_DISCOVERY_SYSTEMS,
    PARENT_DISCOVERY_TIMEOUT_SECONDS,
)
from ..errors import HMCError

_MAX_STATE_TEXT = 100


def ambiguity_candidate_ids(
    entries: list[dict[str, Any]], resource_label: str, name: str
) -> list[str]:
    """Return distinct candidate UUIDs or reject incomplete HMC metadata."""
    candidate_ids: list[str] = []
    for entry in entries:
        uuid = entry.get("UUID")
        if not isinstance(uuid, str) or not is_uuid(uuid):
            raise ValueError(
                f"Cannot resolve ambiguous {resource_label} name {name!r}: "
                "candidate UUID metadata is incomplete or invalid"
            )
        candidate_ids.append(uuid)
    if len({resource_uuid_key(value) for value in candidate_ids}) != len(candidate_ids):
        raise ValueError(
            f"Cannot resolve ambiguous {resource_label} name {name!r}: "
            "candidate UUID metadata is not distinct"
        )
    return candidate_ids


def bounded_parent_systems(
    systems: list[Any], resource_label: str, name: str
) -> list[Any]:
    """Reject parent discovery whose outbound request fan-out is too large."""
    if len(systems) > MAX_PARENT_DISCOVERY_SYSTEMS:
        raise ValueError(
            f"Cannot resolve ambiguous {resource_label} name {name!r}: parent "
            f"discovery exceeds {MAX_PARENT_DISCOVERY_SYSTEMS} managed systems; "
            "supply managed-system scope"
        )
    return systems


async def ambiguous_parent_details(
    entries: list[dict[str, Any]],
    systems: list[Any],
    resource_label: str,
    name: str,
    list_children: Callable[[str], Awaitable[list[dict[str, Any]]]],
) -> str:
    """Resolve each ambiguous child to exactly one managed-system parent.

    *systems* are ``ManagedSystem/quick/All`` summaries: the full feed times out
    while a system has no connection (#1501). A system that is not operating is
    not read, and is named if a candidate is then left without a parent.
    """
    candidate_ids = ambiguity_candidate_ids(entries, resource_label, name)
    candidates = {resource_uuid_key(value): value for value in candidate_ids}
    parents: dict[str, list[tuple[str, str]]] = {key: [] for key in candidates}
    bounded_systems = bounded_parent_systems(systems, resource_label, name)
    unreadable: list[dict[str, Any]] = []
    active: set[str] = set()
    for system in bounded_systems:
        if isinstance(system, dict) and not system_operating(system.get("State")):
            unreadable.append(system)
            continue
        parent_uuid = system.get("UUID") if isinstance(system, dict) else None
        parent_name = system.get("SystemName") if isinstance(system, dict) else None
        if (
            not isinstance(parent_uuid, str)
            or not is_uuid(parent_uuid)
            or not isinstance(parent_name, str)
            or not parent_name.strip()
        ):
            raise ValueError(
                f"Cannot resolve ambiguous {resource_label} name {name!r}: "
                "cannot identify managed system from incomplete inventory metadata"
            )
        active.add(resource_uuid_key(parent_uuid))
    try:
        async with asyncio.timeout(PARENT_DISCOVERY_TIMEOUT_SECONDS):
            for system in _selected_summaries(bounded_systems, active).values():
                parent_uuid, parent_name = system["UUID"], system["SystemName"]
                for entry in await list_children(parent_uuid):
                    child = entry.get("UUID")
                    if not isinstance(child, str) or not is_uuid(child):
                        continue
                    matches = parents.get(resource_uuid_key(child))
                    if matches is not None:
                        matches.append((parent_name, parent_uuid))
    except TimeoutError as exc:
        raise ValueError(
            f"Cannot resolve ambiguous {resource_label} name {name!r}: parent "
            "discovery timed out; supply managed-system scope"
        ) from exc
    invalid = sorted(
        candidates[key] for key, matches in parents.items() if len(matches) != 1
    )
    if invalid:
        skipped = (
            "; these managed systems are not operating, so were not read: "
            + ", ".join(_summary_label(system) for system in unreadable)
            if unreadable
            else ""
        )
        raise ValueError(
            f"Cannot resolve ambiguous {resource_label} name {name!r}: candidates "
            f"{', '.join(invalid)} must each belong to exactly one managed system"
            f"{skipped}"
        )
    placements = sorted(
        (*matches[0], candidates[key]) for key, matches in parents.items()
    )
    return ", ".join(
        f"{child} on {system!r} ({parent})" for system, parent, child in placements
    )


def _state_text(value: object) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:_MAX_STATE_TEXT]
    return "unknown"


async def require_operating_system(
    list_system_summaries: Callable[[], Awaitable[list[Any]]],
    system_uuid: str,
    resources: str,
) -> None:
    """Refuse to read an empty per-system feed as empty unless the system operates.

    A managed system in recovery or with no connection answers its partition
    and VIOS feeds with HTTP 204 and no body (#1289), which reads the same as
    a system with none. Its ``State`` comes from ``ManagedSystem/quick/All``:
    ``ManagedSystem/{uuid}`` can time out for a system with no connection (#1500).
    """
    summary = summary_for(await list_system_summaries(), system_uuid)
    if system_operating(summary.get("State")):
        return
    state = _state_text(summary.get("State"))
    detail = _state_text(summary.get("StateDetail"))
    state_label = f"State {state!r}" + (
        "" if detail == "unknown" else f" (StateDetail {detail!r})"
    )
    name = _state_text(summary.get("SystemName"))
    system_label = system_uuid if name == "unknown" else f"{name!r} ({system_uuid})"
    raise HMCError(
        f"Cannot list {resources} on managed system {system_label}: it is in "
        f"{state_label}, and an empty {resources} feed cannot be trusted unless "
        "the system is operating; retry when it reconnects"
    )


def summary_for(summaries: list[Any], system_uuid: str) -> dict[str, Any]:
    """The quick/All summary whose ``UUID`` matches case-insensitively, or ``{}``."""
    wanted = resource_uuid_key(system_uuid)
    return _selected_summaries(summaries, {wanted}).get(wanted, {})


def _selected_summaries(
    summaries: list[Any], wanted: set[str]
) -> dict[str, dict[str, Any]]:
    """Keep one original row per selected identity, checking even non-operating aliases."""
    result: dict[str, dict[str, Any]] = {}
    for item in summaries:
        if not isinstance(item, Mapping):
            continue
        uuid = item.get("UUID")
        if not isinstance(uuid, str) or not is_uuid(uuid):
            continue
        key = resource_uuid_key(uuid)
        if key not in wanted:
            continue
        if key not in result:
            result[key] = item if isinstance(item, dict) else dict(item)
            continue
        # Python dictionary equality conflates JSON booleans with numbers.
        if json.dumps({**item, "UUID": key}, sort_keys=True) != json.dumps(
            {**result[key], "UUID": key}, sort_keys=True
        ):
            raise ValueError(f"Conflicting summaries for managed system {uuid}")
    return result


def system_operating(state: object) -> bool:
    """Whether a managed system's ``State`` reads ``operating``."""
    return isinstance(state, str) and state.strip().lower() == "operating"


def _summary_label(summary: object) -> str:
    if not isinstance(summary, dict):
        return "an unidentified managed system"
    name = _state_text(summary.get("SystemName"))
    uuid = _state_text(summary.get("UUID"))
    return f"{name!r} ({uuid}) in State {_state_text(summary.get('State'))!r}"


async def require_absence_provable(
    list_system_summaries: Callable[[], Awaitable[list[Any]]],
    resource_label: str,
    name: str,
) -> None:
    """Refuse to read an HMC-wide search miss as absent while a system cannot be read.

    The HMC-wide ``PartitionName`` searches answer 204 for a name on a system
    with no connection, the same as for a name that exists nowhere (#1309).
    """
    unreadable = [
        summary
        for summary in await list_system_summaries()
        if not isinstance(summary, dict) or not system_operating(summary.get("State"))
    ]
    if unreadable:
        raise HMCError(
            f"No {resource_label} named {name!r} was found on the readable managed "
            "systems, but these managed systems cannot be read: "
            f"{', '.join(_summary_label(summary) for summary in unreadable)}; "
            "supply a managed-system selector, or retry when they reconnect"
        )
