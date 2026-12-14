"""Presentation-neutral, verified SSH network workflows."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast, get_args

from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.documents.lpar_io import validate_capacity_percent
from hmcpctl.errors import HMCOperationError, HMCValidationError
from hmcpctl.operations.lpar.ownership import (
    MutationTarget,
    resolve_and_authorize_lpar_names,
)
from hmcpctl.operations.virtualization.pcie import (
    eth_capacity_granularity,
    require_admitted_environment,
    require_capacity_granularity,
)
from hmcpctl.ssh.commands import require_command_safe_text
from hmcpctl.ssh.io_inventory import (
    list_fc_ports as _list_fc_ports,
)
from hmcpctl.ssh.io_inventory import (
    list_sea_adapters as _list_sea_adapters,
)
from hmcpctl.ssh.selectors import resolve_ssh_names
from hmcpctl.ssh.sriov import (
    list_sriov_adapter_rows,
    list_sriov_configured_logical_port_rows,
    list_sriov_physical_port_rows,
)
from hmcpctl.ssh.transport import HMCCLIError
from hmcpctl.ssh.vnic import (
    add_vnic_backing,
    build_vnic_add_attributes,
    build_vnic_update_attributes,
    list_vnic_backing_rows,
    list_vnic_rows,
    read_vios_identity,
    remove_vnic_slot,
    update_vnic_slot_policy,
)
from hmcpctl.ssh.vnic import (
    list_vnics as _list_vnics,
)

from .vnic_policy import (
    VnicPolicy,
    VnicPolicyVerification,
    creation_policy,
    observed_policy,
    policy_attributes,
    validated_policy,
    verify_policy,
)

__all__ = [
    "VnicBackingSelector",
    "VnicBackingSnapshot",
    "VnicCapabilityError",
    "VnicChangeResult",
    "VnicPartialError",
    "VnicPolicyChange",
    "VnicPolicyField",
    "VnicPolicyUpdateResult",
    "VnicSnapshot",
    "add_vnic",
    "list_fc_ports",
    "list_sea_adapters",
    "list_vnics",
    "remove_vnic",
    "update_vnic_policy",
]


@dataclass(frozen=True)
class VnicBackingSelector:
    vios_name: str = field(metadata={"description": "VIOS partition name."})
    vios_lpar_id: str = field(metadata={"description": "VIOS partition ID."})
    adapter_id: str = field(metadata={"description": "SR-IOV adapter identifier."})
    physical_port_id: str = field(metadata={"description": "Physical-port identifier."})
    capacity_percent: Decimal = field(
        metadata={"description": "Requested decimal capacity percentage."}
    )


@dataclass(frozen=True)
class VnicBackingSnapshot:
    vios_name: str
    vios_lpar_id: str
    adapter_id: str
    physical_port_id: str
    logical_port_id: str
    capacity_percent: Decimal
    desired_capacity_percent: Decimal
    maximum_capacity_percent: Decimal
    desired_maximum_capacity_percent: Decimal
    failover_priority: str
    is_active: bool
    status: str


@dataclass(frozen=True)
class VnicSnapshot:
    lpar_name: str
    lpar_id: str
    slot_num: str
    port_vlan_id: int
    backing_devices: tuple[VnicBackingSnapshot, ...]
    policy: VnicPolicy = field(default_factory=VnicPolicy, compare=False)


@dataclass(frozen=True)
class VnicChangeResult:
    operation: Literal["add", "remove"]
    mutation_dispatched: bool
    changed: bool | None
    selector: VnicBackingSelector | None
    slot_num: str | None
    vnic_before: tuple[VnicSnapshot, ...]
    backing_before: tuple[VnicBackingSnapshot, ...]
    vnic_after: tuple[VnicSnapshot, ...]
    backing_after: tuple[VnicBackingSnapshot, ...]
    vnic_after_read_succeeded: bool
    backing_after_read_succeeded: bool
    output: str
    errors: tuple[str, ...]
    policy_verification: VnicPolicyVerification = field(
        default_factory=VnicPolicyVerification
    )


@dataclass(frozen=True)
class VnicPolicyUpdateResult:
    operation: Literal["update_policy"]
    slot_num: str
    mutation_dispatched: bool
    changed: bool | None
    record: str
    submission: Literal["not_submitted", "completed", "rejected", "unknown"]
    refusal_code: str | None
    vnic_before: VnicSnapshot
    vnic_after: VnicSnapshot | None
    readback: VnicPolicyVerification
    preservation: Literal["not_applicable", "unchanged", "drifted", "unavailable"]
    drifted_fields: tuple[str, ...]
    output: str
    errors: tuple[str, ...]


@dataclass(frozen=True)
class _VnicPreflightContext:
    system_name: str
    lpar_name: str
    vnics: tuple[VnicSnapshot, ...]
    backings: tuple[VnicBackingSnapshot, ...]
    used_capacity: Decimal
    granularity: Decimal | None


@dataclass(frozen=True)
class _VnicReadback:
    vnics: tuple[VnicSnapshot, ...]
    backings: tuple[VnicBackingSnapshot, ...]
    vnic_succeeded: bool
    backing_succeeded: bool
    errors: tuple[str, ...]
    cause: Exception | None


class VnicCapabilityError(HMCValidationError):
    """Raised when evidence does not admit a requested mutation."""


class VnicPartialError(HMCOperationError):
    """Raised when a dispatched mutation cannot be fully reconciled."""

    def __init__(self, message: str, result: VnicChangeResult | VnicPolicyUpdateResult):
        super().__init__(message)
        self.result = result


async def list_fc_ports(
    hmc: HMCClient, lpar_name_or_uuid: str | None = None, *, system_name_or_uuid: str
) -> list[dict[str, str]]:
    """List Fibre Channel ports, optionally scoped to one LPAR."""
    config = hmc.config
    system_name, lpar_name = await resolve_ssh_names(
        hmc, system_name_or_uuid, lpar_name_or_uuid
    )
    return await _list_fc_ports(config, system_name, lpar_name)


async def list_sea_adapters(
    hmc: HMCClient, lpar_name_or_uuid: str | None = None, *, system_name_or_uuid: str
) -> list[dict[str, str]]:
    """List shared Ethernet adapters, optionally scoped to one LPAR."""
    config = hmc.config
    system_name, lpar_name = await resolve_ssh_names(
        hmc, system_name_or_uuid, lpar_name_or_uuid
    )
    return await _list_sea_adapters(config, system_name, lpar_name)


async def list_vnics(
    hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str
) -> list[dict[str, object]]:
    """List vNICs on an LPAR."""
    config = hmc.config
    system_name, lpar_name = await resolve_ssh_names(
        hmc, system_name_or_uuid, lpar_name_or_uuid
    )
    return await _list_vnics(config, system_name, lpar_name)


def _decimal(value: str, field: str) -> Decimal:
    try:
        result = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(f"{field} must be a decimal percentage") from error
    if not result.is_finite():
        raise ValueError(f"{field} must be a finite decimal percentage")
    return result


def _validate_vnic_backing_selector(
    selector: VnicBackingSelector,
) -> VnicBackingSelector:
    return VnicBackingSelector(
        require_command_safe_text(selector.vios_name, "vios_name"),
        require_command_safe_text(selector.vios_lpar_id, "vios_lpar_id"),
        require_command_safe_text(selector.adapter_id, "adapter_id"),
        require_command_safe_text(selector.physical_port_id, "physical_port_id"),
        validate_capacity_percent(selector.capacity_percent),
    )


def _parse_backing_snapshot(row: dict[str, str]) -> VnicBackingSnapshot:
    if row["type"] != "sriov":
        raise ValueError("vNIC backing row type must be sriov")
    return VnicBackingSnapshot(
        row["lpar_name"],
        row["lpar_id"],
        row["adapter_id"],
        row["physical_port_id"],
        row["logical_port_id"],
        _decimal(row["capacity"], "capacity"),
        _decimal(row["desired_capacity"], "desired_capacity"),
        _decimal(row["max_capacity"], "max_capacity"),
        _decimal(row["desired_max_capacity"], "desired_max_capacity"),
        row["failover_priority"],
        row["is_active"] == "1",
        row["status"],
    )


def _parse_backing_states(value: str) -> dict[str, tuple[bool, str]]:
    """Map logical port ID to (is_active, status) from ``sriov/<port>/<0|1>/<status>``."""
    states: dict[str, tuple[bool, str]] = {}
    for record in value.split(","):
        parts = record.split("/")
        if len(parts) != 4 or parts[0] != "sriov" or parts[2] not in ("0", "1"):
            raise ValueError("vNIC backing_device_states row has an unsupported shape")
        if parts[1] in states:
            raise ValueError("vNIC backing_device_states repeats a logical port")
        states[parts[1]] = (parts[2] == "1", parts[3])
    return states


def _parse_embedded_backings(
    value: str, states_value: str
) -> tuple[VnicBackingSnapshot, ...]:
    if not value.strip() or value == "none":
        return ()
    states = _parse_backing_states(states_value)
    result: list[VnicBackingSnapshot] = []
    for record in value.split(","):
        parts = record.split("/")
        if len(parts) != 11 or parts[0] != "sriov":
            raise ValueError("vNIC backing_devices row has an unsupported shape")
        if parts[5] not in states:
            raise ValueError(
                "vNIC backing_device_states has no record for a backing_devices port"
            )
        is_active, status = states[parts[5]]
        result.append(
            VnicBackingSnapshot(
                parts[1],
                parts[2],
                parts[3],
                parts[4],
                parts[5],
                _decimal(parts[6], "capacity"),
                _decimal(parts[7], "desired_capacity"),
                _decimal(parts[9], "max_capacity"),
                _decimal(parts[10], "desired_max_capacity"),
                parts[8],
                is_active,
                status,
            )
        )
    if len(states) != len(result):
        raise ValueError(
            "vNIC backing_device_states has a record for no backing_devices port"
        )
    return tuple(result)


def _parse_vnic_snapshots(rows: list[dict[str, str]]) -> tuple[VnicSnapshot, ...]:
    result = tuple(
        VnicSnapshot(
            row["lpar_name"],
            row["lpar_id"],
            row["slot_num"],
            int(row["port_vlan_id"]),
            _parse_embedded_backings(
                row["backing_devices"], row["backing_device_states"]
            ),
            observed_policy(row),
        )
        for row in rows
    )
    slots = [item.slot_num for item in result]
    if len(slots) != len(set(slots)):
        raise ValueError("duplicate vNIC slot inventory rows")
    return result


def _backing_matches_selector(
    item: VnicBackingSnapshot, selector: VnicBackingSelector
) -> bool:
    return (
        item.vios_name,
        item.vios_lpar_id,
        item.adapter_id,
        item.physical_port_id,
        item.desired_capacity_percent,
    ) == (
        selector.vios_name,
        selector.vios_lpar_id,
        selector.adapter_id,
        selector.physical_port_id,
        selector.capacity_percent,
    )


def _vnic_contains_backing_identity(
    vnic: VnicSnapshot, backing: VnicBackingSnapshot
) -> bool:
    return any(_same_backing_identity(item, backing) for item in vnic.backing_devices)


def _same_backing_identity(
    left: VnicBackingSnapshot, right: VnicBackingSnapshot
) -> bool:
    return (
        left.vios_name,
        left.vios_lpar_id,
        left.adapter_id,
        left.physical_port_id,
        left.logical_port_id,
        left.capacity_percent,
        left.desired_capacity_percent,
    ) == (
        right.vios_name,
        right.vios_lpar_id,
        right.adapter_id,
        right.physical_port_id,
        right.logical_port_id,
        right.capacity_percent,
        right.desired_capacity_percent,
    )


def _active_matching_backing_pairs(
    vnics: tuple[VnicSnapshot, ...],
    backings: tuple[VnicBackingSnapshot, ...],
    selector: VnicBackingSelector,
    vlan: int,
) -> list[tuple[VnicSnapshot, VnicBackingSnapshot]]:
    return [
        (vnic, backing)
        for vnic in vnics
        if vnic.port_vlan_id == vlan
        for backing in backings
        if _backing_matches_selector(backing, selector)
        and _vnic_contains_backing_identity(vnic, backing)
        and backing.is_active
        and backing.status == "Operational"
    ]


def _matching_vnics(
    vnics: tuple[VnicSnapshot, ...], selector: VnicBackingSelector, vlan: int
) -> tuple[VnicSnapshot, ...]:
    return tuple(
        vnic
        for vnic in vnics
        if vnic.port_vlan_id == vlan
        and any(
            _backing_matches_selector(item, selector) for item in vnic.backing_devices
        )
    )


def _correlated_matching_backings(
    vnics: tuple[VnicSnapshot, ...],
    backings: tuple[VnicBackingSnapshot, ...],
    selector: VnicBackingSelector,
) -> tuple[VnicBackingSnapshot, ...]:
    return tuple(
        item
        for item in backings
        if _backing_matches_selector(item, selector)
        and any(_vnic_contains_backing_identity(vnic, item) for vnic in vnics)
    )


def _reconciled_logical_ports(
    direct: list[dict[str, str]],
    backings: tuple[VnicBackingSnapshot, ...],
) -> dict[tuple[str, str], tuple[str, Decimal]]:
    direct_observations: dict[tuple[str, str], tuple[str, Decimal]] = {}
    for row in direct:
        key = row["adapter_id"], row["logical_port_id"]
        observation = row["phys_port_id"], _decimal(row["capacity"], "capacity")
        if key in direct_observations:
            raise ValueError("duplicate direct logical-port inventory")
        direct_observations[key] = observation
    backing_observations: dict[tuple[str, str], tuple[str, Decimal]] = {}
    for item in backings:
        key = item.adapter_id, item.logical_port_id
        observation = item.physical_port_id, item.desired_capacity_percent
        if key in backing_observations:
            raise ValueError("duplicate backing logical-port inventory")
        backing_observations[key] = observation
    for key in direct_observations.keys() & backing_observations.keys():
        if direct_observations[key] != backing_observations[key]:
            raise ValueError("conflicting cross-projection logical-port capacity")
    return direct_observations | backing_observations


def _used_port_capacity(
    observations: dict[tuple[str, str], tuple[str, Decimal]],
    selector: VnicBackingSelector,
) -> Decimal:
    return sum(
        (
            capacity
            for (adapter, _), (port, capacity) in observations.items()
            if adapter == selector.adapter_id and port == selector.physical_port_id
        ),
        Decimal(),
    )


async def _preflight_add(
    hmc: HMCClient,
    system_name_or_uuid: str,
    lpar_name_or_uuid: str | MutationTarget,
    selector: VnicBackingSelector,
    ownership_override: bool,
) -> _VnicPreflightContext:
    system_name, lpar_name = await resolve_and_authorize_lpar_names(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    config = hmc.config
    await require_admitted_environment(config, system_name)
    identity = await read_vios_identity(config, system_name, selector.vios_name)
    if (
        identity["name"] != selector.vios_name
        or identity["lpar_id"] != selector.vios_lpar_id
        or identity["lpar_env"] != "vioserver"
    ):
        raise VnicCapabilityError(
            "selected VIOS name, ID, or partition type does not match inventory"
        )
    adapters = [
        row
        for row in await list_sriov_adapter_rows(config, system_name)
        if row["adapter_id"] == selector.adapter_id
    ]
    if (
        len(adapters) != 1
        or adapters[0]["config_state"] != "sriov"
        or adapters[0]["functional_state"] != "1"
    ):
        raise VnicCapabilityError("adapter is not in healthy SR-IOV mode")
    ports = [
        row
        for row in await list_sriov_physical_port_rows(
            config, system_name, selector.adapter_id
        )
        if row["phys_port_id"] == selector.physical_port_id
    ]
    if len(ports) != 1 or ports[0]["state"] != "1":
        raise VnicCapabilityError("physical port is unavailable or mismatched")
    granularity = eth_capacity_granularity(ports[0])
    direct = await list_sriov_configured_logical_port_rows(
        config, system_name, selector.adapter_id
    )
    before = _parse_vnic_snapshots(await list_vnic_rows(config, system_name, lpar_name))
    backings = tuple(
        _parse_backing_snapshot(row)
        for row in await list_vnic_backing_rows(config, system_name)
    )
    observations = _reconciled_logical_ports(direct, backings)
    return _VnicPreflightContext(
        system_name,
        lpar_name,
        before,
        backings,
        _used_port_capacity(observations, selector),
        granularity,
    )


async def _read_vnic_state_after_mutation(
    config: HMCConfig, system: str, lpar: str
) -> _VnicReadback:
    vnics: tuple[VnicSnapshot, ...] = ()
    backings: tuple[VnicBackingSnapshot, ...] = ()
    v_ok = b_ok = False
    errors: list[str] = []
    cause: Exception | None = None
    try:
        vnics = _parse_vnic_snapshots(await list_vnic_rows(config, system, lpar))
        v_ok = True
    except Exception as error:  # noqa: BLE001 - captured into the readback result and reconciled by the caller
        cause = error
        errors.append(f"vNIC reconciliation read failed: {error}")
    try:
        backings = tuple(
            _parse_backing_snapshot(row)
            for row in await list_vnic_backing_rows(config, system)
        )
        b_ok = True
    except Exception as error:  # noqa: BLE001 - captured into the readback result and reconciled by the caller
        cause = cause or error
        errors.append(f"backing reconciliation read failed: {error}")
    return _VnicReadback(vnics, backings, v_ok, b_ok, tuple(errors), cause)


def _add_payload(selector: VnicBackingSelector) -> str:
    return "/".join(
        (
            "sriov",
            selector.vios_name,
            selector.vios_lpar_id,
            selector.adapter_id,
            selector.physical_port_id,
            str(selector.capacity_percent),
        )
    )


def _reconcile_add(
    context: _VnicPreflightContext,
    readback: _VnicReadback,
    selector: VnicBackingSelector,
    port_vlan_id: int,
    output: str,
    mutation_errors: list[str],
    selected_policy: VnicPolicy,
) -> VnicChangeResult:
    errors = [*mutation_errors, *readback.errors]
    candidates = _matching_vnics(context.vnics, selector, port_vlan_id)
    backing_before = _correlated_matching_backings(
        candidates, context.backings, selector
    )
    before_slots = {item.slot_num for item in context.vnics}
    matching_after = (
        _matching_vnics(readback.vnics, selector, port_vlan_id)
        if readback.vnic_succeeded
        else ()
    )
    backing_after = (
        _correlated_matching_backings(matching_after, readback.backings, selector)
        if readback.vnic_succeeded and readback.backing_succeeded
        else ()
    )
    observed_new = tuple(
        item for item in matching_after if item.slot_num not in before_slots
    )
    new_pairs = tuple(
        pair
        for pair in _active_matching_backing_pairs(
            readback.vnics, readback.backings, selector, port_vlan_id
        )
        if pair[0].slot_num not in before_slots
    )
    final = (
        readback.vnic_succeeded
        and readback.backing_succeeded
        and len(observed_new) == 1
        and len(new_pairs) == 1
        and len(backing_after) == 1
    )
    unchanged = (
        readback.vnic_succeeded
        and readback.backing_succeeded
        and matching_after == candidates
        and backing_after == backing_before
    )
    if not final:
        errors.append(
            "add reconciliation did not prove exactly one new active Operational backing"
        )
    policy_verification = verify_policy(
        selected_policy, observed_new[0].policy if len(observed_new) == 1 else None
    )
    if policy_verification.status in ("mismatched", "unavailable"):
        errors.append("selected vNIC creation policies could not be verified")
    return VnicChangeResult(
        operation="add",
        mutation_dispatched=True,
        changed=True if final else False if unchanged else None,
        selector=selector,
        slot_num=observed_new[0].slot_num if len(observed_new) == 1 else None,
        vnic_before=candidates,
        backing_before=backing_before,
        vnic_after=matching_after,
        backing_after=backing_after,
        vnic_after_read_succeeded=readback.vnic_succeeded,
        backing_after_read_succeeded=readback.backing_succeeded,
        output=output,
        errors=tuple(errors),
        policy_verification=policy_verification,
    )


def _reconcile_remove(
    selected: tuple[VnicSnapshot, ...],
    correlated: tuple[VnicBackingSnapshot, ...],
    selector: VnicBackingSelector,
    slot_num: str,
    readback: _VnicReadback,
    output: str,
    mutation_errors: list[str],
) -> VnicChangeResult:
    captured = correlated[0]
    errors = [*mutation_errors, *readback.errors]
    matching_after = (
        tuple(item for item in readback.vnics if item.slot_num == slot_num)
        if readback.vnic_succeeded
        else ()
    )
    backing_after = (
        tuple(
            item for item in readback.backings if _same_backing_identity(item, captured)
        )
        if readback.backing_succeeded
        else ()
    )
    final = (
        readback.vnic_succeeded
        and readback.backing_succeeded
        and not matching_after
        and not backing_after
    )
    unchanged = (
        readback.vnic_succeeded
        and readback.backing_succeeded
        and selected[0] in readback.vnics
        and bool(backing_after)
    )
    if not final:
        errors.append(
            "remove reconciliation did not prove the slot and captured backing absent"
        )
    return VnicChangeResult(
        operation="remove",
        mutation_dispatched=True,
        changed=True if final else False if unchanged else None,
        selector=selector,
        slot_num=slot_num,
        vnic_before=selected,
        backing_before=correlated,
        vnic_after=matching_after,
        backing_after=backing_after,
        vnic_after_read_succeeded=readback.vnic_succeeded,
        backing_after_read_succeeded=readback.backing_succeeded,
        output=output,
        errors=tuple(errors),
    )


async def add_vnic(
    hmc: HMCClient,
    lpar_name_or_uuid: str | MutationTarget,
    selector: VnicBackingSelector,
    port_vlan_id: int,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
    policy: VnicPolicy = VnicPolicy(),
) -> VnicChangeResult:
    """Add one vNIC backing with optional selected-policy verification.

    Omitted policies retain HMC defaults. Explicit zero/false remain selected;
    list policies accept nonempty unique members or all/none. Policy evidence is
    independent of the topology outcome, including in partial results. The
    policy is validated here, so a directly constructed ``VnicPolicy`` is held
    to the same rules as one built by ``creation_policy``.

    Raises:
        ValueError: If selectors, VLAN, policy, capacity granularity, or available
            capacity are invalid.
        VnicCapabilityError: If current inventory forbids the mutation.
        VnicPartialError: If a dispatched mutation cannot be reconciled.
    """
    selector = _validate_vnic_backing_selector(selector)
    if type(port_vlan_id) is not int or not 0 <= port_vlan_id <= 4094:
        raise ValueError("port_vlan_id must be an integer between 0 and 4094")
    selected_policy = validated_policy(policy)
    selected_attributes = policy_attributes(selected_policy)
    if selected_attributes:
        build_vnic_add_attributes(
            _add_payload(selector), port_vlan_id, selected_attributes
        )
    context = await _preflight_add(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        selector,
        ownership_override,
    )
    candidates = _matching_vnics(context.vnics, selector, port_vlan_id)
    matching_backing_before = _correlated_matching_backings(
        candidates, context.backings, selector
    )
    pairs = _active_matching_backing_pairs(
        candidates, matching_backing_before, selector, port_vlan_id
    )
    if len(pairs) == 1 and len(candidates) == 1 and len(matching_backing_before) == 1:
        policy_verification = verify_policy(selected_policy, candidates[0].policy)
        if policy_verification.status in ("mismatched", "unavailable"):
            raise VnicCapabilityError(
                "existing matching vNIC selected policies are mismatched or unavailable; "
                "inspect the existing slot instead of adding another vNIC"
            )
        return VnicChangeResult(
            operation="add",
            mutation_dispatched=False,
            changed=False,
            selector=selector,
            slot_num=pairs[0][0].slot_num,
            vnic_before=candidates,
            backing_before=matching_backing_before,
            vnic_after=candidates,
            backing_after=matching_backing_before,
            vnic_after_read_succeeded=True,
            backing_after_read_succeeded=True,
            output="",
            errors=(),
            policy_verification=policy_verification,
        )
    if pairs or candidates or matching_backing_before:
        raise VnicCapabilityError(
            "existing matching vNIC inventory is ambiguous or degraded"
        )
    require_capacity_granularity(selector.capacity_percent, context.granularity)
    if context.used_capacity + selector.capacity_percent > 100:
        raise ValueError(f"capacity exhausted: {context.used_capacity}% used of 100%")
    payload = _add_payload(selector)
    output = ""
    errors: list[str] = []
    mutation_error: Exception | None = None
    try:
        output = await add_vnic_backing(
            hmc.config,
            context.system_name,
            context.lpar_name,
            payload,
            port_vlan_id,
            **({"policy": selected_attributes} if selected_attributes else {}),
        )
    except Exception as error:  # noqa: BLE001 - captured into the readback result and reconciled by the caller
        mutation_error = error
        errors.append(f"mutation failed: {error}")
    readback = await _read_vnic_state_after_mutation(
        hmc.config, context.system_name, context.lpar_name
    )
    result = _reconcile_add(
        context, readback, selector, port_vlan_id, output, errors, selected_policy
    )
    if result.errors:
        partial = VnicPartialError("vNIC add could not be fully verified", result)
        cause = mutation_error or readback.cause
        if cause is not None:
            raise partial from cause
        raise partial
    return result


async def remove_vnic(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    slot_num: str,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
) -> VnicChangeResult:
    """Remove a vNIC slot and reconcile the resulting state.

    Raises:
        ValueError: If ``slot_num`` is unsafe.
        VnicCapabilityError: If current inventory forbids the mutation.
        VnicPartialError: If a dispatched mutation cannot be reconciled.
    """
    slot_num = require_command_safe_text(slot_num, "slot_num")
    system_name, lpar_name = await resolve_and_authorize_lpar_names(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    await require_admitted_environment(hmc.config, system_name)
    all_vnics = _parse_vnic_snapshots(
        await list_vnic_rows(hmc.config, system_name, lpar_name)
    )
    all_backings = tuple(
        _parse_backing_snapshot(row)
        for row in await list_vnic_backing_rows(hmc.config, system_name)
    )
    selected = tuple(item for item in all_vnics if item.slot_num == slot_num)
    if not selected:
        return VnicChangeResult(
            operation="remove",
            mutation_dispatched=False,
            changed=False,
            selector=None,
            slot_num=slot_num,
            vnic_before=(),
            backing_before=(),
            vnic_after=(),
            backing_after=(),
            vnic_after_read_succeeded=True,
            backing_after_read_succeeded=True,
            output="",
            errors=(),
        )
    if len(selected[0].backing_devices) != 1:
        raise VnicCapabilityError(
            "selected vNIC does not have exactly one embedded backing"
        )
    correlated = tuple(
        item
        for item in all_backings
        if _vnic_contains_backing_identity(selected[0], item)
    )
    if (
        len(correlated) != 1
        or not correlated[0].is_active
        or correlated[0].status != "Operational"
    ):
        raise VnicCapabilityError(
            "selected vNIC does not have exactly one active Operational backing"
        )
    captured = correlated[0]
    selector = VnicBackingSelector(
        captured.vios_name,
        captured.vios_lpar_id,
        captured.adapter_id,
        captured.physical_port_id,
        captured.desired_capacity_percent,
    )
    output = ""
    errors: list[str] = []
    mutation_error: Exception | None = None
    try:
        output = await remove_vnic_slot(hmc.config, system_name, lpar_name, slot_num)
    except Exception as error:  # noqa: BLE001 - captured into the readback result and reconciled by the caller
        mutation_error = error
        errors.append(f"mutation failed: {error}")
    readback = await _read_vnic_state_after_mutation(hmc.config, system_name, lpar_name)
    result = _reconcile_remove(
        selected, correlated, selector, slot_num, readback, output, errors
    )
    if result.errors:
        partial = VnicPartialError("vNIC remove could not be fully verified", result)
        cause = mutation_error or readback.cause
        if cause is not None:
            raise partial from cause
        raise partial
    return result


_UPDATE_LISTS = ("allowed_vlan_ids", "allowed_os_mac_addrs")


VnicPolicyField = Literal[
    "port_vlan_id",
    "pvid_priority",
    "auto_priority_failover",
    "add_allowed_vlan_ids",
    "add_allowed_os_mac_addrs",
]


@dataclass(frozen=True, slots=True)
class VnicPolicyChange:
    """One validated policy mutation for an existing vNIC slot."""

    field: VnicPolicyField
    value: int | bool | tuple[int, ...] | tuple[str, ...]


def vnic_policy_change(
    *,
    port_vlan_id: int | None = None,
    pvid_priority: int | None = None,
    auto_priority_failover: bool | None = None,
    add_allowed_vlan_ids: list[int] | None = None,
    add_allowed_os_mac_addrs: list[str] | None = None,
) -> VnicPolicyChange:
    """Validate exactly one requested change and wrap it for ``update_vnic_policy``."""
    name, value = _requested_update(
        {
            "port_vlan_id": port_vlan_id,
            "pvid_priority": pvid_priority,
            "auto_priority_failover": auto_priority_failover,
            "add_allowed_vlan_ids": add_allowed_vlan_ids,
            "add_allowed_os_mac_addrs": add_allowed_os_mac_addrs,
        }
    )
    return VnicPolicyChange(cast(VnicPolicyField, name), value)


def _validated_change(change: VnicPolicyChange) -> tuple[str, Any]:
    """Re-validate a directly constructed change; return its policy field and value."""
    if change.field not in get_args(VnicPolicyField):
        raise ValueError(
            f"unknown vNIC policy change field {change.field!r}; "
            f"expected one of {', '.join(get_args(VnicPolicyField))}"
        )
    value = list(change.value) if isinstance(change.value, tuple) else change.value
    name, canonical = _requested_update({change.field: value})
    return name.removeprefix("add_"), canonical


def _requested_update(values: dict[str, object]) -> tuple[str, Any]:
    """Validate the one requested change and return its name and canonical value."""
    given = [(name, value) for name, value in values.items() if value is not None]
    if len(given) != 1:
        raise ValueError(
            f"a vNIC policy update takes exactly one of {', '.join(values)}; "
            "combined changes are not natively qualified"
        )
    name, value = given[0]
    if name == "port_vlan_id":
        if type(value) is not int or not 1 <= value <= 4094:
            raise ValueError(
                "port_vlan_id must be an integer between 1 and 4094; only a change "
                "from 0 to a nonzero port VLAN ID is natively qualified"
            )
        return name, value
    field = name.removeprefix("add_")
    if field in _UPDATE_LISTS and (not isinstance(value, list) or not value):
        raise ValueError(
            f"{name} requires a nonempty list of members to add; replacement, "
            "removal and all/none are not natively qualified updates"
        )
    return name, getattr(creation_policy(**{field: value}), field)


def _update_pairs(
    before: VnicSnapshot, field: str, value: Any
) -> tuple[list[tuple[str, str]], dict[str, Any]] | None:
    """Derive the record pairs and expected values, or ``None`` when satisfied."""
    policy = before.policy
    added: tuple[Any, ...] = ()
    if field == "port_vlan_id":
        if before.port_vlan_id == value:
            return None
        if before.port_vlan_id != 0 or policy.allowed_vlan_ids != "none":
            raise VnicCapabilityError(
                "port_vlan_id changes are natively qualified only from 0 while "
                "allowed_vlan_ids is none; the HMC refuses others (HSCLAB12)"
            )
    elif field in _UPDATE_LISTS:
        current = getattr(policy, field)
        if not isinstance(current, tuple):
            raise VnicCapabilityError(
                f"{field} additions are natively qualified only on a finite member "
                f"list; observed {current or 'an unavailable value'}"
            )
        added = tuple(member for member in value if member not in current)
        if not added:
            return None
        value = tuple(sorted({*current, *added}))
    elif getattr(policy, field) == value:
        return None
    failover: bool | None = (
        bool(value)
        if field == "auto_priority_failover"
        else policy.auto_priority_failover
    )
    if failover is None:
        raise VnicCapabilityError(
            "auto_priority_failover is unavailable; every update must submit it "
            "explicitly because the HMC resets an omitted value to 1"
        )
    pairs: list[tuple[str, str]] = []
    if field in ("port_vlan_id", "pvid_priority"):
        pairs.append((field, str(value)))
    pairs.append(("auto_priority_failover", str(int(failover))))
    if added:
        pairs.append((f"{field}+", ",".join(map(str, added))))
    return pairs, {field: value, "auto_priority_failover": failover}


def _update_readback(
    row: dict[str, str] | None, expected: dict[str, Any]
) -> VnicPolicyVerification:
    mismatched, unavailable = [], []
    observed = observed_policy(row) if row is not None else None
    for name, value in expected.items():
        if row is None:
            actual = None
        elif name == "port_vlan_id":
            raw = row.get(name, "")
            actual = int(raw) if re.fullmatch(r"[0-9]+", raw) else None
        else:
            actual = getattr(observed, name)
        if actual is None:
            unavailable.append(name)
        elif actual != value:
            mismatched.append(name)
    status: Literal["verified", "mismatched", "unavailable"] = (
        "mismatched" if mismatched else "unavailable" if unavailable else "verified"
    )
    return VnicPolicyVerification(
        status, tuple(expected), tuple(mismatched), tuple(unavailable)
    )


def _update_preservation(
    before: dict[str, dict[str, str]],
    after: dict[str, dict[str, str]],
    slot_num: str,
    targeted: dict[str, Any],
) -> tuple[str, ...]:
    drifted = []
    for slot in sorted(before.keys() | after.keys()):
        if slot not in before or slot not in after:
            drifted.append(f"{slot}:*")
            continue
        for name in sorted(before[slot].keys() | after[slot].keys()):
            if slot == slot_num and name in targeted:
                continue
            if before[slot].get(name) != after[slot].get(name):
                drifted.append(f"{slot}:{name}")
    return tuple(drifted)


def _satisfied_update(before: VnicSnapshot, field: str) -> VnicPolicyUpdateResult:
    return VnicPolicyUpdateResult(
        operation="update_policy",
        slot_num=before.slot_num,
        mutation_dispatched=False,
        changed=False,
        record="",
        submission="not_submitted",
        refusal_code=None,
        vnic_before=before,
        vnic_after=before,
        readback=VnicPolicyVerification("verified", (field,)),
        preservation="not_applicable",
        drifted_fields=(),
        output="",
        errors=(),
    )


async def _submit_update(
    config: HMCConfig,
    system_name: str,
    lpar_name: str,
    slot_num: str,
    pairs: list[tuple[str, str]],
) -> tuple[
    Literal["completed", "rejected", "unknown"], str | None, str, Exception | None
]:
    """Submit once; classify the outcome without retrying."""
    try:
        output = await update_vnic_slot_policy(
            config, system_name, lpar_name, slot_num, pairs
        )
    except Exception as error:  # noqa: BLE001 - one attempt; the outcome is read back, never retried
        if isinstance(error, HMCCLIError) and (
            error.remote_nonzero_completed or error.remote_refusal_code
        ):
            return "rejected", error.remote_refusal_code, "", error
        return "unknown", None, "", error
    return "completed", None, output, None


async def _read_update_after(
    config: HMCConfig, system_name: str, lpar_name: str, slot_num: str
) -> tuple[dict[str, dict[str, str]] | None, VnicSnapshot | None, Exception | None]:
    """Read the partition's rows keyed by slot; the parser refuses duplicate slots."""
    try:
        rows = await list_vnic_rows(config, system_name, lpar_name)
        snapshots = _parse_vnic_snapshots(rows)
    except Exception as error:  # noqa: BLE001 - reported as unavailable readback and preservation
        return None, None, error
    after = next((item for item in snapshots if item.slot_num == slot_num), None)
    return {row["slot_num"]: row for row in rows}, after, None


async def update_vnic_policy(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    slot_num: str,
    change: VnicPolicyChange,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
) -> VnicPolicyUpdateResult:
    """Apply one natively qualified policy change to an existing vNIC (ADR 0332).

    The request is desired state: a change already in place returns without
    dispatch. Every record carries ``auto_priority_failover`` explicitly. The
    command is submitted once, with no retry or rollback.

    Raises:
        ValueError: If ``change`` is not one valid change, the slot is
            unsafe, or the partition's vNIC inventory is malformed.
        VnicCapabilityError: If the slot is absent or the change is not a
            natively qualified mode for its current policy.
        VnicPartialError: If a dispatched update is not completed, verified and
            preserved; the attached result carries every axis.
    """
    field, value = _validated_change(change)
    slot_num = require_command_safe_text(slot_num, "slot_num")
    system_name, lpar_name = await resolve_and_authorize_lpar_names(
        hmc,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        system_name_or_uuid=system_name_or_uuid,
    )
    config = hmc.config
    await require_admitted_environment(config, system_name)
    before_rows = await list_vnic_rows(config, system_name, lpar_name)
    selected = [
        item for item in _parse_vnic_snapshots(before_rows) if item.slot_num == slot_num
    ]
    if not selected:
        raise VnicCapabilityError(f"vNIC slot {slot_num!r} is not on the partition")
    before = selected[0]
    derived = _update_pairs(before, field, value)
    if derived is None:
        return _satisfied_update(before, field)
    pairs, expected = derived
    record = build_vnic_update_attributes(pairs)
    submission, refusal_code, output, cause = await _submit_update(
        config, system_name, lpar_name, slot_num, pairs
    )
    errors = [f"update submission {submission}: {cause}"] if cause else []
    after_rows, after, read_error = await _read_update_after(
        config, system_name, lpar_name, slot_num
    )
    if read_error is not None:
        cause = cause or read_error
        errors.append(f"vNIC readback failed: {read_error}")
    readback = _update_readback(
        after_rows.get(slot_num) if after_rows else None, expected
    )
    before_by_slot = {row["slot_num"]: row for row in before_rows}
    drifted: tuple[str, ...] = ()
    if after_rows is None:
        preservation: Literal["unchanged", "drifted", "unavailable"] = "unavailable"
    else:
        drifted = _update_preservation(before_by_slot, after_rows, slot_num, expected)
        preservation = "drifted" if drifted else "unchanged"
    if readback.status != "verified":
        errors.append(f"selected policy readback is {readback.status}")
    if drifted:
        errors.append(f"untargeted vNIC configuration drifted: {', '.join(drifted)}")
    if submission == "completed" and not errors:
        changed: bool | None = True
    else:
        old, new = before_by_slot.get(slot_num, {}), (after_rows or {}).get(slot_num)
        unchanged = new is not None and all(new.get(f) == old.get(f) for f in expected)
        # An unknown submission may still apply after the readback (ADR 0332).
        changed = False if unchanged and submission != "unknown" else None
    result = VnicPolicyUpdateResult(
        operation="update_policy",
        slot_num=slot_num,
        mutation_dispatched=True,
        changed=changed,
        record=record,
        submission=submission,
        refusal_code=refusal_code,
        vnic_before=before,
        vnic_after=after,
        readback=readback,
        preservation=preservation,
        drifted_fields=drifted,
        output=output,
        errors=tuple(errors),
    )
    if result.errors:
        raise VnicPartialError(
            "vNIC policy update could not be fully verified", result
        ) from cause
    return result
