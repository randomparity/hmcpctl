"""Tool-layer tests for hmc_provision_lpar.

Covers the full 5-step happy path, dry-run precondition-only mode,
precondition failures (name conflict, VLAN absent, VG absent), partial step
failure with skipped remainder, and the power_on=False variant.  All HTTP
interactions are mocked with the respx ``mock_hmc`` fixture from conftest.py.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import socket
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints
from unittest.mock import ANY, AsyncMock, Mock, patch

import asyncssh
import httpx
import pytest
from conftest import (
    JOB_ENTRY,
    assert_no_mutating_requests,
    mock_change_location,
    mock_system_summary,
)
from pydantic import TypeAdapter, ValidationError

from hmcpctl.config import HMCConfig
from hmcpctl.documents.lpar import LparResources, PartitionCreationSpec
from hmcpctl.documents.lpar_io import LparPhysicalIO, SriovLogicalPortAssignment
from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCTransportError
from hmcpctl.jobs import JobOutcome, PollSchedule, PowerOnActivation
from hmcpctl.operations.affinity.rest import (
    AffinityAssessmentResult,
    AffinityEvidence,
    PostActivationAffinityAssessment,
    validate_affinity_request,
)
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.store import OperationRefused
from hmcpctl.operations.lpar import activation
from hmcpctl.operations.lpar.activation import LparPowerResult
from hmcpctl.operations.lpar.assignments import (
    AssignmentResult,
    DedicatedPcieAssignment,
    LparPcieAssignments,
    WorkflowStep,
)
from hmcpctl.operations.lpar.creation.core import CreateAttempt, LparCreationResult
from hmcpctl.operations.lpar.plan import (
    PlanAdapters,
    PlanRequest,
    PlanResource,
    PlanStorage,
    PlanSystem,
    PlanTargets,
    check_request,
    plan_digest,
)
from hmcpctl.operations.lpar.profiles.core import PartitionProfileOutcome
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionAdapters,
    ProvisionAffinityAssessment,
    ProvisionRequest,
    ProvisionStorage,
    _check_vg_exists,
    _power_on,
    mac_colon_form,
    preview_provision,
    validate_provision_assignments,
)
from hmcpctl.server_tools.lpar.provision import delegated_tools, provision_handler
from hmcpctl.ssh.affinity import MinimumAffinityPolicy
from hmcpctl.ssh.lpar import CreateSubmissionError, create_lpar_via_cli
from hmcpctl.ssh.transport import HMCCLIError
from hmcpctl.tool_catalog import TOOL_SECURITY


@pytest.fixture(autouse=True)
def _patch_stamp_ownership():
    """Stub out ownership stamping in all provision tests.

    stamp_lpar_ownership makes an SSH call; provision tests use respx (HTTP
    only) and must not attempt real SSH connections to hmc.test.
    """
    with patch(
        "hmcpctl.operations.lpar.ownership.stamp_lpar_ownership",
        new=AsyncMock(return_value="[hmcpctl owner:hmcpctl created:2026-08-13]"),
    ):
        yield


_REQUEST_IDS = itertools.count()


def hmc_provision_lpar(**arguments):
    """Wait for the worker unless the test specifies its own wait."""
    handler = provision_handler(TOOL_SECURITY, lambda _name: True, lambda *_args: None)
    arguments.setdefault("request_id", f"r{next(_REQUEST_IDS)}")
    arguments.setdefault("exclusive_writer_window", True)
    if "wait_seconds" in arguments:
        return handler(**arguments)

    wait_for_record = engine.wait_for_record

    def completed_record(operation_id, timeout):
        return wait_for_record(operation_id, timeout=None)

    with patch.object(engine, "wait_for_record", completed_record):
        return handler(wait_seconds=30, **arguments)


PROFILE_UUID = "00000000-0000-0000-0000-0000000000c1"
CONSOLE_FEED = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>urn:uuid:console</id>
<content type="application/vnd.ibm.powervm.uom+xml">
<ManagementConsole xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
<VersionInfo><Version>10</Version><Release>3</Release>
<ServicePackName>1060</ServicePackName></VersionInfo>
</ManagementConsole></content></entry></feed>"""


class Persistence:
    """The #637 profile writes and the readback, answered as a healthy HMC would."""

    def __init__(self):
        self.saved: list[str] = []
        self.defaults: list[str] = []
        self.readback: str | None = None
        self.profile_present = True

    async def save(
        self, hmc, lpar_name_or_uuid, name, *, system_name_or_uuid, **kwargs
    ):
        assert kwargs == {"exclusive_writer_window": True}
        self.saved.append(name)
        return PartitionProfileOutcome(
            "save",
            system_name_or_uuid,
            lpar_name_or_uuid,
            "LogicalPartition",
            name,
            None,
        )

    async def by_name(self, _hmc, _lpar, _system, name):
        if not (self.saved and self.profile_present):
            return None
        return SimpleNamespace(uuid=PROFILE_UUID, name=name, element=None)

    async def default(
        self, hmc, lpar_name_or_uuid, profile_selector, *, system_name_or_uuid, **kwargs
    ):
        assert kwargs == {"exclusive_writer_window": True}
        self.defaults.append(profile_selector)
        return PartitionProfileOutcome(
            "default",
            system_name_or_uuid,
            lpar_name_or_uuid,
            "LogicalPartition",
            profile_selector,
            None,
            execution="completed",
            requested_change="verified",
        )


@pytest.fixture(autouse=True)
def persistence(monkeypatch):
    """Stub the profile primitives: their HMC jobs are #637's and tested there."""
    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    fake = Persistence()
    monkeypatch.setattr(
        provision_operation, "save_current_partition_profile", fake.save
    )
    monkeypatch.setattr(
        provision_operation, "set_default_partition_profile", fake.default
    )
    monkeypatch.setattr(
        provision_operation.profile_write, "profile_by_name", fake.by_name
    )
    monkeypatch.setattr(
        provision_operation, "readback_problem", lambda *_args: fake.readback
    )

    async def contained(_hmc, _lpar, profile_uuid):
        assert profile_uuid == PROFILE_UUID
        return {"UUID": profile_uuid}

    async def no_warnings(*_args):
        return ()

    monkeypatch.setattr(activation, "_require_contained_partition_profile", contained)
    monkeypatch.setattr(activation, "profile_adapter_warnings", no_warnings)
    return fake


SYSTEM_UUID = "00000000-0000-0000-0000-000000000001"
LPAR_UUID = "00000000-0000-0000-0000-000000000002"
VIOS_UUID = "00000000-0000-0000-0000-000000000003"
ADAPTER_UUID = "abcdabcd-abcd-abcd-abcd-abcdabcd0001"
VG_UUID = "vg-uuid-0001"
VLAN_ID = 100


def _hmc_env(monkeypatch) -> None:
    monkeypatch.setenv("HMC_HOST", "hmc.test")
    monkeypatch.setenv("HMC_USER", "hscroot")
    monkeypatch.setenv("HMC_PASSWORD", "abc123")


# ---------------------------------------------------------------------- #
# Atom feed helpers
# ---------------------------------------------------------------------- #

EMPTY_FEED = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><feed xmlns="http://www.w3.org/2005/Atom"/>'

EXISTING_LPAR_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{LPAR_UUID}</id>
    <title>LogicalPartition</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <LogicalPartition xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <PartitionName>existing-lpar</PartitionName>
        <PartitionState>not activated</PartitionState>
      </LogicalPartition>
    </content>
  </entry>
</feed>
"""

# A target system that holds a partition, but none with the requested name.
OTHER_LPAR_FEED = EXISTING_LPAR_FEED.replace("existing-lpar", "other-lpar")
OWNER_STAMP = "[hmcpctl owner:hmcpctl created:2026-08-13]"

CREATED_LPAR_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{LPAR_UUID}</id>
    <title>LogicalPartition</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <LogicalPartition xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <PartitionName>web01</PartitionName>
        <PartitionState>not activated</PartitionState>
      </LogicalPartition>
    </content>
  </entry>
</feed>
"""

NETWORK_ADAPTER_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{ADAPTER_UUID}</id>
    <title>ClientNetworkAdapter:{ADAPTER_UUID}</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <ClientNetworkAdapter xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <MACAddress>aa:bb:cc:dd:ee:ff</MACAddress>
      </ClientNetworkAdapter>
    </content>
  </entry>
</feed>
"""

VSCSI_ADAPTER_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{ADAPTER_UUID}</id>
    <title>VirtualSCSIClientAdapter:{ADAPTER_UUID}</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <VirtualSCSIClientAdapter xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <RemoteLogicalPartitionID>7</RemoteLogicalPartitionID>
      </VirtualSCSIClientAdapter>
    </content>
  </entry>
</feed>
"""

VIOS_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{VIOS_UUID}</id>
    <title>VirtualIOServer:vios1</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <VirtualIOServer xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <PartitionName>vios1</PartitionName>
      </VirtualIOServer>
    </content>
  </entry>
</feed>
"""

VIOS_MAPPINGS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS_UUID}?group=ViosSCSIMapping"
VIOS_MAPPINGS_ENTRY = f"""<VirtualIOServer
  xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
  <Metadata><Atom><AtomID>{VIOS_UUID}</AtomID></Atom></Metadata>
  <PartitionUUID kb="ROO">{VIOS_UUID}</PartitionUUID>
  <AssociatedManagedSystem kb="CUD" kxe="false" rel="related"
    href="https://hmc.example.invalid:12443/rest/api/uom/ManagedSystem/{SYSTEM_UUID}"/>
  <VirtualSCSIMappings/>
</VirtualIOServer>"""

VG_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{VG_UUID}</id>
    <title>VolumeGroup:{VG_UUID}</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <VolumeGroup xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <Metadata><Atom><AtomID>{VG_UUID}</AtomID></Atom></Metadata>
        <GroupName>rootvg</GroupName>
      </VolumeGroup>
    </content>
  </entry>
</feed>
"""

VLAN_FEED = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:00000008-abcd-4ef0-8abc-000000000008</id>
    <title>VirtualNetwork:vn-uuid-0001</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <VirtualNetwork xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <NetworkVLANID>100</NetworkVLANID>
        <NetworkName>VLAN100</NetworkName>
      </VirtualNetwork>
    </content>
  </entry>
</feed>
"""

MALFORMED_VLAN_FEED = (
    VLAN_FEED.replace(
        "<NetworkVLANID>100</NetworkVLANID>",
        "<NetworkVLANID>not-a-vlan</NetworkVLANID>",
    )
    .replace("VLAN100", "broken-network")
    .replace(
        "00000008-abcd-4ef0-8abc-000000000008", "00000009-abcd-4ef0-8abc-000000000009"
    )
)

VALID_VLAN_ENTRY = (
    "<entry>" + VLAN_FEED.split("<entry>", 1)[1].split("</entry>", 1)[0] + "</entry>"
)
MALFORMED_THEN_VALID_VLAN_FEED = MALFORMED_VLAN_FEED.replace(
    "</feed>", f"{VALID_VLAN_ENTRY}\n</feed>"
)

SYSTEM_FEED = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{SYSTEM_UUID}</id>
    <title>ManagedSystem:sys1</title>
    <content type="application/vnd.ibm.powervm.uom+xml">
      <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
        <SystemName>sys1</SystemName>
      </ManagedSystem>
    </content>
  </entry>
</feed>
"""


def _mock_preconditions(
    mock_hmc,
    *,
    has_lpar=False,
    has_vlan=True,
    has_vg=True,
    vlan_feed=None,
):
    """Register the three precondition GET routes."""
    # The name check reads the target system's partition feed (#1309); with
    # has_lpar it holds "existing-lpar", otherwise only an unrelated partition.
    lpar_feed_text = EXISTING_LPAR_FEED if has_lpar else OTHER_LPAR_FEED
    name_lookup = mock_hmc.get(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition",
        name="partitions",
    ).mock(return_value=httpx.Response(200, text=lpar_feed_text))
    mock_hmc.get("/rest/api/uom/ManagementConsole", name="console").mock(
        return_value=httpx.Response(200, text=CONSOLE_FEED)
    )
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/VirtualNetwork").mock(
        return_value=httpx.Response(
            200, text=vlan_feed or (VLAN_FEED if has_vlan else EMPTY_FEED)
        )
    )
    mock_hmc.get(
        f"/rest/api/uom/VirtualIOServer/{VIOS_UUID}/VolumeGroup", name="groups"
    ).mock(return_value=httpx.Response(200, text=VG_FEED if has_vg else EMPTY_FEED))
    return name_lookup


SYSTEM_ENTRY = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<entry xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:{SYSTEM_UUID}</id>
  <content type="application/vnd.ibm.powervm.uom+xml">
    <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
      <SystemName>sys1</SystemName>
    </ManagedSystem>
  </content>
</entry>"""


def _created_feed(description=OWNER_STAMP):
    """The system's partition feed once web01 exists, stamped with *description*."""
    return CREATED_LPAR_FEED.replace(
        "<PartitionState>", f"<Description>{description}</Description><PartitionState>"
    )


def _partitions_after(mock_hmc, create_route, description=OWNER_STAMP):
    """The partition feed reads web01 (stamped) once *create_route* has run."""
    before = mock_hmc.routes["partitions"].return_value.text

    def feed(_request):
        text = _created_feed(description) if create_route.called else before
        return httpx.Response(200, text=text)

    mock_hmc.routes["partitions"].side_effect = feed


def _mock_execution_steps(mock_hmc, *, sync="Disabled"):
    """Register the execution step routes (create, network, storage, power-on)."""
    create_route = mock_hmc.put(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition"
    ).mock(return_value=httpx.Response(201, text=CREATED_LPAR_FEED))
    _partitions_after(mock_hmc, create_route)
    # The full system entry for the memory bound; quick/All for the stamp's name.
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}").mock(
        return_value=httpx.Response(200, text=SYSTEM_ENTRY)
    )
    mock_system_summary(mock_hmc, SYSTEM_UUID, "sys1")

    mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(201, text=NETWORK_ADAPTER_FEED))

    # read_change_location, read once after the network leg succeeds (#1056)
    mock_change_location(mock_hmc, LPAR_UUID, sync=sync)

    mock_hmc.get(VIOS_MAPPINGS_PATH).mock(
        return_value=httpx.Response(
            200, text=VIOS_MAPPINGS_ENTRY, headers={"ETag": "etag-1"}
        )
    )
    mock_hmc.post(VIOS_MAPPINGS_PATH).mock(
        return_value=httpx.Response(201, text=VIOS_FEED)
    )

    mock_hmc.put(f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/do/PowerOn").mock(
        return_value=httpx.Response(202, text=JOB_ENTRY)
    )
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/quick/PartitionState"
    ).mock(return_value=httpx.Response(200, text="not activated"))
    return create_route


# ---------------------------------------------------------------------- #
# Helper: common provision arguments
# ---------------------------------------------------------------------- #


def _provision_args(**overrides):
    args = {
        "system_name_or_uuid": SYSTEM_UUID,
        "name": "web01",
        "adapters": ProvisionAdapters(port_vlan_id=VLAN_ID),
        "storage": ProvisionStorage(vios_uuid=VIOS_UUID, storage_name="lv_boot"),
        "resources": LparResources(
            min_memory=256,
            desired_memory=4096,
            max_memory=8192,
            desired_vcpus=1,
            max_vcpus=2,
        ),
    }
    if "vg_uuid" in overrides:
        args["storage"] = ProvisionStorage(
            vios_uuid=VIOS_UUID,
            storage_name="lv_boot",
            vg_uuid=overrides.pop("vg_uuid"),
        )
    args.update(overrides)
    return args


def _affinity_request(**overrides):
    values = {
        "system_name_or_uuid": SYSTEM_UUID,
        "lpar_name": "web01",
        "captured_score": 80,
        "captured_policy_state": "configured",
        "captured_minimum": 70,
        "captured_at": datetime(2026, 8, 24, tzinfo=UTC),
        "stale_after_seconds": 86400,
        "response": "warn",
        "regression_threshold": 5,
        "optimization_threshold": 5,
        "timeout_seconds": 30,
        "poll_interval": 1,
    }
    values.update(overrides)
    return ProvisionAffinityAssessment(**values)


def test_provision_affinity_rejects_foreign_evidence_before_hmc(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)

    with pytest.raises(ValueError, match="assessment identities"):
        hmc_provision_lpar(
            **_provision_args(
                affinity_assessment=_affinity_request(lpar_name="another-lpar")
            )
        )

    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "change",
    [
        {"captured_score": 101},
        # The naive datetime IS the invalid evidence under test:
        # operations/affinity.py rejects a captured_at with no tzinfo, so giving
        # this one a timezone would silently delete the case.
        {"captured_at": datetime(2026, 8, 24)},  # noqa: DTZ001 - naiveness is the subject
        {"stale_after_seconds": 0},
        {"regression_threshold": -1},
        {"captured_policy_state": "unknown"},
    ],
)
def test_provision_affinity_rejects_invalid_evidence_before_hmc(
    monkeypatch, mock_hmc, change
):
    _hmc_env(monkeypatch)
    with pytest.raises(ValueError):
        hmc_provision_lpar(
            **_provision_args(affinity_assessment=_affinity_request(**change))
        )
    assert_no_mutating_requests(mock_hmc)


def test_provision_affinity_requires_thresholds_without_applied_policy(
    monkeypatch, mock_hmc
):
    _hmc_env(monkeypatch)
    request = _affinity_request(
        captured_policy_state="unsupported",
        captured_minimum=None,
        regression_threshold=None,
        optimization_threshold=None,
    )
    with pytest.raises(ValueError, match="caller thresholds"):
        hmc_provision_lpar(**_provision_args(affinity_assessment=request))
    assert_no_mutating_requests(mock_hmc)


def test_provision_affinity_applied_policy_validates_against_captured_state(
    monkeypatch,
):
    _hmc_env(monkeypatch)
    request = _affinity_request(
        captured_policy_state="absent",
        captured_minimum=None,
        regression_threshold=None,
        optimization_threshold=None,
    )
    validate_affinity_request(request, 70)


def _assessment_result(classification="none"):
    evidence = AffinityEvidence(
        captured_score=80,
        current_score=82,
        predicted_score=90,
        policy_state="absent",
        captured_policy_state="absent",
        configured_minimum=None,
        captured_minimum=None,
        captured_at=datetime.now(UTC).isoformat(),
        assessed_at=datetime.now(UTC).isoformat(),
        stale_after_seconds=300,
        regression_threshold=None,
        optimization_threshold=None,
    )
    assessment = AffinityAssessmentResult(
        classification=classification,
        evidence=evidence,
        explanation="assessment",
        recommended_actions=(),
    )
    return PostActivationAffinityAssessment(assessment, 82, 90, False)


def _successful_power_outcome():
    return JobOutcome(
        "job-1", "COMPLETED_OK", False, None, {"Resource": {}}, True, None
    )


def test_provision_affinity_power_on_waits_for_terminal_result():
    terminal_job = {"Resource": {"Status": "COMPLETED_OK"}}
    hmc = object()
    with patch(
        "hmcpctl.operations.lpar.provisioning.core.submit_power_on_lpar",
        new=AsyncMock(return_value=LparPowerResult(LPAR_UUID, terminal_job)),
    ) as power:
        result = asyncio.run(
            _power_on(hmc, SYSTEM_UUID, LPAR_UUID, _affinity_request())
        )  # type: ignore[arg-type]
    assert isinstance(result, JobOutcome)
    assert result.status == "COMPLETED_OK"
    assert result.timed_out is False
    power.assert_awaited_once_with(
        hmc,
        LPAR_UUID,
        system_name_or_uuid=SYSTEM_UUID,
        force=True,
        wait=True,
        polling=PollSchedule(30, 1),
        ownership_override=True,
        activation=PowerOnActivation(),
    )


def test_provision_power_on_without_assessment_is_submit_only():
    hmc = object()
    with patch(
        "hmcpctl.operations.lpar.provisioning.core.submit_power_on_lpar",
        new=AsyncMock(return_value=LparPowerResult(LPAR_UUID, {"Resource": {}})),
    ) as power:
        result = asyncio.run(_power_on(hmc, SYSTEM_UUID, LPAR_UUID, None))  # type: ignore[arg-type]
    assert result == {"Resource": {}}
    kwargs = power.await_args.kwargs
    assert kwargs["wait"] is False
    assert kwargs["polling"] is None


def test_provision_affinity_dry_run_never_powers_on_or_assesses(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    with patch(
        "hmcpctl.operations.lpar.provisioning.core.assess_post_activation_affinity",
        new=AsyncMock(),
    ) as assess:
        result = hmc_provision_lpar(
            **_provision_args(dry_run=True, affinity_assessment=_affinity_request())
        )
    assert result.steps[-1] == WorkflowStep("affinity_assessment", "dry_run")
    assess.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


def test_provision_affinity_without_power_on_is_refused(monkeypatch, mock_hmc):
    """An assessment waits for activation, so it needs power_on (ADR 0313)."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    with pytest.raises(ValueError, match="power_on=true"):
        hmc_provision_lpar(
            **_provision_args(power_on=False, affinity_assessment=_affinity_request())
        )
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    ("classification", "response", "completed", "status", "warning"),
    [
        ("none", "warn", True, "ok", False),
        ("policy-violation", "warn", True, "ok", True),
        ("unsupported-data", "warn", True, "ok", True),
        ("policy-violation", "fail", False, "error", False),
    ],
)
def test_provision_affinity_response_is_explicit(
    monkeypatch, mock_hmc, classification, response, completed, status, warning
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.operation._power_on",
            new=AsyncMock(return_value=_successful_power_outcome()),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core.assess_post_activation_affinity",
            new=AsyncMock(return_value=_assessment_result(classification)),
        ) as assess,
    ):
        result = hmc_provision_lpar(
            **_provision_args(affinity_assessment=_affinity_request(response=response))
        )
    assert result.workflow_completed is completed
    assert result.steps[-1].status == status
    assert result.steps[-1].result["achieved_score"] == 82
    assert result.steps[-1].result["predicted_score"] == 90
    assert result.steps[-1].result["prediction_guaranteed"] is False
    affinity_warnings = [w for w in result.warnings if "profile apply" not in w]
    assert bool(affinity_warnings) is warning
    assess.assert_awaited_once()


def test_provision_affinity_timeout_never_assesses(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    timed_out = JobOutcome("job-1", "RUNNING", True, None, {"Resource": {}}, True, None)
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.operation._power_on",
            new=AsyncMock(return_value=timed_out),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core.assess_post_activation_affinity",
            new=AsyncMock(),
        ) as assess,
    ):
        result = hmc_provision_lpar(
            **_provision_args(affinity_assessment=_affinity_request())
        )
    assert result.workflow_completed is False
    assert result.steps[-2].status == "error"
    assert result.steps[-1] == WorkflowStep("affinity_assessment", "skipped")
    assess.assert_not_awaited()


def test_provision_keeps_its_result_when_the_power_guard_fails(monkeypatch, mock_hmc):
    """A guard resolution failure must not discard the created LPAR's identity.

    With ``authorize_power_operations`` on, the activation leg reaches the
    ADR 0011 guard, whose name resolution raises ``ValueError`` rather than
    ``HMCError``. Nothing rolls back the partition this workflow created, so
    losing the result that names it would leave the caller with nothing to
    clean up by (#371).
    """
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    with patch(
        "hmcpctl.operations.lpar.provisioning.operation._power_on",
        new=AsyncMock(side_effect=ValueError("LPAR 'x' has no partition name")),
    ):
        result = hmc_provision_lpar(**_provision_args())

    assert result.workflow_completed is False
    assert result.resource_created is True
    assert result.lpar_uuid == LPAR_UUID
    steps = {s.step: s for s in result.steps}
    assert steps["power_on"].status == "error"
    assert "no partition name" in steps["power_on"].result
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"


# ---------------------------------------------------------------------- #
# Full happy-path workflow
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("wait", "state", "completed"),
    [({}, "terminal", True), ({"wait_seconds": 0}, "running", False)],
)
def test_provision_result_with_delayed_worker(
    monkeypatch, mock_hmc, wait, state, completed
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    release = threading.Event()
    start_worker = engine._start_worker
    join = engine.join
    started = []
    timeouts = []

    def start_delayed(operation_id, body, continuation, classifiers):
        async def delayed(ctx):
            release.wait()
            return await body(ctx)

        started.append(operation_id)
        start_worker(operation_id, delayed, continuation, classifiers)

    def join_delayed(operation_id, timeout):
        timeouts.append(timeout)
        if timeout is None:
            release.set()
        # Model an expired finite wait without spending wall time.
        join(operation_id, None if timeout is None else 0)

    monkeypatch.setattr(engine, "_start_worker", start_delayed)
    monkeypatch.setattr(engine, "join", join_delayed)
    try:
        result = hmc_provision_lpar(**_provision_args(**wait))
        assert result.operation.state == state
        assert result.workflow_completed is completed
        assert timeouts[0] == wait.get("wait_seconds")
    finally:
        release.set()
        for operation_id in started:
            join(operation_id, None)


def test_provision_lpar_full_workflow(monkeypatch, mock_hmc):
    """hmc_provision_lpar executes all 4 steps and returns structured results."""
    _hmc_env(monkeypatch)
    name_lookup = _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    # The mapping makes the HMC create its own client/server adapter pair
    # (ADR 0169), so the workflow adds no client adapter beforehand (#1030).
    vscsi_route = mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/VirtualSCSIClientAdapter"
    ).mock(return_value=httpx.Response(201, text=VSCSI_ADAPTER_FEED))

    result = hmc_provision_lpar(**_provision_args())

    assert result.resource_created is True
    assert result.workflow_completed is True
    assert result.lpar_uuid == LPAR_UUID
    assert result.dry_run is False
    # The explicit uniqueness precondition and the create workflow's own
    # race-safe resolution each verify the name; the stamp effect reads the
    # description; power-on verifies UUID containment.
    assert name_lookup.call_count == 4
    steps = {s.step: s for s in result.steps}
    assert [s.step for s in result.steps] == [
        "create",
        "apply_profile",
        "stamp",
        "network",
        "storage",
        "save_profile",
        "profile_readback",
        "default_profile",
        "power_on",
    ]
    assert all(s.status in ("ok", "skipped") for s in result.steps)
    assert steps["stamp"].result == {"owner": "hmcpctl"}
    assert steps["network"].result == {
        "adapter_uuid": ADAPTER_UUID,
        "mac": "aa:bb:cc:dd:ee:ff",
    }
    assert steps["power_on"].result == {"job_id": ANY}
    operation = result.operation
    assert operation is not None
    assert (operation.state, operation.outcome) == ("terminal", "configured")
    assert [(e.key, e.kind, e.status) for e in operation.effects] == [
        ("create", "lpar.create", "applied"),
        ("stamp", "lpar.ownership_stamp", "applied"),
        ("network", "lpar.client_network_adapter", "applied"),
        ("storage", "vios.storage_map", "applied"),
        ("profile", "lpar.profile_write", "applied"),
        ("default_profile", "lpar.default_profile", "applied"),
        ("power_on", "lpar.power_on", "applied"),
    ]
    assert "vscsi" not in steps
    assert not vscsi_route.called
    assert isinstance(result.warnings, tuple)
    assert result.change_location is not None
    assert result.change_location.current_profile_sync == "Disabled"
    assert result.change_location.lives_in == "current-configuration"


def test_provision_reports_change_location_when_synced(monkeypatch, mock_hmc):
    """CurrentProfileSync On: the change also reaches the partition's profile (#1056)."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc, sync="On")

    result = hmc_provision_lpar(**_provision_args())

    assert result.workflow_completed is True
    assert result.change_location is not None
    assert result.change_location.current_profile_sync == "On"
    assert result.change_location.lives_in == "current-configuration-and-profile"


def test_provision_change_location_read_failure_is_advisory(monkeypatch, mock_hmc):
    """A failed change-location read is a warning, not a provisioning failure (#1056)."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    mock_hmc.get(f"/rest/api/uom/LogicalPartition/{LPAR_UUID}").mock(
        return_value=httpx.Response(500)
    )

    result = hmc_provision_lpar(**_provision_args())

    assert result.workflow_completed is True
    assert result.change_location is None
    assert any("Change location not read" in w for w in result.warnings)


def test_provision_lpar_step_results_contain_data(monkeypatch, mock_hmc):
    """Each ok step's result field contains the parsed HMC response."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    result = hmc_provision_lpar(**_provision_args())

    steps = {s.step: s for s in result.steps}
    # create step should contain partition data
    assert steps["create"].result == {"UUID": LPAR_UUID, "PartitionName": "web01"}


@pytest.mark.parametrize("dedicated", [False, True])
def test_provision_lpar_preserves_complete_resource_input(
    monkeypatch, mock_hmc, dedicated
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    resources = LparResources(
        min_memory=512,
        desired_memory=2048,
        max_memory=4096,
        dedicated=dedicated,
        min_procs=0.5 if not dedicated else 1,
        desired_procs=1.0 if not dedicated else 2,
        max_procs=2.0 if not dedicated else 4,
        min_vcpus=1,
        desired_vcpus=2,
        max_vcpus=4,
        sharing_mode="uncapped" if not dedicated else None,
        uncapped=not dedicated,
    )

    result = hmc_provision_lpar(**_provision_args(resources=resources))

    assert result.workflow_completed is True
    body = create_route.calls.last.request.content.decode()
    for value in (512, 2048, 4096, 1, 2, 4):
        assert f">{value}<" in body
    if dedicated:
        assert "DedicatedProcessorConfiguration" in body
        assert "<DesiredProcessors" in body
    else:
        assert "SharedProcessorConfiguration" in body
        assert "<DesiredProcessingUnits" in body
        assert "uncapped" in body


# ---------------------------------------------------------------------- #
# power_on=False
# ---------------------------------------------------------------------- #


class SavedApply:
    """The partition as provision reads it around ADR 0331's apply, and the apply."""

    def __init__(self):
        self.state = "not activated"
        self.default = None
        self.last = "default_profile"
        self.applied: list[tuple] = []
        self.refusal: Exception | None = None
        self.moves_last = True
        self.adapters = [
            {
                "UUID": ADAPTER_UUID,
                "Resource": {
                    "PortVLANID": str(VLAN_ID),
                    "MACAddress": "aa:bb:cc:dd:ee:ff",
                },
            }
        ]
        self.mapped = True

    async def resource(self, _hmc, _lpar):
        return {
            "PartitionState": self.state,
            "PartitionName": "web01",
            "DefaultProfileName": self.default,
            "LastActivatedProfile": self.last,
        }

    async def apply(self, _config, system, lpar, profile_name):
        if self.refusal is not None:
            raise self.refusal
        self.applied.append((system, lpar, profile_name))
        if self.moves_last:
            self.last = profile_name

    async def on_vlan(self, _hmc, _lpar, vlan):
        assert vlan == VLAN_ID
        return self.adapters

    async def root_mappings(self, _hmc, _request, _lpar):
        return [{"mapped": True}] if self.mapped else []


@pytest.fixture
def saved_apply(monkeypatch, persistence):
    """Stub the partition reads and the CLI apply; the default follows the save."""
    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    fake = SavedApply()

    async def resource(hmc, lpar):
        fake.default = persistence.defaults[-1] if persistence.defaults else None
        return await fake.resource(hmc, lpar)

    monkeypatch.setattr(provision_operation, "_partition_resource", resource)
    monkeypatch.setattr(provision_operation, "apply_lpar_profile_via_cli", fake.apply)
    monkeypatch.setattr(provision_operation, "_adapters_on_vlan", fake.on_vlan)
    monkeypatch.setattr(provision_operation, "_root_mappings", fake.root_mappings)
    return fake


def test_provision_lpar_no_power_on(monkeypatch, mock_hmc, saved_apply):
    """power_on=False applies the saved profile instead of powering on (ADR 0331)."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    result = hmc_provision_lpar(**_provision_args(power_on=False))

    assert result.workflow_completed is True
    steps = {s.step: s for s in result.steps}
    assert "power_on" not in steps
    assert [s.step for s in result.steps][-2:] == [
        "default_profile",
        "apply_saved_profile",
    ]
    (saved,) = {name for *_, name in saved_apply.applied}
    assert saved.startswith("hmcpctl_")
    assert saved_apply.applied == [("sys1", "web01", saved)]
    assert steps["apply_saved_profile"].result == {"profile_name": saved}
    operation = result.operation
    assert operation is not None
    assert (operation.state, operation.outcome) == ("terminal", "configured")
    assert operation.effects[-1].kind == "lpar.profile_apply"


def test_a_powered_on_provision_never_applies(monkeypatch, mock_hmc, saved_apply):
    """Activating the saved profile already makes it last-activated."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    hmc_provision_lpar(**_provision_args())

    assert saved_apply.applied == []


def _unconfirmed_apply(fake: SavedApply) -> None:
    fake.moves_last = False


def _refused_apply(fake: SavedApply) -> None:
    fake.refusal = HMCCLIError("HSCL0000 refused", 1)


def _activated_before_apply(fake: SavedApply) -> None:
    fake.state = "open firmware"


def _adapter_gone(fake: SavedApply) -> None:
    fake.adapters = []


def _mapping_gone(fake: SavedApply) -> None:
    fake.mapped = False


@pytest.mark.parametrize(
    "change",
    [
        _unconfirmed_apply,
        _refused_apply,
        _activated_before_apply,
        _adapter_gone,
        _mapping_gone,
    ],
)
def test_an_unproven_apply_pauses_the_provision(
    monkeypatch, mock_hmc, saved_apply, change
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    change(saved_apply)

    result = hmc_provision_lpar(**_provision_args(power_on=False))

    assert result.workflow_completed is False
    steps = {s.step: s for s in result.steps}
    assert steps["apply_saved_profile"].status == "error"
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"


@pytest.mark.parametrize("detail", ["", "x" * 2000], ids=["short", "long"])
def test_a_refused_saved_apply_explains_deliberate_resume_retry(
    monkeypatch, mock_hmc, saved_apply, detail
):
    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    apply = AsyncMock(
        side_effect=[
            HMCCLIError(
                "HSCL0000 refused " + detail,
                remote_refusal_code="HSCL0000",
                remote_nonzero_completed=True,
            )
            for _ in range(2)
        ]
    )
    monkeypatch.setattr(provision_operation, "apply_lpar_profile_via_cli", apply)

    first = hmc_provision_lpar(
        **_provision_args(power_on=False, request_id="refused-apply")
    )
    again = hmc_provision_lpar(request_id="refused-apply", continuation="resume")

    for result in (first, again):
        assert result.workflow_completed is False
        assert result.operation.outcome == "needs_attention"
        step = next(s for s in result.steps if s.step == "apply_saved_profile")
        assert step.status == "error"
        assert "HMC refused the saved-profile apply" in step.result
        assert "resuming deliberately retries the same apply" in step.result
        assert "Inspect the refusal before resuming" in step.result
        assert "HSCL0000" in step.result
        assert len(step.result) <= 512
    assert first.operation.operation_id == again.operation.operation_id
    assert create_route.call_count == 1
    assert apply.await_count == 2
    assert apply.call_args_list[0] == apply.call_args_list[1]
    assert apply.call_args.kwargs["profile_name"].startswith("hmcpctl_")


class _SpecializedApplyError(HMCCLIError):
    """A CLI subtype whose identity and metadata survive diagnostic enrichment."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type,completed,code",
    [
        (HMCCLIError, True, "HSCL0000"),
        (HMCCLIError, True, None),
        (_SpecializedApplyError, True, "HSCL0000"),
        (HMCCLIError, False, None),
        (HMCCLIError, False, "HSCL0000"),
        (_SpecializedApplyError, False, None),
        (ValueError, False, None),
    ],
    ids=[
        "refused",
        "uncoded",
        "specialized",
        "transport",
        "unknown",
        "subtype",
        "other",
    ],
)
async def test_saved_apply_preserves_error_semantics(
    monkeypatch, saved_apply, error_type, completed, code
):
    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    if issubclass(error_type, HMCCLIError):
        error = error_type(
            "original apply failure",
            status_code=409,
            body="<HttpErrorResponse><Message>refused</Message></HttpErrorResponse>",
            remote_refusal_code=code,
            remote_nonzero_completed=completed,
        )
    else:
        error = error_type("original apply failure")
    cause = RuntimeError("original cause")
    error.__cause__ = cause
    original = str(error)
    saved_apply.refusal = error
    monkeypatch.setattr(
        provision_operation, "resolve_ssh_names", AsyncMock(return_value=("sys1", None))
    )
    run = provision_operation._Run(
        SimpleNamespace(operation_id="a" * 32),
        SimpleNamespace(config=None),
        "sys1",
        None,
    )

    with pytest.raises(error_type) as raised:
        await run._write_apply(SYSTEM_UUID, LPAR_UUID)

    assert raised.value is error
    assert error.__cause__ is cause
    if completed:
        assert str(error).startswith("HMC refused the saved-profile apply")
        assert str(error).endswith(original)
        assert "resuming deliberately retries the same apply" in str(error)
    else:
        assert str(error) == original
    if isinstance(error, HMCCLIError):
        assert error.status_code == 409
        assert (
            error.body
            == "<HttpErrorResponse><Message>refused</Message></HttpErrorResponse>"
        )
        assert error.remote_refusal_code == code
        assert error.remote_nonzero_completed is completed


def test_a_partition_without_a_name_is_never_applied(
    monkeypatch, mock_hmc, saved_apply
):
    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    async def unnamed(*_args):
        return None, None

    monkeypatch.setattr(provision_operation, "resolve_ssh_names", unnamed)
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    result = hmc_provision_lpar(**_provision_args(power_on=False))

    assert saved_apply.applied == []
    assert result.operation is not None
    assert result.operation.effects[-1].status == "not_applied"


def test_an_activated_partition_is_never_applied(monkeypatch, mock_hmc, saved_apply):
    """The guard refuses before the write, so the effect is definitely not applied."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    saved_apply.state = "open firmware"

    result = hmc_provision_lpar(**_provision_args(power_on=False))

    assert saved_apply.applied == []
    assert result.operation is not None
    assert result.operation.effects[-1].status == "not_applied"


# ---------------------------------------------------------------------- #
# Dry-run
# ---------------------------------------------------------------------- #


def test_provision_lpar_dry_run_validates_only(monkeypatch, mock_hmc):
    """dry_run=True checks preconditions but issues no mutating requests."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)

    # Register execution routes but they should NOT be called
    create_route = mock_hmc.put(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition"
    ).mock(return_value=httpx.Response(201, text=CREATED_LPAR_FEED))

    result = hmc_provision_lpar(**_provision_args(dry_run=True))

    assert result.dry_run is True
    assert result.resource_created is False
    assert result.workflow_completed is False
    assert result.lpar_uuid is None
    assert not create_route.called
    # All steps report dry_run status
    for step in result.steps:
        assert step.status == "dry_run"


def test_provision_lpar_dry_run_name_conflict(monkeypatch, mock_hmc):
    """dry_run=True with a conflicting name surfaces the error without creating."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, has_lpar=True)

    with pytest.raises(ValueError, match="existing-lpar"):
        hmc_provision_lpar(**_provision_args(name="existing-lpar", dry_run=True))


# ---------------------------------------------------------------------- #
# Precondition failures (non-dry-run)
# ---------------------------------------------------------------------- #


def test_provision_lpar_name_conflict_aborts(monkeypatch, mock_hmc):
    """Name collision raises ValueError before any execution step."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, has_lpar=True)

    create_route = mock_hmc.put(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition"
    )

    with pytest.raises(ValueError, match="existing-lpar"):
        hmc_provision_lpar(**_provision_args(name="existing-lpar"))

    assert not create_route.called


def test_provision_lpar_vlan_not_found(monkeypatch, mock_hmc):
    """When the VLAN is not found on the system, a ValueError is raised."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, has_vlan=False)

    with pytest.raises(ValueError, match="[Vv][Ll][Aa][Nn]|port_vlan_id|network"):
        hmc_provision_lpar(**_provision_args())


def test_provision_lpar_reports_missing_vlan_and_malformed_inventory(
    monkeypatch, mock_hmc
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, vlan_feed=MALFORMED_VLAN_FEED)

    with pytest.raises(
        ValueError, match="No VirtualNetwork.*broken-network.*not-a-vlan"
    ):
        hmc_provision_lpar(**_provision_args())


def test_provision_lpar_accepts_valid_vlan_after_malformed_entry(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, vlan_feed=MALFORMED_THEN_VALID_VLAN_FEED)

    result = hmc_provision_lpar(**_provision_args(dry_run=True))

    assert result.dry_run is True


def test_provision_lpar_vg_not_found(monkeypatch, mock_hmc):
    """When the volume group is not found, a ValueError is raised."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc, has_vg=False)

    with pytest.raises(ValueError, match="[Vv]olume|vg_uuid|VolumeGroup"):
        hmc_provision_lpar(**_provision_args(vg_uuid=VG_UUID))


# ---------------------------------------------------------------------- #
# Partial step failure
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("power_on", "tail"), [(True, "power_on"), (False, "apply_saved_profile")]
)
def test_provision_lpar_partial_failure_skips_remaining(
    monkeypatch, mock_hmc, saved_apply, power_on, tail
):
    """When the storage step fails, the run's last step is recorded as skipped."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)

    create_route = mock_hmc.put(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition"
    ).mock(return_value=httpx.Response(201, text=CREATED_LPAR_FEED))
    _partitions_after(mock_hmc, create_route)
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}").mock(
        return_value=httpx.Response(200, text=SYSTEM_ENTRY)
    )
    mock_system_summary(mock_hmc, SYSTEM_UUID, "sys1")

    mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(201, text=NETWORK_ADAPTER_FEED))
    mock_change_location(mock_hmc, LPAR_UUID, sync="Disabled")

    # storage step fails
    mock_hmc.get(VIOS_MAPPINGS_PATH).mock(
        return_value=httpx.Response(
            200, text=VIOS_MAPPINGS_ENTRY, headers={"ETag": "etag-1"}
        )
    )
    storage_route = mock_hmc.post(VIOS_MAPPINGS_PATH).mock(
        return_value=httpx.Response(500)
    )

    # power_on should not be called
    power_on_route = mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/do/PowerOn"
    )

    result = hmc_provision_lpar(**_provision_args(power_on=power_on))

    steps = {s.step: s for s in result.steps}
    assert steps["create"].status == "ok"
    assert steps["network"].status == "ok"
    assert "vscsi" not in steps
    assert steps["storage"].status == "error"
    assert steps[tail].status == "skipped"
    assert saved_apply.applied == []
    assert storage_route.called
    assert not power_on_route.called
    assert result.resource_created is True
    assert result.workflow_completed is False
    assert result.lpar_uuid == LPAR_UUID
    # The network adapter that did land still has a location to report (#1056).
    assert result.change_location is not None
    assert result.change_location.current_profile_sync == "Disabled"
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"


def test_policy_provision_network_failure_records_each_step_once(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = mock_hmc.put(
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition"
    ).mock(return_value=httpx.Response(201, text=CREATED_LPAR_FEED))
    _partitions_after(mock_hmc, create_route)
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}").mock(
        return_value=httpx.Response(200, text=SYSTEM_ENTRY)
    )
    mock_system_summary(mock_hmc, SYSTEM_UUID, "sys1")
    mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(500))
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.resolve_ssh_names",
            AsyncMock(return_value=("system", None)),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core.require_minimum_affinity_policy_capability",
            AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.operation.set_minimum_affinity_policy",
            AsyncMock(return_value="changed"),
        ),
    ):
        result = hmc_provision_lpar(
            **_provision_args(minimum_affinity_policy=MinimumAffinityPolicy(90, "fail"))
        )
    names = [step.step for step in result.steps]
    assert names.count("network") == 1
    assert (
        next(step for step in result.steps if step.step == "network").status == "error"
    )
    # Nothing changed on the partition, so there is nowhere to report (#1056).
    assert result.change_location is None


def test_provision_lpar_pauses_on_an_unexpected_step_failure(monkeypatch, mock_hmc):
    """A programming defect is not disguised as an ordinary step error: the
    operation pauses with the defect named and its write left of unknown outcome."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    with patch(
        "hmcpctl.client.core.HMCClient.map_storage_to_lpar",
        new=AsyncMock(side_effect=TypeError("mapping defect")),
    ):
        result = hmc_provision_lpar(**_provision_args())

    operation = result.operation
    assert operation is not None
    assert operation.outcome == "needs_attention"
    assert any("mapping defect" in w for w in operation.warnings)
    assert [(e.key, e.status) for e in operation.effects][-1] == (
        "storage",
        "uncertain",
    )


def test_provision_lpar_reports_created_resource_without_uuid(monkeypatch, mock_hmc):
    """A create with no response body is an unknown outcome, not no creation."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}").mock(
        return_value=httpx.Response(200, text=SYSTEM_ENTRY)
    )
    mock_system_summary(mock_hmc, SYSTEM_UUID, "sys1")
    mock_hmc.put(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition").mock(
        return_value=httpx.Response(201)
    )

    result = hmc_provision_lpar(**_provision_args())

    assert result.resource_created is None
    assert result.workflow_completed is False
    assert result.lpar_uuid is None
    assert [(s.step, s.status) for s in result.steps] == [("create", "error")]
    assert result.ownership_stamped is None
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"
    assert "returned no partition UUID" in result.operation.warnings[0]


def test_provision_lpar_dry_run_issues_no_mutating_request(monkeypatch, mock_hmc):
    """R18: proven at the transport, not per registered route.

    `test_provision_lpar_dry_run_validates_only` above asserts one route it
    registered was not taken. That stays green if the handler mutates through a
    route the test never named, which is the failure mode epic #218 requirement 5
    means by "provably performs no mutation … rather than inferred".

    Here every request the call actually made is read back, so any write on this
    path fails whatever URL it targets.
    """
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)

    result = hmc_provision_lpar(**_provision_args(dry_run=True))

    assert result.dry_run is True
    requests = assert_no_mutating_requests(mock_hmc)
    # Reads do happen, and are the classification: the name-uniqueness, VLAN, and
    # volume-group precondition checks, plus the system resolve. Asserted
    # non-zero so a future change that skips the handler entirely — and therefore
    # trivially "mutates nothing" — cannot pass this test.
    assert requests > 0


def test_provision_invalid_caller_token_fails_before_preconditions(
    monkeypatch, mock_hmc
):
    """dry_run=True still fails fast on a bad token (spec guarantee 3)."""
    _hmc_env(monkeypatch)
    with pytest.raises(ValueError, match="caller_token"):
        hmc_provision_lpar(
            **_provision_args(name="p-lpar", dry_run=True, caller_token="a=b")
        )


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("owner_length", [20, 64])
def test_provision_oversized_stamp_refuses_before_journal(
    monkeypatch, mock_hmc, dry_run, owner_length
):
    _hmc_env(monkeypatch)
    monkeypatch.setenv("HMC_AGENT_ID", "a" * owner_length)
    _mock_preconditions(mock_hmc)
    with (
        patch.object(
            engine, "submit", side_effect=AssertionError("journal started")
        ) as submit,
        pytest.raises(ValueError, match=f"{owner_length + 109}.*128") as error,
    ):
        hmc_provision_lpar(**_provision_args(dry_run=dry_run, caller_token="c" * 64))
    assert "a" * owner_length not in str(error.value)
    assert "c" * 64 not in str(error.value)
    submit.assert_not_called()
    assert_no_mutating_requests(mock_hmc)


def test_provision_complete_stamp_at_128_allows_preview(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    monkeypatch.setenv("HMC_AGENT_ID", "a" * 19)
    _mock_preconditions(mock_hmc)
    result = hmc_provision_lpar(**_provision_args(dry_run=True, caller_token="c" * 64))
    assert result.dry_run and result.operation is None
    assert_no_mutating_requests(mock_hmc)


def test_provision_operation_rejects_bad_token_before_any_round_trip(monkeypatch):
    """The preconditions validate the token before any HMC round trip."""
    _hmc_env(monkeypatch)
    args = _provision_args(caller_token="a=b")

    with pytest.raises(ValueError, match="caller_token"):
        asyncio.run(
            preview_provision(
                None,  # type: ignore[arg-type]
                args["system_name_or_uuid"],
                ProvisionRequest(
                    name=args["name"],
                    adapters=args["adapters"],
                    storage=args["storage"],
                    resources=args["resources"],
                    caller_token=args["caller_token"],
                ),
            )
        )


def test_provision_passes_caller_token_to_creation(monkeypatch, mock_hmc, saved_apply):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    _partitions_after(mock_hmc, create_route, f"{OWNER_STAMP} [caller CHG-9]")
    result = hmc_provision_lpar(**_provision_args(power_on=False, caller_token="CHG-9"))
    assert result.resource_created is True
    assert result.ownership_stamped is True


def test_provision_policy_rejects_unsupported_system_before_mutation(
    monkeypatch, mock_hmc
):
    _hmc_env(monkeypatch)
    mock_hmc.get("/rest/api/uom/ManagementConsole").mock(
        return_value=httpx.Response(200, text=CONSOLE_FEED)
    )
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.resolve_ssh_names",
            AsyncMock(return_value=("system", None)),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core.require_minimum_affinity_policy_capability",
            AsyncMock(side_effect=HMCCLIError("POWER11 required")),
        ),
        pytest.raises(HMCCLIError, match="POWER11"),
    ):
        hmc_provision_lpar(
            **_provision_args(minimum_affinity_policy=MinimumAffinityPolicy(80, "warn"))
        )
    assert_no_mutating_requests(mock_hmc)


def test_provision_applies_explicit_fail_policy_before_network(
    monkeypatch, mock_hmc, saved_apply
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    policy = MinimumAffinityPolicy(90, "fail")
    setter = AsyncMock(return_value="changed")
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.resolve_ssh_names",
            AsyncMock(return_value=("system", None)),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core.require_minimum_affinity_policy_capability",
            AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.operation.set_minimum_affinity_policy",
            setter,
        ),
    ):
        result = hmc_provision_lpar(
            **_provision_args(minimum_affinity_policy=policy, power_on=False)
        )
    assert result.workflow_completed is True
    assert [step.step for step in result.steps][:5] == [
        "create",
        "apply_profile",
        "stamp",
        "minimum_affinity_policy",
        "network",
    ]
    setter.assert_awaited_once_with(
        ANY, "web01", policy, system_name_or_uuid=SYSTEM_UUID
    )


# ---------------------------------------------------------------------- #
# mksyscfg create path applies the profile before the network leg (#999)
# ---------------------------------------------------------------------- #


def _provision_via_406(
    mock_hmc,
    apply: AsyncMock,
    order: list[str],
    readback: httpx.Response | None = None,
):
    """Run provision down the mksyscfg fallback, recording call order."""
    lookups = iter(
        [
            httpx.Response(200, text=OTHER_LPAR_FEED),
            httpx.Response(200, text=OTHER_LPAR_FEED),
            readback or httpx.Response(200, text=_created_feed()),
        ]
    )
    _mock_execution_steps(mock_hmc).mock(return_value=httpx.Response(406))
    mock_hmc.routes["partitions"].side_effect = lambda request: next(
        lookups, httpx.Response(200, text=_created_feed())
    )
    network = mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(
        side_effect=lambda request: (
            order.append("network"),
            httpx.Response(201, text=NETWORK_ADAPTER_FEED),
        )[1]
    )

    async def _mksyscfg(*args, **kwargs):
        order.append("mksyscfg")

    with (
        patch(
            "hmcpctl.operations.lpar.creation.core.resolve_system_cli_name",
            new=AsyncMock(return_value="sys1"),
        ),
        patch(
            "hmcpctl.operations.lpar.creation.core.create_lpar_via_cli",
            new=AsyncMock(side_effect=_mksyscfg),
        ),
        patch(
            "hmcpctl.operations.lpar.creation.core.apply_lpar_profile_via_cli",
            new=apply,
        ),
    ):
        result = hmc_provision_lpar(**_provision_args())
    return result, network


def test_provision_mksyscfg_path_applies_profile_before_network(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    order: list[str] = []

    async def _apply(*args, **kwargs):
        order.append("apply")

    apply = AsyncMock(side_effect=_apply)
    result, _ = _provision_via_406(mock_hmc, apply, order)

    assert apply.await_args.args[1:] == ("sys1", "web01")
    assert order == ["mksyscfg", "apply", "network"]
    assert [s.step for s in result.steps][:4] == [
        "create",
        "apply_profile",
        "stamp",
        "network",
    ]
    assert result.steps[1] == WorkflowStep("apply_profile", "ok", "default_profile")
    assert result.workflow_completed is True


def test_provision_readback_error_after_mksyscfg_reports_the_create(
    monkeypatch, mock_hmc
):
    """A failed read-back after mksyscfg is a created resource, not a failed create."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    order: list[str] = []
    readback = httpx.Response(500)

    result, network = _provision_via_406(mock_hmc, AsyncMock(), order, readback)

    assert not network.called
    assert result.resource_created is None
    assert result.workflow_completed is False
    assert result.lpar_uuid is None
    assert [(s.step, s.status) for s in result.steps] == [("create", "error")]
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"


def test_provision_apply_error_skips_remaining_legs(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    order: list[str] = []
    apply = AsyncMock(side_effect=HMCCLIError("HSCL boom"))

    result, network = _provision_via_406(mock_hmc, apply, order)

    assert not network.called
    assert result.resource_created is True
    assert result.workflow_completed is False
    assert result.lpar_uuid == LPAR_UUID
    assert [(s.step, s.status) for s in result.steps] == [
        ("create", "ok"),
        ("apply_profile", "error"),
    ]
    operation = result.operation
    assert operation is not None
    assert (operation.state, operation.outcome) == ("terminal", "failed")
    assert "apply_profile step reported an error" in operation.warnings[0]


def test_provision_rest_create_reports_skipped_apply_step(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    apply = AsyncMock()

    with patch(
        "hmcpctl.operations.lpar.creation.core.apply_lpar_profile_via_cli", new=apply
    ):
        result = hmc_provision_lpar(**_provision_args())

    apply.assert_not_awaited()
    assert result.steps[1].step == "apply_profile"
    assert result.steps[1].status == "skipped"
    assert "set the current configuration" in result.steps[1].result
    assert not any("not applied" in w or "not performed" in w for w in result.warnings)
    assert result.workflow_completed is True


def test_provision_pauses_when_create_returns_no_uuid(
    monkeypatch, mock_hmc, creation_mock
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    apply_step = WorkflowStep("apply_profile", "ok", "default_profile")
    creation = LparCreationResult(True, None, None, (), apply_step)

    with patch(
        "hmcpctl.operations.lpar.provisioning.operation._create_and_stamp_lpar",
        new=creation_mock(creation),
    ):
        result = hmc_provision_lpar(**_provision_args())

    assert [(s.step, s.status) for s in result.steps] == [("create", "error")]
    assert result.workflow_completed is False
    assert result.operation is not None
    assert result.operation.outcome == "needs_attention"


@pytest.mark.asyncio
async def test_volume_group_check_ignores_uuid_case() -> None:
    """VolumeGroup atom ids read lower-case on V10R3 (#1202); a caller may not."""
    hmc = AsyncMock()
    hmc.list_volume_groups.return_value = [
        {"UUID": "00000051-abcd-4ef0-8abc-000000000051"}
    ]

    await _check_vg_exists(
        hmc,
        "00000005-ABCD-4EF0-8ABC-000000000005",
        "00000051-ABCD-4EF0-8ABC-000000000051",
    )


def test_provision_operation_refuses_a_vios_type_before_any_round_trip(monkeypatch):
    """V10R3 answers a LogicalPartition PUT typed Virtual IO Server with 500 REST0140."""
    _hmc_env(monkeypatch)
    args = _provision_args()

    with pytest.raises(ValueError, match="hmc_create_vios"):
        asyncio.run(
            preview_provision(
                None,  # type: ignore[arg-type]
                args["system_name_or_uuid"],
                ProvisionRequest(
                    name=args["name"],
                    adapters=args["adapters"],
                    storage=args["storage"],
                    resources=args["resources"],
                    partition_type="Virtual IO Server",  # type: ignore[arg-type]
                ),
            )
        )


def test_provision_tool_refuses_a_vios_type_before_logon(monkeypatch, mock_hmc):
    """A direct Python call bypasses the MCP schema; the tool still refuses first."""
    _hmc_env(monkeypatch)
    with pytest.raises(ValueError, match="hmc_create_vios"):
        hmc_provision_lpar(
            **_provision_args(partition_type="Virtual IO Server"),
        )
    assert not mock_hmc.calls


_SLOT = "21010020"
_DEDICATED = LparPcieAssignments(
    dedicated=(
        DedicatedPcieAssignment(profile_name="default_profile", drc_index=_SLOT),
    )
)
_OTHER_PROFILE = LparPcieAssignments(
    dedicated=(DedicatedPcieAssignment(profile_name="test_profile", drc_index=_SLOT),)
)


def test_a_dedicated_slot_must_name_the_created_profile():
    """Provision carries the slot into the profile it saves (ADR 0318), so the only
    profile a caller can name is the one the create writes."""
    validate_provision_assignments(_DEDICATED)
    with pytest.raises(ValueError, match="default_profile"):
        validate_provision_assignments(_OTHER_PROFILE)


def test_provision_tool_refuses_another_profile_before_logon(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    with pytest.raises(ValueError, match="ADR 0318"):
        hmc_provision_lpar(**_provision_args(assignments=_OTHER_PROFILE))
    assert not mock_hmc.calls


def _slot_writes(persistence, results):
    """An apply_validated_lpar_pcie_assignments stand-in recording what it was asked."""
    calls: list = []
    answers = iter(results)

    async def apply(_hmc, _system, _lpar, assignments, **_kwargs):
        calls.append((assignments, list(persistence.saved), list(persistence.defaults)))
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return calls, apply


def _provision_with(apply, **overrides):
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.prevalidate_lpar_pcie_assignments",
            new=AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core._check_dedicated_slots_free",
            new=AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.operation"
            ".apply_validated_lpar_pcie_assignments",
            new=apply,
        ),
    ):
        return hmc_provision_lpar(**_provision_args(**overrides))


def _ok(*names):
    return AssignmentResult(True, False, tuple(WorkflowStep(n, "ok") for n in names))


def test_a_dedicated_slot_is_written_to_the_saved_profile(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    calls, apply = _slot_writes(persistence, [_ok("dedicated[0]")])

    result = _provision_with(apply, assignments=_DEDICATED)

    assert result.operation.outcome == "configured"
    [(written, saved, defaults)] = calls
    assert saved[0].startswith("hmcpctl_")
    assert written == LparPcieAssignments(
        dedicated=(DedicatedPcieAssignment(saved[0], _SLOT),)
    )
    assert defaults == []
    assert persistence.defaults == saved
    steps = [step.step for step in result.steps]
    assert (
        steps.index("profile_readback")
        < steps.index("dedicated[0]")
        < steps.index("default_profile")
    )


def test_a_failed_slot_write_pauses_before_the_default_profile(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    failed = AssignmentResult(
        False, False, (WorkflowStep("dedicated[0]", "error", "x"),)
    )
    _calls, apply = _slot_writes(persistence, [failed])

    result = _provision_with(apply, assignments=_DEDICATED)

    assert result.operation.outcome == "needs_attention"
    assert persistence.defaults == []
    statuses = {(step.step, step.status) for step in result.steps}
    assert ("dedicated[0]", "error") in statuses
    assert ("default_profile", "skipped") in statuses


def test_a_failed_slot_write_leaves_a_stamped_ledgered_partition_to_abandon(
    monkeypatch, mock_hmc, persistence
):
    """The recovery path (ADR 0318): abandon writes nothing, and the partition stays
    stamped and ledgered for decommission, which removes it with its profiles."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    failed = AssignmentResult(
        False, False, (WorkflowStep("dedicated[0]", "error", "x"),)
    )
    _calls, apply = _slot_writes(persistence, [failed])
    paused = _provision_with(apply, request_id="slot-abandon", assignments=_DEDICATED)
    sent = len(mock_hmc.calls)

    abandoned = hmc_provision_lpar(request_id="slot-abandon", continuation="abandon")

    assert paused.operation.outcome == "needs_attention"
    assert paused.ownership_stamped is True
    assert persistence.saved and persistence.defaults == []
    assert (abandoned.operation.state, abandoned.operation.outcome) == (
        "terminal",
        "abandoned",
    )
    assert len(mock_hmc.calls) == sent
    with store.session() as conn:
        rows = conn.execute("SELECT kind, partition_uuid FROM ledger").fetchall()
    assert [tuple(row) for row in rows] == [("partition", LPAR_UUID)]


def test_a_raising_slot_write_reports_its_own_step(monkeypatch, mock_hmc, persistence):
    """The SR-IOV leg's steps never stand in for the slot leg's error."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    calls, apply = _slot_writes(
        persistence, [_ok("sriov[0]"), LookupError("slot inventory changed")]
    )
    both = LparPcieAssignments(dedicated=_DEDICATED.dedicated, sriov=(_SRIOV,))

    result = _provision_with(apply, assignments=both)

    assert calls[0][0].dedicated == ()
    steps = [(step.step, step.status) for step in result.steps]
    assert steps.count(("sriov[0]", "ok")) == 1
    assert ("dedicated", "error") in steps
    assert result.operation.outcome == "needs_attention"


def _slot_reads(monkeypatch, owner, io_slots):
    from hmcpctl.operations.lpar.provisioning import core as provision_module

    async def inventory(_hmc, _system):
        return SimpleNamespace(
            system="sys1",
            items=[SimpleNamespace(drc_index=_SLOT, owner_lpar=owner)],
        )

    async def rows(_config, system):
        assert system == "sys1"
        return [
            {"lpar_name": "lpar-b", "name": "default_profile", "io_slots": io_slots}
        ]

    monkeypatch.setattr(provision_module, "list_dedicated_slots", inventory)
    monkeypatch.setattr(provision_module, "read_profile_io_slot_rows", rows)
    return provision_module._check_dedicated_slots_free


@pytest.mark.parametrize(
    ("owner", "io_slots", "assignments", "match"),
    [
        ("lpar-b", "none", _DEDICATED, "owned by LPAR 'lpar-b'"),
        (None, f"{_SLOT}/none/0", _DEDICATED, "listed by a profile of LPAR lpar-b"),
        (
            None,
            "none",
            LparPcieAssignments(
                dedicated=(DedicatedPcieAssignment("default_profile", "2101FFFF"),)
            ),
            "not in the system's inventory",
        ),
    ],
    ids=["owned", "listed", "unknown"],
)
def test_an_unavailable_slot_is_refused_before_any_write(
    monkeypatch, owner, io_slots, assignments, match
):
    check = _slot_reads(monkeypatch, owner, io_slots)
    with pytest.raises(ValueError, match=match):
        asyncio.run(check(SimpleNamespace(config=None), "sys1", assignments))


def test_a_free_slot_passes_the_preflight(monkeypatch):
    check = _slot_reads(monkeypatch, None, "21010021/none/0")
    asyncio.run(check(SimpleNamespace(config=None), "sys1", _DEDICATED))


def test_a_dry_run_lists_the_slot_after_the_readback(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.prevalidate_lpar_pcie_assignments",
            new=AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.core._check_dedicated_slots_free",
            new=AsyncMock(),
        ),
    ):
        result = hmc_provision_lpar(
            **_provision_args(dry_run=True, assignments=_DEDICATED)
        )
    steps = [step.step for step in result.steps]
    assert steps[steps.index("profile_readback") + 1] == "dedicated[0]"


# ---------------------------------------------------------------------- #
# Journaled operation (ADR 0313)
# ---------------------------------------------------------------------- #


def _store_root() -> Path:
    return Path(os.environ[store.STATE_DIR_ENV])


def test_repeat_returns_the_same_operation_and_creates_once(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)

    first = hmc_provision_lpar(**_provision_args(request_id="same"))
    again = hmc_provision_lpar(**_provision_args(request_id="same"))

    assert first.operation is not None and again.operation is not None
    assert again.operation.operation_id == first.operation.operation_id
    assert again.workflow_completed is True
    assert create_route.call_count == 1


def test_missing_request_id_is_refused_before_any_call(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    with pytest.raises(OperationRefused, match="request_id"):
        hmc_provision_lpar(**_provision_args(request_id="bad id"))
    assert not mock_hmc.calls


def test_a_stamp_that_does_not_land_fails_the_operation(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    _partitions_after(mock_hmc, create_route, "no stamp here")

    result = hmc_provision_lpar(**_provision_args())

    operation = result.operation
    assert operation is not None
    assert (operation.state, operation.outcome) == ("terminal", "failed")
    assert "stamp did not land" in operation.warnings[0]
    assert result.ownership_stamped is False
    assert [(s.step, s.status) for s in result.steps] == [
        ("create", "ok"),
        ("stamp", "error"),
    ]


def _error_response(status: int, message: str) -> httpx.Response:
    return httpx.Response(
        status,
        text=(
            "<HttpErrorResponse><ReasonCode>Unknown internal error.</ReasonCode>"
            f"<Message> {message}</Message></HttpErrorResponse>"
        ),
    )


def _undecodable(charset: str) -> httpx.Response:
    """A successful reply that its *charset* parameter makes impossible to decode."""
    return httpx.Response(
        200, content=b"<a/>", headers={"content-type": f"text/xml; {charset}"}
    )


def _process_error(status: int | None, signal=None) -> asyncssh.ProcessError:
    return asyncssh.ProcessError(
        None, "mksyscfg", None, status, signal, status, "", "HSCL1234 failed"
    )


def _failed_create(
    monkeypatch, mock_hmc, *, rest=None, connect=None, run=None, after="absent", **args
):
    """Provision with one failing create; *after* is what the name lookup then finds.

    *connect* and *run* fail ``mksyscfg`` at that SSH stage, after a refused REST create.
    """
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create = _mock_execution_steps(mock_hmc)
    create.mock(side_effect=[rest or httpx.Response(406)])
    commands = []

    def feed(_request):
        if not (create.called or commands) or after == "absent":
            return httpx.Response(200, text=OTHER_LPAR_FEED)
        if after == "tls-mismatch":
            raise HMCTLSFingerprintError("mismatch")
        if after == "unreadable":
            return httpx.Response(503)
        return httpx.Response(200, text=_created_feed())

    mock_hmc.routes["partitions"].side_effect = feed

    async def execute(command, **_kwargs):
        commands.append(command)
        if isinstance(run, Exception):
            raise run
        return run

    @asynccontextmanager
    async def session(**_kwargs):
        if connect is not None:
            commands.append("connect")
            raise connect
        yield SimpleNamespace(run=execute)

    monkeypatch.setattr("hmcpctl.ssh.transport.asyncssh.connect", session)
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.creation.core.resolve_system_cli_name",
        AsyncMock(return_value="sys1"),
    )
    for module in ("creation", "provisioning"):
        monkeypatch.setattr(
            f"hmcpctl.operations.lpar.{module}.core.admit_creation_io", AsyncMock()
        )
    operation = hmc_provision_lpar(**_provision_args(**args)).operation
    assert operation is not None
    return operation


_IBMI = {
    "partition_type": "OS400",
    "physical_io": LparPhysicalIO(console_slot="hmc"),
}
_NOT_CREATED = [
    pytest.param({"rest": _error_response(400, "REST0002 Refused")}, id="http-400"),
    pytest.param({"rest": _error_response(500, "REST0126 Refused")}, id="rest0126"),
    pytest.param({"rest": httpx.ConnectError("refused")}, id="rest-connect"),
    pytest.param({"rest": httpx.ConnectTimeout("slow")}, id="rest-connect-timeout"),
    pytest.param({"run": _process_error(1)}, id="cli-exit-1"),
    pytest.param({"run": _process_error(1), **_IBMI}, id="native-exit-1"),
    pytest.param({"connect": asyncssh.PermissionDenied("no")}, id="ssh-login"),
    pytest.param({"connect": asyncssh.HostKeyNotVerifiable("no")}, id="ssh-host-key"),
    pytest.param({"connect": asyncssh.KeyImportError("no")}, id="ssh-bad-key"),
    pytest.param({"connect": socket.gaierror("no")}, id="ssh-no-host"),
    pytest.param({"connect": ConnectionRefusedError("no")}, id="ssh-refused"),
    pytest.param({"connect": FileNotFoundError("key")}, id="ssh-key-file"),
    # The mksyscfg fallback refuses an IBM i create without a console by itself.
    pytest.param({"partition_type": "OS400"}, id="refused-input"),
    # The record builder refuses a comma with an HMCCLIError, before any command.
    pytest.param({"name": "web,01"}, id="refused-name"),
    pytest.param({"name": "web,01", **_IBMI}, id="native-refused-name"),
]
_UNKNOWN = [
    pytest.param({"rest": httpx.ReadTimeout("slow")}, id="rest-timeout"),
    pytest.param({"rest": httpx.RemoteProtocolError("lost")}, id="rest-lost"),
    pytest.param({"rest": _error_response(500, "Not REST0126")}, id="other-500"),
    pytest.param({"rest": httpx.Response(503)}, id="http-503"),
    pytest.param({"rest": httpx.Response(200, text="<cut")}, id="unreadable-reply"),
    pytest.param({"rest": httpx.Response(201)}, id="empty-reply"),
    pytest.param({"rest": _undecodable("charset=idna")}, id="undecodable-body"),
    # The codec lookup of a name with a NUL raises a plain ValueError.
    pytest.param(
        {"rest": _undecodable("charset*=us-ascii''a%00b")}, id="undecodable-charset"
    ),
    pytest.param({"run": TimeoutError()}, id="cli-timeout"),
    pytest.param({"run": asyncssh.ConnectionLost("lost")}, id="cli-lost"),
    pytest.param({"run": SimpleNamespace(exit_status=None)}, id="cli-no-status"),
    pytest.param({"run": _process_error(None, "KILL")}, id="cli-signal"),
    pytest.param({"run": _process_error(137)}, id="cli-shell-signal"),
    pytest.param({"run": TimeoutError(), **_IBMI}, id="native-timeout"),
]


def _create_status(operation) -> list[tuple[str, str]]:
    return [(effect.key, effect.status) for effect in operation.effects]


@pytest.mark.parametrize("failure", _NOT_CREATED)
def test_a_proven_refusal_is_not_applied(monkeypatch, mock_hmc, failure):
    operation = _failed_create(monkeypatch, mock_hmc, **failure)

    assert (operation.state, operation.outcome) == ("terminal", "failed")
    assert _create_status(operation) == [("create", "not_applied")]
    assert "did not create the partition" in operation.warnings[0]


@pytest.mark.parametrize("after", ["absent", "unreadable"])
@pytest.mark.parametrize("failure", _UNKNOWN)
def test_an_unknown_completion_stays_uncertain(monkeypatch, mock_hmc, failure, after):
    operation = _failed_create(monkeypatch, mock_hmc, after=after, **failure)

    assert (operation.state, operation.outcome) == ("paused", "needs_attention")
    assert _create_status(operation) == [("create", "uncertain")]
    assert "the partition may still appear. Look for it" in operation.warnings[0]


@pytest.mark.parametrize(
    "failure",
    [
        {"rest": _error_response(400, "REST0002 Refused")},
        {"rest": httpx.ReadTimeout("slow")},
    ],
    ids=["refused", "unknown"],
)
def test_a_listed_partition_stays_uncertain(monkeypatch, mock_hmc, failure):
    operation = _failed_create(monkeypatch, mock_hmc, after="listed", **failure)

    assert operation.outcome == "needs_attention"
    assert _create_status(operation) == [("create", "uncertain")]
    assert "HTTP" in operation.warnings[0]


def test_an_unread_lookup_after_a_refusal_stays_uncertain(monkeypatch, mock_hmc):
    operation = _failed_create(
        monkeypatch, mock_hmc, rest=httpx.Response(400), after="unreadable"
    )

    assert _create_status(operation) == [("create", "uncertain")]
    assert operation.warnings == ("HMCError: HTTP 503",)


def test_a_tls_mismatch_in_the_lookup_is_reported_as_itself(monkeypatch, mock_hmc):
    operation = _failed_create(
        monkeypatch, mock_hmc, rest=httpx.ReadTimeout("slow"), after="tls-mismatch"
    )

    assert _create_status(operation) == [("create", "uncertain")]
    assert operation.warnings[0].startswith("HMCTLSFingerprintError")


def test_a_submission_error_without_a_cause_stays_uncertain(monkeypatch, mock_hmc):
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.creation.core.create_lpar_via_cli",
        AsyncMock(side_effect=CreateSubmissionError("outcome unknown")),
    )

    operation = _failed_create(monkeypatch, mock_hmc)

    assert _create_status(operation) == [("create", "uncertain")]


@pytest.mark.parametrize(
    "native",
    [{"affinity_group_id": 1}, {"hardware_mem_encryption": True}],
    ids=["affinity-group", "hardware-memory"],
)
def test_a_native_create_that_hides_its_cause_may_exist(monkeypatch, native):
    monkeypatch.setattr(
        "hmcpctl.ssh.lpar.run_hmc_command",
        AsyncMock(side_effect=HMCCLIError("timed out")),
    )
    config = HMCConfig.from_mapping({"host": "hmc.test", "user": "test"})
    attempt = CreateAttempt()

    async def create():
        with attempt.sending():
            await create_lpar_via_cli(
                config, "sys1", PartitionCreationSpec("web01", **native)
            )

    with pytest.raises(CreateSubmissionError) as raised:
        asyncio.run(create())

    assert raised.value.__cause__ is None
    assert attempt.may_exist is True


def test_a_value_error_from_the_send_is_not_applied(monkeypatch, mock_hmc):
    """Invalid SSH connection settings fail before sending the command."""
    monkeypatch.setattr(
        "hmcpctl.ssh.transport._connect_kwargs",
        Mock(side_effect=ValueError("Invalid SSH settings")),
    )

    operation = _failed_create(monkeypatch, mock_hmc)

    assert operation.outcome == "failed"
    assert _create_status(operation) == [("create", "not_applied")]
    assert "(ValueError)" in operation.warnings[0]


def test_a_failed_read_before_the_create_is_not_applied(monkeypatch, mock_hmc):
    """The same error type as a create that timed out, but nothing was sent."""
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.creation.core.require_memory_within_system",
        AsyncMock(side_effect=HMCTransportError("timed out")),
    )

    operation = _failed_create(monkeypatch, mock_hmc)

    assert_no_mutating_requests(mock_hmc)
    assert operation.outcome == "failed"
    assert _create_status(operation) == [("create", "not_applied")]


def test_a_later_error_stays_uncertain(monkeypatch, mock_hmc):
    """A ValueError after the create succeeded is no proof that none was sent."""
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.creation.core.stamp_created_lpar_ownership",
        AsyncMock(side_effect=ValueError("unexpected")),
    )

    operation = _failed_create(
        monkeypatch, mock_hmc, rest=httpx.Response(201, text=CREATED_LPAR_FEED)
    )

    assert _create_status(operation) == [("create", "uncertain")]
    assert "the partition may still appear" in operation.warnings[0]


# A new disk's volume group is named by canonical UUID.
GROUP_UUID = "00000000-0000-0000-0000-000000000051"


def _canonical_groups(mock_hmc, disks="<VirtualDisks/>"):
    text = VG_FEED.replace(VG_UUID, GROUP_UUID).replace(
        "<GroupName>rootvg</GroupName>", f"<GroupName>rootvg</GroupName>{disks}"
    )
    mock_hmc.routes["groups"].return_value = httpx.Response(200, text=text)


def test_capacity_creates_maps_and_ledgers_the_owned_disk(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _canonical_groups(mock_hmc)
    _mock_execution_steps(mock_hmc)
    storage = ProvisionStorage(
        VIOS_UUID, "lv_root", vg_uuid=GROUP_UUID, capacity_mib=20480
    )
    create_disk = AsyncMock(return_value={})

    with patch(
        "hmcpctl.operations.lpar.provisioning.operation._create_disk", new=create_disk
    ):
        result = hmc_provision_lpar(**_provision_args(storage=storage))

    assert result.workflow_completed is True
    create_disk.assert_awaited_once()
    assert [s.step for s in result.steps][3:6] == ["network", "create_disk", "storage"]
    disk = next(e for e in result.operation.effects if e.key == "disk")
    assert (disk.kind, disk.target) == ("vios.virtual_disk", f"vios:{VIOS_UUID}")
    assert disk.identity == {
        "vios_uuid": VIOS_UUID,
        "vg_uuid": GROUP_UUID,
        "disk_name": "lv_root",
        "capacity_mib": 20480,
    }
    with store.session() as conn:
        rows = conn.execute(
            "SELECT key, kind, partition_uuid FROM ledger ORDER BY key"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("partition", "partition", LPAR_UUID),
        ("root_disk", "virtual_disk", LPAR_UUID),
    ]


def test_mapped_existing_storage_is_never_ledgered(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    hmc_provision_lpar(**_provision_args())

    with store.session() as conn:
        kinds = [row[0] for row in conn.execute("SELECT kind FROM ledger")]
    assert kinds == ["partition"]


@pytest.mark.parametrize(
    ("storage", "match"),
    [
        (ProvisionStorage(VIOS_UUID, "lv", capacity_mib=1024), "vg_uuid"),
        (
            ProvisionStorage(
                VIOS_UUID, "hdisk1", "PhysicalVolume", VG_UUID, capacity_mib=1024
            ),
            "VirtualDisk",
        ),
    ],
)
def test_capacity_requires_virtual_disk_and_group(
    monkeypatch, mock_hmc, storage, match
):
    _hmc_env(monkeypatch)
    with pytest.raises(ValueError, match=match):
        hmc_provision_lpar(**_provision_args(storage=storage))
    assert not mock_hmc.calls


def test_existing_disk_name_refuses_new_disk(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _canonical_groups(
        mock_hmc,
        "<VirtualDisks><VirtualDisk><DiskName>lv_root</DiskName></VirtualDisk>"
        "</VirtualDisks>",
    )
    storage = ProvisionStorage(
        VIOS_UUID, "lv_root", vg_uuid=GROUP_UUID, capacity_mib=1024
    )
    with pytest.raises(ValueError, match="already exists"):
        hmc_provision_lpar(**_provision_args(storage=storage, dry_run=True))


def test_dry_run_records_nothing(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    result = hmc_provision_lpar(**_provision_args(dry_run=True))
    assert result.operation is None
    assert [s.step for s in result.steps][:2] == ["create", "stamp"]
    assert not _store_root().exists()


def test_a_withheld_delegated_tool_refuses_before_anything_is_recorded(
    monkeypatch, mock_hmc
):
    _hmc_env(monkeypatch)
    handler = provision_handler(
        TOOL_SECURITY, lambda name: name != "hmc_add_network_adapter", lambda *_: None
    )
    with pytest.raises(PermissionError, match="hmc_add_network_adapter"):
        handler(
            request_id="r-denied", exclusive_writer_window=True, **_provision_args()
        )
    assert not mock_hmc.calls
    assert not _store_root().exists()


def _deny_slot_target(name, _security, arguments):
    if name == "hmc_assign_dedicated_pcie_slot" and arguments.get("lpar_name_or_uuid"):
        raise PermissionError(f"{name} denied for the partition")


@pytest.mark.parametrize(
    ("permits", "authorize", "match"),
    [
        (
            lambda name: name != "hmc_assign_dedicated_pcie_slot",
            lambda *_: None,
            "hmc_assign_dedicated_pcie_slot is not permitted",
        ),
        (lambda _name: True, _deny_slot_target, "denied for the partition"),
    ],
    ids=["withheld", "target-denied"],
)
def test_a_dedicated_slot_needs_its_specialist_before_anything_is_recorded(
    monkeypatch, mock_hmc, permits, authorize, match
):
    _hmc_env(monkeypatch)
    handler = provision_handler(TOOL_SECURITY, permits, authorize)
    with pytest.raises(PermissionError, match=match):
        handler(
            request_id="r-slot-denied",
            exclusive_writer_window=True,
            **_provision_args(assignments=_DEDICATED),
        )
    assert not mock_hmc.calls
    assert not _store_root().exists()


def test_delegated_tools_follow_the_request():
    request = ProvisionRequest(
        name="web01",
        adapters=ProvisionAdapters(VLAN_ID),
        storage=ProvisionStorage(VIOS_UUID, "lv", vg_uuid=VG_UUID, capacity_mib=1024),
        resources=LparResources(min_memory=256, desired_memory=512, max_memory=1024),
        power_on=False,
        assignments=LparPcieAssignments(
            dedicated=_DEDICATED.dedicated, sriov=(_SRIOV,)
        ),
        minimum_affinity_policy=MinimumAffinityPolicy(80, "warn"),
    )
    assert delegated_tools(request) == (
        "hmc_create_lpar",
        "hmc_add_network_adapter",
        "hmc_map_storage_to_lpar",
        "hmc_save_current_partition_profile",
        "hmc_set_default_partition_profile",
        "hmc_create_virtual_disk",
        "hmc_set_minimum_affinity_policy",
        "hmc_assign_sriov_logical_port",
        "hmc_assign_dedicated_pcie_slot",
    )


def _plan_digest_of_tool_inputs() -> str:
    """The digest hmc_plan_lpar computes for _provision_args() on SYSTEM_UUID."""
    args = _provision_args()
    request = check_request(
        PlanRequest(
            name=args["name"],
            adapters=PlanAdapters(VLAN_ID),
            storage=PlanStorage("lv_boot", vios_uuid=VIOS_UUID),
            resources=args["resources"],
            system_name_or_uuid=SYSTEM_UUID,
        )
    )
    return plan_digest(request, _PLAN_TARGETS, "<default>")


_PLAN_TARGETS = PlanTargets(
    PlanSystem(f"<default>/{SYSTEM_UUID}", SYSTEM_UUID, "sys1"),
    PlanResource(VIOS_UUID, "vios1"),
    PlanResource(GROUP_UUID, "rootvg"),
)


def _fake_plan(calls: list):
    async def plan(hmc, *, connection, admit, request):
        calls.append(request)
        return SimpleNamespace(
            plan_digest=plan_digest(request, _PLAN_TARGETS, connection)
        )

    return plan


def test_a_matching_plan_digest_is_accepted_once(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    calls: list = []
    digest = _plan_digest_of_tool_inputs()

    with patch("hmcpctl.server_tools.lpar.provision.plan_lpar", new=_fake_plan(calls)):
        first = hmc_provision_lpar(
            **_provision_args(request_id="planned", expected_plan_digest=digest)
        )
        # The partition now exists, so a fresh plan would block; a repeat skips it.
        again = hmc_provision_lpar(
            **_provision_args(request_id="planned", expected_plan_digest=digest)
        )

    assert first.workflow_completed is True
    assert again.operation.operation_id == first.operation.operation_id
    assert len(calls) == 1
    assert create_route.call_count == 1


def test_a_mismatched_plan_digest_refuses_with_no_record(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    with (
        patch("hmcpctl.server_tools.lpar.provision.plan_lpar", new=_fake_plan([])),
        pytest.raises(OperationRefused, match="plan_digest_mismatch"),
    ):
        hmc_provision_lpar(**_provision_args(expected_plan_digest="0" * 64))
    assert not _store_root().exists()


def test_resume_reclassifies_and_continues(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create_route = _mock_execution_steps(mock_hmc)
    network = mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(500))
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(200, text=EMPTY_FEED))

    paused = hmc_provision_lpar(**_provision_args(request_id="resumed"))
    assert paused.operation.outcome == "needs_attention"
    network.mock(return_value=httpx.Response(201, text=NETWORK_ADAPTER_FEED))
    done = hmc_provision_lpar(
        request_id="resumed", continuation="resume", exclusive_writer_window=True
    )

    assert (done.operation.state, done.operation.outcome) == ("terminal", "configured")
    assert done.workflow_completed is True
    assert create_route.call_count == 1


_CREATED = httpx.Response(201, text=CREATED_LPAR_FEED)


def _uncertain_create(monkeypatch, mock_hmc, *later):
    """Provision with a create that times out unlisted; *later* answers its repeats."""
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    create = _mock_execution_steps(mock_hmc)
    create.mock(side_effect=[httpx.ReadTimeout("slow"), *later])

    def feed(_request):
        listed = create.call_count > 1 and later[create.call_count - 2] is _CREATED
        text = _created_feed() if listed else OTHER_LPAR_FEED
        return httpx.Response(200, text=text)

    mock_hmc.routes["partitions"].side_effect = feed
    paused = hmc_provision_lpar(**_provision_args(request_id="unsure"))
    assert _create_status(paused.operation) == [("create", "uncertain")]
    return create, paused.operation


def _resume(**extra):
    return hmc_provision_lpar(
        request_id="unsure",
        continuation="resume",
        exclusive_writer_window=True,
        **extra,
    ).operation


def _saved_request(operation) -> tuple[str, str]:
    with store.session() as conn:
        row = store.get_operation(conn, operation.operation_id)
    return row["request_json"], row["digest"]


@pytest.mark.parametrize("status", ["uncertain", "intended"])
def test_resume_repeats_an_open_create_only_when_confirmed(
    monkeypatch, mock_hmc, status
):
    create, paused = _uncertain_create(monkeypatch, mock_hmc, _CREATED)
    if status == "intended":
        effect = paused.effects[0]
        with store.session() as conn, store.write_transaction(conn):
            store.record_intent(
                conn, paused.operation_id, "create", effect.kind, effect.target
            )
    saved = _saved_request(paused)

    held = _resume()

    assert (held.state, held.outcome) == ("paused", "needs_attention")
    assert _create_status(held) == [("create", status)]
    assert "no create is still running" in held.warnings[0]
    assert held.warnings[0].endswith("or abandon")
    assert create.call_count == 1

    done = _resume(confirm_partition_absent=True)

    assert (done.state, done.outcome) == ("terminal", "configured")
    assert create.call_count == 2
    assert _saved_request(done) == saved


@pytest.mark.parametrize("stop", ["precondition", "system", "refused", "unknown"])
def test_a_confirmation_counts_for_one_resume(monkeypatch, mock_hmc, stop):
    answers = {"refused": httpx.Response(400), "unknown": httpx.ReadTimeout("slow")}
    later = [answers[stop]] if stop in answers else []
    create, _ = _uncertain_create(monkeypatch, mock_hmc, *later, _CREATED)
    module = "hmcpctl.operations.lpar.provisioning.operation"
    failing = {
        "precondition": ("_preflight_provision_request", [HMCError("unread")]),
        # The live check resolves the system first, then the body does.
        "system": ("resolve_system_uuid", [SYSTEM_UUID, HMCError("unread")]),
    }
    with monkeypatch.context() as patched:
        if stop in failing:
            name, effects = failing[stop]
            patched.setattr(f"{module}.{name}", AsyncMock(side_effect=effects))
        stopped = _resume(confirm_partition_absent=True)
    sent = 1 + len(later)
    assert (stopped.state, stopped.outcome) == ("paused", "needs_attention")
    assert _create_status(stopped) == [("create", "uncertain")]
    assert create.call_count == sent
    if stop == "refused":
        assert "outcome of the earlier create is still unknown" in stopped.warnings[0]

    assert "confirm_partition_absent" in _resume().warnings[0]
    assert create.call_count == sent

    assert _resume(confirm_partition_absent=True).outcome == "configured"
    assert create.call_count == sent + 1


@pytest.mark.parametrize("confirmed", [False, True])
def test_resume_adopts_a_late_partition(monkeypatch, mock_hmc, confirmed):
    create, _ = _uncertain_create(monkeypatch, mock_hmc)
    mock_hmc.routes["partitions"].side_effect = lambda _request: httpx.Response(
        200, text=_created_feed()
    )

    assert _resume(confirm_partition_absent=confirmed).outcome == "configured"
    assert create.call_count == 1


def test_a_create_proven_not_applied_resumes_without_a_confirmation(
    monkeypatch, mock_hmc
):
    create, paused = _uncertain_create(monkeypatch, mock_hmc, _CREATED)
    with store.session() as conn, store.write_transaction(conn):
        store.record_outcome(conn, paused.operation_id, "create", "not_applied", None)

    assert _resume().outcome == "configured"
    assert create.call_count == 2


@pytest.mark.parametrize("continuation", ["none", "abandon", "boot"])
def test_the_confirmation_is_refused_outside_resume(monkeypatch, continuation):
    monkeypatch.setattr(
        "hmcpctl.server_tools.lpar.provision.build_config",
        Mock(side_effect=AssertionError("configuration was read")),
    )
    with pytest.raises(ValueError, match="needs continuation=resume"):
        hmc_provision_lpar(
            **_provision_args(request_id="unsure"),
            continuation=continuation,
            confirm_partition_absent=True,
        )
    assert not _store_root().exists()


@pytest.mark.parametrize("value", ["true", 1])
def test_the_confirmation_accepts_only_a_boolean(value):
    handler = provision_handler(TOOL_SECURITY, lambda _name: True, lambda *_args: None)
    schema = TypeAdapter(
        get_type_hints(handler, include_extras=True)["confirm_partition_absent"]
    )
    with pytest.raises(ValidationError, match="valid boolean"):
        schema.validate_python(value)


def _withhold_save(name):
    return name != "hmc_save_current_partition_profile"


def _deny_vios(name, _security, arguments):
    if arguments.get("vios_name_or_uuid") == VIOS_UUID:
        raise PermissionError(f"{name} denied for the VIOS")


@pytest.mark.parametrize("continuation", ["resume", "abandon"])
@pytest.mark.parametrize(
    ("permits", "authorize", "match"),
    [
        (_withhold_save, lambda *_: None, "hmc_save_current_partition_profile"),
        (lambda _name: True, _deny_vios, "denied for the VIOS"),
    ],
)
def test_a_continuation_is_reauthorized_against_the_recorded_request(
    monkeypatch, mock_hmc, persistence, continuation, permits, authorize, match
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    persistence.readback = "the saved profile lacks a requested vNIC"
    paused = hmc_provision_lpar(**_provision_args(request_id="reauthorized"))
    assert paused.operation.outcome == "needs_attention"
    sent = len(mock_hmc.calls)

    handler = provision_handler(TOOL_SECURITY, permits, authorize)
    with pytest.raises(PermissionError, match=match):
        handler(
            request_id="reauthorized",
            continuation=continuation,
            exclusive_writer_window=True,
        )

    assert len(mock_hmc.calls) == sent
    again = hmc_provision_lpar(**_provision_args(request_id="reauthorized"))
    assert (again.operation.state, again.operation.outcome) == (
        paused.operation.state,
        "needs_attention",
    )


_SRIOV = SriovLogicalPortAssignment("default_profile", "1", "2", "3", Decimal(2))


def test_an_assignment_error_never_resumes_to_completed(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    failed = AssignmentResult(False, False, (WorkflowStep("sriov[0]", "error", "x"),))
    args = _provision_args(
        request_id="assigned", assignments=LparPcieAssignments(sriov=(_SRIOV,))
    )
    with (
        patch(
            "hmcpctl.operations.lpar.provisioning.core.prevalidate_lpar_pcie_assignments",
            new=AsyncMock(),
        ),
        patch(
            "hmcpctl.operations.lpar.provisioning.operation"
            ".apply_validated_lpar_pcie_assignments",
            new=AsyncMock(return_value=failed),
        ),
    ):
        paused = hmc_provision_lpar(**args)
        resumed = hmc_provision_lpar(
            request_id="assigned", continuation="resume", exclusive_writer_window=True
        )

    assert paused.operation.outcome == "needs_attention"
    assert ("sriov[0]", "error") in [(s.step, s.status) for s in paused.steps]
    assert resumed.operation.outcome == "needs_attention"
    assert "has no live check" in resumed.operation.warnings[0]


@pytest.mark.parametrize(
    ("value", "mac"),
    [
        ("AABBCCDDEEFF", "aa:bb:cc:dd:ee:ff"),
        ("aa-bb-cc-dd-ee-ff", "aa:bb:cc:dd:ee:ff"),
        (" AA:BB:CC:DD:EE:FF ", "aa:bb:cc:dd:ee:ff"),
        ("AABBCCDDEE", None),
        (None, None),
    ],
)
def test_mac_colon_form(value, mac):
    assert mac_colon_form(value) == mac


def test_each_vnic_is_authorized_against_its_backing_vios(monkeypatch, mock_hmc):
    from hmcpctl.operations.lpar.assignments import VnicAssignment
    from hmcpctl.operations.virtualization.vnic import VnicBackingSelector

    _hmc_env(monkeypatch)
    vnic = VnicAssignment(VnicBackingSelector("vios-b", "2", "1", "0", Decimal(5)), 1)
    seen: list[tuple[str, dict]] = []

    def authorize(name, _security, arguments):
        seen.append((name, dict(arguments)))
        if arguments.get("vios_name") == "vios-b":
            raise PermissionError(f"{name} denied for vios-b")

    handler = provision_handler(TOOL_SECURITY, lambda _name: True, authorize)
    with pytest.raises(PermissionError, match="vios-b"):
        handler(
            request_id="r-vnic",
            exclusive_writer_window=True,
            **_provision_args(assignments=LparPcieAssignments(vnics=(vnic,))),
        )
    vnics = [arguments for name, arguments in seen if name == "hmc_add_vnic"]
    assert vnics == [
        {
            "system_name_or_uuid": SYSTEM_UUID,
            "lpar_name_or_uuid": "web01",
            "vios_name": "vios-b",
            "profile": None,
        }
    ]
    mapping = next(a for name, a in seen if name == "hmc_map_storage_to_lpar")
    assert mapping["vios_name_or_uuid"] == VIOS_UUID
    assert not mock_hmc.calls
    assert not _store_root().exists()


# ---------------------------------------------------------------------- #
# Persistence through a saved profile (ADR 0313 Decisions 10-12, #1840)
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize("continuation", ["none", "resume"])
def test_the_writer_window_is_required(monkeypatch, mock_hmc, continuation):
    _hmc_env(monkeypatch)
    arguments = {} if continuation == "resume" else _provision_args()
    with pytest.raises(ValueError, match="exclusive_writer_window=true is required"):
        hmc_provision_lpar(
            request_id="r-window",
            continuation=continuation,
            exclusive_writer_window=False,
            **arguments,
        )
    assert not mock_hmc.calls
    assert not _store_root().exists()


def test_a_clean_run_saves_reads_back_defaults_and_activates_the_profile(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    power = mock_hmc.put(f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/do/PowerOn")

    result = hmc_provision_lpar(**_provision_args())

    operation = result.operation
    assert (operation.state, operation.outcome) == ("terminal", "configured")
    name = f"hmcpctl_{operation.operation_id[:12]}"
    assert persistence.saved == [name] and persistence.defaults == [name]
    profile = next(e for e in operation.effects if e.key == "profile")
    assert profile.target == f"lpar:{LPAR_UUID}/profile-name:{name}"
    assert profile.identity == {"profile_uuid": PROFILE_UUID, "profile_name": name}
    assert PROFILE_UUID in power.calls.last.request.content.decode()


def test_a_readback_mismatch_pauses_before_the_default_and_power_on(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    persistence.readback = "the saved profile lacks a requested vNIC"

    result = hmc_provision_lpar(**_provision_args())

    assert result.operation.outcome == "needs_attention"
    assert persistence.defaults == []
    steps = {s.step: s for s in result.steps}
    assert steps["profile_readback"].status == "error"
    assert "vNIC" in steps["profile_readback"].result
    assert (steps["default_profile"].status, steps["power_on"].status) == (
        "skipped",
        "skipped",
    )


def test_a_save_that_left_no_profile_stays_uncertain(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    persistence.profile_present = False

    result = hmc_provision_lpar(**_provision_args())

    profile = next(e for e in result.operation.effects if e.key == "profile")
    assert profile.status == "uncertain"
    assert result.operation.outcome == "needs_attention"


@pytest.mark.parametrize("landed", [False, True])
def test_a_raised_save_is_decided_by_the_profile_by_name(
    monkeypatch, mock_hmc, persistence, landed
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    mock_hmc.put(f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/do/PowerOn")

    async def refused(hmc, lpar_name_or_uuid, name, *, system_name_or_uuid, **_kwargs):
        if landed:
            persistence.saved.append(name)
        raise ValueError("refused")

    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    monkeypatch.setattr(provision_operation, "save_current_partition_profile", refused)
    result = hmc_provision_lpar(**_provision_args())

    profile = next(e for e in result.operation.effects if e.key == "profile")
    if landed:
        assert profile.status == "applied"
        assert result.operation.outcome == "configured"
    else:
        assert profile.status == "uncertain"
        assert result.operation.outcome == "needs_attention"
        step = {s.step: s for s in result.steps}["save_profile"]
        assert "ValueError" in step.result
        assert "unconfirmed" in step.result


def test_power_on_profile_adapter_warnings_reach_the_result(
    monkeypatch, mock_hmc, persistence
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)
    mock_hmc.put(f"/rest/api/uom/LogicalPartition/{LPAR_UUID}/do/PowerOn")

    async def dropped(*_args):
        return ("the profile drops adapter X",)

    monkeypatch.setattr(activation, "profile_adapter_warnings", dropped)
    result = hmc_provision_lpar(**_provision_args())

    assert result.operation.outcome == "configured"
    assert "the profile drops adapter X" in result.warnings


@pytest.mark.parametrize("landed", [False, True])
def test_an_unconfirmed_default_is_decided_by_the_partition(
    monkeypatch, mock_hmc, persistence, landed
):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    _mock_execution_steps(mock_hmc)

    async def unknown(
        hmc, lpar_name_or_uuid, profile_selector, *, system_name_or_uuid, **_kwargs
    ):
        persistence.defaults.append(profile_selector)
        return PartitionProfileOutcome(
            "default",
            system_name_or_uuid,
            lpar_name_or_uuid,
            "LogicalPartition",
            profile_selector,
            None,
        )

    async def partition(_hmc, _lpar):
        return {
            "DefaultProfileName": persistence.defaults[-1]
            if landed
            else "default_profile"
        }

    from hmcpctl.operations.lpar.provisioning import operation as provision_operation

    monkeypatch.setattr(provision_operation, "set_default_partition_profile", unknown)
    readback = AsyncMock(side_effect=partition)
    monkeypatch.setattr(provision_operation, "_partition_resource", readback)
    result = hmc_provision_lpar(**_provision_args())

    default = next(e for e in result.operation.effects if e.key == "default_profile")
    readback.assert_awaited_once()
    assert default.status == ("applied" if landed else "uncertain")
    assert result.operation.outcome == ("configured" if landed else "needs_attention")


def test_an_old_console_is_refused_before_anything_is_recorded(monkeypatch, mock_hmc):
    _hmc_env(monkeypatch)
    _mock_preconditions(mock_hmc)
    mock_hmc.routes["console"].return_value = httpx.Response(
        200, text=CONSOLE_FEED.replace("1060", "1050")
    )
    with pytest.raises(ValueError, match=r"10\.3\.1060 or later; .* 10\.3\.1050"):
        hmc_provision_lpar(**_provision_args())
    assert not _store_root().exists()
