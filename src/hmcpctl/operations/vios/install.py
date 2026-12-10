"""Presentation-neutral OS-install operations over the HMC ``installios`` CLI."""

from __future__ import annotations

import logging

# Not `typing.TypedDict`: pydantic refuses one on Python < 3.12, which is inside
# this package's supported range, and `InstallHandle` may be used in a
# `TypeAdapter` or response model. Same reason `jobs.py` imports it here.
from typing_extensions import TypedDict

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError

from ...audit import records as audit
from ...resource_identity import (
    is_uuid,
    resolve_system_name,
    resolve_system_uuid,
    resolve_vios_uuid,
)
from ...ssh.install import (
    InstallRequest,
    build_installios_command,
    run_installios,
    validate_hmc_name,
    validate_install_source,
    validate_ipv4_address,
    validate_ipv4_subnet_mask,
    validate_mac_address,
    validate_vlan_id,
)
from ...ssh.lpar import resolve_lpar_cli_name

__all__ = ["InstallHandle", "install_vios"]

_logger = logging.getLogger(__name__)


class InstallHandle(TypedDict):
    """What a detached ``installios`` submission leaves the caller to work with.

    Every key is composed by this package and none is read back from the HMC, so
    no firmware level can vary the shape. It is a package-owned result rather
    than an opaque HMC resource payload.

    There is no HMC job on this path (ADR 0069/0070), so ``pid`` and
    ``log_path`` are the only handles on an install in flight.
    """

    system: str
    """Resolved managed-system name the install was submitted against."""

    partition: str
    """Resolved partition name ``installios -p`` received."""

    pid: int
    """PID of the detached ``installios`` process on the HMC."""

    log_path: str
    """HMC-side path the install writes to. Keyed on the partition name alone,
    so it is not unique per managed system — see :func:`install_vios`."""

    message: str
    """Operator-facing restatement of ``pid`` and ``log_path`` with the cleanup
    command a failed install needs."""


def validate_install_request(request: InstallRequest) -> None:
    """Reject an install request that cannot become an ``installios`` command.

    One list, two call sites. :func:`install_vios` calls it so a facade
    caller — who reaches no tool body — is covered; the MCP tool calls it
    *before* opening a client, which the operation cannot do because its client
    is already an argument. ``build_installios_command`` keeps its own
    independent copy as the injection boundary, trusting neither.

    Synchronous, so ADR 0029's selection rule leaves it outside the facade.
    """
    validate_install_source(request.install_source)
    validate_ipv4_address(request.client_ip)
    validate_ipv4_subnet_mask(request.subnet_mask)
    validate_ipv4_address(request.gateway)
    validate_vlan_id(request.vlan_id)
    validate_hmc_name(request.profile_name, "profile_name")
    if request.mac_address is not None:
        validate_mac_address(request.mac_address)


async def _validate_install_target(hmc: HMCClient, target_uuid: str) -> None:
    """Reject an install target whose type or state is unsafe for ``installios``.

    The entry is read under ``VirtualIOServer``, the feed the target resolved
    through: ``LogicalPartition/{vios_uuid}`` is a 404 on V10R3 (#1202).
    """
    target = await hmc.get_vios(target_uuid)
    resource = (target or {}).get("Resource") or {}
    partition_type = resource.get("PartitionType")
    if partition_type != "Virtual IO Server":
        raise HMCError(
            f"Cannot install on target {target_uuid!r}: partition type is "
            f"{partition_type!r}; installios requires a Virtual I/O Server.",
            status_code=409,
        )
    state = resource.get("PartitionState")
    if state != "not activated":
        raise HMCError(
            f"Cannot install on target {target_uuid!r}: current state is {state!r}; "
            "it must be 'not activated' to install. Power it off "
            "(hmc_power_off_vios) and confirm with hmc_list_vios before retrying.",
            status_code=409,
        )


async def install_vios(
    hmc: HMCClient,
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    request: InstallRequest,
) -> InstallHandle:
    """Detach an ``installios`` VIOS install onto an existing VIOS partition.

    Drives the HMC command line over SSH, not the REST API: the ``InstallVIOS``
    REST job does not exist on any surveyed HMC (ADR 0069), and ``installios``
    has no REST equivalent (ADR 0070). The IBM man page scopes ``installios``
    to Virtual I/O Server images, so a general AIX or Linux NIM install stays
    on the NIM master and is out of scope here. The target resolves through the
    ``VirtualIOServer`` feed only (ADR 0203).

    Semantics are submit-and-detach. The install is a full network
    installation that outlives one SSH session, so the operation launches
    ``installios`` under ``nohup`` with stdin closed and returns as soon as the
    HMC reports the backgrounded PID. There is no HMC job on this path and
    nothing to poll: the returned mapping is an :class:`InstallHandle`, carrying
    the resolved ``system`` and ``partition`` names, the remote ``pid``, the
    ``log_path`` the install writes to, and a ``message`` restating both. Track
    progress through that log or the partition console, then confirm the
    outcome with the partition state operations. Clean up a failed install with
    ``installios -u`` on the HMC before retrying.

    Requires hmcsuperadmin-level HMC authority (e.g. hscroot) and a powered-off
    target VIOS that already exists with a profile.

    Ownership authorization is classified in ADR 0092 §3.4a, which is the
    authoritative record; that row, not this docstring, carries the reasoning.

    Before composing the command, the operation reads the resolved
    ``VirtualIOServer`` resource and rejects anything that is not a Virtual I/O
    Server or is not in the ``not activated`` state. This applies to name and
    UUID selectors, so a returned handle always means the locally checked
    target passed both stated preconditions; the detached process's later
    outcome still reaches only the HMC-side log.

    Submission is not idempotent, and the log path collides more widely than
    the partition. Nothing detects an install already running against the
    target, so a second call submits a second detached process and both write
    the same disk. Separately, the log path is keyed on the **partition name
    alone** — the managed system is not part of it — and the redirect
    truncates, so two same-named partitions on two different managed systems
    behind one HMC share one log file and each destroys the other's only
    diagnostic record. The returned ``log_path`` is therefore not unique per
    system. Serializing per partition name *across every managed system on the
    HMC* is the caller's responsibility.

    Args:
        hmc: Connected client; its configuration also carries the SSH
            credentials the CLI bridge submits with.
        system_name_or_uuid: Managed-system name or UUID hosting the VIOS;
            ``installios -s`` needs it explicitly.
        vios_name_or_uuid: Powered-off VIOS partition name or UUID.
        request: Grouped :class:`InstallRequest` containing the install-image
            source, install-time IPv4 network settings, partition profile,
            optional VLAN identifier, and optional client MAC address.

    Raises:
        ValueError: If an argument cannot be part of an ``installios``
            invocation, or if a name resolves to no VIOS or system. Both are
            raised before anything is submitted.
        HMCError: If the target is not a Virtual I/O Server or is not powered
            off. The check runs before SSH submission.
        HMCCLIError: Either from mapping a UUID target to its CLI name over
            SSH — no matching ``lssyscfg`` row, or a transport failure on that
            read — or from the submission itself failing or reporting no PID.
            The exception type alone does not say which, so it does not tell a
            caller whether an ``installios`` was started: a resolution failure
            submits nothing and needs no ``installios -u`` cleanup, while a
            failed submission may. When that distinction matters, resolve the
            target to a name first and pass the name.
    """
    validate_install_request(request)

    system_uuid = await resolve_system_uuid(hmc, system_name_or_uuid)
    target_uuid = await resolve_vios_uuid(
        hmc, vios_name_or_uuid, system_name_or_uuid=system_uuid
    )
    await _validate_install_target(hmc, target_uuid)
    system_name = (
        system_name_or_uuid
        if not is_uuid(system_name_or_uuid)
        else await resolve_system_name(hmc, system_uuid)
    )
    partition_name = (
        vios_name_or_uuid
        if not is_uuid(vios_name_or_uuid)
        else await resolve_lpar_cli_name(hmc.config, target_uuid, system_name)
    )

    command, log_path = build_installios_command(system_name, partition_name, request)
    # The record precedes the irreversible submit, because a submit that raises
    # cannot say whether anything was submitted. It goes on the reserved audit
    # logger rather than this module's, which nothing configures (ADR 0102).
    audit.record_install_attempted(
        system=system_name,
        partition=partition_name,
        log_path=log_path,
        host=hmc.config.host,
        agent_id=hmc.config.agent_id or "hmcpctl",
    )
    pid = await run_installios(hmc.config, command)
    audit.record_install_submitted(
        system=system_name,
        partition=partition_name,
        pid=pid,
        log_path=log_path,
        host=hmc.config.host,
        agent_id=hmc.config.agent_id or "hmcpctl",
    )
    # Keep the human-readable module log for embedders that configured it.
    _logger.info(
        "Detached installios on %s/%s: pid %s, log %s",
        system_name,
        partition_name,
        pid,
        log_path,
    )
    return {
        "system": system_name,
        "partition": partition_name,
        "pid": pid,
        "log_path": log_path,
        "message": (
            "installios submitted and detached; no HMC job exists on this "
            f"path. Monitor PID {pid} via {log_path} or the partition "
            "console; run 'installios -u' on the HMC to clean up a failed "
            "install."
        ),
    }
