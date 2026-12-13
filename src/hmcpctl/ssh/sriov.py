"""SSH commands for SR-IOV inventory and logical-port mutation."""

from __future__ import annotations

import csv
import re
import shlex
from typing import Literal, get_args

from ..config import HMCConfig
from ..documents.native_records import build_attribute_record, build_filter
from .commands import HMC_NO_RESULTS, _parse_lshwres_output, parse_hmc_result_rows
from .transport import HMCCLIError, run_hmc_command

SriovMode = Literal["sriov", "dedicated"]
_VALID_SRIOV_MODES = frozenset(get_args(SriovMode))
_PHYSICAL_PORT_LEVELS = ("roce", "ethc", "eth")
_SRIOV_LOGICAL_FIELDS = (
    "config_id",
    "lpar_name",
    "lpar_id",
    "lpar_state",
    "adapter_id",
    "logical_port_id",
    "logical_port_type",
    "phys_port_id",
    "functional_state",
    "capacity",
    "max_capacity",
)


def validate_sriov_mode(mode: SriovMode) -> SriovMode:
    if mode not in _VALID_SRIOV_MODES:
        raise ValueError(
            f"Invalid mode {mode!r}. Must be one of: {', '.join(sorted(_VALID_SRIOV_MODES))}"
        )
    return mode


def validate_adapter_id(adapter_id: str) -> str:
    """Require an SR-IOV adapter_id the HMC can list: a positive decimal.

    A dedicated-mode adapter lists ``adapter_id`` as ``null`` (V10R3, #1202), so
    that text names no adapter.
    """
    if not adapter_id.isascii() or not adapter_id.isdecimal() or int(adapter_id) <= 0:
        raise ValueError(
            f"adapter_id must be a positive decimal ID, got {adapter_id!r}"
        )
    return adapter_id


def _parse_admitted_rows(output: str, fields: tuple[str, ...]) -> list[dict[str, str]]:
    return parse_hmc_result_rows(output, fields, "SR-IOV inventory")


async def _inventory_command(config: HMCConfig, command: str, bound: int | None) -> str:
    if bound is None:
        return await run_hmc_command(config, command)
    return await run_hmc_command(config, command, max_output_bytes=bound)


async def list_sriov_adapter_rows(
    config: HMCConfig, system_name: str, *, max_output_bytes: int | None = None
) -> list[dict[str, str]]:
    fields = (
        "adapter_id",
        "slot_id",
        "config_state",
        "functional_state",
        "phys_loc",
        "phys_ports",
        "logical_ports",
        "adapter_max_logical_ports",
        "sriov_status",
    )
    command = f"lshwres -r sriov --rsubtype adapter -m {shlex.quote(system_name)} -F {','.join(fields)} --header"
    output = await _inventory_command(config, command, max_output_bytes)
    return _parse_admitted_rows(output, fields)


async def read_sriov_environment(
    config: HMCConfig, system_name: str, *, max_output_bytes: int | None = None
) -> tuple[str, str]:
    command = f"lssyscfg -r sys -m {shlex.quote(system_name)} -F type_model"
    version = await _inventory_command(config, "lshmc -V", max_output_bytes)
    model = await _inventory_command(config, command, max_output_bytes)
    return version.strip(), model.strip()


async def list_sriov_physical_port_rows(
    config: HMCConfig,
    system_name: str,
    adapter_id: str,
    *,
    max_output_bytes: int | None = None,
) -> list[dict[str, str]]:
    fields = (
        "adapter_id",
        "phys_port_id",
        "phys_port_type",
        "phys_port_loc",
        "state",
        "config_logical_ports",
        "phys_port_max_logical_ports",
        "curr_eth_logical_ports",
        "min_eth_capacity_granularity",
    )
    # ADR 0183: a port lists at its own type level, and one V11R2 adapter lists
    # ports at both eth and ethc, so read every level and merge the rows.
    commands = [
        f"lshwres -r sriov --rsubtype physport -m {shlex.quote(system_name)} --level {level} --filter {shlex.quote(build_filter([('adapter_ids', adapter_id)]))} -F {','.join(fields)} --header"
        for level in _PHYSICAL_PORT_LEVELS
    ]
    validate_adapter_id(adapter_id)
    outputs = [
        await _inventory_command(config, command, max_output_bytes)
        for command in commands
    ]
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for level, output in zip(_PHYSICAL_PORT_LEVELS, outputs, strict=True):
        for row in _parse_admitted_rows(output, fields):
            if max_output_bytes is not None:
                _check_physical_row(level, row, seen)
            if row["adapter_id"] != adapter_id:
                raise HMCCLIError(
                    f"physical port row adapter_id does not match {adapter_id!r}"
                )
            if row["phys_port_id"] in seen:
                raise HMCCLIError(
                    f"physical port {row['phys_port_id']} is listed at more than one level"
                )
            seen.add(row["phys_port_id"])
            result.append(row)
    return result


async def list_sriov_configured_logical_port_rows(
    config: HMCConfig,
    system_name: str,
    adapter_id: str,
    *,
    max_output_bytes: int | None = None,
) -> list[dict[str, str]]:
    command = f"lshwres -r sriov --rsubtype logport -m {shlex.quote(system_name)} --level eth --filter {shlex.quote(build_filter([('adapter_ids', adapter_id)]))} -F {','.join(_SRIOV_LOGICAL_FIELDS)} --header"
    output = await _inventory_command(config, command, max_output_bytes)
    return _parse_admitted_rows(output, _SRIOV_LOGICAL_FIELDS)


def _check_physical_row(level: str, row: dict[str, str], seen: set[str]) -> None:
    if row["phys_port_id"] in seen:
        raise HMCCLIError("Duplicate SR-IOV physical port. Check inventory.")
    if row["phys_port_type"] != level:
        raise HMCCLIError("Unexpected SR-IOV physical port type. Check the level.")


def _default_command(system: str) -> str:
    return f"lshwres -r sriov --rsubtype logport -m {shlex.quote(system)}"


def _strict_record(line: str) -> dict[str, str]:
    try:
        pairs = next(csv.reader([line], strict=True))
    except csv.Error:
        raise HMCCLIError("Malformed SR-IOV record. Check the listing.") from None
    row: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        if not separator or not re.fullmatch("[a-z][a-z0-9_]*", key) or key in row:
            raise HMCCLIError("Invalid or duplicate SR-IOV key. Check the listing.")
        row[key] = value
    return row


async def _default_logical_ports(
    config: HMCConfig, system: str, max_output_bytes: int
) -> list[dict[str, str]]:
    output = await _inventory_command(
        config, _default_command(system), max_output_bytes
    )
    if output.strip() == HMC_NO_RESULTS:
        return []
    if not output.strip():
        raise HMCCLIError("Blank SR-IOV listing. Check the logical ports.")
    return [_strict_record(line) for line in output.splitlines() if line.strip()]


async def list_sriov_unconfigured_logical_port_rows(
    config: HMCConfig, system_name: str
) -> list[dict[str, str]]:
    rows = _parse_lshwres_output(
        await run_hmc_command(config, _default_command(system_name))
    )
    return [dict(row) for row in rows if row.get("logical_port_type") == "unconfigured"]


async def read_sriov_lpar_state(
    config: HMCConfig, system_name: str, lpar_name: str
) -> dict[str, str]:
    fields = ("name", "lpar_id", "state", "rmc_state")
    command = f"lssyscfg -r lpar -m {shlex.quote(system_name)} --filter {shlex.quote(build_filter([('lpar_names', lpar_name)]))} -F {','.join(fields)} --header"
    rows = _parse_admitted_rows(await run_hmc_command(config, command), fields)
    if len(rows) != 1:
        raise HMCCLIError(
            f"Expected one LPAR state row for {lpar_name!r}; got {len(rows)}"
        )
    return rows[0]


async def read_sriov_profile_ports(
    config: HMCConfig, system_name: str, lpar_name: str, profile_name: str
) -> dict[str, str]:
    fields = ("name", "sriov_eth_logical_ports")
    command = f"lssyscfg -r prof -m {shlex.quote(system_name)} --filter {shlex.quote(build_filter([('lpar_names', lpar_name), ('profile_names', profile_name)]))} -F {','.join(fields)}"
    lines = [
        line.strip()
        for line in (await run_hmc_command(config, command)).splitlines()
        if line.strip()
    ]
    if len(lines) != 1:
        raise HMCCLIError(
            f"Expected one SR-IOV profile row for {profile_name!r}; got {len(lines)}"
        )
    name, _, ports = lines[0].partition(",")
    return {"name": name.strip(), "sriov_eth_logical_ports": ports.strip()}


async def assign_sriov_logical_port_dynamic(
    config: HMCConfig,
    system_name: str,
    lpar_name: str,
    adapter_id: str,
    physical_port_id: str,
    logical_port_id: str,
    capacity: str,
) -> str:
    record = build_attribute_record(
        [
            ("adapter_id", adapter_id),
            ("phys_port_id", physical_port_id),
            ("logical_port_id", logical_port_id),
            ("logical_port_type", "eth"),
            ("capacity", capacity),
        ]
    )
    return await run_hmc_command(
        config,
        f"chhwres -r sriov --rsubtype logport -m {shlex.quote(system_name)} -o a -p {shlex.quote(lpar_name)} -a {shlex.quote(record)}",
    )


async def unassign_sriov_logical_port_profile(
    config: HMCConfig, system_name: str, lpar_name: str, profile_name: str
) -> str:
    record = build_attribute_record(
        [
            ("name", profile_name),
            ("lpar_name", lpar_name),
            ("sriov_eth_logical_ports", "none"),
        ]
    )
    return await run_hmc_command(
        config,
        f"chsyscfg -r prof -m {shlex.quote(system_name)} -i {shlex.quote(record)}",
    )
