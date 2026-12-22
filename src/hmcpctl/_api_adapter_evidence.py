"""Independent, per-read corroboration for a missing client adapter collection."""

from __future__ import annotations

import csv
import re
import shlex
from typing import Literal

import httpx

from hmcpctl import _api_inventory as inventory
from hmcpctl._api_xml import scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_resolution import system_operating
from hmcpctl.client.core import HMCClient
from hmcpctl.client.volume_group_inventory import _check_links
from hmcpctl.errors import HMCCLIError, HMCError
from hmcpctl.operations.lpar.ownership import MutationTarget
from hmcpctl.ssh import transport
from hmcpctl.ssh.commands import HMC_NO_RESULTS


async def _system_mtms(hmc: HMCClient, target: MutationTarget) -> str:
    uuid = target.system_uuid
    result = await inventory._system_document(hmc, uuid)
    if (
        not result
        or scalar(result[1], "SystemName") != target.system
        or not system_operating(scalar(result[1], "State"))
    ):
        raise ValueError("Missing or changed managed system")
    entry, node = result
    if entry is not None:
        _check_links(
            entry,
            {f"/rest/api/uom/ManagedSystem/{resource_uuid_key(uuid)}"},
            hmc._rest_base_url,
        )
    inventory._managed_entry(entry, node, uuid)
    parts = [
        scalar(node, "MachineTypeModelAndSerialNumber/" + name) or ""
        for name in ("MachineType", "Model", "SerialNumber")
    ]
    if not all(re.fullmatch("[A-Za-z0-9]+", part) for part in parts):
        raise ValueError("Missing or ambiguous managed system MTMS")
    return "{}-{}*{}".format(*parts)


async def _cli_system(hmc: HMCClient, target: MutationTarget) -> str:
    uuid = target.system_uuid
    summaries = await inventory._summaries(hmc)
    summary = inventory._select_system_summary(summaries, target.system)
    if (
        not summary
        or resource_uuid_key(summary["UUID"]) != resource_uuid_key(uuid)
        or not system_operating(summary.get("State"))
    ):
        raise ValueError("Changed managed system summary")
    mtms = await _system_mtms(hmc, target)
    if summary.get("MTMS", mtms) != mtms or any(
        row is not summary and isinstance(row, dict) and row.get("MTMS") == mtms
        for row in summaries
    ):
        raise ValueError("Conflicting managed system MTMS")
    return shlex.quote(mtms)


async def _read_line(hmc: HMCClient, command: str) -> str:
    output = await transport.run_hmc_command(
        hmc.config, command, include_stderr=True, max_output_bytes=4096
    )
    line = (
        output.removesuffix("\r\n")
        if output.endswith("\r\n")
        else output.removesuffix("\n")
    )
    if not line or "\n" in line or "\r" in line:
        raise ValueError("Expected one CLI result")
    return line


async def _check_partition(
    hmc: HMCClient, command: str, target: MutationTarget
) -> None:
    line = await _read_line(hmc, command)
    name, number, uuid, state, applied = next(csv.reader([line], strict=True))
    if (
        name != target.name
        or number != str(target.number)
        or resource_uuid_key(uuid) != resource_uuid_key(target.uuid)
        or state != "Not Activated"
        or applied != "1"
    ):
        raise ValueError("Partition identity or configuration changed")


def _require_inactive_empty(response: httpx.Response, target: MutationTarget) -> None:
    conflicting = {"transfer-encoding", "content-encoding", "warning"}
    if (
        response.content
        or response.headers.get("content-length", "0") != "0"
        or conflicting.intersection(response.headers)
        or target.state != "not activated"
        or target.number is None
        or target.number < 1
    ):
        raise HMCError("Incomplete adapter evidence. Refresh the inactive partition.")


async def prove_empty(
    hmc: HMCClient,
    target: MutationTarget,
    response: httpx.Response,
    kind: Literal["eth", "scsi"],
) -> None:
    """Require a clean 204 and bracket an independent absence check with identity reads."""
    _require_inactive_empty(response, target)
    try:
        system = await _cli_system(hmc, target)
        selection = f"--filter lpar_ids={target.number}"
        identity = (
            f"lssyscfg -r lpar -m {system} {selection} "
            "-F name,lpar_id,uuid,state,resource_config"
        )
        fields = (
            f"eth --level lpar {selection} -F lpar_id,slot_num"
            if kind == "eth"
            else f"scsi {selection} -F lpar_id,slot_num,adapter_type"
        )
        await _check_partition(hmc, identity, target)
        result = await _read_line(
            hmc, f"lshwres -r virtualio -m {system} --rsubtype {fields}"
        )
        if result != HMC_NO_RESULTS:
            raise ValueError("No independent proof of empty inventory")
        await _check_partition(hmc, identity, target)
    except (HMCCLIError, ValueError, csv.Error):
        raise HMCError(
            f"Cannot corroborate empty {kind} inventory. Refresh partition and CLI evidence."
        ) from None
