"""PartitionCreationSpec: the shared native creation value and its LPAR converter."""

from dataclasses import FrozenInstanceError, fields, replace
from decimal import Decimal

import pytest

from hmcpctl.config import HMCConfig
from hmcpctl.documents.lpar import (
    DEFAULT_PROFILE_NAME,
    LparReportingSettings,
    LparResources,
    LparSettings,
    PartitionCreationSpec,
)
from hmcpctl.documents.lpar_creation_memory import LparCreationMemory
from hmcpctl.documents.lpar_io import LparPhysicalIO, SriovLogicalPortAssignment
from hmcpctl.documents.lpar_memory_layout import LparMemoryLayout
from hmcpctl.documents.lpar_security_policy import LparSecurityPolicy
from hmcpctl.documents.lpar_serial import VirtualSerialAdapter
from hmcpctl.documents.lpar_start import LparStartSettings
from hmcpctl.documents.lpar_vscsi import VirtualScsiClientAdapter
from hmcpctl.documents.lpar_vtpm import LparVtpmSettings
from hmcpctl.operations.lpar.creation.core import LparCreation
from hmcpctl.ssh import lpar as native

_SHARED = {f.name for f in fields(PartitionCreationSpec)} - {
    "profile_name",
    "environment",
}


def test_spec_is_frozen_and_slotted():
    spec = PartitionCreationSpec("part-R1")
    assert not hasattr(spec, "__dict__")
    with pytest.raises(FrozenInstanceError):
        spec.name = "other"  # type: ignore[misc]


@pytest.mark.parametrize("partition_type", ["AIX/Linux", "OS400"])
def test_to_native_spec_carries_every_shared_field(partition_type):
    creation = LparCreation(
        "part-R1",
        partition_type,
        LparResources(min_memory=1024, desired_memory=2048, max_memory=4096),
        partition_id=7,
        max_virtual_slots=16,
        settings=LparSettings(),
        reporting_settings=LparReportingSettings(),
        vtpm_settings=LparVtpmSettings(),
        security_policy=LparSecurityPolicy(),
        hardware_mem_encryption=True,
        hardware_mem_expansion=False,
        memory_layout=LparMemoryLayout(),
        virtual_serial_adapters=(
            VirtualSerialAdapter(2, "client", False, remote_lpar_id=7, remote_slot=3),
        ),
        creation_memory=LparCreationMemory(),
        affinity_group_id=3,
        physical_io=LparPhysicalIO(lpar_io_pool_ids=("1",)),
        creation_sriov=(
            SriovLogicalPortAssignment(
                "default_profile", "1", "0", "2", Decimal("5.00")
            ),
        ),
        virtual_scsi_adapters=(VirtualScsiClientAdapter(3, 4, True, remote_lpar_id=2),),
        start_settings=LparStartSettings(auto_start=False),
    )
    spec = creation.to_native_spec()
    assert spec.environment == partition_type
    assert spec.profile_name == DEFAULT_PROFILE_NAME
    assert {
        name for name in _SHARED if getattr(spec, name) != getattr(creation, name)
    } == set()
    assert _SHARED <= {f.name for f in fields(LparCreation)}
    defaults = PartitionCreationSpec("x")
    unset = {n for n in _SHARED if getattr(creation, n) == getattr(defaults, n)}
    assert unset <= {
        "resources",
        "settings",
        "reporting_settings",
        "vtpm_settings",
        "security_policy",
        "memory_layout",
        "creation_memory",
    }


def test_controller_mode_profile_name_none_survives_replace():
    spec = replace(
        LparCreation("p", "AIX/Linux", LparResources()).to_native_spec(),
        profile_name=None,
    )
    assert spec.profile_name is None


@pytest.mark.asyncio
async def test_empty_feature_dataclasses_match_none_in_the_native_record(monkeypatch):
    commands = []

    async def command(_config, cmd):
        commands.append(cmd)
        return ""

    monkeypatch.setattr(native, "run_hmc_command", command)
    spec = PartitionCreationSpec("part-R1")
    config = HMCConfig.from_mapping({})
    await native.create_lpar_via_cli(config, "sys-R1", "part-R1")
    await native.create_lpar_via_cli(
        config,
        "sys-R1",
        spec.name,
        spec.environment,
        spec.resources,
        spec.max_virtual_slots,
        spec.profile_name,
        settings=spec.settings,
        reporting_settings=spec.reporting_settings,
        vtpm_settings=spec.vtpm_settings,
        security_policy=spec.security_policy,
        physical_io=spec.physical_io,
        memory_layout=spec.memory_layout,
        creation_memory=spec.creation_memory,
        start_settings=spec.start_settings,
    )
    assert len(commands) == 2
    assert commands[0] == commands[1]
