"""MCP tools for VIOS lifecycle, NIM install, and backup/restore."""

from __future__ import annotations

from typing import Any

from pydantic import StrictBool

from ..._app import (
    with_client,
)
from ...documents.boot import select_boot_string
from ...documents.lpar import VIOS_DEFAULT_RESOURCES, LparResources
from ...documents.lpar_affinity_group import AffinityGroupID, validate_affinity_group_id
from ...documents.lpar_creation_memory import LparCreationMemory
from ...documents.lpar_hardware_memory import HardwareMemoryFlag
from ...documents.lpar_memory_layout import LparMemoryLayout
from ...documents.lpar_security_policy import (
    LparSecurityPolicy,
    SecurityPolicyResult,
    SecurityPolicyState,
)
from ...documents.lpar_serial import VirtualSerialAdapter, validate_serial_input
from ...documents.lpar_start import LparStartSettings
from ...documents.lpar_vtpm import LparVtpmSettings, VtpmState
from ...operations.lpar.security_policy import (
    configure_lpar_security_policy,
    read_lpar_security_policy,
)
from ...operations.lpar.vtpm import VtpmResult, configure_lpar_vtpm, read_lpar_vtpm
from ...operations.vios.boot_order import read_vios_boot_order, set_vios_boot_order
from ...operations.vios.core import (
    BackupType,
    RestoreBackupType,
    ViosCreation,
    backup_vios,
    create_vios,
    delete_vios,
    list_vios_backups,
    power_vios,
    restore_vios,
    validate_vios_backup_request,
    validate_vios_restore_request,
)
from ...operations.vios.install import (
    install_vios,
    validate_install_request,
)
from ...ssh.install import InstallRequest
from ...tool_registry import tool_module

tool, register_tools, tool_security = tool_module()


@tool(
    effect="mutate",
    operation="vios.create",
    target_kind="managed_system",
    exhaustive_targets=False,
)
def hmc_create_vios(
    system_name_or_uuid: str,
    name: str,
    resources: LparResources = VIOS_DEFAULT_RESOURCES,
    profile: str | None = None,
    vtpm_settings: LparVtpmSettings | None = None,
    security_policy: LparSecurityPolicy | None = None,
    hardware_mem_encryption: HardwareMemoryFlag | None = None,
    hardware_mem_expansion: HardwareMemoryFlag | None = None,
    memory_layout: LparMemoryLayout | None = None,
    virtual_serial_adapters: tuple[VirtualSerialAdapter, ...] = (),
    max_virtual_slots: int | None = None,
    creation_memory: LparCreationMemory | None = None,
    affinity_group_id: AffinityGroupID | None = None,
    start_settings: LparStartSettings | None = None,
) -> dict[str, Any] | None:
    """Create a new Virtual IO Server (VIOS) partition on a managed system.

    system_name_or_uuid is the target managed system name or UUID.
    Memory values are in MiB; procs are shared processing units (fractional
    ok). The VIOS is created powered off with default settings — install the
    OS with hmc_install_vios before using it as a storage/network server.
    This creates a real partition — confirm its name and system before calling.
    Returns the HMC's entry for the created VIOS, whose PartitionState reads
    'not activated'.

    Args:
        system_name_or_uuid: Target managed-system name or UUID.
        name: Name for the new VIOS partition.
        creation_memory: Optional eight strict creation-only memory fields. Explicit
            shared mode is required for entitlement, weight and paging selectors;
            providers require independent contained ownership admission. Omission
            preserves defaults; zero and secondary ID "none" remain explicit.
            Saved AME zero or numeric 1–10 declares no AIX intent, including VIOS
            and IBM i; positive AME requires selected-system capability. Saved and
            current configured observations are separate and gate follow-ups;
            unavailable evidence is incomplete. AIX-only guest runtime compression
            guidance remains separate: no activation, runtime or replay guarantee.
        resources: Memory and processor settings for the VIOS.
        max_virtual_slots: Optional maximum virtual I/O slots, required explicitly for serial records.
        virtual_serial_adapters: Optional strict seven-component serial creation records
            (64 KiB encoded maximum). Empty preserves defaults. Unique local slots >=2
            require explicit max_virtual_slots; peers must be contained and authorized.
            Client eligibility is HMC-final in every environment. No reciprocal mutation,
            retry, activation or traffic proof. Saved configuration/pair observations gate
            follow-ups; controller current observations remain unavailable.
        memory_layout: Optional advertised HPT/PPT creation ratios only.
            Native single-record creation requires explicit resources; saved
            identity/ratio verification must succeed. Controller mode has no
            named profile and returns incomplete verification when current
            values are unavailable. No huge-page or KVM reservation fields,
            activation or rollback.
        start_settings: Optional five creation-only boot/start settings. Omission preserves
            defaults; explicit false is retained. Controllers require contained ownership
            admission and independent required-plane verification before follow-up effects.
        affinity_group_id: Optional native affinity group: integer 1–255 or literal none;
            omission preserves defaults. Fresh classic saved-profile proof gates follow-ups;
            native partition mismatch/unavailability is reported separately. Controller
            saved proof remains unavailable. No current/runtime or placement claim.
        hardware_mem_encryption: Optional hardware memory encryption access;
            omission preserves defaults, false explicitly disables access.
        hardware_mem_expansion: Optional hardware memory expansion access;
            omission preserves defaults, false explicitly disables access.
        security_policy: Optional strict pending secure-boot/keystore policy.
            Signed enablement is irreversible; store requires inactivity and HMC
            bounds. Linux selection declares intent, not guest proof. No key
            actions; unverified policy stops follow-ups.
        vtpm_settings: Optional advertised vTPM creation fields, encoded in the native creation record; no profile apply or activation. Unverified creation must be inspected before retrying.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.
    """

    if start_settings is not None:
        if not isinstance(start_settings, LparStartSettings):
            raise TypeError("start_settings must be LparStartSettings")
        start_settings.validate_creation("Virtual IO Server")
    if creation_memory is not None and not isinstance(
        creation_memory, LparCreationMemory
    ):
        raise TypeError("creation_memory must be LparCreationMemory")
    validate_serial_input(virtual_serial_adapters, max_virtual_slots)
    if memory_layout is not None:
        if not isinstance(memory_layout, LparMemoryLayout):
            raise TypeError("memory_layout must be LparMemoryLayout")
        memory_layout.validate_creation("Virtual IO Server")
    validate_affinity_group_id(affinity_group_id)
    return with_client(
        lambda hmc: create_vios(
            hmc,
            system_name_or_uuid,
            ViosCreation(
                name,
                resources,
                vtpm_settings=vtpm_settings,
                security_policy=security_policy,
                hardware_mem_encryption=hardware_mem_encryption,
                hardware_mem_expansion=hardware_mem_expansion,
                memory_layout=memory_layout,
                max_virtual_slots=max_virtual_slots,
                virtual_serial_adapters=virtual_serial_adapters,
                creation_memory=creation_memory,
                affinity_group_id=affinity_group_id,
                start_settings=start_settings,
            ),
        ),
        profile=profile,
    )


@tool(effect="destructive", operation="vios.delete", target_kind="vios")
def hmc_delete_vios(
    vios_name_or_uuid: str,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> str:
    """Delete (destroy) a VIOS partition by name or UUID.

    The VIOS must be powered off first (use hmc_power_off_vios and confirm
    with hmc_list_vios). This tool refuses to
    delete a VIOS whose current state is anything other than 'not activated',
    matching the precondition check pattern used by hmc_remove_memory_pool.
    This permanently removes the VIOS and its profiles from the HMC — it is
    irreversible. Confirm the target with hmc_list_vios before calling. Returns a
    confirmation string (immediate delete — no job to poll).

    system_name_or_uuid constrains both VIOS names and UUIDs to the selected
    managed system. A UUID outside that system is rejected.

    Raises:
        HMCError: If the VIOS state is not 'not activated' (HTTP 409).

    Args:
        vios_name_or_uuid: VIOS partition name or UUID.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.
        system_name_or_uuid: Optional managed system used to disambiguate a VIOS name.
    """

    return with_client(
        lambda hmc: delete_vios(
            hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
        ),
        profile=profile,
    )


@tool(effect="destructive", operation="vios.install", target_kind="vios")
def hmc_install_vios(
    vios_name_or_uuid: str,
    system_name_or_uuid: str,
    install_source: str,
    vios_ip: str,
    nim_subnetmask: str,
    nim_gateway: str,
    profile_name: str = "default",
    vlan_id: str = "0",
    mac_address: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Install a VIOS onto an existing partition via the HMC ``installios`` CLI.

    This tool drives the HMC command line over SSH, not the REST API: the
    ``InstallVIOS`` REST job this operation once targeted does not exist on any
    surveyed HMC (ADR 0069), and ``installios`` has no REST equivalent (the
    grammar is recorded in ADR 0070).

    Semantics are submit-and-detach. The install is a full NIM network
    installation that typically runs far longer than one SSH session; the tool
    launches ``installios`` in the background on the HMC (``nohup``, stdin
    closed) and returns as soon as the process is submitted, reporting the
    remote PID and the log path (``/tmp/hmcpctl-installios-<partition>.log``).
    It cannot report the install's progress or outcome. There is no HMC job on
    this path — hmc_get_job / hmc_wait_for_job do not apply. Monitor the
    install through the partition's console (mkvterm) or the log file, then
    confirm with the partition state tools. If an install fails mid-flight,
    clean up the NIM resources with ``installios -u`` in an SSH session before
    retrying.

    Requires hmcsuperadmin-level HMC authority (e.g. hscroot). The target must
    be a powered-off VIOS partition that already exists with a profile.

    Args:
        vios_name_or_uuid: Powered-off VIOS partition name or UUID.
        system_name_or_uuid: Managed-system name or UUID hosting the VIOS;
            ``installios -s`` needs it explicitly.
        install_source: Where the install image comes from (``installios
            -d``): a device path such as ``/dev/cdrom`` or an ``lsmediadev``
            USB device, an absolute path on the HMC to a ``backupios``
            nim_resources tarball or VIOS ISO, or ``server:/path`` for an
            NFS-served backup. Replaces the retired ``nim_ip`` parameter:
            under CLI semantics the HMC itself serves the image, so there is
            no external NIM-server address.
        vios_ip: IPv4 address assigned to the VIOS during installation
            (``-i``); unchanged from the REST-era parameter.
        nim_subnetmask: IPv4 subnet mask for the VIOS's install-time network
            interface (``-S``); now configures the client side, not a remote
            NIM server.
        nim_gateway: IPv4 gateway used during installation (``-g``); same
            client-side semantics as ``nim_subnetmask``.
        profile_name: Partition profile holding the install resources
            (``-r``); defaults to ``default``.
        vlan_id: Install-network VLAN tag identifier (``-V``); ``"0"`` for
            untagged traffic.
        mac_address: Optional client MAC address (``-m``). When omitted,
            ``installios`` discovers it, which can time out on some networks.
        profile: Optional TOML profile name; uses environment defaults when
            omitted.
    """
    # install_vios validates too, but only once its client exists. Calling the
    # same list here rejects a malformed argument before an HMC session opens.
    request = InstallRequest(
        install_source=install_source,
        client_ip=vios_ip,
        subnet_mask=nim_subnetmask,
        gateway=nim_gateway,
        profile_name=profile_name,
        vlan_id=vlan_id,
        mac_address=mac_address,
    )
    validate_install_request(request)

    async def _go(hmc):
        return await install_vios(
            hmc,
            system_name_or_uuid,
            vios_name_or_uuid,
            request,
        )

    # `install_vios` returns an `InstallHandle`, and a `TypedDict` is not assignable
    # to `dict[str, Any]`. Widen here rather than narrowing this tool's return
    # annotation, which would move the derived MCP output schema.
    return dict(with_client(_go, profile=profile))


@tool(effect="read", operation="vios.list_backups", target_kind="vios")
def hmc_list_vios_backups(
    vios_name_or_uuid: str,
    profile: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
) -> list[dict[str, str]]:
    """List a VIOS backup catalog with the supported ``lsviosbk`` command.

    Resolves the required VIOS selector to a UUID, requests the explicit
    ``name,type`` CSV projection, and validates its header and every row.
    Requires HMC V10 or newer; no older-HMC fallback is provided.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID.
        system_name_or_uuid: Optional managed-system name or UUID to scope VIOS lookup.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.

    Raises:
        ValueError: If the ``lsviosbk`` CSV is malformed.
    """

    return with_client(
        lambda hmc: list_vios_backups(
            hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
        ),
        profile=profile,
    )


@tool(
    effect="mutate",
    operation="vios.backup",
    target_kind="vios",
    # An SSP backup can cover the cluster and associated nodes beyond this VIOS.
    exhaustive_targets=False,
)
def hmc_backup_vios(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    *,
    backup_name: str,
    backup_type: BackupType = "vios",
    profile: str | None = None,
) -> str:
    """Create a named VIOS backup with the supported ``mkviosbk`` command.

    Both managed-system and VIOS selectors are required metadata, but an SSP
    backup can affect its wider cluster, so access policy requires
    ``targets = "all-targets"``. ``backup_type`` is limited to ``vios``,
    ``viosioconfig``, or ``ssp`` and defaults to ``vios``. The backup name must
    identify one catalog entry, not a path or option. Returns the raw HMC CLI
    output. Requires HMC V10 or newer; no older-HMC fallback is provided.

    Args:
        system_name_or_uuid: Managed system name or UUID. UUIDs resolve to MTMS.
        vios_name_or_uuid: VIOS partition name or UUID.
        backup_name: Name for the new backup catalog entry. The HMC lists the
            entry as ``<backup_name>.tar.gz`` (observed on V10R3), and
            hmc_restore_vios takes that listed name, not this one.
        backup_type: Backup kind: vios, viosioconfig, or ssp.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.

    Raises:
        ValueError: If the backup type or catalog name is invalid, or a selector
            cannot be resolved to the required CLI identity.
    """

    validate_vios_backup_request(backup_name, backup_type)

    return with_client(
        lambda hmc: backup_vios(
            hmc,
            vios_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
            backup_name=backup_name,
            backup_type=backup_type,
        ),
        profile=profile,
    )


@tool(
    effect="destructive",
    operation="vios.restore",
    target_kind="vios",
    # An SSP restore can affect the cluster beyond the selected VIOS (#282).
    exhaustive_targets=False,
)
def hmc_restore_vios(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    backup_name: str,
    *,
    backup_type: RestoreBackupType,
    restart_if_required: bool = False,
    profile: str | None = None,
) -> str:
    """Restore a catalog entry with the supported ``rstviosbk`` command.

    Both managed-system and VIOS selectors are required. ``backup_type`` must
    be ``viosioconfig`` or ``ssp``; full-image ``vios`` restore is unsupported.
    When ``restart_if_required`` is true, ``-r`` authorizes a VIOS restart only
    after a failed restore attempt. The catalog name must not be a path, option,
    empty, or padded value. Returns the raw HMC CLI output.
    Requires HMC V10 or newer; no older-HMC fallback is provided.

    Args:
        system_name_or_uuid: Managed system name or UUID. UUIDs resolve to MTMS.
        vios_name_or_uuid: VIOS partition name or UUID.
        backup_name: Backup catalog name returned by hmc_list_vios_backups.
        backup_type: Restore kind: viosioconfig or ssp.
        restart_if_required: Append ``-r`` to authorize a conditional restart.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.

    Raises:
        ValueError: If the restore type or catalog name is invalid, or a selector
            cannot be resolved to the required CLI identity.
    """

    validate_vios_restore_request(backup_name, backup_type)

    return with_client(
        lambda hmc: restore_vios(
            hmc,
            vios_name_or_uuid,
            backup_name,
            system_name_or_uuid=system_name_or_uuid,
            backup_type=backup_type,
            restart_if_required=restart_if_required,
        ),
        profile=profile,
    )


@tool(effect="mutate", operation="vios.power_on", target_kind="vios")
def hmc_power_on_vios(
    vios_name_or_uuid: str,
    wait: bool = False,
    timeout_seconds: int = 300,
    poll_interval: int = 5,
    profile: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Power on a VIOS, optionally waiting for a normalized job outcome.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID.
        wait: Wait for the power job's terminal outcome when true.
        timeout_seconds: Maximum client-side wait in seconds.
        poll_interval: Seconds between job-status requests while waiting.
        system_name_or_uuid: Optional managed-system name or UUID to scope VIOS lookup.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.
    """

    return with_client(
        lambda hmc: power_vios(
            hmc,
            vios_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
            power_on=True,
            wait=wait,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
        ),
        profile=profile,
    )


@tool(effect="destructive", operation="vios.power_off", target_kind="vios")
def hmc_power_off_vios(
    vios_name_or_uuid: str,
    immediate: bool = False,
    wait: bool = False,
    timeout_seconds: int = 300,
    poll_interval: int = 5,
    profile: str | None = None,
    system_name_or_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Power off a VIOS, optionally scoped by system and waiting for completion.

    Args:
        vios_name_or_uuid: VIOS partition name or UUID.
        immediate: Request immediate shutdown instead of an orderly shutdown.
        wait: Wait for the power job's terminal outcome when true.
        timeout_seconds: Maximum client-side wait in seconds.
        poll_interval: Seconds between job-status requests while waiting.
        profile: Optional HMC connection profile, distinct from a logical-partition
            profile; uses environment defaults when omitted.
        system_name_or_uuid: Optional managed system used to disambiguate a VIOS name.
    """

    return with_client(
        lambda hmc: power_vios(
            hmc,
            vios_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
            power_on=False,
            immediate=immediate,
            wait=wait,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
        ),
        profile=profile,
    )


@tool(effect="read", operation="vios.get_vtpm_settings", target_kind="vios")
def hmc_get_vios_vtpm_settings(
    system_name_or_uuid: str, vios_name_or_uuid: str, profile: str | None = None
) -> VtpmState:
    """Read one contained VIOS partition's vTPM configuration.

    Args:
        system_name_or_uuid: Selected managed system name or UUID.
        vios_name_or_uuid: Contained Virtual I/O Server name or UUID.
        profile: Optional configured HMC connection profile.
    """
    return with_client(
        lambda hmc: read_lpar_vtpm(
            hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid, vios=True
        ),
        profile=profile,
    )


@tool(effect="destructive", operation="vios.configure_vtpm", target_kind="vios")
def hmc_configure_vios_vtpm(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    settings: LparVtpmSettings,
    acknowledge_data_loss: StrictBool = False,
    ownership_override: bool = False,
    profile: str | None = None,
) -> VtpmResult:
    """Configure an inactive VIOS's advertised vTPM settings without implicit reset.

    Disabling enabled vTPM can destroy keys and stored data; separate explicit
    acknowledgement is mandatory. No activation/profile/key action is performed.

    Args:
        system_name_or_uuid: Selected managed system name or UUID.
        vios_name_or_uuid: Contained Virtual I/O Server name or UUID.
        settings: Three typed optional fields; omitted values are preserved.
        acknowledge_data_loss: Explicit consent to losing keys/data on enabled disable.
        ownership_override: Operator-approved ownership bypass, separate from data-loss consent.
        profile: Optional configured HMC connection profile.
    """
    return with_client(
        lambda hmc: configure_lpar_vtpm(
            hmc,
            vios_name_or_uuid,
            settings,
            system_name_or_uuid=system_name_or_uuid,
            vios=True,
            acknowledge_data_loss=acknowledge_data_loss,
            ownership_override=ownership_override,
        ),
        profile=profile,
    )


@tool(effect="read", operation="vios.get_security_policy", target_kind="vios")
def hmc_get_vios_security_policy(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    profile: str | None = None,
) -> SecurityPolicyState:
    """Read contained partition pending policy and separate current secure boot.

    Configuration proves no guest OS, runtime enforcement or key readiness.

    Args:
        system_name_or_uuid: Containing managed system name or UUID.
        vios_name_or_uuid: Contained VIOS partition name or UUID.
        profile: HMC connection profile, distinct from a logical-partition profile.
    """
    return with_client(
        lambda hmc: read_lpar_security_policy(
            hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid, vios=True
        ),
        profile=profile,
    )


@tool(
    effect="destructive", operation="vios.configure_security_policy", target_kind="vios"
)
def hmc_configure_vios_security_policy(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    settings: LparSecurityPolicy,
    ownership_override: bool = False,
    profile: str | None = None,
) -> SecurityPolicyResult:
    """Configure security policy once; verify pending policy separately from current boot.

    WARNING: Secure boot can be weakened. Signed-update/Linux enables are irreversible;
    store disable requires HMC emptiness checks and nonzero shrink requires Power11.
    Enabling/increasing a store or enabling dynamic features requires inactivity.
    Bypass provisions PK without authenticating against the old PK. Linux field selection
    declares intent only. Configuration proves no guest OS, enforcement or key readiness.
    Inspect uncertain outcomes before retrying; no power, profile, key action or replay.

    Args:
        system_name_or_uuid: Containing managed system name or UUID.
        vios_name_or_uuid: Contained VIOS partition name or UUID.
        settings: Nonempty strict policy; omitted fields preserve, false/zero are explicit.
        ownership_override: Operator-approved ownership bypass.
        profile: HMC connection profile, distinct from a logical-partition profile.
    """
    return with_client(
        lambda hmc: configure_lpar_security_policy(
            hmc,
            vios_name_or_uuid,
            settings,
            system_name_or_uuid=system_name_or_uuid,
            ownership_override=ownership_override,
            vios=True,
        ),
        profile=profile,
    )


@tool(effect="read", operation="vios.read_boot_order", target_kind="vios")
def hmc_read_vios_boot_order(
    system_name_or_uuid: str, vios_name_or_uuid: str, profile: str | None = None
) -> dict[str, Any]:
    """Read exact stored VIOS pending text through contained native identity.

    Missing/malformed/unbound observation is an error; null means observed empty.
    Stored configuration does not prove bootability or activate the VIOS.

    Args:
        system_name_or_uuid: CLI name or UUID of the containing managed system.
        vios_name_or_uuid: Name or UUID of the VirtualIOServer on that system.
        profile: Configured HMC profile, or the default when omitted.
    """
    return dict(
        with_client(
            lambda hmc: read_vios_boot_order(
                hmc, vios_name_or_uuid, system_name_or_uuid=system_name_or_uuid
            ),
            profile=profile,
        )
    )


@tool(effect="mutate", operation="vios.set_boot_order", target_kind="vios")
def hmc_set_vios_boot_order(
    system_name_or_uuid: str,
    vios_name_or_uuid: str,
    devices: list[str] | None = None,
    *,
    ownership_override: bool = False,
    profile: str | None = None,
    boot_string: str | None = None,
) -> dict[str, Any]:
    """Set VIOS pending text once and independently verify exact stored text.

    Supply legacy devices or exact printable boot_string (non-whitespace, <=16KiB UTF-8),
    never both. No clear/retry/activation; uncertainty requires inspection. Read/write
    results contain exactly vios_uuid, vios_name and pending_boot_string.

    Args:
        system_name_or_uuid: CLI name or UUID of the containing managed system.
        vios_name_or_uuid: Name or UUID of the VirtualIOServer on that system.
        devices: Legacy absolute device paths in priority order; mutually exclusive with boot_string.
        ownership_override: Skip ownership-token validation when true.
        profile: Configured HMC profile, or the default when omitted.
        boot_string: Exact printable raw text with a non-whitespace character, at most 16384 UTF-8 bytes; preserved without normalization, mutually exclusive with devices.
    """
    select_boot_string(devices, boot_string)
    return dict(
        with_client(
            lambda hmc: set_vios_boot_order(
                hmc,
                vios_name_or_uuid,
                devices,
                system_name_or_uuid=system_name_or_uuid,
                ownership_override=ownership_override,
                boot_string=boot_string,
            ),
            profile=profile,
        )
    )
