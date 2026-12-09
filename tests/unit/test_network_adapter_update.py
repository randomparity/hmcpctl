"""Strict running-client request policy, distinct from creation defaults (#1824)."""

import dataclasses

import pytest

from hmcpctl.documents import adapters
from hmcpctl.xmlutil import escapes_string_arguments


def validate(**values):
    """Construction is validation: the patch owns the running-client policy."""
    return adapters.ClientNetworkAdapterPatch(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"tagged": False},
        {"tagged": True},
        {"addl_vlan_ids": []},
        {"addl_vlan_ids": [1, 4094]},
        {"addl_vlan_ids": [1], "vlan_action": "add"},
        {"addl_vlan_ids": list(range(1, 22)), "vlan_action": "remove"},
        {"qos_priority": 0},
        {"qos_priority": 7},
        {"qos_priority": "none"},
        {"vsi_manager_id": -(2**31)},
        {"vsi_type_id": 0},
        {"vsi_type_version": 2**31 - 1},
        {"remove_vsi_profile": True},
    ],
)
def test_valid_explicit_values_are_not_omitted(values):
    assert validate(**values) == adapters.ClientNetworkAdapterPatch(**values)


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"tagged": None},
        {"tagged": 0},
        {"tagged": "false"},
        {"tagged": []},
        {"addl_vlan_ids": "1,2"},
        {"addl_vlan_ids": (1, 2)},
        {"addl_vlan_ids": [True]},
        {"addl_vlan_ids": [None]},
        {"addl_vlan_ids": [0]},
        {"addl_vlan_ids": [4095]},
        {"addl_vlan_ids": [1.0]},
        {"addl_vlan_ids": [1, 1]},
        {"addl_vlan_ids": list(range(1, 22))},
        {"addl_vlan_ids": [], "vlan_action": "add"},
        {"addl_vlan_ids": [], "vlan_action": "remove"},
        {"vlan_action": "add", "qos_priority": 0},
        {"vlan_action": "remove", "qos_priority": 0},
        {"vlan_action": "merge", "addl_vlan_ids": [1]},
        {"vlan_action": None, "addl_vlan_ids": [1]},
        {"qos_priority": True},
        {"qos_priority": False},
        {"qos_priority": "0"},
        {"qos_priority": -1},
        {"qos_priority": 8},
        {"qos_priority": 1.0},
        {"vsi_manager_id": True},
        {"vsi_type_id": "none"},
        {"vsi_type_version": 2**31},
        {"vsi_manager_id": -(2**31) - 1},
        {"remove_vsi_profile": 1},
        {"remove_vsi_profile": "true"},
        {"remove_vsi_profile": True, "vsi_manager_id": 0},
        {"remove_vsi_profile": True, "vsi_type_id": 0},
        {"remove_vsi_profile": True, "vsi_type_version": 0},
    ],
)
def test_invalid_update_requests_refuse(values):
    with pytest.raises(ValueError):
        validate(**values)


def test_validation_does_not_mutate_the_callers_vlan_list():
    values = [4094, 1]
    validate(addl_vlan_ids=values)
    assert values == [4094, 1]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"tagged": 0}, "tagged must be a boolean or omitted"),
        ({"remove_vsi_profile": 1}, "remove_vsi_profile must be a boolean"),
        (
            {"vlan_action": "merge", "addl_vlan_ids": [1]},
            "vlan_action must be replace, add or remove",
        ),
        (
            {"vlan_action": "add", "qos_priority": 0},
            "vlan_action requires explicit addl_vlan_ids",
        ),
        ({"addl_vlan_ids": "1,2"}, "addl_vlan_ids must be a list of integer VLAN IDs"),
        ({"addl_vlan_ids": [0]}, "addl_vlan_ids must be an integer from 1 to 4094"),
        ({"addl_vlan_ids": [1, 1]}, "addl_vlan_ids must not contain duplicates"),
        (
            {"addl_vlan_ids": list(range(1, 22))},
            "the resulting VLAN set must contain at most twenty IDs",
        ),
        (
            {"addl_vlan_ids": [], "vlan_action": "add"},
            "VLAN add/remove requires a nonempty list",
        ),
        ({"qos_priority": 8}, "qos_priority must be an integer from 0 to 7"),
        (
            {"vsi_type_id": 2**31},
            f"vsi_type_id must be an integer from {-(2**31)} to {2**31 - 1}",
        ),
        (
            {"remove_vsi_profile": True, "vsi_type_id": 0},
            "VSI profile removal cannot be combined with numeric VSI settings",
        ),
        ({}, "select at least one network adapter update setting"),
    ],
)
def test_patch_messages_are_exact(values, message):
    with pytest.raises(ValueError) as caught:
        validate(**values)
    assert str(caught.value) == message


def test_patch_and_spec_are_frozen_slotted_value_types():
    patch = adapters.ClientNetworkAdapterPatch(tagged=True)
    spec = adapters.ClientNetworkAdapterSpec(port_vlan_id=1)
    for value in (patch, spec):
        assert not hasattr(value, "__dict__")
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.tagged = False  # type: ignore[misc]


@pytest.mark.parametrize(
    ("values", "message"),
    [
        (
            {"tagged": False, "addl_vlan_ids": [1]},
            "nonempty addl_vlan_ids requires tagged=True",
        ),
        (
            {"allowed_os_mac_addrs": ["xyz"]},
            "allowed_os_mac_addrs must be all, none, or one to four 12-hex MAC addresses",
        ),
        ({"qos_priority": 9}, "qos_priority must be an integer from 0 to 7"),
        (
            {"mac_address": "02:00"},
            (
                "mac_address '02:00' must be 12 hexadecimal digits with "
                "no separators, for example 020000000001"
            ),
        ),
    ],
)
def test_spec_validation_messages_are_exact(values, message):
    with pytest.raises(ValueError) as caught:
        adapters.ClientNetworkAdapterSpec(port_vlan_id=1, **values)
    assert str(caught.value) == message


@escapes_string_arguments
def _echo(value):
    return repr(value)


def test_escaping_still_reaches_string_and_list_fields_of_both_dataclasses():
    spec = adapters.ClientNetworkAdapterSpec(
        port_vlan_id=1,
        tagged=True,
        mac_address="020000000001",
        addl_vlan_ids=[5],
        allowed_os_mac_addrs=["020000000002"],
        qos_priority="none",
    )
    patch = adapters.ClientNetworkAdapterPatch(addl_vlan_ids=[5], qos_priority="none")
    assert _echo(spec) == repr(spec)
    assert _echo(patch) == repr(patch)
    # The list-typed fields are what the escaper can traverse; a tuple would raise.
    with pytest.raises(TypeError):
        _echo((1, 2))


def test_escaping_runs_before_dataclass_validation():
    """Escaped form reaches __post_init__, so a hostile string never validates."""
    spec = adapters.ClientNetworkAdapterSpec(port_vlan_id=1)
    object.__setattr__(spec, "mac_address", "a'b")
    with pytest.raises(ValueError, match=r"a&apos;b"):
        _echo(spec)
