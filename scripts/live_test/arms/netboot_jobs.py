"""Private ST77 observation of the product client's two typed job submissions."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from urllib.parse import urlsplit

from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import DiscoveryJobIdentity
from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    build_job_request,
    power_on_lpar_job,
)
from hmcpctl.jobs.core import canonical_job_path
from hmcpctl.operations.lpar.netboot import _matching_location

PHASES = (
    "discovery intent",
    "discovery receipt",
    "discovery terminal",
    "post-discovery fixture",
    "switch invitation intent",
    "switch accepted",
    "post-switch fixture",
    "directed submission intent",
    "directed receipt",
    "directed terminal",
    "running fixture",
    "console open intent",
    "passive console ready",
)
_JOB = re.compile(r"[a-zA-Z0-9_-]{1,256}")


def binding(baseline):
    encoded = json.dumps(baseline, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def valid_id(value):
    return isinstance(value, str) and _JOB.fullmatch(value) is not None


def raw_id(entry):
    resource = entry.get("Resource") if isinstance(entry, dict) else None
    value = resource.get("JobID") if isinstance(resource, dict) else None
    if not valid_id(value):
        raise ValueError("ST77 job receipt has no valid explicit JobID")
    return value


def check_href(href, identifier, config):
    if href is None:
        return
    if (
        not isinstance(href, str)
        or not href.isascii()
        or not href.isprintable()
        or any(c.isspace() for c in href)
        or len(href) > 2048
    ):
        raise ValueError("Invalid ST77 job link")
    parsed = urlsplit(href)
    same_authority = (
        parsed.scheme == "https"
        and parsed.hostname == config.host.casefold()
        and (443 if parsed.port is None else parsed.port) == config.port
        and parsed.username is None
        and parsed.password is None
    )
    if (
        not (
            same_authority
            or (not parsed.scheme and not parsed.netloc and href.startswith("/rest/"))
        )
        or "?" in href
        or "#" in href
        or "%" in href
        or "\\" in href
        or canonical_job_path(parsed.path) != f"/rest/api/uom/jobs/{identifier}"
    ):
        raise ValueError("ST77 job link differs from the original HMC or JobID")


class ObservedClient(HMCClient):
    """Interpose only on this arm's typed writes and polls; delegate each once."""

    def __init__(self, config, fixture, checkpoint):
        super().__init__(config)
        self.fixture = fixture
        self.checkpoint = checkpoint
        self.discovery = DiscoveryJobIdentity(fixture.partition, fixture.profile_uuid)
        self.next_phase = 0
        self.discovery_id = None
        self.directed_id = None
        self.location = None
        self.assignment = None
        self.prepare_directed = None
        self.readiness = None
        self.terminal_time = None
        self.discovery_time = None

    def advance(self, name, **values):
        if self.next_phase >= len(PHASES) or PHASES[self.next_phase] != name:
            raise ValueError("Unexpected ST77 job phase")
        self.checkpoint(name, values)
        self.next_phase += 1

    async def submit_job(
        self,
        job_path,
        job_request_xml,
        *,
        schema_version=None,
        accept="application/atom+xml",
        discovery=None,
    ):
        if job_path == self.discovery.path:
            expected = build_job_request(
                "GetNetworkBootDevices",
                "LogicalPartition",
                {"LogicalPartitionProfileUUID": self.fixture.profile_uuid},
                root_version="V1_1_0",
            )
            if (discovery, job_request_xml, schema_version, accept) != (
                self.discovery,
                expected,
                None,
                "*/*",
            ):
                raise ValueError(
                    "ST77 discovery request differs from the reserved fixture"
                )
            self.advance("discovery intent")
            kind = "discovery"
        else:
            if (
                self.next_phase != PHASES.index("post-discovery fixture")
                or self.location is None
                or self.prepare_directed is None
                or self.discovery_time is None
            ):
                raise ValueError(
                    "Directed submission requires a completed matching discovery"
                )
            expected = power_on_lpar_job(
                profile_uuid=self.fixture.profile_uuid,
                operation_type="netboot",
                netboot=self.fixture.netboot,
                slot_physical_location_code=self.location,
            )
            if (job_path, job_request_xml, schema_version, accept, discovery) != (
                f"/rest/api/uom/LogicalPartition/{self.fixture.partition}/do/PowerOn",
                expected,
                "V1_2_0",
                "*/*",
                None,
            ):
                raise ValueError(
                    "ST77 directed request differs from the verified discovery"
                )
            await self.prepare_directed()
            if job_request_xml != power_on_lpar_job(
                profile_uuid=self.fixture.profile_uuid,
                operation_type="netboot",
                netboot=self.fixture.netboot,
                slot_physical_location_code=self.location,
            ):
                raise ValueError("Pending directed request changed during handoff")
            self.advance(
                "directed submission intent",
                after_discovery_seconds=asyncio.get_running_loop().time()
                - self.discovery_time,
            )
            kind = "directed"
        entry = await super().submit_job(
            job_path,
            job_request_xml,
            schema_version=schema_version,
            accept=accept,
            discovery=discovery,
        )
        if entry is None:
            raise ValueError("ST77 submission returned no receipt")
        identifier = raw_id(entry)
        if kind == "directed":
            if identifier == self.discovery_id:
                raise ValueError("Directed receipt reused the discovery JobID")
            check_href(entry.get("link"), identifier, self.config)
            self.directed_id = identifier
        else:
            self.discovery_id = identifier
        self.advance(kind + " receipt", job_id=identifier)
        return entry

    def check_poll(self, job_id, job_href, discovery):
        if discovery is not None:
            if (
                discovery != self.discovery
                or self.next_phase != PHASES.index("discovery terminal")
                or job_id != self.discovery_id
                or job_href is not None
            ):
                raise ValueError("ST77 discovery poll identity differs")
            return "discovery"
        if (
            self.next_phase != PHASES.index("directed terminal")
            or job_id != self.directed_id
        ):
            raise ValueError("ST77 directed poll identity differs")
        check_href(job_href, job_id, self.config)
        return "directed"

    async def get_job_entry(self, job_id, *, job_href=None, discovery=None):
        kind = self.check_poll(job_id, job_href, discovery)
        entry = await super().get_job_entry(
            job_id, job_href=job_href, discovery=discovery
        )
        if entry is not None:
            if raw_id(entry) != job_id:
                raise ValueError("ST77 returned poll JobID differs")
            if kind == "directed":
                check_href(entry.get("link"), job_id, self.config)
        return entry

    async def wait_for_job_entry(
        self,
        job_id,
        timeout_seconds=300,
        poll_interval=5,
        *,
        job_href=None,
        discovery=None,
    ):
        kind = self.check_poll(job_id, job_href, discovery)
        entry = await super().wait_for_job_entry(
            job_id,
            timeout_seconds,
            poll_interval,
            job_href=job_href,
            discovery=discovery,
        )
        status = (entry or {}).get("Resource", {}).get("Status")
        if entry is None or status not in TERMINAL_JOB_STATUSES:
            raise ValueError("ST77 job has no terminal observation")
        if kind == "discovery":
            self.discovery_time = asyncio.get_running_loop().time()
        else:
            self.terminal_time = asyncio.get_running_loop().time()
            if self.readiness is None:
                raise ValueError("No active directed-readiness deadline")
            self.readiness.reschedule(self.terminal_time + 60)
        self.advance(kind + " terminal", job_id=job_id, status=status)
        if kind == "discovery" and status in SUCCESSFUL_JOB_STATUSES:
            self.location = _matching_location(entry, self.fixture.netboot.adapter_mac)
        return entry
