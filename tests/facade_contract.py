"""Staged declarations exercised in the checkout and isolated installed wheel."""

import dataclasses
import inspect
from types import UnionType
from typing import Literal, Union, get_args, get_origin

from pydantic import StrictBool, StrictInt, StrictStr

from hmcpctl import api
from hmcpctl.client.core import HMCClient, TLSVerificationDisabledWarning
from hmcpctl.config import ConfigError, HMCConfig
from hmcpctl.documents.lpar_affinity_group import AffinityGroupID
from hmcpctl.documents.lpar_creation_memory import ExpansionFactor
from hmcpctl.errors import (
    HMCCLIError,
    HMCError,
    HMCOperationError,
    HMCTLSFingerprintError,
    HMCTransportError,
    HMCValidationError,
    LparUpdateError,
)
from hmcpctl.operations.logical.engine import OperationFailed
from hmcpctl.operations.logical.holds import HoldRefused
from hmcpctl.operations.logical.store import OperationRefused
from hmcpctl.operations.lpar.processor_pool import InsufficientPoolCapacityError
from hmcpctl.operations.virtualization.pcie import (
    PcieAssignmentPartialError,
    PcieAssignmentUnavailableError,
    SriovLogicalPortCapabilityError,
    SriovLogicalPortPartialError,
)
from hmcpctl.resource_identity import ResourceNotFoundError
from hmcpctl.ssh.console import ConsoleHeldError, ConsoleHoldLostError

OPERATIONS = {
    "list_systems": (
        "(hmc: HMCClient, state: str | None = None) -> tuple[ResourceSnapshot, ...]"
    ),
    "get_system": (
        "(hmc: HMCClient, system_name_or_uuid: str) -> ResourceSnapshot | None"
    ),
    "fetch_capacity_report": ("(hmc: HMCClient) -> tuple[CapacitySummary, ...]"),
    "list_lpars": (
        "(hmc: HMCClient, system_name_or_uuid: str | None = None, state: "
        "PartitionState | None = None) -> ResourceListing"
    ),
    "get_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str "
        "| None = None) -> ResourceSnapshot | None"
    ),
    "get_lpar_state": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str "
        "| None = None) -> LparState"
    ),
    "list_lpar_ownership": (
        "(hmc: HMCClient, system_name_or_uuid: str | None = None) -> OwnershipListing"
    ),
    "list_vios": (
        "(hmc: HMCClient, system_name_or_uuid: str | None = None, state: "
        "PartitionState | None = None) -> ResourceListing"
    ),
    "get_lpar_description": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str) "
        "-> LparDescription"
    ),
    "list_lpar_refcodes": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, count: int = 1, *, "
        "system_name_or_uuid: str) -> tuple[RefcodeObservation, ...]"
    ),
    "read_lpar_boot_order": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str) "
        "-> BootOrder"
    ),
    "list_volume_groups": (
        "(hmc: HMCClient, vios_name_or_uuid: str, *, system_name_or_uuid: str "
        "| None = None) -> tuple[VolumeGroup, ...]"
    ),
    "list_optical_media": (
        "(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, *, "
        "system_name_or_uuid: str | None = None) -> tuple[OpticalMedia, ...]"
    ),
    "list_optical_mappings": (
        "(hmc: HMCClient, vios_name_or_uuid: str, lpar_name_or_uuid: str | None = None, *, "
        "system_name_or_uuid: str | None = None) -> tuple[OpticalMapping, ...]"
    ),
    "list_virtual_switches": (
        "(hmc: HMCClient, system_name_or_uuid: str) -> tuple[VirtualSwitch, ...]"
    ),
    "list_sriov_adapters": (
        "(hmc: HMCClient, system_name_or_uuid: str, adapter_id: str | None = None) "
        "-> InventoryResult[SriovAdapter]"
    ),
    "list_sriov_logical_ports": (
        "(hmc: HMCClient, system_name_or_uuid: str, adapter_id: str | None = None, "
        "physical_port_id: str | None = None, logical_port_id: str | None = None) "
        "-> InventoryResult[SriovLogicalPort]"
    ),
    "get_job": (
        "(hmc: HMCClient, job_id: str, *, job_href: str | None = None) -> JobOutcome"
    ),
    "wait_for_job": (
        "(hmc: HMCClient, job_id: str, *, job_href: str | None = None, "
        "polling_factory: Callable[[], PollSchedule] | None = None) -> "
        "JobOutcome"
    ),
    "create_lpar": (
        "(hmc: HMCClient, system_name_or_uuid: str, creation: LparCreation, "
        "assignments: LparPcieAssignments) -> LparPcieWorkflowResult"
    ),
    "set_lpar_ownership_description": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, description: str, *, "
        "system_name_or_uuid: str, ownership_override: bool = False) -> "
        "LparDescription"
    ),
    "delete_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str, "
        "ownership_override: bool = False) -> DeletedLpar"
    ),
    "set_lpar_processors": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, resources: LparResources, *, "
        "system_name_or_uuid: str | None = None, ownership_override: bool = False) "
        "-> ResourceChange"
    ),
    "set_lpar_memory": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, resources: LparResources, *, "
        "system_name_or_uuid: str | None = None, ownership_override: bool = False) "
        "-> ResourceChange"
    ),
    "add_network_adapter": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, spec: ClientNetworkAdapterSpec, *,"
        " system_name_or_uuid: str | None = None, ownership_override: bool = False) "
        "-> AdapterResult"
    ),
    "assign_sriov_logical_port": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, selector: InventorySelector, "
        "capacity_percent: Decimal, *, system_name_or_uuid: str, profile_name: str, "
        "ownership_override: bool = False) -> SriovLogicalPortChangeResult"
    ),
    "unassign_sriov_logical_port": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, selector: InventorySelector, *, "
        "system_name_or_uuid: str, profile_name: str, ownership_override: bool = "
        "False) -> SriovLogicalPortChangeResult"
    ),
    "map_storage": (
        "(hmc: HMCClient, vios_name_or_uuid: str, lpar_name_or_uuid: str, *, "
        "system_name_or_uuid: str | None = None, kind: StorageKind, storage_name: "
        "str, target: str | None = None, ownership_override: bool = False) -> "
        "StorageMutationResult"
    ),
    "detach_storage_mapping": (
        "(hmc: HMCClient, vios_name_or_uuid: str, mapping_id: str, *, "
        "system_name_or_uuid: str | None = None, ownership_override: bool = False) "
        "-> StorageMutationResult"
    ),
    "create_virtual_disk": (
        "(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, name: str, "
        "capacity_mib: int, *, system_name_or_uuid: str | None = None) -> "
        "StorageMutationResult"
    ),
    "delete_virtual_disk": (
        "(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, disk_name: str, *, "
        "system_name_or_uuid: str | None = None) -> StorageMutationResult"
    ),
    "save_current_partition_profile": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, name: str, *, system_name_or_uuid:"
        " str, exclusive_writer_window: bool = False, phase: Literal['submit', "
        "'verify'] = 'submit', job: JobHandle | None = None) -> ProfileSaveResult"
    ),
    "upload_iso": (
        "(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, media_name: "
        "str, iso_source: str, *, system_name_or_uuid: str | None = None, "
        "expected_sha256: str | None = None, expected_size: int | None = None) "
        "-> StorageUploadResult"
    ),
    "mount_optical_media": (
        "(hmc: HMCClient, vios_name_or_uuid: str, lpar_name_or_uuid: str, *, "
        "system_name_or_uuid: str | None = None, media_name: str, "
        "target_device: str | None = None, ownership_override: bool = False) "
        "-> StorageMutationResult"
    ),
    "unmount_optical_media": (
        "(hmc: HMCClient, vios_name_or_uuid: str, lpar_name_or_uuid: str, *, "
        "system_name_or_uuid: str | None = None, media_name: str, "
        "ownership_override: bool = False) -> StorageMutationResult"
    ),
    "delete_optical_media": (
        "(hmc: HMCClient, vios_name_or_uuid: str, vg_uuid: str, media_name: "
        "str, *, system_name_or_uuid: str | None = None) -> "
        "StorageMutationResult"
    ),
    "set_lpar_boot_order": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, devices: list[str] | None = "
        "None, *, system_name_or_uuid: str, ownership_override: bool = False, "
        "boot_string: str | None = None) -> ResourceChange"
    ),
    "power_on_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str "
        "| None = None, force: bool = False, ownership_override: bool = False, "
        "activation: PowerOnActivation | None = None) -> PowerSubmission"
    ),
    "power_off_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str "
        "| None = None, immediate: bool = False, ownership_override: bool = "
        "False, restart: bool = False, operation: PowerOffOperation = "
        "'shutdown', allow_dump_restart: bool = False) -> PowerSubmission"
    ),
    "capture_lpar_console_by_selector": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: str, "
        "duration_seconds: float, max_bytes: int, idle_timeout_seconds: float, "
        "on_chunk: Callable[[bytes], None] | None = None, stop_on_cancel: bool "
        "= False) -> ConsoleCapture"
    ),
    "provision_lpar": (
        "(hmc: HMCClient, request: ProvisionRequest | None = None, *, "
        "system_name_or_uuid: str | None = None, request_id: str, "
        "exclusive_writer_window: bool | None = None, expected_plan_digest: "
        "str | None = None, continuation: Literal['none', 'lookup', "
        "'resume', 'boot', 'abandon'] = 'none') -> "
        "LogicalResult[ProvisionResult]"
    ),
    "power_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *, "
        "system_name_or_uuid: str | None = None, action: PowerAction | None "
        "= None, mode: PowerMode | None = None, request_id: str, "
        "continuation: Literal['none', 'lookup', 'resume', 'abandon'] = "
        "'none') -> LogicalResult[PowerSubmission]"
    ),
    "inspect_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: "
        "str, include: tuple[Section, ...] | None = None) -> LparInspection"
    ),
    "prepare_host_handoff": (
        "(hmc: HMCClient, lpar_name_or_uuid: str, *, system_name_or_uuid: "
        "str, action: Literal['prepare', 'release'], hold: bool = False, "
        "consumer_label: str | None = None, hold_id: str | None = None) -> "
        "HandoffResult"
    ),
    "decommission_lpar": (
        "(hmc: HMCClient, lpar_name_or_uuid: str | None = None, *, "
        "system_name_or_uuid: str | None = None, request_id: str, dry_run: "
        "bool = False, ownership_override: bool | None = None, immediate: "
        "bool | None = None, storage_cleanup: StorageCleanup | None = None, "
        "exclusive_writer_window: bool | None = None, continuation: "
        "Literal['none', 'lookup', 'resume', 'abandon'] = 'none') -> "
        "LogicalResult[DecommissionResult]"
    ),
}
FIELDS = {
    "InventorySelector": (
        "adapter_id: str | None = None",
        "physical_port_id: str | None = None",
        "logical_port_id: str | None = None",
    ),
    "InventoryResult": (
        "resource_kind: ResourceKind",
        "capability: CapabilityState",
        "system: str",
        "selector: InventorySelector",
        "items: list[_T]",
        "unavailable_reason: str | None",
    ),
    "SriovAdapter": (
        "system: str",
        "adapter_id: str | None",
        "mode: str | None",
        "availability: str | None",
        "location_code: str | None",
        "owner_lpar: str | None",
        "logical_ports_in_use: int | None",
        "logical_ports_available: int | None",
    ),
    "SriovLogicalPort": (
        "system: str",
        "adapter_id: str",
        "physical_port_id: str | None",
        "logical_port_id: str",
        "availability: str | None",
        "owner_lpar: str | None",
        "owner_lpar_id: str | None",
        "capacity_percent: Decimal | None",
        "maximum_capacity_percent: Decimal | None",
        "compatibility: str | None",
    ),
    "VirtualDiskIdentity": (
        "name: str",
        "unique_device_id: str | None",
        "capacity_mib: float | None",
    ),
    "VolumeGroup": (
        "uuid: str",
        "name: str",
        "capacity_gib: float | None",
        "free_space_gib: float | None",
        "free_space_diagnostic: str | None",
        "disks: tuple[VirtualDiskIdentity, ...] | None = None",
    ),
    "OpticalMedia": ("name: str", "size_mib: float | None"),
    "OpticalMapping": (
        "mapping_id: str",
        "lpar_uuid: str | None",
        "media_name: str | None",
        "target_device: str | None",
        "raw: Mapping[str, object]",
    ),
    "VirtualSwitch": (
        "uuid: str",
        "switch_id: int",
        "name: str | None",
        "mode: str | None",
    ),
    "ResourceSnapshot": (
        "uuid: str | None",
        "name: str | None",
        "state: str | None",
        "raw: Mapping[str, object]",
        "system_uuid: str | None = None",
        "default_profile: PartitionProfileIdentity | None = None",
        "profile_source: Literal['ok', 'unavailable', 'not_applicable'] = 'not_applicable'",
    ),
    "PartitionProfileIdentity": ("uuid: str", "name: str", "lpar_uuid: str"),
    "ResourceListing": (
        "entries: tuple[ResourceSnapshot, ...]",
        "unreadable_systems: tuple[UnreadableSystem, ...]",
    ),
    "OwnershipEntry": (
        "lpar_name: str | None",
        "lpar_uuid: str | None",
        "description: str | None",
        "owned: bool",
        "owner: str | None",
        "unparsed: bool",
        "caller_token: str | None = None",
        "system_uuid: str | None = None",
    ),
    "OwnershipListing": (
        "entries: tuple[OwnershipEntry, ...]",
        "unreadable_systems: tuple[UnreadableSystem, ...]",
    ),
    "RefcodeSource": (
        "notation: str",
        "applicability: str",
        "url: str",
        "pdf_pages: tuple[int, ...]",
    ),
    "RefcodeObservation": (
        "lpar_name: str",
        "time_stamp: str",
        "refcode: str",
        "definition: str | None",
        "definition_source: RefcodeSource | None",
    ),
    "LparState": ("value: str | None",),
    "LparDescription": ("value: str",),
    "BootOrder": (
        "lpar_uuid: str",
        "lpar_name: str | None",
        "pending_boot_string: str | None",
        "boot_device_list: str | None",
        "last_booted_device_string: str | None",
    ),
    "CapacitySummary": (
        "system_uuid: str | None",
        "system_name: str",
        "total_memory_mib: int",
        "assigned_memory_mib: int",
        "free_memory_mib: int",
        "total_proc_units: float",
        "assigned_proc_units: float",
        "free_proc_units: float",
        "total_lpars: int",
        "running_lpars: int",
    ),
    "UnreadableSystem": (
        "system_name: str | None",
        "system_uuid: str | None",
        "state: str | None",
        "detailed_state: str | None",
    ),
    "JobOutcome": (
        "job_id: str",
        "status: str | None",
        "timed_out: bool",
        "error: str | None",
        "job: dict[str, Any] | None",
        "found: bool",
        "job_href: str | None",
    ),
    "PollSchedule": ("timeout_seconds: int", "poll_interval: int"),
    "LparCreation": (
        "name: str",
        "partition_type: PartitionType",
        "resources: LparResources",
        "partition_id: int | None = None",
        "keylock: Keylock | None = None",
        "max_virtual_slots: int | None = None",
        "caller_token: str | None = None",
        "stamp_policy: Literal['best-effort', 'required'] = 'best-effort'",
        "apply_profile: bool | None = None",
        "settings: LparSettings = factory(LparSettings)",
        "physical_io: LparPhysicalIO = factory(LparPhysicalIO)",
        "creation_sriov: tuple[SriovLogicalPortAssignment, ...] = ()",
        "reporting_settings: LparReportingSettings = factory(LparReportingSettings)",
        "vtpm_settings: LparVtpmSettings = factory(LparVtpmSettings)",
        "security_policy: LparSecurityPolicy = factory(LparSecurityPolicy)",
        "hardware_mem_encryption: bool | None = None",
        "hardware_mem_expansion: bool | None = None",
        "memory_layout: LparMemoryLayout = factory(LparMemoryLayout)",
        "virtual_serial_adapters: tuple[VirtualSerialAdapter, ...] = ()",
        "creation_memory: LparCreationMemory = factory(LparCreationMemory)",
        "affinity_group_id: AffinityGroupID | None = None",
        "start_settings: LparStartSettings = factory(LparStartSettings)",
        "virtual_scsi_adapters: tuple[VirtualScsiClientAdapter, ...] = ()",
    ),
    "LparResources": (
        "min_memory: int | None = None",
        "desired_memory: int | None = None",
        "max_memory: int | None = None",
        "dedicated: bool | None = None",
        "min_procs: float | None = None",
        "desired_procs: float | None = None",
        "max_procs: float | None = None",
        "min_vcpus: int | None = None",
        "desired_vcpus: int | None = None",
        "max_vcpus: int | None = None",
        "sharing_mode: SharingMode | None = None",
        "uncapped: bool | None = None",
        "uncapped_weight: StrictInt | None = None",
        "shared_processor_pool: StrictInt | StrictStr | None = None",
    ),
    "LparSettings": (
        "allow_perf_collection: StrictBool | None = None",
        "lpar_avail_priority: StrictInt | None = None",
        "time_ref: StrictBool | None = None",
        "simplified_remote_restart_capable: StrictBool | None = None",
        "migration_disabled: StrictBool | None = None",
        "powervm_mgmt_capable: StrictBool | None = None",
        "kvm_capable: StrictBool | None = None",
    ),
    "LparPhysicalIO": (
        "io_slots: tuple[ProfileIoSlot, ...] = ()",
        "lpar_io_pool_ids: tuple[str, ...] = ()",
        "load_source_slot: str | None = None",
        "alt_restart_device_slot: str | None = None",
        "console_slot: str | None = None",
        "alt_console_slot: str | None = None",
        "op_console_slot: str | None = None",
        "virtual_opti_pool_id: StrictInt | None = None",
    ),
    "ProfileIoSlot": (
        "drc_index: str",
        "pool_id: str | None",
        "is_required: StrictBool",
    ),
    "SriovLogicalPortAssignment": (
        "profile_name: str",
        "adapter_id: str",
        "physical_port_id: str",
        "logical_port_id: str",
        "capacity_percent: Decimal",
    ),
    "LparReportingSettings": (
        "ipl_source: Literal['a', 'b', 'c', 'd'] | None = None",
        "os400_restricted_io_mode: StrictBool | None = None",
        "work_group_id: StrictInt | Literal['none'] | None = None",
        "electronic_err_reporting: StrictBool | None = None",
        "redundant_err_path_reporting: StrictBool | None = None",
    ),
    "LparVtpmSettings": (
        "vtpm_enabled: StrictBool | None = None",
        "vtpm_version: StrictStr | None = None",
        "vtpm_encryption: StrictStr | None = None",
    ),
    "LparSecurityPolicy": (
        "secure_boot: StrictInt | None = None",
        "keystore_kbytes: StrictInt | None = None",
        "keystore_signed_updates: StrictBool | None = None",
        "linux_dynamic_key_secure_boot: StrictBool | None = None",
        "keystore_signed_updates_without_verification: StrictBool | None = None",
    ),
    "LparMemoryLayout": (
        "min_num_huge_pages: StrictInt | None = None",
        "desired_num_huge_pages: StrictInt | None = None",
        "max_num_huge_pages: StrictInt | None = None",
        "hpt_ratio: StrictStr | None = None",
        "ppt_ratio: StrictStr | None = None",
        "kvm_reserved_mem_percent: Decimal | None = None",
    ),
    "VirtualSerialAdapter": (
        "local_slot: StrictInt",
        "role: Literal['client', 'server']",
        "is_required: StrictBool",
        "supports_hmc: StrictInt | None = None",
        "remote_lpar_id: StrictInt | None = None",
        "remote_lpar_name: StrictStr | None = None",
        "remote_slot: StrictInt | None = None",
    ),
    "LparCreationMemory": (
        "mem_mode: Literal['ded', 'shared'] | None = None",
        "desired_io_entitled_mem: StrictInt | Literal['auto'] | None = None",
        "mem_weight: StrictInt | None = None",
        "primary_paging_vios_name: StrictStr | None = None",
        "primary_paging_vios_id: StrictInt | None = None",
        "secondary_paging_vios_name: StrictStr | None = None",
        "secondary_paging_vios_id: StrictInt | Literal['none'] | None = None",
        "mem_expansion: ExpansionFactor | None = None",
    ),
    "LparStartSettings": (
        "auto_start: StrictBool | None = None",
        "boot_mode: Literal['norm', 'dd', 'ds', 'of', 'sms'] | None = None",
        "power_ctrl_lpar_ids: tuple[StrictInt, ...] | None = None",
        "power_ctrl_lpar_names: tuple[StrictStr, ...] | None = None",
        "conn_monitoring: StrictBool | None = None",
    ),
    "VirtualScsiClientAdapter": (
        "local_slot: StrictInt",
        "remote_slot: StrictInt",
        "is_required: StrictBool",
        "remote_lpar_id: StrictInt | None = None",
        "remote_lpar_name: StrictStr | None = None",
    ),
    "LparPcieAssignments": (
        "dedicated: tuple[DedicatedPcieAssignment, ...] = factory(tuple)",
        "sriov: tuple[SriovLogicalPortAssignment, ...] = factory(tuple)",
        "vnics: tuple[VnicAssignment, ...] = factory(tuple)",
    ),
    "DedicatedPcieAssignment": ("profile_name: str", "drc_index: str"),
    "VnicAssignment": ("backing: VnicBackingSelector", "port_vlan_id: int"),
    "VnicBackingSelector": (
        "vios_name: str",
        "vios_lpar_id: str",
        "adapter_id: str",
        "physical_port_id: str",
        "capacity_percent: Decimal",
    ),
    "LparPcieWorkflowResult": (
        "resource_created: bool",
        "workflow_completed: bool",
        "lpar: Mapping[str, object] | None",
        "ownership_stamped: bool | None",
        "steps: tuple[WorkflowStep, ...]",
        "warnings: tuple[str, ...]",
        "lpar_uuid: str | None = None",
        "default_profile: PartitionProfileIdentity | None = None",
        "profile_source: Literal['ok', 'unavailable', 'not_applicable'] = 'not_applicable'",
    ),
    "WorkflowStep": (
        "step: str",
        "status: Literal['ok', 'error', 'skipped', 'dry_run']",
        "result: Any = None",
        "job: JobOutcome | None = None",
    ),
    "DeletedLpar": ("lpar_uuid: str",),
    "ResourceChange": (
        "resource: Mapping[str, object] | None",
        "change_location: ChangeLocation",
        "warnings: tuple[str, ...]",
        "sharing: ProcessorSharingObservation | None = None",
    ),
    "ChangeLocation": (
        "current_profile_sync: str | None",
        "lives_in: ChangeLivesIn",
        "profile_name: str | None = None",
    ),
    "ProcessorSharingObservation": (
        "completion_scope: Literal['current-configuration']",
        "outcome: Literal['applied', 'partial', 'rejected', 'unverified']",
        "workflow_completed: bool",
        "submission_status: Literal['acknowledged', 'rejected', 'unknown', 'not-needed']",
        "configuration_verification: VerificationStatus",
        "runtime_verification: VerificationStatus",
        "before: Mapping[str, object]",
        "after: Mapping[str, object] | None",
        "expected: Mapping[str, object]",
        "submission_error: str | None",
        "read_error: str | None",
        "warnings: tuple[str, ...]",
        "pool_assignment: ProcessorPoolObservation | None = None",
    ),
    "ProcessorPoolObservation": (
        "target_pool_id: int",
        "configured: VerificationStatus",
        "current: VerificationStatus",
        "membership: VerificationStatus",
        "saved_profile: VerificationStatus",
        "running: VerificationStatus",
    ),
    "ClientNetworkAdapterSpec": (
        "port_vlan_id: int",
        "slot_number: int | None = None",
        "virtual_switch_id: int | None = None",
        "tagged: bool = False",
        "mac_address: str | None = None",
        "addl_vlan_ids: list[int] | None = None",
        "allowed_os_mac_addrs: list[str] | Literal['all', 'none'] | None = None",
        "qos_priority: int | Literal['none'] | None = None",
        "vsi_manager_id: int | None = None",
        "vsi_type_id: int | None = None",
        "vsi_type_version: int | None = None",
    ),
    "AdapterResult": (
        "lpar_uuid: str",
        "resource: Mapping[str, object] | None",
        "change_location: ChangeLocation",
        "creation_verification: NetworkCreationVerification | None = None",
        "adapter: NetworkAdapterIdentity | None = None",
    ),
    "NetworkCreationVerification": (
        "status: Literal['verified', 'mismatched', 'unavailable']",
        "checked_fields: tuple[str, ...]",
        "mismatched_fields: tuple[str, ...]",
        "unavailable_fields: tuple[str, ...]",
    ),
    "NetworkAdapterIdentity": (
        "uuid: str | None",
        "mac: str | None",
        "port_vlan_id: int | None",
        "slot_number: int | None",
        "virtual_switch_id: int | None",
    ),
    "SriovLogicalPortChangeResult": (
        "operation: Literal['assign', 'unassign']",
        "path: Literal['dynamic', 'profile']",
        "changed: bool",
        "selector: InventorySelector",
        "effective_before: SriovLogicalPortSnapshot | None",
        "effective_after: SriovLogicalPortSnapshot | None",
        "profile_before: str | None",
        "profile_after: str | None",
        "output: str",
    ),
    "SriovLogicalPortSnapshot": (
        "adapter_id: str",
        "physical_port_id: str",
        "logical_port_id: str",
        "owner_lpar: str",
        "owner_lpar_id: str",
        "capacity_percent: Decimal",
        "functional_state: str",
    ),
    "StorageMutationResult": (
        "raw: object",
        "job: JobOutcome | None = None",
        "lpar_uuid: str | None = None",
        "change_location: ChangeLocation | None = None",
        "resource: Mapping[str, object] | None = None",
    ),
    "JobHandle": ("job_id: str", "job_href: str | None"),
    "ProfileSaveResult": (
        "system_uuid: str",
        "lpar_uuid: str",
        "profile_name: str",
        "profile: PartitionProfileIdentity | None",
        "job: JobHandle | None",
        "execution: Literal['submitted', 'completed', 'rejected', 'unknown']",
        "verification: Literal['verified', 'mismatched', 'unavailable', 'not_checked']",
        "checked_fields: tuple[str, ...]",
        "mismatched_fields: tuple[str, ...]",
        "unavailable_fields: tuple[str, ...]",
        "return_code: str | None = None",
        "diagnostics: tuple[str, ...] = ()",
    ),
    "StorageUploadResult": (
        "raw: Any",
        "job: JobOutcome | None = None",
        "lpar_uuid: str | None = None",
        "change_location: ChangeLocation | None = None",
        "resource: Mapping[str, Any] | None = None",
        "status: str",
        "media_size_bytes: int | None = None",
        "source_sha256: str | None = None",
    ),
    "PowerSubmission": (
        "lpar_uuid: str",
        "job: JobHandle | None",
        "already_in_state: bool",
        "warnings: tuple[str, ...]",
    ),
    "PowerOnActivation": (
        "boot_mode: boot.BootMode = 'norm'",
        "partition_profile_uuid: str | None = None",
        "operation_type: PowerOnOperationType | None = None",
        "keylock: PowerOnKeylock | None = None",
        "netboot: Netboot | None = None",
    ),
    "ConsoleCapture": (
        "system: str",
        "lpar: str",
        "data: bytes",
        "stop_reason: StopReason",
        "released: bool",
        "error: str | None = None",
    ),
    "ProvisionRequest": (
        "name: str",
        "adapters: ProvisionAdapters",
        "storage: ProvisionStorage",
        "resources: LparResources",
        "partition_type: PartitionType = 'AIX/Linux'",
        "power_on: bool = True",
        "dry_run: bool = False",
        (
            "assignments: LparPcieAssignments = "
            "LparPcieAssignments(dedicated=(), sriov=(), vnics=())"
        ),
        "caller_token: str | None = None",
        "minimum_affinity_policy: MinimumAffinityPolicy | None = None",
        "affinity_assessment: ProvisionAffinityAssessment | None = None",
        "physical_io: LparPhysicalIO = factory(LparPhysicalIO)",
        "install: LparInstall | None = None",
        "boot: Boot = 'immediate'",
    ),
    "ProvisionAdapters": (
        "port_vlan_id: int",
        "mac: str | None = None",
    ),
    "ProvisionStorage": (
        "vios_uuid: str",
        "storage_name: str",
        "kind: StorageKind = 'VirtualDisk'",
        "vg_uuid: str | None = None",
        "capacity_mib: int | None = None",
    ),
    "MinimumAffinityPolicy": (
        "min_affinity_score: int",
        "min_affinity_score_action: Literal['none', 'warn', 'fail']",
    ),
    "ProvisionAffinityAssessment": (
        "system_name_or_uuid: str",
        "lpar_name: str",
        "captured_score: int | None",
        "captured_policy_state: CapturedPolicyState",
        "captured_minimum: int | None",
        "captured_at: datetime",
        "stale_after_seconds: int",
        "response: Literal['warn', 'fail']",
        "regression_threshold: int | None = None",
        "optimization_threshold: int | None = None",
        "timeout_seconds: int = 300",
        "poll_interval: int = 5",
    ),
    "LparInstall": (
        "profile: InstallProfile",
        "network: InstallNetwork",
        "media: InstallMedia",
        "ssh_authorized_keys: tuple[str, ...] = ()",
        "login_user: str | None = None",
    ),
    "InstallNetwork": (
        "address: str",
        "routes: tuple[InstallRoute, ...]",
        "dns: tuple[str, ...] = ()",
    ),
    "InstallRoute": (
        "destination: str",
        "gateway: str",
    ),
    "InstallMedia": (
        "mode: Literal['built', 'prepared']",
        "url: str | None = None",
        "producer_result: dict[str, Any] | None = None",
    ),
    "LogicalResult": (
        "record: OperationRecord | None",
        "result: T | None",
        "pending_jobs: tuple[JobHandle, ...]",
        (
            "next_action: Literal['complete', 'poll_jobs', 'observe_boot', "
            "'boot', 'operator']"
        ),
    ),
    "OperationRecord": (
        "operation_id: str",
        "request_id: str",
        "tool: str",
        "connection: str",
        "system_uuid: str | None",
        "partition_uuid: str | None",
        "state: OperationState",
        "phase: str",
        "outcome: OperationOutcome | None",
        "effects: tuple[EffectRecord, ...]",
        "events: tuple[OperationEvent, ...]",
        "events_truncated: bool",
        "warnings: tuple[str, ...]",
        "next_actions: tuple[str, ...]",
        "result: dict[str, Any] | None",
        "created_at: str",
        "updated_at: str",
    ),
    "EffectRecord": (
        "key: str",
        "kind: str",
        "target: str",
        "status: EffectStatus",
        "identity: dict[str, Any] | None",
    ),
    "OperationEvent": (
        "seq: int",
        "at: str",
        "kind: EventKind",
        "detail: dict[str, Any]",
    ),
    "ProvisionResult": (
        "resource_created: bool | None",
        "workflow_completed: bool",
        "lpar_uuid: str | None",
        "dry_run: bool",
        "ownership_stamped: bool | None",
        "steps: tuple[WorkflowStep, ...]",
        "warnings: tuple[str, ...]",
        "change_location: ChangeLocation | None = None",
        "operation: OperationRecord | None = None",
        "unverified: tuple[str, ...] = ()",
    ),
    "LparInspection": (
        "connection: str",
        "id: str",
        "system_uuid: str",
        "uuid: str",
        "name: str | None",
        "partition_id: int | None",
        "state: str | None",
        "rmc: Rmc | None",
        "resources: Resources | None",
        "refcodes: Refcodes | None",
        "profile_drift: SectionSource | None",
        "next_actions: list[str]",
    ),
    "Rmc": (
        "source: SectionSource",
        "state: str | None",
    ),
    "SectionSource": (
        "status: SourceState",
        "tool: str | None",
        "detail: str | None = None",
    ),
    "Resources": (
        "current_memory_mib: int | None",
        "desired_memory_mib: int | None",
        "current_proc_units: float | None",
        "desired_proc_units: float | None",
        "desired_vcpus: int | None",
        "has_dedicated_processors: bool | None",
        "storage_source: SectionSource",
        "vios: list[ViosRead]",
        "mappings: tuple[StorageReference, ...]",
        "unresolved_mappings: int",
    ),
    "ViosRead": (
        "uuid: str | None",
        "status: SourceState",
        "detail: str | None = None",
    ),
    "StorageReference": (
        "vios_uuid: str",
        "type: str",
        "uuid: str | None",
        "backing_device: str | None",
        "mapping_id: str | None = None",
        "client_uuid: str | None = None",
        "server_adapter: str | None = None",
        "target_device: str | None = None",
    ),
    "Refcodes": (
        "source: SectionSource",
        "codes: list[dict[str, Any]]",
    ),
    "HandoffResult": (
        "action: Literal['prepare', 'release']",
        "hold: HoldView | None",
        "document: HandoffDocument | None",
    ),
    "HoldView": (
        "consumer_label: str",
        "agent_id: str",
        "created_at: str",
        "hold_id: str | None",
    ),
    "HandoffDocument": (
        "identity: Identity",
        "references: References",
        "observed: Observed",
        "declared: Declared",
        "unverified: list[Unverified]",
        "hold: HoldView | None",
        "unfenced: list[str]",
        "unchecked_tools: list[str]",
    ),
    "Identity": (
        "connection: str",
        "system_uuid: str",
        "partition_uuid: str",
        "name: str | None",
        "partition_id: int | None",
    ),
    "References": (
        "connection: str",
        "agent_id: str",
    ),
    "Observed": (
        "state: str | None",
        "rmc_state: str | None",
        "resources: Resources",
        "ownership: Ownership",
        "adapters: Adapters",
    ),
    "Ownership": (
        "owned: bool",
        "owner: str | None",
        "unparsed: bool",
    ),
    "Adapters": (
        "source: SectionSource",
        "items: tuple[HandoffAdapter, ...]",
    ),
    "HandoffAdapter": (
        "mac: str | None",
        "port_vlan_id: str | None",
        "slot: str | None",
    ),
    "Declared": (
        "source: DeclaredSource",
        "detail: str | None",
        "operation_id: str | None = None",
        "operation_state: str | None = None",
        "operation_outcome: str | None = None",
        "install_profile: str | None = None",
        "network: DeclaredNetwork | None = None",
        "login_user: str | None = None",
        "ssh_key_fingerprints: tuple[str, ...] = ()",
    ),
    "DeclaredNetwork": (
        "address: str | None",
        "routes: tuple[InstallRoute, ...] | None",
        "dns: tuple[str, ...] | None",
    ),
    "Unverified": (
        "item: str",
        "statement: str",
    ),
    "DecommissionResult": (
        "resource_deleted: bool",
        "workflow_completed: bool",
        "lpar_uuid: str",
        "dry_run: bool",
        "steps: tuple[WorkflowStep, ...]",
        "warnings: tuple[str, ...]",
        "blast_radius: DecommissionBlastRadius",
        "operation: OperationRecord | None = None",
        "storage: DecommissionStorage | None = None",
    ),
    "DecommissionBlastRadius": (
        "lpar_uuid: str",
        "lpar_name: str",
        "partition_id: int | None",
        "state: str | None",
        "owner: str | None",
        "adapters: tuple[DecommissionAdapterRecord, ...]",
        "storage_mappings: tuple[StorageReference, ...]",
        "unresolved_storage_mapping_count: int",
        "unavailable_storage_source_count: int",
        "mapping_evidence: tuple[MappingEvidence, ...] | None = None",
    ),
    "DecommissionAdapterRecord": (
        "type: AdapterType",
        "uuid: str",
    ),
    "MappingEvidence": (
        "vios_uuid: str",
        "vios_name: str | None",
        "type: str | None",
        "uuid: str | None",
        "mapping_id: str | None",
        "client_uuid: str | None",
        "server_adapter: str | None",
        "target_device: str | None",
        "backing_device: str | None",
        "missing_identity: tuple[str, ...] | None",
        "relationship: Literal['target', 'unknown']",
        (
            "disposition: Literal['detached', 'failed', 'planned detach', "
            "'retained', 'unproven']"
        ),
        "backing_storage: Literal['retained']",
        "reason: str",
    ),
    "DecommissionStorage": (
        "deleted: tuple[OwnedStorageItem, ...]",
        "retained: tuple[OwnedStorageItem, ...]",
        "pending: tuple[OwnedStorageItem, ...]",
    ),
    "OwnedStorageItem": (
        "kind: Literal['virtual_disk', 'installer_media']",
        "vios_uuid: str | None = None",
        "vg_uuid: str | None = None",
        "disk_name: str | None = None",
        "media_name: str | None = None",
        "reason: str | None = None",
        "target: str | None = None",
        "ledger_identity: Mapping[str, object] | None = None",
    ),
}
LITERALS = {
    "CapabilityState": ("available", "capability-unavailable"),
    "ResourceKind": (
        "dedicated_slot",
        "sriov_adapter",
        "sriov_physical_port",
        "sriov_logical_port",
    ),
    "PartitionState": (
        "error",
        "not activated",
        "not available",
        "open firmware",
        "running",
        "shutting down",
        "starting",
        "migrating not active",
        "migrating running",
        "hardware discovery",
        "suspended",
        "suspending",
        "resuming",
        "Unknown",
    ),
    "PartitionType": ("AIX/Linux", "OS400"),
    "Keylock": ("normal", "manual"),
    "SharingMode": (
        "capped",
        "uncapped",
        "keep_idle_procs",
        "share_idle_procs",
        "share_idle_procs_active",
        "share_idle_procs_always",
    ),
    "ChangeLivesIn": (
        "current-configuration",
        "current-configuration-and-profile",
        "unknown",
    ),
    "VerificationStatus": ("matched", "mismatched", "unavailable"),
    "StorageKind": ("PhysicalVolume", "VirtualDisk"),
    "BootMode": ("norm", "dd", "ds", "of", "sms"),
    "PowerOnKeylock": ("manual", "norm"),
    "PowerOnOperationType": ("activate", "netboot"),
    "PowerOffOperation": ("shutdown", "osshutdown", "dumprestart"),
    "StopReason": (
        "duration",
        "max_bytes",
        "idle",
        "remote-close",
        "error",
        "interrupted",
    ),
    "CapturedPolicyState": ("configured", "absent", "unsupported", "missing"),
    "InstallProfile": ("ubuntu-26.04.1", "rocky-9.8"),
    "Boot": ("immediate", "deferred"),
    "OperationState": ("running", "interrupted", "paused", "terminal"),
    "OperationOutcome": (
        "completed",
        "configured",
        "ready_to_boot",
        "boot_started",
        "needs_attention",
        "failed",
        "abandoned",
    ),
    "EffectStatus": ("intended", "applied", "not_applied", "uncertain"),
    "EventKind": ("phase", "intent", "outcome"),
    "PowerAction": ("start", "stop", "restart"),
    "PowerMode": ("graceful", "immediate"),
    "Section": ("resources", "rmc", "profile_drift", "refcodes"),
    "SourceState": ("ok", "unavailable", "denied"),
    "DeclaredSource": ("ok", "none", "unavailable"),
    "StorageCleanup": ("retain", "delete_owned"),
    "AdapterType": (
        "ClientNetworkAdapter",
        "VirtualSCSIClientAdapter",
        "VirtualFibreChannelClientAdapter",
        "VirtualNICDedicated",
    ),
}
EXPECTED_EXPORTS = [
    "HMCClient",
    "HMCConfig",
    "ConfigError",
    "HMCError",
    "HMCTransportError",
    "TLSVerificationDisabledWarning",
    *OPERATIONS,
    *FIELDS,
    *LITERALS,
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
    "OperationFailed",
    "OperationRefused",
]


class _Annotation(str):
    """Render only postponed annotations without their outer string quotes."""

    def __repr__(self) -> str:
        return str(self)


def check_operation(name: str) -> None:
    operation = getattr(api, name)
    assert inspect.iscoroutinefunction(operation)
    signature = inspect.signature(operation)
    normalized = signature.replace(
        parameters=[
            parameter.replace(annotation=_Annotation(parameter.annotation))
            for parameter in signature.parameters.values()
        ],
        return_annotation=_Annotation(signature.return_annotation),
    )
    assert str(normalized) == OPERATIONS[name]


def _field_type(annotation):
    """Normalize eager types without depending on interpreter or validator repr."""
    if isinstance(annotation, str):
        return annotation
    aliases = (
        (StrictInt, "StrictInt"),
        (StrictBool, "StrictBool"),
        (StrictStr, "StrictStr"),
        (ExpansionFactor, "ExpansionFactor"),
    )
    for alias, name in aliases:
        if annotation == alias:
            return name
    if annotation is type(None):
        return "None"
    if annotation is Ellipsis:
        return "..."
    origin = get_origin(annotation)
    if origin in (UnionType, Union):
        return " | ".join(map(_field_type, get_args(annotation)))
    if origin is Literal:
        return "Literal[" + ", ".join(map(repr, get_args(annotation))) + "]"
    if origin is tuple:
        return "tuple[" + ", ".join(map(_field_type, get_args(annotation))) + "]"
    assert isinstance(annotation, type)
    return annotation.__name__


def check_model(name: str) -> None:
    model = getattr(api, name)
    assert model.__dataclass_params__.frozen
    actual = []
    parameters = inspect.signature(model).parameters
    fields = dataclasses.fields(model)
    assert tuple(parameters) == tuple(field.name for field in fields)
    for field in fields:
        parameter = parameters[field.name]
        keyword = name == "StorageUploadResult" and field.name in {
            "status",
            "media_size_bytes",
            "source_sha256",
        }
        assert field.init and field.kw_only is keyword
        assert parameter.kind == (
            inspect.Parameter.KEYWORD_ONLY
            if keyword
            else inspect.Parameter.POSITIONAL_OR_KEYWORD
        )
        assert parameter.annotation == field.type
        if field.default_factory is not dataclasses.MISSING:
            factory = field.default_factory
            assert factory is tuple or factory is getattr(api, factory.__name__)
            assert repr(parameter.default) == "<factory>"
            default = f" = factory({factory.__name__})"
        elif field.default is dataclasses.MISSING:
            assert parameter.default is inspect.Parameter.empty
            default = ""
        else:
            assert type(parameter.default) is type(field.default)
            assert parameter.default == field.default
            default = f" = {field.default!r}"
        actual.append(f"{field.name}: {_field_type(field.type)}{default}")
    assert tuple(actual) == FIELDS[name]


def check_errors() -> None:
    assert api.OperationRefused is OperationRefused
    assert issubclass(api.OperationRefused, api.HMCValidationError)
    assert api.OperationFailed is OperationFailed
    assert issubclass(api.OperationFailed, api.HMCOperationError)
    assert api.ConsoleHoldLostError is ConsoleHoldLostError
    assert api.ConsoleHeldError is ConsoleHeldError
    assert issubclass(api.ConsoleHeldError, api.HMCError)
    assert issubclass(api.ConsoleHoldLostError, api.HMCError)
    assert api.HMCOperationError is HMCOperationError
    assert issubclass(api.HMCOperationError, api.HMCError)
    assert api.LparUpdateError is LparUpdateError
    assert issubclass(api.LparUpdateError, api.HMCError)
    assert api.InsufficientPoolCapacityError is InsufficientPoolCapacityError
    assert issubclass(api.InsufficientPoolCapacityError, api.HMCValidationError)
    assert api.PcieAssignmentUnavailableError is PcieAssignmentUnavailableError
    assert issubclass(api.PcieAssignmentUnavailableError, api.HMCValidationError)
    assert api.PcieAssignmentPartialError is PcieAssignmentPartialError
    assert issubclass(api.PcieAssignmentPartialError, api.HMCOperationError)
    assert api.SriovLogicalPortCapabilityError is SriovLogicalPortCapabilityError
    assert issubclass(api.SriovLogicalPortCapabilityError, api.HMCValidationError)
    assert api.SriovLogicalPortPartialError is SriovLogicalPortPartialError
    assert issubclass(api.SriovLogicalPortPartialError, api.HMCOperationError)
    assert api.HMCCLIError is HMCCLIError
    assert api.HMCTLSFingerprintError is HMCTLSFingerprintError
    assert api.HMCValidationError is HMCValidationError
    assert api.ResourceNotFoundError is ResourceNotFoundError
    assert api.HoldRefused is HoldRefused
    assert issubclass(api.HMCTransportError, api.HMCError)
    assert issubclass(api.ConfigError, ValueError)
    assert issubclass(api.HMCTLSFingerprintError, api.HMCError)
    assert issubclass(api.HMCCLIError, api.HMCError)
    assert issubclass(api.HMCValidationError, ValueError)
    assert issubclass(api.ResourceNotFoundError, api.HMCValidationError)
    assert api.HoldRefused.__bases__ == (Exception,)


def check_connection() -> None:
    assert len(OPERATIONS) == 45
    assert api.Netboot.model_config["frozen"]
    assert api.Netboot.model_config["extra"] == "forbid"
    fields = api.Netboot.model_fields
    assert tuple(fields) == (
        "adapter_mac",
        "ip_address",
        "server_ip_address",
        "gateway",
        "subnet_mask",
    )
    assert all(
        field.is_required() and field.annotation is str for field in fields.values()
    )
    parameters = inspect.signature(api.Netboot).parameters
    assert tuple(parameters) == tuple(fields)
    assert all(
        p.kind == inspect.Parameter.KEYWORD_ONLY
        and p.default is inspect.Parameter.empty
        for p in parameters.values()
    )
    assert api.AffinityGroupID is AffinityGroupID
    assert api.ExpansionFactor is ExpansionFactor
    assert api.__all__ == EXPECTED_EXPORTS
    assert api.HMCClient is HMCClient
    assert api.HMCConfig is HMCConfig
    assert api.ConfigError is ConfigError
    assert api.HMCError is HMCError
    assert api.HMCTransportError is HMCTransportError
    assert api.TLSVerificationDisabledWarning is TLSVerificationDisabledWarning


def check_facade() -> None:
    check_connection()
    for name in OPERATIONS:
        check_operation(name)
    for name in FIELDS:
        check_model(name)
    for name, values in LITERALS.items():
        assert get_args(getattr(api, name)) == values
    check_errors()
