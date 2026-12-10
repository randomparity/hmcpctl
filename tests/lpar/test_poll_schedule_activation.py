"""PollSchedule at the activation, power-off, decommission and VIOS power boundaries."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from hmcpctl import cli
from hmcpctl.cli_commands.lpar import lifecycle as cli_lifecycle
from hmcpctl.cli_commands.vios import core as cli_vios
from hmcpctl.errors import HMCError
from hmcpctl.jobs import PollSchedule
from hmcpctl.operations.lpar import activation
from hmcpctl.operations.vios.core import power_vios
from hmcpctl.server_tools.lpar import lifecycle as server_lpars
from hmcpctl.server_tools.vios import core as server_vios

RUNNER = CliRunner()
LPAR_UUID = "00000000-0000-0000-0000-000000000002"
VIOS_UUID = "00000000-0000-0000-0000-000000000003"


def _clients(monkeypatch, hmc=None, fail=None):
    @asynccontextmanager
    async def factory(_profile=None):
        if fail is not None:
            raise fail
        yield hmc or AsyncMock()

    monkeypatch.setattr("hmcpctl._app.client_from_env", factory)


def _server_calls(monkeypatch, module, name, result):
    operation = AsyncMock(return_value=result)
    monkeypatch.setattr(module, name, operation)
    return operation


def test_power_on_tool_rejects_invalid_timing_before_any_client(monkeypatch):
    _clients(monkeypatch, fail=HMCError("no client"))
    operation = _server_calls(monkeypatch, server_lpars, "power_on_lpar", None)
    with pytest.raises(ValueError, match="timeout_seconds"):
        server_lpars.hmc_power_on_lpar(
            lpar_name_or_uuid=LPAR_UUID, wait=True, timeout_seconds=-1
        )
    operation.assert_not_awaited()


def test_power_on_tool_netboot_validates_timing_without_wait(monkeypatch):
    _clients(monkeypatch)
    operation = _server_calls(monkeypatch, server_lpars, "power_on_lpar", None)
    with pytest.raises(ValueError, match="poll_interval"):
        server_lpars.hmc_power_on_lpar(
            lpar_name_or_uuid=LPAR_UUID, operation_type="netboot", poll_interval=0
        )
    operation.assert_not_awaited()


def test_power_on_tool_without_wait_skips_timing_validation(monkeypatch):
    _clients(monkeypatch)
    operation = _server_calls(monkeypatch, server_lpars, "power_on_lpar", None)
    server_lpars.hmc_power_on_lpar(
        lpar_name_or_uuid=LPAR_UUID, timeout_seconds=-1, poll_interval=0
    )
    assert operation.await_args.kwargs["polling"] is None


def test_power_on_tool_passes_the_schedule(monkeypatch):
    _clients(monkeypatch)
    operation = _server_calls(monkeypatch, server_lpars, "power_on_lpar", None)
    server_lpars.hmc_power_on_lpar(
        lpar_name_or_uuid=LPAR_UUID, wait=True, timeout_seconds=40, poll_interval=2
    )
    assert operation.await_args.kwargs["polling"] == PollSchedule(40, 2)
    assert operation.await_args.kwargs["wait"] is True


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("hmc_power_off_lpar", {}),
        ("hmc_dump_restart_lpar", {"allow_dump_restart": True}),
    ],
)
def test_power_off_tools_report_client_errors_before_timing(monkeypatch, tool, extra):
    _clients(monkeypatch, fail=HMCError("no client"))
    with pytest.raises(HMCError, match="no client"):
        getattr(server_lpars, tool)(
            lpar_name_or_uuid=LPAR_UUID, wait=True, timeout_seconds=-1, **extra
        )


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("hmc_power_off_lpar", {}),
        ("hmc_dump_restart_lpar", {"allow_dump_restart": True}),
    ],
)
def test_power_off_tools_schedule_only_when_waiting(monkeypatch, tool, extra):
    _clients(monkeypatch)
    operation = _server_calls(
        monkeypatch, server_lpars, "power_off_lpar", AsyncMock(job=None)
    )
    getattr(server_lpars, tool)(
        lpar_name_or_uuid=LPAR_UUID, timeout_seconds=-1, poll_interval=0, **extra
    )
    assert operation.await_args.kwargs["polling"] is None
    getattr(server_lpars, tool)(
        lpar_name_or_uuid=LPAR_UUID,
        wait=True,
        timeout_seconds=9,
        poll_interval=3,
        **extra,
    )
    assert operation.await_args.kwargs["polling"] == PollSchedule(9, 3)
    with pytest.raises(ValueError, match="poll_interval"):
        getattr(server_lpars, tool)(
            lpar_name_or_uuid=LPAR_UUID, wait=True, poll_interval=0, **extra
        )
    assert operation.await_count == 2


@pytest.mark.parametrize("tool", ["hmc_power_on_vios", "hmc_power_off_vios"])
def test_vios_power_tools(monkeypatch, tool):
    _clients(monkeypatch, fail=HMCError("no client"))
    with pytest.raises(HMCError, match="no client"):
        getattr(server_vios, tool)(VIOS_UUID, wait=True, timeout_seconds=-1)
    _clients(monkeypatch)
    operation = _server_calls(monkeypatch, server_vios, "power_vios", None)
    getattr(server_vios, tool)(VIOS_UUID, timeout_seconds=-1)
    assert operation.await_args.kwargs["polling"] is None
    getattr(server_vios, tool)(VIOS_UUID, wait=True, timeout_seconds=8, poll_interval=4)
    assert operation.await_args.kwargs["polling"] == PollSchedule(8, 4)
    with pytest.raises(ValueError, match="timeout_seconds"):
        getattr(server_vios, tool)(VIOS_UUID, wait=True, timeout_seconds=-1)
    assert operation.await_count == 2


@pytest.mark.asyncio
async def test_power_vios_waits_with_the_schedule():
    hmc = AsyncMock()
    hmc.find_vios_by_name.return_value = {"UUID": VIOS_UUID}
    hmc.power_on_vios.return_value = {"Resource": {"JobID": "j1"}}
    hmc.wait_for_job_entry.return_value = {"Resource": {"Status": "COMPLETED_OK"}}
    await power_vios(hmc, VIOS_UUID, power_on=True, polling=PollSchedule(12, 3))
    assert hmc.wait_for_job_entry.await_args.args[1:] == (12, 3)
    hmc.wait_for_job_entry.reset_mock()
    await power_vios(hmc, VIOS_UUID, power_on=True)
    hmc.wait_for_job_entry.assert_not_awaited()


@pytest.mark.asyncio
async def test_power_off_lpar_polls_only_with_a_schedule(monkeypatch):
    monkeypatch.setattr(
        activation, "_resolve_power_target", AsyncMock(return_value=LPAR_UUID)
    )
    hmc = AsyncMock()
    hmc.get_quick_property.return_value = "running"
    hmc.submit_job.return_value = {"Resource": {"JobID": "j1"}}
    hmc.wait_for_job_entry.return_value = {"Resource": {"Status": "COMPLETED_OK"}}
    await activation.power_off_lpar(hmc, LPAR_UUID)
    hmc.wait_for_job_entry.assert_not_awaited()
    await activation.power_off_lpar(hmc, LPAR_UUID, polling=PollSchedule(20, 4))
    assert hmc.wait_for_job_entry.await_args.args[1:] == (20, 4)


def test_cli_power_off_rejects_invalid_timing_before_any_client(monkeypatch):
    operation = AsyncMock()
    monkeypatch.setattr(cli_lifecycle, "power_off_lpar", operation)
    result = RUNNER.invoke(
        cli.app, ["lpars", "power-off", LPAR_UUID, "--yes", "--wait", "--timeout", "-1"]
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ValueError)
    operation.assert_not_awaited()


def test_cli_power_off_without_wait_passes_no_schedule(monkeypatch):
    monkeypatch.setattr(
        cli_lifecycle, "with_client", lambda fn: asyncio.run(fn(AsyncMock()))
    )
    operation = AsyncMock(return_value=AsyncMock(lpar_uuid="u", job=None, warnings=()))
    monkeypatch.setattr(cli_lifecycle, "power_off_lpar", operation)
    RUNNER.invoke(
        cli.app, ["lpars", "power-off", LPAR_UUID, "--yes", "--timeout", "-1"]
    )
    assert operation.await_args.kwargs["polling"] is None
    RUNNER.invoke(
        cli.app,
        [
            "lpars",
            "power-off",
            LPAR_UUID,
            "--yes",
            "--wait",
            "--timeout",
            "7",
            "--interval",
            "2",
        ],
    )
    assert operation.await_args.kwargs["polling"] == PollSchedule(7, 2)


@pytest.mark.parametrize("command", ["power-on", "power-off"])
def test_cli_vios_power_rejects_invalid_timing_before_any_client(monkeypatch, command):
    operation = AsyncMock()
    monkeypatch.setattr(cli_vios, "power_vios", operation)
    result = RUNNER.invoke(
        cli.app, ["vios", command, VIOS_UUID, "--yes", "--wait", "--interval", "0"]
    )
    assert result.exit_code != 0
    assert isinstance(result.exception, ValueError)
    operation.assert_not_awaited()


def test_cli_power_on_rejects_invalid_timing_when_waiting(monkeypatch):
    operation = AsyncMock()
    monkeypatch.setattr(cli_lifecycle, "power_on_lpar", operation)
    result = RUNNER.invoke(
        cli.app,
        ["lpars", "power-on", LPAR_UUID, "--yes", "--wait", "--timeout", "-1"],
    )
    assert isinstance(result.exception, ValueError)
    operation.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_preview_rejects_invalid_timing_before_any_read():
    from hmcpctl.operations.lpar.decommission import operation

    hmc = AsyncMock()
    arguments = {
        **operation.DEFAULT_ARGUMENTS,
        "system_name_or_uuid": "s",
        "lpar_name_or_uuid": "l",
        "timeout_seconds": -1,
    }
    with pytest.raises(ValueError, match="timeout_seconds"):
        await operation.preview_target(hmc, arguments)
    assert hmc.mock_calls == []
