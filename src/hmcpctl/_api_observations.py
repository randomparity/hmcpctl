"""Bounded LPAR inspection and declared handoff projections."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from typing import Any, Literal, get_args

from hmcpctl._api_workflow_models import (
    DeclaredNetwork,
    HandoffAdapter,
    StorageReference,
    reference,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.operations.logical.store import DEFAULT_CONNECTION
from hmcpctl.operations.lpar import handoff, inspect
from hmcpctl.operations.lpar.handoff import (
    DeclaredSource,
    HoldView,
    Identity,
    Ownership,
    References,
    Unverified,
)
from hmcpctl.operations.lpar.inspect import (
    Refcodes,
    Rmc,
    Section,
    SectionSource,
    ViosRead,
)
from hmcpctl.operations.lpar.provisioning.media import MAX_DNS, MAX_ROUTES, InstallRoute
from hmcpctl.tool_catalog import TOOL_SECURITY


@dataclass(frozen=True)
class Resources:
    current_memory_mib: int | None
    desired_memory_mib: int | None
    current_proc_units: float | None
    desired_proc_units: float | None
    desired_vcpus: int | None
    has_dedicated_processors: bool | None
    storage_source: SectionSource
    vios: list[ViosRead]
    mappings: tuple[StorageReference, ...]
    unresolved_mappings: int


@dataclass(frozen=True)
class LparInspection:
    connection: str
    id: str
    system_uuid: str
    uuid: str
    name: str | None
    partition_id: int | None
    state: str | None
    rmc: Rmc | None
    resources: Resources | None
    refcodes: Refcodes | None
    profile_drift: SectionSource | None
    next_actions: list[str]


@dataclass(frozen=True)
class Adapters:
    source: SectionSource
    items: tuple[HandoffAdapter, ...]


@dataclass(frozen=True)
class Observed:
    state: str | None
    rmc_state: str | None
    resources: Resources
    ownership: Ownership
    adapters: Adapters


@dataclass(frozen=True)
class Declared:
    source: DeclaredSource
    detail: str | None
    operation_id: str | None = None
    operation_state: str | None = None
    operation_outcome: str | None = None
    install_profile: str | None = None
    network: DeclaredNetwork | None = None
    login_user: str | None = None
    ssh_key_fingerprints: tuple[str, ...] = ()


@dataclass(frozen=True)
class HandoffDocument:
    identity: Identity
    references: References
    observed: Observed
    declared: Declared
    unverified: list[Unverified]
    hold: HoldView | None
    unfenced: list[str]
    unchecked_tools: list[str]


@dataclass(frozen=True)
class HandoffResult:
    action: Literal["prepare", "release"]
    hold: HoldView | None
    document: HandoffDocument | None


def _resources(source: inspect.Resources) -> Resources:
    return Resources(
        source.current_memory_mib,
        source.desired_memory_mib,
        source.current_proc_units,
        source.desired_proc_units,
        source.desired_vcpus,
        source.has_dedicated_processors,
        source.storage_source,
        source.vios,
        tuple(reference(item) for item in source.mappings),
        source.unresolved_mappings,
    )


async def inspect_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    include: tuple[Section, ...] | None = None,
) -> LparInspection:
    """Inspect the selected sections. Check each source before interpreting its rows."""
    sections = (
        inspect.DEFAULT_INCLUDE if include is None else tuple(dict.fromkeys(include))
    )
    if any(section not in get_args(Section) for section in sections):
        raise ValueError("unknown inspection section")
    source = await inspect.inspect_lpar(
        hmc,
        connection=DEFAULT_CONNECTION,
        admit=lambda _t, _a: None,
        system=system_name_or_uuid,
        lpar=lpar_name_or_uuid,
        include=sections,
        strict=True,
    )
    return LparInspection(
        source.connection,
        source.id,
        source.system_uuid,
        source.uuid,
        source.name,
        source.partition_id,
        source.state,
        source.rmc,
        _resources(source.resources) if source.resources else None,
        source.refcodes,
        source.profile_drift,
        source.next_actions,
    )


def _ipv4(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("missing address")
    return str(IPv4Address(value))


def _route(row: object, network: IPv4Network | None) -> InstallRoute:
    if not isinstance(row, dict):
        raise TypeError("invalid route")
    destination = row.get("destination")
    if not isinstance(destination, str) or "/" not in destination:
        raise ValueError("invalid destination")
    IPv4Network(destination)
    gateway = _ipv4(row.get("gateway"))
    if network and IPv4Address(gateway) not in network:
        raise ValueError("gateway outside subnet")
    return InstallRoute(destination, gateway)


def _network(values: dict[str, Any] | None) -> DeclaredNetwork | None:
    if values is None:
        return None
    address, routes, dns = (
        values.get("address"),
        values.get("routes"),
        values.get("dns"),
    )
    network = None
    if address is not None:
        if not isinstance(address, str) or "/" not in address:
            raise ValueError("invalid address")
        network = IPv4Interface(address).network
        if not network.prefixlen:
            raise ValueError("invalid prefix")
    if routes is not None and (
        not isinstance(routes, list) or len(routes) > MAX_ROUTES
    ):
        raise ValueError("invalid routes")
    if dns is not None and (not isinstance(dns, list) or len(dns) > MAX_DNS):
        raise ValueError("invalid DNS")
    return DeclaredNetwork(
        address,
        None if routes is None else tuple(_route(row, network) for row in routes),
        None if dns is None else tuple(_ipv4(value) for value in dns),
    )


def _declared(source: handoff.Declared) -> Declared:
    try:
        network = _network(source.network)
    except (ValueError, TypeError):
        return Declared("unavailable", "invalid recorded network", source.operation_id)
    return Declared(
        source.source,
        source.detail,
        source.operation_id,
        source.operation_state,
        source.operation_outcome,
        source.install_profile,
        network,
        source.login_user,
        source.ssh_key_fingerprints,
    )


def _document(doc: handoff.HandoffDocument) -> HandoffDocument:
    source = doc.observed
    adapters = Adapters(
        source.adapters.source,
        tuple(HandoffAdapter(**item) for item in source.adapters.items),
    )
    observed = Observed(
        source.state,
        source.rmc_state,
        _resources(source.resources),
        source.ownership,
        adapters,
    )
    return HandoffDocument(
        doc.identity,
        doc.references,
        observed,
        _declared(doc.declared),
        doc.unverified,
        doc.hold,
        doc.unfenced,
        doc.unchecked_tools,
    )


async def prepare_host_handoff(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    action: Literal["prepare", "release"],
    hold: bool = False,
    consumer_label: str | None = None,
    hold_id: str | None = None,
) -> HandoffResult:
    """Observe host facts and optionally place or release a cooperating local hold."""
    if action not in ("prepare", "release") or not isinstance(hold, bool):
        raise ValueError("handoff requires prepare or release and a boolean hold")
    handoff.check_inputs(action, hold, consumer_label, hold_id)
    agent = hmc.config.agent_id or "hmcpctl"
    if action == "release":
        result = await handoff.release_handoff(
            hmc,
            agent_id=agent,
            system=system_name_or_uuid,
            lpar=lpar_name_or_uuid,
            hold_id=hold_id,
            strict=True,
        )
    else:
        result = await handoff.prepare_handoff(
            hmc,
            connection=DEFAULT_CONNECTION,
            agent_id=agent,
            admit=lambda _t, _a: None,
            system=system_name_or_uuid,
            lpar=lpar_name_or_uuid,
            consumer_label=consumer_label,
            unchecked_tools=handoff.unchecked_tools(TOOL_SECURITY),
            strict=True,
        )
    return HandoffResult(
        result.action,
        result.hold,
        _document(result.document) if result.document else None,
    )
