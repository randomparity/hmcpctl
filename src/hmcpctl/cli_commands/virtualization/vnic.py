"""CLI commands for FC, SEA, and vNIC resources."""

from __future__ import annotations

import re
from dataclasses import asdict
from decimal import Decimal
from typing import Any

import typer

from ...client.core import HMCClient
from ...operations.virtualization.vnic import (
    VnicBackingSelector,
    VnicPartialError,
    add_vnic,
    list_fc_ports,
    list_sea_adapters,
    list_vnics,
    remove_vnic,
    update_vnic_policy,
    vnic_policy_change,
)
from ...operations.virtualization.vnic_policy import VnicPolicy
from ..output import confirm_on_stderr, output, print_json, terminal_field
from ..runtime import with_client


def network_list_fc_ports(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar_name: str | None = typer.Option(
        None, "--lpar", help="Filter by LPAR name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List Virtual Fibre Channel (NPIV) adapters on a managed system."""

    ports = with_client(
        lambda hmc: list_fc_ports(hmc, lpar_name, system_name_or_uuid=system_name)
    )

    output(ports, as_json, None, "No FC ports found")


def network_list_sea_adapters(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar_name: str | None = typer.Option(
        None, "--lpar", help="Filter by LPAR name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List Shared Ethernet Adapter (SEA) virtual Ethernet ports on a managed system."""

    adapters = with_client(
        lambda hmc: list_sea_adapters(hmc, lpar_name, system_name_or_uuid=system_name)
    )

    output(adapters, as_json, None, "No SEA adapters found")


def network_list_vnics(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar: str = typer.Argument(..., help="LPAR name or UUID"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """List vNICs (SR-IOV-backed Virtual NICs) on an LPAR (HMC CLI via SSH)."""
    vnics = with_client(
        lambda hmc: list_vnics(hmc, lpar, system_name_or_uuid=system_name)
    )
    output(vnics, as_json, None, "No vNICs found")


def network_add_vnic(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar: str = typer.Argument(..., help="LPAR name or UUID"),
    vios_name: str = typer.Option(..., "--vios-name"),
    vios_lpar_id: str = typer.Option(..., "--vios-lpar-id"),
    adapter_id: str = typer.Option(..., "--adapter-id"),
    physical_port_id: str = typer.Option(..., "--physical-port-id"),
    capacity_percent: float = typer.Option(..., "--capacity-percent"),
    port_vlan_id: int = typer.Option(..., "--port-vlan-id"),
    ownership_override: bool = typer.Option(False, "--ownership-override"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    pvid_priority: int | None = typer.Option(
        None, "--pvid-priority", help="Priority 0..7; omitted keeps HMC default"
    ),
    allowed_vlan_ids: str | None = typer.Option(
        None,
        "--allowed-vlan-ids",
        help="Unique VLANs 1..4094 separated by commas, or all/none",
    ),
    allowed_os_mac_addrs: str | None = typer.Option(
        None,
        "--allowed-os-mac-addrs",
        help="Unique 12-hex MACs separated by commas, or all/none",
    ),
    auto_priority_failover: bool | None = typer.Option(
        None, "--auto-priority-failover/--no-auto-priority-failover"
    ),
    mac_addr: str | None = typer.Option(
        None, "--mac-addr", help="12-hex MAC; omitted lets HMC choose"
    ),
) -> None:
    """Add and verify a vNIC with one typed SR-IOV backing selector."""
    values: dict[str, Any] = {  # raw: add_vnic validates after selector checks
        "pvid_priority": pvid_priority,
        "allowed_vlan_ids": allowed_vlan_ids,
        "allowed_os_mac_addrs": allowed_os_mac_addrs,
        "auto_priority_failover": auto_priority_failover,
        "mac_addr": mac_addr,
    }
    for name in ("allowed_vlan_ids", "allowed_os_mac_addrs"):
        raw = values[name]
        if raw is None or raw in ("all", "none"):
            continue
        parts = raw.split(",")
        if name == "allowed_vlan_ids":
            if not all(re.fullmatch(r"[0-9]+", part) for part in parts):
                raise typer.BadParameter(
                    "use comma-separated integer VLAN IDs or all/none"
                )
            values[name] = [int(part) for part in parts]
        else:
            values[name] = parts
    if not yes and not confirm_on_stderr(
        terminal_field(
            f"Add vNIC (VIOS={vios_name}, adapter={adapter_id}, "
            f"port={physical_port_id}, capacity={capacity_percent}, vlan={port_vlan_id}) "
            f"to '{lpar}' on '{system_name}'?",
            err=True,
        )
    ):
        raise typer.Abort()

    async def operation(hmc: HMCClient):
        try:
            return await add_vnic(
                hmc,
                lpar,
                VnicBackingSelector(
                    vios_name,
                    vios_lpar_id,
                    adapter_id,
                    physical_port_id,
                    Decimal(str(capacity_percent)),
                ),
                port_vlan_id,
                ownership_override=ownership_override,
                system_name_or_uuid=system_name,
                policy=VnicPolicy(**values),
            )
        except VnicPartialError as exc:
            return exc

    outcome = with_client(operation)
    result = outcome.result if isinstance(outcome, VnicPartialError) else outcome
    print_json(asdict(result))
    if isinstance(outcome, VnicPartialError):
        raise typer.Exit(1)


def network_remove_vnic(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar: str = typer.Argument(..., help="LPAR name or UUID"),
    slot_num: str = typer.Argument(..., help="vNIC slot number (from list-vnics)"),
    ownership_override: bool = typer.Option(False, "--ownership-override"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Remove a vNIC from an LPAR (HMC CLI via SSH)."""
    if not yes and not confirm_on_stderr(
        terminal_field(
            f"Remove vNIC slot {slot_num} from '{lpar}' on '{system_name}'?", err=True
        )
    ):
        raise typer.Abort()

    async def operation(hmc: HMCClient):
        try:
            return await remove_vnic(
                hmc,
                lpar,
                slot_num,
                ownership_override=ownership_override,
                system_name_or_uuid=system_name,
            )
        except VnicPartialError as exc:
            return exc

    outcome = with_client(operation)
    result = outcome.result if isinstance(outcome, VnicPartialError) else outcome
    print_json(asdict(result))
    if isinstance(outcome, VnicPartialError):
        raise typer.Exit(1)


def network_update_vnic_policy(
    system_name: str = typer.Argument(..., help="Managed system name or UUID"),
    lpar: str = typer.Argument(..., help="LPAR name or UUID"),
    slot_num: str = typer.Argument(..., help="vNIC slot number (from list-vnics)"),
    port_vlan_id: int | None = typer.Option(
        None, "--port-vlan-id", help="1..4094; only from a current value of 0"
    ),
    pvid_priority: int | None = typer.Option(
        None, "--pvid-priority", help="Priority 0..7"
    ),
    auto_priority_failover: bool | None = typer.Option(
        None, "--auto-priority-failover/--no-auto-priority-failover"
    ),
    add_allowed_vlan_ids: str | None = typer.Option(
        None, "--add-allowed-vlan-ids", help="VLANs 1..4094 to add, comma-separated"
    ),
    add_allowed_os_mac_addrs: str | None = typer.Option(
        None, "--add-allowed-os-mac-addrs", help="12-hex MACs to add, comma-separated"
    ),
    ownership_override: bool = typer.Option(False, "--ownership-override"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
) -> None:
    """Apply one natively qualified policy change to an existing vNIC."""
    vlans = None
    if add_allowed_vlan_ids is not None:
        parts = add_allowed_vlan_ids.split(",")
        if not all(re.fullmatch(r"[0-9]+", part) for part in parts):
            raise typer.BadParameter("use comma-separated integer VLAN IDs")
        vlans = [int(part) for part in parts]
    macs = (
        None
        if add_allowed_os_mac_addrs is None
        else add_allowed_os_mac_addrs.split(",")
    )
    if not yes and not confirm_on_stderr(
        terminal_field(
            f"Update policy of vNIC slot {slot_num} on '{lpar}' on '{system_name}'?",
            err=True,
        )
    ):
        raise typer.Abort()

    async def operation(hmc: HMCClient):
        try:
            return await update_vnic_policy(
                hmc,
                lpar,
                slot_num,
                vnic_policy_change(
                    port_vlan_id=port_vlan_id,
                    pvid_priority=pvid_priority,
                    auto_priority_failover=auto_priority_failover,
                    add_allowed_vlan_ids=vlans,
                    add_allowed_os_mac_addrs=macs,
                ),
                system_name_or_uuid=system_name,
                ownership_override=ownership_override,
            )
        except VnicPartialError as exc:
            return exc

    outcome = with_client(operation)
    result = outcome.result if isinstance(outcome, VnicPartialError) else outcome
    print_json(asdict(result))
    if isinstance(outcome, VnicPartialError):
        raise typer.Exit(1)


def register_commands(group: typer.Typer) -> None:
    """Register this module’s commands on *group*."""
    group.command("list-fc-ports")(network_list_fc_ports)
    group.command("list-sea-adapters")(network_list_sea_adapters)
    group.command("list-vnics")(network_list_vnics)
    group.command("add-vnic")(network_add_vnic)
    group.command("remove-vnic")(network_remove_vnic)
    group.command("update-vnic-policy")(network_update_vnic_policy)
