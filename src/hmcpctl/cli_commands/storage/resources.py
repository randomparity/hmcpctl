"""CLI commands for VIOS storage and the virtual media repository."""

from __future__ import annotations

import os
import shlex
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from decimal import Decimal
from enum import Enum
from typing import Any

import typer
from typer._click.globals import get_current_context

from hmcpctl.client.core import HMCClient
from hmcpctl.documents.storage import (
    check_volume_group_target,
    check_volume_names,
    checked_storage_selector,
)
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
from hmcpctl.operations.lpar.provisioning.core import (
    AttachDiskResult,
    ProvisionStorage,
    attach_disk_to_lpar,
)
from hmcpctl.operations.storage.iso_upload import StorageUploadResult, upload_iso
from hmcpctl.operations.storage.optical import (
    StorageOpticalResult,
    create_media_repository,
    create_optical_media,
    delete_media_repository,
    delete_optical_media,
    get_media_repository,
    list_optical_media,
    load_optical_media,
    mount_optical_media,
    resize_media_repository,
    unload_optical_media,
    unmount_optical_media,
)
from hmcpctl.operations.storage.physical_volumes import list_physical_volumes
from hmcpctl.operations.storage.resources import (
    StorageMutationResult,
    create_virtual_disk,
    create_volume_group,
    delete_virtual_disk,
    detach_storage_mapping,
    extend_virtual_disk,
    list_storage_mappings,
    list_volume_groups,
    map_storage,
    resolve_volume_group_uuid,
)
from hmcpctl.operations.storage.volume_groups import (
    delete_volume_group,
    extend_volume_group,
    reduce_volume_group,
)

from ...documents.storage import StorageKind, validate_virtual_disk
from ...jobs import JobOutcome
from ...resource_identity import resolve_vios_uuid
from ..output import (
    InventoryFormat,
    confirm_on_stderr,
    err_console,
    print_inventory,
    resolve_inventory_format,
    terminal_field,
    usage_error,
)
from ..runtime import with_client


def _quote_storage_token(value: str) -> str:
    if value.isprintable():
        return shlex.quote(value)
    # ANSI-C quotes preserve control characters without emitting terminal controls.
    escaped = []
    for char in value:
        if char in "\\'":
            escaped.append("\\" + char)
        elif char.isprintable():
            escaped.append(char)
        else:
            escaped.extend(f"\\x{byte:02x}" for byte in os.fsencode(char))
    return "$'" + "".join(escaped) + "'"


def _confirm_storage(yes: bool, text: str) -> None:
    if yes:
        return
    ctx = get_current_context()
    options = ["hmcpctl", "storage", str(ctx.info_name)]
    arguments: list[str] = []
    for parameter in ctx.command.params:
        value = ctx.params.get(parameter.name)
        if parameter.name == "yes" or value is None or value is False:
            continue
        if isinstance(value, Enum):
            value = value.value
        if parameter.param_type_name == "argument":
            arguments.append(str(value))
        elif parameter.multiple:
            for item in value:
                options.extend((parameter.opts[0], str(item)))
        else:
            options.append(parameter.opts[0])
            if value is not True:
                options.append(str(value))
    invocation = " ".join(
        _quote_storage_token(value) for value in [*options, "--yes", "--", *arguments]
    )
    if sys.stdin is None or not sys.stdin.isatty():
        err_console.print(
            "Error: noninteractive storage mutation requires --yes/-y.\n"
            "With the same connection options, run in Bash/Zsh:\n"
            f"{terminal_field(invocation, err=True)}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
        raise typer.Exit(2)
    confirm_on_stderr(
        f"{terminal_field(text, err=True)}\n"
        f"Command (Bash/Zsh): {terminal_field(invocation, err=True)}",
        abort=True,
    )


def _print_mutation(
    summary: dict[str, Any],
    selected: InventoryFormat,
    details: bool,
    *,
    details_payload: Any,
    job: JobOutcome | None = None,
    location: ChangeLocation | None = None,
) -> None:
    summary = {
        "outcome": "request_succeeded",
        "verification": "final state not verified",
        **summary,
    }
    if location is not None:
        summary["change_location"] = asdict(location)
        summary["change_location_summary"] = location.summary()
    if job is not None:
        summary.update(
            job_id=job.job_id,
            job_href=job.job_href,
            job_status=job.status,
            error=job.error,
        )
        summary["outcome"] = "completed"
        if job.error:
            summary["outcome"] = "failed"
        elif job.timed_out:
            summary["outcome"] = "submitted"
        summary["verification"] = "returned job status"
    print_inventory(
        details_payload if details else summary, selected, title="Storage result"
    )
    if summary["outcome"] == "failed":
        raise typer.Exit(1)


def storage_list_vgs(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
) -> None:
    """List Volume Groups on a VIOS (free space, PVs, virtual disks)."""
    selected = resolve_inventory_format(as_json, format)
    vgs = with_client(
        lambda hmc: list_volume_groups(hmc, vios, system_name_or_uuid=system)
    )
    print_inventory(
        [asdict(vg) for vg in vgs],
        selected,
        ("Name", "UUID", "Free (GiB)", "Capacity (GiB)", "Diagnostic"),
        [
            (v.name, v.uuid, v.free_space_gib, v.capacity_gib, v.free_space_diagnostic)
            for v in vgs
        ],
        title=f"Volume Groups on {vios}",
        empty_msg="No volume groups found",
    )


def storage_list_pvs(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
) -> None:
    """List a VIOS's physical volumes: free, volume_group, mapped or unknown."""
    selected = resolve_inventory_format(as_json, format)
    pvs = with_client(
        lambda hmc: list_physical_volumes(hmc, vios, system_name_or_uuid=system)
    )
    print_inventory(
        [asdict(pv) for pv in pvs],
        selected,
        ("Name", "State", "Volume group", "Mapped by", "Capacity (MiB)", "Reason"),
        [
            (
                pv.name,
                pv.state,
                pv.volume_group,
                ",".join(pv.mapped_by),
                pv.capacity_mib,
                pv.reason,
            )
            for pv in pvs
        ],
        title=f"Physical volumes on {vios}",
        empty_msg="No physical volumes found",
    )


def storage_create_vg(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    name: str = typer.Option(..., "--name", "-n", help="Volume Group name"),
    pvs: str = typer.Option(
        ..., "--pvs", help="Comma-separated physical volumes, e.g. hdisk10,hdisk11"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Create a Volume Group on a VIOS from physical volumes."""
    selected = resolve_inventory_format(as_json or details, format)
    pv_list = [p.strip() for p in pvs.split(",") if p.strip()]
    if not pv_list:
        usage_error("Provide at least one physical volume via --pvs")
    _confirm_storage(
        yes,
        f"Create VG '{terminal_field(name, err=True)}' from {terminal_field(pv_list, err=True)} on VIOS "
        f"{terminal_field(vios, err=True)}?",
    )

    vg = with_client(
        lambda hmc: create_volume_group(
            hmc, vios, name, pv_list, system_name_or_uuid=system
        )
    )

    _print_mutation(
        {
            "operation": "create-vg",
            "target": name,
            "vios": vios,
            "system": system,
            "physical_volumes": pv_list,
        },
        selected,
        details,
        details_payload=vg.raw,
        job=vg.job,
        location=vg.change_location,
    )


def _validate_vg_input(
    vios: str, vg: str, system: str | None, pvs: list[str] | str | None = None
) -> None:
    try:
        check_volume_group_target(vios, vg, system)
        if isinstance(pvs, list):
            check_volume_names(pvs)
        elif pvs is not None:
            checked_storage_selector(pvs, "physical volume")
    except ValueError as exc:
        usage_error(f"Invalid value: {exc}")


def storage_extend_vg(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    pvs: list[str] = typer.Option(
        ..., "--pv", help="Free physical volume to add (repeatable)"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Add free physical volumes to a Volume Group (refuses rootvg and in-use PVs).

    From eligibility checks through readback, serialize writers to the same VIOS
    and every VIOS path to each shared device.
    """
    _validate_vg_input(vios, vg, system, pvs)

    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Add {terminal_field(pvs, err=True)} to VG {terminal_field(vg, err=True)} "
        f"on VIOS {terminal_field(vios, err=True)}?",
    )
    group = with_client(
        lambda hmc: extend_volume_group(hmc, vios, vg, pvs, system_name_or_uuid=system)
    )
    _print_mutation(
        {
            "operation": "extend-vg",
            "verification": "readback confirmed",
            "target": vg,
            "vios": vios,
            "system": system,
            "physical_volumes": pvs,
        },
        selected,
        details,
        details_payload=group.raw,
    )


def storage_reduce_vg(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    pv: str = typer.Option(..., "--pv", help="Member physical volume to remove"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Remove one physical volume from an empty Volume Group.

    From eligibility checks through readback, serialize writers to the same VIOS
    and every VIOS path to each shared device.
    """
    _validate_vg_input(vios, vg, system, pv)

    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Remove {terminal_field(pv, err=True)} from VG {terminal_field(vg, err=True)} "
        f"on VIOS {terminal_field(vios, err=True)}?",
    )
    group = with_client(
        lambda hmc: reduce_volume_group(hmc, vios, vg, pv, system_name_or_uuid=system)
    )
    _print_mutation(
        {
            "operation": "reduce-vg",
            "verification": "readback confirmed",
            "target": vg,
            "vios": vios,
            "system": system,
            "physical_volume": pv,
        },
        selected,
        details,
        details_payload=group.raw,
    )


def storage_delete_vg(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    acknowledge_data_loss: bool = typer.Option(
        False,
        "--acknowledge-data-loss",
        help="Confirm that deleting the group destroys its volume-group metadata",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Delete an empty, unmapped Volume Group (refuses rootvg).

    From eligibility checks through readback, serialize writers to the same VIOS
    and every VIOS path to each shared device.
    """
    _validate_vg_input(vios, vg, system)

    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Delete VG {terminal_field(vg, err=True)} on VIOS "
        f"{terminal_field(vios, err=True)}?",
    )
    group = with_client(
        lambda hmc: delete_volume_group(
            hmc,
            vios,
            vg,
            acknowledge_data_loss=acknowledge_data_loss,
            system_name_or_uuid=system,
        )
    )
    _print_mutation(
        {
            "operation": "delete-vg",
            "verification": "readback confirmed",
            "target": vg,
            "vios": vios,
            "system": system,
        },
        selected,
        details,
        details_payload=group.raw,
    )


def storage_create_disk(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    name: str = typer.Option(
        ..., "--name", "-n", help="Virtual disk name (at most 15 characters)"
    ),
    capacity_mib: int = typer.Option(
        ..., "--capacity-mib", help="Virtual disk capacity in MiB"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Create a Virtual Disk (logical volume) in a Volume Group."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Create {terminal_field(capacity_mib, err=True)} MiB virtual disk '"
        f"{terminal_field(name, err=True)}' in VG {terminal_field(vg, err=True)}?",
    )

    disk = with_client(
        lambda hmc: create_virtual_disk(
            hmc, vios, vg, name, capacity_mib=capacity_mib, system_name_or_uuid=system
        )
    )

    _print_mutation(
        {
            "operation": "create-disk",
            "target": name,
            "vios": vios,
            "system": system,
            "vg": vg,
            "capacity_mib": capacity_mib,
        },
        selected,
        details,
        details_payload=disk.raw,
        job=disk.job,
        location=disk.change_location,
    )


def storage_delete_disk(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    name: str = typer.Option(..., "--name", "-n", help="Virtual disk name"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Delete a Virtual Disk from a Volume Group.

    Validates that the disk is not mapped to any LPAR before deletion.
    """
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Delete virtual disk '{terminal_field(name, err=True)}' from VG {terminal_field(vg, err=True)}?",
    )

    disk = with_client(
        lambda hmc: delete_virtual_disk(hmc, vios, vg, name, system_name_or_uuid=system)
    )

    _print_mutation(
        {
            "operation": "delete-disk",
            "target": name,
            "vios": vios,
            "system": system,
            "vg": vg,
        },
        selected,
        details,
        details_payload=disk.raw,
        job=disk.job,
        location=disk.change_location,
    )


def _growth_gib(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def storage_extend_disk(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    name: str = typer.Option(..., "--name", "-n", help="Virtual disk name"),
    size_gib: int = typer.Option(
        ...,
        "--size-gib",
        min=1,
        max=1_048_576,
        help="New total size in whole GiB (not MiB, not an increment)",
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
) -> None:
    """Grow a virtual disk to a total size in GiB (permanent; never shrinks).

    Refuses rootvg, a target not larger than the disk, beyond the group's free
    space, or not a whole number of physical partitions. Reads the partition size
    with lsvg over the HMC CLI. A mapped disk's client partitions must pass the
    ownership check and must rescan to see the new size. Serialize writers to the
    same Volume Group.
    """
    _validate_vg_input(vios, vg, system)
    try:
        checked_storage_selector(name, "disk name")
    except ValueError as exc:
        usage_error(f"Invalid value: {exc}")
    selected = resolve_inventory_format(as_json, format)
    _confirm_storage(
        yes,
        f"Grow virtual disk '{terminal_field(name, err=True)}' in VG "
        f"{terminal_field(vg, err=True)} to {size_gib} GiB? Growth is permanent.",
    )
    result = with_client(
        lambda hmc: extend_virtual_disk(
            hmc,
            vios,
            vg,
            name,
            size_gib,
            system_name_or_uuid=system,
            ownership_override=ownership_override,
        )
    )
    _print_mutation(
        {
            "operation": "extend-disk",
            "verification": "readback confirmed",
            "target": result.growth.name,
            "vios": vios,
            "system": system,
            "vg": vg,
            "previous_size_gib": _growth_gib(result.growth.previous_gib),
            "size_gib": result.growth.size_gib,
            "rescan_required": result.rescan_required,
            "mapped_lpar_uuids": list(result.mapped_lpar_uuids),
        },
        selected,
        False,
        details_payload=None,
    )


def storage_attach_disk(
    lpar: str = typer.Argument(..., help="Target LPAR name or UUID"),
    vios: str = typer.Option(..., "--vios", help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    name: str = typer.Option(
        ..., "--name", "-n", help="New virtual disk name (at most 15 characters)"
    ),
    capacity_mib: int = typer.Option(
        ..., "--capacity-mib", help="Disk capacity in MiB"
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Validate without mutation"),
    as_json: bool = typer.Option(
        False, "--json", "-j", help="Output JSON (existing result envelope)"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    ownership_override: bool = typer.Option(False, "--ownership-override"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Create a virtual disk and attach it to an existing LPAR."""
    selected = resolve_inventory_format(as_json or details, format)
    if not dry_run:
        _confirm_storage(
            yes,
            f"Create {terminal_field(capacity_mib, err=True)} MiB disk '{terminal_field(name, err=True)}"
            f"' and attach it to LPAR '{terminal_field(lpar, err=True)}'?",
        )

    async def _go(hmc: HMCClient) -> AttachDiskResult:
        validate_virtual_disk(name, capacity_mib)
        vios_uuid = await resolve_vios_uuid(hmc, vios, system_name_or_uuid=system)
        vg_uuid = await resolve_volume_group_uuid(hmc, vios_uuid, vg)
        return await attach_disk_to_lpar(
            hmc,
            lpar,
            ProvisionStorage(vios_uuid, name, vg_uuid=vg_uuid),
            capacity_mib=capacity_mib,
            dry_run=dry_run,
            ownership_override=ownership_override,
            system_name_or_uuid=system,
        )

    result = with_client(_go)
    raw = asdict(result)
    outcome = "request_succeeded"
    if result.dry_run:
        outcome = "dry_run"
    elif not result.workflow_completed:
        outcome = "incomplete"
    summary = {
        "operation": "attach-disk",
        "target": name,
        "vios": vios,
        "vg": vg,
        "lpar": lpar,
        "lpar_uuid": result.lpar_uuid,
        "system": system,
        "outcome": outcome,
        "steps": [
            {
                "step": step.step,
                "status": step.status,
                **(
                    {"detail": step.result}
                    if step.status != "ok" and step.result is not None
                    else {}
                ),
            }
            for step in result.steps
        ],
        "warnings": result.warnings,
    }
    for step_summary, step in zip(summary["steps"], result.steps, strict=True):
        job = step.job
        if job is not None:
            step_summary.update(
                job_id=job.job_id, job_status=job.status, error=job.error
            )
    if result.dry_run:
        summary["verification"] = "preconditions validated; no mutation"
    _print_mutation(
        summary,
        selected,
        details or selected == InventoryFormat.json,
        details_payload=raw,
        location=result.change_location,
    )
    if not result.dry_run and not result.workflow_completed:
        raise typer.Exit(1)


def storage_map(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str = typer.Option(..., "--lpar", help="Target LPAR name or UUID"),
    disk: str = typer.Option(
        ..., "--name", "-n", help="Storage name (DiskName or hdiskN)"
    ),
    kind: StorageKind = typer.Option(
        "VirtualDisk", "--kind", help="VirtualDisk or PhysicalVolume"
    ),
    target: str | None = typer.Option(
        None, "--target", help="Pin the vtscsi device name"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    ownership_override: bool = typer.Option(False, "--ownership-override"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Map backing storage to an LPAR via a vSCSI mapping on a VIOS."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Map {terminal_field(kind, err=True)} '{terminal_field(disk, err=True)}' on VIOS "
        f"{terminal_field(vios, err=True)} to LPAR '{terminal_field(lpar, err=True)}'?",
    )

    result: StorageMutationResult = with_client(
        lambda hmc: map_storage(
            hmc,
            vios,
            lpar,
            system_name_or_uuid=system,
            kind=kind,
            storage_name=disk,
            target=target,
            ownership_override=ownership_override,
        )
    )

    assert result.change_location is not None
    _print_mutation(
        {
            "operation": "map",
            "target": disk,
            "vios": vios,
            "system": system,
            "lpar": lpar,
            "lpar_uuid": result.lpar_uuid,
            "kind": kind,
            "target_device": target,
        },
        selected,
        details,
        details_payload={
            "lpar_uuid": result.lpar_uuid,
            "resource": result.raw,
            "change_location": asdict(result.change_location),
        },
        job=result.job,
        location=result.change_location,
    )


def storage_create_media_repo(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    size_mib: int = typer.Option(
        ...,
        "--size-mib",
        help="Repository size in MiB, a multiple of 1024 (sent to the HMC as whole GiB)",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Create the Virtual Media Repository (VMLibrary) on a volume group."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Create {terminal_field(size_mib, err=True)} MiB media repository on VG "
        f"{terminal_field(vg, err=True)} (VIOS {terminal_field(vios, err=True)})?",
    )

    result = with_client(
        lambda hmc: create_media_repository(
            hmc, vios, vg, size_mib, system_name_or_uuid=system
        )
    )

    _print_mutation(
        {
            "operation": "create-media-repo",
            "target": vg,
            "vios": vios,
            "system": system,
            "vg": vg,
            "size_mib": size_mib,
        },
        selected,
        details,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )


def storage_resize_media_repo(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    size_gib: int = typer.Option(
        ...,
        "--size-gib",
        min=1,
        max=1_048_576,
        help="New total size in whole GiB (not MiB, not an increment)",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
) -> None:
    """Grow the media repository to a total size in GiB (permanent; never shrinks).

    Refuses rootvg, a target not larger than the repository, beyond the group's
    free space, or not a whole number of physical partitions. Reads the partition
    size with lsvg over the HMC CLI. Serialize writers to the same Volume Group.
    """
    _validate_vg_input(vios, vg, system)
    selected = resolve_inventory_format(as_json, format)
    _confirm_storage(
        yes,
        f"Grow the media repository in VG {terminal_field(vg, err=True)} to "
        f"{size_gib} GiB? Growth is permanent.",
    )
    growth = with_client(
        lambda hmc: resize_media_repository(
            hmc, vios, vg, size_gib, system_name_or_uuid=system
        )
    )
    _print_mutation(
        {
            "operation": "resize-media-repo",
            "verification": "readback confirmed",
            "target": growth.name,
            "vios": vios,
            "system": system,
            "vg": vg,
            "previous_size_gib": _growth_gib(growth.previous_gib),
            "size_gib": growth.size_gib,
        },
        selected,
        False,
        details_payload=None,
    )


def storage_create_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    name: str = typer.Option(
        ..., "--name", "-n", help="Media file name (e.g. aix.iso)"
    ),
    size_mib: int = typer.Option(
        ...,
        "--size-mib",
        help="Media size in MiB, a multiple of 1024 (sent to the HMC as whole GiB)",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Create a blank optical media (ISO container) in the media repository."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Create media '{terminal_field(name, err=True)}' ({terminal_field(size_mib, err=True)}"
        f" MiB) on VG {terminal_field(vg, err=True)} (VIOS {terminal_field(vios, err=True)})?",
    )

    result = with_client(
        lambda hmc: create_optical_media(
            hmc, vios, vg, name, size_mib, system_name_or_uuid=system
        )
    )

    _print_mutation(
        {
            "operation": "create-media",
            "target": name,
            "vios": vios,
            "system": system,
            "vg": vg,
            "size_mib": size_mib,
        },
        selected,
        details,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )


def storage_delete_media_repo(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Delete the Virtual Media Repository from a volume group."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Delete media repository on VG {terminal_field(vg, err=True)} (VIOS {terminal_field(vios, err=True)})?",
    )

    result = with_client(
        lambda hmc: delete_media_repository(hmc, vios, vg, system_name_or_uuid=system)
    )
    _print_mutation(
        {
            "operation": "delete-media-repo",
            "target": vg,
            "vios": vios,
            "system": system,
            "vg": vg,
        },
        selected,
        details,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )


def storage_delete_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    media_name: str = typer.Option(
        ..., "--name", "-n", help="ISO image name to delete"
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Delete an ISO image from the media repository."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Delete media '{terminal_field(media_name, err=True)}' on VG {terminal_field(vg, err=True)}"
        f" (VIOS {terminal_field(vios, err=True)})?",
    )

    result = with_client(
        lambda hmc: delete_optical_media(
            hmc, vios, vg, media_name, system_name_or_uuid=system
        )
    )
    _print_mutation(
        {
            "operation": "delete-media",
            "target": media_name,
            "vios": vios,
            "system": system,
            "vg": vg,
        },
        selected,
        details,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )


def storage_get_media_repo(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
) -> None:
    """Get the Virtual Media Repository (RepositorySize is in GiB)."""
    selected = resolve_inventory_format(as_json, format)
    result = with_client(
        lambda hmc: get_media_repository(hmc, vios, vg, system_name_or_uuid=system)
    )
    print_inventory(
        result,
        selected,
        title="Media Repository (RepositorySize in GiB)",
        empty_msg="No media repository found",
    )


def storage_list_optical_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
) -> None:
    """List Virtual Optical Media in the Virtual Media Repository."""
    selected = resolve_inventory_format(as_json, format)
    media = with_client(
        lambda hmc: list_optical_media(hmc, vios, vg, system_name_or_uuid=system)
    )
    print_inventory(
        [asdict(item) for item in media],
        selected,
        ("Media Name", "Size (MiB)"),
        [(item.name, item.size_mib) for item in media],
        title=f"Optical Media in VG {vg}",
        empty_msg="No optical media found",
    )


def storage_mount_optical_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str = typer.Option(..., "--lpar", help="Target LPAR name or UUID"),
    media_name: str = typer.Option(..., "--name", "-n", help="ISO image name to mount"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    target_device: str | None = typer.Option(
        None, "--target-device", help="Pin the vtscsi target device name"
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Mount an ISO from a VIOS media repository to an LPAR.

    A partition not activated since its profile changed refuses the mount with
    REST0269: activate or apply a profile once first. A refused mount can still
    leave a VIOS server adapter with no mapping; the error names the lshwres
    listing that shows it.
    """
    selected = resolve_inventory_format(as_json or details, format)
    target = f"; target device {target_device}" if target_device else ""
    selected_system = f" in managed system {system}" if system else ""
    _confirm_storage(
        yes,
        f"Mount optical media '{terminal_field(media_name, err=True)}' from VIOS "
        f"{terminal_field(vios, err=True)} to LPAR {terminal_field(lpar, err=True)}"
        f"{terminal_field(selected_system, err=True)}{terminal_field(target, err=True)}?",
    )

    result = with_client(
        lambda hmc: mount_optical_media(
            hmc,
            vios,
            lpar,
            media_name=media_name,
            target_device=target_device,
            ownership_override=ownership_override,
            system_name_or_uuid=system,
        )
    )
    assert result.change_location is not None
    _print_mutation(
        {
            "operation": "mount-optical-media",
            "target": media_name,
            "vios": vios,
            "system": system,
            "lpar": lpar,
            "lpar_uuid": result.lpar_uuid,
            "target_device": target_device,
        },
        selected,
        details,
        details_payload={
            "lpar_uuid": result.lpar_uuid,
            "resource": result.raw,
            "change_location": asdict(result.change_location),
        },
        job=result.job,
        location=result.change_location,
    )


def storage_unmount_optical_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str = typer.Option(..., "--lpar", help="Target LPAR name or UUID"),
    media_name: str = typer.Option(
        ..., "--name", "-n", help="ISO image name to unmount"
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Unmount an ISO mapping while preserving the backing ISO."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Unmount optical media '{terminal_field(media_name, err=True)}' from LPAR "
        f"{terminal_field(lpar, err=True)} on VIOS {terminal_field(vios, err=True)}"
        f"? The backing ISO remains available.",
    )

    async def _go(hmc: HMCClient) -> StorageMutationResult:
        return await unmount_optical_media(
            hmc,
            vios,
            lpar,
            media_name=media_name,
            ownership_override=ownership_override,
            system_name_or_uuid=system,
        )

    result = with_client(_go)
    assert result.change_location is not None
    _print_mutation(
        {
            "operation": "unmount-optical-media",
            "target": media_name,
            "vios": vios,
            "system": system,
            "lpar": lpar,
            "backing_storage": "retained",
        },
        selected,
        details,
        details_payload=asdict(result.change_location),
        job=result.job,
        location=result.change_location,
    )


_TARGET_DEVICE_HELP = "Virtual optical device; omit when the LPAR has exactly one"
_RELEASE_HELP = (
    "Force the device free of a stale client reservation (-release); audited"
)


def _change_optical(
    command: str,
    question: str,
    operation: Callable[[HMCClient], Awaitable[StorageOpticalResult]],
    *,
    yes: bool,
    release: bool,
    summary: dict[str, Any],
    selected: InventoryFormat,
    details: bool,
) -> None:
    """Confirm, run and print one optical load or unload (ADR 0317)."""
    forced = ", forcibly releasing a client reservation" if release else ""
    _confirm_storage(yes, f"{question}{forced}?")
    result = with_client(operation)
    _print_mutation(
        {
            "operation": command,
            **summary,
            "lpar_uuid": result.lpar_uuid,
            "target_device": result.target_device,
            "release": release,
        },
        selected,
        details,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )


def storage_load_optical_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str = typer.Option(..., "--lpar", help="Target LPAR name or UUID"),
    media_name: str = typer.Option(
        ..., "--name", "-n", help="Repository medium name to load"
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    target_device: str | None = typer.Option(
        None, "--target-device", help=_TARGET_DEVICE_HELP
    ),
    release: bool = typer.Option(False, "--release", help=_RELEASE_HELP),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Load a repository medium into an LPAR's existing virtual optical device.

    Runs the VIOS loadopt command; the mapping stays. The VIOS does not replace a
    loaded medium: run unload-optical-media first.
    """
    selected = resolve_inventory_format(as_json or details, format)
    device = (
        f" device {terminal_field(target_device, err=True)}" if target_device else ""
    )
    _change_optical(
        "load-optical-media",
        f"Load optical media '{terminal_field(media_name, err=True)}' into LPAR "
        f"{terminal_field(lpar, err=True)}'s optical{device} on VIOS "
        f"{terminal_field(vios, err=True)}",
        lambda hmc: load_optical_media(
            hmc,
            vios,
            lpar,
            media_name=media_name,
            target_device=target_device,
            release=release,
            ownership_override=ownership_override,
            system_name_or_uuid=system,
        ),
        yes=yes,
        release=release,
        summary={"target": media_name, "vios": vios, "system": system, "lpar": lpar},
        selected=selected,
        details=details,
    )


def storage_unload_optical_media(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str = typer.Option(..., "--lpar", help="Target LPAR name or UUID"),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    target_device: str | None = typer.Option(
        None, "--target-device", help=_TARGET_DEVICE_HELP
    ),
    release: bool = typer.Option(False, "--release", help=_RELEASE_HELP),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Unload the medium from an LPAR's virtual optical device, keeping the mapping.

    The emptied mapping shows only in list-mappings; unmount-optical-media cannot
    remove it until a medium is loaded again.
    """
    selected = resolve_inventory_format(as_json or details, format)
    device = (
        f" device {terminal_field(target_device, err=True)}" if target_device else ""
    )
    _change_optical(
        "unload-optical-media",
        f"Unload LPAR {terminal_field(lpar, err=True)}'s optical{device} on VIOS "
        f"{terminal_field(vios, err=True)}",
        lambda hmc: unload_optical_media(
            hmc,
            vios,
            lpar,
            target_device=target_device,
            release=release,
            ownership_override=ownership_override,
            system_name_or_uuid=system,
        ),
        yes=yes,
        release=release,
        summary={"vios": vios, "system": system, "lpar": lpar},
        selected=selected,
        details=details,
    )


def storage_list_mappings(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    lpar: str | None = typer.Option(
        None, "--lpar", help="Scope to single LPAR by name or UUID"
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
) -> None:
    """List VirtualSCSIMappings on a VIOS (optionally scoped to an LPAR)."""
    selected = resolve_inventory_format(as_json, format)
    mappings = with_client(
        lambda hmc: list_storage_mappings(hmc, vios, lpar, system_name_or_uuid=system)
    )
    print_inventory(
        [asdict(mapping) for mapping in mappings],
        selected,
        ("Mapping ID", "Client LPAR", "Backing Storage", "Type"),
        [(m.id, m.lpar_uuid, m.backing_name, m.backing_kind) for m in mappings],
        title=f"Storage Mappings on {vios}",
        empty_msg="No storage mappings found",
    )


def storage_detach_mapping(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    mapping_id: str = typer.Argument(
        ...,
        help="Exact mapping ID (e.g. vhost0/vtscsi0) shown by storage list-mappings",
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    ownership_override: bool = typer.Option(
        False,
        "--ownership-override",
        help="Bypass LPAR ownership protection after operator approval",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Confirm this mutation; required without terminal stdin",
    ),
    as_json: bool = typer.Option(False, "--json", "-j", help="Output JSON"),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Detach a VirtualSCSIMapping while preserving its backing storage."""
    selected = resolve_inventory_format(as_json or details, format)
    _confirm_storage(
        yes,
        f"Delete storage mapping {terminal_field(mapping_id, err=True)} on VIOS "
        f"{terminal_field(vios, err=True)}? The backing storage (PhysicalVolume or "
        f"VirtualDisk) will be preserved.",
    )

    async def _go(hmc: HMCClient) -> StorageMutationResult:
        return await detach_storage_mapping(
            hmc,
            vios,
            mapping_id,
            system_name_or_uuid=system,
            ownership_override=ownership_override,
        )

    result = with_client(_go)
    assert result.change_location is not None
    _print_mutation(
        {
            "operation": "detach-mapping",
            "target": mapping_id,
            "vios": vios,
            "system": system,
            "backing_storage": "retained",
        },
        selected,
        details,
        details_payload=asdict(result.change_location),
        job=result.job,
        location=result.change_location,
    )


def storage_upload_iso(
    vios: str = typer.Argument(..., help="VIOS name or UUID"),
    vg: str = typer.Option(..., "--vg", help="Volume Group name or UUID"),
    media_name: str = typer.Option(
        ..., "--name", "-n", help="Target name for the ISO in the repository"
    ),
    iso_source: str = typer.Argument(
        ...,
        help="http(s) URL to download the ISO from; its host must be on "
        "HMC_ISO_URL_ALLOWLIST",
    ),
    as_json: bool = typer.Option(
        False, "--json", "-j", help="Output JSON (existing result envelope)"
    ),
    system: str | None = typer.Option(
        None, "--system", "-s", help="Managed system name or UUID"
    ),
    format: InventoryFormat | None = typer.Option(
        None,
        "--format",
        help="Output format (default: table on TTY, tsv when redirected)",
    ),
    details: bool = typer.Option(
        False,
        "--details",
        help="Original result as JSON; may contain hardware identifiers",
    ),
) -> None:
    """Upload an ISO to a VIOS media repository via the HMC web File API.

    ISO_SOURCE must be an http(s) URL; a local file path is not accepted. Its host
    must be on HMC_ISO_URL_ALLOWLIST (or iso_url_allowlist in the profile) — with
    no allowlist configured every URL is refused — and redirects are not followed.
    Computes the SHA-256 and size of the downloaded bytes before upload, refuses a
    volume group without a media repository and name collisions, reports success
    only once the repository lists the media, and releases the HMC upload handle
    on every outcome.
    """
    selected = resolve_inventory_format(as_json or details, format)

    async def _go(hmc: HMCClient) -> StorageUploadResult:
        return await upload_iso(
            hmc,
            vios,
            vg,
            media_name,
            iso_source,
            system_name_or_uuid=system,
        )

    result = with_client(_go)

    summary = {
        "operation": "upload-iso",
        "target": media_name,
        "vios": vios,
        "vg": vg,
        "system": system,
        "outcome": result.status,
        "media_size_bytes": result.media_size_bytes,
        "source_sha256": result.source_sha256,
        "verification": "repository entry observed"
        if result.status == "uploaded"
        else "final state not verified",
    }
    _print_mutation(
        summary,
        selected,
        details or selected == InventoryFormat.json,
        details_payload=result.raw,
        job=result.job,
        location=result.change_location,
    )
    if result.status != "uploaded":
        raise typer.Exit(1)


def register_commands(group: typer.Typer) -> None:
    """Register this module’s commands on *group*."""
    group.command("list-vgs")(storage_list_vgs)
    group.command("list-pvs")(storage_list_pvs)
    group.command("create-vg")(storage_create_vg)
    group.command("extend-vg")(storage_extend_vg)
    group.command("reduce-vg")(storage_reduce_vg)
    group.command("delete-vg")(storage_delete_vg)
    group.command("create-disk")(storage_create_disk)
    group.command("delete-disk")(storage_delete_disk)
    group.command("extend-disk")(storage_extend_disk)
    group.command("attach-disk")(storage_attach_disk)
    group.command("map")(storage_map)
    group.command("create-media-repo")(storage_create_media_repo)
    group.command("resize-media-repo")(storage_resize_media_repo)
    group.command("create-media")(storage_create_media)
    group.command("delete-media-repo")(storage_delete_media_repo)
    group.command("delete-media")(storage_delete_media)
    group.command("get-media-repo")(storage_get_media_repo)
    group.command("list-optical-media")(storage_list_optical_media)
    group.command("mount-optical-media")(storage_mount_optical_media)
    group.command("unmount-optical-media")(storage_unmount_optical_media)
    group.command("load-optical-media")(storage_load_optical_media)
    group.command("unload-optical-media")(storage_unload_optical_media)
    group.command("list-mappings")(storage_list_mappings)
    group.command("detach-mapping")(storage_detach_mapping)
    group.command("upload-iso")(storage_upload_iso)
