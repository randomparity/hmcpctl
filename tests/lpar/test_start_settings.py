"""Creation-only boot/start values preserve omission and reject ambiguous input."""

import subprocess
import sys
from typing import get_args

import pytest
from pydantic import TypeAdapter, ValidationError

from hmcpctl.documents.lpar_start import LparStartSettings

EXPECTED_BOOT_MODES = ("norm", "dd", "ds", "of", "sms")


def test_start_settings_import_does_not_load_job_requests():
    script = """
import sys
from hmcpctl.documents.lpar_start import LparStartSettings

assert "hmcpctl.jobs.requests" not in sys.modules
"""
    subprocess.run([sys.executable, "-I", "-c", script], check=True)


def test_boot_mode_vocabulary_is_owned_by_documents():
    from hmcpctl import jobs
    from hmcpctl.documents.boot import BOOT_MODES, BootMode
    from hmcpctl.jobs import requests

    assert get_args(BootMode) == EXPECTED_BOOT_MODES
    assert isinstance(BOOT_MODES, frozenset)
    assert BOOT_MODES == frozenset(EXPECTED_BOOT_MODES)
    for module in (jobs, requests):
        assert not hasattr(module, "BootMode")
        assert not hasattr(module, "BOOT_MODES")


def test_creation_boot_mode_schema_preserves_optional_enum():
    field = TypeAdapter(LparStartSettings).json_schema()["properties"]["boot_mode"]
    assert field["anyOf"] == [
        {"type": "string", "enum": list(EXPECTED_BOOT_MODES)},
        {"type": "null"},
    ]
    assert field["default"] is None
    assert LparStartSettings().pairs() == []


@pytest.mark.parametrize("value", [None, False, True])
def test_strict_create_values(value):
    settings = LparStartSettings(auto_start=value, conn_monitoring=value)
    expected = (
        []
        if value is None
        else [("auto_start", int(value)), ("conn_monitoring", int(value))]
    )
    assert settings.pairs() == expected
    assert TypeAdapter(LparStartSettings).validate_python(
        {"auto_start": value}
    ) == LparStartSettings(auto_start=value)


@pytest.mark.parametrize("mode", EXPECTED_BOOT_MODES)
def test_strict_create_values_modes(mode):
    settings = LparStartSettings(boot_mode=mode)
    assert settings.pairs() == [("boot_mode", mode)]
    settings.validate_creation("AIX/Linux")
    settings.validate_creation("Virtual IO Server")
    with pytest.raises(ValueError, match="OS400"):
        settings.validate_creation("OS400")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"auto_start": 0},
        {"auto_start": "false"},
        {"conn_monitoring": 1},
        {"boot_mode": "Normal"},
        {"power_ctrl_lpar_ids": (True,)},
        {"power_ctrl_lpar_ids": (0,)},
        {"power_ctrl_lpar_ids": ()},
        {"power_ctrl_lpar_ids": (2, 2)},
        {"power_ctrl_lpar_names": ("",)},
        {"power_ctrl_lpar_names": ("peer", "peer")},
        {"power_ctrl_lpar_names": ()},
        {"power_ctrl_lpar_ids": (2,), "power_ctrl_lpar_names": ("peer",)},
    ],
)
def test_strict_create_values_refuse(kwargs):
    with pytest.raises((ValueError, TypeError)):
        LparStartSettings(**kwargs)


@pytest.mark.parametrize(
    "kwargs", [{"auto_start": 0}, {"power_ctrl_lpar_ids": [True]}, {"unknown": 1}]
)
def test_typed_boundary_refuses_coercion(kwargs):
    with pytest.raises((ValidationError, ValueError)):
        TypeAdapter(LparStartSettings).validate_python(kwargs)


def test_names_are_exact_lookups_not_native_values():
    assert LparStartSettings(
        power_ctrl_lpar_names=('peer,"=',)
    ).power_ctrl_lpar_names == ('peer,"=',)
    assert LparStartSettings(auto_start=False).pairs() == [("auto_start", 0)]
