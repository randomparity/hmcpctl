"""Verified SR-IOV observations for the supported Python facade."""

from __future__ import annotations

import re
from decimal import Decimal

from hmcpctl._api_inventory import _SSH_OUTPUT_BYTES, _system_name
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.lpar_io import decimal_id, drc
from hmcpctl.errors import HMCCLIError
from hmcpctl.operations.virtualization import pcie
from hmcpctl.operations.virtualization.pcie import (
    InventoryResult,
    InventorySelector,
    SriovAdapter,
    SriovLogicalPort,
    _optional_text,
)
from hmcpctl.ssh import sriov
from hmcpctl.ssh.install import validate_hmc_name


def _invalid(subject: str) -> HMCCLIError:
    return HMCCLIError(f"Invalid SR-IOV {subject}. Refresh the inventory.")


def _validate_id(value: str, field: str) -> str:
    if field == "logical_port_id":
        if not isinstance(value, str) or not value.isascii():
            raise ValueError("Use the ASCII hexadecimal logical port ID.")
        # HMC inventory also spells hexadecimal DRCs in lowercase.
        drc(value.upper())
    elif decimal_id(value) == "0" and field == "adapter_id":
        raise ValueError("Expected a positive adapter ID.")
    return value


def _identity(row: dict[str, str], field: str) -> str:
    try:
        return _validate_id(row.get(field, ""), field)
    except ValueError:
        raise _invalid(field) from None


async def _environment(
    hmc: HMCClient, selector: str, read: pcie.SriovRead
) -> tuple[str, str | None]:
    system = validate_hmc_name(await _system_name(hmc, selector), "system_name")
    version, model = await sriov.read_sriov_environment(
        hmc.config, system, max_output_bytes=_SSH_OUTPUT_BYTES
    )
    try:
        pcie._require_sriov_read(version, model, read)
    except pcie.SriovLogicalPortCapabilityError as error:
        return system, str(error)
    return system, None


def _selector(value: str | None, field: str) -> None:
    if value is None:
        return
    try:
        _validate_id(value, field)
    except ValueError:
        raise ValueError(
            f"Invalid {field}. Use the ID from SR-IOV inventory."
        ) from None


def _check_adapter_slots(rows: list[dict[str, str]]) -> None:
    for field in ("slot_id", "phys_loc"):
        seen: set[str] = set()
        for row in rows:
            value = _optional_text(row[field])
            if value is None:
                continue
            key = value.strip().upper()
            if key in seen:
                raise _invalid(f"duplicate adapter {field}")
            seen.add(key)


def _adapters(system: str, rows: list[dict[str, str]]) -> list[SriovAdapter]:
    _check_adapter_slots(rows)
    seen: set[str] = set()
    items = []
    for row in rows:
        mode = row["config_state"]
        adapter = None
        if mode == "sriov":
            adapter = _identity(row, "adapter_id")
            if adapter in seen:
                raise _invalid("duplicate adapter ID")
            seen.add(adapter)
        elif mode != "dedicated" or row["adapter_id"] != "null":
            raise _invalid("adapter mode or ID")
        items.append(
            SriovAdapter(
                system,
                adapter,
                mode,
                _optional_text(row["functional_state"]),
                _optional_text(row["phys_loc"]),
                None,
                None,
                None,
            )
        )
    return items


async def list_sriov_adapters(
    hmc: HMCClient, system_name_or_uuid: str, adapter_id: str | None = None
) -> InventoryResult[SriovAdapter]:
    """List admitted adapters, retaining dedicated adapters with no adapter ID."""
    system, reason = await _environment(hmc, system_name_or_uuid, "adapter")
    selector = InventorySelector(adapter_id)
    if reason:
        return pcie._unavailable("sriov_adapter", system, selector, reason)
    _selector(adapter_id, "adapter_id")
    rows = await sriov.list_sriov_adapter_rows(
        hmc.config, system, max_output_bytes=_SSH_OUTPUT_BYTES
    )
    items = _adapters(system, rows)
    if adapter_id is not None:
        items = [item for item in items if item.adapter_id == adapter_id]
    return InventoryResult("sriov_adapter", "available", system, selector, items, None)


def _parents(rows: list[dict[str, str]]) -> tuple[set[str], dict[str, str]]:
    ids: set[str] = set()
    locations: dict[str, str] = {}
    for row in rows:
        port = _identity(row, "phys_port_id")
        ids.add(port)
        location = _optional_text(row["phys_port_loc"])
        if location is not None:
            if location in locations or location.strip() != location:
                raise _invalid("physical port location")
            locations[location] = port
    return ids, locations


def _prefix(row: dict[str, str]) -> str | None:
    location = _optional_text(row.get("location_code", ""))
    if location is None:
        return None
    prefix, _, suffix = location.rpartition("-S")
    if not prefix or not suffix.isascii() or not suffix.isdecimal():
        raise _invalid("logical port location")
    return prefix


def _parent(
    row: dict[str, str], ids: set[str], locations: dict[str, str]
) -> str | None:
    explicit = _optional_text(row.get("phys_port_id", ""))
    if explicit is not None:
        if explicit not in ids:
            raise _invalid("physical parent ID")
        return explicit
    prefix = _prefix(row)
    return locations.get(prefix) if prefix is not None else None


def _percentage(text: str) -> Decimal | None:
    if _optional_text(text) is None:
        return None
    if not re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,2})?", text):
        raise _invalid("capacity percentage")
    value = Decimal(text)
    if not 0 < value <= 100:
        raise _invalid("capacity percentage")
    return value


def _configured(
    system: str, row: dict[str, str], parent: str | None
) -> SriovLogicalPort:
    capacity = _percentage(row["capacity"])
    maximum = _percentage(row["max_capacity"])
    if capacity is not None and maximum is not None and capacity > maximum:
        raise _invalid("capacity above maximum")
    owner_id = _optional_text(row["lpar_id"])
    if owner_id is not None:
        _identity(row, "lpar_id")
    availability = _optional_text(row["functional_state"])
    if availability == "unconfigured":
        raise _invalid("configured port state")
    return SriovLogicalPort(
        system,
        row["adapter_id"],
        parent,
        row["logical_port_id"],
        availability,
        _optional_text(row["lpar_name"]),
        owner_id,
        capacity,
        maximum,
        None,
    )


def _check_owners(ports: list[SriovLogicalPort]) -> None:
    names: dict[str, str] = {}
    ids: dict[str, str] = {}
    for port in ports:
        name, owner_id = port.owner_lpar, port.owner_lpar_id
        if name is None or owner_id is None:
            continue
        if (
            names.setdefault(owner_id, name) != name
            or ids.setdefault(name, owner_id) != owner_id
        ):
            raise _invalid("conflicting logical port owners")


def _check_default(row: dict[str, str]) -> None:
    if row.get("logical_port_type") != "unconfigured":
        raise _invalid("default logical port type")
    for field in (
        "config_id",
        "lpar_id",
        "lpar_name",
        "lpar_state",
        "capacity",
        "max_capacity",
    ):
        if _optional_text(row.get(field, "")) is not None:
            raise _invalid("unconfigured assignment")
    if _optional_text(row.get("phys_port_id", "")) is not None:
        _identity(row, "phys_port_id")


def _check_parent_claims(
    rows: list[dict[str, str]], adapter: str, locations: dict[str, str], count: int
) -> None:
    # Sibling claims can contradict a parent, but cannot supply a missing one.
    owners = dict.fromkeys(locations, adapter)
    parents = locations.copy()
    prefixes = {(adapter, port): location for location, port in locations.items()}
    for row in rows:
        _check_default(row)
        prefix = _prefix(row)
        if prefix is None:
            continue
        owner = row["adapter_id"]
        if owners.setdefault(prefix, owner) != owner:
            raise _invalid("conflicting parent adapters")
        port = _optional_text(row.get("phys_port_id", ""))
        if port is None:
            continue
        if parents.setdefault(prefix, port) != port:
            raise _invalid("conflicting parent IDs")
        if prefixes.setdefault((owner, port), prefix) != prefix:
            raise _invalid("conflicting parent locations")
    if sum(owner == adapter for owner in owners.values()) > count:
        raise _invalid("physical port count")


def _check_port_ids(rows: list[dict[str, str]]) -> None:
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = _identity(row, "adapter_id"), _identity(row, "logical_port_id").lower()
        if key in seen:
            raise _invalid("duplicate logical port")
        seen.add(key)


def _logical_ports(
    system: str,
    adapter: str,
    configured: list[dict[str, str]],
    default: list[dict[str, str]],
    physical: list[dict[str, str]],
) -> list[SriovLogicalPort]:
    _check_port_ids(configured + default)
    ids, locations = _parents(physical)
    _check_parent_claims(default, adapter, locations, len(ids))
    items: list[SriovLogicalPort] = []
    for row in configured:
        if row["adapter_id"] != adapter or row["logical_port_type"] != "eth":
            raise _invalid("configured adapter or port type")
        items.append(_configured(system, row, _parent(row, ids, locations)))
    _check_owners(items)
    for row in default:
        if row["adapter_id"] == adapter:
            items.append(
                SriovLogicalPort(
                    system,
                    adapter,
                    _parent(row, ids, locations),
                    row["logical_port_id"],
                    "unconfigured",
                    None,
                    None,
                    None,
                    None,
                    None,
                )
            )
    return items


def _matches(port: SriovLogicalPort, selector: InventorySelector) -> bool:
    logical = selector.logical_port_id
    if logical is not None and port.logical_port_id.lower() != logical.lower():
        return False
    if selector.physical_port_id is None:
        return True
    if port.physical_port_id is None:
        raise HMCCLIError("Unknown physical parent. Retry without physical_port_id.")
    return port.physical_port_id == selector.physical_port_id


async def list_sriov_logical_ports(
    hmc: HMCClient,
    system_name_or_uuid: str,
    adapter_id: str | None = None,
    physical_port_id: str | None = None,
    logical_port_id: str | None = None,
) -> InventoryResult[SriovLogicalPort]:
    """Check configured and unconfigured ports before narrowing the observation."""
    system, reason = await _environment(hmc, system_name_or_uuid, "logical_port")
    selector = InventorySelector(adapter_id, physical_port_id, logical_port_id)
    if reason:
        return pcie._unavailable("sriov_logical_port", system, selector, reason)
    if adapter_id is None:
        raise ValueError("Supply adapter_id to list SR-IOV logical ports.")
    _selector(adapter_id, "adapter_id")
    _selector(physical_port_id, "physical_port_id")
    _selector(logical_port_id, "logical_port_id")
    configured = await sriov.list_sriov_configured_logical_port_rows(
        hmc.config, system, adapter_id, max_output_bytes=_SSH_OUTPUT_BYTES
    )
    default = await sriov._default_logical_ports(hmc.config, system, _SSH_OUTPUT_BYTES)
    physical = await sriov.list_sriov_physical_port_rows(
        hmc.config, system, adapter_id, max_output_bytes=_SSH_OUTPUT_BYTES
    )
    ports = _logical_ports(system, adapter_id, configured, default, physical)
    items = [port for port in ports if _matches(port, selector)]
    return InventoryResult(
        "sriov_logical_port", "available", system, selector, items, None
    )
