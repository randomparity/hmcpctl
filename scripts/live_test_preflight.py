"""Answer whether a live run would start, and what it would touch.

The runner already validates configuration and credentials before its first
dispatch. What it cannot do is answer the question without being the run. This
script asks the same validators the runner gates on, so there is one definition
of a valid configuration, and adds the facts the runner never establishes
before dispatch: what a selected arm will create, mutate and delete, whether the
managed system is inside the ADR 0053 admitted envelope, and whether round2's
provision VLAN has a virtual network.

Usage:
    uv run --no-sync python scripts/live_test_preflight.py [--group NAME]
    uv run --no-sync python scripts/live_test_preflight.py --skip-hardware

Exit 0 means preflight admitted the selection. A nonzero exit names the
refusal, including fictional template values in a runnable arm’s inputs.

**Configuration is blocking; hardware is advisory.** An unreachable HMC or an
out-of-envelope managed system is reported as a predicted SKIP and does not
change the exit status: the arm already SKIPs correctly on both, and a blocking
check here would be a second copy of an admission rule ADR 0053 moves. A
provision VLAN with no virtual network is reported the same way: subtask 14
refuses it before deleting anything, and the HMC can gain the network between
preflight and the run.

An approved network target is the exception. When one is set and the selection
runs subtask 2, preflight reads the target from the HMC and exits 2 unless the
readings show it. It does not check it with `--skip-hardware`, and says so.

The per-arm verdict is a prediction. An arm decides for itself at run time and
may SKIP where preflight said RUNNABLE.

No `HMC_*` value is ever printed — credentials report as present or absent.
Scenario settings are printed in full: naming the managed system a run will
create and delete partitions on is the point of the verdict.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import io
import logging
import sys
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_test import config as live_config
from live_test import network_target, runner
from live_test.arms import (
    accelerator_qos,
    bare_cec,
    creation_memory,
    creation_memory_layout,
    dedicated_pcie,
    logical_workflow,
    lpar_config,
    lpar_power,
    lpar_reconfigure,
    memory_move,
    memory_statistics,
    network,
    paging_switchover,
    partition_profile_contract,
    partition_profiles,
    processor_move,
    product_netboot,
    profiles,
    provision_boot,
    running_guest,
    storage_lifecycle,
    storage_resize,
    storage_volume_group,
    system_profiles,
    users,
    vios_backup,
    vmedia,
)
from live_test.inventory import ReadOnlyClient
from live_test.redaction import redact_failure_text

from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig, env_var_value
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.provisioning.core import check_vlan_exists
from hmcpctl.operations.virtualization.pcie import (
    require_admitted_environment,
)
from hmcpctl.resource_identity import resolve_system_uuid

if TYPE_CHECKING:
    from fastmcp import Client

#: The credential names the runner needs resolved before it dispatches. Reported
#: as present or absent and never by value: this output is meant to be pasted
#: into an issue when a run will not start.


@dataclass(frozen=True)
class ArmVerdict:
    """One arm's predicted runnability and the hardware it would mutate."""

    group: str
    runnable: bool
    reason: str
    mutates: tuple[str, ...] = ()
    #: The managed system whose envelope decides this arm, when it has one.
    system_name: str | None = None


#: Why either arm built on the dedicated configuration is predicted to SKIP.
_DEDICATED_CONFIG_REQUIRED = (
    "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME and _LPAR_PREFIX must both be "
    "set, and no value may carry an HMC record delimiter"
)


def _dedicated_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Predict the dedicated PCIe arm from the predicate the arm itself uses.

    `dedicated_pcie._dedicated_config` is called rather than restated: it applies the
    delimiter rejection and the no-fallback rule that decide whether the arm
    runs at all, and a second copy here would drift from the one that governs.
    """
    resolved = dedicated_pcie._dedicated_config(config)
    if resolved is None:
        return ArmVerdict(
            "dedicated",
            False,
            _DEDICATED_CONFIG_REQUIRED,
        )
    return ArmVerdict(
        "dedicated",
        True,
        "configured",
        (
            f"managed system {resolved.system_name}",
            f"partitions named {resolved.lpar_prefix}* (created, then deleted)",
            f"profile {resolved.profile_name} io_slots (assigned, then restored)",
            f"dedicated slot {resolved.drc_index or dedicated_pcie.AUTO_SELECTED_SLOT}",
            _io_slots_scenario_line(resolved),
        ),
        resolved.system_name,
    )


def _dedicated_inventory_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Predict the release's read-only ST29 route, which needs only its system."""
    group = dedicated_pcie.CORE_GROUP
    system_name = dedicated_pcie.inventory_system(config)
    if system_name is None:
        return ArmVerdict(
            group, False, "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME must be set"
        )
    return ArmVerdict(
        group,
        True,
        "configured",
        (f"nothing: read-only adapter inventory of managed system {system_name}",),
        system_name,
    )


def _io_slots_scenario_line(resolved: dedicated_pcie._DedicatedConfig) -> str:
    """Predict `dedicated_pcie._io_slots_scenario`'s (#985) effect on the dedicated arm.

    Mirrors the scenario's own gate (`fixture.config.drc_index is not None`):
    a pinned slot leaves no room for the two further slots the scenario needs,
    so it SKIPs; otherwise it takes two more unowned, profile-unlisted slots
    beyond the fixture's own.
    """
    if resolved.drc_index is not None:
        return (
            "io_slots scenario: SKIP (LIVE_TEST_DEDICATED_PCIE_DRC_INDEX pins one slot; "
            "the scenario needs two more)"
        )
    return f"io_slots scenario: two further spare slots {dedicated_pcie.AUTO_SELECTED_SLOT}"


def _bare_cec_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Predict the bare-cec arm from the predicates the arm itself admits on.

    It shares the dedicated arm's configuration, and adds its own two refusals:
    power operations must be ownership-guarded, and the platform-dump opt-in
    must be a value the arm recognises. Both are the arm's functions, called
    here after `_check_credentials` has loaded `.env`, as the runner has by then.
    """
    resolved = dedicated_pcie._dedicated_config(config)
    accept_dump = bare_cec._dump_opt_in(config)
    refusals = [
        reason
        for failed, reason in (
            (resolved is None, _DEDICATED_CONFIG_REQUIRED),
            (
                not bare_cec._power_operations_authorized(),
                "HMC_AUTHORIZE_POWER_OPERATIONS must be true",
            ),
            (
                accept_dump is None,
                "LIVE_TEST_ACCEPT_PLATFORM_DUMP must be true, false or unset",
            ),
        )
        if failed
    ]
    if refusals or resolved is None or accept_dump is None:
        return ArmVerdict("bare-cec", False, "; ".join(refusals))
    return ArmVerdict(
        "bare-cec",
        True,
        "configured",
        (
            f"managed system {resolved.system_name}",
            (
                f"partitions named {resolved.lpar_prefix}* (created, activated to "
                "SMS, powered off and restarted, then deleted)"
            ),
            f"profile {resolved.profile_name} io_slots (assigned, then restored)",
            f"dedicated slot {resolved.drc_index or dedicated_pcie.AUTO_SELECTED_SLOT}",
            "platform dump: "
            + ("taken (dumprestart opted in)" if accept_dump else "not taken"),
        ),
        resolved.system_name,
    )


def _vios_backup_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name what the vios-backup arm (#1349) changes and removes again."""
    if HMCConfig().ssh_timeout < vios_backup.MIN_SSH_TIMEOUT:
        return ArmVerdict(
            "vios-backup",
            False,
            f"HMC_SSH_TIMEOUT must be at least {vios_backup.MIN_SSH_TIMEOUT}: the "
            "restore restarts the VIOS inside one rstviosbk call",
        )
    return ArmVerdict(
        "vios-backup",
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"the VIOS serving {config.lp3_name}: I/O configuration backed up to "
                f"{vios_backup.BACKUP_PREFIX}<8 hex>"
            ),
            f"that VIOS: {config.lp3_name}'s disk VTD removed (the backing device kept)",
            (
                "that VIOS: viosioconfig restore with -r (the HMC may restart the "
                "VIOS); requires active RMC and an HMC console adapter first"
            ),
            (
                "that backup: removed with rmviosbk only when a final read equals "
                "the baseline; otherwise kept for the operator"
            ),
        ),
        config.system_name,
    )


def _same_system_dedicated_config(
    config: live_config.LiveTestConfig,
) -> dedicated_pcie._DedicatedConfig | None:
    arm = dedicated_pcie._dedicated_config(config)
    return arm if arm is not None and arm.system_name == config.system_name else None


def _lpar_config_verdict(
    config: live_config.LiveTestConfig, *, guest: bool = False
) -> ArmVerdict:
    """Describe the selected ST39 scratch and guest effects."""
    if guest:
        return ArmVerdict(
            "lpar-config",
            True,
            "running guest release route",
            (
                f"managed system {config.system_name}",
                (
                    f"one inactive {lpar_config.NAME_PREFIX}<8 hex> scratch partition created, "
                    "memory, processors and pending boot order changed, then deleted"
                ),
                (
                    "separate running guest after cleanup, four resource writes at most, "
                    "no power actions"
                ),
            ),
            config.system_name,
        )
    arm = _same_system_dedicated_config(config)
    dedicated = (
        f"scratch profile {arm.profile_name}: dedicated slot "
        f"{arm.drc_index or dedicated_pcie.AUTO_SELECTED_SLOT}; "
        "requires unowned/no-profile baseline; assign through hmc_modify_lpar and restore "
        "before SMS, then compare all profiles and slot ownership"
        if arm is not None
        else "dedicated assignment unavailable: requires dedicated settings for this same system"
    )
    return ArmVerdict(
        "lpar-config",
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            dedicated,
            (
                f"one partition {lpar_config.NAME_PREFIX}<8 hex> (created; memory, "
                "processors, name and pending boot order changed; activated to SMS "
                "and powered off; then deleted)"
            ),
            (
                "no other partition: the system's partition names and free "
                "processing units and memory are compared with the pre-run read"
            ),
        ),
        config.system_name,
    )


def _accelerator_qos_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        target, request = accelerator_qos.configured(config)
    except ValueError as error:
        return ArmVerdict(
            "lpar-accelerator-qos", False, str(error), (), config.system_name
        )
    return ArmVerdict(
        "lpar-accelerator-qos",
        True,
        "configuration validated; mutation eligibility is decided at runtime",
        (
            f"existing owned target {target}; exact request {request.model_dump_json()}",
            "one intended QoS set, then separate original-baseline restoration with identical wait/detail/force",
            "root binds clean deployed HEAD, destination, protected inventory, both effect intents and bounded window; mandatory read-only recovery",
        ),
        config.system_name,
    )


def _paging_switchover_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        paging_switchover.configured_paging_fixture(config)
    except ValueError as error:
        return ArmVerdict(
            paging_switchover.GROUP, False, str(error), (), config.system_name
        )
    return ArmVerdict(
        paging_switchover.GROUP,
        True,
        "configuration validated; independent runtime eligibility remains required",
        (
            "existing positively owned Running shared target and both dedicated paging providers; no provisioning",
            "one forward attempt with expected current provider and coordinated writer window",
            "private clean deployed commit/tree checkpoint; mandatory read-only recovery; separate restoration authorization",
        ),
        config.system_name,
    )


def _memory_statistics_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        memory_statistics.configured(config)
    except ValueError as error:
        return ArmVerdict(
            memory_statistics.GROUP, False, str(error), (), config.system_name
        )
    return ArmVerdict(
        memory_statistics.GROUP,
        True,
        "configuration validated; live eligibility remains required",
        (
            "existing positively owned Running shared-memory fixture with system AMS; no creation or activation",
            "one irreversible statistics-history reset; bounded independent observations, reset verification unavailable",
            "clean candidate and private checkpoint before effects; mandatory read-only recovery cannot restore counter history",
        ),
        config.system_name,
    )


def _memory_move_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        memory_move.configured(config)
    except ValueError as error:
        return ArmVerdict("lpar-memory-move", False, str(error), (), config.system_name)
    return ArmVerdict(
        "lpar-memory-move",
        True,
        "configuration validated",
        (
            "two existing owned running AIX/Linux RMC dedicated-memory fixtures; no creation or deletion",
            "exclusive no-DPO window; one-region forward then separately verified reverse; stop writes on uncertainty",
            "independent dual baselines and mandatory read-only recovery; no force/activation or automatic rollback",
        ),
        config.system_name,
    )


def _processor_move_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        processor_move.configured(config)
    except ValueError as error:
        return ArmVerdict(
            "lpar-processor-move", False, str(error), (), config.system_name
        )
    return ArmVerdict(
        "lpar-processor-move",
        True,
        "configuration validated",
        (
            "two existing owned running AIX/Linux RMC shared-CPU dedicated-memory fixtures; no creation or deletion",
            "exclusive no-DPO window; 0.10-unit forward then separately verified reverse; stop writes on uncertainty",
            "independent dual baselines and mandatory read-only recovery; no force/activation or automatic rollback",
        ),
        config.system_name,
    )


def _creation_memory_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        creation_memory.configured(config)
    except (TypeError, ValueError) as error:
        return ArmVerdict("creation-memory", False, str(error))
    return ArmVerdict(
        "creation-memory",
        True,
        "separate exclusive root case/window and measured request/deadline/session budgets required",
        (
            f"one fixed inactive case: {config.creation_memory_case}; 2048 MiB desired/0.5 shared units",
            "max1 create/1 LPAR stamp (zero VIOS stamps)/1 exact fresh UUID delete; no apply or activation",
            "current conditional fresh-delete grant and served destructive policy required; private fresh journal",
            "independent saved XML equality and baseline checks; mismatch/unavailable/controller incomplete preserves residue",
            "no retry/adoption/compensation; mandatory read-only recovery; no runtime proof",
        ),
        config.system_name,
    )


def _creation_memory_layout_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        creation_memory_layout.configured(config)
    except (TypeError, ValueError) as error:
        return ArmVerdict("creation-memory-layout", False, str(error))
    return ArmVerdict(
        "creation-memory-layout",
        True,
        "separate exclusive root window, request/deadline/session budget and current policy required",
        (
            "two sequential fresh inactive fixtures: AIX/Linux count0/0/0 + Decimal 0 reservation, then ratio-only VIOS",
            f"both request HPT {config.creation_memory_layout_hpt_ratio} / PPT {config.creation_memory_layout_ppt_ratio}; actual advertisements gate creation",
            "each 2 GiB desired/0.5 shared units; max2 creates/1 LPAR stamp/2 deletes; no apply, activation, roles or hardware selection",
            "separate fresh-VIOS UUID-only conditional deletion grant; no adoption or retry; private checkpoint before every mutation",
            "literal independent configured readback, baseline equality and mandatory read-only recovery; no activation/KVM runtime proof",
        ),
        config.system_name,
    )


def _lpar_reconfigure_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    return ArmVerdict(
        lpar_reconfigure.GROUP,
        True,
        "configuration validated",
        (
            (
                f"one AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex> (renamed "
                "<name>-r): hmc_reconfigure_lpar inactive, rename, three profile "
                "activations to SMS, immediate power off, matching-token deletion; "
                "one lprcf<8 hex> 1 GiB disk added, mapped, detached and deleted in "
                f"{config.vdisk_volume_group_name}; one client network adapter on "
                f"VLAN {config.provision_vlan_id} added and removed by MAC"
            ),
            (
                "no live DLPAR; a VIOS volume, mapping and server adapter are created "
                "(the adapter is reported for manual removal); existing scratch prefix "
                "must be absent; "
                "independent recovery/resource comparison required"
            ),
        ),
        config.system_name,
    )


def _power_refusals(
    config: live_config.LiveTestConfig, *, writes_profile: bool = True
) -> str:
    """Why an arm that powers its own partition would SKIP, or an empty string."""
    refusals = []
    if writes_profile and not config.partition_profile_writer_window:
        refusals.append(lpar_power.PROVISION_WINDOW_SKIP)
    if not bare_cec._power_operations_authorized():
        refusals.append("HMC_AUTHORIZE_POWER_OPERATIONS must be true")
    return "; ".join(refusals)


def _lpar_power_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """Predict one ST41 route; only the provisioned cycle writes a profile."""
    refusals = _power_refusals(config, writes_profile=group == lpar_power.GROUP)
    if refusals:
        return ArmVerdict(group, False, refusals)
    return _static_verdict(group, config)


def _iso_media_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """Predict a group that needs the ISO by the check its first subtask makes."""
    if refusal := vmedia.core_refusal(config):
        return ArmVerdict(group, False, refusal)
    return _static_verdict(group, config)


def _logical_workflow_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name the partition and volume the logical-workflow arm (#1854) creates."""
    if refusals := _power_refusals(config):
        return ArmVerdict(logical_workflow.GROUP, False, refusals)
    return ArmVerdict(
        logical_workflow.GROUP,
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"one partition {lpar_power.NAME_PREFIX}<8 hex>-p, provisioned inactive "
                f"on VLAN {config.provision_vlan_id}, reconfigured to "
                f"{logical_workflow.PATCH['memory_mib']} MiB and "
                f"{logical_workflow.PATCH['processors']} virtual processors, started "
                "once and stopped immediately, then decommissioned"
            ),
            (
                "one local host-handoff hold on that partition in this host's hmcpctl "
                "state, placed and released by the run; no HMC write"
            ),
            (
                f"one {lpar_power.VOLUME_MIB} MiB volume {lpar_power.VOLUME_PREFIX}"
                f"<8 hex> in volume group {config.vdisk_volume_group_name}, created by "
                "provision and deleted by decommission"
            ),
            (
                "no other partition, volume or mapping: the lpar-power arm's pre-run "
                "read is compared after teardown"
            ),
        ),
        config.system_name,
    )


def _native_boot_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name what one native boot-started arm (#1850) creates, boots and reads."""
    distro, release = provision_boot.NATIVE_GROUPS[group]
    try:
        media = provision_boot.native_media(config, group)
    except OSError as exc:
        media = (
            f"LIVE_TEST_NATIVE_{distro.upper()}_ISO_PATH must name a readable ISO "
            f"({type(exc).__name__})"
        )
    if isinstance(media, str):
        return ArmVerdict(group, False, media, (), config.system_name)
    return ArmVerdict(
        group,
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"one partition {lpar_power.NAME_PREFIX}<8 hex>-p with "
                f"{provision_boot.NATIVE_MEMORY_MIB} MiB, booted once from the "
                f"{distro} {release} launcher {media.iso} with the configured MAC and "
                "the producer's network, then powered off and deleted"
            ),
            (
                f"refcodes and partition state read every 15 s for at most "
                f"{int(provision_boot.NATIVE_WINDOW_S)} s from the first provision call"
            ),
            (
                f"one {lpar_power.VOLUME_MIB} MiB volume {lpar_power.VOLUME_PREFIX}"
                f"<8 hex> in volume group {config.vdisk_volume_group_name}, and one "
                "medium hmcpctl_<12 hex>.iso in the VIOS's media repository, both "
                "deleted"
            ),
            (
                "no other partition, volume or mapping: the lpar-power arm's pre-run "
                "read is compared after teardown"
            ),
        ),
        config.system_name,
    )


def _vg_lifecycle_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    from live_test.st42_reservation import NO_RELEASE, release_absent, release_pair

    if release_absent(config):
        return ArmVerdict("vg-lifecycle", False, NO_RELEASE, ())
    try:
        release, second = release_pair(config)
    except (TypeError, ValueError):
        return ArmVerdict(
            "vg-lifecycle",
            False,
            "complete released system, VIOS, disk, PVID and run group required; "
            "a second disk needs both its name and a distinct PVID",
            (),
        )
    if second is None:
        disks = f"released disk {release.disk}"
        membership = "two-disk positive membership is skipped"
    else:
        disks = f"released disks {release.disk} and {second.disk}"
        membership = (
            f"extend {release.group} with {second.disk}, then reduce {second.disk}; "
            "both disks are reserved"
        )
    return ArmVerdict(
        "vg-lifecycle",
        True,
        "operator must hold an exclusive storage window through independent recovery",
        (
            f"managed system {release.system}, VIOS {release.vios}, {disks}",
            f"create {release.group} on {release.disk}; verify last-disk reduce, already-member extend and unconsented delete refusals; submit one consented delete",
            membership,
            "reserve fresh private result and sibling observations before entry; run live_test_recovery.py --results on the original result",
            "verify disk and group restoration independently",
        ),
        release.system,
    )


def _vg_if_match_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name the scratch group the vg-if-match arm (#1850) creates, probes and removes."""
    pv, group = config.scratch_pv_name, config.scratch_vg_name
    if not storage_volume_group.configured_scratch(pv, group):
        return ArmVerdict(
            "vg-if-match",
            False,
            "LIVE_TEST_SCRATCH_PV_NAME (hdiskN) and LIVE_TEST_SCRATCH_VG_NAME "
            "(hpvg<8 hex>) are required",
            (),
            config.system_name,
        )
    return ArmVerdict(
        "vg-if-match",
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"scratch volume group {group} on physical volume {pv}, created only "
                "when that PV is free and in no group, and removed by reducevg"
            ),
            (
                f"one VolumeGroup POST of {group}'s own body under an If-Match no ETag "
                "ever had; status and error message/codes recorded"
            ),
            "no other volume group, physical volume or partition",
        ),
        config.system_name,
    )


def _vdisk_resize_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name what the vdisk-resize arm (#1979) grows, and which growth is permanent."""
    volume = f"{storage_lifecycle.DISK_PREFIX}<8 hex>"
    target = config.repository_resize_gib
    return ArmVerdict(
        storage_resize.GROUP,
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"in volume group {config.vdisk_volume_group_name}, one unmapped 1 GiB "
                f"logical volume {volume} created, grown to 2 GiB and deleted"
            ),
            (
                f"the media repository in {config.vdisk_volume_group_name} grown "
                f"PERMANENTLY to {target} GiB, only when that is one GiB above its "
                "observed size; a repository cannot shrink"
                if target
                else "the media repository is not touched "
                "(LIVE_TEST_REPOSITORY_RESIZE_GIB unset)"
            ),
        ),
        config.system_name,
    )


def _scratch_group_scope(config: live_config.LiveTestConfig) -> str:
    if not storage_volume_group.configured_scratch(
        config.scratch_pv_name, config.scratch_vg_name
    ):
        return "ST42 SKIPs: both valid LIVE_TEST_SCRATCH_PV_NAME and LIVE_TEST_SCRATCH_VG_NAME required"
    return (
        f"ST42 creates scratch group {config.scratch_vg_name} on explicit physical "
        f"volume {config.scratch_pv_name}, only after free/no-VG identity guards; "
        "cleanup uses empty-single-PV reducevg and exact snapshot restoration"
    )


def _storage_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """Name what a storage arm (#1348, #2603) changes, each removed by the arm itself."""
    volume = f"{storage_lifecycle.DISK_PREFIX}<8 hex>"
    mapped = (
        f"mapped to {config.lp3_name} only while Not Activated through a new virtual "
        "target device the HMC names (vtscsi<n>, with a new vSCSI adapter pair)"
    )
    direct = f"{mapped}, a delete while mapped expected refused, detached and deleted"
    cycles = {
        storage_lifecycle.CORE_GROUP: f"created once: {direct}",
        storage_lifecycle.ATTACH_GROUP: (
            f"created once by attach-disk: {mapped}, detached and deleted"
        ),
        storage_lifecycle.GROUP: (
            f"created twice: once {direct}; then created and mapped the same way by "
            "attach-disk, detached and deleted"
        ),
    }
    return ArmVerdict(
        group,
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"in volume group {config.vdisk_volume_group_name}, one 1 GiB logical "
                f"volume {volume} at a time, {cycles[group]}"
            ),
            f"{group}: ST0, ST3 and ST40 only, applied client required"
            if group in storage_lifecycle.ROUTES
            else _scratch_group_scope(config),
        ),
        config.system_name,
    )


def _profile_artifacts_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    suffix_length = config.profile_artifact_suffix_hex_length
    name_shape = f"{profiles.ARTIFACT_PREFIX}<{suffix_length} hex digits>"
    name_length = len(profiles.ARTIFACT_PREFIX) + suffix_length
    return ArmVerdict(
        "profile-artifacts",
        True,
        "requires HMC 10.3.1061.0+ and a complete clean inventory before creation",
        (
            f"managed system {config.system_name}: one unpredictable {name_shape} ({name_length} characters) backup created without overwrite, listed and deleted; no restore or partition mutation",
        ),
        config.system_name,
    )


def _partition_profiles_verdict(
    config: live_config.LiveTestConfig, *, core=False
) -> ArmVerdict:
    group = partition_profiles.CORE_GROUP if core else partition_profiles.GROUP
    try:
        partition_profiles.configured(config, core=core)
    except (ValueError, TypeError) as exc:
        return ArmVerdict(group, False, str(exc), (), config.system_name)
    if core:
        return ArmVerdict(
            group,
            True,
            "owned inactive disposable LPAR and exclusive writers required; configuration only",
            (partition_profiles.boundary(config),),
            config.system_name,
        )
    return ArmVerdict(
        "partition-profiles",
        True,
        "explicit inactive disposable target and coordinated writers required; configuration only",
        (
            "one scratch saved profile and one retained recovery copy; eight native writes: create, typed memory patch, copy and force-save, default selection/restoration, two guarded deletes; no activation or automatic rollback",
        ),
        config.system_name,
    )


def _system_profiles_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        system_profiles.configured(config)
    except (ValueError, TypeError) as exc:
        return ArmVerdict("system-profiles", False, str(exc), (), config.system_name)
    return ArmVerdict(
        "system-profiles",
        True,
        "explicit normal-owned pairs and caller coordination required; source permissions do not apply",
        (
            "four unpredictable system-profile names; seven metadata effects; optional explicitly granted validation/activation; no automatic power cleanup or rollback",
        ),
        config.system_name,
    )


def _profile_contract_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        partition_profile_contract.configured(config)
    except (OSError, ValueError, TypeError, KeyError) as error:
        return ArmVerdict(
            partition_profile_contract.GROUP,
            False,
            type(error).__name__,
            (),
            config.system_name,
        )
    return ArmVerdict(
        partition_profile_contract.GROUP,
        True,
        "exact private authorized packet required",
        (
            "one inactive AIX/Linux fixture512–1024MiB/1 capped vCPU0.05units; max3profiles; seven once-only effect attempts",
            "no activation,force-save,VIOS or other-HMC writes; bounded192transports/10min; independent recovery required",
        ),
        config.system_name,
    )


#: Subtask 22 of the three media integration groups cleans up after a file that the run restored.
_RESTORED_MEDIA = (
    "a medium of an earlier run, and its mapping to {config.lp3_name}, when the results file "
    "that the run restores names it: unmounted and deleted"
)
_STATIC_VERDICTS = {
    runner.ROUND2_CORE: ArmVerdict(
        runner.ROUND2_CORE,
        True,
        "configuration validated",
        (
            "managed system {config.system_name} and read-only VIOS baseline",
            "scratch partition {config.scratch_name} creation, power on and off, and deletion",
            "partition {config.lp3_name} description change and restoration",
        ),
        "{config.system_name}",
    ),
    "profiles": ArmVerdict(
        "profiles",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            "partition {config.lp3_name}: description (restored)",
            (
                "partition {config.lp3_name}: sync_curr_profile (restored; only when ST0 reads it"
                " as 0, 1 or 2 and the partition as Not Activated)"
            ),
            (
                "partition {config.lp3_name}: default-profile processor compatibility mode "
                "(restored; skipped when ST0 reads sync_curr_profile as 1)"
            ),
            "the first VIOS by name: msp (toggled, then restored)",
            (
                "every profile on the system: backed up to hmcpctl-live-st10, then type-3 "
                "merge-restored"
            ),
            "not-activated partitions the restore unconfigures: profile re-applied",
        ),
        "{config.system_name}",
    ),
    "pcm": ArmVerdict(
        "pcm",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "PCM collection preferences (system-wide): each of the five flags toggled, then "
                "all five restored to the pre-run read"
            ),
        ),
        "{config.system_name}",
    ),
    "partition-processor-pool": ArmVerdict(
        "partition-processor-pool",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            "one owned inactive shared scratch LPAR, move from the default pool to a configured pool and back; delete only this run's scratch partition",
            "require capacity on both legs; read current configuration, pool membership and saved profile; no pool configuration or activation",
        ),
        "{config.system_name}",
    ),
    "processor-sharing-weight": ArmVerdict(
        "processor-sharing-weight",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "two sequential inactive AIX/Linux fixtures hmcpctl-live-lpar-<8 hex>; at most "
                "one retained allocation, conditional on confirmed cleanup"
            ),
            (
                "each: memory 1024/2048/4096 MiB min/desired/max; shared: 0.1/0.5/1.0 processing "
                "units and 1/1/2 vCPUs; dedicated: 1 CPU min/desired/max"
            ),
            (
                "12 resource calls: 8 positive and 4 refusal cases; two creates and at most two "
                "guarded deletions; HMC admission may refuse; no profile apply, no activation"
            ),
            (
                "configured/current context unavailable means SKIP; no RMC or guest/runtime "
                "guarantee; partition names and free CPU/memory must return to baseline; "
                "read-only recovery follows"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-settings": ArmVerdict(
        "lpar-settings",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "one inactive partition {lpar_config.NAME_PREFIX}<8 hex>: required-stamp create; "
                "nine fixed settings updates; delete and independent absence/resource comparison"
            ),
            (
                "no activation, guest clock, profile mutation or time_ref=True probe; existing "
                "scratch prefix must be absent"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-reporting": ArmVerdict(
        "lpar-reporting",
        True,
        "configuration validated",
        (
            (
                "one inactive IBM i partition {lpar_config.NAME_PREFIX}<8 hex>: required-stamp "
                "create; explicit console_slot=hmc; eight fixed reporting updates; delete and "
                "independent absence/resource comparison"
            ),
            (
                "no activation, guest clock, profile mutation or time_ref=True probe; IBM i "
                "eligibility must be established by the operator; existing scratch prefix must be"
                " absent"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-physical-io": ArmVerdict(
        "lpar-physical-io",
        True,
        "configuration validated",
        (
            (
                "one inactive OS400 partition {lpar_config.NAME_PREFIX}<8 hex>: explicit "
                "console_slot=hmc; verify native profile; delete matching-token fixture"
            ),
            (
                "no activation, profile apply, physical/SR-IOV assignment, foreign partition or "
                "retry; independent recovery and resource comparison required"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-vscsi-client": ArmVerdict(
        "lpar-vscsi-client",
        True,
        "configuration validated; at least one VIOS on the selected system required",
        (
            (
                "one inactive OS400 partition {lpar_config.NAME_PREFIX}<8 hex>: explicit "
                "console_slot=hmc, max_virtual_slots=10 and one vSCSI client record naming "
                "the first listed VIOS; verify the saved-profile record; apply the profile; "
                "delete matching-token fixture"
            ),
            (
                "no VIOS server adapter, mapping or disk, no activation, foreign partition or "
                "retry; pairing stays unproven; independent recovery and resource comparison "
                "required"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-linux-roles": ArmVerdict(
        "lpar-linux-roles",
        True,
        "configuration validated; native is_controller=1 required for management selection; KVM evidence selects the full variant",
        (
            (
                "one owned inactive AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: "
                "explicit dedicated never-share, 2 GiB desired memory/one CPU; management-only "
                "creation omits KVM and POWER10; full KVM creation adds same-record POWER10"
            ),
            (
                "both variants: native controller=1, explicit apply false and no profile; "
                "management-only: two management updates false-to-true-to-false; full KVM: KVM "
                "true-to-false then management false-to-true-to-false (three updates)"
            ),
            (
                "independent known roles/compatibility/resource reads, inactive-only "
                "matching-token deletion, baseline comparison and mandatory recovery; "
                "management-only has no catalog promotion; no activation, guest, key or "
                "controller-takeover effects"
            ),
        ),
        "{config.system_name}",
    ),
    "shared-processor-pool-update": ArmVerdict(
        "shared-processor-pool-update",
        True,
        "configuration validated",
        (
            "one unconfigured nondefault pool: temporary name, maximum 1, reserved 0.05",
            "restore exact pool slot and perform independent recovery",
        ),
        "{config.system_name}",
    ),
    "lpar-processor-quantities": ArmVerdict(
        "lpar-processor-quantities",
        True,
        "configuration validated",
        (
            (
                "one inactive shared AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: "
                "required-stamp create without apply; once-only setup apply requires all-zero CPU"
                " AND memory"
            ),
            (
                "remove0.10 entitlement, zero delta, over-maximum refusal; positive add/set "
                "unrun; independent REST/native CPU and memory readback; matching-token deletion "
                "and recovery"
            ),
            (
                "vCPU1/2/4 and entitlement0.10/0.50/1.00 require admitted system floor/capacity; "
                "no activation, force, pool policy or foreign resource mutation"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-memory-quantities": ArmVerdict(
        "lpar-memory-quantities",
        True,
        "configuration validated",
        (
            (
                "one inactive AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: "
                "required-stamp create without apply; optional once-only default-profile apply "
                "after identity/ownership confirmation"
            ),
            (
                "one native removal hypothesis at or above minimum, zero-delta no-op and "
                "over-maximum refusal; matching-token deletion and independent resource "
                "comparison"
            ),
            (
                "no activation, force, full removal, AMS or foreign resources; current bounds "
                "must be independently positive before quantity calls"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-affinity-group": ArmVerdict(
        "lpar-affinity-group",
        True,
        "configuration validated; native authority required at dispatch",
        (
            (
                "two serial owned inactive AIX/Linux creations {lpar_config.NAME_PREFIX}<8 hex>, "
                "affinity none then 1; at most one fixture at a time"
            ),
            (
                "2 GiB desired memory/0.5 shared units; no profile apply or activation; "
                "independent labelled native partition/profile observations"
            ),
            (
                "matching-token inactive-only deletion and baseline equality before the second "
                "create; separate read-only recovery after every attempt"
            ),
        ),
    ),
    "lpar-hardware-memory": ArmVerdict(
        "lpar-hardware-memory",
        True,
        "configuration validated; selected-system tuple and positive capabilities required at dispatch",
        (
            (
                "one inactive owned AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: "
                "true/true hardware memory access create without profile apply"
            ),
            (
                "2 GiB desired memory/0.5 shared units; independent contained access read and "
                "matching-token inactive-only deletion"
            ),
            (
                "no activation or runtime proof; baseline comparison and separate read-only "
                "recovery required even after apparent success"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-security-policy": ArmVerdict(
        "lpar-security-policy",
        True,
        "configuration validated; positive selected-system secure boot capability required at dispatch",
        (
            (
                "one inactive owned AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: "
                "secure_boot=0 create, one secure_boot=1 update, matching-token deletion"
            ),
            (
                "2 GiB desired memory/0.5 shared units; no "
                "activation/profile/key/keystore/dynamic/bypass effects; independent baseline and"
                " recovery required"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-vtpm": ArmVerdict(
        "lpar-vtpm",
        True,
        "configuration validated",
        (
            (
                "one inactive AIX/Linux partition {lpar_config.NAME_PREFIX}<8 hex>: explicit "
                "disabled vTPM create; one advertised enable; matching-token deletion"
            ),
            (
                "no activation, profile apply, VIOS creation or key management; existing scratch "
                "prefix must be absent; independent recovery/resource comparison required"
            ),
        ),
        "{config.system_name}",
    ),
    lpar_power.CORE_GROUP: ArmVerdict(
        lpar_power.CORE_GROUP,
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "one partition {lpar_power.NAME_PREFIX}<8 hex> (created directly; activated to "
                "SMS and Open Firmware, powered off and restarted, including through "
                "hmc_power_lpar; then deleted), after two creates of <name>-x that must be refused"
            ),
            (
                "no disk, VIOS object, dedicated slot or saved profile, and no other partition: "
                "partition names and states, free processing units and memory, and slot owners "
                "are compared with the pre-run read"
            ),
        ),
        "{config.system_name}",
    ),
    "lpar-power": ArmVerdict(
        "lpar-power",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "one partition {lpar_power.NAME_PREFIX}<8 hex>-p (provisioned on VLAN "
                "{config.provision_vlan_id} with a saved profile, activated, then decommissioned)"
            ),
            (
                "one {lpar_power.VOLUME_MIB} MiB volume {lpar_power.VOLUME_PREFIX}<8 hex> in "
                "volume group {config.vdisk_volume_group_name} on the VIOS holding it, mapped to "
                "the provisioned partition, detached and deleted"
            ),
            (
                "a dedicated PCIe slot only when the dedicated arm is configured for this system "
                "and the slot is unowned and listed by no profile"
            ),
            (
                "no other partition, volume or mapping: partition names and states, free "
                "processing units and memory, slot owners, VIOS mappings and server adapters are "
                "compared with the pre-run read"
            ),
        ),
        "{config.system_name}",
    ),
    "provision-boot": ArmVerdict(
        "provision-boot",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "one partition {lpar_power.NAME_PREFIX}<8 hex>-p, provisioned with prepared media"
                " made from {config.iso_path} (served at {config.iso_url}) and boot immediate: "
                "activated once from its saved profile with the installer media first, then "
                "powered off and deleted"
            ),
            (
                "one {lpar_power.VOLUME_MIB} MiB volume {lpar_power.VOLUME_PREFIX}<8 hex> in "
                "volume group {config.vdisk_volume_group_name}, and one medium hmcpctl_<12 "
                "hex>.iso in the VIOS's media repository, both deleted"
            ),
            (
                "no other partition, volume or mapping: the lpar-power arm's pre-run read is "
                "compared after teardown"
            ),
        ),
        "{config.system_name}",
    ),
    "network": ArmVerdict(
        "network",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "one virtual network on the first unused VLAN in "
                "{config.vlan_range_start}-{config.vlan_range_end} (created, a duplicate "
                "attempted, then deleted); no existing network is changed"
            ),
            (
                "partition {config.lp3_name}, only while Not Activated: a client network, a vSCSI"
                " and a vFC client adapter (each added, then removed; each vFC add uses a WWPN "
                "pair from the system's pool); each vSCSI and vFC add is first tried on the slot "
                "the partition's own vSCSI client uses, and an unknown adapter UUID is deleted "
                "(both expected refused; anything accepted is reversed or reported)"
            ),
            (
                "the one VIOS serving {config.lp3_name}: one FC port's label (set, removed, "
                "restored; a set on absent port fcs9999 expected refused) and a vFC group label "
                "(created, a duplicate refused, renamed, removed)"
            ),
        ),
        "{config.system_name}",
    ),
    "users": ArmVerdict(
        "users",
        True,
        "configuration validated",
        (
            (
                "the HMC: one user {users.SCRATCH_PREFIX}<8 hex> with the "
                "{users.VIEWER_TASK_ROLE} task role, web and SSH remote access disabled (created,"
                " modified, then deleted by UUID)"
            ),
            "existing users, roles and LDAP/Kerberos settings: read only",
        ),
    ),
    vmedia.REPOSITORY_GROUP: ArmVerdict(
        vmedia.REPOSITORY_GROUP,
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "a media repository in volume group {config.vdisk_volume_group_name}, only when "
                "the VIOS has none: created, deleted, created small, deleted, created again and "
                "deleted. The run exits 1 when the VIOS has one, and leaves that one alone"
            ),
            _RESTORED_MEDIA,
            (
                "no other medium or mapping, and no power state; a boot order only when an "
                "earlier run saved one in this group's own results file"
            ),
        ),
        "{config.system_name}",
    ),
    vmedia.BOOT_GROUP: ArmVerdict(
        vmedia.BOOT_GROUP,
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "in the VIOS's one media repository, which is never created, resized or "
                "deleted: the ISO at {config.iso_path}, uploaded under a per-run name and deleted"
            ),
            (
                "{config.lp3_name}: powered off when it runs, the ISO mounted (the HMC adds a "
                "vSCSI adapter pair), its pending boot order written and restored, powered on "
                "and left powered off"
            ),
            _RESTORED_MEDIA,
            "no other medium or mapping is unmounted or deleted",
        ),
        "{config.system_name}",
    ),
    vmedia.CORE_GROUP: ArmVerdict(
        vmedia.CORE_GROUP,
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "in the VIOS's existing media repository, which is never created, resized or "
                "deleted: the ISO at {config.iso_path}, uploaded under a per-run name and deleted"
            ),
            (
                "one blank 1 GiB medium {vmedia.BLANK_PREFIX}<8 hex>: created, mounted to "
                "{config.lp3_name} only while Not Activated (the HMC adds a vSCSI adapter "
                "pair), a delete while mounted expected refused, unmounted, deleted"
            ),
            "no power or boot-order change; no other medium or mapping is unmounted or deleted",
        ),
        "{config.system_name}",
    ),
    "vmedia-media-change": ArmVerdict(
        "vmedia-media-change",
        True,
        "configuration validated",
        (
            "managed system {config.system_name}",
            (
                "the VIOS's media repository: created, and deleted again, only when the VIOS has "
                "none (ST16/ST22)"
            ),
            (
                "two blank 1 GiB media {vmedia.BLANK_PREFIX}<8 hex>; one mounted to "
                "{config.lp3_name} while Not Activated (the HMC adds a vSCSI adapter pair), "
                "unmounted and both deleted at the end"
            ),
            (
                "two raw ViosSCSIMapping POSTs: a create naming the mounted VTD (expected "
                "refused; it may leave a server adapter that needs a manual chhwres -o r) and a "
                "Storage replacement on that mapping"
            ),
            "viosvrcmd help, lsvopt, unloadopt and loadopt on that VTD, with -release",
            (
                "{config.lp3_name} powered on and immediately off once, then on again for an "
                "unmount while it runs (Q5) and off"
            ),
            _RESTORED_MEDIA,
            "every HMC call recorded to a git-ignored hmc-captures/ file",
        ),
        "{config.system_name}",
    ),
}


def _static_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """Render a descriptive arm without adding an admission predicate."""
    template = _STATIC_VERDICTS[group]
    return ArmVerdict(
        group,
        template.runnable,
        template.reason,
        tuple(
            description.format(
                config=config,
                lpar_config=lpar_config,
                lpar_power=lpar_power,
                users=users,
                vmedia=vmedia,
            )
            for description in template.mutates
        ),
        config.system_name if template.system_name is not None else None,
    )


def _network_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """The descriptive network arm, naming the approved VLAN and switch when set."""
    verdict = _static_verdict(network.GROUP, config)
    target = network_target.configured(config.network_target_json)
    if target is None:
        return verdict
    system, _searched, *others = verdict.mutates
    approved = (
        f"one virtual network on approved VLAN {target.vlan_id} of virtual switch "
        f"{target.switch_id} (created, a duplicate attempted, then deleted); no "
        "existing network is changed"
    )
    return replace(verdict, mutates=(system, approved, *others))


def _network_core_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    """The Ethernet-only arm, which runs only on its approved target."""
    try:
        target = network.core_target(
            config.network_target_json, config.system_name, config.lp3_name
        )
    except ValueError as error:
        return ArmVerdict(network.CORE_GROUP, False, str(error))
    return ArmVerdict(
        network.CORE_GROUP,
        True,
        "configuration validated",
        (
            f"managed system {config.system_name}",
            (
                f"one virtual network on approved VLAN {target.vlan_id} of virtual switch "
                f"{target.switch_id} (created, then deleted); no existing network is changed"
            ),
            (
                f"partition {config.lp3_name}, only while Not Activated: one client network "
                "adapter on that VLAN (added, then removed)"
            ),
            "no storage adapter, label, duplicate network or unknown adapter is tried",
        ),
        config.system_name,
    )


def _netboot_verdict(config: live_config.LiveTestConfig) -> ArmVerdict:
    try:
        product_netboot.fixture(config.netboot_fixture)
    except (OSError, ValueError) as error:
        return ArmVerdict(
            product_netboot.GROUP,
            False,
            f"Invalid private netboot fixture: {type(error).__name__}",
        )
    return ArmVerdict(
        product_netboot.GROUP,
        True,
        "Private fixture and deployed commit verified",
        (
            "Start one inactive partition from its prepared boot server with the recorded disk attached.",
        ),
        config.system_name,
    )


_ARM_VERDICTS = {
    product_netboot.GROUP: _netboot_verdict,
    **{group: functools.partial(_static_verdict, group) for group in _STATIC_VERDICTS},
    network.GROUP: _network_verdict,
    network.CORE_GROUP: _network_core_verdict,
    "dedicated": _dedicated_verdict,
    dedicated_pcie.CORE_GROUP: _dedicated_inventory_verdict,
    "bare-cec": _bare_cec_verdict,
    **{
        group: functools.partial(_lpar_power_verdict, group)
        for group in (lpar_power.GROUP, lpar_power.CORE_GROUP)
    },
    **{
        group: functools.partial(_iso_media_verdict, group)
        for group in (vmedia.CORE_GROUP, vmedia.BOOT_GROUP)
    },
    "profile-artifacts": _profile_artifacts_verdict,
    "system-profiles": _system_profiles_verdict,
    "partition-profiles": _partition_profiles_verdict,
    partition_profiles.CORE_GROUP: functools.partial(
        _partition_profiles_verdict, core=True
    ),
    "partition-profile-contract": _profile_contract_verdict,
    "vios-backup": _vios_backup_verdict,
    "lpar-config": _lpar_config_verdict,
    "lpar-memory-move": _memory_move_verdict,
    "lpar-paging-switchover": _paging_switchover_verdict,
    "lpar-memory-statistics": _memory_statistics_verdict,
    "lpar-accelerator-qos": _accelerator_qos_verdict,
    "lpar-processor-move": _processor_move_verdict,
    "lpar-reconfigure": _lpar_reconfigure_verdict,
    "creation-memory": _creation_memory_verdict,
    "creation-memory-layout": _creation_memory_layout_verdict,
    logical_workflow.GROUP: _logical_workflow_verdict,
    "vg-if-match": _vg_if_match_verdict,
    "vg-lifecycle": _vg_lifecycle_verdict,
    storage_resize.GROUP: _vdisk_resize_verdict,
    **{
        group: functools.partial(_native_boot_verdict, group)
        for group in provision_boot.NATIVE_GROUPS
    },
    **{
        group: functools.partial(_storage_verdict, group)
        for group in (storage_lifecycle.GROUP, *storage_lifecycle.ROUTES)
    },
}


def _generic_verdict(group: str, config: live_config.LiveTestConfig) -> ArmVerdict:
    """The arms whose settings `LiveTestConfig` supplies with defaults.

    These have no arm-specific admission predicate to import: `from_env_file`
    has already validated every key they read, so reaching here means they are
    configured. What they mutate is not enumerated, because the runner resolves
    it against the HMC at dispatch rather than from configuration.
    """
    return ArmVerdict(
        group,
        True,
        "configuration validated",
        (f"managed system {config.system_name}",),
        config.system_name,
    )


def arm_verdicts(
    config: live_config.LiveTestConfig, group: str | None
) -> tuple[ArmVerdict, ...]:
    """Predict each selected arm. `None` and `"all"` select every arm."""
    selected = tuple(runner.SUBTASK_GROUPS) if group in (None, "all") else (group,)
    return tuple(
        _ARM_VERDICTS[name](config)
        if name in _ARM_VERDICTS
        else _generic_verdict(name, config)
        for name in selected
        if name != "all"
    )


# The common target is the managed system. These groups additionally consume
# operator identifiers through their arms or their selected baseline subtasks.
_DEDICATED_FIELDS = ("dedicated_pcie_system_name", "dedicated_pcie_lpar_prefix")
_MOVE_FIELDS = ("lp3_name", "scratch_name", "protected_lpar_names")
_STORAGE_FIELDS = ("lp3_name", "protected_lpar_names", "vdisk_volume_group_name")
_NATIVE_BOOT_FIELDS = ("lp3_name", "vdisk_volume_group_name", "iso_advertised_host")
_ARM_TEMPLATE_FIELDS = {
    runner.ROUND2_CORE: ("lp3_name", "scratch_name"),
    "round2": (
        "lp3_name",
        "scratch_name",
        "dry_run_lpar_name",
        "dry_run_storage_name",
        "vdisk_volume_group_name",
    ),
    "profiles": ("lp3_name",),
    **dict.fromkeys((network.GROUP, network.CORE_GROUP), ("lp3_name",)),
    "sriov": ("lp3_name", "sriov_profile_name"),
    **dict.fromkeys(
        (storage_lifecycle.GROUP, *storage_lifecycle.ROUTES), _STORAGE_FIELDS
    ),
    **dict.fromkeys(
        (vmedia.CORE_GROUP, vmedia.BOOT_GROUP),
        (*_STORAGE_FIELDS, "iso_path", "iso_media_name", "iso_advertised_host"),
    ),
    **dict.fromkeys(
        (vmedia.REPOSITORY_GROUP, "vmedia-media-change"),
        (*_STORAGE_FIELDS, "iso_media_name"),
    ),
    "vg-lifecycle": ("lp3_name",),
    "vg-if-match": ("lp3_name",),  # ST0 captures this partition's baseline.
    storage_resize.GROUP: ("lp3_name", "vdisk_volume_group_name"),
    "vios-backup": ("lp3_name",),
    "partition-profiles": ("protected_lpar_names",),
    partition_profiles.CORE_GROUP: ("protected_lpar_names",),
    "lpar-memory-move": _MOVE_FIELDS,
    "lpar-processor-move": _MOVE_FIELDS,
    "lpar-memory-statistics": ("lp3_name", "protected_lpar_names"),
    "lpar-accelerator-qos": ("lp3_name", "protected_lpar_names"),
    "lpar-paging-switchover": ("lp3_name", "protected_lpar_names"),
    "lpar-reconfigure": ("vdisk_volume_group_name",),
    "lpar-power": ("vdisk_volume_group_name",),
    logical_workflow.GROUP: ("vdisk_volume_group_name",),
    "provision-boot": ("vdisk_volume_group_name", "iso_path", "iso_advertised_host"),
    **dict.fromkeys(provision_boot.NATIVE_GROUPS, _NATIVE_BOOT_FIELDS),
}


def _selected_template_fields(
    config: live_config.LiveTestConfig, group: str, *, detach_probe: bool
) -> tuple[str, ...]:
    if group in {"dedicated", "bare-cec"}:
        return _DEDICATED_FIELDS
    if group == dedicated_pcie.CORE_GROUP:
        return ("dedicated_pcie_system_name",)
    fields = ("system_name", *_ARM_TEMPLATE_FIELDS.get(group, ()))
    # Both arms take a slot from the dedicated settings; the detach probe does not.
    takes_slot = group == "lpar-config" or (group == "lpar-power" and not detach_probe)
    if takes_slot and _same_system_dedicated_config(config):
        return (*fields, *_DEDICATED_FIELDS)
    return fields


def _template_refusals(
    config: live_config.LiveTestConfig,
    verdicts: tuple[ArmVerdict, ...],
    *,
    detach_probe: bool,
) -> list[str]:
    matches = config.fictional_template_keys()
    refusals = []
    for verdict in verdicts:
        if not verdict.runnable or verdict.group == "users":
            continue
        fields = _selected_template_fields(
            config, verdict.group, detach_probe=detach_probe
        )
        keys = sorted(matches[field] for field in fields if field in matches)
        if keys:
            refusals.append(f"{verdict.group}: {', '.join(keys)}")
    return refusals


async def _probe_environment(system_name: str) -> str:
    """Report the ADR 0053 envelope for one managed system, as a display string.

    Delegates to `require_admitted_environment`, the predicate the operations
    layer enforces, so preflight cannot admit a system the operation refuses.
    Any failure below that — DNS, TLS, auth, an absent system — is reported as
    unknown rather than raised: hardware findings are advisory here.
    """
    try:
        await require_admitted_environment(HMCConfig(), system_name)
    except Exception as exc:  # noqa: BLE001 - every hardware failure is advisory
        return f"not admitted or unreachable ({type(exc).__name__})"
    return "admitted (ADR 0053 envelope)"


async def _probe_provision_vlan(system_name: str, vlan_id: int) -> str:
    """Report whether ST13/ST14's configured VLAN has a virtual network (#970).

    Asks `check_vlan_exists`, the predicate `hmc_provision_lpar` refuses on, so
    preflight cannot pass a VLAN the provision rejects. Advisory, like the envelope:
    any failure other than the predicate's own refusal is reported as unknown.
    """
    try:
        async with HMCClient(HMCConfig()) as hmc:
            system_uuid = await resolve_system_uuid(hmc, system_name)
            try:
                await check_vlan_exists(hmc, system_uuid, vlan_id)
            except ValueError:
                return (
                    f"no virtual network on VLAN {vlan_id} — ST13 and ST14 will fail; "
                    "set LIVE_TEST_PROVISION_VLAN_ID to a VLAN with a virtual network"
                )
    except Exception as exc:  # noqa: BLE001 - every hardware failure is advisory
        return f"unknown ({type(exc).__name__})"
    return f"{vlan_id} has a virtual network"


async def _target_refusal(
    config: live_config.LiveTestConfig, target: network_target.Target
) -> str:
    """How fresh reads differ from the approved target; empty when they show it.

    The first failed read ends the check: a timeout can take minutes and no later
    read can change the refusal. A failure's text can hold the HMC's address, so
    only the tool is named, and logging is off because the in-process server logs
    each failure with its traceback.
    """

    def keep(tool: str, result: tuple[str, Any]) -> Any:
        status, data = result
        if status != "PASS":
            raise network_target.Refused(f"{tool} could not be read")
        return data

    try:
        listing = network.partition_listing(config.system_name, config.lp3_name)
    except HMCError as error:
        return redact_failure_text(str(error))
    state = runner.RunState(config=config)
    logging.disable(logging.CRITICAL)
    try:
        async with runner.served_client() as client:
            reads = cast("Client", ReadOnlyClient(client, listing))
            seen = await network.read_target(reads, state, keep)
        network_target.check(target, seen)
    except network_target.Refused as error:
        return redact_failure_text(str(error))
    except Exception as error:  # noqa: BLE001 - whatever stops the reads is a refusal
        return f"the HMC could not be read ({type(error).__name__})"
    finally:
        logging.disable(logging.NOTSET)
    return ""


def _network_target_admitted(
    config: live_config.LiveTestConfig, group: str | None, *, skip_hardware: bool
) -> bool:
    """Check a set target for a selection that runs ST2; print what was found."""
    target = network_target.configured(config.network_target_json)
    tasks = runner._selected_tasks(None, group)
    if target is None or network.INVENTORY_SUBTASK not in tasks:
        return True
    if skip_hardware:
        print(
            "\nnetwork target NOT checked: --skip-hardware contacts no HMC. Run "
            "preflight without it before the live run"
        )
        return True
    refusal = asyncio.run(_target_refusal(config, target))
    if refusal:
        print(f"\npreflight refused: not the approved network target: {refusal}")
        return False
    print("\nnetwork target OK: fresh reads show the approved target")
    return True


def _check_configuration(
    group: str | None,
) -> tuple[live_config.LiveTestConfig | None, str]:
    """Run the runner's own `.env` validator and report its verdict."""
    try:
        config = live_config.LiveTestConfig.from_env_file()
        runner.evidence.read_environment()
        runner.validate_iso_bind_selection(config, None, group)
        runner.validate_network_selection(config, group)
        if group == "vg-lifecycle":
            from live_test.st42_reservation import release_absent, release_pair

            if not release_absent(config):
                release_pair(config)
        return config, ""
    except live_config.LiveInputError:
        raise
    except ValueError as exc:
        return None, str(exc)


def _check_credentials(*, vg_lifecycle=False) -> tuple[bool, dict[str, bool]]:
    """Resolve credentials the way the runner does, reporting presence only.

    `_bootstrap_config` prints its own diagnostics and, on the TOML path,
    announces the profile it loaded. That output is captured and discarded
    rather than relayed: the caller gets a per-key present/absent map, which
    says what to fix without disclosing what resolved.
    """
    presence: dict[str, bool] = {}
    with contextlib.redirect_stdout(io.StringIO()):
        resolved = runner._bootstrap_config(presence=presence)
    if vg_lifecycle and resolved is not None:
        _establish_st42_sources(resolved)
    return bool(resolved), presence


class _ST42SourceRefusal(Exception):
    """An ST42 connection source refused; the message is safe to print."""


def _establish_st42_sources(config: HMCConfig) -> None:
    """Establish each shared ST42 connection source in order; name a refusal.

    A `ValueError` from either selector carries a fixed message. An `OSError`'s
    arguments may carry paths or other operator text, so only its kind and
    `strerror` are relayed.
    """
    from live_test import st42_connection

    for label, establish in st42_connection.SOURCES:
        try:
            establish(config)
        except OSError as error:
            reason = (
                f"{type(error).__name__} while reading its configured files "
                f"({error.strerror or 'no system error text'}). Check that the "
                "configured key, trust and SSH configuration files exist and are readable."
            )
        except ValueError as error:
            reason = str(error)
        else:
            continue
        raise _ST42SourceRefusal(
            f"ST42 preflight could not establish the {label} source: {reason}"
        ) from None


def _print_arms(
    verdicts: tuple[ArmVerdict, ...],
    envelopes: dict[str, str],
    provision_vlan: str | None,
) -> None:
    print("\npredicted arms — the run decides; a RUNNABLE arm may still SKIP")
    for verdict in verdicts:
        state = "RUNNABLE" if verdict.runnable else "SKIP"
        print(f"  {verdict.group:<10} {state:<8} {verdict.reason}")
        for target in verdict.mutates:
            print(f"    will mutate: {target}")
        envelope = envelopes.get(verdict.system_name or "")
        if envelope is not None:
            print(f"    envelope:    {envelope}")
        if verdict.group == "round2" and provision_vlan is not None:
            print(f"    provision VLAN: {provision_vlan}")


_PACKET_PREFLIGHTS = {
    "system-profile-source": (
        "system_profile_source",
        "system-profile-source requires packet, digest and live read-only checks",
        False,
    ),
    "system-profile-activation-source": (
        "system_profile_activation_source",
        "activation source preflight requires packet, digest, private output and live read-only checks",
        True,
    ),
    "lpar-serial-adapter": (
        "lpar_serial_adapter",
        "ST63 requires packet, digest, fresh private output and read-only hardware checks",
        True,
    ),
    "lpar-boot-start": (
        "lpar_boot_start",
        "ST68 requires exact packet, digest, private output and read-only admission",
        True,
    ),
    "client-ethernet-update": (
        "ethernet_update",
        "ST69 requires exact packet, digest and private output",
        True,
    ),
    "vios-ame-source": (
        "vios_ame_source",
        "VIOS AME source preflight requires packet, digest, private output and live read-only checks",
        True,
    ),
    "vios-boot-source": (
        "vios_boot_source",
        "VIOS boot source preflight requires packet, digest, private output and live read-only checks",
        True,
    ),
    "vnic-creation-policy": (
        "vnic_creation_policy",
        "vNIC policy preflight requires packet, digest, private output and read-only hardware checks",
        True,
    ),
}

_NATIVE_PREFLIGHTS = {
    partition_profile_contract.GROUP: (
        (Exception,),
        "profile contract preflight refused: explicit packet/config/credentials required",
        "configuration only; native profile-contract admission NOT established",
        "profile contract native preflight refused: ",
        "profile contract native read-only preflight admitted; no effects",
    ),
    "system-profiles": (
        (HMCError, OSError, ValueError, TypeError, KeyError, TimeoutError),
        "system-profiles preflight refused: configuration, credentials or explicit scope missing",
        "system-profiles configuration only: native admission NOT established",
        "system-profiles native preflight refused: ",
        "system-profiles read-only admission passed; no effects or live authority granted",
    ),
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--group",
        action="append",
        choices=(*runner.SUBTASK_GROUPS, *_PACKET_PREFLIGHTS),
        help="predict one arm instead of every arm",
    )
    parser.add_argument(
        "--skip-hardware",
        action="store_true",
        help="predict from configuration alone, contacting no HMC",
    )
    parser.add_argument(
        "--detach-probe",
        action="store_true",
        help="predict only the bounded ST41 mapping/RMC investigation",
    )
    parser.add_argument("--dlpar-sha256")
    parser.add_argument("--packet", type=Path)
    parser.add_argument("--packet-sha256")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    if args.group and len(args.group) != 1:
        parser.error("exactly one preflight group may be selected")
    args.group = args.group[0] if args.group else None
    if args.dlpar_sha256 is not None and (
        args.group != "lpar-config" or args.skip_hardware or not args.dlpar_sha256
    ):
        parser.error("--dlpar-sha256 requires hardware preflight of lpar-config alone")
    if args.output:
        output_groups = [
            group for group, (_, _, required) in _PACKET_PREFLIGHTS.items() if required
        ]
        if args.group not in output_groups:
            parser.error(
                "--output requires one of these --group values: "
                + ", ".join(output_groups)
            )
    if args.group in _PACKET_PREFLIGHTS:
        module_name, refusal, requires_output = _PACKET_PREFLIGHTS[args.group]
        module = import_module(f"live_test.arms.{module_name}")
        if (
            not args.packet
            or not args.packet_sha256
            or (requires_output and not args.output)
            or args.skip_hardware
            or args.detach_probe
        ):
            parser.error(refusal)
        command = [
            "preflight",
            "--packet",
            str(args.packet),
            "--packet-sha256",
            args.packet_sha256,
        ]
        if requires_output:
            command.extend(("--output", str(args.output)))
        return module.main(command)
    if args.packet or args.packet_sha256:
        parser.error(
            "source packet arguments require one of these --group values: "
            + ", ".join(_PACKET_PREFLIGHTS)
        )
    if args.detach_probe and args.group != "lpar-power":
        parser.error("--detach-probe requires --group lpar-power")

    with live_config.startup_inputs():
        try:
            config, config_error = _check_configuration(args.group)
        except live_config.LiveInputError as error:
            print(error)
            return 1
        if args.group == "vg-lifecycle" and config is not None:
            from live_test import st42_reservation

            try:
                credentials_ok, present = _check_credentials(
                    vg_lifecycle=not st42_reservation.release_absent(config)
                )
            except _ST42SourceRefusal as refusal:
                print(refusal)
                return 1
        else:
            credentials_ok, present = _check_credentials()
        if config and args.group in runner.profile_evidence.GROUPS:
            try:
                runner.validate_profile_settings(
                    args.group, runner.evidence.read_environment()
                )
            except ValueError as error:
                print(error)
                return 1
    verdicts = (
        arm_verdicts(config, args.group)
        if config is not None and credentials_ok
        else ()
    )
    if args.detach_probe and config is not None and credentials_ok:
        verdicts = (
            ArmVerdict(
                "lpar-power",
                True,
                "bounded detach probe selected",
                (
                    f"managed system {config.system_name}",
                    "one ST41-prefix scratch partition, ownership-stamped; attach while Not Activated, activate only owned scratch Open Firmware, then detach; deleted only after safe reads",
                    f"one 1024 MiB ST41-prefix run volume in {config.vdisk_volume_group_name}; one remaining fresh attach/detach cycle, two previous attach attempts consumed, three total ceiling",
                    "other mappings/adapters compared exactly; ambiguity retains the partition/volume for manual recovery; existing test partition unchanged",
                ),
                config.system_name,
            ),
        )

    if (
        config is not None
        and credentials_ok
        and (
            refusals := _template_refusals(
                config, verdicts, detach_probe=args.detach_probe
            )
        )
    ):
        print("preflight refused: replace fictional template values in .env")
        for refusal in refusals:
            print(f"  {refusal}")
        return 1

    if args.dlpar_sha256 is not None:
        if config is None or not credentials_ok:
            print("ST39 requires valid configuration and credentials")
            return 1
        _print_arms((_lpar_config_verdict(config, guest=True),), {}, None)
        try:
            asyncio.run(running_guest.preflight(config, HMCConfig(), args.dlpar_sha256))
        except running_guest.ERRORS as error:
            print(f"ST39 guest preflight refused ({type(error).__name__})")
            return 2
        print("ST39 candidate-bound guest baseline recorded")
        return 0
    if args.group in _NATIVE_PREFLIGHTS:
        errors, refusal, configuration_only, failure_prefix, success = (
            _NATIVE_PREFLIGHTS[args.group]
        )
        if config is None or not credentials_ok or not verdicts[0].runnable:
            print(refusal)
            return 1
        if args.skip_hardware:
            print(configuration_only)
            return 0
        profile_contract = args.group == partition_profile_contract.GROUP
        if profile_contract:
            from live_test.arms.profile_contract_run import preflight

        try:
            if not profile_contract:
                preflight = system_profiles.preflight
            asyncio.run(preflight(HMCConfig(), config))
        except errors as error:
            print(f"{failure_prefix}{type(error).__name__}")
            return 2
        print(success)
        return 0

    envelopes: dict[str, str] = {}
    provision_vlan: str | None = None
    if config is not None and credentials_ok and not args.skip_hardware:
        systems = {v.system_name for v in verdicts if v.system_name and v.runnable}
        for system in sorted(systems):
            envelopes[system] = asyncio.run(_probe_environment(system))
        if any(v.group == "round2" for v in verdicts):
            provision_vlan = asyncio.run(
                _probe_provision_vlan(config.system_name, config.provision_vlan_id)
            )

    print("live-test preflight")
    print("=" * 60)
    if config is None:
        print(f"configuration  FAIL  {config_error}")
    else:
        print("configuration  OK    .env validated by LiveTestConfig.from_env_file")
    detail = " ".join(f"{k}={'set' if v else 'MISSING'}" for k, v in present.items())
    print(
        f"credentials    {'OK  ' if credentials_ok else 'FAIL'}  {detail or 'connection settings unresolved'}"
    )
    # Standalone runs retain #875's optional schema. Core release evidence
    # requires an explicit version before the operator authorizes writes.
    core_profile = args.group == partition_profiles.CORE_GROUP
    requirement = "required" if core_profile else "optional"
    presence = "set" if env_var_value("HMC_SCHEMA_VERSION") else "not set"
    print(
        f"schema version INFO  HMC_SCHEMA_VERSION={presence} — {requirement}; recorded "
        "so a run's evidence names its request environment (docs/compatibility.md)"
    )
    if verdicts:
        _print_arms(verdicts, envelopes, provision_vlan)
        if core_profile and not verdicts[0].runnable:
            print("Core ST46 refused — correct the selected profile configuration")
            return 1

    if config is None or not credentials_ok:
        print("\nthe runner would not start — fix the FAIL rows above")
        return 1
    if not _network_target_admitted(
        config, args.group, skip_hardware=args.skip_hardware
    ):
        return 2
    print("\nthe runner would start")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
