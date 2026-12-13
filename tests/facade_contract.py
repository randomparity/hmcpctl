"""Staged declarations exercised in the checkout and isolated installed wheel."""

import dataclasses
import inspect
from typing import get_args

from hmcpctl import api
from hmcpctl.client.core import HMCClient, TLSVerificationDisabledWarning
from hmcpctl.config import ConfigError, HMCConfig
from hmcpctl.errors import (
    HMCCLIError,
    HMCError,
    HMCTLSFingerprintError,
    HMCTransportError,
    HMCValidationError,
)
from hmcpctl.operations.logical.holds import HoldRefused
from hmcpctl.resource_identity import ResourceNotFoundError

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
    "HMCTLSFingerprintError",
    "HMCValidationError",
    "HMCCLIError",
    "ResourceNotFoundError",
    "HoldRefused",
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


def check_model(name: str) -> None:
    model = getattr(api, name)
    assert model.__dataclass_params__.frozen
    actual = []
    parameters = []
    for field in dataclasses.fields(model):
        assert field.init and not field.kw_only
        assert field.default_factory is dataclasses.MISSING
        default = (
            "" if field.default is dataclasses.MISSING else f" = {field.default!r}"
        )
        actual.append(f"{field.name}: {field.type}{default}")
        parameters.append(
            inspect.Parameter(
                field.name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=field.type,
                default=inspect.Parameter.empty
                if field.default is dataclasses.MISSING
                else field.default,
            )
        )
    assert tuple(actual) == FIELDS[name]
    assert list(inspect.signature(model).parameters.values()) == parameters


def check_errors() -> None:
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
