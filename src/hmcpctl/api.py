"""Supported connection, inventory and job API for reusable Python consumers."""

from hmcpctl._api_inventory import (
    BootOrder,
    LparDescription,
    LparState,
    OwnershipEntry,
    OwnershipListing,
    PartitionProfileIdentity,
    RefcodeObservation,
    RefcodeSource,
    ResourceListing,
    ResourceSnapshot,
    fetch_capacity_report,
    get_lpar,
    get_lpar_description,
    get_lpar_state,
    get_system,
    list_lpar_ownership,
    list_lpar_refcodes,
    list_lpars,
    list_systems,
    list_vios,
    read_lpar_boot_order,
)
from hmcpctl._api_jobs import get_job, wait_for_job
from hmcpctl._api_sriov import list_sriov_adapters, list_sriov_logical_ports
from hmcpctl._api_storage import (
    OpticalMapping,
    VirtualDiskIdentity,
    VirtualSwitch,
    VolumeGroup,
    list_optical_mappings,
    list_optical_media,
    list_virtual_switches,
    list_volume_groups,
)
from hmcpctl.client.core import HMCClient, TLSVerificationDisabledWarning
from hmcpctl.config import ConfigError, HMCConfig
from hmcpctl.errors import (
    HMCCLIError,
    HMCError,
    HMCTLSFingerprintError,
    HMCTransportError,
    HMCValidationError,
)
from hmcpctl.jobs import JobOutcome, PollSchedule
from hmcpctl.operations.inventory.capacity import CapacitySummary
from hmcpctl.operations.logical.holds import HoldRefused
from hmcpctl.operations.partition_state import PartitionState
from hmcpctl.operations.storage.optical import OpticalMedia
from hmcpctl.operations.systems.fleet import UnreadableSystem
from hmcpctl.operations.virtualization.pcie import (
    CapabilityState,
    InventoryResult,
    InventorySelector,
    ResourceKind,
    SriovAdapter,
    SriovLogicalPort,
)
from hmcpctl.resource_identity import ResourceNotFoundError

__all__ = [  # noqa: RUF022 - retain ADR 0118 order, then operations, models and errors
    "HMCClient",
    "HMCConfig",
    "ConfigError",
    "HMCError",
    "HMCTransportError",
    "TLSVerificationDisabledWarning",
    "list_systems",
    "get_system",
    "fetch_capacity_report",
    "list_lpars",
    "get_lpar",
    "get_lpar_state",
    "list_lpar_ownership",
    "list_vios",
    "get_lpar_description",
    "list_lpar_refcodes",
    "read_lpar_boot_order",
    "list_volume_groups",
    "list_optical_media",
    "list_optical_mappings",
    "list_virtual_switches",
    "list_sriov_adapters",
    "list_sriov_logical_ports",
    "get_job",
    "wait_for_job",
    "InventorySelector",
    "InventoryResult",
    "SriovAdapter",
    "SriovLogicalPort",
    "VirtualDiskIdentity",
    "VolumeGroup",
    "OpticalMedia",
    "OpticalMapping",
    "VirtualSwitch",
    "ResourceSnapshot",
    "PartitionProfileIdentity",
    "ResourceListing",
    "OwnershipEntry",
    "OwnershipListing",
    "RefcodeSource",
    "RefcodeObservation",
    "LparState",
    "LparDescription",
    "BootOrder",
    "CapacitySummary",
    "UnreadableSystem",
    "JobOutcome",
    "PollSchedule",
    "CapabilityState",
    "ResourceKind",
    "PartitionState",
    "HMCTLSFingerprintError",
    "HMCValidationError",
    "HMCCLIError",
    "ResourceNotFoundError",
    "HoldRefused",
]
