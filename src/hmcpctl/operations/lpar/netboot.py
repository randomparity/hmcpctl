"""Verify the network boot device on a contained partition profile."""

from __future__ import annotations

from html import unescape
from typing import Any

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    build_job_request,
    job_outcome,
    wait_for_submitted_job,
)
from hmcpctl.xmlutil import leaf_text


def _device_result(job: dict[str, Any]) -> str:
    results = job["Resource"].get("Results")
    parameters = results.get("JobParameter") if isinstance(results, dict) else None
    if not isinstance(parameters, list):
        parameters = [parameters]
    values = [
        leaf_text(item.get("ParameterValue"))
        for item in parameters
        if isinstance(item, dict) and leaf_text(item.get("ParameterName")) == "result"
    ]
    if len(values) != 1 or not isinstance(values[0], str):
        raise HMCError("GetNetworkBootDevices must return one XML result parameter")
    payload = values[0].strip()
    if payload.startswith("&lt;"):
        payload = unescape(payload)
    if payload.startswith("<![CDATA[") and payload.endswith("]]>"):
        payload = payload[9:-3].strip()
    return payload


def _matching_location(job: dict[str, Any], adapter_mac: str) -> str:
    try:
        root = ET.fromstring(_device_result(job))
    except (ET.ParseError, DefusedXmlException) as exc:
        raise HMCError("GetNetworkBootDevices returned invalid device XML") from exc
    mac = adapter_mac.casefold()
    spellings = {mac, mac.replace(":", ""), mac.replace(":", "-")}
    matches = [
        node
        for node in root.iter()
        if node.tag.rsplit("}", 1)[-1] == "NetworkBootDevice"
        and len(node.findall("{*}MACAddressValue")) == 1
        and (node.findtext("{*}MACAddressValue") or "").strip().casefold() in spellings
    ]
    if len(matches) != 1:
        raise HMCError("GetNetworkBootDevices requires one device matching adapter_mac")
    locations = matches[0].findall("{*}LocationCode")
    if len(locations) != 1 or not (locations[0].text or "").strip():
        raise HMCError(
            "GetNetworkBootDevices matched a device without a unique LocationCode"
        )
    return (locations[0].text or "").strip()


async def verified_boot_location(
    hmc: HMCClient,
    lpar_uuid: str,
    profile_uuid: str,
    adapter_mac: str,
    *,
    timeout_seconds: int,
    poll_interval: int,
) -> str:
    """Return the location the HMC reports for exactly one matching profile MAC."""
    operation = "GetNetworkBootDevices"
    submitted = await hmc.submit_job(
        f"/rest/api/uom/LogicalPartition/{lpar_uuid}/do/{operation}",
        build_job_request(
            operation,
            "LogicalPartition",
            {"LogicalPartitionProfileUUID": profile_uuid},
            root_version="V1_1_0",
        ),
        accept="*/*",
    )
    job = await wait_for_submitted_job(
        hmc, submitted, True, timeout_seconds, poll_interval
    )
    outcome = job_outcome(operation, job)
    if job is None or outcome.status not in SUCCESSFUL_JOB_STATUSES:
        raise HMCError(
            f"{operation} did not complete successfully (status {outcome.status!r})"
        )
    return _matching_location(job, adapter_mac)
