"""Caller-owned logical attempts. The engine alone admits and settles effects."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from functools import partial
from typing import Any, Literal, TypeVar

import httpx

from hmcpctl import _api_jobs, _api_xml
from hmcpctl._api_installation import PowerSubmission
from hmcpctl._api_profiles import JobHandle
from hmcpctl._api_submission import (
    acknowledgement,
    job_binding,
    job_id_at,
    submitted_parameters,
)
from hmcpctl._api_workflow_models import (
    DecommissionResult,
    LogicalResult,
    decommission_result,
)
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client._response_text import observed_payload
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    PowerOnActivation,
    power_off_lpar_job,
    power_on_lpar_job,
)
from hmcpctl.operations import jobs
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import Classification, OperationRequest
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.logical.store import OperationRefused
from hmcpctl.operations.lpar import power
from hmcpctl.operations.lpar.decommission import operation as teardown
from hmcpctl.operations.lpar.decommission.operation import StorageCleanup
from hmcpctl.operations.lpar.plan import plan_lpar, provision_plan
from hmcpctl.operations.lpar.power import PowerAction, PowerMode
from hmcpctl.operations.lpar.provisioning import operation as provision
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionRequest,
    ProvisionResult,
    preview_provision,
)
from hmcpctl.xmlutil import localname

T = TypeVar("T")
_POWER = "hmc_power_lpar"
_PROVISION = "hmc_provision_lpar"


def _request(
    hmc: HMCClient, tool: str, request_id: str, continuation: str, **given: Any
) -> OperationRequest:
    store.validate_request_id(request_id)
    if continuation not in (*engine.CONTINUATIONS, "lookup") or (
        continuation == "boot" and tool != _PROVISION
    ):
        raise OperationRefused(
            "invalid_continuation", f"unsupported continuation for {tool}"
        )
    arguments = {k: v for k, v in given.items() if v is not None}
    if continuation == "lookup" and arguments:
        raise ValueError("lookup accepts only request_id")
    if continuation not in ("lookup", "abandon"):
        arguments["_execution_origin"] = hmc._rest_base_url
    return OperationRequest(
        tool,
        hmc.config.agent_id or "hmcpctl",
        store.DEFAULT_CONNECTION,
        hmc.config.base_url,
        request_id,
        arguments,
    )


def _receipt_digest(
    operation_id: str,
    args: Mapping[str, Any],
    guard: tuple[str, str] | None,
    effect: EffectRecord,
    receipt: Mapping[str, Any],
) -> str:
    """Detect damaged or exchanged receipts, including group queries and dynamic job paths."""
    fields: tuple[str, ...] = (
        "job_id",
        "job_href",
        "submitted_path",
        "parameters",
        "next_action",
    )
    if "disk_inventory" in receipt:
        fields += ("disk_inventory",)
    evidence = (
        operation_id,
        args,
        guard,
        effect.key,
        effect.kind,
        effect.target,
        {key: receipt[key] for key in fields},
    )
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def _bind_disk_receipt(
    ctx: engine.OperationContext, pause: engine.AwaitingEvidence, proof: dict[str, Any]
) -> None:
    effect = ctx.recorded("disk")
    if pause.identity and effect and proof:
        pause.identity["disk_inventory"] = proof
        pause.identity["receipt_digest"] = _receipt_digest(
            ctx.operation_id, ctx.arguments, ctx.partition, effect, pause.identity
        )


def _check_receipt_digest(
    operation_id: str,
    args: Mapping[str, Any],
    guard: tuple[str, str] | None,
    effect: EffectRecord,
    data: Mapping[str, Any],
) -> None:
    try:
        digest = _receipt_digest(operation_id, args, guard, effect, data)
    except KeyError as exc:
        raise OperationRefused(
            "store_corrupt", "Incomplete job receipt. Reconcile the journal."
        ) from exc
    if data.get("receipt_digest") != digest:
        raise OperationRefused(
            "store_corrupt",
            "Stored submission differs from the original receipt. Reconcile the journal.",
        )


def _power_intent(
    record: OperationRecord, args: Mapping[str, Any], effect: EffectRecord
) -> tuple[str, str]:
    if record.tool == _POWER:
        action, mode = args["action"], args["mode"]
        power.check_inputs(action, mode)
        if effect.key != power.EFFECT_KEY or effect.kind != power.EFFECT_KINDS[action]:
            raise ValueError("Power effect differs from the retained request")
        if action == "start":
            return "PowerOn", power_on_lpar_job()
        return "PowerOff", power_off_lpar_job(
            immediate=mode == "immediate",
            restart=action == "restart",
            operation="osshutdown" if mode == "graceful" else "shutdown",
        )
    if (
        record.tool == teardown.TOOL_NAME
        and effect.key == "power_off"
        and effect.kind == "lpar.power_off"
    ):
        return "PowerOff", power_off_lpar_job(immediate=args["immediate"])
    if (
        record.tool == _PROVISION
        and effect.key == "power_on"
        and effect.kind == "lpar.power_on"
    ):
        profile = next(
            (
                e.identity
                for e in record.effects
                if e.key == "profile" and e.status == "applied"
            ),
            None,
        )
        if (
            not isinstance(profile, dict)
            or not isinstance(profile.get("profile_uuid"), str)
            or not profile["profile_uuid"]
        ):
            raise ValueError("Missing activation profile")
        return "PowerOn", power_on_lpar_job(
            PowerOnActivation(partition_profile_uuid=profile["profile_uuid"])
        )
    raise ValueError("Power job has no matching workflow effect")


def _check_power_receipt(
    record: OperationRecord,
    args: Mapping[str, Any],
    effect: EffectRecord,
    data: Mapping[str, Any],
) -> None:
    action, document = _power_intent(record, args, effect)
    _, guarded_key = store.partition_key(record.system_uuid, record.partition_uuid)
    path = data["submitted_path"]
    prefix = "/rest/api/uom/LogicalPartition/"
    submitted_uuid = path.removeprefix(prefix).partition("/")[0]
    if (
        resource_uuid_key(power._lpar_uuid(effect)) != guarded_key
        or path != f"{prefix}{submitted_uuid}/do/{action}"
        or resource_uuid_key(submitted_uuid) != guarded_key
        or data["parameters"] != submitted_parameters(document)
    ):
        raise ValueError("Stored submission differs from the guarded power intent")


def _validate_receipt(hmc: HMCClient, effect: EffectRecord, origin: str) -> None:
    data = effect.identity
    if data is None:
        return
    if not isinstance(data, dict):
        raise TypeError("Expected an effect identity object")
    if "receipt_digest" in data and effect.status != "uncertain":
        raise ValueError("Unexpected receipt on a settled effect")
    identifier, link = data.get("job_id"), data.get("job_href")
    if (
        identifier is None
        and link is None
        and data.get("next_action") != "poll_jobs"
        and "submitted_path" not in data
    ):
        return
    if (
        not isinstance(identifier, str)
        or jobs._require_job_id(identifier) != identifier
    ):
        raise ValueError("Invalid stored JobID")
    if link is not None and (
        not isinstance(link, str) or job_id_at(origin, link) != identifier
    ):
        raise ValueError("Conflicting stored job link")
    _api_jobs._check_handle(hmc, identifier, link)
    if effect.status != "applied":
        _validate_submission(data)


def _validate_submission(data: Mapping[str, Any]) -> None:
    path = data.get("submitted_path")
    if not isinstance(path, str) or not path.startswith("/rest/api/"):
        raise ValueError("Missing submission target")
    parameters = data.get("parameters")
    if parameters is not None and (
        not isinstance(parameters, dict)
        or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in parameters.items()
        )
    ):
        raise ValueError("Invalid submission parameters")


def _snapshot(
    hmc: HMCClient, request: OperationRequest
) -> tuple[OperationRecord, Mapping[str, Any]]:
    record, args = engine.lookup_snapshot(request)
    try:
        guard = (
            (record.system_uuid, record.partition_uuid)
            if record.system_uuid and record.partition_uuid
            else None
        )
        for effect in record.effects:
            _validate_receipt(hmc, effect, args.get("_execution_origin", request.host))
            data = effect.identity
            if data and effect.status != "applied" and data.get("job_id"):
                if record.tool == _POWER or effect.key in ("power_on", "power_off"):
                    _check_power_receipt(record, args, effect, data)
                _check_receipt_digest(record.operation_id, args, guard, effect, data)
    except (KeyError, TypeError, ValueError, HMCError) as exc:
        raise OperationRefused(
            "store_corrupt", "Invalid stored effect evidence. Reconcile the journal."
        ) from exc
    return record, args


def _bind(
    hmc: HMCClient, request: OperationRequest, continuation: str
) -> tuple[OperationRequest, Mapping[str, Any]]:
    """Pin the row observed before preflight and recheck inside shared admission."""
    prior = engine.admission_record(request, continuation, inline=True)
    if prior is None:
        if continuation != "none":
            raise OperationRefused(
                "not_found", "no retained operation has this request_id"
            )
        return request, request.arguments
    bound = replace(request, original_operation_id=prior.operation_id)
    _, args = _snapshot(hmc, bound)
    return bound, request.arguments if continuation == "none" else args


def _handle(effect: EffectRecord) -> JobHandle | None:
    identity = effect.identity or {}
    job_id = identity.get("job_id")
    return JobHandle(job_id, identity.get("job_href")) if job_id else None


def _logical(record: OperationRecord, result: T | None) -> LogicalResult[T]:
    if record.state == "terminal":
        return LogicalResult(record, result, (), "complete")
    unresolved = [e for e in record.effects if e.status != "applied"]
    handles = tuple(h for e in unresolved if (h := _handle(e)))
    if record.state == "paused":
        if not unresolved and record.outcome == "ready_to_boot":
            return LogicalResult(record, result, (), "boot")
        if record.outcome == "needs_attention":
            if (
                handles
                and len(handles) == len(unresolved)
                and all(
                    (e.identity or {}).get("next_action") == "poll_jobs"
                    for e in unresolved
                )
            ):
                return LogicalResult(record, result, handles, "poll_jobs")
            if not unresolved and record.phase == "observe_boot":
                return LogicalResult(record, result, (), "observe_boot")
    return LogicalResult(record, result, handles, "operator")


def _job_response(response: httpx.Response) -> bool:
    if response.status_code == 202:
        return True
    if not response.content:
        return False
    try:
        document = _api_xml._root(observed_payload(response, response.request.url.path))
    except _api_xml._INVALID as exc:
        raise engine.AwaitingEvidence() from exc
    return any(
        localname(node.tag) in {"Job", "JobResponse"} for node in document.iter()
    )


def _receipt(
    hmc: HMCClient,
    ctx: engine.OperationContext,
    effect: EffectRecord,
    response: httpx.Response,
) -> None:
    url = response.request.url
    path = url.path
    try:
        if "/do/" not in path and not _job_response(response):
            return
        parameters = None
        if path.endswith(
            ("/PowerOn", "/PowerOff", "/SaveCurrentConfig", "/ChangeDefaultProfileName")
        ):
            parameters = submitted_parameters(response.request.content.decode())
        check = job_binding(
            hmc,
            url,
            parameters=parameters,
            system=ctx.partition[0] if ctx.partition else None,
        )
        receipt = acknowledgement(hmc, response, check=check)
    except (HMCError, ValueError) as exc:
        raise engine.AwaitingEvidence() from exc
    job = receipt.job
    if job is None:
        raise engine.AwaitingEvidence()
    investigate = (
        receipt.unverified_status
        or job.status in TERMINAL_JOB_STATUSES - SUCCESSFUL_JOB_STATUSES
    )
    data = {
        "job_id": job.job_id,
        "job_href": job.job_href,
        "submitted_path": url.raw_path.decode("ascii")
        if url.query.startswith(b"group=")
        else path,
        "parameters": parameters,
        "next_action": "operator" if investigate else "poll_jobs",
    }
    data["receipt_digest"] = _receipt_digest(
        ctx.operation_id, ctx.arguments, ctx.partition, effect, data
    )
    raise engine.AwaitingEvidence(data)


async def _observe(
    hmc: HMCClient,
    ctx: engine.OperationContext,
    effect: EffectRecord,
    handle: JobHandle,
) -> Literal["pending", "success", "reconcile", "unknown"]:
    identity = effect.identity or {}
    _check_receipt_digest(
        ctx.operation_id, ctx.arguments, ctx.partition, effect, identity
    )
    path = identity["submitted_path"]
    try:
        check = job_binding(
            hmc,
            httpx.URL(hmc._rest_base_url + path),
            parameters=identity.get("parameters"),
            system=ctx.partition[0] if ctx.partition else None,
        )
        _api_jobs._check_handle(hmc, handle.job_id, handle.job_href)
        job = await jobs._observe_job(
            partial(_api_jobs._job_entry, hmc, check=check),
            handle.job_id,
            handle.job_href,
            partial(_api_jobs._job_observation, hmc),
        )
    except (HMCError, ValueError):
        return "unknown"
    if job.job_id != handle.job_id:
        return "unknown"
    if not job.found:
        return "reconcile"
    if job.status in {"RUNNING", "NOT_STARTED"}:
        return "pending"
    if job.status in SUCCESSFUL_JOB_STATUSES:
        return "success"
    return "reconcile" if job.status in TERMINAL_JOB_STATUSES else "unknown"


def _checked(hmc: HMCClient, check: engine.Classifier) -> engine.Classifier:
    async def classify(
        ctx: engine.OperationContext, effect: EffectRecord
    ) -> Classification:
        handle = _handle(effect) if effect.status != "applied" else None
        observation = (
            await _observe(hmc, ctx, effect, handle) if handle else "reconcile"
        )
        action = "poll_jobs" if observation == "pending" else "operator"
        identity = {**(effect.identity or {}), "next_action": action}
        if effect.kind == provision.EFFECT_KINDS["disk"] and observation == "success":
            # If reconciliation fails, a later inventory cannot erase that contradiction.
            identity.pop("disk_inventory", None)
        if handle:
            identity["receipt_digest"] = _receipt_digest(
                ctx.operation_id, ctx.arguments, ctx.partition, effect, identity
            )
        if observation == "pending":
            return Classification(
                "needs_attention",
                identity,
                "waiting for the submitted job",
            )
        require_success = effect.kind == "lpar.restart" or (
            effect.kind == provision.EFFECT_KINDS["disk"] and handle is not None
        )
        if observation == "unknown" or (require_success and observation != "success"):
            return Classification("needs_attention", identity)
        try:
            verdict = await check(ctx, effect)
        except OperationRefused:
            raise
        except (HMCError, ValueError, PermissionError):
            return Classification("needs_attention", identity)
        if not handle:
            return verdict
        if verdict.status != "applied":
            return Classification("needs_attention", identity, verdict.reason)
        return Classification(
            "applied",
            {
                **(verdict.identity or {}),
                "job_id": handle.job_id,
                "job_href": handle.job_href,
                "job_success": observation == "success",
            },
        )

    return classify


async def _run(
    hmc: HMCClient,
    request: OperationRequest,
    continuation: str,
    body: engine.Body,
    checks: Mapping[str, engine.Classifier],
    *,
    partition: tuple[str, str] | None = None,
) -> OperationRecord:
    async def attempt(ctx: engine.OperationContext) -> engine.BodyResult:
        ctx.observe_write = lambda effect: hmc._observe_write(
            partial(_receipt, hmc, ctx, effect)
        )
        if request.tool == teardown.TOOL_NAME:
            ctx.verify_writes = frozenset(checks)
        elif request.tool == _PROVISION:
            ctx.verify_writes = frozenset(
                provision.EFFECT_KINDS[key] for key in ("disk", "storage")
            )
        return await body(ctx)

    return await engine.run_inline(
        request,
        attempt,
        classifiers={kind: _checked(hmc, check) for kind, check in checks.items()},
        admission=engine.Admission(request.original_operation_id, partition=partition),
        continuation=continuation,
    )


def _power_result(record: OperationRecord) -> LogicalResult[PowerSubmission]:
    submission = None
    if record.partition_uuid:
        effect = next((e for e in record.effects if e.key == power.EFFECT_KEY), None)
        submission = PowerSubmission(
            record.partition_uuid,
            _handle(effect) if effect else None,
            bool((record.result or {}).get("already_in_state")),
            record.warnings,
        )
    return _logical(record, submission)


async def power_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
    action: PowerAction | None = None,
    mode: PowerMode | None = None,
    request_id: str,
    continuation: Literal["none", "lookup", "resume", "abandon"] = "none",
) -> LogicalResult[PowerSubmission]:
    """Start, stop or restart one partition. Wait externally and explicitly resume."""
    request = _request(
        hmc,
        _POWER,
        request_id,
        continuation,
        lpar_name_or_uuid=lpar_name_or_uuid,
        system_name_or_uuid=system_name_or_uuid,
        action=action,
        mode=mode,
    )
    if continuation == "lookup":
        return _power_result(_snapshot(hmc, request)[0])
    if continuation == "none":
        if not lpar_name_or_uuid or not system_name_or_uuid or not action:
            raise ValueError("power requires a partition, system and action")
        request = replace(request, arguments={"mode": "graceful", **request.arguments})
    request, args = _bind(hmc, request, continuation)
    power.check_inputs(args["action"], args["mode"])
    system, lpar = args["system_name_or_uuid"], args["lpar_name_or_uuid"]
    body = power.power_body(
        args["action"],
        args["mode"],
        system,
        lpar,
        client_factory=lambda _c, _h: nullcontext(hmc),
    )
    checks = {
        power.EFFECT_KINDS[args["action"]]: power.caller_power_check(
            hmc, args["action"], system, lpar
        )
    }
    return _power_result(await _run(hmc, request, continuation, body, checks))


async def _preview(
    hmc: HMCClient,
    system: str,
    request: ProvisionRequest,
    expected: str | None,
    window: bool,
) -> ProvisionResult:
    if expected is not None:
        plan = await plan_lpar(
            hmc,
            connection=store.DEFAULT_CONNECTION,
            admit=lambda _t, _s, _v: None,
            request=provision_plan(system, request, window),
        )
        if plan.plan_digest != expected:
            raise OperationRefused(
                "plan_digest_mismatch", "the plan has changed; recompute the plan"
            )
    preview = await preview_provision(hmc, system, request)
    await provision.check_storage_scope(hmc, system, request.storage)
    return preview


async def provision_lpar(
    hmc: HMCClient,
    request: ProvisionRequest | None = None,
    *,
    system_name_or_uuid: str | None = None,
    request_id: str,
    exclusive_writer_window: bool | None = None,
    expected_plan_digest: str | None = None,
    continuation: Literal["none", "lookup", "resume", "boot", "abandon"] = "none",
) -> LogicalResult[ProvisionResult]:
    """Provision on this session with a fresh profile writer window on every attempt."""
    store.validate_request_id(request_id)
    dry_run = request is not None and request.dry_run
    if dry_run and continuation != "none":
        raise ValueError("dry_run cannot continue an operation")
    values = provision.json_value(request) if request is not None else {}
    values.pop("dry_run", None)
    operation = _request(
        hmc,
        _PROVISION,
        request_id,
        continuation,
        system_name_or_uuid=system_name_or_uuid,
        exclusive_writer_window=exclusive_writer_window,
        expected_plan_digest=expected_plan_digest,
        **values,
    )
    if continuation == "lookup":
        record, _ = _snapshot(hmc, operation)
        return _logical(record, provision.result_from_record(record))
    if continuation == "none" and (not system_name_or_uuid or request is None):
        raise ValueError("provision requires a system and ProvisionRequest")
    window = exclusive_writer_window is True
    if not dry_run and continuation != "abandon" and not window:
        raise ValueError("provision requires exclusive_writer_window=True")
    operation, args = (
        (operation, operation.arguments)
        if dry_run
        else _bind(hmc, operation, continuation)
    )
    system, validated = provision.request_from_arguments(
        {key: value for key, value in args.items() if key != "_execution_origin"}
    )
    if (
        operation.original_operation_id
        and request is not None
        and provision.json_value(request) != provision.json_value(validated)
    ):
        raise OperationRefused(
            "request_conflict",
            "The supplied provision request differs from the retained request.",
        )
    if not operation.original_operation_id:
        preview = await _preview(hmc, system, validated, expected_plan_digest, window)
        if dry_run:
            return LogicalResult(None, preview, (), "complete")

    def borrow(_connection: str, _host: str) -> nullcontext[HMCClient]:
        return nullcontext(hmc)

    checks = dict(provision.provision_classifiers(validated, borrow))

    # Neither absence nor a matching name proves partition creation or ISO ownership.
    async def unproven(
        _ctx: engine.OperationContext, _effect: EffectRecord
    ) -> Classification:
        return Classification("needs_attention")

    for key, kind in provision.EFFECT_KINDS.items():
        if key in {"create", "upload"} or kind not in checks:
            checks[kind] = unproven
    record = await _run(
        hmc,
        operation,
        continuation,
        provision.provision_body(system, validated, borrow),
        checks,
    )
    return _logical(record, provision.result_from_record(record))


async def decommission_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str | None = None,
    *,
    system_name_or_uuid: str | None = None,
    request_id: str,
    dry_run: bool = False,
    ownership_override: bool | None = None,
    immediate: bool | None = None,
    storage_cleanup: StorageCleanup | None = None,
    exclusive_writer_window: bool | None = None,
    continuation: Literal["none", "lookup", "resume", "abandon"] = "none",
) -> LogicalResult[DecommissionResult]:
    """Inventory or remove one guarded partition, retaining backing storage by default."""
    operation = _request(
        hmc,
        teardown.TOOL_NAME,
        request_id,
        continuation,
        lpar_name_or_uuid=lpar_name_or_uuid,
        system_name_or_uuid=system_name_or_uuid,
        ownership_override=ownership_override,
        immediate=immediate,
        storage_cleanup=storage_cleanup,
    )
    if dry_run and continuation != "none":
        raise ValueError("dry_run cannot continue an operation")
    if not isinstance(dry_run, bool) or any(
        value is not None and not isinstance(value, bool)
        for value in (ownership_override, immediate)
    ):
        raise ValueError("dry_run, ownership_override and immediate must be booleans")
    if continuation == "lookup":
        if exclusive_writer_window is not None:
            raise ValueError("lookup accepts only request_id")
        record, args = _snapshot(hmc, operation)
    else:
        if (
            storage_cleanup is not None
            and storage_cleanup not in teardown.STORAGE_CLEANUP
        ):
            raise ValueError("storage_cleanup must be retain or delete_owned")
        if continuation == "none":
            if not lpar_name_or_uuid or not system_name_or_uuid:
                raise ValueError("decommission requires a partition and system")
            operation = replace(
                operation, arguments=teardown.new_arguments(operation.arguments)
            )
        if dry_run:
            preview, _ = await teardown.preview_target(
                hmc, operation.arguments, strict=True
            )
            return LogicalResult(None, decommission_result(preview), (), "complete")
        operation, args = _bind(hmc, operation, continuation)
        record = await _teardown(
            hmc, operation, args, continuation, exclusive_writer_window
        )
    result = teardown.result_from_record(
        record, delete_owned=teardown.deletes_owned(args)
    )
    return _logical(record, decommission_result(result))


async def _teardown(
    hmc: HMCClient,
    operation: OperationRequest,
    args: Mapping[str, Any],
    continuation: str,
    window: bool | None,
) -> OperationRecord:
    owned = teardown.deletes_owned(args)
    if owned and continuation != "abandon" and window is not True:
        raise ValueError("delete_owned requires exclusive_writer_window=True")
    target = None
    preflight = None
    if operation.original_operation_id is None:
        preflight, target = await teardown.preview_target(hmc, args, strict=True)
    elif continuation == "resume":
        target = engine.recorded_partition(
            operation.agent_id, operation.request_id, operation.tool
        )
    if target is None and (
        continuation == "resume" or operation.original_operation_id is None
    ):
        raise OperationRefused(
            "request_conflict",
            "no guarded decommission target; reconcile the operation",
        )

    def borrow(_connection: str, _host: str) -> nullcontext[HMCClient]:
        return nullcontext(hmc)

    body = teardown.decommission_body(
        args,
        borrow,
        authorized_vios=teardown.owned_vios(target if owned else None),
        preflight=preflight,
    )
    return await _run(
        hmc,
        operation,
        continuation,
        body,
        teardown.decommission_classifiers(borrow),
        partition=target,
    )
