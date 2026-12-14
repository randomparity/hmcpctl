"""Caller-driven workflow admission and recovery."""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3

import pytest

from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.store import OperationRefused

_REQUEST = engine.OperationRequest("test", "agent", "<default>", "test.hmc", "id", {})


async def _done(ctx):
    return engine.BodyResult("completed")


def test_lookup_missing():
    root = store.state_dir()
    with pytest.raises(OperationRefused, match="invalid_request_id"):
        engine.lookup(dataclasses.replace(_REQUEST, request_id="?"))
    with pytest.raises(OperationRefused, match="store_lost"):
        engine.lookup(_REQUEST)
    assert not root.exists()
    root.mkdir(mode=0o700, parents=True)
    (root / store.SENTINEL_NAME).touch(mode=0o600)
    with pytest.raises(OperationRefused, match="store_lost"):
        engine.lookup(_REQUEST)
    assert not (root / store.DB_NAME).exists()


@pytest.mark.parametrize("fault", ["sentinel", "schema", "corrupt", "missing"])
def test_lookup_unusable(fault):
    with store.session() as conn:
        if fault == "schema":
            conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    root = store.state_dir()
    db = root / store.DB_NAME
    sentinel = root / store.SENTINEL_NAME
    if fault == "sentinel":
        sentinel.write_text("wrong")
    if fault == "corrupt":
        db.write_bytes(b"invalid sqlite database")
    if fault == "missing":
        sentinel.rename(root / "saved")
    before = db.read_bytes()
    with pytest.raises(OperationRefused, match="store_corrupt"):
        engine.lookup(_REQUEST)
    assert db.read_bytes() == before
    assert not (root / store.LOCK_NAME).exists()


def test_lookup_binding_and_pruned():
    record = engine.submit(_REQUEST, _done)
    assert engine.lookup(_REQUEST) == record
    for changed, reason in [
        ({"host": "other"}, "connection_mismatch"),
        ({"connection": "other"}, "connection_mismatch"),
        ({"tool": "other"}, "request_conflict"),
        ({"agent_id": "other"}, "not_found"),
    ]:
        with pytest.raises(OperationRefused, match=reason):
            engine.lookup(dataclasses.replace(_REQUEST, **changed))
    with store.session() as conn:
        conn.execute("DELETE FROM operations")
    with pytest.raises(OperationRefused, match="not_found"):
        engine.lookup(_REQUEST)


async def _inline(body, original=None, continuation="none", classifiers=None):
    return await engine.run_inline(
        _REQUEST,
        body,
        classifiers=classifiers or {},
        continuation=continuation,
        admission=engine.Admission(original),
    )


@pytest.mark.asyncio
async def test_inline_cancel_and_exclusion():
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    async def body(ctx):
        await ctx.effect("key", "write", "target", blocked)
        pytest.fail("unreachable")

    caller = asyncio.create_task(_inline(body))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        record = engine.lookup(_REQUEST)
        assert record.state == "running"
        assert engine.submit(_REQUEST, _done, wait_seconds=0) == record
        with pytest.raises(OperationRefused, match="running"):
            await _inline(body, record.operation_id, "resume")
    finally:
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    stopped = engine.lookup(_REQUEST)
    assert stopped.state == "interrupted"
    assert stopped.effects[0].status == "uncertain"
    assert (
        await _inline(_done, stopped.operation_id, "abandon")
    ).outcome == "abandoned"


@pytest.mark.parametrize("failure", ["set_state", "record_outcome"])
@pytest.mark.asyncio
async def test_inline_store_failure(monkeypatch, failure):
    calls = []

    async def write():
        calls.append(True)
        return {}

    async def body(ctx):
        await ctx.effect("key", "write", "target", write)
        return engine.BodyResult("completed")

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(store, failure, unavailable)
        with pytest.raises(OperationRefused, match="store_unreadable"):
            await _inline(body)
    record = engine.lookup(_REQUEST)
    assert record.state == "running"
    result = await _inline(body, record.operation_id, "resume")
    assert result.outcome == (
        "completed" if failure == "set_state" else "needs_attention"
    )
    assert calls == [True]


@pytest.mark.asyncio
async def test_inline_defect():
    async def broken(ctx):
        raise RuntimeError("defect")

    with pytest.raises(RuntimeError, match="defect"):
        await _inline(broken)
