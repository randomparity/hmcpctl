"""The owned pool move requires a fresh guard and complete independent evidence."""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test.arms import partition_processor_pool as arm


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["other", "owned"])
async def test_never_moves_active_or_wrong_owner(monkeypatch, token):
    run = SimpleNamespace(system="system", uuid="lpar", token="owned")
    state = SimpleNamespace(call=AsyncMock())
    observed = "running" if token == "owned" else arm.fixture._NOT_ACTIVATED
    monkeypatch.setattr(arm.fixture, "_lpar_state", AsyncMock(return_value=observed))
    monkeypatch.setattr(arm.fixture, "_token_of", AsyncMock(return_value=token))
    with pytest.raises(ValueError, match="inactive"):
        await arm._move(None, state, run, 1)
    state.call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("membership", ["matched", "mismatched", "unavailable"])
@pytest.mark.parametrize("saved", ["matched", "mismatched", "unavailable"])
async def test_leg_requires_membership_even_when_tool_claims_success(
    monkeypatch, membership, saved
):
    run = SimpleNamespace(system="system", uuid="lpar", token="owned")
    evidence = {
        "target_pool_id": 1,
        "configured": "matched",
        "current": "matched",
        "membership": membership,
        "saved_profile": saved,
        "running": "unavailable",
    }
    state = SimpleNamespace(
        call=AsyncMock(
            return_value=(
                "PASS",
                {"workflow_completed": True, "pool_assignment": evidence},
            )
        ),
        record=Mock(),
        checkpoint=Mock(),
    )
    monkeypatch.setattr(
        arm.fixture, "_lpar_state", AsyncMock(return_value=arm.fixture._NOT_ACTIVATED)
    )
    monkeypatch.setattr(arm.fixture, "_token_of", AsyncMock(return_value="owned"))
    assert await arm._move(None, state, run, 1) == (
        membership == "matched" and saved != "unavailable"
    )
    state.checkpoint.assert_called_once()


@pytest.mark.asyncio
async def test_selects_second_pool_when_first_capacity_is_exhausted(monkeypatch):
    admitted = AsyncMock(
        side_effect=[arm.InsufficientPoolCapacityError("full"), object()]
    )
    monkeypatch.setattr(arm, "prepare_pool_assignment", admitted)
    assert await arm._admitted_target(None, "system", "partition", [2, 4]) == 4
    assert [
        call.args[-1].shared_processor_pool for call in admitted.await_args_list
    ] == [2, 4]


@pytest.mark.asyncio
async def test_unreadable_capacity_stops_candidate_search(monkeypatch):
    admitted = AsyncMock(side_effect=ValueError("unreadable inventory"))
    monkeypatch.setattr(arm, "prepare_pool_assignment", admitted)
    with pytest.raises(ValueError, match="unreadable inventory"):
        await arm._admitted_target(None, "system", "partition", [2, 4])
    admitted.assert_awaited_once()
