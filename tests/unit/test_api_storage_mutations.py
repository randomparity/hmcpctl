"""Scoped storage writes and explicit proof of removal."""

import httpx
import pytest
from conftest import assert_no_mutating_requests
from lifecycle_fixtures import (
    FRAME,
    GROUP,
    GROUPS,
    JOB,
    JOB_URL,
    LINK_ONLY_JOB,
    LPAR,
    MAPPING,
    MAPS,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    STAMP,
    SYSTEM,
    VG,
    VIOS,
    client,
    feed,
    fleet,
    frame_summaries,
    group,
    vios,
)
from resource_uuid_cases import INVALID_UUIDS, MIXED, NON_STRING_UUIDS

from hmcpctl import _api_storage_mutations as storage
from hmcpctl.errors import HMCError, HMCOperationError

pytestmark = pytest.mark.asyncio
WORK = ("work", "disk-one")
SIBLING = ("preserved", "disk-two")
DISKS = group(WORK, SIBLING)
REST = group(SIBLING)
SECOND = (
    MAPPING.replace("work", "preserved")
    .replace("disk-one", "disk-two")
    .replace("vtscsi0", "vtscsi1")
)
ETAG = {"ETag": "before"}


async def test_disk_snapshot_keeps_existing_proof():
    row = {"UUID": MIXED.upper(), "Resource": {"GroupName": "vg", "VirtualDisks": ""}}
    assert (
        storage._disk_snapshot([row], MIXED)
        == {
            "selected": {},
            "inventory": "743915262083dc22ef3b6c13389da6a7686ee11089d9b587eae49fe80eb59bfc",  # pragma: allowlist secret -- offline disk proof
        }
    )
    with pytest.raises(ValueError, match="repeated group"):
        storage._disk_snapshot([row, {**row, "UUID": MIXED}], MIXED.lower())


@pytest.mark.parametrize("invalid", INVALID_UUIDS + NON_STRING_UUIDS)
async def test_disk_snapshot_rejects_malformed_peers(invalid):
    resource = {"GroupName": "vg", "VirtualDisks": ""}
    rows = [
        {"UUID": identifier, "Resource": resource} for identifier in (GROUP, invalid)
    ]
    with pytest.raises(ValueError):
        storage._disk_snapshot(rows, GROUP)


def setup_storage(router, monkeypatch, description=STAMP):
    reader = fleet(router, monkeypatch, description)
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    router.get(GROUPS).respond(200, text=feed(DISKS))
    router.get(VG).respond(200, text=DISKS, headers=ETAG)
    router.get(MAPS).respond(200, text=vios(SECOND), headers=ETAG)
    return reader


async def mutate(hmc, operation):
    scope = {"system_name_or_uuid": SYSTEM}
    if operation == "map":
        return await storage.map_storage(
            hmc,
            VIOS,
            LPAR,
            kind="VirtualDisk",
            storage_name="work",
            target="desired",
            **scope,
        )
    if operation == "detach":
        return await storage.detach_storage_mapping(
            hmc, VIOS, "vhost0/vtscsi0", **scope
        )
    if operation == "create":
        return await storage.create_virtual_disk(hmc, VIOS, GROUP, "new", 2048, **scope)
    return await storage.delete_virtual_disk(hmc, VIOS, GROUP, "work", **scope)


def prepare(router, operation, after=None, headers=None):
    if operation in ("map", "detach"):
        path = MAPS
        source = vios(SECOND + (MAPPING if operation == "detach" else ""))
        removed = vios(SECOND)
    else:
        path = VG
        source = DISKS
        removed = REST
    post = router.post(path)

    def read(request):
        body = source
        if post.called:
            body = removed if after is None else after
        return httpx.Response(200, text=body, headers={**ETAG, **(headers or {})})

    router.get(path).mock(side_effect=read)
    return post


@pytest.mark.parametrize("operation", ["map", "detach"])
@pytest.mark.parametrize("conflict", [False, True])
async def test_storage_frame_identity(mock_hmc, monkeypatch, operation, conflict):
    reader = setup_storage(mock_hmc, monkeypatch)
    summaries = frame_summaries(mock_hmc, conflict)
    post = prepare(mock_hmc, operation).respond(202, text=JOB)
    async with client() as hmc:
        if operation == "map":
            call = storage.map_storage(
                hmc,
                VIOS,
                LPAR,
                kind="VirtualDisk",
                storage_name="work",
                target="desired",
                system_name_or_uuid=" frame ",
            )
        else:
            call = storage.detach_storage_mapping(
                hmc, VIOS, "vhost0/vtscsi0", system_name_or_uuid=" frame "
            )
        if conflict:
            with pytest.raises(HMCError):
                await call
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            result = await call
            assert result.lpar_uuid == LPAR
            reader.assert_awaited_once()
            assert reader.await_args.args[1:] == ("frame", "lpar")
            assert post.call_count == 1
    assert summaries.call_count == 2


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
@pytest.mark.parametrize("status", [200, 201, 202])
@pytest.mark.parametrize("body", ["", JOB])
async def test_one_guarded_write_preserves_job_and_siblings(
    mock_hmc, monkeypatch, operation, status, body
):
    auth = setup_storage(mock_hmc, monkeypatch)
    post = prepare(mock_hmc, operation).respond(status, text=body)
    async with client() as hmc:
        if not body and status == 202 and operation in ("map", "create"):
            with pytest.raises(HMCOperationError):
                await mutate(hmc, operation)
        else:
            result = await mutate(hmc, operation)
            if body:
                assert result.job.job_id == "J1" and result.job.job_href == JOB_URL
            else:
                assert result.job is None
            if operation in ("map", "detach"):
                assert result.lpar_uuid == LPAR
                assert result.change_location.current_profile_sync == "Disabled"
    assert post.call_count == 1
    assert auth.await_count == (operation in ("map", "detach"))
    request = post.calls.last.request
    assert request.headers["If-Match"] == "before"
    assert b"preserved" in request.content
    assert (b">work<" in request.content) == (operation in ("create", "map"))
    if operation == "create":
        assert b">new<" in request.content
    if operation == "map":
        assert b">desired<" in request.content


@pytest.mark.parametrize("operation", ["delete", "detach"])
@pytest.mark.parametrize(
    "after",
    [
        "",
        DISKS,
        vios(MAPPING),
        vios().replace(VIOS, OTHER),
        group(("renamed", "disk-one")),
    ],
)
async def test_removal_requires_exact_absence(mock_hmc, monkeypatch, operation, after):
    setup_storage(mock_hmc, monkeypatch)
    post = prepare(mock_hmc, operation, after).respond(200)
    async with client() as hmc:
        with pytest.raises(HMCOperationError):
            await mutate(hmc, operation)
    assert post.call_count == 1


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
@pytest.mark.parametrize(
    "headers", [{"Link": '</more>; rel="next"'}, {"Content-Range": "rows 1/2"}]
)
async def test_partial_edit_get_refuses_before_post(
    mock_hmc, monkeypatch, operation, headers
):
    setup_storage(mock_hmc, monkeypatch)
    prepare(mock_hmc, operation, headers=headers)
    async with client() as hmc:
        with pytest.raises(HMCError):
            await mutate(hmc, operation)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("operation", ["map", "detach"])
async def test_client_permission_precedes_edit(mock_hmc, monkeypatch, operation):
    setup_storage(mock_hmc, monkeypatch, STAMP.replace("agent", "tenant"))
    prepare(mock_hmc, operation)
    async with client() as hmc:
        with pytest.raises(PermissionError):
            await mutate(hmc, operation)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
async def test_stale_document_no_replay(mock_hmc, monkeypatch, operation):
    setup_storage(mock_hmc, monkeypatch)
    post = prepare(mock_hmc, operation).respond(412)
    async with client() as hmc:
        with pytest.raises(HMCError) as error:
            await mutate(hmc, operation)
    assert error.value.status_code == 412 and post.call_count == 1


@pytest.mark.parametrize(
    "broken",
    [
        vios(MAPPING),
        vios(SECOND.replace("disk-two", "disk-one")),
        vios(
            SECOND.replace(
                "<VirtualDisk>", f'<VirtualDisk href="{VG}/VirtualDisk/work">'
            )
        ),
        vios(SECOND.replace("VirtualDisk", "OtherDevice")),
        vios(SECOND.replace("disk-two", "")),
        vios(SECOND.replace("Storage", "Broken")),
        vios().replace("VirtualSCSIMappings", "Missing"),
        vios().replace(SYSTEM, OTHER),
        vios(SECOND + SECOND),
        vios(SECOND.replace("vtscsi1", "")),
        vios(SECOND.replace("preserved", "work", 1)),
    ],
)
async def test_rejects_reference_or_incomplete_classification(
    mock_hmc, monkeypatch, broken
):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(MAPS).respond(200, text=broken, headers=ETAG)
    async with client() as hmc:
        with pytest.raises((ValueError, HMCError)):
            await mutate(hmc, "delete")
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "xml",
    [
        vios(),
        vios(MAPPING + MAPPING),
        vios(MAPPING.replace("LogicalPartition/", "VirtualIOServer/")),
        vios(MAPPING.replace("related", "wrong")),
        vios(MAPPING.replace(">2<", ">3<")),
    ],
)
async def test_detach_refuses_unknown_or_conflicting_client(mock_hmc, monkeypatch, xml):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(MAPS).respond(200, text=xml, headers=ETAG)
    async with client() as hmc:
        with pytest.raises((ValueError, HMCError)):
            await mutate(hmc, "detach")
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "name,size",
    [
        ("", 1024),
        ("x" * 50, 1024),
        ("test", 0),
        ("test", 1025),
        ("test", 1024.0),
        ("work", 1024),
    ],
)
async def test_create_requires_fresh_name_and_whole_gib(
    mock_hmc, monkeypatch, name, size
):
    setup_storage(mock_hmc, monkeypatch)
    async with client() as hmc:
        with pytest.raises((ValueError, HMCError)):
            await storage.create_virtual_disk(
                hmc, VIOS, GROUP, name, size, system_name_or_uuid=SYSTEM
            )
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body",
    [
        feed(JOB, JOB),
        JOB.replace("jobs/J1", "jobs/J2"),
        JOB.replace("JobID", "Unknown").replace(JOB_URL, "/not/a/job"),
    ],
)
async def test_no_synthetic_job_from_competing_identity(mock_hmc, monkeypatch, body):
    setup_storage(mock_hmc, monkeypatch)
    post = prepare(mock_hmc, "create").respond(202, text=body)
    async with client() as hmc:
        with pytest.raises(HMCOperationError):
            await mutate(hmc, "create")
    assert post.call_count == 1


async def test_physical_backing_selection(mock_hmc, monkeypatch):
    setup_storage(mock_hmc, monkeypatch)
    devices = """<PhysicalVolumes><PhysicalVolume><VolumeName>hdisk2</VolumeName>
    <UniqueDeviceID>physical</UniqueDeviceID></PhysicalVolume></PhysicalVolumes>"""
    mock_hmc.get(MAPS.partition("?")[0]).respond(
        200, text=vios().replace("</VirtualIOServer>", devices + "</VirtualIOServer>")
    )
    post = mock_hmc.post(MAPS).respond(200, text=vios())
    async with client() as hmc:
        for name in ("missing", "hdisk2"):
            if name == "missing":
                with pytest.raises(ValueError):
                    await storage.map_storage(
                        hmc,
                        VIOS,
                        LPAR,
                        kind="PhysicalVolume",
                        storage_name=name,
                        system_name_or_uuid=SYSTEM,
                    )
            else:
                result = await storage.map_storage(
                    hmc,
                    VIOS,
                    LPAR,
                    kind="PhysicalVolume",
                    storage_name=name,
                    system_name_or_uuid=SYSTEM,
                )
    assert post.call_count == 1 and b"hdisk2" in post.calls.last.request.content
    assert result.resource["PartitionUUID"] == VIOS


async def test_detach_compares_checked_link_identities(mock_hmc, monkeypatch):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(PARTITIONS).respond(200, text=feed(PARTITION.replace(LPAR, MIXED)))
    mock_hmc.get(PART.replace(LPAR, MIXED)).respond(
        200, text=PARTITION.replace(LPAR, MIXED)
    )
    original = MAPPING.replace(LPAR, MIXED).replace(GROUP, MIXED.lower())
    updated = original.replace(MIXED, MIXED.upper()).replace(
        MIXED.lower(), MIXED.upper()
    )
    mock_hmc.get(MAPS).mock(
        side_effect=[
            httpx.Response(200, text=vios(row), headers=ETAG)
            for row in (original, updated, "")
        ]
    )
    post = mock_hmc.post(MAPS).respond(200, text=vios())
    async with client() as hmc:
        await mutate(hmc, "detach")
    assert post.call_count == 1


@pytest.mark.parametrize(
    "changed", [MAPPING.replace(LPAR, OTHER), MAPPING.replace("disk-one", "disk-two")]
)
async def test_rebind_during_authorization_refused(mock_hmc, monkeypatch, changed):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(MAPS).mock(
        side_effect=[
            httpx.Response(200, text=vios(row), headers=ETAG)
            for row in (MAPPING, changed)
        ]
    )
    async with client() as hmc:
        with pytest.raises(HMCError):
            await mutate(hmc, "detach")
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
async def test_missing_etag_refused(mock_hmc, monkeypatch, operation):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(VG).respond(200, text=DISKS)
    mock_hmc.get(MAPS).respond(
        200, text=vios(MAPPING if operation == "detach" else SECOND)
    )
    async with client() as hmc:
        with pytest.raises(HMCError, match="ETag"):
            await mutate(hmc, operation)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body",
    [
        REST,
        DISKS.replace(GROUP, OTHER),
        DISKS.replace(VIOS, OTHER),
        DISKS.replace(SYSTEM, OTHER),
        DISKS.replace("disk-two", "disk-one"),
    ],
)
async def test_conflicting_group_read_refused(mock_hmc, monkeypatch, body):
    setup_storage(mock_hmc, monkeypatch)
    mock_hmc.get(VG).respond(200, text=body, headers=ETAG)
    async with client() as hmc:
        with pytest.raises(HMCError):
            await mutate(hmc, "delete")
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body",
    [
        JOB.replace("<JobID>J1</JobID>", ""),
        JOB.replace(f'<link rel="SELF" href="{JOB_URL}"/>', ""),
    ],
)
async def test_recover_job_from_real_id_or_checked_self(mock_hmc, monkeypatch, body):
    setup_storage(mock_hmc, monkeypatch)
    prepare(mock_hmc, "map").respond(202, text=body)
    async with client() as hmc:
        result = await mutate(hmc, "map")
    assert result.job.job_id == "J1"
    assert result.job.job_href == (JOB_URL if JOB_URL in body else None)


@pytest.mark.parametrize("status", ["COMPLETED_OK", "COMPLETED_WITH_ERROR"])
async def test_attributed_status_classifies_storage_outcome(
    mock_hmc, monkeypatch, status
):
    setup_storage(mock_hmc, monkeypatch)
    body = JOB.replace("<Status>RUNNING", f'<Status ksv="V1_0">{status}').replace(
        "<JobID>", '<JobID ksv="V1_0">'
    )
    prepare(mock_hmc, "create").respond(202, text=body)
    async with client() as hmc:
        result = await mutate(hmc, "create")
    assert result.job.job_id == "J1" and result.job.status == status
    assert not result.job.timed_out
    assert bool(result.job.error) == (status == "COMPLETED_WITH_ERROR")
    assert result.job.job["Resource"]["Status"]["text"] == status


@pytest.mark.parametrize("valid", [True, False])
async def test_link_only_storage_job(mock_hmc, monkeypatch, valid):
    setup_storage(mock_hmc, monkeypatch)
    body = (
        LINK_ONLY_JOB
        if valid
        else LINK_ONLY_JOB.replace(
            "/></content>", ">unreadable</JobResponse></content>"
        )
    )
    put = prepare(mock_hmc, "create").respond(202, text=body)
    async with client() as hmc:
        if valid:
            result = await mutate(hmc, "create")
            assert result.job.job_id == "J1" and result.job.job_href == JOB_URL
            assert result.resource is None
        else:
            with pytest.raises(HMCOperationError):
                await mutate(hmc, "create")
    assert put.call_count == 1


@pytest.mark.parametrize("operation", ["map", "detach"])
async def test_mapping_reports_sync_on_checked_target(mock_hmc, monkeypatch, operation):
    setup_storage(mock_hmc, monkeypatch)
    detail = mock_hmc.get(PART).mock(
        side_effect=[
            httpx.Response(200, text=PARTITION),
            httpx.Response(
                200, text=PARTITION.replace(LPAR, OTHER).replace("Disabled", "On")
            ),
        ]
    )
    prepare(mock_hmc, operation).respond(201)
    async with client() as hmc:
        result = await mutate(hmc, operation)
    assert result.change_location.current_profile_sync == "Disabled"
    assert detail.call_count == 1


@pytest.mark.parametrize("sibling_name", ["new", "other"])
async def test_create_requires_a_vios_wide_fresh_name(
    mock_hmc, monkeypatch, sibling_name
):
    setup_storage(mock_hmc, monkeypatch)
    sibling = (
        group((sibling_name, "disk-three"))
        .replace(GROUP, OTHER)
        .replace(">group<", ">other-group<")
    )
    mock_hmc.get(GROUPS).respond(200, text=feed(DISKS, sibling))
    post = prepare(mock_hmc, "create").respond(200)
    async with client() as hmc:
        if sibling_name == "new":
            with pytest.raises(HMCError, match="already exists"):
                await mutate(hmc, "create")
            assert_no_mutating_requests(mock_hmc)
        else:
            await mutate(hmc, "create")
            assert post.call_count == 1


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
@pytest.mark.parametrize(
    "status",
    [
        "<Status>COMPLETED_OK</Status><Status>RUNNING</Status>",
        "<Status><Nested/></Status>",
        "<Status/>",
    ],
)
async def test_unreadable_storage_status_still_requires_job_wait(
    mock_hmc, monkeypatch, operation, status
):
    setup_storage(mock_hmc, monkeypatch)
    body = JOB.replace("<Status>RUNNING</Status>", status)
    post = prepare(mock_hmc, operation, after="<malformed/>").respond(202, text=body)
    async with client() as hmc:
        result = await mutate(hmc, operation)
    assert post.call_count == 1
    assert result.job.job_id == "J1" and result.job.job_href == JOB_URL
    assert result.job.status is None and result.job.timed_out


async def test_malformed_status_cannot_hide_a_second_job_identity(
    mock_hmc, monkeypatch
):
    setup_storage(mock_hmc, monkeypatch)
    body = JOB.replace("<Status>RUNNING</Status>", "<Status><JobID>J2</JobID></Status>")
    post = prepare(mock_hmc, "create").respond(202, text=body)
    async with client() as hmc:
        with pytest.raises(HMCOperationError):
            await mutate(hmc, "create")
    assert post.call_count == 1


@pytest.mark.parametrize("operation", ["map", "detach", "create", "delete"])
async def test_storage_job_preserves_unfamiliar_status(
    mock_hmc, monkeypatch, operation
):
    setup_storage(mock_hmc, monkeypatch)
    body = JOB.replace("RUNNING", "UNRECOGNIZED")
    post = prepare(mock_hmc, operation, after="<malformed/>").respond(202, text=body)
    async with client() as hmc:
        result = await mutate(hmc, operation)
    job = result.job
    assert job.job_id == "J1" and job.job_href == JOB_URL
    assert job.status == "UNRECOGNIZED" and job.found and job.timed_out
    assert job.error is None and post.call_count == 1
