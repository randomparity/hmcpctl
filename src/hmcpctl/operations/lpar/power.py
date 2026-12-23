"""``hmc_power_lpar``'s operation body and effect classifiers (ADR 0199).

Each call writes at most one HMC job, journaled as the ``power`` effect, then waits a
bounded time for the job and for the partition to reach the action's state. Messages
name the partition by UUID and never echo a caller's selector (``engine`` module note).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Literal

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.operations.partition_state import PARTITION_STATES

from ...client.client_factory import open_client
from ...client.core import HMCClient
from ...errors import HMCError
from ...jobs import (
    SUCCESSFUL_JOB_STATUSES,
    job_identifier,
    job_outcome,
    power_on_lpar_job,
)
from ...resource_identity import guard_partition, resolve_system_uuid
from ...xmlutil import leaf_text
from ..logical import engine, store
from ..logical.engine import (
    BodyResult,
    Classification,
    OperationContext,
    OperationFailed,
)
from ..logical.models import EffectRecord
from .activation import ACTIVATED_STATES, submit_power_off
from .decommission.core import checked_workflow_target, workflow_partitions
from .ownership import resolve_and_authorize_lpar_mutation

__all__ = ["PowerAction", "PowerMode"]

PowerAction = Literal["start", "stop", "restart"]
PowerMode = Literal["graceful", "immediate"]
ACTIONS: tuple[PowerAction, ...] = ("start", "stop", "restart")
MODES: tuple[PowerMode, ...] = ("graceful", "immediate")
# ADR 0189 Decision 2, per action: the specialist whose authority the action uses.
DELEGATED: Mapping[PowerAction, str] = {
    "start": "hmc_power_on_lpar",
    "stop": "hmc_power_off_lpar",
    "restart": "hmc_power_off_lpar",
}
# Persisted contract (ADR 0195 Consequences): never change while an operation can be open.
EFFECT_KEY = "power"
EFFECT_KINDS: Mapping[PowerAction, str] = {
    "start": "lpar.power_on",
    "stop": "lpar.power_off",
    "restart": "lpar.restart",
}
JOB_TIMEOUT_SECONDS = 300
SETTLE_SECONDS = 120
POLL_SECONDS = 5
_NOT_ACTIVATED = "not activated"
_RMC_WARNING_STATES = frozenset({"active", "busy", "inactive", "none"})


def check_inputs(action: str, mode: str) -> None:
    """Refuse an unknown action or mode, and a mode on ``start`` (ADR 0199 Decision 1)."""
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}")
    if action == "start" and mode == "immediate":
        raise ValueError("mode applies to stop and restart only; omit it for start")


def _norm(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _partition_state_for_warning(state: str) -> str:
    return state if state in PARTITION_STATES else "unknown"


async def _state(hmc: HMCClient, lpar_uuid: str) -> str:
    return _norm(
        await hmc.get_quick_property("LogicalPartition", lpar_uuid, "PartitionState")
    )


def _match(entries: list[dict[str, Any]], selector: str) -> list[dict[str, Any]]:
    wanted = resource_uuid_key(selector) if is_uuid(selector) else None
    return [
        entry
        for entry in entries
        if (
            wanted is not None
            and isinstance(observed := entry.get("UUID"), str)
            and is_uuid(observed)
            and resource_uuid_key(observed) == wanted
        )
        or (entry.get("Resource") or {}).get("PartitionName") == selector
    ]


async def _resolve_and_authorize_power_target(
    hmc: HMCClient, system: str, lpar: str, *, strict: bool
) -> tuple[str, str, dict[str, Any]]:
    """Resolve the target, enforce configured ownership authorization, and return its entry."""
    try:
        system_uuid = await resolve_system_uuid(hmc, system)
        matches = _match(
            await workflow_partitions(hmc, system_uuid, strict=strict), lpar
        )
    except (HMCError, ValueError, LookupError) as exc:
        raise OperationFailed(
            f"the managed system or its partition list could not be read ({type(exc).__name__})"
        ) from exc
    if len(matches) != 1:
        found = "no partition" if not matches else "more than one partition"
        raise OperationFailed(
            f"the partition selector matched {found} on managed system {system_uuid}"
        )
    entry = matches[0]
    try:
        lpar_uuid = resource_uuid_key(entry.get("UUID"))
    except ValueError as exc:
        raise OperationFailed("The selected partition has no valid UUID") from exc
    guard_partition(lpar_uuid)
    if hmc.config.authorize_power_operations:
        try:
            target = (
                await checked_workflow_target(hmc, system_uuid, system, entry)
                if strict
                else entry["UUID"]
            )
            await resolve_and_authorize_lpar_mutation(
                hmc,
                target,
                ownership_override=False,
                system_name_or_uuid=system_uuid,
            )
        except (HMCError, ValueError, LookupError, PermissionError) as exc:
            # The refusal text names the partition and an override this tool does not
            # offer (ADR 0199 Decision 7), so only its type is kept.
            raise OperationFailed(
                f"the ADR 0011 ownership check refused or could not read LPAR "
                f"{lpar_uuid} ({type(exc).__name__}); see hmc_list_lpar_ownership"
            ) from exc
    return resource_uuid_key(system_uuid), lpar_uuid, entry


def _precheck(
    action: PowerAction, mode: PowerMode, lpar_uuid: str, entry: dict[str, Any]
) -> bool:
    """Return True when already in the action's state; raise when it cannot start."""
    resource = entry.get("Resource") or {}
    state = _norm(resource.get("PartitionState"))
    if action == "start":
        if state in ACTIVATED_STATES:
            return True
        if state != _NOT_ACTIVATED:
            reported_state = _partition_state_for_warning(state)
            raise OperationFailed(
                f"LPAR {lpar_uuid} is {reported_state!r}; start needs 'not activated'"
            )
        return False
    if state == _NOT_ACTIVATED:
        if action == "stop":
            return True
        raise OperationFailed(f"LPAR {lpar_uuid} is not activated; use action=start")
    allowed = ACTIVATED_STATES | ({"error"} if mode == "immediate" else set())
    if state not in allowed:
        hint = "" if mode == "immediate" else ", or 'error' with mode=immediate"
        reported_state = _partition_state_for_warning(state)
        raise OperationFailed(
            f"LPAR {lpar_uuid} is {reported_state!r}; {action} needs it activated{hint}"
        )
    rmc = _norm(resource.get("ResourceMonitoringControlState"))
    # IBM i takes osshutdown without RMC; every other type needs it (ADR 0372).
    ibm_i = leaf_text(resource.get("PartitionType")) == "OS400"
    if mode == "graceful" and rmc != "active" and not ibm_i:
        reported_rmc = "unknown" if rmc and rmc not in _RMC_WARNING_STATES else rmc
        raise OperationFailed(
            f"a graceful {action} asks the operating system and needs RMC 'active' "
            f"unless the partition is IBM i (OS400); LPAR {lpar_uuid} reports "
            f"{reported_rmc or 'no RMC state'!r}. Pass mode=immediate to act without the "
            "operating system"
        )
    return False


async def _submit(
    hmc: HMCClient, action: PowerAction, mode: PowerMode, lpar_uuid: str
) -> dict[str, Any]:
    if action == "start":
        job = await hmc.submit_job(
            f"/rest/api/uom/LogicalPartition/{lpar_uuid}/do/PowerOn",
            power_on_lpar_job(),
        )
    else:
        job = await submit_power_off(
            hmc,
            lpar_uuid,
            operation="osshutdown" if mode == "graceful" else "shutdown",
            immediate=mode == "immediate",
            restart=action == "restart",
        )
    job_id = None if job is None else job_identifier(job)
    if job_id is None:
        raise HMCError("the job submission returned no usable JobID")
    return {"job_id": job_id}


def _reached(action: PowerAction, state: str) -> bool:
    return state == _NOT_ACTIVATED if action == "stop" else state in ACTIVATED_STATES


async def _settle(hmc: HMCClient, action: PowerAction, lpar_uuid: str) -> str:
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        state = await _state(hmc, lpar_uuid)
        # 'not activated' right after a PowerOn may be lag, so only 'error' ends a start.
        if _reached(action, state) or (action == "start" and state == "error"):
            return state
        if time.monotonic() >= deadline:
            return state
        await asyncio.sleep(POLL_SECONDS)


async def _read_job(hmc: HMCClient, job_id: str, replay: bool) -> dict[str, Any] | None:
    """Poll the job; on a replay a job the HMC no longer has (404) is None."""
    try:
        return await hmc.wait_for_job_entry(job_id, JOB_TIMEOUT_SECONDS, POLL_SECONDS)
    except HMCError as exc:
        if replay and exc.status_code == 404:
            return None
        raise


async def _finish(
    hmc: HMCClient,
    action: PowerAction,
    lpar_uuid: str,
    result: dict[str, Any],
    *,
    replay: bool,
) -> BodyResult:
    job_id = result["job_id"]
    job = None if job_id is None else await _read_job(hmc, job_id, replay)
    if job is None and action == "restart":
        # A cycled partition and an uncycled one both read activated, so without the
        # job's own success there is no evidence the restart happened (ADR 0199).
        result["observed_state"] = await _state(hmc, lpar_uuid)
        return BodyResult("needs_attention", result)
    if job is not None:
        outcome = job_outcome(job_id, job)
        if outcome.timed_out:
            result["observed_state"] = await _state(hmc, lpar_uuid)
            return BodyResult("needs_attention", result)
        if outcome.status not in SUCCESSFUL_JOB_STATUSES:
            state = await _state(hmc, lpar_uuid)
            known_state = state if state in PARTITION_STATES else "unknown"
            raise OperationFailed(
                f"{EFFECT_KINDS[action]} job {job_id} ended {outcome.status}. "
                f"LPAR {lpar_uuid} is {known_state!r}"
            )
    state = await _settle(hmc, action, lpar_uuid)
    result["observed_state"] = state
    if _reached(action, state):
        return BodyResult("completed", result)
    if action == "start" and state == "error":
        raise OperationFailed(
            f"LPAR {lpar_uuid} is 'error' after PowerOn: activation failed"
        )
    return BodyResult("needs_attention", result)


def _result(
    action: PowerAction,
    mode: PowerMode,
    system_uuid: str,
    lpar_uuid: str,
    state: str | None,
) -> dict[str, Any]:
    return {
        "action": action,
        "mode": mode,
        "system_uuid": system_uuid,
        "lpar_uuid": lpar_uuid,
        "already_in_state": False,
        "observed_state": state,
        "job_id": None,
    }


def power_body(
    action: PowerAction,
    mode: PowerMode,
    system: str,
    lpar: str,
    *,
    client_factory: Callable[[str, str], AbstractAsyncContextManager[HMCClient]]
    | None = None,
) -> engine.Body:
    """The operation body for one ``hmc_power_lpar`` request."""

    async def body(ctx: OperationContext) -> BodyResult:
        recorded = ctx.recorded(EFFECT_KEY)
        async with (client_factory or open_client)(ctx.connection, ctx.host) as hmc:
            replay = recorded is not None and recorded.status == "applied"
            if replay:
                # Replay after the write: re-resolving could turn a transient read
                # error into a terminal "failed" for a partition already powered.
                ctx.set_phase("transitioning")
                if (
                    ctx.partition is None
                    or recorded.kind != EFFECT_KINDS[action]
                    or (lpar_uuid := _guarded_lpar(ctx, recorded)) is None
                ):
                    return BodyResult("needs_attention")
                system_uuid = ctx.partition[0]
                # Inline reconciliation may have just observed a different spelling.
                wire_lpar_uuid = ctx.wire_partition_uuid or lpar_uuid
                identity = recorded.identity or {}
                result = _result(action, mode, system_uuid, lpar_uuid, None)
            else:
                ctx.set_phase("validating")
                (
                    system_uuid,
                    lpar_uuid,
                    entry,
                ) = await _resolve_and_authorize_power_target(
                    hmc, system, lpar, strict=ctx.inline
                )
                wire_lpar_uuid = entry["UUID"]
                ctx.guard(system_uuid, lpar_uuid)
                state = _norm((entry.get("Resource") or {}).get("PartitionState"))
                result = _result(action, mode, system_uuid, lpar_uuid, state)
                if _precheck(action, mode, lpar_uuid, entry):
                    result["already_in_state"] = True
                    return BodyResult("completed", result)
                ctx.set_phase("transitioning")
                identity = await ctx.effect(
                    EFFECT_KEY,
                    EFFECT_KINDS[action],
                    f"lpar:{lpar_uuid}",
                    lambda: _submit(hmc, action, mode, wire_lpar_uuid),
                )
            result["job_id"] = identity.get("job_id")
            if ctx.inline:
                if action == "restart" and not identity.get("job_success"):
                    return BodyResult("needs_attention", result)
                state = await _state(hmc, wire_lpar_uuid)
                result["observed_state"] = state
                return BodyResult(
                    "completed" if _reached(action, state) else "needs_attention",
                    result,
                )
            return await _finish(hmc, action, wire_lpar_uuid, result, replay=replay)

    return body


def _lpar_uuid(effect: EffectRecord) -> str:
    prefix, _, uuid = effect.target.partition(":")
    if prefix != "lpar" or not is_uuid(uuid):
        raise ValueError(f"effect {effect.key} has no partition target")
    return uuid


def caller_power_check(
    hmc: HMCClient, action: PowerAction, system: str, lpar: str
) -> engine.Classifier:
    async def check(ctx: OperationContext, effect: EffectRecord) -> Classification:
        system_uuid, uuid, entry = await _resolve_and_authorize_power_target(
            hmc, system, lpar, strict=True
        )
        if (
            ctx.partition is None
            or store.partition_key(*ctx.partition)
            != store.partition_key(system_uuid, uuid)
            or _guarded_lpar(ctx, effect) is None
        ):
            return Classification("needs_attention")
        if not _reached(action, await _state(hmc, entry["UUID"])):
            return Classification("needs_attention")
        ctx.wire_partition_uuid = entry["UUID"]
        return Classification("applied")

    return check


def _guarded_lpar(ctx: OperationContext, effect: EffectRecord) -> str | None:
    if ctx.partition is None:
        return None
    try:
        uuid = _lpar_uuid(effect)
    except ValueError:
        return None
    return (
        uuid if resource_uuid_key(uuid) == resource_uuid_key(ctx.partition[1]) else None
    )


async def _classify_power_on(
    ctx: OperationContext, effect: EffectRecord
) -> Classification:
    lpar = _guarded_lpar(ctx, effect)
    if lpar is None:
        return Classification("needs_attention")
    async with open_client(ctx.connection, ctx.host) as hmc:
        state = await _state(hmc, lpar)
    if state in ACTIVATED_STATES:
        return Classification("applied", {"job_id": None})
    # 'not activated' cannot tell a queued PowerOn from none, so it is not resubmitted.
    reported_state = _partition_state_for_warning(state)
    return Classification(
        "needs_attention",
        reason=(
            f"the partition is {reported_state!r}; a power-on job may still be queued, so it is "
            "not resubmitted. Resume once it is activated, or abandon"
        ),
    )


async def _classify_power_off(
    ctx: OperationContext, effect: EffectRecord
) -> Classification:
    lpar = _guarded_lpar(ctx, effect)
    if lpar is None:
        return Classification("needs_attention")
    async with open_client(ctx.connection, ctx.host) as hmc:
        state = await _state(hmc, lpar)
    if state == _NOT_ACTIVATED:
        return Classification("applied", {"job_id": None})
    reported_state = _partition_state_for_warning(state)
    return Classification(
        "needs_attention",
        reason=(
            f"the partition is {reported_state!r}; a power-off job may still be queued, so it is "
            "not resubmitted. Resume once it reads 'not activated', or abandon"
        ),
    )


# lpar.restart has none: a finished cycle and no cycle both read as running, so
# an open restart always pauses for attention (ADR 0199 Decision 4).
POWER_CLASSIFIERS: Mapping[str, engine.Classifier] = {
    EFFECT_KINDS["start"]: _classify_power_on,
    EFFECT_KINDS["stop"]: _classify_power_off,
}
