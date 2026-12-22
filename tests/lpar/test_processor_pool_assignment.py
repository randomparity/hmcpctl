"""Pool admission and independent partition, membership and profile verification."""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from conftest import live_fixture
from defusedxml import ElementTree as ET
from resource_uuid_cases import INVALID_UUIDS, MIXED, NIL, NON_STRING_UUIDS, VALID_UUIDS

from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.lpar import (
    LparResources,
    reject_update_only_processor_fields,
    validate_resource_inputs,
)
from hmcpctl.documents.partition_profile import parse_profile
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar import dlpar, processor_pool
from hmcpctl.operations.lpar.assignments import LparPcieAssignments
from hmcpctl.operations.lpar.profiles.core import read_selected_native_profile
from hmcpctl.operations.systems import processor_pool_update
from hmcpctl.xmlutil import element_to_dict, parse_feed

SYS = "00000001-abcd-4ef0-8abc-000000000001"
PPC = "PartitionProcessorConfiguration"
CONF = f"{PPC}/SharedProcessorConfiguration"
CUR = f"{PPC}/CurrentSharedProcessorConfiguration"


def node(document, path):
    return document.find("/".join(f"{{{UOM_NS}}}{part}" for part in path.split("/")))


def slot(num, uuid, name, *, maximum=None, membership=None):
    resource = {"PoolID": str(num), "PoolName": name}
    if maximum is not None:
        resource.update(
            MaximumProcessingUnits=maximum,
            CurrentReservedProcessingUnits="1",
            PendingReservedProcessingUnits="1",
        )
    if membership is not None:
        resource["AssignedPartitions"] = {
            "link": [{"href": f"/LogicalPartition/{m}"} for m in membership]
        }
    return {"UUID": uuid, "Resource": resource}


@pytest.fixture
def hardware(monkeypatch):
    document = ET.fromstring(live_fixture("rest-lpar-entry")["body"]).find(
        f".//{{{UOM_NS}}}LogicalPartition"
    )
    identity = node(document, "Metadata/Atom/AtomID").text
    hmc = AsyncMock()
    hmc.get_managed_system.return_value = {
        "UUID": SYS,
        "Resource": {
            "State": "operating",
            "MachineTypeModelAndSerialNumber": {
                "MachineType": "9999",
                "Model": "001",
                "SerialNumber": "ABC123",
            },
            "AssociatedSystemProcessorConfiguration": {
                "CurrentAvailableSystemProcessorUnits": "10"
            },
        },
    }
    hmc.read_logical_partition_document.side_effect = lambda *_: (
        copy.deepcopy(document),
        "etag",
    )
    slots = [
        slot(0, SYS, "DefaultPool", membership=[identity]),
        slot(
            1, "00000002-abcd-4ef0-8abc-000000000002", "1", maximum="20", membership=[]
        ),
        slot(2, "00000003-abcd-4ef0-8abc-000000000003", "SharedPool02"),
    ]
    hmc.list_shared_processor_pools.side_effect = lambda *_: copy.deepcopy(slots)
    hmc.list_pool_partition_entries.side_effect = lambda *_: [
        {"UUID": identity, "Resource": element_to_dict(document)}
    ]

    async def submit(uuid, updates, subject):
        mapping = updates(copy.deepcopy(document))
        for path, value in mapping.items():
            node(document, path).text = value
        value = int(mapping[f"{CONF}/SharedProcessorPoolID"])
        node(document, f"{CUR}/CurrentSharedProcessorPoolID").text = str(value)
        for i, item in enumerate(slots):
            item["Resource"]["AssignedPartitions"] = {
                "link": [{"href": f"/LogicalPartition/{identity}"}]
                if i == value
                else []
            }

    hmc.validate_logical_partition_update.side_effect = lambda uuid, updates, subject: (
        updates(copy.deepcopy(document))
    )
    hmc.update_logical_partition.side_effect = submit
    owner = AsyncMock(return_value=identity)
    monkeypatch.setattr(dlpar, "resolve_and_authorize_lpar_mutation", owner)
    profile = (
        Path(__file__).parents[1]
        / "fixtures/partition_profile_contract/normalized-profile.xml"
    )
    saved = SimpleNamespace(element=parse_profile(profile.read_text()))
    monkeypatch.setattr(
        processor_pool, "read_selected_native_profile", AsyncMock(return_value=saved)
    )
    native = AsyncMock(return_value="24")
    monkeypatch.setattr(processor_pool_update, "run_hmc_command", native)
    return SimpleNamespace(
        hmc=hmc, uuid=identity, doc=document, slots=slots, owner=owner, native=native
    )


async def assign(hw, selector, **values):
    return await dlpar.set_lpar_processors(
        hw.hmc,
        hw.uuid,
        LparResources(shared_processor_pool=selector, **values),
        system_name_or_uuid=SYS,
    )


@pytest.mark.asyncio
async def test_assign_exact_numeric_name_then_return_by_id(hardware):
    hw = hardware
    outward = await assign(hw, "1")
    assert outward["workflow_completed"] is True
    assert outward["pool_assignment"] == {
        "target_pool_id": 1,
        "configured": "matched",
        "current": "matched",
        "membership": "matched",
        "saved_profile": "mismatched",
        "running": "unavailable",
    }
    assert outward["runtime_verification"] == "unavailable"
    back = await assign(hw, 0)
    assert back["pool_assignment"]["saved_profile"] == "matched"
    assert back["workflow_completed"] is True
    assert hw.hmc.update_logical_partition.await_count == 2
    assert "--level pool" in hw.native.await_args.args[1]


@pytest.mark.asyncio
async def test_same_pool_reads_without_write_and_mixed_request_still_writes(hardware):
    hw = hardware
    same = await assign(hw, 0)
    assert same["submission_status"] == "not-needed" and same["workflow_completed"]
    hw.hmc.update_logical_partition.assert_not_awaited()
    result = await assign(hw, 0, desired_procs=0.2)
    assert result["workflow_completed"]
    hw.hmc.update_logical_partition.assert_awaited_once()


@pytest.mark.parametrize(
    ("selector", "error"),
    [("missing", "No shared processor pool"), (2, "unconfigured")],
)
@pytest.mark.asyncio
async def test_unknown_and_unconfigured_refuse_before_write(hardware, selector, error):
    with pytest.raises(ValueError, match=error):
        await assign(hardware, selector)
    hardware.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_dedicated_and_unowned_refused_before_effects(hardware):
    hw = hardware
    hw.owner.side_effect = PermissionError("unowned")
    with pytest.raises(PermissionError, match="unowned"):
        await assign(hw, 1)
    hw.hmc.list_shared_processor_pools.assert_not_awaited()
    hw.owner.side_effect = None
    for prefix in ("", "Current"):
        node(hw.doc, f"{PPC}/{prefix}HasDedicatedProcessors").text = "true"
        node(hw.doc, f"{PPC}/{prefix}SharingMode").text = "keep idle procs"
    with pytest.raises(ValueError, match="shared-processor partition"):
        await assign(hw, 1)
    hw.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_reservation_refusal_precedes_rename(hardware):
    hw = hardware
    hw.slots[1]["Resource"]["MaximumProcessingUnits"] = "1"
    with pytest.raises(ValueError, match="insufficient capacity"):
        await dlpar.modify_lpar(
            hw.hmc,
            hw.uuid,
            LparResources(shared_processor_pool=1),
            LparPcieAssignments(),
            system_name_or_uuid=SYS,
            new_name="later",
        )
    hw.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_acknowledgement_with_missing_target_membership_stops_completion(
    hardware,
):
    hw = hardware
    submit = hw.hmc.update_logical_partition.side_effect

    async def missing(*args):
        await submit(*args)
        hw.slots[1]["Resource"].pop("AssignedPartitions")

    hw.hmc.update_logical_partition.side_effect = missing
    result = await assign(hw, 1)
    assert result["pool_assignment"]["membership"] == "unavailable"
    assert not result["workflow_completed"]


@pytest.mark.asyncio
async def test_return_capacity_unavailable_fails_closed(hardware):
    hardware.native.side_effect = HMCError("capacity unavailable")
    with pytest.raises(HMCError, match="capacity unavailable"):
        await assign(hardware, 0)
    hardware.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.parametrize("selector", [True, False, -1, "", 1.5])
def test_invalid_selectors_refused(selector):
    with pytest.raises(ValueError, match="shared_processor_pool"):
        validate_resource_inputs(LparResources(shared_processor_pool=selector))


def test_selector_zero_is_an_update_only_field():
    with pytest.raises(ValueError, match="only for a partition update"):
        reject_update_only_processor_fields(LparResources(shared_processor_pool=0))


@pytest.mark.asyncio
async def test_selected_pool_identity_changed_after_submission(hardware):
    hw = hardware
    submit = hw.hmc.update_logical_partition.side_effect

    async def replaced(*args):
        await submit(*args)
        hw.slots[1]["UUID"] = "00000004-abcd-4ef0-8abc-000000000004"

    hw.hmc.update_logical_partition.side_effect = replaced
    result = await assign(hw, 1)
    assert result["pool_assignment"]["membership"] == "mismatched"
    assert result["workflow_completed"] is False


@pytest.mark.asyncio
async def test_changed_entitlement_between_preflight_and_write(hardware):
    hw = hardware

    async def concurrent_change(uuid, updates, subject):
        node(hw.doc, f"{CUR}/CurrentProcessingUnits").text = "0.33"
        updates(copy.deepcopy(hw.doc))
        pytest.fail("changed source reached submission")

    hw.hmc.update_logical_partition.side_effect = concurrent_change
    with pytest.raises(ValueError, match="entitlement changed"):
        await assign(hw, 1)


@pytest.mark.asyncio
async def test_mismatching_partition_id_blocks_move_even_when_pool_lists_lpar(hardware):
    hw = hardware
    submit = hw.hmc.update_logical_partition.side_effect

    async def stale(*args):
        await submit(*args)
        node(hw.doc, f"{CUR}/CurrentSharedProcessorPoolID").text = "0"

    hw.hmc.update_logical_partition.side_effect = stale
    result = await assign(hw, 1)
    assert result["pool_assignment"]["current"] == "mismatched"
    assert result["pool_assignment"]["membership"] == "matched"
    assert not result["workflow_completed"]


@pytest.mark.asyncio
async def test_same_pool_refuses_disagreeing_selected_member_entitlement_before_rename(
    hardware,
):
    hw = hardware
    entries = hw.hmc.list_pool_partition_entries.side_effect()
    entry = entries[0]["Resource"][PPC]["CurrentSharedProcessorConfiguration"]
    entry["CurrentProcessingUnits"] = "0.10"
    hw.hmc.list_pool_partition_entries.side_effect = None
    hw.hmc.list_pool_partition_entries.return_value = entries
    with pytest.raises(
        ValueError, match="differs between the partition and capacity inventory"
    ):
        await dlpar.modify_lpar(
            hw.hmc,
            hw.uuid,
            LparResources(shared_processor_pool=0, desired_procs=1.0),
            LparPcieAssignments(),
            system_name_or_uuid=SYS,
            new_name="later",
        )
    hw.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_pool_and_stale_saved_profile_override_sync_policy(hardware):
    node(hardware.doc, "CurrentProfileSync").text = "On"
    result = await assign(hardware, 1)
    assert result["pool_assignment"]["saved_profile"] == "mismatched"
    assert result["change_location"]["lives_in"] == "current-configuration"
    assert result["change_location"]["current_profile_sync"] == "On"
    assert any("different processor pool" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_compound_runtime_sharing_mismatch_survives_unknown_running_pool(
    hardware,
):
    hw = hardware
    for prop, value in (
        ("RuntimeHasDedicatedProcessors", "false"),
        ("RuntimeSharingMode", "uncapped"),
    ):
        element = node(hw.doc, f"{PPC}/{prop}")
        if element is None:
            element = ET.SubElement(node(hw.doc, PPC), f"{{{UOM_NS}}}{prop}")
        element.text = value
    result = await assign(hw, 1, sharing_mode="capped")
    assert result["pool_assignment"]["running"] == "unavailable"
    assert result["runtime_verification"] == "mismatched"


@pytest.mark.asyncio
async def test_foreign_namespace_current_pool_id_cannot_prove_assignment(hardware):
    hw = hardware
    submit = hw.hmc.update_logical_partition.side_effect

    async def malformed(*args):
        await submit(*args)
        node(
            hw.doc, f"{CUR}/CurrentSharedProcessorPoolID"
        ).tag = "{urn:extension}CurrentSharedProcessorPoolID"

    hw.hmc.update_logical_partition.side_effect = malformed
    result = await assign(hw, 1)
    assert result["pool_assignment"]["current"] == "unavailable"
    assert result["pool_assignment"]["membership"] == "matched"
    assert not result["workflow_completed"]


@pytest.mark.asyncio
async def test_unreadable_profile_preserves_verified_current_move(
    hardware, monkeypatch
):
    monkeypatch.setattr(
        processor_pool,
        "read_selected_native_profile",
        AsyncMock(side_effect=TypeError("PartitionName is not a scalar")),
    )
    result = await assign(hardware, 1)
    assert result["workflow_completed"]
    assert result["pool_assignment"]["saved_profile"] == "unavailable"
    assert (
        result["pool_assignment"]["current"]
        == result["pool_assignment"]["membership"]
        == "matched"
    )
    assert result["change_location"]["lives_in"] == "unknown"


@pytest.mark.asyncio
async def test_missing_containment_uuid_preserves_verified_move(hardware, monkeypatch):
    monkeypatch.setattr(
        processor_pool, "read_selected_native_profile", read_selected_native_profile
    )
    hardware.hmc.list_system_summaries.return_value = [
        {"UUID": SYS, "SystemName": "system"}
    ]
    hardware.hmc.list_logical_partitions.return_value = parse_feed(
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry><content>'
        "<LogicalPartition/></content></entry></feed>"
    )
    result = await assign(hardware, 1)
    assert result["workflow_completed"]
    assert result["pool_assignment"]["saved_profile"] == "unavailable"
    assert (
        result["pool_assignment"]["current"]
        == result["pool_assignment"]["membership"]
        == "matched"
    )
    hardware.hmc.update_logical_partition.assert_awaited_once()
    hardware.hmc.list_logical_partitions.assert_awaited_once_with(SYS)


@pytest.mark.asyncio
async def test_requested_entitlement_exceeds_pool_capacity_before_rename(hardware):
    hardware.slots[1]["Resource"]["MaximumProcessingUnits"] = "2"
    with pytest.raises(processor_pool.InsufficientPoolCapacityError):
        await dlpar.modify_lpar(
            hardware.hmc,
            hardware.uuid,
            LparResources(shared_processor_pool=1, desired_procs=1.5),
            LparPcieAssignments(),
            system_name_or_uuid=SYS,
            new_name="later",
        )
    hardware.hmc.update_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("member", VALID_UUIDS)
async def test_pool_readback_accepts_shared_uuid_corpus(hardware, member, monkeypatch):
    from hmcpctl.operations.systems.processor_pools import project_shared_processor_pool

    pool = project_shared_processor_pool(slot(1, MIXED, "pool", membership=[member]))
    selected = processor_pool.PoolAssignment(
        SYS, pool, processor_pool.pool_source(hardware.doc, hardware.uuid)
    )
    monkeypatch.setattr(
        processor_pool,
        "read_selected_pool",
        AsyncMock(return_value=(SYS.upper(), pool, (pool,))),
    )
    result = await processor_pool.assignment_readback(
        hardware.hmc, selected, member.swapcase(), None
    )
    assert result["membership"] == "matched"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "members,expected",
    [
        (None, "unavailable"),
        ((), "mismatched"),
        ((NIL,), "mismatched"),
        *(
            ((MIXED, value), "unavailable")
            for value in INVALID_UUIDS + NON_STRING_UUIDS
        ),
    ],
)
async def test_pool_membership_requires_complete_valid_evidence(
    hardware, members, expected, monkeypatch
):
    from dataclasses import replace

    from hmcpctl.operations.systems.processor_pools import project_shared_processor_pool

    target = project_shared_processor_pool(hardware.slots[1])
    selected = processor_pool.PoolAssignment(
        SYS, target, processor_pool.pool_source(hardware.doc, hardware.uuid)
    )
    actual = replace(target, assigned_partition_uuids=members)
    monkeypatch.setattr(
        processor_pool,
        "read_selected_pool",
        AsyncMock(return_value=(SYS, actual, (actual,))),
    )
    result = await processor_pool.assignment_readback(
        hardware.hmc, selected, MIXED, None
    )
    assert result["membership"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", INVALID_UUIDS)
async def test_malformed_sharing_identity_precedes_submission(hardware, bad):
    node(hardware.doc, "Metadata/Atom/AtomID").text = bad
    with pytest.raises(ValueError):
        await assign(hardware, 1)
    hardware.hmc.update_logical_partition.assert_not_awaited()
