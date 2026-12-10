"""Profile boundaries keep timing validation in its original position (issue 2159)."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from hmcpctl.cli import app
from hmcpctl.cli_commands.lpar import profiles as lpar_cli
from hmcpctl.cli_commands.systems import profiles as system_cli
from hmcpctl.operations.systems.profiles import SystemProfilePair
from hmcpctl.server_tools.lpar import profiles as lpar_tools
from hmcpctl.server_tools.systems import profiles as system_tools

BAD_TIMEOUT = "timeout_seconds must be greater than or equal to 0"
BAD_POLL = "poll_interval must be greater than 0"
PAIR = SystemProfilePair(partition="member", profile="contained")


@pytest.fixture
def hmc(monkeypatch):
    client = AsyncMock()

    def run(fn, **_):
        return asyncio.run(fn(client))

    for module in (system_tools, lpar_tools, system_cli, lpar_cli):
        monkeypatch.setattr(module, "with_client", run)
    return client


def _system_calls():
    return {
        "list": lambda **kw: system_tools.hmc_list_system_profiles("s", **kw),
        "create": lambda **kw: system_tools.hmc_create_system_profile(
            "s", "n", [PAIR], exclusive_writer_window=True, **kw
        ),
        "update": lambda **kw: system_tools.hmc_update_system_profile(
            "s", "n", new_name="m", exclusive_writer_window=True, **kw
        ),
        "activate": lambda **kw: system_tools.hmc_activate_system_profile(
            "s", "n", exclusive_writer_window=True, **kw
        ),
    }


def _lpar_calls(window=True):
    return {
        "save": lambda **kw: lpar_tools.hmc_save_current_partition_profile(
            "l", "n", system_name_or_uuid="s", exclusive_writer_window=window, **kw
        ),
        "default": lambda **kw: lpar_tools.hmc_set_default_partition_profile(
            "l", "p", system_name_or_uuid="s", exclusive_writer_window=window, **kw
        ),
        "vios-save": lambda **kw: lpar_tools.hmc_save_current_vios_partition_profile(
            "s", "v", "n", exclusive_writer_window=window, **kw
        ),
        "vios-default": lambda **kw: lpar_tools.hmc_set_default_vios_partition_profile(
            "s", "v", "p", exclusive_writer_window=window, **kw
        ),
    }


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({"timeout_seconds": -1}, BAD_TIMEOUT),
        ({"poll_interval": 0}, BAD_POLL),
        ({"timeout_seconds": -1, "poll_interval": 0}, BAD_TIMEOUT),
    ],
)
@pytest.mark.parametrize("name", [*_system_calls(), *_lpar_calls()])
def test_invalid_timing_is_refused_before_any_hmc_call(hmc, name, kwargs, message):
    call = {**_system_calls(), **_lpar_calls()}[name]
    with pytest.raises(ValueError, match=message):
        call(**kwargs)
    assert hmc.mock_calls == []


@pytest.mark.parametrize("name", list(_lpar_calls()))
def test_missing_writer_window_outranks_invalid_timing(hmc, name):
    with pytest.raises(PermissionError, match="exclusive_writer_window"):
        _lpar_calls(window=False)[name](timeout_seconds=-1, poll_interval=0)
    assert hmc.mock_calls == []


def test_save_name_and_overwrite_checks_outrank_invalid_timing(hmc):
    with pytest.raises(ValueError, match="profile name must be nonblank"):
        lpar_tools.hmc_save_current_partition_profile(
            "l",
            " ",
            system_name_or_uuid="s",
            exclusive_writer_window=True,
            timeout_seconds=-1,
        )
    assert hmc.mock_calls == []


@pytest.mark.parametrize(
    "kwargs,error,message",
    [
        ({"action": "bogus"}, ValueError, "unknown system-profile action"),
        ({"continue_on_error": "yes"}, TypeError, "continue_on_error must be boolean"),
        (
            {"action": "validate", "continue_on_error": True},
            ValueError,
            "validation-only cannot continue activation",
        ),
    ],
)
def test_activation_input_checks_outrank_invalid_timing(hmc, kwargs, error, message):
    with pytest.raises(error, match=message):
        _system_calls()["activate"](timeout_seconds=-1, **kwargs)
    assert hmc.mock_calls == []


@pytest.mark.parametrize(
    "argv,message",
    [
        (["systems", "profile-list", "s"], BAD_TIMEOUT),
        (
            [
                "systems",
                "profile-create",
                "s",
                "n",
                "--member",
                '{"partition":"p","profile":"q"}',
                "--exclusive-writer-window",
            ],
            BAD_TIMEOUT,
        ),
        (
            ["systems", "profile-activate", "s", "n", "--exclusive-writer-window"],
            BAD_TIMEOUT,
        ),
        (
            [
                "lpars",
                "save-current-profile",
                "s",
                "l",
                "n",
                "--exclusive-writer-window",
            ],
            BAD_TIMEOUT,
        ),
        (
            [
                "lpars",
                "set-default-profile",
                "s",
                "l",
                "p",
                "--exclusive-writer-window",
            ],
            BAD_TIMEOUT,
        ),
    ],
)
def test_cli_invalid_timing_reaches_no_hmc_call(hmc, argv, message):
    result = CliRunner().invoke(app, [*argv, "--timeout-seconds", "-1"])
    assert result.exit_code != 0
    assert message in str(result.exception) or message in result.output
    assert hmc.mock_calls == []
