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


def _parameter_values(container: object, name: str) -> list[object]:
    parameters = (
        container.get("JobParameter", []) if isinstance(container, dict) else []
    )
    if not isinstance(parameters, list):
        parameters = [parameters]
    values = []
    for item in parameters:
        if not isinstance(item, dict):
            raise HMCError("GetNetworkBootDevices returned a malformed JobParameter")
        key = leaf_text(item.get("ParameterName"))
        if not isinstance(key, str) or not key.strip():
            raise HMCError("GetNetworkBootDevices requires a scalar ParameterName")
        if key == name:
            values.append(leaf_text(item.get("ParameterValue")))
    return values


def _device_result(job: dict[str, Any]) -> str:
    values = _parameter_values(job["Resource"].get("Results"), "result")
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


def _job_container(resource: dict[str, Any], key: str) -> dict[str, Any]:
    value = resource.get(key, {})
    if not isinstance(value, dict):
        raise HMCError(f"GetNetworkBootDevices returned a malformed {key}")
    return value


def _check_discovery_request(
    resource: dict[str, Any], lpar_uuid: str, profile_uuid: str
) -> None:
    """Compare any request identity echoed by the HMC with the submitted request."""
    operation = "GetNetworkBootDevices"
    if "RequestURL" in resource:
        href = _job_container(resource, "RequestURL").get("href")
        expected = f"LogicalPartition/{lpar_uuid}/do/{operation}".casefold()
        if not isinstance(href, str) or urlsplit(href).path.casefold() not in {
            expected,
            f"/rest/api/uom/{expected}",
        }:
            raise HMCError(f"{operation} returned a different RequestURL")

    request = _job_container(resource, "JobRequestInstance")
    requested = _job_container(request, "RequestedOperation")
    for container, key, expected_value in (
        (resource, "TargetUuid", lpar_uuid),
        (requested, "OperationName", operation),
        (requested, "GroupName", "LogicalPartition"),
    ):
        if (
            key in container
            and str(leaf_text(container[key])).casefold() != expected_value.casefold()
        ):
            raise HMCError(f"{operation} returned a different {key}")
    profiles = _parameter_values(
        _job_container(request, "JobParameters"), "LogicalPartitionProfileUUID"
    )
    if profiles and (
        len(profiles) != 1 or str(profiles[0]).casefold() != profile_uuid.casefold()
    ):
        raise HMCError(f"{operation} returned a different LogicalPartitionProfileUUID")


def _discovery_id(job: dict[str, Any] | None, lpar_uuid: str, profile_uuid: str) -> str:
    resource = (job or {}).get("Resource")
    if not isinstance(resource, dict):
        raise HMCError("GetNetworkBootDevices returned no valid JobID")
    identifier = resource.get("JobID")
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
    _check_discovery_request(resource, lpar_uuid, profile_uuid)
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
        require_single_entry=True,
    )
    identifier = _discovery_id(submitted, lpar_uuid, profile_uuid)
    job = await hmc.wait_for_job_entry(
        identifier, timeout_seconds, poll_interval, require_single_entry=True
    )
    if job is None:
        raise HMCError(
            f"{operation} job {identifier} was not found; inspect it with hmc_get_job"
        )
    if _discovery_id(job, lpar_uuid, profile_uuid) != identifier:
        raise HMCError(
            "GetNetworkBootDevices completed JobID differs from the submitted JobID"
        )
    outcome = job_outcome(identifier, job)
    if outcome.status not in SUCCESSFUL_JOB_STATUSES:
        detail = (
            "polling timed out"
            if outcome.timed_out
            else "did not complete successfully"
        )
        raise HMCError(
            f"{operation} job {identifier} {detail} (status {outcome.status!r}); "
            "inspect it with hmc_get_job"
        )
    return _matching_location(job, adapter_mac)


async def _require_netboot_target(hmc: HMCClient, lpar_uuid: str) -> None:
    """Require the inactive AIX/Linux state proven by the protocol experiment."""
    target = await hmc.get_uom("LogicalPartition", lpar_uuid)
    resource = (target or {}).get("Resource")
    if (
        not isinstance(resource, dict)
        or target is None
        or target.get("ResourceType") != "LogicalPartition"
    ):
        raise HMCError("PowerOn netboot requires a verified LogicalPartition identity")
    identifiers = [
        value
        for value in (target.get("UUID"), leaf_text(resource.get("PartitionUUID")))
        if value is not None
    ]
    if not identifiers or any(
        not isinstance(value, str) or value.casefold() != lpar_uuid.casefold()
        for value in identifiers
    ):
        raise HMCError(
            "PowerOn netboot partition identity does not match the requested UUID"
        )
    if leaf_text(resource.get("PartitionType")) != "AIX/Linux":
        raise ValueError("PowerOn netboot requires a verified AIX/Linux partition")
    state = leaf_text(resource.get("PartitionState"))
    if not isinstance(state, str) or state.strip().lower() != "not activated":
        raise HMCError(
            "PowerOn netboot requires a not activated partition", status_code=409
        )


async def _submit_netboot(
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
