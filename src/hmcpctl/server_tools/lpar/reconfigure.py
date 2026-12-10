"""``hmc_reconfigure_lpar``: change processors, memory, name and virtual disks as one
logical operation.

Each patch field runs only as the specialists it can use (ADR 0189 Decision 2, ADR 0314
Decision 6, ADR 0322 Decision 6). A handler therefore needs the application's ``permits`` and ``authorize``
gates, so it is built by a factory, as ``hmc_power_lpar`` is.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Literal

from fastmcp import FastMCP

from hmcpctl.tool_security import Authorize, TargetSelector, ToolSecurity

from ..._app import run_sync
from ...authorization.access_policy import AccessPolicy
from ...authorization.dispatch_scope import dispatch_authorizer
from ...authorization.target_scope import TargetScopeError
from ...config import build_config
from ...errors import HMCError
from ...operations.logical import engine
from ...operations.logical.engine import OperationRequest
from ...operations.logical.holds import HoldRefused
from ...operations.logical.models import OperationRecord
from ...operations.logical.store import connection_label
from ...operations.lpar.reconfiguration.core import (
    ReconfigurePatch,
    delegated_tools,
    disk_vios_uuids,
    installer_media_admission,
    media_classifiers,
    reconfigure_body,
)
from ...operations.lpar.reconfiguration.media import InstallerMedia
from ...tool_registry import (
    annotations_for,
    authorized,
    validate_security,
)
from ..delegation import authorize_as
from .continuation import continuation_arguments

RECONFIGURE_TOOL_NAME = "hmc_reconfigure_lpar"
UNMOUNT_TOOL_NAME = "hmc_unmount_optical_media"
# "console" and not exhaustive, as hmc_power_lpar: a continuation names no target, so the
# delegated specialists carry the target bound (ADR 0189 Decision 2).
RECONFIGURE_SECURITY = ToolSecurity(
    effect="destructive",
    operation="lpar.reconfigure",
    target_kind="console",
    targets=(
        TargetSelector("lpar", "lpar_name_or_uuid", False),
        TargetSelector("managed_system", "system_name_or_uuid", False),
    ),
)
Continuation = Literal["none", "resume", "abandon"]
_REQUIRED = ("lpar_name_or_uuid", "system_name_or_uuid", "patch")


def _given(**values: Any) -> dict[str, Any]:
    """The arguments the caller supplied; ADR 0094 reads a blank string as absent."""
    return {
        key: value
        for key, value in values.items()
        if value is not None and not (isinstance(value, str) and not value.strip())
    }


def _effective(
    given: dict[str, Any], agent_id: str, request_id: str, continuation: str
) -> tuple[dict[str, Any], str | None]:
    """The arguments to authorize: the call's, over the record's on a continuation."""
    if continuation == "none":
        missing = [name for name in _REQUIRED if name not in given]
        if missing:
            raise ValueError(f"a new operation needs {', '.join(missing)}")
        return {
            "allow_disruption": False,
            "exclusive_writer_window": False,
            **given,
        }, None
    record = engine.recorded_request(agent_id, request_id, RECONFIGURE_TOOL_NAME)
    operation_id, recorded = record if record is not None else (None, None)
    return continuation_arguments(recorded, given, request_id), operation_id


def _authorize_media(
    policy: AccessPolicy,
    security: Mapping[str, ToolSecurity],
    request: OperationRequest,
    continuation: str,
    by_kind: Mapping[str, str],
    profile: str | None,
    *,
    wait_seconds: int,
) -> tuple[InstallerMedia | None, engine.Admission]:
    """Resolve inferred targets inside the specialist's connection-eligible gate."""
    resolved: tuple[InstallerMedia | None, engine.Admission] | None = None

    def targets(_name: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        nonlocal resolved
        engine.validate_request_limits(request, wait_seconds)
        try:
            resolved = run_sync(
                lambda: installer_media_admission(
                    request, continuation, by_kind["managed_system"], by_kind["lpar"]
                )
            )
        except (
            HMCError,
            HoldRefused,
            engine.OperationFailed,
            ValueError,
            LookupError,
            TypeError,
            OSError,
            sqlite3.Error,
        ):
            raise TargetScopeError from None
        binding, _ = resolved
        return {
            **arguments,
            "vios_name_or_uuid": None if binding is None else binding.vios_uuid,
        }

    try:
        authorize_as(
            security,
            dispatch_authorizer(
                policy, resolve_targets=targets, expected_connection=request.connection
            ),
            UNMOUNT_TOOL_NAME,
            by_kind,
            profile,
        )
    except TargetScopeError:
        raise TargetScopeError(
            f"{UNMOUNT_TOOL_NAME} cannot verify this request's installer-media target; "
            "check the original request, connection and provision ledger"
        ) from None
    assert resolved is not None  # The dispatch gate resolved the specialist's targets.
    return resolved


def reconfigure_handler(
    tool_security: Mapping[str, ToolSecurity],
    policy: AccessPolicy,
    authorize: Authorize,
) -> Callable[..., OperationRecord]:
    """The unwrapped ``hmc_reconfigure_lpar`` handler bound to the served gates."""

    def hmc_reconfigure_lpar(
        lpar_name_or_uuid: str | None = None,
        patch: ReconfigurePatch | None = None,
        allow_disruption: bool | None = None,
        exclusive_writer_window: bool | None = None,
        continuation: Continuation = "none",
        wait_seconds: int = 60,
        *,
        request_id: str,
        system_name_or_uuid: str | None = None,
        profile: str | None = None,
    ) -> OperationRecord:
        """Change an LPAR's processors, memory, name, boot, virtual disks or network
        adapters, or detach its installer media.

        After authorization and admission, the call waits up to ``wait_seconds`` for
        the worker. A new detach or executable resume first checks the target on the
        HMC. Poll ``hmc_operation_status`` with ``request_id`` for ongoing work. Every change is
        planned before any write. Each change in ``result.changes`` is ``live`` (applied
        to the running partition by DLPAR and saved in its default profile),
        ``profile`` (the partition is not activated; its profile and current
        configuration both hold it) or ``pending_activation`` (saved in the default
        profile only; it applies when ``result.activation``, the profile, is activated).
        A partition whose last-activated profile is not its default profile is refused
        before any write: a change to one would not persist through activation of the
        other (ADR 0314 Decision 2).
        A change is live only when the partition is running, RMC is active, the value
        is inside the running minimum and maximum, and it is an increase or
        ``allow_disruption`` is true. A value outside the profile's minimum or maximum
        widens that bound and is always ``pending_activation``. Nothing reboots the
        partition or changes its processor mode. ``disks.add`` creates each disk in the
        named volume group (an existing name is refused; nothing is resized), maps it,
        records it as owned for decommission's delete_owned, then overwrites the default
        profile with the current configuration so the disk survives a profile activation;
        the profile's earlier content is kept in an ``hmcprec-`` recovery profile the
        result names. An add is refused while the partition holds pending profile values
        or a ``pending_activation`` change, on an activated partition without RMC, and on
        an HMC older than 10.3.1060, and beside ``boot`` or ``installer_media``. ``disks.detach`` removes only that disk's one mapping
        to this partition, never the disk; on an activated partition it needs
        ``allow_disruption``. Processors, memory or disks need
        ``exclusive_writer_window=true``: your assertion that no other writer changes
        this partition, its profiles or the named VIOS storage until the operation ends. ``name`` needs
        ``hmc_modify_lpar`` and ``hmc_rename_lpar``; ``memory_mib`` needs
        ``hmc_dlpar_mem`` and ``hmc_update_partition_profile``; ``processors`` needs
        ``hmc_dlpar_proc`` and ``hmc_update_partition_profile``; ``disks.add`` needs
        ``hmc_create_virtual_disk``, ``hmc_map_storage_to_lpar`` and
        ``hmc_save_current_partition_profile``, and ``disks.detach`` needs
        ``hmc_detach_storage_mapping``, each for the VIOS it writes: the policy must
        permit each and admit this partition, or nothing is recorded. An interrupted
        DLPAR write always needs attention: inspect the partition, then ``abandon``. The
        rename is written after the resource changes and before disk changes; when
        unsure the HMC accepts a name, rename separately.

        For a partition ``hmc_provision_lpar`` created, ``boot: root_disk`` sets the
        pending boot order to its root disk only (``next_activation``: the next
        activation uses it) and needs ``hmc_set_lpar_boot_order``.
        ``installer_media: detach`` removes the mapping of the installer media provision
        mounted and keeps the medium. It needs ``exclusive_writer_window=true`` and one
        ``hmc_unmount_optical_media`` grant covering the selected connection, original
        system and LPAR selectors, and the provision-ledger VIOS UUID. An all-targets
        grant also permits detach on its eligible connection. Detach is refused unless the
        partition is not activated or RMC is active: power it off, then detach. Media
        already detached or a boot order already set plans no change.

        ``networks.add`` creates a client network adapter on ``port_vlan_id`` (a virtual
        network must exist on it), with ``mac`` when given; ``networks.remove`` deletes
        the one client network adapter carrying ``mac``, and no other. Adds run before
        removals; then the default profile is overwritten with the current configuration,
        as for ``disks.add``, so the change survives a profile activation. Refused while
        the partition holds pending profile values or a ``pending_activation`` change, on
        an HMC older than 10.3.1060, and on an activated partition unless it is running
        with RMC active; a removal there also needs ``allow_disruption``. An add needs
        ``hmc_add_network_adapter``, a removal ``hmc_delete_adapter``, and either
        ``hmc_save_current_partition_profile`` and ``exclusive_writer_window=true``.

        Args:
            request_id: Caller id for this operation, 1-64 of A-Z a-z 0-9 . _ -.
            lpar_name_or_uuid: PartitionName or UUID; required for a new operation.
            system_name_or_uuid: The managed system holding it; required for a new
                operation.
            patch: name, processors, memory_mib, boot (root_disk), installer_media
                (detach), disks and/or networks; omitted fields are unchanged. Required
                for a new operation.
            allow_disruption: Permit live removal of memory or processors (default
                false: a removal on a running partition is pending_activation), and a
                disk detach or network removal on an activated partition.
            exclusive_writer_window: Required true when the patch has processors,
                memory_mib, installer_media, disks or networks.
            continuation: none, resume or abandon; a continuation needs only
                request_id, and any other value given must match the operation's.
            wait_seconds: Seconds to wait for the worker after admission, 0-600.
            profile: HMC connection profile.
        """
        given = _given(
            lpar_name_or_uuid=lpar_name_or_uuid,
            system_name_or_uuid=system_name_or_uuid,
            patch=None if patch is None else patch.model_dump(exclude_none=True),
            allow_disruption=allow_disruption,
            exclusive_writer_window=exclusive_writer_window,
        )
        config = build_config(profile=profile)
        agent_id = config.agent_id or "hmcpctl"
        effective, original_operation_id = _effective(
            given, agent_id, request_id, continuation
        )
        model = ReconfigurePatch.model_validate(effective["patch"])
        if model.needs_window and effective["exclusive_writer_window"] is not True:
            raise PermissionError(
                "processors and memory_mib write the partition's profile, "
                "installer_media and disks write VIOS storage, and networks force-save "
                "the profile: assert exclusive_writer_window=true after coordinating "
                "other writers of this partition, its profiles and its VIOS (ADR 0242, "
                "ADR 0321, ADR 0322, ADR 0325)"
            )
        by_kind = {
            "lpar": effective["lpar_name_or_uuid"],
            "managed_system": effective["system_name_or_uuid"],
        }
        request = OperationRequest(
            RECONFIGURE_TOOL_NAME,
            agent_id,
            connection_label(profile, tool=RECONFIGURE_TOOL_NAME),
            config.host,
            request_id,
            effective if continuation == "none" else given,
            original_operation_id=original_operation_id,
        )
        specialist_gate = (
            authorize
            if model.installer_media is None
            else dispatch_authorizer(policy, expected_connection=request.connection)
        )
        for delegated in delegated_tools(model):
            if not policy.permits_tool(delegated):
                raise PermissionError(
                    f"{delegated} is not permitted by this server's access policy; "
                    f"{RECONFIGURE_TOOL_NAME} needs it for this patch (ADR 0189)"
                )
            if delegated == UNMOUNT_TOOL_NAME:
                continue
            for vios in disk_vios_uuids(model, delegated) or (None,):
                authorize_as(
                    tool_security,
                    specialist_gate,
                    delegated,
                    by_kind if vios is None else {**by_kind, "vios": vios},
                    profile,
                )

        def submit_authorized(candidate: OperationRequest) -> OperationRecord:
            binding = admission = None
            if model.installer_media is not None:
                binding, admission = _authorize_media(
                    policy,
                    tool_security,
                    candidate,
                    continuation,
                    by_kind,
                    profile,
                    wait_seconds=wait_seconds,
                )
            body = reconfigure_body(
                model,
                effective["allow_disruption"],
                effective["system_name_or_uuid"],
                effective["lpar_name_or_uuid"],
                authorized_media=binding,
            )
            return engine.submit(
                candidate,
                body,
                classifiers=media_classifiers(binding),
                admission=admission,
                continuation=continuation,
                wait_seconds=wait_seconds,
            )

        try:
            return submit_authorized(request)
        except engine.ConcurrentAdmission as peer:
            return submit_authorized(
                replace(request, original_operation_id=peer.operation_id)
            )

    return hmc_reconfigure_lpar


def register_reconfigure_tool(
    mcp: FastMCP,
    tool_security: Mapping[str, ToolSecurity],
    *,
    policy: AccessPolicy,
    authorize: Authorize,
) -> None:
    """Register ``hmc_reconfigure_lpar`` on *mcp* when the ceiling admits it."""
    if not policy.permits_tool(RECONFIGURE_TOOL_NAME):
        return
    handler = reconfigure_handler(tool_security, policy, authorize)
    validate_security(RECONFIGURE_SECURITY, handler)
    mcp.tool(
        authorized(RECONFIGURE_TOOL_NAME, RECONFIGURE_SECURITY, handler, authorize),
        annotations=annotations_for(RECONFIGURE_SECURITY.effect),
    )
