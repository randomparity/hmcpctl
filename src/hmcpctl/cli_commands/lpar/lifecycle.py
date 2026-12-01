"""CLI commands for LPAR power and deletion lifecycle operations."""

from __future__ import annotations

from dataclasses import asdict

import typer
from pydantic import ValidationError
from rich.text import Text

from ...jobs import (
    BootMode,
    Netboot,
    PowerOffOperation,
    PowerOnKeylock,
    PowerOnOperationType,
    validate_power_on_activation,
    validate_wait_timing,
)
from ...operations.lpar.activation import (
    LparPowerOnOutcome,
    LparPowerResult,
    power_off_lpar,
    power_on_lpar,
)
from ...operations.lpar.core import delete_lpar
from ..output import console, err_console, print_json, terminal_field
from ..runtime import with_client


def lpars_power_on(
    name_or_uuid: str = typer.Argument(..., help="Partition name or UUID"),
    wait: bool = typer.Option(
        False,
        "--wait/--no-wait",
        help="Wait for PowerOn completion. Netboot always waits for adapter discovery.",
    ),
    timeout: int = typer.Option(
        300,
        "--timeout",
        help="Seconds per job for netboot discovery and, with --wait, PowerOn.",
    ),
    interval: int = typer.Option(
        5,
        "--interval",
        help="Seconds between netboot discovery polls and, with --wait, PowerOn polls.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Skip the ordinary activation state check. Netboot requires an inactive partition.",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    system: str | None = typer.Option(
        None,
        "--system",
        "-s",
        help="Managed system name or UUID; with HMC_AUTHORIZE_POWER_OPERATIONS it also spares the ownership guard a fleet-wide search",
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass ownership protection after operator approval; no effect unless HMC_AUTHORIZE_POWER_OPERATIONS is set",
    ),
    boot_mode: BootMode = typer.Option(
        "norm", "--boot-mode", help="Boot mode to activate into"
    ),
    partition_profile: str | None = typer.Option(
        None,
        "--partition-profile",
        help=(
            "UUID of the partition profile to activate against; not the connection "
            "profile. Activating it discards current-configuration changes it lacks "
            "(memory, processor and adapter changes), unless it is the partition's "
            "current profile and CurrentProfileSync was On"
        ),
    ),
    operation_type: PowerOnOperationType | None = typer.Option(
        None,
        "--operation-type",
        help="PowerOn operation type; activate is the default and is never sent",
    ),
    keylock: PowerOnKeylock | None = typer.Option(
        None,
        "--keylock",
        help="Keylock position to activate with (norm is normal); omitted, the HMC decides",
    ),
    adapter_mac: str | None = typer.Option(
        None, "--adapter-mac", help="Network boot profile adapter MAC"
    ),
    ip_address: str | None = typer.Option(
        None, "--ip-address", help="Network boot client IPv4 address"
    ),
    server_ip_address: str | None = typer.Option(
        None, "--server-ip-address", help="Allowlisted boot server IPv4 address"
    ),
    gateway: str | None = typer.Option(
        None, "--gateway", help="Network boot IPv4 gateway"
    ),
    subnet_mask: str | None = typer.Option(
        None, "--subnet-mask", help="Network boot dotted IPv4 netmask"
    ),
) -> None:
    """Power on an LPAR (submits a PowerOn job)."""
    if operation_type != "netboot":
        validate_wait_timing(wait, timeout, interval)
    coordinates = {
        "adapter_mac": adapter_mac,
        "ip_address": ip_address,
        "server_ip_address": server_ip_address,
        "gateway": gateway,
        "subnet_mask": subnet_mask,
    }
    supplied = {key: value for key, value in coordinates.items() if value is not None}
    try:
        netboot = (
            Netboot.model_validate(supplied)
            if supplied or operation_type == "netboot"
            else None
        )
        if netboot is not None:
            validate_wait_timing(True, timeout, interval)
            validate_power_on_activation(
                boot_mode,
                operation_type,
                keylock,
                profile_uuid=partition_profile,
                netboot=netboot,
            )
    except ValidationError as exc:
        problems = [
            f"--{str(error['loc'][0]).replace('_', '-')}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False)
        ]
        raise typer.BadParameter(terminal_field(", ".join(problems), err=True)) from exc
    except ValueError as exc:
        message = (
            str(exc)
            .replace("partition_profile_uuid", "--partition-profile")
            .replace("timeout_seconds", "--timeout")
            .replace("poll_interval", "--interval")
        )
        raise typer.BadParameter(terminal_field(message, err=True)) from exc
    _confirm_power(name_or_uuid, "PowerOn netboot" if netboot else "PowerOn", yes)
    result = with_client(
        lambda hmc: power_on_lpar(
            hmc,
            name_or_uuid,
            system_name_or_uuid=system,
            force=force,
            wait=wait,
            timeout_seconds=timeout,
            poll_interval=interval,
            ownership_override=ownership_override,
            boot_mode=boot_mode,
            partition_profile_uuid=partition_profile,
            operation_type=operation_type,
            keylock=keylock,
            netboot=netboot,
        )
    )
    _render_power_on(result, name_or_uuid)


def lpars_power_off(
    name_or_uuid: str = typer.Argument(..., help="Partition name or UUID"),
    immediate: bool = typer.Option(
        False, "--immediate", help="Immediate power off instead of a delayed shutdown"
    ),
    wait: bool = typer.Option(
        False, "--wait/--no-wait", help="Wait for job completion"
    ),
    timeout: int = typer.Option(300, "--timeout", help="Seconds to wait (with --wait)"),
    interval: int = typer.Option(
        5, "--interval", help="Poll interval seconds (with --wait)"
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    system: str | None = typer.Option(
        None,
        "--system",
        "-s",
        help="Managed system name or UUID; with HMC_AUTHORIZE_POWER_OPERATIONS it also spares the ownership guard a fleet-wide search",
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass ownership protection after operator approval; no effect unless HMC_AUTHORIZE_POWER_OPERATIONS is set",
    ),
    restart: bool = typer.Option(
        False,
        "--restart",
        help="Restart the partition instead of leaving it off; with --operation shutdown it needs --immediate",
    ),
    operation: PowerOffOperation = typer.Option(
        "shutdown",
        "--operation",
        help="PowerOff shutdown operation; osshutdown needs an active RMC connection",
    ),
    allow_dump_restart: bool = typer.Option(
        False,
        "--allow-dump-restart",
        help="Confirm --operation dumprestart, which crashes the partition and dumps",
    ),
) -> None:
    """Power off an LPAR (submits a PowerOff job)."""
    validate_wait_timing(wait, timeout, interval)
    op = "Immediate PowerOff" if immediate else "PowerOff"
    if restart:
        op = f"{op} with restart"
    if operation != "shutdown":
        op = f"{op} (operation={operation})"
    _confirm_power(name_or_uuid, op, yes)
    result = with_client(
        lambda hmc: power_off_lpar(
            hmc,
            name_or_uuid,
            system_name_or_uuid=system,
            immediate=immediate,
            wait=wait,
            timeout_seconds=timeout,
            poll_interval=interval,
            ownership_override=ownership_override,
            restart=restart,
            operation=operation,
            allow_dump_restart=allow_dump_restart,
        )
    )
    _render_power(result)


def _confirm_power(name_or_uuid: str, operation: str, yes: bool) -> None:
    if not yes and not typer.confirm(
        f"Really submit {terminal_field(operation)} for partition '{terminal_field(name_or_uuid)}'?"
    ):
        err_console.print("Aborted.")
        raise typer.Abort()


def _render_power_on(result: LparPowerOnOutcome, selector: str) -> None:
    if result.message:
        console.print(terminal_field(result.message), style="yellow", markup=False)
    else:
        console.print(
            Text.assemble(
                ("Job submitted", "green"), f" for {terminal_field(selector)}"
            )
        )
    print_json(asdict(result))
    for warning in result.warnings:
        console.print(
            f"Warning: {terminal_field(warning)}", style="yellow", markup=False
        )


def _render_power(result: LparPowerResult) -> None:
    uuid, job = result.lpar_uuid, result.job
    console.print(
        Text.assemble(("Job submitted", "green"), f" for {terminal_field(uuid)}")
    )
    print_json(job)
    for warning in result.warnings:
        console.print(
            f"Warning: {terminal_field(warning)}", style="yellow", markup=False
        )


def lpars_delete(
    name_or_uuid: str = typer.Argument(..., help="Partition name or UUID"),
    system: str = typer.Option(
        ...,
        "--system",
        "-s",
        help="Managed system name or UUID; required for scoped ownership and cleanup checks",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation"),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass ownership protection after operator approval",
    ),
) -> None:
    """Delete (destroy) an LPAR. It must be powered off first."""
    if not yes and not typer.confirm(
        f"Permanently DELETE partition '{terminal_field(name_or_uuid)}'? This cannot be undone."
    ):
        raise typer.Abort()

    uuid = with_client(
        lambda hmc: delete_lpar(
            hmc,
            name_or_uuid,
            system_name_or_uuid=system,
            ownership_override=ownership_override,
        )
    )
    console.print(f"Deleted LPAR {terminal_field(uuid)}", style="green", markup=False)


def register_commands(group: typer.Typer) -> None:
    """Register this module’s commands on *group*."""
    group.command("power-on")(lpars_power_on)
    group.command("power-off")(lpars_power_off)
    group.command("delete")(lpars_delete)
