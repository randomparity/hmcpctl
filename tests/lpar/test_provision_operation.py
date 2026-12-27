"""Live checks that classify an interrupted provision write (ADR 0313 Decision 3)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Self
from unittest.mock import AsyncMock

import pytest

from hmcpctl.documents.lpar import LparResources
from hmcpctl.documents.lpar_io import LparPhysicalIO
from hmcpctl.documents.partition_profile import apply_profile_patch
from hmcpctl.errors import HMCError
from hmcpctl.operations.logical import engine
from hmcpctl.operations.logical.engine import BodyResult, OperationRequest
from hmcpctl.operations.logical.models import EffectRecord
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionAdapters,
    ProvisionRequest,
    ProvisionStorage,
)
from hmcpctl.operations.lpar.provisioning.operation import (
    EFFECT_KINDS,
    expected_profile,
    provision_classifiers,
    readback_problem,
)

SYSTEM = "00000000-0000-0000-0000-0000000000a1"
LPAR = "00000000-0000-0000-0000-0000000000b2"
VIOS = "00000000-0000-0000-0000-0000000000c3"
GROUP = "00000000-0000-0000-0000-0000000000d4"
STAMP = "[hmcpctl owner:hmcpctl created:2026-11-02]"
OPERATION = "0123456789ab" + "0" * 20
SAVED = "hmcpctl_0123456789ab"
REQUEST = ProvisionRequest(
    name="lpar-a",
    adapters=ProvisionAdapters(100),
    storage=ProvisionStorage(VIOS, "lv-a", vg_uuid=GROUP, capacity_mib=1024),
    resources=LparResources(min_memory=256, desired_memory=512, max_memory=1024),
)


class FakeHMC:
    """The reads the classifiers make, answered from plain attributes."""

    def __init__(self) -> None:
        self.config = SimpleNamespace(agent_id=None)
        self.partitions: list[dict] = []
        self.adapters: list[dict] = []
        self.groups: list[dict] = []
        self.mappings: list[dict] = []
        self.state = "not activated"
        self.last_activated = "default_profile"
        self.default = "default_profile"

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def list_logical_partitions(self, _system: str) -> list[dict]:
        return self.partitions

    async def list_adapters(self, _lpar: str, _kind: str) -> list[dict]:
        return self.adapters

    async def list_volume_groups(self, _vios: str) -> list[dict]:
        return self.groups

    async def list_storage_mappings(self, _vios: str) -> list[dict]:
        return self.mappings

    async def get_logical_partition(self, uuid: str) -> dict:
        assert uuid == LPAR
        return {
            "UUID": uuid,
            "Resource": {
                "PartitionState": self.state,
                "LastActivatedProfile": {"text": self.last_activated},
                "DefaultProfileName": {"text": self.default},
            },
        }


def _partition(description: str | None = None, uuid: str = LPAR) -> dict:
    resource = {"PartitionName": "lpar-a"}
    if description is not None:
        resource["Description"] = description
    return {"UUID": uuid, "Resource": resource}


def _classify(
    hmc: FakeHMC, key: str, target: str, *, request=REQUEST, ctx=None, **options
):
    effect = EffectRecord(key, EFFECT_KINDS[key], target, "uncertain", None)
    classifier = provision_classifiers(
        request, lambda _connection, _host: hmc, **options
    )[effect.kind]
    context = ctx or SimpleNamespace(
        inline=False,
        host="hmc.test",
        connection="<default>",
        operation_id=OPERATION,
        arguments={"system_name_or_uuid": SYSTEM},
        partition=(SYSTEM, LPAR),
    )
    return asyncio.run(classifier(context, effect))


def _ledger_elsewhere(key: str, kind: str, identity: dict) -> None:
    """Record *identity* in another operation's ledger, as a completed run does."""

    async def body(ctx):
        ctx.ledger_add(key, kind, SYSTEM, LPAR, identity)
        return BodyResult("completed")

    request = OperationRequest("hmc_test_tool", "agent", "<default>", "h", "other", {})
    engine.submit(request, body, wait_seconds=10)


def test_create_classifies_by_name_on_the_system():
    hmc = FakeHMC()
    absent = _classify(hmc, "create", f"system:{SYSTEM}")
    assert absent.status == "needs_attention"
    assert "confirm_partition_absent=true" in absent.reason
    assert "--confirm-partition-absent" in absent.reason
    confirmed = _classify(hmc, "create", f"system:{SYSTEM}", partition_absent=True)
    assert (confirmed.status, confirmed.this_run_only) == ("not_applied", True)
    hmc.partitions = [_partition(STAMP)]
    for confirmation in (False, True):
        verdict = _classify(
            hmc, "create", f"system:{SYSTEM}", partition_absent=confirmation
        )
        assert verdict.status == "applied"
        assert verdict.identity == {
            "lpar_uuid": LPAR,
            "name": "lpar-a",
            "resumed": True,
        }


@pytest.mark.parametrize(
    "case", ["foreign", "several", "physical_io", "ledgered elsewhere"]
)
def test_create_never_adopts_what_it_cannot_prove(case):
    hmc = FakeHMC()
    hmc.partitions = [_partition()]
    request = REQUEST
    if case == "foreign":
        hmc.partitions = [_partition("[hmcpctl owner:other created:2026-11-02]")]
    elif case == "several":
        hmc.partitions = [_partition(), _partition(uuid=VIOS)]
    elif case == "physical_io":
        request = replace(REQUEST, physical_io=LparPhysicalIO(console_slot="hmc"))
    else:
        _ledger_elsewhere("partition", "partition", {"lpar_uuid": LPAR})
    verdict = _classify(hmc, "create", f"system:{SYSTEM}", request=request)
    assert verdict.status == "needs_attention"


@pytest.mark.parametrize(
    ("description", "status"),
    [
        (STAMP, "applied"),
        (None, "not_applied"),
        ("[hmcpctl owner:other created:2026-11-02]", "needs_attention"),
    ],
)
def test_stamp_classifies_by_the_description(description, status):
    hmc = FakeHMC()
    hmc.partitions = [_partition(description)]
    assert _classify(hmc, "stamp", f"lpar:{LPAR}").status == status


def _adapter(uuid: str, vlan: str = "100") -> dict:
    return {
        "UUID": uuid,
        "Resource": {"PortVLANID": vlan, "MACAddress": "AABBCCDDEEFF"},
    }


def test_network_classifies_by_the_adapters_on_the_vlan():
    hmc = FakeHMC()
    hmc.adapters = [_adapter("a0", vlan="200")]
    assert _classify(hmc, "network", f"lpar:{LPAR}").status == "not_applied"
    hmc.adapters.append(_adapter("a0000000-abcd-0000-8000-000000000001".upper()))
    verdict = _classify(hmc, "network", f"lpar:{LPAR.upper()}")
    assert (verdict.status, verdict.identity) == (
        "applied",
        {
            "adapter_uuid": "a0000000-abcd-0000-8000-000000000001",
            "mac": "aa:bb:cc:dd:ee:ff",
        },
    )
    hmc.adapters.append(_adapter("a2"))
    assert _classify(hmc, "network", f"lpar:{LPAR}").status == "needs_attention"


@pytest.mark.parametrize("target", [f"lpar:{VIOS}", f"vios:{LPAR}", "lpar:bad"])
def test_network_refuses_an_unbound_target_before_inventory(target):
    hmc = FakeHMC()
    hmc.list_adapters = AsyncMock(return_value=[_adapter(GROUP)])
    assert _classify(hmc, "network", target).status == "needs_attention"
    hmc.list_adapters.assert_not_awaited()


def _group(*disks: str) -> dict:
    virtual = [{"DiskName": name} for name in disks]
    return {"UUID": GROUP, "Resource": {"VirtualDisks": {"VirtualDisk": virtual}}}


def test_disk_classifies_by_name_in_its_group():
    hmc = FakeHMC()
    hmc.groups = [_group("other")]
    assert _classify(hmc, "disk", f"vios:{VIOS}").status == "not_applied"
    hmc.groups = [_group("other", "lv-a")]
    assert _classify(hmc, "disk", f"vios:{LPAR}").status == "needs_attention"
    verdict = _classify(hmc, "disk", f"vios:{VIOS.upper()}")
    assert verdict.status == "applied"
    assert verdict.identity == {
        "vios_uuid": VIOS,
        "vg_uuid": GROUP,
        "disk_name": "lv-a",
        "capacity_mib": 1024,
    }


@pytest.mark.parametrize("contents", [(), ("lv-a",)])
def test_disk_replay_holds_a_name_found_in_another_group(contents):
    hmc = FakeHMC()
    hmc.groups = [_group(*contents), {**_group("lv-a"), "UUID": LPAR}]
    assert _classify(hmc, "disk", f"vios:{VIOS}").status == "needs_attention"


def test_unreadable_disk_group_cannot_settle_creation():
    hmc = FakeHMC()
    hmc.groups = [{**_group("lv-a"), "UUID": "unreadable"}]
    assert _classify(hmc, "disk", f"vios:{VIOS}").status == "needs_attention"


def test_disk_another_operation_owns_needs_attention():
    _ledger_elsewhere(
        "root_disk",
        "virtual_disk",
        {"vios_uuid": VIOS.upper(), "vg_uuid": GROUP.upper(), "disk_name": "lv-a"},
    )
    hmc = FakeHMC()
    hmc.groups = [_group("lv-a")]
    assert _classify(hmc, "disk", f"vios:{VIOS}").status == "needs_attention"


def _disk_mapping(client):
    return {
        "Resource": {
            "Storage": {"VirtualDisk": {"DiskName": "lv-a"}},
            "AssociatedLogicalPartition": {
                "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{client}"
            },
        }
    }


def test_mapping_classifies_by_backing_and_client():
    hmc = FakeHMC()
    assert _classify(hmc, "storage", f"lpar:{LPAR}").status == "not_applied"
    hmc.mappings = [_disk_mapping(VIOS)]
    assert _classify(hmc, "storage", f"lpar:{LPAR}").status == "not_applied"
    hmc.mappings = [_disk_mapping(LPAR)]
    verdict = _classify(hmc, "storage", f"lpar:{LPAR.upper()}")
    assert (verdict.status, verdict.identity) == (
        "applied",
        {"vios_uuid": VIOS, "storage_name": "lv-a"},
    )


@pytest.mark.parametrize("requested", ["VirtualDisk", "PhysicalVolume"])
@pytest.mark.parametrize(
    ("observed", "field"),
    [
        ("VirtualDisk", "DiskName"),
        ("PhysicalVolume", "VolumeName"),
        ("VirtualOpticalMedia", "MediaName"),
    ],
)
def test_mapping_requires_the_requested_backing_kind(requested, observed, field):
    hmc = FakeHMC()
    mapping = _disk_mapping(LPAR)
    mapping["Resource"]["Storage"] = {observed: {field: "lv-a"}}
    hmc.mappings = [mapping]
    request = replace(REQUEST, storage=ProvisionStorage(VIOS, "lv-a", requested))
    verdict = _classify(hmc, "storage", f"lpar:{LPAR.upper()}", request=request)
    assert verdict.status == ("applied" if requested == observed else "not_applied")


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("target", [f"lpar:{VIOS.upper()}", f"vios:{LPAR}", "lpar:bad"])
def test_mapping_requires_the_guarded_client_before_lookup(target, inline):
    hmc = FakeHMC()
    hmc.mappings = [_disk_mapping(VIOS)]
    ctx = SimpleNamespace(
        inline=inline,
        partition=(SYSTEM, LPAR),
        host="hmc.test",
        connection="<default>",
    )
    assert _classify(hmc, "storage", target, ctx=ctx).status == "needs_attention"


@pytest.mark.parametrize(
    "client", ["malformed", "", "attributed", "ambiguous", "duplicate"]
)
def test_resume_keeps_uncertain_mapping_when_client_cannot_be_verified(client):
    hmc = FakeHMC()
    hmc.mappings = [
        _disk_mapping(LPAR if client in ("duplicate", "ambiguous") else client)
    ]
    backing = hmc.mappings[0]["Resource"]["Storage"]
    if client == "attributed":
        backing["VirtualDisk"]["DiskName"] = {"@attrs": {"ksv": "1"}, "text": "lv-a"}
    elif client == "ambiguous":
        backing["PhysicalVolume"] = {"VolumeName": "other"}
    elif client == "duplicate":
        hmc.mappings *= 2
    write = AsyncMock(side_effect=[HMCError("lost response"), {}])

    async def body(ctx):
        ctx.guard(SYSTEM, LPAR)
        await ctx.effect("storage", EFFECT_KINDS["storage"], f"lpar:{LPAR}", write)
        return BodyResult("completed")

    request = OperationRequest("hmc_test_tool", "agent", "<default>", "h", "map", {})
    first = engine.submit(request, body, wait_seconds=10)
    assert first.effects[0].status == "uncertain"
    resumed = engine.submit(
        request,
        body,
        wait_seconds=10,
        continuation="resume",
        classifiers=provision_classifiers(REQUEST, lambda _connection, _host: hmc),
    )
    write.assert_awaited_once()
    assert resumed.outcome == "needs_attention"
    assert resumed.effects[0].status == "uncertain"


@pytest.mark.parametrize(
    ("state", "last", "status"),
    [
        ("running", SAVED, "applied"),
        ("open firmware", SAVED, "applied"),
        ("running", "default_profile", "needs_attention"),
        ("not activated", SAVED, "needs_attention"),
    ],
)
def test_power_on_needs_the_saved_profile_activated(state, last, status):
    hmc = FakeHMC()
    hmc.state, hmc.last_activated = state, last
    assert _classify(hmc, "power_on", f"lpar:{LPAR}").status == status


@pytest.mark.parametrize("key", ["power_on", "default_profile", "apply_saved"])
def test_activation_classifiers_reject_a_different_partition_before_lookup(key):
    hmc = FakeHMC()
    hmc.get_logical_partition = AsyncMock()
    assert _classify(hmc, key, f"lpar:{SYSTEM}").status == "needs_attention"
    hmc.get_logical_partition.assert_not_awaited()


@pytest.mark.parametrize(
    ("default", "status"), [(SAVED, "applied"), ("default_profile", "not_applied")]
)
def test_default_profile_classifies_by_the_partition_setting(default, status):
    hmc = FakeHMC()
    hmc.default = default
    assert _classify(hmc, "default_profile", f"lpar:{LPAR}").status == status


def _applied_hmc() -> FakeHMC:
    """A partition after a proven apply: both profiles saved, adapter and disk held."""
    hmc = FakeHMC()
    hmc.last_activated = hmc.default = SAVED
    hmc.adapters = [_adapter("a0000000-abcd-0000-8000-000000000001")]
    hmc.mappings = [
        {
            "Resource": {
                "Storage": {"VirtualDisk": {"DiskName": "lv-a"}},
                "AssociatedLogicalPartition": {
                    "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{LPAR}"
                },
            }
        }
    ]
    return hmc


def _not_last(hmc: FakeHMC) -> None:
    hmc.last_activated = "default_profile"


def _not_last_and_active(hmc: FakeHMC) -> None:
    hmc.last_activated, hmc.state = "default_profile", "open firmware"


def _active(hmc: FakeHMC) -> None:
    hmc.state = "open firmware"


def _other_default(hmc: FakeHMC) -> None:
    hmc.default = "default_profile"


def _no_adapter(hmc: FakeHMC) -> None:
    hmc.adapters = []


def _no_mapping(hmc: FakeHMC) -> None:
    hmc.mappings = []


@pytest.mark.parametrize(
    ("change", "status"),
    [
        (lambda _hmc: None, "applied"),
        (_not_last, "not_applied"),
        (_not_last_and_active, "needs_attention"),
        (_active, "needs_attention"),
        (_other_default, "needs_attention"),
        (_no_adapter, "needs_attention"),
        (_no_mapping, "needs_attention"),
    ],
)
def test_the_saved_profile_apply_classifies_by_the_whole_proof(change, status):
    """ADR 0331: a resumed apply is applied only on the write's own full proof."""
    hmc = _applied_hmc()
    change(hmc)
    assert _classify(hmc, "apply_saved", f"lpar:{LPAR}").status == status


def _profile_element(*, vlan="100", vscsi=True, vnics=0, sriov=0, memory=512):
    from xml.etree import ElementTree as ET

    from unit.test_lpar_reconfigure import profile_document

    from hmcpctl.documents.partition_profile import apply_profile_patch

    element = profile_document()
    ns = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
    adapters = ET.SubElement(element, f"{ns}ProfileVirtualIOAdapters")
    cna = ET.SubElement(adapters, f"{ns}ProfileClientNetworkAdapter")
    ET.SubElement(cna, f"{ns}PortVLANID").text = vlan
    if vscsi:
        ET.SubElement(adapters, f"{ns}ProfileVirtualSCSIClientAdapter")
    for _ in range(vnics):
        ET.SubElement(adapters, f"{ns}ProfileVirtualNICDedicated")
    for _ in range(sriov):
        ET.SubElement(adapters, f"{ns}ProfileSRIOVEthernetLogicalPort")
    return apply_profile_patch(element, expected_profile(_request(memory=memory)))


def _request(memory=512, vnics=0):
    from hmcpctl.operations.lpar.assignments import LparPcieAssignments

    assignments = LparPcieAssignments(vnics=(object(),) * vnics)  # type: ignore[arg-type]
    return replace(
        REQUEST,
        resources=LparResources(
            min_memory=256, desired_memory=memory, max_memory=1024, desired_vcpus=1
        ),
        assignments=assignments,
    )


def test_a_matching_profile_reads_back_clean():
    assert readback_problem(_profile_element(), _request(), 0) is None


@pytest.mark.parametrize("rendered", ["1", "1.0", "1.00"])
def test_whole_processing_units_read_back_as_the_hmc_renders_them(rendered):
    request = replace(
        _request(),
        resources=LparResources(
            min_memory=256,
            desired_memory=512,
            max_memory=1024,
            desired_vcpus=1,
            desired_procs=1.0,
        ),
    )
    element = apply_profile_patch(_profile_element(), expected_profile(request))
    units = next(e for e in element.iter() if e.tag.endswith("DesiredProcessingUnits"))
    units.text = rendered

    assert readback_problem(element, request, 0) is None


def test_a_profile_whose_range_excludes_the_request_reads_back_as_a_mismatch():
    request = replace(
        _request(),
        resources=LparResources(
            min_memory=256, desired_memory=512, max_memory=1024, desired_vcpus=8
        ),
    )

    assert "processors" in (readback_problem(_profile_element(), request, 0) or "")


@pytest.mark.parametrize(
    ("element", "request_", "sriov", "problem"),
    [
        ({"memory": 768}, {}, 0, "memory"),
        ({"vlan": "200"}, {}, 0, "VLAN"),
        ({"vscsi": False}, {}, 0, "virtual SCSI"),
        ({}, {"vnics": 1}, 0, "vNIC"),
        ({}, {}, 1, "SR-IOV"),
    ],
)
def test_a_profile_missing_what_provision_built_is_named(
    element, request_, sriov, problem
):
    found = readback_problem(_profile_element(**element), _request(**request_), sriov)
    assert found is not None and problem in found


def test_installer_media_needs_its_vscsi_adapter_in_the_saved_profile():
    from xml.etree import ElementTree as ET

    element = _profile_element()
    found = readback_problem(element, _request(), 0, optical_slot=4)
    assert found is not None and "installer media's slot 4" in found
    ns = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
    adapter = next(element.iter(f"{ns}ProfileVirtualSCSIClientAdapter"))
    ET.SubElement(adapter, f"{ns}VirtualSlotNumber").text = "4"
    assert readback_problem(element, _request(), 0, optical_slot=4) is None


def test_a_running_operation_reports_no_step_for_a_write_in_flight():
    from hmcpctl.operations.logical.models import OperationRecord
    from hmcpctl.operations.lpar.provisioning.operation import result_from_record

    effects = (
        EffectRecord(
            "create", "lpar.create", "system:s", "applied", {"lpar_uuid": LPAR}
        ),
        EffectRecord("stamp", "lpar.ownership_stamp", f"lpar:{LPAR}", "intended", None),
    )
    record = OperationRecord(
        "0" * 32,
        "r",
        "hmc_provision_lpar",
        "<default>",
        SYSTEM,
        LPAR,
        "running",
        "creating",
        None,
        effects,
        (),
        False,
        (),
        (),
        None,
        "t",
        "t",
    )
    result = result_from_record(record)
    assert [(s.step, s.status) for s in result.steps] == [("create", "ok")]
    assert result.ownership_stamped is None
    paused = replace(record, state="paused", outcome="needs_attention")
    assert [s.status for s in result_from_record(paused).steps] == ["ok", "error"]


def test_a_paused_result_carries_the_engine_s_reason():
    from hmcpctl.operations.logical.models import OperationRecord
    from hmcpctl.operations.lpar.provisioning.operation import result_from_record

    effects = (
        EffectRecord(
            "create", "lpar.create", "system:s", "applied", {"lpar_uuid": LPAR}
        ),
        EffectRecord(
            "network", EFFECT_KINDS["network"], f"lpar:{LPAR}", "uncertain", None
        ),
    )
    body_result = {
        "resource_created": True,
        "workflow_completed": False,
        "lpar_uuid": LPAR,
        "dry_run": False,
        "ownership_stamped": True,
        "steps": [
            {"step": "create", "status": "ok"},
            {"step": "network", "status": "error", "result": "HMCError: x"},
        ],
        "warnings": ["Change location not read"],
    }
    record = OperationRecord(
        "0" * 32,
        "r",
        "hmc_provision_lpar",
        "<default>",
        SYSTEM,
        LPAR,
        "paused",
        "creating",
        "needs_attention",
        effects,
        (),
        False,
        ("effect network: the VLAN's adapters are ambiguous",),
        ("resume", "abandon"),
        body_result,
        "t",
        "t",
    )
    result = result_from_record(record)
    assert result.steps[1].result == "HMCError: x"
    assert result.warnings == (
        "Change location not read",
        "effect network: the VLAN's adapters are ambiguous",
    )
    stale = replace(
        record,
        state="terminal",
        outcome="failed",
        result={**body_result, "workflow_completed": True},
    )
    assert result_from_record(stale).workflow_completed is False


def test_unavailable_inventory_cannot_settle_an_uncertain_disk_creation():
    hmc = FakeHMC()
    hmc.groups = [{"UUID": GROUP, "Resource": {}}]
    with pytest.raises(HMCError, match="VirtualDisks"):
        _classify(hmc, "disk", f"vios:{VIOS}")
    hmc.groups = [_group()]
    assert _classify(hmc, "disk", f"vios:{VIOS}").status == "not_applied"


def test_replay_requires_valid_partition_and_adapter_observations():
    hmc = FakeHMC()
    hmc.adapters = [_adapter("invalid")]
    assert _classify(hmc, "network", f"lpar:{LPAR}").status == "needs_attention"
    hmc.partitions = [_partition(uuid="invalid")]
    assert _classify(hmc, "create", f"system:{SYSTEM}").status == "needs_attention"


@pytest.mark.parametrize("saved", [SYSTEM.upper(), VIOS])
def test_unguarded_create_uses_the_original_system_before_settling(saved):
    hmc = FakeHMC()
    hmc.list_logical_partitions = AsyncMock(return_value=[_partition(STAMP)])
    write = AsyncMock(side_effect=HMCError("lost"))

    async def body(ctx):
        await ctx.effect("create", EFFECT_KINDS["create"], f"system:{saved}", write)
        return BodyResult("completed")

    request = OperationRequest(
        "hmc_test_tool",
        "agent",
        "<default>",
        "h",
        "create",
        {"system_name_or_uuid": SYSTEM},
    )
    first = engine.submit(request, body, wait_seconds=10)
    assert first.partition_uuid is None
    resumed = engine.submit(
        request,
        body,
        wait_seconds=10,
        continuation="resume",
        classifiers=provision_classifiers(REQUEST, lambda *_: hmc),
    )
    write.assert_awaited_once()
    if saved == VIOS:
        hmc.list_logical_partitions.assert_not_awaited()
        assert resumed.outcome == "needs_attention"
        assert resumed.effects[0].status == "uncertain"
    else:
        hmc.list_logical_partitions.assert_awaited_once_with(saved)
        assert resumed.effects[0].status == "applied"


def test_guarded_create_cannot_adopt_a_replacement_or_another_system():
    hmc = FakeHMC()
    hmc.partitions = [_partition(STAMP, VIOS)]
    assert _classify(hmc, "create", f"system:{SYSTEM}").status == "needs_attention"
    assert _classify(hmc, "create", f"system:{VIOS}").status == "needs_attention"


def test_root_mapping_names_are_exact_and_can_have_attributes():
    hmc = FakeHMC()
    row = _disk_mapping(LPAR.upper())
    hmc.mappings = [row]
    disk = row["Resource"]["Storage"]["VirtualDisk"]
    disk["DiskName"] = "LV-A"
    assert _classify(hmc, "storage", f"lpar:{LPAR}").status == "not_applied"
    disk["DiskName"] = {"text": "lv-a"}
    assert _classify(hmc, "storage", f"lpar:{LPAR}").status == "applied"


@pytest.mark.parametrize("guarded_name", ["different", REQUEST.name])
def test_worker_stamp_requires_a_unique_name_bound_to_the_guard(
    monkeypatch, guarded_name
):
    from hmcpctl.operations.lpar.provisioning import operation

    hmc = FakeHMC()
    hmc.partitions = [_partition(), _partition(uuid=VIOS)]
    hmc.partitions[0]["Resource"]["PartitionName"] = guarded_name
    write = AsyncMock()
    monkeypatch.setattr(operation, "stamp_created_lpar_ownership", write)
    run = operation._Run(SimpleNamespace(inline=False), hmc, SYSTEM, REQUEST)
    with pytest.raises(HMCError, match="unique provisioned name"):
        asyncio.run(run._write_stamp(SYSTEM, LPAR))
    write.assert_not_awaited()
    with pytest.raises(HMCError, match="unique provisioned name"):
        _classify(hmc, "stamp", f"lpar:{LPAR}")


def test_unloaded_optical_and_unmapped_adapter_do_not_change_the_root_proof():
    from conftest import live_fixture

    from hmcpctl.client.client_parse import parse_hmc_feed
    from hmcpctl.operations.lpar.provisioning import operation

    capture = live_fixture("rest-vios-scsi-mapping-unmapped-adapter")
    entry = parse_hmc_feed(capture["body"], capture["path"])[0]
    rows = entry["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    optical, adapter, _ = rows
    hmc = _applied_hmc()
    hmc.mappings.extend([optical, adapter])
    for key in ("storage", "apply_saved"):
        assert _classify(hmc, key, f"lpar:{LPAR}").status == "applied"

    hmc.list_vios = AsyncMock(return_value=[entry])
    assert (
        asyncio.run(operation._partition_disks(hmc, SYSTEM, LPAR, REQUEST.storage))
        == []
    )

    adapter["ServerAdapter"]["BackingDeviceName"] = "lv-a"
    with pytest.raises(HMCError, match="backing"):
        _classify(hmc, "storage", f"lpar:{LPAR}")


@pytest.mark.parametrize("key", ["storage", "apply_saved"])
@pytest.mark.parametrize(
    "vios, group",
    [(VIOS.upper(), GROUP.upper()), (LPAR, GROUP), (VIOS, LPAR), (VIOS, "bad")],
)
def test_matching_disk_requires_consistent_group_link(key, vios, group):
    hmc = _applied_hmc()
    disk = hmc.mappings[0]["Resource"]["Storage"]["VirtualDisk"]
    disk["VolumeGroup"] = {
        "rel": "related",
        "href": f"/rest/api/uom/VirtualIOServer/{vios}/VolumeGroup/{group}",
    }
    if group == GROUP.upper():
        assert _classify(hmc, key, f"lpar:{LPAR}").status == "applied"
    else:
        with pytest.raises(HMCError, match="VolumeGroup"):
            _classify(hmc, key, f"lpar:{LPAR}")
