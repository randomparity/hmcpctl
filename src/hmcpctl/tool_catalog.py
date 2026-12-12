"""Immutable tool classifications shared by the CLI and MCP adapter."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from keyword import iskeyword
from types import MappingProxyType

from hmcpctl.call_context import HOLD_EXEMPT_TOOLS
from hmcpctl.tool_security import (
    EFFECTS,
    TARGET_KINDS,
    Effect,
    TargetKind,
    TargetSelector,
    ToolSecurity,
)

_OPERATION = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# Consumer contract in ADR 0454, checked against its operation table in discovery tests.
CORE_OPERATIONS: frozenset[str] = frozenset(
    {
        "adapter.add_network",
        "boot_order.read",
        "boot_order.set",
        "capacity.report",
        "job.get",
        "job.wait",
        "lpar.capture_console",
        "lpar.create",
        "lpar.decommission",
        "lpar.delete",
        "lpar.dlpar_mem",
        "lpar.dlpar_proc",
        "lpar.get",
        "lpar.get_description",
        "lpar.get_state",
        "lpar.inspect",
        "lpar.list",
        "lpar.list_ownership",
        "lpar.list_refcodes",
        "lpar.power",
        "lpar.power_off",
        "lpar.power_on",
        "lpar.prepare_host_handoff",
        "lpar.set_description",
        "lpar_profile.save_current",
        "media.delete",
        "media.list",
        "media.list_mappings",
        "media.mount",
        "media.unmount",
        "media.upload_iso",
        "network.list_switches",
        "pcie.list_sriov_adapters",
        "pcie.list_sriov_logical_ports",
        "provision.lpar",
        "sriov.assign_logical_port",
        "sriov.unassign_logical_port",
        "storage.create_disk",
        "storage.delete_disk",
        "storage.detach_mapping",
        "storage.list_volume_groups",
        "storage.map",
        "system.get",
        "system.list",
        "vios.list",
    }
)

# The partition is resolved inside the operation (ADR 0327 Decision 2).
RUNTIME_PARTITION_TOOLS = frozenset({"hmc_detach_storage_mapping"})


def hold_guarded(name: str, security: ToolSecurity) -> bool:
    """Whether the ADR 0193 hold hook can refuse this tool, requiring a hold ID."""
    if security.effect == "read" or name in HOLD_EXEMPT_TOOLS:
        return False
    return name in RUNTIME_PARTITION_TOOLS or any(
        target.kind == "lpar" for target in security.targets
    )


def validate_security_record(name: str, security: ToolSecurity) -> None:
    """Reject a contradictory classification before a reader can use it."""
    if security.effect not in EFFECTS:
        raise ValueError(f"{name}: unknown effect {security.effect!r}")
    if not _OPERATION.match(security.operation):
        raise ValueError(
            f"{name}: operation {security.operation!r} must be '<domain>.<verb>'"
        )
    kinds = {security.target_kind, *(target.kind for target in security.targets)}
    if unknown := sorted(kinds - TARGET_KINDS):
        raise ValueError(f"{name}: unknown target_kind {unknown}")
    if security.exhaustive_targets and not security.targets:
        raise ValueError(
            f"{name}: exhaustive_targets requires at least one target selector; a "
            "policy targets table would have nothing to bind on"
        )

    if security.system_partition_write and (
        security.effect == "read"
        or security.target_kind != "managed_system"
        or not any(t.kind == "managed_system" and t.required for t in security.targets)
    ):
        raise ValueError(
            f"{name}: system_partition_write requires a non-read managed-system tool "
            "with a required managed-system selector"
        )

    paths = [target.path for target in security.targets]
    if len(paths) != len(set(paths)):
        raise ValueError(f"{name}: duplicate target argument in {sorted(paths)}")
    _validate_target_kind(name, security)
    _validate_selector_identifiers(name, security)


def _validate_target_kind(name: str, security: ToolSecurity) -> None:
    if security.target_kind == "none" and (
        security.targets or security.connection_argument is not None
    ):
        raise ValueError(
            f"{name}: target_kind 'none' allows no targets and no connection argument"
        )
    if security.target_kind not in ("none", "console") and not any(
        target.kind == security.target_kind for target in security.targets
    ):
        raise ValueError(
            f"{name}: target_kind {security.target_kind!r} has no matching target selector"
        )


def _validate_selector_identifiers(name: str, security: ToolSecurity) -> None:
    connection = security.connection_argument
    if connection is not None and (
        not connection.isidentifier() or iskeyword(connection)
    ):
        raise ValueError(
            f"{name}: connection argument {connection!r} must be a Python parameter name"
        )

    for selector in security.targets:
        components = (
            (selector.argument,)
            if selector.container is None
            else (selector.container, selector.argument)
        )
        if any(not part.isidentifier() or iskeyword(part) for part in components):
            raise ValueError(
                f"{name}: target selector {selector.path!r} must use Python identifiers"
            )


def build_tool_security(
    entries: Iterable[tuple[str, ToolSecurity]],
) -> Mapping[str, ToolSecurity]:
    """Index checked records without collapsing duplicate names or operations."""
    records: dict[str, ToolSecurity] = {}
    operations: dict[str, str] = {}
    for name, security in entries:
        if name in records:
            raise ValueError(f"duplicate tool name {name!r}")
        if (owner := operations.get(security.operation)) is not None:
            raise ValueError(
                f"duplicate operation {security.operation!r} on {owner!r} and {name!r}"
            )
        validate_security_record(name, security)
        records[name] = security
        operations[security.operation] = name
    return MappingProxyType(records)


def _entry(
    name: str,
    effect: Effect,
    operation: str,
    target_kind: TargetKind,
    targets: tuple[TargetSelector, ...] = (),
    *,
    exhaustive_targets: bool = False,
    connection_argument: str | None = "profile",
    system_partition_write: bool = False,
) -> tuple[str, ToolSecurity]:
    return (
        name,
        ToolSecurity(
            effect=effect,
            operation=operation,
            target_kind=target_kind,
            targets=targets,
            connection_argument=connection_argument,
            exhaustive_targets=exhaustive_targets,
            system_partition_write=system_partition_write,
        ),
    )


_SYSTEM = TargetSelector("managed_system", "system_name_or_uuid", True)
_OPTIONAL_SYSTEM = TargetSelector("managed_system", "system_name_or_uuid", False)
_LPAR = TargetSelector("lpar", "lpar_name_or_uuid", True)
_OPTIONAL_LPAR = TargetSelector("lpar", "lpar_name_or_uuid", False)
_VIOS = TargetSelector("vios", "vios_name_or_uuid", True)
_CONSOLE = TargetSelector("console", "console_uuid", True)
_METRIC_RESOURCE = TargetSelector("metric_resource", "resource_name_or_uuid", True)
_TARGET_SYSTEM = TargetSelector("managed_system", "target_system_name_or_uuid", True)
_USER_PROFILE = TargetSelector("user", "user_profile_uuid", True)

_LPAR_AND_SYSTEM = (_LPAR, _SYSTEM)
_LPAR_AND_OPTIONAL_SYSTEM = (_LPAR, _OPTIONAL_SYSTEM)
_VIOS_AND_OPTIONAL_SYSTEM = (_VIOS, _OPTIONAL_SYSTEM)
_SYSTEM_AND_VIOS = (_SYSTEM, _VIOS)

TOOL_SECURITY = build_tool_security(
    (
        # systems/core
        _entry("hmc_get_console_info", "read", "console.info", "console"),
        _entry(
            "hmc_list_configured_hosts",
            "read",
            "config.list_hosts",
            "none",
            connection_argument=None,
        ),
        _entry("hmc_list_systems", "read", "system.list", "console"),
        _entry(
            "hmc_list_lpars",
            "read",
            "lpar.list",
            "managed_system",
            (_OPTIONAL_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar",
            "read",
            "lpar.get",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_state",
            "read",
            "lpar.get_state",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_vios",
            "read",
            "vios.list",
            "managed_system",
            (_OPTIONAL_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_vios_storage_detail",
            "read",
            "vios.get",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry("hmc_list_resources", "read", "console.list_resources", "console"),
        _entry(
            "hmc_get_system",
            "read",
            "system.get",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_modify_system",
            "mutate",
            "system.modify",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
            system_partition_write=True,
        ),
        _entry(
            "hmc_power_on_system",
            "mutate",
            "system.power_on",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
            system_partition_write=True,
        ),
        _entry(
            "hmc_power_off_system",
            "destructive",
            "system.power_off",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
            system_partition_write=True,
        ),
        # systems/profiles
        _entry(
            "hmc_list_system_profiles",
            "read",
            "system_profile.list",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_system_profile",
            "mutate",
            "system_profile.create",
            "managed_system",
            (_SYSTEM,),
        ),
        _entry(
            "hmc_update_system_profile",
            "mutate",
            "system_profile.update",
            "managed_system",
            (_SYSTEM,),
        ),
        _entry(
            "hmc_delete_system_profile",
            "destructive",
            "system_profile.delete",
            "managed_system",
            (_SYSTEM,),
        ),
        _entry(
            "hmc_activate_system_profile",
            "destructive",
            "system_profile.activate",
            "managed_system",
            (_SYSTEM,),
            system_partition_write=True,
        ),
        # systems/processor_pools
        _entry(
            "hmc_list_shared_processor_pools",
            "read",
            "processor_pool.list",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_shared_processor_pool",
            "read",
            "processor_pool.get",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_shared_processor_pool",
            "mutate",
            "processor_pool.update",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        # inventory/capacity
        _entry("hmc_capacity_report", "read", "capacity.report", "console"),
        _entry("hmc_find_placement", "read", "placement.find", "console"),
        # jobs
        # Not exhaustive: `job_href` is a caller-supplied URI whose path replaces the
        # `job_id` selector outright — `client.get_job_entry` fetches `urlparse(job_href).path`
        # and never looks at `job_id`. A `targets` table would therefore authorize one
        # job identity while the server reads another, so ADR 0039 grants this tool only
        # under `targets = "all-targets"`. ADR 0036 already noted that a job identifier
        # is minted by the HMC at runtime and so cannot usefully appear in an allowlist.
        _entry(
            "hmc_get_job",
            "read",
            "job.get",
            "job",
            (TargetSelector("job", "job_id", True),),
        ),
        # Not exhaustive: `job_href` is a caller-supplied URI whose path replaces the
        # `job_id` selector outright — `client.get_job_entry` fetches `urlparse(job_href).path`
        # and never looks at `job_id`. A `targets` table would therefore authorize one
        # job identity while the server reads another, so ADR 0039 grants this tool only
        # under `targets = "all-targets"`. ADR 0036 already noted that a job identifier
        # is minted by the HMC at runtime and so cannot usefully appear in an allowlist.
        _entry(
            "hmc_wait_for_job",
            "read",
            "job.wait",
            "job",
            (TargetSelector("job", "job_id", True),),
        ),
        # systems/health
        _entry("hmc_fleet_health", "read", "health.fleet", "console"),
        # lpar/lifecycle
        _entry(
            "hmc_switch_lpar_paging_vios",
            "mutate",
            "lpar.switch_paging_vios",
            "lpar",
            (
                _LPAR,
                _SYSTEM,
                TargetSelector(
                    "vios", "expected_current_paging_vios_name_or_uuid", True
                ),
            ),
        ),
        _entry(
            "hmc_reset_lpar_memory_statistics",
            "destructive",
            "lpar.reset_memory_statistics",
            "lpar",
            _LPAR_AND_SYSTEM,
        ),
        # Assignment collections can name both a managed system and a nested VIOS.
        _entry(
            "hmc_modify_lpar",
            "mutate",
            "lpar.modify",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
        ),
        _entry(
            "hmc_rename_lpar",
            "mutate",
            "lpar.rename",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_dlpar_proc",
            "mutate",
            "lpar.dlpar_proc",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_dlpar_mem",
            "mutate",
            "lpar.dlpar_mem",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_lpar",
            "destructive",
            "lpar.delete",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_power_on_lpar",
            "mutate",
            "lpar.power_on",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_power_off_lpar",
            "destructive",
            "lpar.power_off",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_dump_restart_lpar",
            "destructive",
            "lpar.dump_restart",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_move_lpar_memory",
            "mutate",
            "lpar.move_memory",
            "lpar",
            (
                _LPAR,
                _SYSTEM,
                TargetSelector("lpar", "target_lpar_name_or_uuid", True),
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_move_lpar_processors",
            "mutate",
            "lpar.move_processors",
            "lpar",
            (
                _LPAR,
                _SYSTEM,
                TargetSelector("lpar", "target_lpar_name_or_uuid", True),
            ),
            exhaustive_targets=True,
        ),
        # lpar/lifecycle_boot
        _entry(
            "hmc_read_lpar_boot_order",
            "read",
            "boot_order.read",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_read_lpar_refcodes",
            "read",
            "lpar.list_refcodes",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_lpar_boot_order",
            "mutate",
            "boot_order.set",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_clear_lpar_boot_order",
            "mutate",
            "boot_order.clear",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_lpar_ownership",
            "read",
            "lpar.list_ownership",
            "managed_system",
            (_OPTIONAL_SYSTEM,),
            exhaustive_targets=True,
        ),
        # lpar/lifecycle_create
        # vNIC assignments name a nested VIOS that target extraction cannot authorize.
        _entry(
            "hmc_create_lpar", "mutate", "lpar.create", "managed_system", (_SYSTEM,)
        ),
        # vios/core
        _entry(
            "hmc_create_vios", "mutate", "vios.create", "managed_system", (_SYSTEM,)
        ),
        _entry(
            "hmc_delete_vios",
            "destructive",
            "vios.delete",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_install_vios",
            "destructive",
            "vios.install",
            "vios",
            (
                _VIOS,
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_vios_backups",
            "read",
            "vios.list_backups",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_backup_vios",
            "mutate",
            "vios.backup",
            "vios",
            _SYSTEM_AND_VIOS,
        ),
        _entry(
            "hmc_restore_vios",
            "destructive",
            "vios.restore",
            "vios",
            _SYSTEM_AND_VIOS,
        ),
        _entry(
            "hmc_power_on_vios",
            "mutate",
            "vios.power_on",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_power_off_vios",
            "destructive",
            "vios.power_off",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_vios_vtpm_settings",
            "read",
            "vios.get_vtpm_settings",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_vios_vtpm",
            "destructive",
            "vios.configure_vtpm",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_vios_security_policy",
            "read",
            "vios.get_security_policy",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_vios_security_policy",
            "destructive",
            "vios.configure_security_policy",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_read_vios_boot_order",
            "read",
            "vios.read_boot_order",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_vios_boot_order",
            "mutate",
            "vios.set_boot_order",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        # vios/labels
        _entry(
            "hmc_list_vios_fc_port_labels",
            "read",
            "vios_label.list_fc_ports",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_vios_fc_port_label",
            "mutate",
            "vios_label.set_fc_port",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_remove_vios_fc_port_label",
            "destructive",
            "vios_label.remove_fc_port",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_vios_vfc_group_labels",
            "read",
            "vios_label.list_vfc_groups",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_vios_vfc_group_label",
            "mutate",
            "vios_label.create_vfc_group",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_vios_vfc_group_label",
            "mutate",
            "vios_label.update_vfc_group",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_remove_vios_vfc_group_label",
            "destructive",
            "vios_label.remove_vfc_group",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        # virtualization/adapters
        _entry(
            "hmc_list_adapters",
            "read",
            "adapter.list",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_adapter",
            "read",
            "adapter.get",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_add_network_adapter",
            "mutate",
            "adapter.add_network",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_network_adapter",
            "mutate",
            "adapter.update_network",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # Not exhaustive: `vios_partition_id` is a slot number within one managed
        # system, reused on every system in a fleet, so a `vios` allowlist entry can
        # never name the VIOS this call actually pairs to. It has no UUID form to fall
        # back on, so ADR 0039 grants this tool only under `targets = "all-targets"`.
        _entry(
            "hmc_add_vscsi_adapter",
            "mutate",
            "adapter.add_vscsi",
            "lpar",
            (
                _LPAR,
                TargetSelector("vios", "vios_partition_id", True),
                _OPTIONAL_SYSTEM,
            ),
        ),
        # Not exhaustive: `vios_partition_id` is a slot number within one managed
        # system, reused on every system in a fleet, so a `vios` allowlist entry can
        # never name the VIOS this call actually pairs to. It has no UUID form to fall
        # back on, so ADR 0039 grants this tool only under `targets = "all-targets"`.
        _entry(
            "hmc_add_vfc_adapter",
            "mutate",
            "adapter.add_vfc",
            "lpar",
            (
                _LPAR,
                TargetSelector("vios", "vios_partition_id", True),
                _OPTIONAL_SYSTEM,
            ),
        ),
        _entry(
            "hmc_delete_adapter",
            "destructive",
            "adapter.delete",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        # storage/resources
        _entry(
            "hmc_list_volume_groups",
            "read",
            "storage.list_volume_groups",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_physical_volumes",
            "read",
            "storage.list_physical_volumes",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_volume_group",
            "mutate",
            "storage.create_volume_group",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_extend_volume_group",
            "mutate",
            "storage.extend_volume_group",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_reduce_volume_group",
            "destructive",
            "storage.reduce_volume_group",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_volume_group",
            "destructive",
            "storage.delete_volume_group",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        # Exhaustive (#1086): the LPAR, its optional system, and `vios_uuid` are declared
        # selectors, and `vg_uuid`/`disk_name` are addressed inside that VIOS, which ADR
        # 0039 treats as contained — the same surface as `hmc_create_virtual_disk` plus
        # `hmc_map_storage_to_lpar`, both table-grantable.
        _entry(
            "hmc_attach_disk_to_lpar",
            "mutate",
            "storage.attach_disk",
            "lpar",
            (
                _LPAR,
                TargetSelector("vios", "vios_uuid", True),
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_virtual_disk",
            "mutate",
            "storage.create_disk",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_virtual_disk",
            "destructive",
            "storage.delete_disk",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_extend_virtual_disk",
            "mutate",
            "storage.extend_disk",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_map_storage_to_lpar",
            "mutate",
            "storage.map",
            "vios",
            (
                _LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_media_repository",
            "mutate",
            "media.create_repository",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_resize_media_repository",
            "mutate",
            "media.resize_repository",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_optical_media",
            "mutate",
            "media.create",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_media_repository",
            "destructive",
            "media.delete_repository",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_optical_media",
            "destructive",
            "media.delete",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_media_repository",
            "read",
            "media.get_repository",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_optical_media",
            "read",
            "media.list",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_storage_mappings",
            "read",
            "storage.list_mappings",
            "vios",
            (
                _OPTIONAL_LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_detach_storage_mapping",
            "destructive",
            "storage.detach_mapping",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry("hmc_list_clusters", "read", "cluster.list", "console"),
        _entry(
            "hmc_list_shared_storage_pools", "read", "cluster.list_pools", "console"
        ),
        _entry(
            "hmc_get_shared_storage_pool",
            "read",
            "cluster.get_pool",
            "shared_storage_pool",
            (TargetSelector("shared_storage_pool", "ssp_uuid", True),),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_logical_unit",
            "mutate",
            "cluster.create_logical_unit",
            "cluster",
            (TargetSelector("cluster", "cluster_uuid", True),),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_logical_unit",
            "destructive",
            "cluster.delete_logical_unit",
            "cluster",
            (TargetSelector("cluster", "cluster_uuid", True),),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_upload_iso",
            "mutate",
            "media.upload_iso",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_optical_mappings",
            "read",
            "media.list_mappings",
            "vios",
            (
                _OPTIONAL_LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_mount_optical_media",
            "mutate",
            "media.mount",
            "vios",
            (
                _LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_unmount_optical_media",
            "destructive",
            "media.unmount",
            "vios",
            (
                _LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_load_optical_media",
            "destructive",
            "media.load",
            "vios",
            (
                _LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_unload_optical_media",
            "destructive",
            "media.unload",
            "vios",
            (
                _LPAR,
                _VIOS,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        # virtualization/network
        _entry(
            "hmc_list_virtual_switches",
            "read",
            "network.list_switches",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_virtual_networks",
            "read",
            "network.list_networks",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_virtual_network",
            "mutate",
            "network.create_network",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_virtual_network",
            "destructive",
            "network.delete_network",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_network_bridges",
            "read",
            "network.list_bridges",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        # virtualization/pcie
        _entry(
            "hmc_list_dedicated_pcie_slots",
            "read",
            "pcie.list_dedicated_slots",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_sriov_adapters",
            "read",
            "pcie.list_sriov_adapters",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_sriov_physical_ports",
            "read",
            "pcie.list_sriov_physical_ports",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_sriov_logical_ports",
            "read",
            "pcie.list_sriov_logical_ports",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_io_slots",
            "read",
            "io_slot.list",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_sriov_adapter_mode",
            "mutate",
            "sriov.set_mode",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_assign_sriov_logical_port",
            "mutate",
            "sriov.assign_logical_port",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_unassign_sriov_logical_port",
            "mutate",
            "sriov.unassign_logical_port",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # virtualization/vnic
        _entry(
            "hmc_list_fc_ports",
            "read",
            "network.list_fc_ports",
            "managed_system",
            (
                _OPTIONAL_LPAR,
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_sea_adapters",
            "read",
            "network.list_sea",
            "managed_system",
            (
                _OPTIONAL_LPAR,
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_vnics",
            "read",
            "vnic.list",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_add_vnic",
            "mutate",
            "vnic.add",
            "lpar",
            (
                _LPAR,
                _SYSTEM,
                TargetSelector("vios", "vios_name", True),
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_remove_vnic",
            "destructive",
            "vnic.remove",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_vnic_policy",
            "mutate",
            "vnic.update_policy",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # lpar/migration
        _entry(
            "hmc_migrate_lpar",
            "mutate",
            "lpar.migrate",
            "lpar",
            (
                _LPAR,
                _TARGET_SYSTEM,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_migrate_lpar_with_affinity_preflight",
            "mutate",
            "lpar.migrate_affinity",
            "lpar",
            (
                _LPAR,
                _TARGET_SYSTEM,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_migrate_validate_lpar",
            "mutate",
            "lpar.migrate_validate",
            "lpar",
            (
                _LPAR,
                _TARGET_SYSTEM,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_migrate_abort_lpar",
            "destructive",
            "lpar.migrate_abort",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_migrate_recover_lpar",
            "mutate",
            "lpar.migrate_recover",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_remote_restart_lpar",
            "destructive",
            "lpar.remote_restart",
            "lpar",
            (
                _LPAR,
                TargetSelector("managed_system", "target_system_name_or_uuid", False),
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        # templates/core
        _entry("hmc_list_partition_templates", "read", "template.list", "console"),
        _entry(
            "hmc_get_partition_template",
            "read",
            "template.get",
            "template",
            (TargetSelector("template", "template_uuid", True),),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_deploy_partition_template",
            "mutate",
            "template.deploy",
            "managed_system",
            (
                TargetSelector("template", "draft_template_uuid", True),
                _TARGET_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        # metrics/pcm
        _entry(
            "hmc_get_pcm_preferences",
            "read",
            "pcm.get_preferences",
            "metric_resource",
            (_METRIC_RESOURCE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_pcm_preferences",
            "mutate",
            "pcm.set_preferences",
            "metric_resource",
            (_METRIC_RESOURCE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_processed_metrics",
            "read",
            "metrics.processed",
            "metric_resource",
            (
                _METRIC_RESOURCE,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_processed_metric_links",
            "read",
            "metrics.processed_links",
            "metric_resource",
            (
                _METRIC_RESOURCE,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_aggregated_metrics",
            "read",
            "metrics.aggregated",
            "metric_resource",
            (
                _METRIC_RESOURCE,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_aggregated_metric_links",
            "read",
            "metrics.aggregated_links",
            "metric_resource",
            (
                _METRIC_RESOURCE,
                _OPTIONAL_SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        # users/core
        _entry(
            "hmc_list_users",
            "read",
            "user.list",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_user",
            "read",
            "user.get",
            "user",
            (
                _CONSOLE,
                _USER_PROFILE,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_user",
            "mutate",
            "user.create",
            "user",
            (
                _CONSOLE,
                TargetSelector("user", "user_id", True),
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_modify_user",
            "mutate",
            "user.modify",
            "user",
            (
                _CONSOLE,
                _USER_PROFILE,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_user",
            "destructive",
            "user.delete",
            "user",
            (
                _CONSOLE,
                _USER_PROFILE,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_task_roles",
            "read",
            "task_role.list",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_resource_roles",
            "read",
            "resource_role.list",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_remote_access",
            "read",
            "remote_access.get",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_remote_access",
            "mutate",
            "remote_access.configure",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        # updates
        _entry(
            "hmc_update_console_software",
            "destructive",
            "update.console",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_submit_available_hmc_ptfs_query",
            "mutate",
            "update.list_ptfs",
            "console",
            (_CONSOLE,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_vios_update",
            "destructive",
            "update.vios",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_vios_upgrade",
            "destructive",
            "upgrade.vios",
            "vios",
            _VIOS_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_firmware",
            "destructive",
            "update.firmware",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
            system_partition_write=True,
        ),
        # lpar/profiles
        _entry(
            "hmc_list_backup_lpar_profiles",
            "read",
            "lpar_profile.list_backups",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_backup_lpar_profile",
            "destructive",
            "lpar_profile.delete_backup",
            "managed_system",
            (_SYSTEM,),
        ),
        # Not exhaustive: `file_path` names a file on the HMC's own filesystem, which no
        # TargetKind can express, and `force=True` overwrites whatever is already there.
        # ADR 0036 placed `file_path` outside every grant; ADR 0039 makes that
        # enforceable by granting this tool only under `targets = "all-targets"`.
        _entry(
            "hmc_backup_lpar_profiles",
            "destructive",
            "lpar_profile.backup",
            "managed_system",
            (_SYSTEM,),
        ),
        # Not exhaustive, for the same reason as its backup sibling: `file_path` is an
        # HMC-side path no TargetKind names, and the restore rewrites the profiles of
        # every partition on the system from whatever that file contains.
        _entry(
            "hmc_restore_lpar_profiles",
            "destructive",
            "lpar_profile.restore",
            "managed_system",
            (_SYSTEM,),
            system_partition_write=True,
        ),
        _entry(
            "hmc_sync_lpar_profile",
            "destructive",
            "lpar_profile.sync",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_assign_dedicated_pcie_slot",
            "mutate",
            "pcie.assign_dedicated_slot",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_unassign_dedicated_pcie_slot",
            "mutate",
            "pcie.unassign_dedicated_slot",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_partition_profiles",
            "read",
            "lpar_profile.list",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_read_partition_profile",
            "read",
            "lpar_profile.read",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_partition_profile",
            "mutate",
            "lpar_profile.update",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_save_current_partition_profile",
            "destructive",
            "lpar_profile.save_current",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_default_partition_profile",
            "mutate",
            "lpar_profile.set_default",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_partition_profile",
            "destructive",
            "lpar_profile.delete",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_vios_partition_profiles",
            "read",
            "vios_profile.list",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_read_vios_partition_profile",
            "read",
            "vios_profile.read",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_update_vios_partition_profile",
            "mutate",
            "vios_profile.update",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_save_current_vios_partition_profile",
            "destructive",
            "vios_profile.save_current",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_default_vios_partition_profile",
            "mutate",
            "vios_profile.set_default",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_vios_partition_profile",
            "destructive",
            "vios_profile.delete",
            "vios",
            _SYSTEM_AND_VIOS,
            exhaustive_targets=True,
        ),
        # snapshot
        _entry(
            "hmc_snapshot_assess_affinity",
            "read",
            "snapshot.assess_affinity",
            "none",
            connection_argument=None,
        ),
        _entry(
            "hmc_snapshot_capture",
            "read",
            "snapshot.capture",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_snapshot_validate",
            "read",
            "snapshot.validate",
            "none",
            connection_argument=None,
        ),
        _entry(
            "hmc_snapshot_inspect",
            "read",
            "snapshot.inspect",
            "none",
            connection_argument=None,
        ),
        # lpar/configuration
        _entry(
            "hmc_get_minimum_affinity_policy",
            "read",
            "lpar.get_minimum_affinity_policy",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_minimum_affinity_policy",
            "mutate",
            "lpar.set_minimum_affinity_policy",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_memopt_score",
            "read",
            "lpar.get_memopt_score",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_lpar_memopt_scores",
            "read",
            "lpar.list_memopt_scores",
            "managed_system",
            (
                _OPTIONAL_LPAR,
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_system_memopt_score",
            "read",
            "system.get_memopt_score",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_plan_lpar_memopt_scores",
            "read",
            "lpar.plan_memopt_scores",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_plan_system_memopt_score",
            "read",
            "system.plan_memopt_score",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_resource_group_memopt_scores",
            "read",
            "resource_group.list_memopt_scores",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_plan_resource_group_memopt_scores",
            "read",
            "resource_group.plan_memopt_scores",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_description",
            "read",
            "lpar.get_description",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_lpar_description",
            "mutate",
            "lpar.set_description",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_msp",
            "read",
            "lpar.get_msp",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_lpar_msp",
            "mutate",
            "lpar.set_msp",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_proc_compat",
            "read",
            "lpar.get_proc_compat",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_lpar_proc_compat",
            "mutate",
            "lpar.set_proc_compat",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_lpar",
            "mutate",
            "lpar.configure",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_settings",
            "read",
            "lpar.get_settings",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_lpar_reporting",
            "mutate",
            "lpar.configure_reporting",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_reporting_settings",
            "read",
            "lpar.get_reporting_settings",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_vtpm_settings",
            "read",
            "lpar.get_vtpm_settings",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_lpar_vtpm",
            "destructive",
            "lpar.configure_vtpm",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_lpar_security_policy",
            "read",
            "lpar.get_security_policy",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_configure_lpar_security_policy",
            "destructive",
            "lpar.configure_security_policy",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_set_lpar_accelerator_qos",
            "mutate",
            "lpar.set_accelerator_qos",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # lpar/pmem
        _entry(
            "hmc_list_persistent_memory_volumes",
            "read",
            "pmem.list_volumes",
            "managed_system",
            (
                _OPTIONAL_LPAR,
                _SYSTEM,
            ),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_get_persistent_memory_volume",
            "read",
            "pmem.get_volume",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_create_persistent_memory_volume",
            "mutate",
            "pmem.create_volume",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_rename_persistent_memory_volume",
            "mutate",
            "pmem.rename_volume",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_delete_persistent_memory_volume",
            "destructive",
            "pmem.delete_volume",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # systems/resources
        _entry(
            "hmc_get_proc_compat_modes",
            "read",
            "system.get_proc_compat_modes",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_list_memory_pools",
            "read",
            "memory_pool.list",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_remove_memory_pool",
            "destructive",
            "memory_pool.remove",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        # inventory/composite
        _entry(
            "hmc_lpar_summary",
            "read",
            "lpar.summary",
            "lpar",
            _LPAR_AND_OPTIONAL_SYSTEM,
            exhaustive_targets=True,
        ),
        _entry(
            "hmc_system_summary",
            "read",
            "system.summary",
            "managed_system",
            (_SYSTEM,),
            exhaustive_targets=True,
        ),
        # console
        _entry(
            "hmc_capture_lpar_console",
            "mutate",
            "lpar.capture_console",
            "lpar",
            _LPAR_AND_SYSTEM,
            exhaustive_targets=True,
        ),
        # operations
        # "console", as hmc_get_console_info: no target selector, but `profile` stays under the
        # policy's connection scope, because it chooses whose operations are read. Not exhaustive:
        # there is no selector for a targets table to bind on.
        _entry("hmc_operation_status", "read", "operation.status", "console"),
        # Bespoke
        _entry("hmc_run_command", "arbitrary-command", "command.run", "console"),
        _entry(
            "hmc_effective_permissions",
            "read",
            "permissions.describe",
            "none",
            connection_argument=None,
        ),
        _entry(
            "hmc_search_tools", "read", "tools.search", "none", connection_argument=None
        ),
        # `destructive` because it reaches every registered tool of that class, so a
        # client's approval prompt is never milder than the tool it ends up running.
        _entry(
            "hmc_invoke_tool",
            "destructive",
            "tools.invoke",
            "none",
            connection_argument=None,
        ),
        # "console" and not exhaustive, as hmc_operation_status: a list of selectors has no
        # selector shape, so the delegated tools carry the target bound (ADR 0196 Decision 4).
        _entry("hmc_inventory", "read", "inventory.logical", "console"),
        # "console" and not exhaustive, as hmc_inventory: placement names no system, and the
        # VIOS and volume group the plan reads sit below the signature, so the delegated
        # tools carry the target bound (ADR 0198 Decision 3). The selectors are declared so
        # the audit record and denials name them, as hmc_provision_lpar's are.
        _entry(
            "hmc_plan_lpar",
            "read",
            "lpar.plan",
            "console",
            (
                _OPTIONAL_SYSTEM,
                TargetSelector("vios", "vios_uuid", False, container="storage"),
            ),
        ),
        # "console" and not exhaustive, as hmc_plan_lpar: a continuation names no target, so the
        # delegated specialist carries the target bound (ADR 0189 Decision 2). The selectors are
        # declared so the audit record and denials name them.
        _entry(
            "hmc_power_lpar",
            "destructive",
            "lpar.power",
            "console",
            (
                _OPTIONAL_LPAR,
                _OPTIONAL_SYSTEM,
            ),
        ),
        _entry(
            "hmc_decommission_lpar",
            "destructive",
            "lpar.decommission",
            "lpar",
            (
                _OPTIONAL_SYSTEM,
                _OPTIONAL_LPAR,
            ),
            exhaustive_targets=True,
        ),
        # "console" and not exhaustive, as hmc_power_lpar: a continuation names no target, so
        # the delegated specialists carry the target bound (ADR 0189 Decision 2), the VIOS
        # included. No nested storage.vios_uuid selector: a continuation omits storage, and a
        # selector in a None container is unreadable, which denies even under all-targets.
        _entry(
            "hmc_provision_lpar",
            "destructive",
            "provision.lpar",
            "console",
            (_OPTIONAL_SYSTEM,),
        ),
        # "console" and not exhaustive, as hmc_power_lpar: a continuation names no target, so the
        # delegated specialists carry the target bound (ADR 0189 Decision 2).
        _entry(
            "hmc_reconfigure_lpar",
            "destructive",
            "lpar.reconfigure",
            "console",
            (
                _OPTIONAL_LPAR,
                _OPTIONAL_SYSTEM,
            ),
        ),
        # Not exhaustive, as hmc_plan_lpar: the VIOS reads sit below the signature, so the
        # delegated tools carry the target bound (ADR 0200 Decision 6).
        _entry(
            "hmc_inspect_lpar",
            "read",
            "lpar.inspect",
            "lpar",
            _LPAR_AND_SYSTEM,
        ),
        # Not exhaustive, as hmc_inspect_lpar: the VIOS and adapter reads sit below the
        # signature, so the delegated tools carry the target bound (ADR 0329 Decision 1).
        _entry(
            "hmc_prepare_host_handoff",
            "mutate",
            "lpar.prepare_host_handoff",
            "lpar",
            _LPAR_AND_SYSTEM,
        ),
    )
)
