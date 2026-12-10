"""Library-facing result contracts for the curated operations in ADR 0442."""

from typing import get_args, get_origin, get_type_hints, is_typeddict

import pytest
from pydantic import JsonValue

from hmcpctl.operations.inventory.composite import processor_figures
from hmcpctl.operations.lpar.accelerator import set_lpar_accelerator_qos
from hmcpctl.operations.lpar.boot_order import read_lpar_boot_order
from hmcpctl.operations.lpar.memory.current import change_lpar_memory
from hmcpctl.operations.lpar.memory.move import move_lpar_memory
from hmcpctl.operations.lpar.memory.statistics import reset_lpar_memory_statistics
from hmcpctl.operations.lpar.processors.current import change_lpar_processors
from hmcpctl.operations.lpar.processors.move import move_lpar_processors
from hmcpctl.operations.lpar.sharing import apply_sharing_change
from hmcpctl.operations.metrics.pcm import (
    fetch_metric_data,
    get_pcm_preferences,
    set_pcm_preferences,
)
from hmcpctl.operations.templates.core import deploy_partition_template

_CHANGE = "UUID outcome workflow_completed before after expected submission_error change_location warnings"
_MOVE = "outcome workflow_completed submission_error source destination"
_PREFERENCES = (
    "LongTermMonitorEnabled ShortTermMonitorEnabled AggregationEnabled ComputeLTMEnabled "
    "EnergyMonitorEnabled EnergyMonitoringCapable"
)


@pytest.mark.parametrize(
    ("operation", "required", "optional"),
    [
        (change_lpar_memory, _CHANGE, ""),
        (change_lpar_processors, _CHANGE, ""),
        (move_lpar_memory, _MOVE + " quantity_mib", ""),
        (move_lpar_processors, _MOVE + " move", ""),
        (get_pcm_preferences, "", _PREFERENCES),
        (set_pcm_preferences, "", _PREFERENCES),
        (deploy_partition_template, "job ownership_stamped warnings", ""),
        (
            processor_figures,
            "current_proc_units desired_proc_units desired_vcpus has_dedicated_processors",
            "",
        ),
        (
            read_lpar_boot_order,
            "lpar_uuid lpar_name pending_boot_string boot_device_list last_booted_device_string",
            "",
        ),
        (
            apply_sharing_change,
            (
                "UUID Resource change_location completion_scope outcome workflow_completed submission_status "
                "configuration_verification runtime_verification before after expected submission_error read_error warnings"
            ),
            "pool_assignment",
        ),
        (
            set_lpar_accelerator_qos,
            (
                "UUID requested_qos submission submission_error before after observation_error outcome "
                "workflow_completed completion_scope effective_runtime profile_persistence restart_required warnings"
            ),
            "",
        ),
        (
            reset_lpar_memory_statistics,
            (
                "system_uuid system_name lpar_uuid lpar_name partition_id partition_kind request native_completion "
                "native_output submission_error before_statistics after_statistics after_error identity_preserved "
                "workflow_completed reset_verification"
            ),
            "",
        ),
    ],
)
def test_curated_envelope_keys(operation, required, optional):
    result = get_type_hints(operation)["return"]
    assert is_typeddict(result)
    assert result.__required_keys__ == set(required.split())
    assert result.__optional_keys__ == set(optional.split())
    assert set(get_type_hints(result)) == set(required.split() + optional.split())


def test_metric_document_has_open_string_keys_and_json_values():
    result = get_type_hints(fetch_metric_data)["return"]
    assert get_origin(result) is dict
    key, value = get_args(result)
    assert key is str
    assert value is JsonValue


def test_preference_values_include_empty_xml_text():
    from typing import Literal

    fields = get_type_hints(get_type_hints(get_pcm_preferences)["return"])
    assert set(fields.values()) == {bool | Literal[""]}
    assert (
        get_type_hints(set_pcm_preferences)["return"]
        is get_type_hints(get_pcm_preferences)["return"]
    )
