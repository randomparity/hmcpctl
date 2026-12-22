"""Read partition-shaped collections system by system across the fleet (ADR 0197)."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_resolution import summary_for, system_operating
from hmcpctl.client.core import HMCClient
from hmcpctl.discovery_limits import MAX_PARENT_DISCOVERY_SYSTEMS
from hmcpctl.errors import HMCError, HMCTLSFingerprintError
from hmcpctl.resource_identity import is_uuid

__all__ = ["FleetListing", "UnreadableSystem"]

_logger = logging.getLogger(__name__)

#: Managed-system states for which LogicalPartition/quick/All was seen to answer (ADR 0248).
_QUICK_ALL_STATES = frozenset({"operating", "power off"})


@dataclass(frozen=True)
class UnreadableSystem:
    """A managed system a listing skipped, with the state that made it skip."""

    system_name: str | None
    system_uuid: str | None
    state: str | None
    detailed_state: str | None


@dataclass(frozen=True)
class FleetListing:
    """Entries read, and every managed system whose entries are absent from them."""

    entries: list[dict[str, Any]]
    unreadable_systems: list[UnreadableSystem] = field(default_factory=list)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def unreadable_system(system: object) -> UnreadableSystem | None:
    """None when the quick/All *system* summary can be read; otherwise its record."""
    summary = system if isinstance(system, dict) else {}
    uuid = summary.get("UUID")
    if (
        isinstance(uuid, str)
        and is_uuid(uuid)
        and system_operating(summary.get("State"))
    ):
        return None
    return UnreadableSystem(
        system_name=_text(summary.get("SystemName")),
        system_uuid=_text(uuid),
        state=_text(summary.get("State")),
        detailed_state=_text(summary.get("StateDetail")),
    )


def sparse_system_entry(summary: object) -> dict[str, Any]:
    """A ``ManagedSystem`` entry built from a quick/All summary alone (ADR 0197).

    The same envelope a parsed entry has, carrying only ``SystemName``, ``State``
    and ``StateDetail``: its ``State`` says why the rest is absent.
    """
    fields = summary if isinstance(summary, dict) else {}
    return {
        "UUID": fields.get("UUID"),
        "title": None,
        "link": None,
        "ResourceType": "ManagedSystem",
        "Resource": {
            key: fields.get(key) for key in ("SystemName", "State", "StateDetail")
        },
    }


async def system_entry(hmc: HMCClient, summary: object) -> dict[str, Any]:
    """An operating system's full entry; any other system's sparse entry.

    ``ManagedSystem/{uuid}`` timed out for a system with no connection (#1501).
    An operating system whose entry reads back empty also gets the sparse one.
    """
    if not isinstance(summary, dict) or unreadable_system(summary) is not None:
        return sparse_system_entry(summary)
    entry = await hmc.get_managed_system(summary["UUID"])
    return entry if entry is not None else sparse_system_entry(summary)


async def read_system_entry(hmc: HMCClient, system_uuid: str) -> dict[str, Any] | None:
    """:func:`system_entry` for one UUID; None when quick/All does not list it."""
    summary = summary_for(await hmc.list_system_summaries(), system_uuid)
    return await system_entry(hmc, summary) if summary else None


async def operating_system_entry(
    hmc: HMCClient, system_uuid: str, reading: str
) -> dict[str, Any] | None:
    """The full entry of an operating system; refuse any other promptly.

    *reading* names what the caller needs the entry for, in the refusal. None
    when quick/All does not list the system.
    """
    summary = summary_for(await hmc.list_system_summaries(), system_uuid)
    if not summary:
        return None
    skipped = unreadable_system(summary)
    if skipped is not None:
        name = skipped.system_name
        label = system_uuid if name is None else f"{name!r} ({system_uuid})"
        raise HMCError(
            f"Cannot read {reading} of managed system {label}: it is in State "
            f"{skipped.state or 'unknown'!r}; retry when it reconnects"
        )
    return await hmc.get_managed_system(system_uuid)


async def _stopped_operating(hmc: HMCClient, uuid: str) -> UnreadableSystem | None:
    """The record for a system that left `operating` after the inventory read."""
    try:
        summaries = await hmc.list_system_summaries()
    except HMCTLSFingerprintError:
        raise
    except HMCError:
        return None
    for summary in summaries:
        identity = summary.get("UUID") if isinstance(summary, dict) else None
        if (
            isinstance(identity, str)
            and is_uuid(identity)
            and resource_uuid_key(identity) == resource_uuid_key(uuid)
        ):
            return unreadable_system(summary)
    return None


async def read_fleet(
    hmc: HMCClient,
    read_system: Callable[[str], Awaitable[list[dict[str, Any]]]],
    resources: str,
) -> FleetListing:
    """Read each operating system's scoped feed, naming every system skipped.

    The HMC-wide partition and VIOS feeds time out while any one system has no
    connection, where the other systems' scoped feeds still answer (#1293). So
    does the full ManagedSystem feed, so the systems come from quick/All (#1309).
    """
    systems = await hmc.list_system_summaries()
    _refuse_oversized(systems, resources)
    return await _read_each_system(hmc, systems, read_system)


def _refuse_oversized(systems: list[Any], resources: str) -> None:
    if len(systems) > MAX_PARENT_DISCOVERY_SYSTEMS:
        raise ValueError(
            f"Cannot list {resources} across managed systems: discovery exceeds "
            f"{MAX_PARENT_DISCOVERY_SYSTEMS} managed systems; supply managed-system scope"
        )


async def _read_each_system(
    hmc: HMCClient,
    systems: list[Any],
    read_system: Callable[[str], Awaitable[list[dict[str, Any]]]],
) -> FleetListing:
    entries: list[dict[str, Any]] = []
    unreadable: list[UnreadableSystem] = []
    for system in systems:
        skipped = unreadable_system(system)
        if skipped is None:
            try:
                rows = await read_system(system["UUID"])
                entries.extend(
                    {
                        **entry,
                        "ManagedSystem": {
                            "UUID": system["UUID"],
                            "SystemName": system.get("SystemName"),
                        },
                    }
                    for entry in rows
                )
                continue
            except HMCTLSFingerprintError:
                raise
            except HMCError:
                skipped = await _stopped_operating(hmc, system["UUID"])
                if skipped is None:
                    raise
        unreadable.append(skipped)
    return FleetListing(entries, unreadable)


def _quick_all_ready(summary: object) -> bool:
    fields = summary if isinstance(summary, dict) else {}
    uuid, state = fields.get("UUID"), fields.get("State")
    return (
        isinstance(uuid, str)
        and is_uuid(uuid)
        and isinstance(state, str)
        and state.strip().lower() in _QUICK_ALL_STATES
    )


def _quick_all_entry(
    item: object, systems: list[Any], resource_type: str
) -> dict[str, Any] | None:
    """*item* in the parsed-entry envelope; None when it cannot be placed."""
    fields = item if isinstance(item, dict) else {}
    uuid, href = fields.get("UUID"), fields.get("AssociatedManagedSystem")
    _, marker, system_uuid = (
        href.rpartition("/ManagedSystem/") if isinstance(href, str) else ("", "", "")
    )
    if not (
        isinstance(uuid, str) and is_uuid(uuid) and marker and is_uuid(system_uuid)
    ):
        return None
    summary = summary_for(systems, system_uuid)
    return {
        "UUID": uuid,
        "title": None,
        "link": None,
        "ResourceType": resource_type,
        "Resource": fields,
        "ManagedSystem": {
            "UUID": summary.get("UUID", system_uuid),
            "SystemName": summary.get("SystemName", fields.get("SystemName")),
        },
    }


async def _read_quick_all(
    hmc: HMCClient, systems: list[Any], resource_type: str
) -> FleetListing | None:
    """The bulk listing, or None after logging why it cannot be used.

    The warning names only the failure's class or HTTP status: an HMC message
    would reach a terminal unsanitized (ADR 0248).
    """
    try:
        items = await hmc.list_quick_all(resource_type)
    except HMCTLSFingerprintError:
        raise
    except HMCError as exc:
        cause = (
            f"HTTP {exc.status_code}"
            if exc.status_code is not None
            else type(exc).__name__
        )
    else:
        entries = [_quick_all_entry(item, systems, resource_type) for item in items]
        if None not in entries:
            return FleetListing([entry for entry in entries if entry is not None])
        cause = "unplaceable item"
    _logger.warning(
        "%s/quick/All unusable (%s); reading each managed system instead",
        resource_type,
        cause,
    )
    return None


async def read_fleet_quick_all(
    hmc: HMCClient,
    resource_type: str,
    read_system: Callable[[str], Awaitable[list[dict[str, Any]]]],
    resources: str,
) -> FleetListing:
    """One ``{resource_type}/quick/All`` read when the fleet allows it (ADR 0248).

    Every system must be ``operating`` or ``power off``, the states that read
    was seen to answer for. Otherwise, or when that read fails or returns an
    item it cannot place, each system is read as :func:`read_fleet` does, from
    the same summaries.
    """
    systems = await hmc.list_system_summaries()
    _refuse_oversized(systems, resources)
    if systems and all(_quick_all_ready(summary) for summary in systems):
        listing = await _read_quick_all(hmc, systems, resource_type)
        if listing is not None:
            return listing
    return await _read_each_system(hmc, systems, read_system)
