"""Presentation-neutral Cluster, SSP, and logical-unit operations."""

from __future__ import annotations

from typing import Any

from hmcpctl.client.core import HMCClient

from ...jobs import (
    DeviceType,
    LuType,
    PollSchedule,
    validate_logical_unit_types,
    wait_for_submitted_job,
)

__all__ = ["create_logical_unit", "delete_logical_unit"]


async def create_logical_unit(
    hmc: HMCClient,
    cluster_uuid: str,
    lu_name: str,
    lu_size_gib: int,
    lu_type: LuType,
    device_type: DeviceType,
    *,
    cloned_from: str | None = None,
    polling: PollSchedule | None = None,
) -> dict[str, Any] | None:
    """Submit logical-unit creation and optionally poll its job.

    With polling=None, return the raw submission entry, which may be None.
    With a PollSchedule, return the latest raw polling entry (or None after an
    empty read). A timeout can return a nonterminal entry. Waiting does not
    guarantee success: callers must inspect terminal status and error details.

    Invalid logical-unit or device types raise ValueError. When polling, a
    submission without a usable job handle raises HMCError.
    Submission and polling HMC errors propagate.
    """
    validate_logical_unit_types(lu_type, device_type)
    job = await hmc.create_logical_unit(
        cluster_uuid,
        lu_name,
        lu_size_gib,
        lu_type=lu_type,
        device_type=device_type,
        cloned_from=cloned_from,
    )
    return await wait_for_submitted_job(hmc, job, polling)


async def delete_logical_unit(
    hmc: HMCClient,
    cluster_uuid: str,
    lu_udid: str,
    *,
    polling: PollSchedule | None = None,
) -> dict[str, Any] | None:
    """Submit logical-unit deletion and optionally poll its job.

    With polling=None, return the raw submission entry, which may be None.
    With a PollSchedule, return the latest raw polling entry (or None after an
    empty read). A timeout can return a nonterminal entry. Waiting does not
    guarantee success: callers must inspect terminal status and error details.

    When polling, a submission without a usable job handle raises HMCError.
    Submission and polling HMC errors propagate.
    """
    job = await hmc.delete_logical_unit(cluster_uuid, lu_udid)
    return await wait_for_submitted_job(hmc, job, polling)
