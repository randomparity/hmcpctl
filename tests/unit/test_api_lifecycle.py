"""One-shot creation and scoped, caller-authorized partition changes."""

from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import assert_no_mutating_requests
from lifecycle_fixtures import (
    LPAR,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    PROFILE,
    STAMP,
    SYSTEM,
    client,
    feed,
    fleet,
)

from hmcpctl import _api_lifecycle as lifecycle
from hmcpctl.documents.lpar import LparResources
from hmcpctl.errors import HMCError, HMCTLSFingerprintError
from hmcpctl.operations.lpar import ownership
from hmcpctl.operations.lpar.assignments import LparPcieAssignments
from hmcpctl.operations.lpar.configuration import checked_partition_resource
from hmcpctl.operations.lpar.creation import core
from hmcpctl.operations.lpar.creation.core import LparCreation

pytestmark = pytest.mark.asyncio


async def create(hmc, policy="best-effort", name="lpar"):
    creation = LparCreation(
        name,
        "AIX/Linux",
        LparResources(desired_memory=4096),
        caller_token="tenant",
        stamp_policy=policy,
    )
    return await lifecycle.create_lpar(hmc, SYSTEM, creation, LparPcieAssignments())


def allocation(router, monkeypatch):
    fleet(router, monkeypatch)
    router.get(PARTITIONS).mock(
        side_effect=[httpx.Response(200, text=feed())]
        + [httpx.Response(200, text=feed(PARTITION)) for _ in range(5)]
    )
    stamp = AsyncMock(return_value=STAMP)
    monkeypatch.setattr(ownership, "stamp_lpar_ownership", stamp)
    return stamp


@pytest.mark.parametrize("effect", ["ok", "failed", "tls"])
async def test_create_keeps_original_identity_and_cutoff(mock_hmc, monkeypatch, effect):
    stamp = allocation(mock_hmc, monkeypatch)
    if effect == "failed":
        stamp.return_value = None
    if effect == "tls":
        stamp.side_effect = HMCTLSFingerprintError("identity changed")
    put = mock_hmc.put(PARTITIONS).respond(201, text=PARTITION)
    async with client() as hmc:
        result = await create(hmc)
        if effect == "tls":
            assert (
                result.default_profile is None
                and result.profile_source == "unavailable"
            )
            assert not mock_hmc.get(PART).called
        else:
            assert result.default_profile.uuid == PROFILE
            assert result.profile_source == "ok"
    assert put.call_count == 1 and result.resource_created
    assert result.lpar_uuid == LPAR and result.steps[0].step == "create"
    assert result.workflow_completed == (effect == "ok")
    assert stamp.await_args.kwargs == {"agent_id": "agent", "caller_token": "tenant"}


@pytest.mark.parametrize(
    "body",
    [
        "",
        feed(PARTITION, PARTITION),
        PARTITION.replace(LPAR, OTHER, 1),
        PARTITION.replace(">lpar<", ">other<"),
        PARTITION.replace(SYSTEM, OTHER),
        PARTITION.replace("LogicalPartition", "VirtualIOServer"),
    ],
)
async def test_unproven_creation_has_no_dependent_write(mock_hmc, monkeypatch, body):
    stamp = allocation(mock_hmc, monkeypatch)
    put = mock_hmc.put(PARTITIONS).respond(201, text=body)
    async with client() as hmc:
        result = await create(hmc)
    assert put.call_count == 1 and result.resource_created
    assert result.lpar_uuid is None and result.warnings
    assert not result.workflow_completed
    stamp.assert_not_awaited()


async def test_damaged_partition_links_keep_the_created_identity(mock_hmc, monkeypatch):
    allocation(mock_hmc, monkeypatch)
    body = PARTITION.replace("/uom/ManagedSystem", "/uom/Managed&#9;System").replace(
        "<content",
        f'<link rel="SELF" href="/rest/api/uom/Logical&#9;Partition/{LPAR}"/><content',
        1,
    )
    assert body.count("&#9;") == 2
    put = mock_hmc.put(PARTITIONS).respond(201, text=body)
    async with client() as hmc:
        result = await create(hmc)
    assert put.call_count == 1 and result.lpar_uuid == LPAR


@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
async def test_partition_witness_refuses_a_damaged_link_for_vios_only(kind):
    parent = {"href": f"/rest/api/uom/Managed\tSystem/{SYSTEM}", "rel": "related"}
    entry = {
        "UUID": LPAR,
        "ResourceType": kind,
        "Resource": {
            "Metadata": {"Atom": {"AtomID": LPAR}},
            "AssociatedManagedSystem": parent,
        },
    }
    if kind == "VirtualIOServer":
        with pytest.raises(ValueError, match="Inconsistent partition identity"):
            checked_partition_resource(entry, kind, LPAR, SYSTEM)
    else:
        assert checked_partition_resource(entry, kind, LPAR, SYSTEM)


@pytest.mark.parametrize("status", [406, 500, 201])
async def test_create_fallback_and_required_stamp(mock_hmc, monkeypatch, status):
    stamp = allocation(mock_hmc, monkeypatch)
    stamp.return_value = None
    native = AsyncMock()
    monkeypatch.setattr(
        core, "resolve_system_cli_name", AsyncMock(return_value="frame")
    )
    monkeypatch.setattr(core, "create_lpar_via_cli", native)
    put = mock_hmc.put(PARTITIONS).respond(status, text=PARTITION)
    async with client() as hmc:
        if status == 406:
            result = await create(hmc)
            assert result.resource_created and not result.workflow_completed
            assert result.lpar_uuid is None and result.warnings
        else:
            with pytest.raises(HMCError):
                await create(hmc, "required")
    assert put.call_count == 1 and native.await_count == (status == 406)


@pytest.mark.parametrize(
    "current,override,text,expected",
    [
        (STAMP, False, "new", STAMP + " new"),
        ("", False, "new", "new"),
        (STAMP, True, "new", "new"),
        (STAMP, False, STAMP.replace("agent", "next"), STAMP.replace("agent", "next")),
    ],
)
@pytest.mark.parametrize("stdout", ["", "success"])
async def test_description_exact_write(
    mock_hmc, monkeypatch, current, override, text, expected, stdout
):
    reader = fleet(mock_hmc, monkeypatch, current)
    write = AsyncMock(return_value=stdout)
    monkeypatch.setattr(ownership, "set_lpar_description", write)
    async with client() as hmc:
        result = await lifecycle.set_lpar_ownership_description(
            hmc, "lpar", text, system_name_or_uuid="frame", ownership_override=override
        )
        write.assert_awaited_once_with(hmc.config, "frame", "lpar", expected)
    assert result.value == expected
    assert reader.await_count == int(not override)


@pytest.mark.parametrize(
    "current", [STAMP.replace("agent", "tenant"), "[hmcpctl owner:agent"]
)
async def test_caller_token_does_not_authorize(mock_hmc, monkeypatch, current):
    fleet(mock_hmc, monkeypatch, current)
    async with client() as hmc:
        with pytest.raises(PermissionError):
            await lifecycle.delete_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("override", [1, "false", None])
async def test_override_is_boolean(mock_hmc, override):
    async with client() as hmc:
        with pytest.raises(ValueError, match="ownership_override"):
            await lifecycle.delete_lpar(
                hmc, LPAR, system_name_or_uuid=SYSTEM, ownership_override=override
            )
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("kind", ["delete", "processor"])
@pytest.mark.parametrize(
    "bad",
    [
        PARTITION.replace(LPAR, OTHER),
        PARTITION.replace(SYSTEM, OTHER),
        PARTITION.replace("LogicalPartition", "VirtualIOServer"),
    ],
)
async def test_wrong_ownership_target_stops_before_ssh(
    mock_hmc, monkeypatch, kind, bad
):
    reader = fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART).respond(200, text=bad)
    async with client() as hmc:
        with pytest.raises(HMCError):
            if kind == "delete":
                await lifecycle.delete_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
            else:
                await lifecycle.set_lpar_processors(
                    hmc,
                    LPAR,
                    LparResources(desired_procs=1),
                    system_name_or_uuid=SYSTEM,
                )
    reader.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("state", ["running", "not activated"])
async def test_delete_acknowledges_only_inactive_uuid(mock_hmc, monkeypatch, state):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART + "/quick/PartitionState").respond(200, text=state)
    delete = mock_hmc.delete(PART).respond(204)
    async with client() as hmc:
        if state == "running":
            with pytest.raises(HMCError, match="not activated"):
                await lifecycle.delete_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
        else:
            assert (
                await lifecycle.delete_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
            ).lpar_uuid == LPAR
    assert delete.call_count == (state == "not activated")


@pytest.mark.parametrize("memory", [True, False])
@pytest.mark.parametrize("status", [200, 412])
async def test_dlpar_preserves_concurrency_and_location(
    mock_hmc, monkeypatch, memory, status
):
    fleet(mock_hmc, monkeypatch)
    post = mock_hmc.post(PART).respond(status, text=PARTITION)
    edit = lifecycle.set_lpar_memory if memory else lifecycle.set_lpar_processors
    values = (
        LparResources(desired_memory=8192) if memory else LparResources(desired_procs=1)
    )
    async with client() as hmc:
        with pytest.raises(ValueError, match="Nothing to change"):
            await edit(hmc, LPAR, LparResources(), system_name_or_uuid=SYSTEM)
        if status == 412:
            with pytest.raises(HMCError):
                await edit(hmc, LPAR, values, system_name_or_uuid=SYSTEM)
        else:
            result = await edit(hmc, LPAR, values, system_name_or_uuid=SYSTEM)
            assert result.change_location.current_profile_sync == "Disabled"
            assert result.sharing is None and result.warnings
    assert post.call_count == 1 and post.calls.last.request.headers["If-Match"] == "one"


@pytest.mark.parametrize(
    "status,observed,outcome,submission",
    [
        (200, "matched", "applied", "acknowledged"),
        (200, "stale", "partial", "acknowledged"),
        (412, "same", "rejected", "rejected"),
        (500, "matched", "applied", "unknown"),
        (200, "lost", "unverified", "acknowledged"),
        (200, "wrong-parent", "unverified", "acknowledged"),
    ],
)
async def test_sharing_independent_observations(
    mock_hmc, monkeypatch, status, observed, outcome, submission
):
    fleet(mock_hmc, monkeypatch)
    before = PARTITION.replace(
        "<SharedProcessorConfiguration>",
        """
    <SharingMode>uncapped</SharingMode>
    <CurrentHasDedicatedProcessors>false</CurrentHasDedicatedProcessors>
    <CurrentSharingMode>uncapped</CurrentSharingMode>
    <CurrentSharedProcessorConfiguration>
    <CurrentUncappedWeight>64</CurrentUncappedWeight>
    </CurrentSharedProcessorConfiguration>
    <SharedProcessorConfiguration><UncappedWeight>64</UncappedWeight>""",
    )
    after = before.replace(">64<", ">0<") if observed == "matched" else before
    if observed == "wrong-parent":
        after = before.replace(SYSTEM, OTHER)
    if observed == "stale":
        after = before.replace("<UncappedWeight>64", "<UncappedWeight>0")
    post = mock_hmc.post(PART).respond(status, text=before)

    def read(request):
        if post.called and observed == "lost":
            return httpx.Response(500)
        return httpx.Response(
            200, text=after if post.called else before, headers={"ETag": "one"}
        )

    mock_hmc.get(PART).mock(side_effect=read)
    async with client() as hmc:
        result = await lifecycle.set_lpar_processors(
            hmc, LPAR, LparResources(uncapped_weight=0), system_name_or_uuid=SYSTEM
        )
    sharing = result.sharing
    assert post.call_count == 1 and sharing.submission_status == submission
    assert sharing.outcome == outcome and sharing.workflow_completed == (
        outcome == "applied"
    )
    assert sharing.runtime_verification == "unavailable"
    assert (
        (sharing.after is None)
        == bool(sharing.read_error)
        == (observed in {"lost", "wrong-parent"})
    )
    assert sharing.warnings == result.warnings and sharing.pool_assignment is None


async def test_pool_evidence_cannot_infer_runtime_or_profile():
    pool = {
        "target_pool_id": 2,
        "configured": "matched",
        "current": "matched",
        "membership": "mismatched",
        "saved_profile": "unavailable",
        "running": "unavailable",
    }
    change = lifecycle._change(
        {
            "Resource": {},
            "change_location": {
                "current_profile_sync": "On",
                "lives_in": "current-configuration-and-profile",
            },
            "completion_scope": "current-configuration",
            "outcome": "partial",
            "workflow_completed": False,
            "submission_status": "not-needed",
            "configuration_verification": "mismatched",
            "runtime_verification": "unavailable",
            "before": {},
            "after": {},
            "expected": {},
            "submission_error": None,
            "read_error": None,
            "pool_assignment": pool,
        }
    )
    assert change.sharing.pool_assignment == lifecycle.ProcessorPoolObservation(
        2, "matched", "matched", "mismatched", "unavailable", "unavailable"
    )


@pytest.mark.parametrize("memory", [True, False])
@pytest.mark.parametrize(
    "xml",
    [
        PARTITION.replace(LPAR, OTHER),
        PARTITION.replace("lpar", "other"),
        PARTITION.replace(SYSTEM, OTHER),
        PARTITION.replace("<PartitionID>2", "<PartitionID>3"),
        PARTITION.replace("</content>", "<LogicalPartition/></content>"),
    ],
)
async def test_advanced_edit_checks_the_authorized_target(
    mock_hmc, monkeypatch, memory, xml
):
    fleet(mock_hmc, monkeypatch)

    def read(request):
        current = xml if request.url.params.get("group") == "Advanced" else PARTITION
        return httpx.Response(200, text=current, headers={"ETag": "one"})

    documents = mock_hmc.get(PART).mock(side_effect=read)
    mock_hmc.post(PART).respond(200, text=PARTITION)
    async with client() as hmc:
        with pytest.raises(HMCError):
            if memory:
                await lifecycle.set_lpar_memory(
                    hmc,
                    LPAR,
                    LparResources(desired_memory=8192),
                    system_name_or_uuid=SYSTEM,
                )
            else:
                await lifecycle.set_lpar_processors(
                    hmc,
                    LPAR,
                    LparResources(desired_procs=1),
                    system_name_or_uuid=SYSTEM,
                )
    assert_no_mutating_requests(mock_hmc)
    assert documents.calls.last.request.url.params["group"] == "Advanced"


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("declared", [LPAR, OTHER, None])
async def test_create_retains_original_resource_identity(
    mock_hmc, monkeypatch, wrapped, declared
):
    stamp = allocation(mock_hmc, monkeypatch)
    body = PARTITION.replace(f"<id>urn:uuid:{LPAR}</id>", "")
    if not wrapped:
        body = body.partition("<content>")[2].partition("</content>")[0]
    if declared:
        body = body.replace(
            "<PartitionName>",
            f"<PartitionUUID>{declared}</PartitionUUID><PartitionName>",
        )
    put = mock_hmc.put(PARTITIONS).respond(201, text=body)
    async with client() as hmc:
        result = await create(hmc)
    assert put.call_count == 1
    if declared == OTHER:
        assert result.lpar_uuid is None and not result.workflow_completed
        stamp.assert_not_awaited()
    else:
        assert result.lpar_uuid == LPAR and result.workflow_completed
        stamp.assert_awaited_once()


@pytest.mark.parametrize(
    "body",
    [
        PARTITION.replace(LPAR, OTHER),
        PARTITION.replace(SYSTEM, OTHER),
        PARTITION.replace("lpar", "other"),
        feed(PARTITION, PARTITION),
    ],
)
async def test_unconfirmed_update_has_unknown_sync_context(mock_hmc, monkeypatch, body):
    fleet(mock_hmc, monkeypatch)
    post = mock_hmc.post(PART).respond(200, text=body.replace("Disabled", "On"))
    async with client() as hmc:
        result = await lifecycle.set_lpar_memory(
            hmc, LPAR, LparResources(desired_memory=8192), system_name_or_uuid=SYSTEM
        )
    assert post.call_count == 1
    assert (
        result.resource is None
        and result.change_location.lives_in == "unknown"
        and result.warnings
    )


async def test_created_name_with_metadata_is_stamped_as_text(mock_hmc, monkeypatch):
    stamp = allocation(mock_hmc, monkeypatch)
    body = PARTITION.replace("<PartitionName>", '<PartitionName ksv="V1_0">')
    put = mock_hmc.put(PARTITIONS).respond(201, text=body)
    async with client() as hmc:
        result = await create(hmc, "required")
        stamp.assert_awaited_once_with(
            hmc.config, "frame", "lpar", agent_id="agent", caller_token="tenant"
        )
    assert result.ownership_stamped and put.call_count == 1


@pytest.mark.parametrize(
    "headers", [{"Content-Range": "bytes 0-12/25"}, {"Link": '<next>; rel="next"'}]
)
async def test_delete_refuses_incomplete_state(mock_hmc, monkeypatch, headers):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART + "/quick/PartitionState").respond(
        200, text="not activated", headers=headers
    )
    mock_hmc.delete(PART).respond(204)
    async with client() as hmc:
        with pytest.raises(HMCError, match="Incomplete GET"):
            await lifecycle.delete_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
    assert_no_mutating_requests(mock_hmc)


ATTRIBUTED = PARTITION.replace("<PartitionName>", '<PartitionName ksv="V1_0">')


@pytest.mark.parametrize(
    "body,headers",
    [
        (feed(ATTRIBUTED), {}),
        (feed(ATTRIBUTED, PARTITION.replace(LPAR, OTHER)), {}),
        (
            feed(
                ATTRIBUTED.replace(f"<id>urn:uuid:{LPAR}</id>", "").replace(
                    f"<AtomID>{LPAR}</AtomID>", ""
                )
            ),
            {},
        ),
        (feed(PARTITION.replace("<PartitionName>lpar</PartitionName>", "")), {}),
        (feed(), {"Content-Range": "1/2"}),
        ("", {}),
    ],
)
async def test_create_needs_proven_fresh_name(mock_hmc, monkeypatch, body, headers):
    stamp = allocation(mock_hmc, monkeypatch)
    mock_hmc.get(PARTITIONS).respond(200 if body else 204, text=body, headers=headers)
    mock_hmc.put(PARTITIONS).respond(201, text=PARTITION)
    native = AsyncMock()
    monkeypatch.setattr(core, "create_lpar_via_cli", native)
    async with client() as hmc:
        with pytest.raises((ValueError, HMCError)):
            await create(hmc)
    native.assert_not_awaited()
    stamp.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


async def test_native_readback_uses_scalar_name_without_adopting_uuid(
    mock_hmc, monkeypatch
):
    stamp = allocation(mock_hmc, monkeypatch)
    mock_hmc.get(PARTITIONS).mock(
        side_effect=[
            httpx.Response(200, text=feed()),
            httpx.Response(200, text=feed(ATTRIBUTED)),
        ]
    )
    put = mock_hmc.put(PARTITIONS).respond(406)
    native = AsyncMock()
    monkeypatch.setattr(
        core, "resolve_system_cli_name", AsyncMock(return_value="frame")
    )
    monkeypatch.setattr(core, "create_lpar_via_cli", native)
    async with client() as hmc:
        result = await create(hmc)
        stamp.assert_awaited_once_with(
            hmc.config, "frame", "lpar", agent_id="agent", caller_token="tenant"
        )
    assert result.ownership_stamped and result.lpar_uuid is None
    assert put.call_count == native.await_count == 1


async def test_create_preserves_uuid_shaped_literal_name(mock_hmc, monkeypatch):
    stamp = allocation(mock_hmc, monkeypatch)
    body = PARTITION.replace(">lpar<", f">{OTHER}<")
    mock_hmc.get(PARTITIONS).mock(
        side_effect=[httpx.Response(200, text=feed())]
        + [httpx.Response(200, text=feed(body)) for _ in range(4)]
    )
    mock_hmc.get(PART).respond(200, text=body)
    put = mock_hmc.put(PARTITIONS).respond(201, text=body)
    async with client() as hmc:
        result = await create(hmc, name=OTHER)
        assert result.lpar_uuid == LPAR
        stamp.assert_awaited_once_with(
            hmc.config, "frame", OTHER, agent_id="agent", caller_token="tenant"
        )
    assert result.workflow_completed and put.call_count == 1


@pytest.mark.parametrize("status", [404, 204])
@pytest.mark.parametrize("memory", [True, False])
async def test_unscoped_uuid_requires_existence_before_fleet(
    mock_hmc, monkeypatch, status, memory
):
    reader = fleet(mock_hmc, monkeypatch)
    detail = mock_hmc.get(PART).respond(status)
    edit = lifecycle.set_lpar_memory if memory else lifecycle.set_lpar_processors
    resources = (
        LparResources(desired_memory=8192) if memory else LparResources(desired_procs=1)
    )
    async with client() as hmc:
        with pytest.raises(HMCError) as caught:
            await edit(hmc, LPAR, resources)
    if status == 404:
        assert caught.value.status_code == 404
    gets = [call for call in mock_hmc.calls if call.request.method == "GET"]
    assert len(gets) == detail.call_count == 1
    reader.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("changed", [True, False])
async def test_unscoped_uuid_still_checks_discovered_parent(
    mock_hmc, monkeypatch, changed
):
    reader = fleet(mock_hmc, monkeypatch)
    scoped = PARTITION.replace(SYSTEM, OTHER) if changed else PARTITION
    detail = mock_hmc.get(PART).mock(
        side_effect=[
            httpx.Response(200, text=body, headers={"ETag": "one"})
            for body in (PARTITION, scoped, PARTITION)
        ]
    )
    post = mock_hmc.post(PART).respond(200, text=PARTITION)
    async with client() as hmc:
        resources = LparResources(desired_memory=8192)
        if changed:
            with pytest.raises(HMCError):
                await lifecycle.set_lpar_memory(hmc, LPAR, resources)
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            await lifecycle.set_lpar_memory(hmc, LPAR, resources)
            assert post.call_count == reader.await_count == 1
    gets = [call for call in mock_hmc.calls if call.request.method == "GET"]
    assert gets[0].request.url.path == PART
    assert mock_hmc.get(PARTITIONS).called and detail.call_count >= 2
