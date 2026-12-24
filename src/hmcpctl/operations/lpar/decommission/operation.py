"""``hmc_decommission_lpar``'s operation body, effect classifiers and result (ADR 0320).

Each HMC write of a decommission is a journaled effect keyed by the resource it removes,
so a repeat never writes twice and an interrupted write is classified by a live read
before anything else is written. Messages name partitions by UUID and never echo a
caller's selector (``engine`` module note).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Any, Literal

from pydantic import TypeAdapter

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client.client_factory import open_client
from hmcpctl.client.client_storage import storage_mapping_id
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.jobs import PollSchedule
from hmcpctl.operations.logical import engine
from hmcpctl.operations.logical.engine import (
    BodyResult,
    Classification,
    OperationContext,
)
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.logical.store import OperationRefused
from hmcpctl.operations.lpar.decommission.core import (
    _ADAPTER_ORDER,
    DELETE_LPAR_KEY,
    EFFECT_KINDS,
    POWER_OFF_KEY,
    DecommissionAdapterRecord,
    DecommissionBlastRadius,
    DecommissionResult,
    DecommissionStorage,
    _decommission_partition,
    _Direct,
    _inventory_adapters,
    _records,
    _vscsi_detach_inventory,
    adapter_key,
    adapter_target,
    checked_storage_detail,
    decommission_lpar,
    partition_target,
    workflow_partitions,
)
from hmcpctl.operations.lpar.decommission.storage import (
    INCOMPLETE,
    clean_storage,
    deleted_from_effects,
    owned_items,
    pending_from_effects,
    plan_storage,
    same_item,
    storage_classifiers,
)
from hmcpctl.operations.lpar.workflow_contract import WorkflowStep

TOOL_NAME = "hmc_decommission_lpar"
ClientFactory = Callable[[str, str], AbstractAsyncContextManager[HMCClient]]
# A new operation's recorded arguments start from these (the tool's former defaults).
DEFAULT_ARGUMENTS: Mapping[str, Any] = {
    "ownership_override": False,
    "immediate": False,
    "timeout_seconds": 300,
    "poll_interval": 5,
    "storage_cleanup": "retain",
}
StorageCleanup = Literal["retain", "delete_owned"]
STORAGE_CLEANUP = ("retain", "delete_owned")
_REQUIRED = ("system_name_or_uuid", "lpar_name_or_uuid")
# The four ADR 0027 steps, in order, and the effects each one reports (ADR 0320 D7).
_STEPS = ("power_off", "detach_storage_mappings", "detach_adapters", "delete_lpar")
_RESULT = TypeAdapter(DecommissionResult)
_NO_INVENTORY = (
    "the partition's inventory is unavailable; the operation's effects record what was "
    "removed"
)


def given_arguments(**values: Any) -> dict[str, Any]:
    """The arguments the caller supplied; ADR 0094 reads a blank string as absent."""
    return {
        key: value
        for key, value in values.items()
        if value is not None and not (isinstance(value, str) and not value.strip())
    }


def new_arguments(given: Mapping[str, Any]) -> dict[str, Any]:
    """A new request's arguments: the caller's, over the tool's defaults."""
    missing = [name for name in _REQUIRED if name not in given]
    if missing:
        raise ValueError(f"a new operation needs {', '.join(missing)}")
    return {**DEFAULT_ARGUMENTS, **given}


def effective_arguments(
    given: Mapping[str, Any], agent_id: str, request_id: str, continuation: str
) -> tuple[dict[str, Any], bool]:
    """The arguments to run, and whether an operation is already recorded for them."""
    recorded = engine.recorded_arguments(agent_id, request_id, TOOL_NAME)
    if continuation != "none":
        if recorded is None:
            raise OperationRefused(
                "not_found",
                f"no operation has request_id {request_id}; omit continuation to start one",
            )
        if any(key in given and given[key] != recorded.get(key) for key in _REQUIRED):
            raise OperationRefused(
                "request_conflict",
                "continuation selectors must match the recorded operation",
            )
        return {**recorded, **given}, True
    return new_arguments(given), recorded is not None


def deletes_owned(arguments: Mapping[str, Any]) -> bool:
    """Whether *arguments* ask for ADR 0323's cleanup; a record predating the field
    retains."""
    return arguments.get("storage_cleanup", "retain") == "delete_owned"


class _Target(_Direct):
    """The direct journal, keeping the system and partition the inventory resolved."""

    target: tuple[str, str] | None = None

    def guard(self, system_uuid: str, partition_uuid: str) -> None:
        self.target = (system_uuid, partition_uuid)


def _polling(arguments: Mapping[str, Any]) -> PollSchedule:
    return PollSchedule(arguments["timeout_seconds"], arguments["poll_interval"])


async def preview_target(
    hmc: HMCClient, arguments: Mapping[str, Any], *, strict: bool = False
) -> tuple[DecommissionResult, tuple[str, str] | None]:
    """The dry-run inventory of *arguments*; it raises what a new request must refuse.

    Return the guarded preflight target for inline admission or delete-owned planning.
    Only delete-owned previews include a storage plan (ADR 0323 Decision 6).
    """
    journal = _Target() if strict or deletes_owned(arguments) else None
    result = await decommission_lpar(
        hmc,
        arguments["lpar_name_or_uuid"],
        system_name_or_uuid=arguments["system_name_or_uuid"],
        dry_run=True,
        ownership_override=arguments["ownership_override"],
        immediate=arguments["immediate"],
        polling=_polling(arguments),
        journal=journal,
        strict=strict,
    )
    if journal is None or journal.target is None:
        return result, None
    if not deletes_owned(arguments):
        return result, journal.target
    storage = await plan_storage(hmc, *journal.target, strict=strict)
    return dataclasses.replace(result, storage=storage), journal.target


def owned_vios(target: tuple[str, str] | None) -> frozenset[str]:
    """The VIOSes holding the partition's ledger-owned storage (ADR 0323 Decision 5)."""
    if target is None:
        return frozenset()
    items, _ = owned_items(*target)
    return frozenset(item.vios_uuid for item in items)


async def preview(hmc: HMCClient, arguments: Mapping[str, Any]) -> DecommissionResult:
    """The dry-run inventory of *arguments*; it raises what a new request must refuse."""
    return (await preview_target(hmc, arguments))[0]


def decommission_body(
    arguments: Mapping[str, Any],
    client_factory: ClientFactory = open_client,
    *,
    authorized_vios: frozenset[str] = frozenset(),
    preflight: DecommissionResult | None = None,
) -> engine.Body:
    """The operation body for one ``hmc_decommission_lpar`` request.

    With ``delete_owned`` it cleans owned storage once the partition is deleted, on
    VIOSes in *authorized_vios* only (ADR 0323 Decision 5).
    """
    cleanup = deletes_owned(arguments)

    async def run(
        ctx: OperationContext,
        hmc: HMCClient,
        gone: bool,
        result: DecommissionResult | None,
    ) -> BodyResult:
        if not gone:
            expected = None
            if ctx.inline:
                expected = (
                    preflight.blast_radius
                    if preflight
                    else ctx.earlier_result.get("blast_radius")
                )
            result = await decommission_lpar(
                hmc,
                arguments["lpar_name_or_uuid"],
                system_name_or_uuid=arguments["system_name_or_uuid"],
                ownership_override=arguments["ownership_override"],
                immediate=arguments["immediate"],
                polling=_polling(arguments),
                journal=ctx,
                strict=ctx.inline,
                expected=expected,
            )
            if not (cleanup and result.resource_deleted):
                outcome = (
                    "completed" if result.workflow_completed else "needs_attention"
                )
                return BodyResult(outcome, _RESULT.dump_python(result, mode="json"))
        assert ctx.partition is not None
        ctx.set_phase("cleaning_storage")
        retained, failure = await clean_storage(
            hmc, ctx, *ctx.partition, authorized_vios=authorized_vios
        )
        storage: DecommissionStorage = {
            "deleted": (),
            "retained": retained,
            "pending": (),
        }
        outcome = (
            "needs_attention"
            if any(item.get("reason") == INCOMPLETE for item in retained)
            else "completed"
        )
        if result is not None:
            # Reconciliation proved the guarded UUID gone, even if the original
            # DELETE response was lost and its earlier result still reports error.
            result = dataclasses.replace(
                result,
                resource_deleted=True,
                workflow_completed=outcome == "completed" and failure is None,
                steps=tuple(
                    WorkflowStep("delete_lpar", "ok", {"lpar_uuid": result.lpar_uuid})
                    if step.step == DELETE_LPAR_KEY
                    else step
                    for step in result.steps
                ),
            )
        # With no earlier inventory either, result_from_record rebuilds the rest.
        stored = (
            {"storage": storage}
            if result is None
            else _RESULT.dump_python(
                dataclasses.replace(result, storage=storage), mode="json"
            )
        )
        if failure is not None:
            raise engine.OperationFailed(failure, result=stored)
        return BodyResult(outcome, stored)

    async def body(ctx: OperationContext) -> BodyResult:
        try:
            system, partition = ctx.partition or (None, None)
            # A partition kind stored under another key escapes recorded(key).
            _check_effects(ctx._effects.values(), system, partition)
            earlier = _stored(ctx.earlier_result, system, partition)
        except ValueError as exc:
            raise engine.AwaitingEvidence() from exc
        deleted = ctx.recorded(DELETE_LPAR_KEY)
        gone = deleted is not None and deleted.status == "applied"
        if gone and not cleanup:
            # The partition is gone; result_from_record rebuilds from the journal.
            return BodyResult("completed")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            try:
                if gone and ctx.inline:
                    assert deleted is not None
                    verdict = await decommission_classifiers(client_factory)[
                        deleted.kind
                    ](ctx, deleted)
                    if verdict.status != "applied":
                        raise engine.AwaitingEvidence()
                return await run(ctx, hmc, gone, earlier)
            except (ValueError, LookupError, PermissionError) as exc:
                if ctx.inline and isinstance(exc, OperationRefused):
                    raise
                lpar = ctx.partition[1] if ctx.partition else "unresolved"
                raise HMCOperationError(
                    f"decommission of LPAR {lpar} stopped ({type(exc).__name__}); "
                    "inspect it, then resume or abandon"
                ) from exc

    return body


def _guarded_target(
    ctx: OperationContext, effect: EffectRecord, key: str
) -> str | None:
    if ctx.partition is None:
        return None
    try:
        resource_uuid_key(ctx.partition[0])
        _stored(ctx.earlier_result, *ctx.partition)
        return partition_target(key, ctx.partition[1], effect).removeprefix("lpar:")
    except ValueError:
        return None


async def _listed(hmc: HMCClient, system: str, uuid: str) -> bool:
    entries = await workflow_partitions(hmc, system, strict=True)
    expected = resource_uuid_key(uuid)
    return any(resource_uuid_key(entry["UUID"]) == expected for entry in entries)


def _target(effect: EffectRecord) -> tuple[str, str]:
    """The ``<kind>:<id>`` head of *effect*'s target and the rest after the first ``/``."""
    head, _, rest = effect.target.partition("/")
    _, _, uuid = head.partition(":")
    if not uuid:
        raise ValueError(f"effect {effect.key} has no target UUID")
    return uuid, rest


def _adapter_effect(
    ctx: OperationContext, effect: EffectRecord
) -> DecommissionAdapterRecord | None:
    """The adapter *effect* deletes, if its key and target fit the guarded partition."""
    kind, _, uuid = effect.target.partition("/")[2].partition(":")
    adapter_type = next((item for item in _ADAPTER_ORDER if item == kind), None)
    if ctx.partition is None or adapter_type is None or not is_uuid(uuid):
        return None
    saved: DecommissionAdapterRecord = {"type": adapter_type, "uuid": uuid}
    target = adapter_target(ctx.partition[1], saved)
    if effect.key != adapter_key(uuid) or effect.target != target:
        return None
    return saved


def decommission_classifiers(
    client_factory: ClientFactory = open_client,
) -> Mapping[str, engine.Classifier]:
    """The live checks for decommission's effects (ADR 0320 Decision 4)."""

    async def power_off(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar_uuid = _guarded_target(ctx, effect, POWER_OFF_KEY)
        if lpar_uuid is None or ctx.partition is None:
            return Classification("needs_attention")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            if not await _listed(hmc, ctx.partition[0], lpar_uuid):
                return Classification("needs_attention")
            state = await hmc.get_quick_property(
                "LogicalPartition", lpar_uuid, "PartitionState"
            )
        state = state.strip().lower() if isinstance(state, str) else ""
        if state == "not activated":
            return Classification("applied", {"job_id": None})
        return Classification(
            "needs_attention",
            reason=(
                f"the partition is {state!r}; a power-off job may still be queued, so it "
                "is not resubmitted. Resume once it reads 'not activated', or abandon"
            ),
        )

    async def unmap(ctx: OperationContext, effect: EffectRecord) -> Classification:
        vios_uuid, rest = _target(effect)
        mapping_id = rest.removeprefix("mapping:")
        if ctx.partition is None or not mapping_id:
            return Classification("needs_attention", reason="no guarded partition")
        async with client_factory(ctx.connection, ctx.host) as hmc:
            detail = (
                await checked_storage_detail(
                    hmc, ctx.partition[0], vios_uuid, ctx.partition[1], None
                )
                if getattr(ctx, "inline", False)
                else await hmc.get_vios_storage_detail(vios_uuid)
            )
        resource = (detail or {}).get("Resource")
        if not isinstance(resource, dict):
            raise HMCError(f"VIOS {vios_uuid} returned no readable storage detail")
        found, errors = _vscsi_detach_inventory(resource, vios_uuid, ctx.partition[1])
        if errors:
            raise HMCError(f"VIOS {vios_uuid} vSCSI mappings are incomplete")
        if getattr(ctx, "inline", False):
            observed = _records(resource["VirtualSCSIMappings"], "VirtualSCSIMapping")
            if any(storage_mapping_id(item) == mapping_id for item in observed):
                return Classification("needs_attention")
        if any(item["mapping_id"] == mapping_id for item in found):
            return Classification("not_applied")
        return Classification(
            "applied", {"vios_uuid": vios_uuid, "mapping_id": mapping_id}
        )

    async def adapter(ctx: OperationContext, effect: EffectRecord) -> Classification:
        saved = _adapter_effect(ctx, effect)
        if saved is None or ctx.partition is None:
            return Classification("needs_attention", reason="unverified adapter target")
        system_uuid, lpar_uuid = ctx.partition
        async with client_factory(ctx.connection, ctx.host) as hmc:
            try:
                _, _, number, _ = await _decommission_partition(
                    hmc, system_uuid, lpar_uuid, require_body=True
                )
            except ValueError:
                return Classification(
                    "needs_attention",
                    reason="the guarded partition could not be verified",
                )
            try:
                listed = await _inventory_adapters(hmc, lpar_uuid, number)
            except ValueError as exc:
                return Classification("needs_attention", reason=str(exc))
        key = resource_uuid_key(saved["uuid"])
        kinds = [i["type"] for i in listed if resource_uuid_key(i["uuid"]) == key]
        if not kinds:
            return Classification("applied", dict(saved))
        if kinds == [saved["type"]]:
            return Classification("not_applied")
        return Classification(
            "needs_attention", reason="the adapter UUID is listed under another kind"
        )

    async def delete(ctx: OperationContext, effect: EffectRecord) -> Classification:
        lpar_uuid = _guarded_target(ctx, effect, DELETE_LPAR_KEY)
        if lpar_uuid is None or ctx.partition is None:
            return Classification(
                "needs_attention", reason="unverified partition target"
            )
        identity = {"lpar_uuid": resource_uuid_key(lpar_uuid)}
        async with client_factory(ctx.connection, ctx.host) as hmc:
            if getattr(ctx, "inline", False):
                try:
                    await hmc.get_logical_partition(lpar_uuid)
                except HMCError as exc:
                    if exc.status_code == 404:
                        return Classification("applied", identity)
                    raise
                return Classification("needs_attention")
            if await _listed(hmc, ctx.partition[0], lpar_uuid):
                return Classification("not_applied")
        return Classification("applied", identity)

    # Reconciliation dispatches by kind before the body checks recorded keys.
    def guarded(check: engine.Classifier) -> engine.Classifier:
        async def classify(
            ctx: OperationContext, effect: EffectRecord
        ) -> Classification:
            if (
                effect.key in (POWER_OFF_KEY, DELETE_LPAR_KEY)
                and effect.kind != EFFECT_KINDS[effect.key]
            ):
                return Classification("needs_attention")
            return await check(ctx, effect)

        return classify

    checks: dict[str, engine.Classifier] = {
        EFFECT_KINDS["power_off"]: power_off,
        EFFECT_KINDS["unmap"]: unmap,
        EFFECT_KINDS["adapter"]: adapter,
        EFFECT_KINDS["delete_lpar"]: delete,
        **storage_classifiers(client_factory),
    }
    return {kind: guarded(check) for kind, check in checks.items()}


def _step_of(key: str) -> str:
    if key.startswith("unmap."):
        return "detach_storage_mappings"
    if key.startswith("adapter."):
        return "detach_adapters"
    return key


def _settled(record: OperationRecord) -> dict[str, list[EffectRecord]]:
    """Each step's effects; a write still in flight has no outcome to report yet."""
    grouped: dict[str, list[EffectRecord]] = {}
    for effect in record.effects:
        if record.state != "running" or effect.status in ("applied", "not_applied"):
            grouped.setdefault(_step_of(effect.key), []).append(effect)
    return grouped


def _all_applied(effects: list[EffectRecord]) -> bool:
    return all(effect.status == "applied" for effect in effects)


def _agrees(result: DecommissionResult, record: OperationRecord) -> bool:
    """Whether *result*'s steps match the journal: a pause the body did not return
    (a reconcile pause after progress) keeps an older result."""
    steps = {step.step: step for step in result.steps}
    for name, effects in _settled(record).items():
        step = steps.get(name)
        if step is None or (step.status == "ok") != _all_applied(effects):
            return False
    return True


def _check_effects(
    effects: Iterable[EffectRecord], system: str | None, partition: str | None
) -> None:
    for effect in effects:
        for key in (POWER_OFF_KEY, DELETE_LPAR_KEY):
            if effect.key == key or effect.kind == EFFECT_KINDS[key]:
                resource_uuid_key(system)
                partition_target(key, partition or "", effect)


def _stored(
    value: Mapping[str, Any] | None, system: str | None, partition: str | None
) -> DecommissionResult | None:
    if not value or value.keys() <= {"storage"}:
        return None
    resource_uuid_key(system)
    stored = _RESULT.validate_python(value)
    expected = resource_uuid_key(partition)
    identities = [stored.lpar_uuid, stored.blast_radius["lpar_uuid"]]
    for step in stored.steps:
        if step.step == DELETE_LPAR_KEY and step.status == "ok":
            if not isinstance(step.result, Mapping):
                raise ValueError("Missing stored deletion identity")
            identities.append(step.result.get("lpar_uuid"))
    if any(resource_uuid_key(uuid) != expected for uuid in identities):
        raise ValueError("Stored result differs from the guarded partition")
    return stored


def _minimal_blast_radius(lpar_uuid: str) -> DecommissionBlastRadius:
    return {
        "lpar_uuid": lpar_uuid,
        "lpar_name": "",
        "partition_id": None,
        "state": None,
        "owner": None,
        "adapters": (),
        "storage_mappings": (),
        "unresolved_storage_mapping_count": 0,
        "unavailable_storage_source_count": 0,
    }


def _storage(
    record: OperationRecord, stored: DecommissionResult | None
) -> DecommissionStorage:
    """``deleted`` and ``pending`` from the journal, so they span every run; ``retained``
    from the latest pass the record holds, less what a later run deleted (ADR 0323
    Decision 6)."""
    latest = (
        stored.storage if stored is not None else (record.result or {}).get("storage")
    )
    deleted = deleted_from_effects(record.effects)
    gone = {same_item(item) for item in deleted}
    earlier = (latest or {}).get("retained", ())
    retained = [
        i
        for i in earlier
        if i.get("reason") == "unreadable_record" or same_item(i) not in gone
    ]
    return {
        "deleted": deleted,
        "retained": tuple(retained),
        "pending": pending_from_effects(record.effects),
    }


def result_from_record(
    record: OperationRecord, *, delete_owned: bool = False
) -> DecommissionResult:
    """The tool result: the body's own result where it agrees with the journal, else
    one rebuilt from the effects (ADR 0320 Decision 7). *delete_owned* is the recorded
    mode, which the record does not carry."""
    _check_effects(record.effects, record.system_uuid, record.partition_uuid)
    stored = _stored(record.result, record.system_uuid, record.partition_uuid)
    storage = _storage(record, stored) if delete_owned else None
    warnings = record.warnings
    if stored is not None and (
        record.outcome == "completed"
        or (record.outcome == "needs_attention" and _agrees(stored, record))
    ):
        merged = tuple(dict.fromkeys((*stored.warnings, *warnings)))
        return dataclasses.replace(
            stored, warnings=merged, operation=record, storage=storage
        )
    lpar_uuid = record.partition_uuid or ""
    if stored is not None:
        blast_radius = stored.blast_radius
    else:
        blast_radius = _minimal_blast_radius(lpar_uuid)
        warnings = (*warnings, _NO_INVENTORY)
    grouped = _settled(record)
    delete = grouped.get(DELETE_LPAR_KEY)
    return DecommissionResult(
        resource_deleted=bool(delete) and _all_applied(delete or []),
        workflow_completed=record.outcome == "completed",
        lpar_uuid=lpar_uuid,
        dry_run=False,
        steps=tuple(
            WorkflowStep(
                name,
                "ok" if _all_applied(grouped[name]) else "error",
                tuple(e.identity for e in grouped[name] if e.status == "applied"),
            )
            for name in _STEPS
            if name in grouped
        ),
        warnings=tuple(warnings),
        blast_radius=blast_radius,
        operation=record,
        storage=storage,
    )
