"""Shared live-test configuration and saved recovery-document contracts."""

from __future__ import annotations

import os
import socket
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from hmcpctl._operator_file import MissingOperatorFile, read_operator_bytes
from hmcpctl.config import ConfigDocument
from hmcpctl.documents.lpar_memory_layout import LparMemoryLayout

from . import network_target
from .config_values import convert_values, validate_values

if TYPE_CHECKING:
    from hmcpctl.config import HMCConfig


ENV_FILE = Path(".env")


ENVIRONMENT_PREFIX = "LIVE_TEST_ENV_"
ENVIRONMENT_KEYS = ("LIVE_TEST_ENV_HMC_RELEASE", "LIVE_TEST_ENV_HARDWARE_FAMILY")


class LiveInputError(ValueError):
    """Safe startup diagnostic for a shared input that cannot be consumed."""


class LiveFileError(LiveInputError):
    """Only value-free file policy remediation may be emitted by outer commands."""

    def __init__(self, source: str):
        super().__init__(
            f"Check the {source} and its directories. Use an operator-owned regular UTF-8 "
            "file in an operator-controlled directory on a supported local mount with "
            "unmapped ownership through the root directory. On Linux, use a host or VM "
            "without OverlayFS in the chain. Use chmod 600 for credentials. Remove unsafe ACL grants, "
            "including redundant owner allow entries on macOS."
        )


def _checked_text(path: Path, source: str) -> tuple[str | None, bool]:
    try:
        data, private = read_operator_bytes(path, limit=1024 * 1024)
        return data.decode("utf-8"), private
    except MissingOperatorFile:
        return None, True
    except (AttributeError, OSError, ValueError):
        raise LiveFileError(source) from None


def _contains_literal_password(document: dict) -> bool:
    # Profile and nickname table keys identify records; descend into their contents.
    pending = []
    for key, value in document.items():
        if key.lower() == "password":
            return True
        if key in ("profiles", "nicknames") and isinstance(value, dict):
            pending.extend(value.values())
        else:
            pending.append(value)
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(name.lower() == "password" for name in item):
                return True
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def _profile_document() -> ConfigDocument:
    from hmcpctl.config import _coerce_profiles, _parse_config_text, config_dir

    try:
        path = config_dir() / "config.toml"
    except (RuntimeError, OSError, ValueError):
        raise LiveInputError(
            "Set HOME to a resolvable operator-controlled home directory for the live TOML profile"
        ) from None
    text, private = _checked_text(path, "live TOML profile")
    if text is None:
        return ConfigDocument(None, {})
    try:
        data = _parse_config_text(text, path)
        _coerce_profiles(data.get("profiles"), path)
    except ValueError:
        raise LiveInputError(
            "Check the selected profile and its TOML configuration"
        ) from None
    if not private and _contains_literal_password(data):
        raise LiveFileError("credential-bearing live TOML profile")
    return ConfigDocument(path, data)


@dataclass(frozen=True, repr=False)
class LiveInputs:
    document: ConfigDocument
    entries: tuple[tuple[int, str, str], ...] | None
    named_password: str | None


def _parse_lines(text: str):
    entries = []
    for number, raw in enumerate(StringIO(text, newline=None), 1):
        key, separator, value = raw.strip().partition("=")
        key = key.strip()
        if not separator or not key or key.startswith("#"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        entries.append((number, key, value))
    return tuple(entries)


def _read_inputs(path: Path) -> LiveInputs:
    document = _profile_document()
    text, private = _checked_text(path, "supplementary live settings file")
    entries = _parse_lines(text) if text is not None else None
    named = _selected_secret(entries or (), document)
    profiles = document.data.get("profiles") or {}
    names = {
        profile["password_env"]
        for profile in profiles.values()
        if isinstance(profile, dict) and isinstance(profile.get("password_env"), str)
    }
    keys = {key for _, key, _ in entries or ()}
    if not private and (
        names & keys or any(key.lower() == "hmc_password" for key in keys)
    ):
        raise LiveFileError("credential-bearing supplementary live settings file")
    if any(
        _public_setting(name) for name in names if name in keys or name in os.environ
    ):
        raise LiveInputError(
            "Use a dedicated profile password variable, separate from connection, scenario and observation settings"
        )
    return LiveInputs(document, entries, named)


_current_inputs: ContextVar[dict[Path, LiveInputs] | None] = ContextVar(
    "live_startup_inputs", default=None
)


@contextmanager
def startup_inputs():
    """Share checked sources only for the duration of this command's startup."""
    token = _current_inputs.set({})
    try:
        yield
    finally:
        _current_inputs.reset(token)


def inputs(path: Path) -> LiveInputs:
    current = _current_inputs.get()
    if current is None:
        return _read_inputs(path)
    if path not in current:
        current[path] = _read_inputs(path)
    return current[path]


def _selected_secret(
    entries: tuple[tuple[int, str, str], ...], document: ConfigDocument
) -> str | None:
    from hmcpctl.config import (
        ConfigError,
        NoProfileSelectedError,
        _selected_profile_entry,
    )

    selected = os.environ.get("HMC_PROFILE")
    if selected is None:
        selected = next(
            (value for _, key, value in entries if key == "HMC_PROFILE"), None
        )
    try:
        _, entry = _selected_profile_entry(document.data, document.path, selected)
    except NoProfileSelectedError:
        return None
    except (ConfigError, OSError, ValueError):
        raise LiveInputError(
            "Check the selected profile and its named password setting"
        ) from None
    name = entry.get("password_env")
    if name is not None and (not isinstance(name, str) or not name):
        raise LiveInputError(
            "Check the password variable named by the selected profile"
        )
    if name and _public_setting(name):
        raise LiveInputError(
            "Use a dedicated profile password variable, separate from connection, scenario and observation settings"
        )
    return name


def _public_setting(name: str) -> bool:
    from hmcpctl.config import HMCConfig

    connection = name.lower().removeprefix("hmc_")
    return (
        (
            name.lower().startswith("hmc_")
            and connection in HMCConfig.model_fields
            and connection != "password"
        )
        or name in {"HMC_PROFILE", "SSL_CERT_FILE", "SSL_CERT_DIR"}
        or name in LiveTestConfig._CONFIG_FIELDS
        or name in LiveTestConfig._OPTIONAL_CONFIG_FIELDS
        or name in LiveTestConfig._RETIRED_CONFIG_KEYS
        or name in ENVIRONMENT_KEYS
    )


@dataclass(frozen=True)
class LiveTestConfig:
    """Validated operator configuration for live-test executions."""

    creation_memory_case: str = ""
    creation_memory_primary_vios_name: str = ""
    creation_memory_secondary_vios_name: str = ""
    creation_memory_fresh_delete_authorized: bool = False
    paging_expected_current_vios: str = ""
    paging_writer_window: bool = False
    accelerator_qos_request_json: str = ""
    creation_memory_layout_hpt_ratio: str = ""
    creation_memory_layout_ppt_ratio: str = ""
    creation_memory_layout_fresh_vios_delete_authorized: bool = False
    system_name: str = "example-lt-609-system"
    lp3_name: str = "example-lt-609-lpar"
    scratch_name: str = "example-lt-609-scratch"
    vdisk_name: str = "lt609-disk"
    scratch_vios_name: str = ""
    scratch_pvid: str = ""
    scratch_pv_name: str = ""
    scratch_second_pv_name: str = ""
    scratch_second_pvid: str = ""
    scratch_vg_name: str = ""
    #: ST78's one authorized repository target, in GiB; 0 leaves the repository alone.
    repository_resize_gib: int = 0
    profile_artifact_suffix_hex_length: int = 16
    partition_profile_target: str = ""
    partition_profile_kind: str = "LogicalPartition"
    partition_profile_writer_window: bool = False
    partition_profile_memory_mib: int = 0
    partition_profile_contract_packet: str = ""
    partition_profile_contract_sha256: str = ""
    system_profile_members_json: str = ""
    system_profile_writer_window: bool = False
    system_profile_activation_action: str = "none"
    system_profile_continue_on_error: bool = False
    system_profile_ownership_override: bool = False
    dlpar_fixture: str = ""
    # The native boot-started arms' launcher media and their one pinned MAC (#1850).
    netboot_fixture: str = ""
    native_boot_mac: str = ""
    native_ubuntu_iso_path: str = ""
    native_ubuntu_media_result: str = ""
    native_rocky_iso_path: str = ""
    native_rocky_media_result: str = ""
    scratch_create_desired_memory_mib: int = 1536
    scratch_create_max_memory_mib: int = 3072
    scratch_create_desired_vcpus: int = 3
    scratch_create_max_vcpus: int = 6
    scratch_create_desired_procs: float = 0.3
    scratch_create_max_procs: float = 0.6
    scratch_modify_desired_memory_mib: int = 2304
    scratch_modify_max_memory_mib: int = 4608
    dry_run_lpar_name: str = "example-lt-609-dry-run"
    dry_run_storage_name: str = "example-lt-609-dry-disk"
    vdisk_volume_group_name: str = "example-lt-609-vg"
    dry_run_memory_mib: int = 1536
    provision_min_memory_mib: int = 1536
    provision_desired_memory_mib: int = 3072
    provision_max_memory_mib: int = 6144
    provision_desired_vcpus: int = 1
    provision_max_vcpus: int = 6
    # ST13/ST14's client-adapter VLAN (it must already have a virtual network) and
    # test-disk size: set explicitly because a fresh lab has neither fixture (#970).
    provision_vlan_id: int = 1
    provision_disk_mib: int = 10240
    protected_lpar_names: tuple[str, ...] = (
        "example-lt-609-protected-a",
        "example-lt-609-protected-b",
    )
    sriov_adapter_id: int = 17
    sriov_physical_port_id: int = 9
    sriov_logical_port_id: str = "917003"
    sriov_capacity_percent: float = 2.0
    sriov_profile_name: str = "example-lt-609-profile"
    # The dedicated PCIe arm creates and deletes a partition on the system it
    # names, so it refuses to run on a default: an empty system name or LPAR
    # prefix SKIPs the arm rather than selecting one (issue #217).
    dedicated_pcie_system_name: str = ""
    dedicated_pcie_lpar_prefix: str = ""
    dedicated_pcie_profile_name: str = ""
    dedicated_pcie_drc_index: str = ""
    # The bare-cec arm's platform-dump opt-in: only "true" runs dumprestart.
    accept_platform_dump: str = ""
    iso_path: str = "/srv/example-lt-609/example-lt-609.iso"
    iso_media_name: str = "example-lt-609.iso"
    iso_bind_host: str = "127.0.0.1"
    iso_advertised_host: str = "iso.example.test"
    iso_http_port: int = 18090
    vmedia_repository_size_mib: int = 6144
    vmedia_short_repository_size_mib: int = 1024
    placement_memory_mib: int = 3072
    vlan_range_start: int = 3100
    vlan_range_end: int = 3199
    #: The one HMC, system, partition, switch and VLAN approved for ST9, as JSON;
    #: empty leaves ST9 to choose (#2498).
    network_target_json: str = ""

    def iso_bind_address(self) -> str:
        """Resolve the specific IPv4 address the ISO HTTP server will bind."""
        requirement = (
            "set LIVE_TEST_ISO_BIND_HOST to a specific local IPv4 address or hostname"
        )
        if not self.iso_bind_host.strip():
            raise ValueError(requirement)
        try:
            address = socket.gethostbyname(self.iso_bind_host)
        except (OSError, UnicodeError, TypeError) as exc:
            raise ValueError(requirement) from exc
        # Some IPv4 stacks also treat the limited broadcast address as a wildcard bind.
        if address in {"0.0.0.0", "255.255.255.255"}:
            raise ValueError(requirement)
        return address

    @property
    def iso_filename(self) -> str:
        """Return the file name published by this run's ISO server."""
        return Path(self.iso_path).name

    @property
    def iso_host(self) -> str:
        """Return the advertised host and port used by the ISO downloader."""
        return f"{self.iso_advertised_host}:{self.iso_http_port}"

    @property
    def iso_url(self) -> str:
        """Return the source URL the MCP application downloads."""
        return f"http://{self.iso_host}/{self.iso_filename}"

    _CONFIG_FIELDS: ClassVar[dict[str, str]] = {
        "LIVE_TEST_SYSTEM_NAME": "system_name",
        "LIVE_TEST_LPAR_NAME": "lp3_name",
        "LIVE_TEST_SCRATCH_LPAR_NAME": "scratch_name",
        "LIVE_TEST_VDISK_NAME": "vdisk_name",
        "LIVE_TEST_SCRATCH_CREATE_DESIRED_MEMORY_MIB": "scratch_create_desired_memory_mib",
        "LIVE_TEST_SCRATCH_CREATE_MAX_MEMORY_MIB": "scratch_create_max_memory_mib",
        "LIVE_TEST_SCRATCH_CREATE_DESIRED_VCPUS": "scratch_create_desired_vcpus",
        "LIVE_TEST_SCRATCH_CREATE_MAX_VCPUS": "scratch_create_max_vcpus",
        "LIVE_TEST_SCRATCH_CREATE_DESIRED_PROCS": "scratch_create_desired_procs",
        "LIVE_TEST_SCRATCH_CREATE_MAX_PROCS": "scratch_create_max_procs",
        "LIVE_TEST_SCRATCH_MODIFY_DESIRED_MEMORY_MIB": "scratch_modify_desired_memory_mib",
        "LIVE_TEST_SCRATCH_MODIFY_MAX_MEMORY_MIB": "scratch_modify_max_memory_mib",
        "LIVE_TEST_DRY_RUN_LPAR_NAME": "dry_run_lpar_name",
        "LIVE_TEST_DRY_RUN_STORAGE_NAME": "dry_run_storage_name",
        "LIVE_TEST_VDISK_VOLUME_GROUP_NAME": "vdisk_volume_group_name",
        "LIVE_TEST_DRY_RUN_MEMORY_MIB": "dry_run_memory_mib",
        "LIVE_TEST_PROVISION_MIN_MEMORY_MIB": "provision_min_memory_mib",
        "LIVE_TEST_PROVISION_DESIRED_MEMORY_MIB": "provision_desired_memory_mib",
        "LIVE_TEST_PROVISION_MAX_MEMORY_MIB": "provision_max_memory_mib",
        "LIVE_TEST_PROVISION_DESIRED_VCPUS": "provision_desired_vcpus",
        "LIVE_TEST_PROVISION_MAX_VCPUS": "provision_max_vcpus",
        "LIVE_TEST_PROVISION_VLAN_ID": "provision_vlan_id",
        "LIVE_TEST_PROVISION_DISK_MIB": "provision_disk_mib",
        "LIVE_TEST_PROTECTED_LPAR_NAMES": "protected_lpar_names",
        "LIVE_TEST_SRIOV_ADAPTER_ID": "sriov_adapter_id",
        "LIVE_TEST_SRIOV_PHYSICAL_PORT_ID": "sriov_physical_port_id",
        "LIVE_TEST_SRIOV_LOGICAL_PORT_ID": "sriov_logical_port_id",
        "LIVE_TEST_SRIOV_CAPACITY_PERCENT": "sriov_capacity_percent",
        "LIVE_TEST_SRIOV_PROFILE_NAME": "sriov_profile_name",
        "LIVE_TEST_ISO_PATH": "iso_path",
        "LIVE_TEST_ISO_MEDIA_NAME": "iso_media_name",
        "LIVE_TEST_ISO_BIND_HOST": "iso_bind_host",
        "LIVE_TEST_ISO_ADVERTISED_HOST": "iso_advertised_host",
        "LIVE_TEST_ISO_HTTP_PORT": "iso_http_port",
        "LIVE_TEST_VMEDIA_REPOSITORY_SIZE_MIB": "vmedia_repository_size_mib",
        "LIVE_TEST_VMEDIA_SHORT_REPOSITORY_SIZE_MIB": "vmedia_short_repository_size_mib",
        "LIVE_TEST_PLACEMENT_MEMORY_MIB": "placement_memory_mib",
        "LIVE_TEST_VLAN_RANGE_START": "vlan_range_start",
        "LIVE_TEST_VLAN_RANGE_END": "vlan_range_end",
    }

    #: Settings read from the same authoritative ``.env`` as ``_CONFIG_FIELDS``
    #: but not required, because they configure one opt-in arm rather than the
    #: run as a whole. An absent key leaves the field at its declared default,
    #: and the arm that owns it decides what that means — the dedicated PCIe
    #: arm SKIPs. They are read here, not from ``os.environ``, so an ambient
    #: export cannot redirect an arm that creates and deletes partitions
    #: (ADR 0115).
    _OPTIONAL_CONFIG_FIELDS: ClassVar[dict[str, str]] = {
        "LIVE_TEST_PAGING_EXPECTED_CURRENT_VIOS": "paging_expected_current_vios",
        "LIVE_TEST_PAGING_WRITER_WINDOW": "paging_writer_window",
        "LIVE_TEST_ACCELERATOR_QOS_REQUEST_JSON": "accelerator_qos_request_json",
        "LIVE_TEST_CREATION_MEMORY_CASE": "creation_memory_case",
        "LIVE_TEST_CREATION_MEMORY_PRIMARY_VIOS_NAME": "creation_memory_primary_vios_name",
        "LIVE_TEST_CREATION_MEMORY_SECONDARY_VIOS_NAME": "creation_memory_secondary_vios_name",
        "LIVE_TEST_CREATION_MEMORY_FRESH_DELETE_AUTHORIZED": "creation_memory_fresh_delete_authorized",
        "LIVE_TEST_CREATION_MEMORY_LAYOUT_HPT_RATIO": "creation_memory_layout_hpt_ratio",
        "LIVE_TEST_CREATION_MEMORY_LAYOUT_PPT_RATIO": "creation_memory_layout_ppt_ratio",
        "LIVE_TEST_CREATION_MEMORY_LAYOUT_FRESH_VIOS_DELETE_AUTHORIZED": "creation_memory_layout_fresh_vios_delete_authorized",
        "LIVE_TEST_PARTITION_PROFILE_TARGET": "partition_profile_target",
        "LIVE_TEST_PARTITION_PROFILE_KIND": "partition_profile_kind",
        "LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW": "partition_profile_writer_window",
        "LIVE_TEST_PARTITION_PROFILE_MEMORY_MIB": "partition_profile_memory_mib",
        "LIVE_TEST_PARTITION_PROFILE_CONTRACT_PACKET": "partition_profile_contract_packet",
        "LIVE_TEST_PARTITION_PROFILE_CONTRACT_SHA256": "partition_profile_contract_sha256",
        "LIVE_TEST_SYSTEM_PROFILE_MEMBERS_JSON": "system_profile_members_json",
        "LIVE_TEST_SYSTEM_PROFILE_WRITER_WINDOW": "system_profile_writer_window",
        "LIVE_TEST_SYSTEM_PROFILE_ACTIVATION_ACTION": "system_profile_activation_action",
        "LIVE_TEST_SYSTEM_PROFILE_CONTINUE_ON_ERROR": "system_profile_continue_on_error",
        "LIVE_TEST_SYSTEM_PROFILE_OWNERSHIP_OVERRIDE": "system_profile_ownership_override",
        network_target.SETTING: "network_target_json",
        "LIVE_TEST_DLPAR_FIXTURE": "dlpar_fixture",
        "LIVE_TEST_NETBOOT_FIXTURE": "netboot_fixture",
        "LIVE_TEST_NATIVE_BOOT_MAC": "native_boot_mac",
        "LIVE_TEST_NATIVE_UBUNTU_ISO_PATH": "native_ubuntu_iso_path",
        "LIVE_TEST_NATIVE_UBUNTU_MEDIA_RESULT": "native_ubuntu_media_result",
        "LIVE_TEST_NATIVE_ROCKY_ISO_PATH": "native_rocky_iso_path",
        "LIVE_TEST_NATIVE_ROCKY_MEDIA_RESULT": "native_rocky_media_result",
        "LIVE_TEST_SCRATCH_VIOS_NAME": "scratch_vios_name",
        "LIVE_TEST_SCRATCH_PVID": "scratch_pvid",
        "LIVE_TEST_SCRATCH_PV_NAME": "scratch_pv_name",
        "LIVE_TEST_SCRATCH_SECOND_PV_NAME": "scratch_second_pv_name",
        "LIVE_TEST_SCRATCH_SECOND_PVID": "scratch_second_pvid",
        "LIVE_TEST_SCRATCH_VG_NAME": "scratch_vg_name",
        "LIVE_TEST_REPOSITORY_RESIZE_GIB": "repository_resize_gib",
        "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME": "dedicated_pcie_system_name",
        "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX": "dedicated_pcie_lpar_prefix",
        "LIVE_TEST_DEDICATED_PCIE_PROFILE_NAME": "dedicated_pcie_profile_name",
        "LIVE_TEST_DEDICATED_PCIE_DRC_INDEX": "dedicated_pcie_drc_index",
        "LIVE_TEST_ACCEPT_PLATFORM_DUMP": "accept_platform_dump",
        "LIVE_TEST_PROFILE_ARTIFACT_SUFFIX_HEX_LENGTH": "profile_artifact_suffix_hex_length",
    }

    #: Settings a release stopped reading. A `.env` still carrying one loads, with
    #: a notice, so retiring a setting does not stop every arm on every host.
    #: `LIVE_TEST_TEST_USER_NAME`: the users arm mints its scratch user's name (#632).
    #: `LIVE_TEST_NETWORK_TEST_LPAR_NAME`: #1361 removed ST9's network-test partition.
    _RETIRED_CONFIG_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"LIVE_TEST_TEST_USER_NAME", "LIVE_TEST_NETWORK_TEST_LPAR_NAME"}
    )

    def fictional_template_keys(self) -> dict[str, str]:
        """Map fields still holding their fictional examples to operator-facing keys."""
        # The dedicated PCIe selector strips its two identifiers even when the
        # operator quotes spaces inside a value. Compare its effective targets.
        names = {
            "dedicated_pcie_system_name": (self.dedicated_pcie_system_name.strip(),),
            "dedicated_pcie_lpar_prefix": (self.dedicated_pcie_lpar_prefix.strip(),),
            "protected_lpar_names": self.protected_lpar_names,
        }
        keys = self._CONFIG_FIELDS | self._OPTIONAL_CONFIG_FIELDS
        matches = {}
        for key, field in keys.items():
            if field in _TEMPLATE_NAMES:
                values = names.get(field, (getattr(self, field),))
                if _TEMPLATE_NAMES[field].intersection(values):
                    matches[field] = key
        return matches

    @classmethod
    def from_env_file(cls, path: Path | None = None) -> LiveTestConfig:
        """Load required live-test identifiers from one authoritative local file."""
        path = path or ENV_FILE
        shared = inputs(path)
        entries, named = shared.entries, shared.named_password
        if entries is None:
            raise ValueError(
                f"live-test configuration file not found: {path}"
            ) from None
        values: dict[str, str] = {}
        duplicates: list[str] = []
        unknown: list[tuple[int, str]] = []
        for line_number, key, value in entries:
            if not key.startswith("LIVE_TEST_"):
                continue
            if key.startswith(ENVIRONMENT_PREFIX):
                # Read separately by `_read_environment`; not a config field.
                continue
            if key in cls._RETIRED_CONFIG_KEYS:
                print(f"{key} (line {line_number}) is retired and ignored")
                continue
            if key not in cls._CONFIG_FIELDS and key not in cls._OPTIONAL_CONFIG_FIELDS:
                unknown.append((line_number, key))
                continue
            if key in values:
                duplicates.append(f"{key} (line {line_number})")
            values[key] = value
        if unknown:
            duplicates.extend(
                f"unknown setting {key} (line {number})"
                for number, key in unknown
                if key != named
            )
        errors = [key for key in cls._CONFIG_FIELDS if not values.get(key)] + duplicates
        if errors:
            raise ValueError("invalid live-test configuration: " + ", ".join(errors))
        parsed = convert_values(values, cls._CONFIG_FIELDS, cls._OPTIONAL_CONFIG_FIELDS)
        validate_values(parsed, cls._CONFIG_FIELDS)
        try:
            network_target.configured(parsed.get("network_target_json", ""))
        except ValueError as error:
            raise LiveInputError(f"invalid live-test configuration: {error}") from None
        return cls(**parsed)


# Only fictional identifiers are reserved. Numeric resource settings and the
# loopback listener in the template are also valid operator choices.
_TEMPLATE_NAMES = {
    "system_name": {LiveTestConfig.system_name},
    "lp3_name": {LiveTestConfig.lp3_name},
    "scratch_name": {LiveTestConfig.scratch_name},
    "dry_run_lpar_name": {LiveTestConfig.dry_run_lpar_name},
    "dry_run_storage_name": {LiveTestConfig.dry_run_storage_name},
    "vdisk_volume_group_name": {LiveTestConfig.vdisk_volume_group_name},
    "protected_lpar_names": set(LiveTestConfig.protected_lpar_names),
    "sriov_profile_name": {LiveTestConfig.sriov_profile_name},
    "iso_path": {LiveTestConfig.iso_path},
    "iso_media_name": {LiveTestConfig.iso_media_name},
    "iso_advertised_host": {LiveTestConfig.iso_advertised_host},
    "dedicated_pcie_system_name": {LiveTestConfig.system_name},
    "dedicated_pcie_lpar_prefix": {"example-lt-609-pcie"},
}


def hmc_identity(config: HMCConfig) -> dict[str, str | int | bool]:
    """Return the non-secret HMC identity bound to a persisted artifact set."""
    return {
        "host": config.host,
        "port": config.port,
        "user": config.user,
        "verify_ssl": config.verify_ssl,
    }


def decode_saved_config(value: Any) -> LiveTestConfig:
    """Decode the canonical JSON form of a live-test configuration."""
    if not isinstance(value, dict):
        raise TypeError("results config must be a JSON object")
    expected = asdict(LiveTestConfig())
    parsed = dict(value)
    parsed.setdefault("accelerator_qos_request_json", "")
    # A results document written before #1030 removed these settings is still a
    # valid restore source; every other field difference remains a mismatch.
    parsed.pop("dry_run_vios_slot", None)
    parsed.pop("dry_run_vios_partition_id", None)
    # And before #632 retired the configured test-user name, or #1377 the
    # network-test partition.
    parsed.pop("test_user", None)
    parsed.pop("nettest_name", None)
    # ST42 settings are optional and disabled in older results documents.
    parsed.setdefault("scratch_vios_name", "")
    parsed.setdefault("scratch_pvid", "")
    parsed.setdefault("scratch_pv_name", "")
    parsed.setdefault("scratch_second_pv_name", "")
    parsed.setdefault("scratch_second_pvid", "")
    parsed.setdefault("scratch_vg_name", "")
    parsed.setdefault("repository_resize_gib", 0)
    parsed.setdefault("profile_artifact_suffix_hex_length", 16)
    for name in (
        "paging_expected_current_vios",
        "paging_writer_window",
        "creation_memory_case",
        "creation_memory_primary_vios_name",
        "creation_memory_secondary_vios_name",
        "creation_memory_fresh_delete_authorized",
        "creation_memory_layout_hpt_ratio",
        "creation_memory_layout_ppt_ratio",
        "creation_memory_layout_fresh_vios_delete_authorized",
        "partition_profile_target",
        "partition_profile_kind",
        "partition_profile_writer_window",
        "partition_profile_memory_mib",
        "partition_profile_contract_packet",
        "partition_profile_contract_sha256",
        "system_profile_members_json",
        "system_profile_writer_window",
        "system_profile_activation_action",
        "system_profile_continue_on_error",
        "system_profile_ownership_override",
        "network_target_json",
        "dlpar_fixture",
        "netboot_fixture",
        "native_boot_mac",
        "native_ubuntu_iso_path",
        "native_ubuntu_media_result",
        "native_rocky_iso_path",
        "native_rocky_media_result",
    ):
        parsed.setdefault(name, expected[name])
    if set(parsed) != set(expected):
        raise ValueError("results config fields do not match LiveTestConfig")
    protected = parsed["protected_lpar_names"]
    if not isinstance(protected, list) or not all(
        isinstance(name, str) for name in protected
    ):
        raise TypeError(
            "results config protected_lpar_names must be an array of strings"
        )
    parsed["protected_lpar_names"] = tuple(protected)
    for name, expected_value in expected.items():
        if name != "protected_lpar_names" and type(parsed[name]) is not type(
            expected_value
        ):
            raise TypeError(f"results config {name} has the wrong JSON type")
    if parsed["profile_artifact_suffix_hex_length"] not in (12, 16):
        raise ValueError(
            "results config profile_artifact_suffix_hex_length must be 12 or 16"
        )
    LparMemoryLayout(
        hpt_ratio=parsed["creation_memory_layout_hpt_ratio"] or None,
        ppt_ratio=parsed["creation_memory_layout_ppt_ratio"] or None,
    )
    return LiveTestConfig(**parsed)
