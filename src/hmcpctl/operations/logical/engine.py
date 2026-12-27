"""Run logical operations against the durable store (ADR 0190, ADR 0195).

A warning keeps at most 512 characters and ``hmc_operation_status`` returns it to the
agent. OperationFailed carries curated advice. Other HMC errors expose only their type
and HTTP status. Exception messages and classifier reasons must carry no request arguments.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal

from hmcpctl.errors import HMCError, HMCOperationError, HMCValidationError

from . import store
from .holds import HoldRefused
from .models import (
    EffectRecord,
    EffectStatus,
    OperationOutcome,
    OperationRecord,
    OperationState,
)
from .store import OperationRefused

EXCLUDED_ARGUMENTS = frozenset({"continuation", "wait_seconds", "hold_id"})
CONTINUATIONS = ("none", "resume", "abandon", "boot")
MAX_WAIT_SECONDS = 600
_EFFECT_KEY = re.compile(r"^[a-z0-9_.:-]{1,128}$")
_EFFECT_KIND = re.compile(r"^[a-z0-9_.]{1,64}$")
_MAX_TARGET = 256
_PAUSING = frozenset({"ready_to_boot", "needs_attention"})
# A run starts with no earlier worker live on its operation, so an ``intended`` effect it
# loads is as unknown as an ``uncertain`` one (a failed outcome write leaves it there).
_OPEN = frozenset({"intended", "uncertain"})
_MAX_WARNING = 512
_ABSENT = object()
_LOG = logging.getLogger(__name__)


class OperationFailed(HMCOperationError):
    """The operation cannot proceed; every effect it recorded is accounted for.

    *result*, when given, is stored as the operation's result, as a returned body's is.
    """

    def __init__(self, message: str, *, result: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.result = result


class AwaitingEvidence(Exception):
    """Stop at a write boundary before a dependent effect can be attempted."""

    def __init__(self, identity: dict[str, Any] | None = None):
        self.identity = identity
        super().__init__(
            "waiting for the submitted job"
            if identity
            else "verify the original write before resuming"
        )


class EffectNotApplied(Exception):
    """Raised by an effect's ``write`` when the HMC's answer proves nothing changed."""


@dataclass(frozen=True)
class OperationRequest:
    """One logical-tool call; ``connection`` is ``store.connection_label(profile, tool=...)``."""

    tool: str
    agent_id: str
    connection: str
    host: str
    request_id: str
    arguments: Mapping[str, Any]
    original_operation_id: str | None = None


@dataclass(frozen=True)
class BodyResult:
    outcome: Literal[
        "completed", "configured", "ready_to_boot", "boot_started", "needs_attention"
    ]
    result: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Classification:
    status: Literal["applied", "not_applied", "needs_attention"]
    identity: Mapping[str, Any] | None = None
    reason: str | None = None
    retry_read: bool = False
    # With not_applied: this run may write once more, but the effect stays open unless
    # that write succeeds, because nothing proves the earlier one absent (ADR 0559).
    this_run_only: bool = False


Body = Callable[["OperationContext"], Awaitable[BodyResult]]
Classifier = Callable[["OperationContext", EffectRecord], Awaitable[Classification]]
_WORKERS: dict[str, threading.Thread] = {}
_CALLERS: dict[str, object] = {}
_WORKERS_GUARD = threading.Lock()
_ADMISSION = threading.Lock()


def canonical_request(request: OperationRequest) -> tuple[str, str]:
    """Return the canonical request text and its SHA-256 digest (ADR 0190 Decision 3)."""
    arguments = {
        k: v for k, v in request.arguments.items() if k not in EXCLUDED_ARGUMENTS
    }
    text = json.dumps(
        {"tool": request.tool, "arguments": arguments},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    encoded = text.encode("utf-8")
    if len(encoded) > store.MAX_REQUEST_BYTES:
        raise OperationRefused(
            "request_too_large",
            f"the request is {len(encoded)} bytes; the limit is {store.MAX_REQUEST_BYTES}",
        )
    return text, hashlib.sha256(encoded).hexdigest()


def recorded_arguments(
    agent_id: str, request_id: str, tool: str
) -> Mapping[str, Any] | None:
    """Return the arguments *tool* recorded for (*agent_id*, *request_id*), or None.

    A continuation re-authorizes as a fresh call (ADR 0190 Decision 6), so a tool needs
    the recorded targets before ``submit``. Reading never creates the store.
    """
    recorded = recorded_request(agent_id, request_id, tool)
    return None if recorded is None else recorded[1]


def recorded_request(
    agent_id: str, request_id: str, tool: str
) -> tuple[str, Mapping[str, Any]] | None:
    """Return the immutable operation ID and authorization arguments from the same row."""
    store.validate_request_id(request_id)
    with store.read_session() as conn:
        row = None if conn is None else store.find_operation(conn, agent_id, request_id)
    if row is None or row["tool"] != tool:
        return None
    return row["operation_id"], json.loads(row["request_json"])["arguments"]


def recorded_partition(
    agent_id: str, request_id: str, tool: str
) -> tuple[str, str] | None:
    """Return the (system, partition) UUIDs *tool*'s operation guards, or None.

    Like ``recorded_arguments``, a continuation needs this before ``submit`` to authorize
    against the recorded targets. Reading never creates the store.
    """
    store.validate_request_id(request_id)
    with store.read_session() as conn:
        row = None if conn is None else store.find_operation(conn, agent_id, request_id)
    if row is None or row["tool"] != tool or row["partition_uuid"] is None:
        return None
    return row["system_uuid"], row["partition_uuid"]


def lookup(request: OperationRequest) -> OperationRecord:
    """Observe one owner-bound record without taking execution authority."""
    return lookup_snapshot(request)[0]


def lookup_snapshot(
    request: OperationRequest,
) -> tuple[OperationRecord, Mapping[str, Any]]:
    """Return the bound record and its immutable request options together."""
    store.validate_request_id(request.request_id)
    with store.lookup_session() as conn:
        row = store.find_operation(conn, request.agent_id, request.request_id)
        if row is None:
            raise OperationRefused(
                "not_found", "no retained operation has this request_id"
            )
        args = store.request_arguments(conn, row)
        _check_binding(row, request, "", "lookup", verified=args)
        return store.read_record(conn, row["operation_id"]), args


def admission_record(
    request: OperationRequest, continuation: str, *, inline: bool = False
) -> OperationRecord | None:
    """Read the existing matching record in one snapshot before delegated authorization."""
    store.validate_request_id(request.request_id)
    with store.read_session() as conn:
        if conn is None:
            return None
        conn.execute("BEGIN")
        row = store.find_operation(conn, request.agent_id, request.request_id)
        if row is None:
            return None
        _check_binding(
            row,
            request,
            canonical_request(request)[1],
            continuation,
            verified=store.request_arguments(conn, row) if inline else None,
        )
        return store.read_record(conn, row["operation_id"])


class ConcurrentAdmission(OperationRefused):
    """A peer admitted a request after authority resolution observed an empty slot."""

    def __init__(self, operation_id: str):
        super().__init__(
            "request_conflict", "the operation changed during admission; retry the call"
        )
        self.operation_id = operation_id


def _guard_partition(
    conn: sqlite3.Connection, operation_id: str, system_uuid: str, partition_uuid: str
) -> None:
    holder = store.guard_holder(conn, operation_id, system_uuid, partition_uuid)
    if holder is not None:
        raise OperationFailed(
            f"partition_busy: operation {holder} holds this partition; "
            "wait for it or abandon it"
        )
    store.set_partition(conn, operation_id, system_uuid, partition_uuid)


@dataclass(frozen=True)
class Admission:
    """The operation observed when resolving authority and what it admitted."""

    operation_id: str | None
    initial_effect: EffectRecord | None = None
    journal_only: bool = False
    partition: tuple[str, str] | None = None

    def check_record(self, row: sqlite3.Row | None) -> None:
        actual = None if row is None else row["operation_id"]
        if (
            self.operation_id is None
            and self.initial_effect is not None
            and actual is not None
        ):
            raise ConcurrentAdmission(actual)
        if actual != self.operation_id or (self.journal_only and actual is None):
            raise OperationRefused(
                "request_conflict",
                "the operation changed during admission; retry the call",
            )

    def record_initial(self, conn: sqlite3.Connection, operation_id: str) -> None:
        if self.partition is not None:
            try:
                _guard_partition(conn, operation_id, *self.partition)
            except OperationFailed as exc:
                raise OperationRefused(
                    "partition_busy", str(exc).removeprefix("partition_busy: ")
                ) from exc
        effect = self.initial_effect
        if effect is not None:
            identity = _check_identity(effect.identity or {})
            store.record_intent(
                conn, operation_id, effect.key, effect.kind, effect.target
            )
            store.record_outcome(conn, operation_id, effect.key, "applied", identity)


def validate_request_limits(
    request: OperationRequest, wait_seconds: int
) -> tuple[str, str]:
    """Check the wait and return the size-checked canonical request and digest."""
    if (
        isinstance(wait_seconds, bool)
        or not isinstance(wait_seconds, int)
        or not 0 <= wait_seconds <= MAX_WAIT_SECONDS
    ):
        raise OperationRefused(
            "invalid_wait_seconds",
            f"wait_seconds must be an integer from 0 to {MAX_WAIT_SECONDS}",
        )
    return canonical_request(request)


def submit(
    request: OperationRequest,
    body: Body,
    *,
    classifiers: Mapping[str, Classifier] | None = None,
    admission: Admission | None = None,
    continuation: str = "none",
    wait_seconds: int = 60,
) -> OperationRecord:
    """Start, repeat, or continue one logical operation and return its record.

    The caller has already authorized this call (ADR 0189). After admission,
    *wait_seconds* bounds waiting for the worker; admission and store access add
    latency outside that wait. Work continues in this process after it returns.
    Supply the body's live checks again on each continuation. Their mapping is
    copied before admission; omitted kinds retain unknown outcomes (ADR 0236).
    """
    execution_classifiers = dict(classifiers) if classifiers is not None else {}
    with _ADMISSION:
        operation_id, run = _admit(request, admission, continuation, wait_seconds)
        if run:
            _start_worker(operation_id, body, continuation, execution_classifiers)
    return wait_for_record(operation_id, wait_seconds)


async def run_inline(
    request: OperationRequest,
    body: Body,
    *,
    classifiers: Mapping[str, Classifier],
    continuation: str,
    admission: Admission,
) -> OperationRecord:
    """Admit a logical operation and await it in this task, without a worker."""
    owner = object()
    with _ADMISSION:
        operation_id, run = _admit(request, admission, continuation, 0, inline=True)
        if run:
            with _WORKERS_GUARD:
                _CALLERS[operation_id] = owner
    try:
        if run:
            await _run(operation_id, body, continuation, dict(classifiers), inline=True)
        with store.session() as conn:
            return store.read_record(conn, operation_id)
    except asyncio.CancelledError:
        with store.session() as conn, store.write_transaction(conn):
            store.interrupt_orphan(conn, operation_id)
        raise
    finally:
        with _WORKERS_GUARD:
            if _CALLERS.get(operation_id) is owner:
                del _CALLERS[operation_id]


def _admit(
    request: OperationRequest,
    admission: Admission | None,
    continuation: str,
    wait_seconds: int,
    *,
    inline: bool = False,
) -> tuple[str, bool]:
    """Caller holds _ADMISSION through registration so recovery sees every live run."""
    store.validate_request_id(request.request_id)
    if continuation not in CONTINUATIONS:
        raise OperationRefused(
            "invalid_continuation",
            f"continuation must be one of {', '.join(CONTINUATIONS)}",
        )
    request_json, digest = validate_request_limits(request, wait_seconds)
    with _WORKERS_GUARD:
        live = frozenset(_WORKERS.keys() | _CALLERS.keys())
    store.acquire_execution_lock(live)
    with store.session() as conn, store.write_transaction(conn):
        row = store.find_operation(conn, request.agent_id, request.request_id)
        if admission is not None:
            admission.check_record(row)
        if row is None:
            operation_id, run = _admit_new(
                conn, request, request_json, digest, continuation
            )
            if admission is not None:
                admission.record_initial(conn, operation_id)
        else:
            operation_id, run = _admit_existing(
                conn, row, request, digest, continuation, inline=inline
            )
            if inline and continuation != "none" and row["state"] == "terminal":
                raise OperationRefused(
                    "continuation_not_accepted", "the operation is terminal"
                )
        if run and admission is not None and admission.journal_only:
            raise OperationRefused(
                "request_conflict", "journal-only authority cannot start a worker"
            )
        return operation_id, run


def _admit_new(
    conn: sqlite3.Connection,
    request: OperationRequest,
    request_json: str,
    digest: str,
    continuation: str,
) -> tuple[str, bool]:
    if continuation != "none":
        raise OperationRefused(
            "not_found",
            f"no operation has request_id {request.request_id}; omit continuation to start one",
        )
    operation_id = secrets.token_hex(16)
    store.insert_operation(
        conn,
        operation_id=operation_id,
        agent_id=request.agent_id,
        request_id=request.request_id,
        tool=request.tool,
        connection=request.connection,
        host=request.host,
        digest=digest,
        request_json=request_json,
    )
    return operation_id, True


def _conflicting_arguments(
    stored: Mapping[str, Any], arguments: Mapping[str, Any]
) -> list[str]:
    return sorted(
        key
        for key, value in arguments.items()
        if key not in EXCLUDED_ARGUMENTS
        and stored.get(key, _ABSENT) != json.loads(json.dumps(value))
    )


def _check_binding(
    row: sqlite3.Row,
    request: OperationRequest,
    digest: str,
    continuation: str,
    *,
    verified: Mapping[str, Any] | None = None,
) -> None:
    """Refuse a request whose connection, tool or arguments differ from the record's."""
    if (
        request.original_operation_id is not None
        and row["operation_id"] != request.original_operation_id
    ):
        raise OperationRefused(
            "request_conflict", "the operation changed during admission; retry the call"
        )
    if (row["connection"], row["host"]) != (request.connection, request.host):
        raise OperationRefused(
            "connection_mismatch",
            f"request_id {request.request_id} belongs to another connection or HMC; continue "
            "it with the profile that started it, or use a new request_id",
        )
    if row["tool"] != request.tool:
        raise OperationRefused(
            "request_conflict",
            f"request_id {request.request_id} belongs to {row['tool']}; continue it with that "
            "tool, or use a new request_id",
        )
    if continuation == "none":
        conflicts = ["arguments"] if row["digest"] != digest else []
    else:
        stored = (
            verified
            if verified is not None
            else json.loads(row["request_json"])["arguments"]
        )
        conflicts = _conflicting_arguments(stored, request.arguments)
    if conflicts:
        raise OperationRefused(
            "request_conflict",
            f"request_id {request.request_id} was used with different {', '.join(conflicts)}; "
            "use a new request_id",
        )


def _admit_existing(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    request: OperationRequest,
    digest: str,
    continuation: str,
    *,
    inline: bool,
) -> tuple[str, bool]:
    _check_binding(
        row,
        request,
        digest,
        continuation,
        verified=store.request_arguments(conn, row) if inline else None,
    )
    operation_id = row["operation_id"]
    state = row["state"]
    if state == "running" and not _has_worker(operation_id):
        store.interrupt_orphan(conn, operation_id)
        state = "interrupted"
    if continuation == "none" or state == "terminal":
        return operation_id, False
    if state == "running":
        raise OperationRefused(
            "running", "the operation is running; poll hmc_operation_status"
        )
    accepted = store.accepted_continuations(state, row["outcome"])
    if continuation not in accepted:
        raise OperationRefused(
            "continuation_not_accepted",
            f"a {state}/{row['outcome']} operation accepts {', '.join(accepted)}",
        )
    if continuation == "abandon":
        store.set_state(conn, operation_id, "terminal", "abandoned")
        return operation_id, False
    if row["partition_uuid"] is not None or row["system_uuid"] is not None:
        try:
            holder = store.guard_holder(
                conn, operation_id, row["system_uuid"], row["partition_uuid"]
            )
        except ValueError as exc:
            raise OperationRefused(
                "store_corrupt", "Invalid saved partition guard"
            ) from exc
        if holder is not None:
            raise OperationRefused(
                "partition_busy", f"operation {holder} holds this partition"
            )
    store.set_state(conn, operation_id, "running", None)
    return operation_id, True


def _start_worker(
    operation_id: str,
    body: Body,
    continuation: str,
    classifiers: Mapping[str, Classifier],
) -> None:
    # The worker runs as the submitting call, so the ADR 0193 hold hook sees that call's
    # tool and hold_id in the operation body (ADR 0327 Decision 4).
    call = contextvars.copy_context()
    thread = threading.Thread(
        target=call.run,
        args=(_work, operation_id, body, continuation, classifiers),
        name=f"hmcpctl-operation-{operation_id[:8]}",
        daemon=True,
    )
    with _WORKERS_GUARD:
        _WORKERS[operation_id] = thread
    try:
        thread.start()
    except BaseException:
        # Unregistered, the running record is an orphan the next continuation recovers.
        with _WORKERS_GUARD:
            if _WORKERS.get(operation_id) is thread:
                del _WORKERS[operation_id]
        raise


def _has_worker(operation_id: str) -> bool:
    with _WORKERS_GUARD:
        return operation_id in _WORKERS or operation_id in _CALLERS


def join(operation_id: str, timeout: float | None) -> None:
    """Wait up to *timeout* seconds, or without a bound when None, for this process's
    worker on *operation_id*.

    A worker that finishes may already have a successor started by a resume, so the
    wait follows the map until no worker is registered or the time is spent.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    joined = None
    while True:
        with _WORKERS_GUARD:
            thread = _WORKERS.get(operation_id)
        if thread is None or thread is joined:
            return
        thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        if thread.is_alive():
            return
        joined = thread


def wait_for_record(operation_id: str, timeout: float | None) -> OperationRecord:
    """Wait for this process's worker, then read its latest persisted record."""
    join(operation_id, timeout)
    with store.session() as conn:
        return store.read_record(conn, operation_id)


def _work(
    operation_id: str,
    body: Body,
    continuation: str,
    classifiers: Mapping[str, Classifier],
) -> None:
    try:
        asyncio.run(_run(operation_id, body, continuation, classifiers))
    except Exception:  # noqa: BLE001 - a worker must never die silently; logged below
        _LOG.exception(
            "logical operation %s could not record its end; it reads as running until "
            "this process exits",
            operation_id,
        )
    finally:
        with _WORKERS_GUARD:
            # A resume may already have registered a successor; never remove it.
            if _WORKERS.get(operation_id) is threading.current_thread():
                del _WORKERS[operation_id]


def _end(
    operation_id: str,
    state: OperationState,
    outcome: OperationOutcome,
    warnings: tuple[str, ...] = (),
    result_json: str | None = None,
) -> None:
    with store.session() as conn, store.write_transaction(conn):
        store.set_state(
            conn,
            operation_id,
            state,
            outcome,
            warnings=warnings,
            result_json=result_json,
        )


def _warning(detail: str, prefix: str = "", suffix: str = "") -> str:
    """Cut *detail* so the warning fits ``_MAX_WARNING`` with its fixed text intact."""
    return prefix + detail[: _MAX_WARNING - len(prefix) - len(suffix)] + suffix


def _execution_error(exc: Exception) -> bool:
    return isinstance(exc, (HMCError, HMCValidationError)) and not isinstance(
        exc, OperationRefused
    )


def _failure(exc: BaseException) -> str:
    if isinstance(exc, OperationFailed):
        return f"{type(exc).__name__}: {exc}"
    if isinstance(exc, HMCError):
        status = (
            f"HTTP {exc.status_code}"
            if exc.status_code is not None
            else "HTTP status unavailable"
        )
        return f"{type(exc).__name__}: {status}"
    return f"{type(exc).__name__}: {exc}"


def _result_json(result: BodyResult) -> str:
    text = json.dumps(dict(result.result), sort_keys=True)
    if len(text.encode("utf-8")) > store.MAX_RESULT_BYTES:
        raise ValueError(f"the operation result exceeds {store.MAX_RESULT_BYTES} bytes")
    return text


async def _run(
    operation_id: str,
    body: Body,
    continuation: str,
    classifiers: Mapping[str, Classifier],
    *,
    inline: bool = False,
) -> None:
    ctx = OperationContext.load(operation_id, continuation, classifiers)
    ctx.inline = inline
    warnings = await ctx.reconcile()
    if warnings:
        _end(operation_id, "paused", "needs_attention", warnings)
        return
    try:
        result = await body(ctx)
        result_json = _result_json(result)
    except AwaitingEvidence as pause:
        _end(operation_id, "paused", "needs_attention", (str(pause),))
        return
    except (OperationFailed, EffectNotApplied, HoldRefused) as exc:
        definite = not ctx.has_uncertain()
        warnings = [_warning(_failure(exc))]
        carried = getattr(exc, "result", None)
        try:
            stored = (
                None
                if carried is None
                else _result_json(BodyResult("completed", carried))
            )
        except ValueError as too_large:
            stored = None
            warnings.append(_warning(_failure(too_large)))
        _end(
            operation_id,
            "terminal" if definite else "paused",
            "failed" if definite else "needs_attention",
            tuple(warnings),
            stored,
        )
        return
    except Exception as exc:
        if inline and not _execution_error(exc):
            raise
        _end(operation_id, "paused", "needs_attention", (_warning(_failure(exc)),))
        return
    if ctx.has_uncertain():
        _end(
            operation_id,
            "paused",
            "needs_attention",
            (ctx.uncertain_warning(),),
            result_json,
        )
        return
    state: OperationState = "paused" if result.outcome in _PAUSING else "terminal"
    _end(operation_id, state, result.outcome, (), result_json)


def _check_identity(identity: Mapping[str, Any]) -> dict[str, Any]:
    plain = dict(identity)
    if (
        len(json.dumps(plain, sort_keys=True).encode("utf-8"))
        > store.MAX_IDENTITY_BYTES
    ):
        raise ValueError(f"an effect identity exceeds {store.MAX_IDENTITY_BYTES} bytes")
    return plain


class OperationContext:
    """What an operation body sees: its request, and the journal its writes go through."""

    def __init__(
        self,
        row: sqlite3.Row,
        effects: dict[str, EffectRecord],
        continuation: str,
        classifiers: Mapping[str, Classifier],
    ) -> None:
        self.operation_id: str = row["operation_id"]
        self.agent_id: str = row["agent_id"]
        self.connection: str = row["connection"]
        self.host: str = row["host"]
        self.continuation = continuation
        self.inline = False
        self.wire_partition_uuid: str | None = None
        self.observe_write: Callable[[EffectRecord], AbstractContextManager[None]] = (
            lambda _: nullcontext()
        )
        self.verify_writes: frozenset[str] = frozenset()
        self.arguments: Mapping[str, Any] = json.loads(row["request_json"])["arguments"]
        # The result an earlier run stored, which a body may extend rather than replace.
        self.earlier_result: Mapping[str, Any] = json.loads(row["result_json"] or "{}")
        self._phase: str = row["phase"]
        self._partition: tuple[str, str] | None = (
            None
            if row["partition_uuid"] is None
            else (row["system_uuid"], row["partition_uuid"])
        )
        self._effects = effects
        self._classifiers = classifiers
        self._repeatable: set[str] = set()

    @classmethod
    def load(
        cls, operation_id: str, continuation: str, classifiers: Mapping[str, Classifier]
    ) -> OperationContext:
        with store.session() as conn:
            row = store.get_operation(conn, operation_id)
            return cls(
                row, store.load_effects(conn, operation_id), continuation, classifiers
            )

    def has_uncertain(self) -> bool:
        return any(effect.status in _OPEN for effect in self._effects.values())

    def uncertain_warning(self) -> str:
        keys = sorted(k for k, e in self._effects.items() if e.status in _OPEN)
        return f"the body returned with effects of unknown outcome: {', '.join(keys)}"

    @property
    def partition(self) -> tuple[str, str] | None:
        """The (system UUID, partition UUID) this operation guards, once it holds one."""
        return self._partition

    def recorded(self, key: str) -> EffectRecord | None:
        """Return the journaled effect for *key*, or None if it was never attempted."""
        return self._effects.get(key)

    def set_phase(self, name: str) -> None:
        if name == self._phase:
            return
        with store.session() as conn, store.write_transaction(conn):
            store.set_phase(conn, self.operation_id, name)
        self._phase = name

    def guard(self, system_uuid: str, partition_uuid: str) -> None:
        """Hold the ADR 0190 partition guard for this operation until it is terminal."""
        wanted = (system_uuid, partition_uuid)
        if self._partition is not None:
            if store.partition_key(*self._partition) == store.partition_key(*wanted):
                return
            raise ValueError(
                f"operation {self.operation_id} already guards another partition"
            )
        with store.session() as conn, store.write_transaction(conn):
            _guard_partition(conn, self.operation_id, system_uuid, partition_uuid)
        self._partition = wanted

    def ledger_add(
        self,
        key: str,
        kind: str,
        system_uuid: str,
        partition_uuid: str | None,
        identity: Mapping[str, Any],
    ) -> None:
        plain = _check_identity(identity)
        with store.session() as conn, store.write_transaction(conn):
            store.add_ledger(
                conn,
                self.operation_id,
                key=key,
                kind=kind,
                system_uuid=system_uuid,
                partition_uuid=partition_uuid,
                identity=plain,
            )

    def ledger_remove(
        self,
        kind: str,
        system_uuid: str,
        partition_uuid: str,
        match: Mapping[str, Any],
    ) -> int:
        """Delete one partition's *kind* entries whose identity holds *match* (ADR 0323)."""
        with store.session() as conn, store.write_transaction(conn):
            return store.remove_ledger(conn, kind, system_uuid, partition_uuid, match)

    def _settle(
        self, key: str, status: EffectStatus, identity: dict[str, Any] | None
    ) -> None:
        previous = self._effects[key]
        updated = dataclasses.replace(previous, status=status, identity=identity)
        # A lost disk snapshot must stop the caller before ownership or mapping.
        check = self.inline and identity is not None and "disk_inventory" in identity
        with store.session() as conn, store.write_transaction(conn):
            if (
                check
                and store.load_effects(conn, self.operation_id).get(key) != previous
            ):
                raise OperationRefused(
                    "store_corrupt",
                    f"Effect {key} changed. Reconcile the journal.",
                )
            store.record_outcome(conn, self.operation_id, key, status, identity)
            if (
                check
                and store.load_effects(conn, self.operation_id).get(key) != updated
            ):
                raise OperationRefused(
                    "store_corrupt",
                    f"Could not retain evidence for {key}. Check the journal.",
                )
        self._effects[key] = updated

    def _retain_evidence(self, effect: EffectRecord, field: str, value: object) -> None:
        """Persist additional observations without replacing the original receipt."""
        identity = _check_identity({**(effect.identity or {}), field: value})
        if identity != effect.identity:
            self._settle(effect.key, "applied", identity)

    async def _verify(self, effect: EffectRecord) -> Mapping[str, Any]:
        """Require current proof before dependent work, even on replay."""
        if effect.kind not in self.verify_writes:
            return {}
        verdict = await self._classifiers[effect.kind](self, effect)
        if verdict.status != "applied":
            raise AwaitingEvidence()
        return verdict.identity or {}

    async def effect(
        self,
        key: str,
        kind: str,
        target: str,
        write: Callable[[], Awaitable[Mapping[str, Any]]],
    ) -> Mapping[str, Any]:
        """Journal one HMC write: intent, then the write, then its outcome (ADR 0195)."""
        if not _EFFECT_KEY.fullmatch(key) or not _EFFECT_KIND.fullmatch(kind):
            raise ValueError(f"effect key {key!r} or kind {kind!r} is malformed")
        if len(target) > _MAX_TARGET:
            raise ValueError(f"effect target exceeds {_MAX_TARGET} characters")
        recorded = self._effects.get(key)
        if (
            self.inline
            and recorded
            and (kind, target) != (recorded.kind, recorded.target)
        ):
            raise AwaitingEvidence()
        if recorded is not None and recorded.status == "applied":
            await self._verify(recorded)
            return self._effects[key].identity or {}
        repeat = key in self._repeatable
        if recorded is not None and recorded.status != "not_applied" and not repeat:
            raise HMCValidationError(
                f"effect {key} is {recorded.status}; it must be reconciled first"
            )
        if recorded is None and len(self._effects) >= store.MAX_EFFECTS:
            raise OperationFailed(
                f"effect_limit: an operation records at most {store.MAX_EFFECTS} effects"
            )
        with store.session() as conn, store.write_transaction(conn):
            store.record_intent(conn, self.operation_id, key, kind, target)
        self._effects[key] = EffectRecord(key, kind, target, "intended", None)
        self._repeatable.discard(key)
        try:
            with self.observe_write(self._effects[key]):
                identity = _check_identity(await write())
            # A successful return can prove submission. A recovered intent cannot.
            proof = await self._verify(
                dataclasses.replace(self._effects[key], identity=identity)
            )
            if proof:
                identity = _check_identity({**identity, **proof})
        except AwaitingEvidence as pause:
            self._settle(
                key,
                "uncertain",
                _check_identity(pause.identity) if pause.identity else None,
            )
            raise
        except EffectNotApplied as exc:
            if repeat:
                # A refused repeat proves nothing about the write it repeats.
                self._settle(key, "uncertain", None)
                raise OperationFailed(
                    f"the outcome of the earlier {key} is still unknown; resume to check "
                    f"again, or abandon. The repeat did not apply: {exc}"
                ) from exc
            self._settle(key, "not_applied", None)
            raise
        except BaseException:
            self._settle(key, "uncertain", None)
            raise
        self._settle(key, "applied", identity)
        return identity

    async def reconcile(self) -> tuple[str, ...]:
        """Classify every open effect by its live check; return what stays open."""
        warnings = []
        for effect in list(self._effects.values()):
            if effect.status not in _OPEN and not (
                self.inline and effect.status == "not_applied"
            ):
                continue
            warning = await self._classify(effect)
            if warning is not None:
                warnings.append(warning)
        return tuple(warnings)

    async def _classify(self, effect: EffectRecord) -> str | None:
        classifier = self._classifiers.get(effect.kind)
        if classifier is None:
            return (
                f"effect {effect.key} ({effect.kind}) has no live check; inspect "
                f"{effect.target}, then abandon"
            )
        try:
            verdict = await classifier(self, effect)
            identity = (
                None
                if verdict.status != "applied"
                else _check_identity(verdict.identity or {})
            )
        except Exception as exc:
            if self.inline and not _execution_error(exc):
                raise
            return _warning(
                _failure(exc),
                f"effect {effect.key} live check failed (",
                "); retry resume",
            )
        if self.inline and verdict.status != "applied" and not verdict.retry_read:
            if verdict.identity is not None:
                self._settle(effect.key, "uncertain", _check_identity(verdict.identity))
            return _warning(
                verdict.reason or "verify the original write", f"effect {effect.key}: "
            )
        if verdict.status == "needs_attention":
            reason = verdict.reason or "live state does not match the record"
            return _warning(reason, f"effect {effect.key}: ")
        if verdict.status == "not_applied" and verdict.this_run_only:
            self._repeatable.add(effect.key)
            return None
        self._settle(effect.key, verdict.status, identity)
        return None
