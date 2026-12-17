"""SSH inventory commands for physical I/O, Fibre Channel, and SEA resources."""

from __future__ import annotations

import csv
import re
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, Literal, get_args

from ..config import HMCConfig
from ..documents.native_records import build_filter
from ..errors import HMCCLIError
from .commands import HMC_NO_RESULTS, _parse_lshwres_output, parse_hmc_result_rows
from .transport import run_hmc_command

# The default slot listing prints pci_class as four upper-case hex digits (V10R3).
_IO_SLOT_PCI_CLASS = {"eth": "0200", "sas": "0104", "san": "0C04", "nvme": "0108"}
PciClass = Literal["all", "eth", "sas", "san", "nvme"]
_VALID_PCI_CLASSES = frozenset(get_args(PciClass))


async def list_io_slots(
    config: HMCConfig, system_name: str, pci_class: PciClass = "all"
) -> list[dict[str, Any]]:
    """List physical I/O slots on *system_name* via SSH."""
    if pci_class not in _VALID_PCI_CLASSES:
        valid = ", ".join(sorted(_VALID_PCI_CLASSES))
        raise ValueError(f"Invalid pci_class {pci_class!r}. Must be one of: {valid}")
    command = f"lshwres -r io --rsubtype slot -m {shlex.quote(system_name)}"
    slots = _parse_lshwres_output(await run_hmc_command(config, command))
    if pci_class == "all":
        return slots
    return [
        slot for slot in slots if slot.get("pci_class") == _IO_SLOT_PCI_CLASS[pci_class]
    ]


async def list_dedicated_pcie_slot_rows(
    config: HMCConfig, system_name: str
) -> list[dict[str, str]]:
    """Read the exact dedicated-slot projection admitted by ADR 0053."""
    fields = ("drc_index", "description", "lpar_name")
    command = f"lshwres -r io --rsubtype slot -m {shlex.quote(system_name)} -F {','.join(fields)} --header"
    return parse_hmc_result_rows(
        await run_hmc_command(config, command), fields, "dedicated PCIe slot inventory"
    )


def _virtual_slot_number(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]*", value) is not None


def _virtual_slot_row_readable(row: Mapping[str, str]) -> bool:
    """Check the common vSCSI and vFC slot identity fields."""
    name = row.get("lpar_name")
    if not isinstance(name, str) or not name.strip():
        return False
    if row.get("adapter_type") not in ("client", "server"):
        return False
    return (
        _virtual_slot_number(row.get("lpar_id"))
        and _virtual_slot_number(row.get("slot_num"))
        and all(
            row.get(field) == "any" or _virtual_slot_number(row.get(field))
            for field in ("remote_lpar_id", "remote_slot_num")
        )
    )


def _virtual_slots_consistent(
    rows: Sequence[Mapping[str, str]],
    *,
    known_partitions: Sequence[tuple[str, str]] = (),
) -> bool:
    """A partition has one name and ID, and each local slot occurs once."""
    slots: set[tuple[str, str]] = set()
    partitions = list(known_partitions)
    for row in rows:
        if not _virtual_slot_row_readable(row):
            return False
        slot = row["lpar_id"], row["slot_num"]
        if slot in slots:
            return False
        slots.add(slot)
        partitions.append((row["lpar_id"], row["lpar_name"]))
        remote = row.get("remote_lpar_name")
        if remote and remote != "any" and row["remote_lpar_id"] != "any":
            partitions.append((row["remote_lpar_id"], remote))
    return _partition_names_consistent(partitions)


def _partition_names_consistent(partitions: list[tuple[str, str]]) -> bool:
    names: dict[str, str] = {}
    identifiers: dict[str, str] = {}
    for identifier, name in partitions:
        if (
            not _virtual_slot_number(identifier)
            or not isinstance(name, str)
            or not name.strip()
        ):
            return False
        if names.setdefault(identifier, name) != name:
            return False
        if identifiers.setdefault(name, identifier) != identifier:
            return False
    return True


def _fc_record(line: str) -> dict[str, str]:
    """Reject ambiguous fields before the dictionary loses duplicate keys."""
    try:
        pairs = next(csv.reader([line], strict=True))
    except csv.Error as error:
        raise HMCCLIError("Malformed Fibre Channel inventory CSV") from error
    row = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        key = name.strip()
        if not key or not separator or key in row:
            raise HMCCLIError("Missing or repeated Fibre Channel inventory field")
        row[key] = value.strip()
    return row


async def list_fc_ports(
    config: HMCConfig, system_name: str, lpar_name: str | None = None
) -> list[dict[str, str]]:
    """List Virtual Fibre Channel adapters via SSH."""
    command = (
        f"lshwres -r virtualio --rsubtype fc --level lpar -m {shlex.quote(system_name)}"
    )
    if lpar_name:
        command += f" --filter {shlex.quote(build_filter([('lpar_names', lpar_name)]))}"
    text = (await run_hmc_command(config, command)).strip()
    if text == HMC_NO_RESULTS:
        return []
    if not text:
        raise HMCCLIError(
            "Blank Fibre Channel inventory, expected records or no-results message"
        )
    rows = [_fc_record(line.strip()) for line in text.splitlines() if line.strip()]
    if not _virtual_slots_consistent(rows):
        raise HMCCLIError("Invalid or contradictory Fibre Channel slot inventory")
    return rows


async def list_sea_adapters(
    config: HMCConfig, system_name: str, lpar_name: str | None = None
) -> list[dict[str, str]]:
    """List Shared Ethernet Adapter virtual Ethernet ports via SSH."""
    fields = "lpar_name,port_vlan_id,vswitch,state,trunk_priority"
    command = f"lshwres -r virtualio --rsubtype eth --level lpar -m {shlex.quote(system_name)} -F {fields}"
    if lpar_name:
        command += f" --filter {shlex.quote(build_filter([('lpar_names', lpar_name)]))}"
    raw = await run_hmc_command(config, command)
    if raw.strip() in {"", HMC_NO_RESULTS}:
        return []
    keys = fields.split(",")
    return [
        dict(zip(keys, line.split(",", len(keys) - 1)))
        for line in raw.strip().splitlines()
    ]
