"""Verify the network boot device on a contained partition profile."""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from urllib.parse import urlsplit

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    Netboot,
    build_job_request,
    canonical_job_path,
    job_outcome,
    power_on_lpar_job,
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
    return unescape(payload) if payload.startswith("&lt;") else payload


def _matching_location(job: dict[str, Any], adapter_mac: str) -> str:
    try:
        root = ET.fromstring(_device_result(job))
    except (ET.ParseError, DefusedXmlException) as exc:
        raise HMCError("GetNetworkBootDevices returned invalid device XML") from exc
    mac = adapter_mac.casefold()
    spellings = {mac, mac.replace(":", ""), mac.replace(":", "-")}
    devices: list[tuple[str, str]] = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "NetworkBootDevice":
            continue
        fields = []
        for name in ("MACAddressValue", "LocationCode"):
            values = node.findall(f"{{*}}{name}")
            if len(values) != 1 or len(values[0]) or not (values[0].text or "").strip():
                raise HMCError(
                    f"GetNetworkBootDevices requires one scalar {name} per device"
                )
            fields.append((values[0].text or "").strip())
        devices.append((fields[0].casefold(), fields[1]))
    matches = [location for observed, location in devices if observed in spellings]
    if len(matches) != 1 or sum(location == matches[0] for _, location in devices) != 1:
        raise HMCError(
            "GetNetworkBootDevices requires one device and location matching adapter_mac"
        )
    return matches[0]


def _discovery_id(job: dict[str, Any] | None) -> str:
    resource = (job or {}).get("Resource")
    identifier = resource.get("JobID") if isinstance(resource, dict) else None
    if not isinstance(identifier, str) or not re.fullmatch(
        r"[a-zA-Z0-9_-]+", identifier
    ):
        raise HMCError("GetNetworkBootDevices returned no valid JobID")
    link = (job or {}).get("link")
    if link is not None and (
        not isinstance(link, str)
        or canonical_job_path(urlsplit(link).path.rstrip("/"))
        != f"/rest/api/uom/jobs/{identifier}"
    ):
        raise HMCError(
            "GetNetworkBootDevices returned a link inconsistent with its JobID"
        )
    return identifier


async def _verified_boot_location(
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
    identifier = _discovery_id(submitted)
    job = await hmc.wait_for_job_entry(identifier, timeout_seconds, poll_interval)
    if _discovery_id(job) != identifier:
        raise HMCError(
            "GetNetworkBootDevices completed JobID differs from the submitted JobID"
        )
    outcome = job_outcome(operation, job)
    if job is None or outcome.status not in SUCCESSFUL_JOB_STATUSES:
        raise HMCError(
            f"{operation} did not complete successfully (status {outcome.status!r})"
        )
    return _matching_location(job, adapter_mac)


async def require_netboot_target(hmc: HMCClient, lpar_uuid: str) -> None:
    """Require the inactive AIX/Linux state proven by the protocol experiment."""
    target = await hmc.get_uom("LogicalPartition", lpar_uuid)
    resource = (target or {}).get("Resource")
    if (
        not isinstance(resource, dict)
        or leaf_text(resource.get("PartitionType")) != "AIX/Linux"
    ):
        raise ValueError("PowerOn netboot requires a verified AIX/Linux partition")
    state = leaf_text(resource.get("PartitionState"))
    if not isinstance(state, str) or state.strip().lower() != "not activated":
        raise HMCError(
            "PowerOn netboot requires a not activated partition", status_code=409
        )


async def submit_netboot(
    hmc: HMCClient,
    lpar_uuid: str,
    profile_uuid: str,
    netboot: Netboot,
    *,
    timeout_seconds: int,
    poll_interval: int,
) -> dict[str, Any] | None:
    """Select the profile's adapter and submit the request-scoped boot envelope."""
    location = await _verified_boot_location(
        hmc,
        lpar_uuid,
        profile_uuid,
        netboot.adapter_mac,
        timeout_seconds=timeout_seconds,
        poll_interval=poll_interval,
    )
    document = power_on_lpar_job(
        profile_uuid=profile_uuid,
        operation_type="netboot",
        netboot=netboot,
        slot_physical_location_code=location,
    )
    return await hmc.submit_job(
        f"/rest/api/uom/LogicalPartition/{lpar_uuid}/do/PowerOn",
        document,
        schema_version="V1_2_0",
        accept="*/*",
    )
