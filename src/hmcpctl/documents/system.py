from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ..xmlutil import escapes_string_arguments
from .common import document_envelope

POWER_OFF_POLICIES = (0, 1)
POWER_ON_LPAR_START_POLICIES = ("autostart", "userinit", "autorecovery")
MEM_MIRRORING_MODES = ("none", "sys_firmware_only")
PowerOffPolicy = Literal[0, 1]
PowerOnLparStartPolicy = Literal["autostart", "userinit", "autorecovery"]
MemoryMirroringMode = Literal["none", "sys_firmware_only"]


@dataclass(frozen=True, slots=True)
class ManagedSystemPatch:
    """Managed-system fields to modify; omitted (None) fields are not included.

    The HMC merges the supplied fields with the existing system configuration.

    Attributes:
        new_name: Rename the managed system.
        power_off_policy: Power-off policy; 1 powers the system off after all
            partitions shut down, 0 leaves it powered on.
        power_on_lpar_start_policy: LPAR auto-start policy on system power-on:
            'autostart', 'userinit', or 'autorecovery'.
        pend_mem_region_size: Pending memory region size (MiB).
        requested_num_sys_huge_pages: Number of huge memory pages to allocate.
        mem_mirroring_mode: Memory mirroring mode: 'none' or 'sys_firmware_only'.
    """

    new_name: str | None = None
    power_off_policy: PowerOffPolicy | None = None
    power_on_lpar_start_policy: PowerOnLparStartPolicy | None = None
    pend_mem_region_size: int | None = None
    requested_num_sys_huge_pages: int | None = None
    mem_mirroring_mode: MemoryMirroringMode | None = None


@escapes_string_arguments
def build_managed_system_document(patch: ManagedSystemPatch) -> str:
    """Build a ManagedSystem document for POST (modify)."""
    if (
        patch.power_off_policy is not None
        and patch.power_off_policy not in POWER_OFF_POLICIES
    ):
        raise ValueError(
            f"power_off_policy must be one of {POWER_OFF_POLICIES}, got "
            f"{patch.power_off_policy!r}"
        )
    if (
        patch.power_on_lpar_start_policy is not None
        and patch.power_on_lpar_start_policy not in POWER_ON_LPAR_START_POLICIES
    ):
        raise ValueError(
            f"power_on_lpar_start_policy must be one of "
            f"{POWER_ON_LPAR_START_POLICIES}, got {patch.power_on_lpar_start_policy!r}"
        )
    if (
        patch.mem_mirroring_mode is not None
        and patch.mem_mirroring_mode not in MEM_MIRRORING_MODES
    ):
        raise ValueError(
            f"mem_mirroring_mode must be one of {MEM_MIRRORING_MODES}, got "
            f"{patch.mem_mirroring_mode!r}"
        )

    body_parts = ["  <Metadata><Atom/></Metadata>"]

    mem_fields = [
        patch.mem_mirroring_mode,
        patch.pend_mem_region_size,
        patch.requested_num_sys_huge_pages,
    ]
    if any(v is not None for v in mem_fields):
        mem_parts = [
            '  <SystemMemoryConfiguration kb="CUD" kxe="false">',
            "    <Metadata><Atom/></Metadata>",
        ]
        if patch.mem_mirroring_mode is not None:
            mem_parts.append(
                f'    <MemoryMirroringMode kb="CUD" kxe="false">{patch.mem_mirroring_mode}</MemoryMirroringMode>'
            )
        if patch.pend_mem_region_size is not None:
            mem_parts.append(
                f'    <PendingMemoryRegionSize kb="CUD" kxe="false">{patch.pend_mem_region_size}</PendingMemoryRegionSize>'
            )
        if patch.requested_num_sys_huge_pages is not None:
            mem_parts.append(
                f'    <RequestedHugeSystemMemoryPages kb="CUD" kxe="false">'
                f"{patch.requested_num_sys_huge_pages}</RequestedHugeSystemMemoryPages>"
            )
        mem_parts.append("  </SystemMemoryConfiguration>")
        body_parts.append("\n".join(mem_parts))

    if patch.new_name is not None:
        body_parts.append(
            f'  <SystemName kb="CUD" kxe="false">{patch.new_name}</SystemName>'
        )
    if patch.power_off_policy is not None:
        body_parts.append(
            f'  <PowerOffPolicy kb="CUD" kxe="false">{patch.power_off_policy}</PowerOffPolicy>'
        )
    if patch.power_on_lpar_start_policy is not None:
        body_parts.append(
            f'  <PowerOnLparStartPolicy kb="CUD" kxe="false">{patch.power_on_lpar_start_policy}</PowerOnLparStartPolicy>'
        )

    body = "\n".join(body_parts)
    return document_envelope("ManagedSystem", body)


# Virtual adapters (children of LogicalPartition)
#
# Field names taken from IBM's HmcRestClient reference implementation and
# the HMC REST API spec:
#   VirtualSCSIClientAdapter          -> AdapterType, RemoteLogicalPartitionID,
#                                        RemoteSlotNumber, VirtualSlotNumber
#   VirtualFibreChannelClientAdapter  -> AdapterType, ConnectingPartitionID,
#                                        ConnectingVirtualSlotNumber, VirtualSlotNumber
#   ClientNetworkAdapter              -> VirtualSlotNumber, MACAddress, PortVLANID,
#                                        TaggedVLANSupported, VirtualSwitchID
