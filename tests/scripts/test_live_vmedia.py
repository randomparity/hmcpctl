"""Contract test for the vmedia arm wrapper."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS_ROOT = Path(__file__).parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_ROOT))
import live_vmedia as wrapper  # noqa: E402
from live_test import runner  # noqa: E402


@pytest.mark.parametrize("route", ["core", "repository", "boot"])
def test_dispatches_its_own_group_through_the_argument_entry_point(monkeypatch, route):
    """Not `main`: that skips the credential bootstrap and the results naming."""
    seen = []
    monkeypatch.setattr(
        runner,
        "_run_from_arguments",
        lambda argv: seen.append(argv) or 0,
    )

    assert wrapper.main([f"--{route}"]) == 0
    assert seen == [["--group", f"vmedia-{route}"]]
    assert f"vmedia-{route}" in runner.SUBTASK_GROUPS


def test_relays_the_runners_exit_status(monkeypatch):
    monkeypatch.setattr(runner, "_run_from_arguments", lambda _argv: 3)

    assert wrapper.main(["--boot"]) == 3


def test_help_explains_itself_instead_of_starting_a_run(monkeypatch, capsys):
    """A wrapper that ignored --help would mutate a managed system instead."""

    def forbidden(_argv):
        raise AssertionError("--help started a live run")

    monkeypatch.setattr(runner, "_run_from_arguments", forbidden)

    with pytest.raises(SystemExit) as exit_info:
        wrapper.main(["--help"])

    assert exit_info.value.code == 0
    assert "mutates a managed system" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [[], ["--cor"], ["--boot", "--core"], ["--boot", "--results-file", "x.json"]],
)
def test_anything_but_one_route_is_rejected_before_any_run(monkeypatch, argv):
    def forbidden(_argv):
        raise AssertionError("ran despite an unknown option")

    monkeypatch.setattr(runner, "_run_from_arguments", forbidden)

    with pytest.raises(SystemExit) as exit_info:
        wrapper.main(argv)

    assert exit_info.value.code == 2
