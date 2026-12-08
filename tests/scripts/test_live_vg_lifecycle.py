"""Named vg-lifecycle selection uses the private runner and dispatches only ST0+42."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import live_vg_lifecycle
from live_test import runner


def test_private_lifecycle_selection(monkeypatch, tmp_path):
    destination = str(tmp_path / "test-results-vg-lifecycle.json")
    calls = []
    monkeypatch.setattr(
        runner, "_run_from_arguments", lambda args: calls.append(args) or 0
    )
    assert live_vg_lifecycle.main(["--results-file", destination]) == 0
    assert calls == [["--group", "vg-lifecycle", "--results-file", destination]]
    assert runner._parse_arguments(calls[0]).group == "vg-lifecycle"
    assert runner._selected_tasks(None, "vg-lifecycle") == [0, 42]


def test_programmatic_subtask_cannot_override_named_window(tmp_path):
    with pytest.raises(ValueError, match="no subtask override"):
        runner._prepare_selection(20, "vg-lifecycle", str(tmp_path / "private.json"))
