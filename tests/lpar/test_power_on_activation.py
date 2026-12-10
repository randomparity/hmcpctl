"""PowerOnActivation validates at construction; the wait schedule is validated before submission."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock

import pytest

from hmcpctl.jobs import Netboot, PollSchedule, PowerOnActivation, power_on_lpar_job
from hmcpctl.operations.lpar.activation import submit_power_on_lpar

LPAR_UUID = "00000000-0000-0000-0000-000000000002"
PROFILE_UUID = "00000000-0000-0000-0000-0000000000aa"
NETBOOT = Netboot(
    adapter_mac="aa:bb:cc:dd:ee:ff",
    ip_address="192.0.2.10",
    server_ip_address="192.0.2.1",
    gateway="192.0.2.254",
    subnet_mask="255.255.255.0",
)


def test_defaults_match_the_historical_job_document():
    assert PowerOnActivation() == PowerOnActivation(boot_mode="norm")
    assert power_on_lpar_job(PowerOnActivation()) == power_on_lpar_job()


def test_activation_is_frozen():
    with pytest.raises(FrozenInstanceError):
        PowerOnActivation().boot_mode = "sms"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"boot_mode": "warp"}, "PowerOn boot mode must be one of"),
        ({"operation_type": "bogus"}, "PowerOn operation type must be one of"),
        ({"keylock": "normal"}, "PowerOn keylock must be one of: manual, norm"),
        (
            {"operation_type": "netboot"},
            "PowerOn netboot requires partition_profile_uuid",
        ),
        (
            {"operation_type": "netboot", "partition_profile_uuid": "not-a-uuid"},
            "PowerOn netboot requires a valid partition_profile_uuid",
        ),
        (
            {"operation_type": "netboot", "partition_profile_uuid": PROFILE_UUID},
            "PowerOn netboot requires netboot with adapter_mac",
        ),
        (
            {
                "operation_type": "netboot",
                "partition_profile_uuid": PROFILE_UUID,
                "netboot": NETBOOT,
                "keylock": "norm",
            },
            "PowerOn netboot requires default boot mode and no keylock",
        ),
        (
            {"netboot": NETBOOT},
            "PowerOn netboot coordinates require operation_type=netboot",
        ),
    ],
)
def test_construction_refuses_invalid_combinations(kwargs, message):
    with pytest.raises(ValueError, match=message):
        PowerOnActivation(**kwargs)


def test_replace_revalidates():
    activation = PowerOnActivation(
        operation_type="netboot", partition_profile_uuid=PROFILE_UUID, netboot=NETBOOT
    )
    with pytest.raises(ValueError, match="valid partition_profile_uuid"):
        replace(activation, partition_profile_uuid="not-a-uuid")


def _target(monkeypatch):
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.activation._resolve_power_target",
        AsyncMock(return_value=LPAR_UUID),
    )


def test_invalid_wait_timing_never_builds_a_schedule():
    with pytest.raises(ValueError, match="timeout_seconds"):
        PollSchedule(-1, 5)
    assert PollSchedule.from_wait(False, -1, 0) is None


@pytest.mark.asyncio
async def test_submit_waits_with_the_supplied_schedule(monkeypatch):
    _target(monkeypatch)
    hmc = AsyncMock()
    hmc.get_quick_property.return_value = "not activated"
    hmc.submit_job.return_value = {"Resource": {"JobID": "job-1"}}
    hmc.wait_for_job_entry.return_value = {"Resource": {"Status": "COMPLETED_OK"}}
    await submit_power_on_lpar(hmc, LPAR_UUID, wait=True, polling=PollSchedule(30, 2))
    assert hmc.wait_for_job_entry.await_args.args[1:] == (30, 2)


@pytest.mark.asyncio
async def test_submit_without_wait_does_not_poll(monkeypatch):
    _target(monkeypatch)
    hmc = AsyncMock()
    hmc.get_quick_property.return_value = "not activated"
    hmc.submit_job.return_value = {"Resource": {"JobID": "job-1"}}
    await submit_power_on_lpar(hmc, LPAR_UUID, polling=PollSchedule(30, 2))
    hmc.wait_for_job_entry.assert_not_awaited()
