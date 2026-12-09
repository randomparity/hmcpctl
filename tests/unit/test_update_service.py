"""Direct contracts for update-service version and VIOS-result handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from conftest import live_fixture

from hmcpctl.jobs import PollSchedule
from hmcpctl.operations.updates.service import (
    _require_platform_update_version,
    _with_vios_stdout,
    submit_available_hmc_ptfs_query,
    update_console_software,
    update_firmware,
    update_vios,
    upgrade_vios,
)
from hmcpctl.xmlutil import parse_feed


def _console(version: str, release: str, service_pack: str) -> dict:
    return {
        "Resource": {
            "VersionInfo": {
                "Version": version,
                "Release": release,
                "ServicePackName": service_pack,
            }
        }
    }


def test_platform_update_requires_documented_console_version():
    _require_platform_update_version(_console("11", "1", "1111"))

    with pytest.raises(ValueError, match="HMC 11.1.1111"):
        _require_platform_update_version(_console("10", "2", "9999"))


def test_platform_update_reads_the_captured_nested_console_version():
    """V10R3 nests VersionInfo; the captured HMC is M1060, below the minimum."""
    console = parse_feed(live_fixture("rest-management-console")["body"])[0]

    with pytest.raises(ValueError, match="version is below the minimum"):
        _require_platform_update_version(console)


def test_vios_completed_wait_result_projects_stdout_without_mutating_payload():
    job = {
        "Resource": {
            "Status": "COMPLETED_OK",
            "Results": {
                "JobParameter": {"ParameterName": "stdOut", "ParameterValue": " ok "}
            },
        }
    }

    result = _with_vios_stdout(job, wait=True)

    assert result is not job
    assert result["stdOut"] == "ok"
    assert "stdOut" not in job


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "args"),
    [
        (update_console_software, ({"MediaType": "IBMWebsite"},)),
        (submit_available_hmc_ptfs_query, ()),
    ],
)
@pytest.mark.parametrize("length", [257, 20_000])
async def test_console_update_identifier_refused_before_submission(
    operation, args, length
):
    client = SimpleNamespace(submit_job=AsyncMock(return_value=None))
    value = "B" * length
    with pytest.raises(ValueError) as exc:
        await operation(client, value, *args)
    message = str(exc.value)
    assert "console_uuid" in message and str(length) in message
    assert "256" in message and value not in message
    client.submit_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "args", "suffix"),
    [
        (
            update_console_software,
            ({"MediaType": "IBMWebsite"},),
            "UpdateManagementConsole",
        ),
        (submit_available_hmc_ptfs_query, (), "ListManagementConsoleUpdates"),
    ],
)
async def test_console_update_unicode_boundary_preserves_job_path(
    operation, args, suffix
):
    client = SimpleNamespace(submit_job=AsyncMock(return_value=None))
    value = "\U0001f600" * 256
    await operation(client, value, *args)
    assert client.submit_job.await_count == 1
    assert client.submit_job.await_args.args[0] == (
        f"/rest/api/uom/ManagementConsole/{quote(value, safe='')}/do/{suffix}"
    )


_SCHEDULE = PollSchedule(30, 2)
_RUNNING_JOB = {"Resource": {"Status": "RUNNING"}, "link": "/rest/api/jobs/1"}
_SOURCE = {"ResourceType": "IBMWebsite"}


def _update_client():
    return SimpleNamespace(
        submit_job=AsyncMock(return_value=_RUNNING_JOB),
        submit_platform_update=AsyncMock(return_value=_RUNNING_JOB),
        get_console_info=AsyncMock(return_value=_console("11", "1", "1111")),
    )


_OPERATIONS = [
    pytest.param(
        lambda c, p: update_console_software(c, "c-1", {"MediaType": "x"}, polling=p),
        id="console",
    ),
    pytest.param(
        lambda c, p: submit_available_hmc_ptfs_query(c, "c-1", polling=p), id="ptfs"
    ),
    pytest.param(lambda c, p: update_vios(c, "v-1", _SOURCE, polling=p), id="vios"),
    pytest.param(lambda c, p: upgrade_vios(c, "v-1", _SOURCE, polling=p), id="upgrade"),
    pytest.param(lambda c, p: update_firmware(c, "s-1", {}, polling=p), id="firmware"),
]


@pytest.fixture
def waiter(monkeypatch):
    stub = AsyncMock(return_value={"Resource": {"Status": "COMPLETED_OK"}})
    base = "hmcpctl.operations.updates.service"
    monkeypatch.setattr(f"{base}.wait_for_submitted_job", stub)
    monkeypatch.setattr(f"{base}.resolve_vios_uuid", AsyncMock(return_value="v-1"))
    monkeypatch.setattr(f"{base}.resolve_system_uuid", AsyncMock(return_value="s-1"))
    for name in ("update_vios_job", "upgrade_vios_job", "platform_update_job"):
        monkeypatch.setattr(f"{base}.{name}", lambda *_a: {})
    return stub


@pytest.mark.asyncio
@pytest.mark.parametrize("call", _OPERATIONS)
async def test_update_operations_forward_the_polling_schedule(waiter, call):
    await call(_update_client(), _SCHEDULE)

    assert waiter.await_args.args[2] is _SCHEDULE


@pytest.mark.asyncio
@pytest.mark.parametrize("call", _OPERATIONS)
async def test_update_operations_without_polling_submit_only(waiter, call):
    await call(_update_client(), None)

    # PlatformUpdate returns its submission without calling the shared waiter.
    assert waiter.await_args is None or waiter.await_args.args[2] is None
