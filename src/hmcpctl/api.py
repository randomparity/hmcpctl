"""Supported connection, inventory, job and lifecycle API for reusable Python consumers."""

from hmcpctl._api_installation import (
    PowerSubmission,
    capture_lpar_console_by_selector,
    power_off_lpar,
    power_on_lpar,
    set_lpar_boot_order,
)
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
from hmcpctl._api_lifecycle import (
    DeletedLpar,
    LparPcieWorkflowResult,
    ProcessorPoolObservation,
    ProcessorSharingObservation,
    ResourceChange,
    VerificationStatus,
    create_lpar,
    delete_lpar,
    set_lpar_memory,
    set_lpar_ownership_description,
    set_lpar_processors,
)
from hmcpctl._api_media import (
    delete_optical_media,
    mount_optical_media,
    unmount_optical_media,
    upload_iso,
)
from hmcpctl._api_network import (
    AdapterResult,
    NetworkAdapterIdentity,
    NetworkCreationVerification,
    add_network_adapter,
    assign_sriov_logical_port,
    unassign_sriov_logical_port,
)
from hmcpctl._api_profiles import (
    JobHandle,
    ProfileSaveResult,
    save_current_partition_profile,
)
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
from hmcpctl._api_storage_mutations import (
    StorageMutationResult,
    create_virtual_disk,
    delete_virtual_disk,
    detach_storage_mapping,
    map_storage,
)
from hmcpctl.client.core import HMCClient, TLSVerificationDisabledWarning
from hmcpctl.config import ConfigError, HMCConfig
from hmcpctl.documents.adapters import ClientNetworkAdapterSpec
from hmcpctl.documents.boot import BootMode
from hmcpctl.documents.lpar import (
    Keylock,
    LparReportingSettings,
    LparResources,
    LparSettings,
    PartitionType,
    SharingMode,
)
from hmcpctl.documents.lpar_affinity_group import AffinityGroupID
from hmcpctl.documents.lpar_creation_memory import ExpansionFactor, LparCreationMemory
from hmcpctl.documents.lpar_io import (
    LparPhysicalIO,
    ProfileIoSlot,
    SriovLogicalPortAssignment,
)
from hmcpctl.documents.lpar_memory_layout import LparMemoryLayout
from hmcpctl.documents.lpar_security_policy import LparSecurityPolicy
from hmcpctl.documents.lpar_serial import VirtualSerialAdapter
from hmcpctl.documents.lpar_start import LparStartSettings
from hmcpctl.documents.lpar_vscsi import VirtualScsiClientAdapter
from hmcpctl.documents.lpar_vtpm import LparVtpmSettings
from hmcpctl.documents.storage import StorageKind
from hmcpctl.errors import (
    HMCCLIError,
    HMCError,
    HMCOperationError,
    HMCTLSFingerprintError,
    HMCTransportError,
    HMCValidationError,
    LparUpdateError,
)
from hmcpctl.jobs import (
    JobOutcome,
    Netboot,
    PollSchedule,
    PowerOffOperation,
    PowerOnActivation,
    PowerOnKeylock,
    PowerOnOperationType,
)
from hmcpctl.operations.inventory.capacity import CapacitySummary
from hmcpctl.operations.logical.holds import HoldRefused
from hmcpctl.operations.lpar.assignments import (
    DedicatedPcieAssignment,
    LparPcieAssignments,
    VnicAssignment,
)
from hmcpctl.operations.lpar.creation.core import LparCreation
from hmcpctl.operations.lpar.processor_pool import InsufficientPoolCapacityError
from hmcpctl.operations.lpar.profiles.sync import ChangeLivesIn, ChangeLocation
from hmcpctl.operations.lpar.workflow_contract import WorkflowStep
from hmcpctl.operations.partition_state import PartitionState
from hmcpctl.operations.storage.iso_upload import StorageUploadResult
from hmcpctl.operations.storage.optical import OpticalMedia
from hmcpctl.operations.systems.fleet import UnreadableSystem
from hmcpctl.operations.virtualization.pcie import (
    CapabilityState,
    InventoryResult,
    InventorySelector,
    PcieAssignmentPartialError,
    PcieAssignmentUnavailableError,
    ResourceKind,
    SriovAdapter,
    SriovLogicalPort,
    SriovLogicalPortCapabilityError,
    SriovLogicalPortChangeResult,
    SriovLogicalPortPartialError,
    SriovLogicalPortSnapshot,
)
from hmcpctl.operations.virtualization.vnic import VnicBackingSelector
from hmcpctl.resource_identity import ResourceNotFoundError
from hmcpctl.ssh.console import (
    ConsoleCapture,
    ConsoleHeldError,
    ConsoleHoldLostError,
    StopReason,
)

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
    "create_lpar",
    "set_lpar_ownership_description",
    "delete_lpar",
    "set_lpar_processors",
    "set_lpar_memory",
    "add_network_adapter",
    "assign_sriov_logical_port",
    "unassign_sriov_logical_port",
    "map_storage",
    "detach_storage_mapping",
    "create_virtual_disk",
    "delete_virtual_disk",
    "save_current_partition_profile",
    "upload_iso",
    "mount_optical_media",
    "unmount_optical_media",
    "delete_optical_media",
    "set_lpar_boot_order",
    "power_on_lpar",
    "power_off_lpar",
    "capture_lpar_console_by_selector",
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
    "LparCreation",
    "LparResources",
    "LparSettings",
    "LparPhysicalIO",
    "ProfileIoSlot",
    "SriovLogicalPortAssignment",
    "LparReportingSettings",
    "LparVtpmSettings",
    "LparSecurityPolicy",
    "LparMemoryLayout",
    "VirtualSerialAdapter",
    "LparCreationMemory",
    "LparStartSettings",
    "VirtualScsiClientAdapter",
    "LparPcieAssignments",
    "DedicatedPcieAssignment",
    "VnicAssignment",
    "VnicBackingSelector",
    "LparPcieWorkflowResult",
    "WorkflowStep",
    "DeletedLpar",
    "ResourceChange",
    "ChangeLocation",
    "ProcessorSharingObservation",
    "ProcessorPoolObservation",
    "ClientNetworkAdapterSpec",
    "AdapterResult",
    "NetworkCreationVerification",
    "NetworkAdapterIdentity",
    "SriovLogicalPortChangeResult",
    "SriovLogicalPortSnapshot",
    "StorageMutationResult",
    "JobHandle",
    "ProfileSaveResult",
    "StorageUploadResult",
    "PowerSubmission",
    "PowerOnActivation",
    "ConsoleCapture",
    "CapabilityState",
    "ResourceKind",
    "PartitionState",
    "PartitionType",
    "Keylock",
    "SharingMode",
    "ChangeLivesIn",
    "VerificationStatus",
    "StorageKind",
    "BootMode",
    "PowerOnKeylock",
    "PowerOnOperationType",
    "PowerOffOperation",
    "StopReason",
    "Netboot",
    "AffinityGroupID",
    "ExpansionFactor",
    "HMCTLSFingerprintError",
    "HMCValidationError",
    "HMCCLIError",
    "ResourceNotFoundError",
    "HoldRefused",
    "HMCOperationError",
    "LparUpdateError",
    "InsufficientPoolCapacityError",
    "PcieAssignmentUnavailableError",
    "PcieAssignmentPartialError",
    "SriovLogicalPortCapabilityError",
    "SriovLogicalPortPartialError",
    "ConsoleHeldError",
    "ConsoleHoldLostError",
]
