"""Installation, explicit power submission and bounded console observation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl import _api_inventory as inventory
from hmcpctl._api_lifecycle import ResourceChange, mutation_target
from hmcpctl._api_profiles import JobHandle
from hmcpctl._api_submission import installation_receipt
from hmcpctl._api_xml import scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.boot import select_boot_string
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.jobs import (
    PowerOffOperation,
    PowerOnActivation,
    power_on_lpar_job,
    validate_power_off_operation,
)
from hmcpctl.operations.lpar import activation as power
from hmcpctl.operations.lpar import netboot, ownership
from hmcpctl.operations.lpar.profiles.sync import profile_adapter_warnings
from hmcpctl.resource_identity import optional_system_selector
from hmcpctl.ssh.console import ConsoleCapture, _capture_with_observer
from hmcpctl.xmlutil import element_to_dict


@dataclass(frozen=True)
class PowerSubmission:
    lpar_uuid: str
    job: JobHandle | None
    already_in_state: bool
    warnings: tuple[str, ...]


async def _target(
    hmc: HMCClient, partition: str, system: str | None, override: bool
) -> tuple[str, str | None]:
    ownership.check_override(override)
    guarded = hmc.config.authorize_power_operations
    if guarded and not override:
        target = await mutation_target(hmc, partition, system, override)
        await ownership.authorize_lpar_mutation(
            hmc, target.system, target.name, ownership_override=override
        )
        return target.uuid, target.system_uuid
    scope = await inventory._scope(hmc, system)
    selected = await inventory._selection(hmc, partition, scope)
    if guarded:
        detail = await inventory._detail(hmc, selected, scope)
        if not detail or not detail[0].name:
            raise HMCError(
                "Cannot verify the power override target. Refresh partition inventory."
            )
        await ownership.authorize_lpar_mutation(
            hmc,
            optional_system_selector(system) or "",
            detail[0].name,
            ownership_override=True,
        )
    return selected[0], scope


async def _submit(
    hmc: HMCClient, uuid: str, action: str, document: str, *, directed: bool = False
) -> JobHandle:
    path = f"/rest/api/uom/LogicalPartition/{uuid}/do/{action}"
    response = await hmc._submit_job_response(
        path,
        document,
        accept="*/*" if directed else "application/atom+xml",
        schema_version="V1_2_0" if directed else None,
    )
    try:
        job = installation_receipt(hmc, response, power_document=document).job
    except HMCOperationError as exc:
        raise HMCOperationError(
            f"{action} for {uuid} unverified. Reconcile the job before retrying."
        ) from exc
    assert job is not None
    return JobHandle(job.job_id, job.job_href)


async def _profile(
    hmc: HMCClient, uuid: str, system: str | None, options: PowerOnActivation
) -> tuple[PowerOnActivation, tuple[str, ...]]:
    wanted = options.partition_profile_uuid
    if wanted is None:
        return options, ()
    if not system:
        detail = await inventory._detail(hmc, (uuid, None), None)
        if not detail or not detail[0].system_uuid:
            raise HMCError("Cannot verify profile scope. Provide a managed system.")
        system = detail[0].system_uuid
    profiles = await inventory._contained_profiles(hmc, uuid, system)
    key = resource_uuid_key(wanted)
    for identifier, node in profiles.values():
        if resource_uuid_key(identifier) == key:
            warnings = await profile_adapter_warnings(
                hmc,
                uuid,
                {"Resource": element_to_dict(node)},
                raise_on_session_expiry=True,
            )
            return replace(options, partition_profile_uuid=identifier), warnings
    raise ValueError(f"Profile {wanted!r} is outside {uuid}. Check partition profiles.")


async def power_on_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    force: bool = False,
    ownership_override: bool = False,
    activation: PowerOnActivation | None = None,
) -> PowerSubmission:
    """Request activation once. Discovery precedes submission for directed network boot."""
    if type(force) is not bool:
        raise ValueError("Supply a boolean for force")
    if activation is not None and not isinstance(activation, PowerOnActivation):
        raise ValueError("Supply PowerOnActivation or None for activation")
    options = activation if activation is not None else PowerOnActivation()
    power._check_server(hmc, options)
    uuid, system = await _target(
        hmc, lpar_name_or_uuid, system_name_or_uuid, ownership_override
    )
    if options.netboot is not None:
        await netboot._require_netboot_target(hmc, uuid)
    elif not force:
        state = await hmc._read_quick_property(
            "LogicalPartition", uuid, "PartitionState", require_complete=True
        )
        if power._already_active(uuid, state):
            warning = power._unapplied_activation_clause(options).strip()
            return PowerSubmission(uuid, None, True, (warning,) if warning else ())
    options, warnings = await _profile(hmc, uuid, system, options)
    location = None
    if options.netboot is not None:
        assert options.partition_profile_uuid
        location = await netboot._verified_boot_location(
            hmc,
            uuid,
            options.partition_profile_uuid,
            options.netboot.adapter_mac,
            polling=power.DEFAULT_POLLING,
        )
    document = power_on_lpar_job(options, slot_physical_location_code=location)
    job = await _submit(hmc, uuid, "PowerOn", document, directed=location is not None)
    return PowerSubmission(uuid, job, False, warnings)


async def power_off_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    immediate: bool = False,
    ownership_override: bool = False,
    restart: bool = False,
    operation: PowerOffOperation = "shutdown",
    allow_dump_restart: bool = False,
) -> PowerSubmission:
    """Submit one shutdown or restart and leave waiting to the caller."""
    if not all(
        isinstance(flag, bool) for flag in (immediate, restart, allow_dump_restart)
    ):
        raise ValueError(
            "Supply booleans for immediate, restart and allow_dump_restart"
        )
    validate_power_off_operation(
        operation, allow_dump_restart, immediate=immediate, restart=restart
    )
    uuid, _ = await _target(
        hmc, lpar_name_or_uuid, system_name_or_uuid, ownership_override
    )
    document = power._shutdown_document(
        hmc,
        uuid,
        operation=operation,
        immediate=immediate,
        restart=restart,
        allow_dump_restart=allow_dump_restart,
    )
    return PowerSubmission(
        uuid, await _submit(hmc, uuid, "PowerOff", document), False, ()
    )


async def set_lpar_boot_order(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    devices: list[str] | None = None,
    *,
    system_name_or_uuid: str,
    ownership_override: bool = False,
    boot_string: str | None = None,
) -> ResourceChange:
    """Write and independently check the next pending boot selection."""
    requested = select_boot_string(devices, boot_string)
    owner = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        require_system=True,
    )
    await ownership.authorize_lpar_mutation(
        hmc, owner.system, owner.name, ownership_override=ownership_override
    )

    def update(node: Element) -> dict[str, str]:
        if boot_string is not None and scalar(node, "PartitionType") != "AIX/Linux":
            raise ValueError("Raw boot input requires an AIX/Linux partition.")
        return {"BootListInformation/PendingBootString": requested}

    result = await hmc.update_logical_partition(
        owner.uuid, update, "the boot order", _parse=owner.parse_document
    )
    observed = await inventory.read_lpar_boot_order(
        hmc, owner.uuid, system_name_or_uuid=owner.system_uuid
    )
    if observed.pending_boot_string != requested or observed.lpar_name != owner.name:
        raise HMCError(
            f"Pending boot verification failed for {owner.uuid}. Inspect before retrying."
        )
    return ResourceChange(result["Resource"] if result else None, owner.location, ())


async def capture_lpar_console_by_selector(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    duration_seconds: float,
    max_bytes: int,
    idle_timeout_seconds: float,
    on_chunk: Callable[[bytes], None] | None = None,
    stop_on_cancel: bool = False,
) -> ConsoleCapture:
    """Observe one passive console interval and return independent release evidence."""
    if type(stop_on_cancel) is not bool:
        raise ValueError("Supply a boolean for stop_on_cancel")
    if type(max_bytes) is not int:
        raise ValueError("Supply a positive integer for max_bytes")
    names = await inventory._contained_names(
        hmc, system_name_or_uuid, lpar_name_or_uuid
    )
    return await _capture_with_observer(
        hmc,
        *names,
        duration_seconds=duration_seconds,
        max_bytes=max_bytes,
        idle_timeout_seconds=idle_timeout_seconds,
        on_chunk=on_chunk,
        stop_on_cancel=stop_on_cancel,
        on_end=None,
        collection_only=True,
    )
