"""ViosCreation is the narrow, frozen input to create_vios."""

import dataclasses
from unittest.mock import AsyncMock

import pytest

from hmcpctl.documents.lpar import LparResources, PartitionCreationSpec
from hmcpctl.documents.lpar_start import LparStartSettings
from hmcpctl.operations.vios import core
from hmcpctl.operations.vios.core import ViosCreation

RESOURCES = LparResources(desired_memory=1024, desired_procs=1, dedicated=True)
LPAR_ONLY = {
    "partition_id",
    "keylock",
    "settings",
    "reporting_settings",
    "physical_io",
    "creation_sriov",
    "virtual_scsi_adapters",
    "caller_token",
    "stamp_policy",
    "apply_profile",
    "partition_type",
}


def test_vios_creation_is_frozen_slotted_and_vios_only():
    creation = ViosCreation("vios-R1", RESOURCES)
    names = {field.name for field in dataclasses.fields(ViosCreation)}
    assert not names & LPAR_ONLY
    assert not hasattr(creation, "__dict__")
    with pytest.raises(dataclasses.FrozenInstanceError):
        creation.name = "other"  # type: ignore[misc]


def test_to_native_spec_is_the_virtual_io_server_spec():
    start = LparStartSettings(auto_start=True)
    creation = ViosCreation(
        "vios-R1", RESOURCES, max_virtual_slots=8, start_settings=start
    )
    assert creation.to_native_spec() == PartitionCreationSpec(
        "vios-R1",
        "Virtual IO Server",
        RESOURCES,
        max_virtual_slots=8,
        start_settings=start,
    )


@pytest.mark.asyncio
async def test_create_vios_rejects_the_loose_parameter_form():
    with pytest.raises(TypeError):
        await core.create_vios(AsyncMock(), "system", "vios-R1", RESOURCES)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_wrong_typed_field_keeps_its_type_error():
    creation = ViosCreation("vios-R1", RESOURCES, start_settings={"x": 1})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="start_settings must be LparStartSettings"):
        await core.create_vios(AsyncMock(), "system", creation)
