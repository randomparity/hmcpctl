"""Owned shared processor pool round trip and independent recovery."""

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import pytest

from hmcpctl.operations.systems.processor_pools import SharedProcessorPool

POOL = "abcdef00-0000-0000-0000-000000000002"
OTHER = "abcdef00-0000-0000-0000-000000000003"


def slot():
    return SharedProcessorPool(
        POOL,
        2,
        "SharedPool02",
        False,
        0.0,
        0.0,
        0.0,
        0.0,
        None,
    )


def test_admission_is_positive_nondefault_zero_placeholder():
    from live_test.arms.processor_pool import eligible

    initial = slot()
    assert eligible(initial)
    for candidate in [
        replace(initial, pool_id=0),
        replace(initial, configured=True),
        replace(initial, name="other"),
        replace(initial, maximum_processing_units=None),
        replace(initial, pending_reserved_processing_units=1),
        replace(initial, assigned_partition_uuids=("member",)),
    ]:
        assert not eligible(candidate)


def test_recovery_requires_a_private_baseline_and_checks_current_independently():
    import asyncio
    from dataclasses import asdict
    from unittest.mock import AsyncMock

    from live_test.arms import processor_pool as arm
    from live_test.recovery.common import StateUnreadable

    with pytest.raises(ValueError, match="baseline"):
        arm.recovery_input({"results": []})
    pool = slot()
    system = "abcdef00-0000-0000-0000-000000000011"
    baseline = arm.baseline_data(system, pool)
    call = AsyncMock(
        return_value=("PASS", {"system_uuid": system, "pool": asdict(pool)})
    )
    assert asyncio.run(arm.recover(call, baseline)) == []
    changed = asdict(replace(pool, reserved_processing_units=0.05))
    call.return_value = ("PASS", {"system_uuid": system, "pool": changed})
    assert len(asyncio.run(arm.recover(call, baseline))) == 1
    respelled = asdict(replace(pool, uuid=POOL.upper()))
    call.return_value = ("PASS", {"system_uuid": system.upper(), "pool": respelled})
    assert asyncio.run(arm.recover(call, baseline)) == []
    different = asdict(replace(pool, uuid=OTHER))
    call.return_value = ("PASS", {"system_uuid": system, "pool": different})
    assert len(asyncio.run(arm.recover(call, baseline))) == 1
    for foreign in (OTHER, "malformed", None):
        call.return_value = ("PASS", {"system_uuid": foreign, "pool": asdict(pool)})
        with pytest.raises(StateUnreadable):
            asyncio.run(arm.recover(call, baseline))
    call.return_value = ("FAIL", None)
    with pytest.raises(StateUnreadable):
        asyncio.run(arm.recover(call, baseline))


@pytest.mark.parametrize(
    "changes,submitted,refusal",
    [
        (({}, {}, {}), 2, None),
        (({"uuid": POOL.upper()},) * 3, 2, None),
        (({"uuid": OTHER}, {}, {}), 0, "changed after its baseline"),
        (({"maximum_processing_units": 1.0}, {}, {}), 0, "changed after its baseline"),
        (({}, {"uuid": OTHER}, {}), 1, "change unconfirmed"),
        (({}, {}, {"uuid": OTHER}), 2, "restoration differs"),
        (({}, {}, {"maximum_processing_units": 1.0}), 2, "restoration differs"),
    ],
)
def test_round_trip_checkpoints_then_changes_and_restores(
    monkeypatch, changes, submitted, refusal
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from live_test.arms import processor_pool as arm

    original = slot()
    capacity = SimpleNamespace(member_count=0, available=1)
    state = SimpleNamespace(
        config=SimpleNamespace(system_name="system"), checkpoint=Mock(), record=Mock()
    )
    config = object()
    hmc = SimpleNamespace(config=config)
    listing = SimpleNamespace(system_uuid="sys", pools=(original,))
    monkeypatch.setattr(
        arm, "list_shared_processor_pools", AsyncMock(return_value=listing)
    )
    monkeypatch.setattr(arm, "capacity_evidence", AsyncMock(return_value=capacity))
    monkeypatch.setattr(arm, "uuid4", lambda: SimpleNamespace(hex="abcd1234"))
    observed = original
    reads = iter(changes)

    async def get(*args):
        return SimpleNamespace(pool=replace(observed, **next(reads)))

    monkeypatch.setattr(arm, "get_shared_processor_pool", get)

    async def submit(_client, tool, **kwargs):
        nonlocal observed
        state.checkpoint.assert_called_once()
        assert tool == "hmc_update_shared_processor_pool"
        assert kwargs["pool"] == original.pool_id
        observed = replace(
            original,
            name=kwargs["new_name"],
            maximum_processing_units=float(kwargs["maximum_units"]),
            reserved_processing_units=float(kwargs["reserved_units"]),
            pending_reserved_processing_units=float(kwargs["reserved_units"]),
        )
        return "PASS", {
            "outcome": "verified",
            "route": "chhwres",
            "if_match": "not-applicable",
        }

    state.call = AsyncMock(side_effect=submit)
    state.record_verified = Mock()
    if refusal:
        with pytest.raises(ValueError, match=refusal):
            asyncio.run(arm._round_trip(object(), hmc, state))
        state.record_verified.assert_not_called()
    else:
        asyncio.run(arm._round_trip(object(), hmc, state))
        assert observed == original
        state.record_verified.assert_called_once()
    assert state.call.await_count == submitted
