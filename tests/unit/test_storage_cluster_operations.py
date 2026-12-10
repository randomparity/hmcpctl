"""Direct contracts for cluster logical-unit operation orchestration."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hmcpctl.jobs import PollSchedule
from hmcpctl.operations.storage.cluster import create_logical_unit, delete_logical_unit


@pytest.mark.asyncio
async def test_logical_unit_operations_delegate_submission_and_waiting(monkeypatch):
    hmc = SimpleNamespace(
        create_logical_unit=AsyncMock(return_value={"UUID": "create-job"}),
        delete_logical_unit=AsyncMock(return_value={"UUID": "delete-job"}),
    )
    waited = AsyncMock(side_effect=lambda _hmc, job, *_: job)
    schedule = PollSchedule(60, 1)
    monkeypatch.setattr(
        "hmcpctl.operations.storage.cluster.wait_for_submitted_job", waited
    )

    created = await create_logical_unit(
        hmc,
        "cluster-1",
        "data",
        20,
        "THIN",
        "VirtualIO_Disk",
        cloned_from="source",
        polling=schedule,
    )
    deleted = await delete_logical_unit(hmc, "cluster-1", "lu-1")

    assert created == {"UUID": "create-job"}
    assert deleted == {"UUID": "delete-job"}
    hmc.create_logical_unit.assert_awaited_once_with(
        "cluster-1",
        "data",
        20,
        lu_type="THIN",
        device_type="VirtualIO_Disk",
        cloned_from="source",
    )
    hmc.delete_logical_unit.assert_awaited_once_with("cluster-1", "lu-1")
    assert [call.args[2] for call in waited.await_args_list] == [schedule, None]


@pytest.mark.parametrize("operation", [create_logical_unit, delete_logical_unit])
def test_logical_unit_operations_take_a_schedule_not_the_timing_triple(operation):
    parameters = inspect.signature(operation).parameters

    assert "polling" in parameters
    assert not {"wait", "timeout_seconds", "poll_interval"} & parameters.keys()
