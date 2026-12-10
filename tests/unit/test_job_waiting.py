"""Tests for submitted-job waiting and terminal status handling."""

from __future__ import annotations

import dataclasses
from unittest.mock import AsyncMock

import pytest

from hmcpctl.errors import HMCError
from hmcpctl.jobs import (
    DEFAULT_POLLING,
    FAILED_JOB_STATUSES,
    SUCCESSFUL_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    PollSchedule,
    job_outcome,
    validate_wait_timing,
    wait_for_submitted_job,
)

_SUCCESSFUL_TERMINAL_STATUSES = {"COMPLETED", "COMPLETED_OK"}
_ACTIONABLE_TERMINAL_STATUSES = {
    "CANCELED_BEFORE_START",
    "CANCELED_WHILE_RUNNING",
    "COMPLETED_WITH_ERROR",
    "COMPLETED_WITH_WARNINGS",
    "FAILED_BEFORE_COMPLETION",
    "FAILED_BEFORE_COMPLETION_RETRY",
    "FAILED_TO_START",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [{"UUID": "job-1"}, None])
async def test_wait_for_submitted_job_returns_without_polling(job) -> None:
    client = AsyncMock()

    assert await wait_for_submitted_job(client, job, None) is job
    client.wait_for_job_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_for_submitted_job_forwards_identifier_link_and_timing() -> None:
    client = AsyncMock()
    client.wait_for_job_entry.return_value = {"Status": "COMPLETED"}
    job = {"Resource": {"JobID": "job-2"}, "link": "/jobs/job-2"}

    result = await wait_for_submitted_job(client, job, PollSchedule(90, 3))

    assert result == {"Status": "COMPLETED"}
    client.wait_for_job_entry.assert_awaited_once_with(
        "job-2", 90, 3, job_href="/jobs/job-2"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("link", [42, "  "])
async def test_wait_for_submitted_job_ignores_malformed_link(link) -> None:
    client = AsyncMock()
    client.wait_for_job_entry.return_value = {"Status": "COMPLETED"}

    result = await wait_for_submitted_job(
        client, {"UUID": "job-2", "link": link}, PollSchedule(90, 3)
    )

    assert result == {"Status": "COMPLETED"}
    client.wait_for_job_entry.assert_awaited_once_with("job-2", 90, 3, job_href=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [None, {"UUID": 42}, {}, {"link": "  "}])
async def test_wait_for_submitted_job_rejects_unpollable_response(job) -> None:
    client = AsyncMock()

    with pytest.raises(HMCError, match="Cannot wait for the submitted HMC job"):
        await wait_for_submitted_job(client, job, PollSchedule(30, 2))
    client.wait_for_job_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_wait_for_submitted_job_propagates_poll_error() -> None:
    client = AsyncMock()
    client.wait_for_job_entry.side_effect = TimeoutError("timed out")

    with pytest.raises(TimeoutError, match="timed out"):
        await wait_for_submitted_job(client, {"UUID": "job-3"}, PollSchedule(30, 2))


def test_poll_schedule_is_frozen_and_slotted() -> None:
    schedule = PollSchedule(30, 2)

    assert not hasattr(schedule, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        schedule.timeout_seconds = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    ("timeout_seconds", "poll_interval"), [(-1, 5), (30, 0), (30, -1), (-1, 0)]
)
def test_poll_schedule_rejects_invalid_timing_with_validator_wording(
    timeout_seconds, poll_interval
) -> None:
    with pytest.raises(ValueError) as expected:
        validate_wait_timing(True, timeout_seconds, poll_interval)

    with pytest.raises(ValueError) as direct:
        PollSchedule(timeout_seconds, poll_interval)
    with pytest.raises(ValueError) as via_from_wait:
        PollSchedule.from_wait(True, timeout_seconds, poll_interval)

    assert str(direct.value) == str(expected.value)
    assert str(via_from_wait.value) == str(expected.value)


@pytest.mark.parametrize("timeout_seconds", [0, 30])
def test_poll_schedule_accepts_zero_timeout_and_positive_interval(
    timeout_seconds,
) -> None:
    assert PollSchedule(timeout_seconds, 1).timeout_seconds == timeout_seconds


def test_from_wait_false_skips_validation() -> None:
    assert PollSchedule.from_wait(False, -5, 0) is None


def test_from_wait_true_returns_schedule() -> None:
    assert PollSchedule.from_wait(True, 90, 3) == PollSchedule(90, 3)


def test_terminal_job_statuses_are_exhaustively_partitioned() -> None:
    assert SUCCESSFUL_JOB_STATUSES == _SUCCESSFUL_TERMINAL_STATUSES
    assert FAILED_JOB_STATUSES == _ACTIONABLE_TERMINAL_STATUSES
    assert SUCCESSFUL_JOB_STATUSES.isdisjoint(FAILED_JOB_STATUSES)
    assert SUCCESSFUL_JOB_STATUSES | FAILED_JOB_STATUSES == TERMINAL_JOB_STATUSES


@pytest.mark.parametrize("status", sorted(_ACTIONABLE_TERMINAL_STATUSES))
def test_job_outcome_marks_every_actionable_terminal_status_as_error(status) -> None:
    outcome = job_outcome("job-id", {"Resource": {"Status": status}})

    assert outcome.timed_out is False
    assert outcome.error == f"Job ended with status {status}"


@pytest.mark.parametrize("status", ["EXCEPTION", "FAILED"])
def test_job_outcome_does_not_treat_undocumented_statuses_as_terminal(status) -> None:
    """The HMC documents none of these (016-job-status.md:16-27; #1202)."""
    outcome = job_outcome("job-id", {"Resource": {"Status": status}})

    assert outcome.timed_out is True
    assert outcome.error is None


def test_default_polling_keeps_the_documented_schedule() -> None:
    assert DEFAULT_POLLING == PollSchedule(300, 5)
