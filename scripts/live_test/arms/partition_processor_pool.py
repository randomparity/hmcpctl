"""ST76 moves one owned inactive LPAR to a configured non-default pool and back."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from fastmcp import Client

from hmcpctl.client.core import HMCClient
from hmcpctl.documents.lpar import LparResources
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.processor_pool import (
    InsufficientPoolCapacityError,
    prepare_pool_assignment,
)
from hmcpctl.operations.systems.processor_pools import list_shared_processor_pools

from ..observation import Assertion
from ..results import field
from . import lpar_config as fixture

if TYPE_CHECKING:
    from ..runner import RunState

GROUP = "partition-processor-pool"
SUBTASK = 76


async def _move(
    client: Client, state: RunState, run: fixture._Run, pool_id: int
) -> bool:
    if (
        await fixture._lpar_state(client, state, run) != fixture._NOT_ACTIVATED
        or await fixture._token_of(client, state, run, run.uuid or "") != run.token
    ):
        raise ValueError(
            "Pool fixture must be inactive and carry this run's ownership token"
        )
    status, result = await state.call(
        client,
        "hmc_dlpar_proc",
        lpar_name_or_uuid=run.uuid,
        system_name_or_uuid=run.system,
        resources={"shared_processor_pool": pool_id},
    )
    evidence = field(result, "pool_assignment") if status == "PASS" else None
    held = (
        status == "PASS"
        and field(result, "workflow_completed") is True
        and isinstance(evidence, dict)
        and evidence.get("target_pool_id") == pool_id
        and all(
            evidence.get(key) == "matched"
            for key in ("configured", "current", "membership")
        )
        and evidence.get("running") == "unavailable"
        and evidence.get("saved_profile") in ("matched", "mismatched")
    )
    state.record(
        SUBTASK, "pool move independent readback", "PASS" if held else "FAIL", result
    )
    assert state.checkpoint is not None
    state.checkpoint()
    return held


async def _admitted_target(
    hmc: HMCClient, system: str, partition: str, target_ids: list[int]
) -> int:
    for pool_id in target_ids:
        try:
            await prepare_pool_assignment(
                hmc, system, partition, LparResources(shared_processor_pool=pool_id)
            )
        except InsufficientPoolCapacityError:
            continue
        return pool_id
    raise InsufficientPoolCapacityError(
        "No configured non-default pool has sufficient headroom"
    )


async def exercise_partition_processor_pool(client: Client, state: RunState) -> None:
    """Require the named opt-in and demonstrate admission for both legs before moving."""
    if state.group != GROUP or state.hmc_config is None or state.checkpoint is None:
        state.skip(
            SUBTASK,
            GROUP,
            "requires named group, HMC configuration and durable checkpoint",
        )
        return
    baseline = await fixture._read_pools(client, state, state.config.system_name)
    if baseline is None or fixture.scratch_partitions(baseline[0].names):
        state.skip(SUBTASK, GROUP, "baseline unavailable or existing scratch partition")
        return
    suffix = uuid.uuid4().hex[:8]
    run = fixture._Run(
        state.config.system_name,
        fixture.NAME_PREFIX + suffix,
        fixture.TOKEN_PREFIX + suffix,
        baseline[1],
        subtask=SUBTASK,
    )
    outward = restored = False
    try:
        async with HMCClient(state.hmc_config) as hmc:
            listing = await list_shared_processor_pools(hmc, run.system)
            targets = [
                pool
                for pool in listing.pools
                if pool.pool_id and pool.maximum_processing_units
            ]
            if not targets:
                state.skip(
                    SUBTASK,
                    GROUP,
                    "no configured non-default processor pool with capacity",
                )
                return
            state.record(
                SUBTASK,
                "pool fixture intent",
                "PASS",
                {"name": run.name, "baseline": fixture._pools_data(baseline[0])},
            )
            state.checkpoint()
            run.create_attempted = True
            created = await fixture._create_inactive_fixture(
                hmc, run, LparResources(**fixture.RESOURCES)
            )
            fixture._accept_inactive_fixture(run, created, label="Pool assignment")
            state.checkpoint()
            assert run.uuid is not None
            initial = await prepare_pool_assignment(
                hmc,
                listing.system_uuid,
                run.uuid,
                LparResources(shared_processor_pool=0),
            )
            if initial.source.pool_id != 0:
                raise ValueError(
                    "Fresh partition is outside the default processor pool"
                )
            target_id = await _admitted_target(
                hmc, listing.system_uuid, run.uuid, [pool.pool_id for pool in targets]
            )
        outward = await _move(client, state, run, target_id)
        if outward:
            restored = await _move(client, state, run, 0)
    except (HMCError, ValueError, PermissionError) as error:
        state.record(SUBTASK, "pool assignment fixture", "FAIL", str(error))
    finally:
        if run.create_attempted:
            await fixture._teardown(client, state, run, inactive_only=True)
    same = await fixture._compare(client, state, run, baseline[0])
    state.record_verified(
        SUBTASK,
        "hmc_dlpar_proc (processor pool assignment)",
        operation="lpar.dlpar_proc",
        scenario="st76-partition-processor-pool",
        assertions=[
            Assertion("configured-target-membership", outward),
            Assertion("original-pool-restored", restored),
        ],
        data={"runtime_verification": "unavailable", "profile_observation": "separate"},
        cleanup="passed" if run.deleted and same else "failed",
    )
    state.checkpoint()
