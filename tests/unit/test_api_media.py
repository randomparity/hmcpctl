"""Installation media through the public Python entry points."""

import hashlib

import httpx
import pytest
from conftest import assert_no_mutating_requests, live_fixture
from lifecycle_fixtures import (
    FRAME,
    GROUP,
    GROUPS,
    JOB,
    JOB_URL,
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
from resource_uuid_cases import MIXED

from hmcpctl import api
from hmcpctl.xmlutil import WEB_NS

ISO_HOST = "images.test"
ISO_URL = f"https://{ISO_HOST}/test_image.iso"
TEST_CONTENT = b"Test ISO content for upload\n" * 100
TEST_SHA256 = hashlib.sha256(TEST_CONTENT).hexdigest()

FILE_UUID = "33333333-3333-3333-3333-333333330003"
FILE_PATH = "/rest/api/web/File"
CONTENTS_PATH = f"/rest/api/web/File/contents/{FILE_UUID}"
DELETE_PATH = f"/rest/api/web/File/{FILE_UUID}"
FILE_RESPONSE = (
    f'<entry xmlns="http://www.w3.org/2005/Atom"><content><File:File xmlns:File="{WEB_NS}" '
    f'xmlns="{WEB_NS}" schemaVersion="V1_0"><FileUUID>{FILE_UUID}</FileUUID></File:File>'
    "</content></entry>"
)


pytestmark = pytest.mark.asyncio
IMAGE = "seed.iso"
TAG = {"ETag": "bound"}
MOUNT = (
    MAPPING.replace(f'<VolumeGroup rel="related" href="{VG}"/>', "")
    .replace("VirtualDisk", "VirtualOpticalMedia")
    .replace("DiskName", "MediaName")
    .replace("work", IMAGE)
    .replace("LogicalVolumeVirtualTargetDevice", "VirtualOpticalTargetDevice")
    .replace("vtscsi0", "vtopt0")
    .replace("UniqueDeviceID", "MediaUDID")
)


def repository(*names):
    images = "".join(
        f"<VirtualOpticalMedia><MediaName>{name}</MediaName></VirtualOpticalMedia>"
        for name in names
    )
    body = (
        "<MediaRepositories><VirtualMediaRepository><RepositoryName>library</RepositoryName>"
        f"<OpticalMedia>{images}</OpticalMedia></VirtualMediaRepository></MediaRepositories>"
    )
    return group(("keep", "disk-2")).replace("</VolumeGroup>", body + "</VolumeGroup>")


def prepare(router, monkeypatch, *, image=IMAGE, stamp=STAMP, mapping=""):
    reader = fleet(router, monkeypatch, stamp)
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    router.get(GROUPS).respond(200, text=feed(repository(image)))
    router.get(VG).respond(200, text=repository(image), headers=TAG)
    router.get(MAPS).respond(200, text=vios(mapping), headers=TAG)
    return reader


async def write(hmc, operation):
    if operation == "delete":
        return await api.delete_optical_media(
            hmc, VIOS, GROUP, IMAGE, system_name_or_uuid=SYSTEM
        )
    if operation == "mount":
        return await api.mount_optical_media(
            hmc,
            VIOS,
            LPAR,
            system_name_or_uuid=SYSTEM,
            media_name=IMAGE,
            target_device="vtopt0",
        )
    return await api.unmount_optical_media(
        hmc, VIOS, LPAR, system_name_or_uuid=SYSTEM, media_name=IMAGE
    )


@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff", "mount", "unmount"])
@pytest.mark.parametrize("conflict", [False, True])
async def test_unscoped_name_must_still_identify_same_partition(
    mock_hmc, monkeypatch, operation, conflict
):
    reader = prepare(
        mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else ""
    )
    search = mock_hmc.get("/rest/api/uom/LogicalPartition/search/(PartitionName==lpar)")
    search.respond(200, text=feed(PARTITION))
    if conflict:
        renamed = PARTITION.replace(">lpar<", ">other<")
        replacement = PARTITION.replace(LPAR, OTHER).replace(
            "<PartitionID>2<", "<PartitionID>3<"
        )
        mock_hmc.get(PARTITIONS).respond(200, text=feed(renamed, replacement))
        mock_hmc.get(PART).respond(200, text=renamed)
    if operation in {"mount", "unmount"}:
        request = mock_hmc.post(MAPS).respond(202, text=JOB)
    else:
        request = mock_hmc.put(PART + "/do/" + operation).respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        if operation == "PowerOn":
            call = api.power_on_lpar(hmc, "lpar", force=True)
        elif operation == "PowerOff":
            call = api.power_off_lpar(hmc, "lpar")
        elif operation == "mount":
            call = api.mount_optical_media(hmc, VIOS, "lpar", media_name=IMAGE)
        else:
            call = api.unmount_optical_media(hmc, VIOS, "lpar", media_name=IMAGE)
        if conflict:
            with pytest.raises(api.HMCError):
                await call
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            result = await call
            assert result.lpar_uuid == LPAR
            assert result.job is not None
            assert result.job.job_id == "J1" and result.job.job_href == JOB_URL
            reader.assert_awaited_once()
            assert reader.await_args.args[1:] == ("frame", "lpar")
            assert request.call_count == 1
    assert search.call_count == 1


@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff", "mount", "unmount"])
@pytest.mark.parametrize("system", [None, " frame "])
@pytest.mark.parametrize("conflict", [False, True])
async def test_frame_identity_before_authorization(
    mock_hmc, monkeypatch, operation, system, conflict
):
    reader = prepare(
        mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else ""
    )
    summaries = frame_summaries(mock_hmc, conflict)
    if operation in {"mount", "unmount"}:
        request = mock_hmc.post(MAPS).respond(202, text=JOB)
    else:
        request = mock_hmc.put(PART + "/do/" + operation).respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        if operation == "PowerOn":
            call = api.power_on_lpar(hmc, LPAR, system_name_or_uuid=system, force=True)
        elif operation == "PowerOff":
            call = api.power_off_lpar(hmc, LPAR, system_name_or_uuid=system)
        else:
            submit = (
                api.mount_optical_media
                if operation == "mount"
                else api.unmount_optical_media
            )
            call = submit(hmc, VIOS, LPAR, system_name_or_uuid=system, media_name=IMAGE)
        if conflict:
            with pytest.raises(api.HMCError):
                await call
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            result = await call
            assert result.lpar_uuid == LPAR
            reader.assert_awaited_once()
            assert reader.await_args.args[1:] == ("frame", "lpar")
            assert request.call_count == 1
    assert summaries.call_count == 2


@pytest.mark.parametrize("operation", ["delete", "mount", "unmount"])
@pytest.mark.parametrize("status", [200, 201, 202])
@pytest.mark.parametrize("body", ["", JOB])
async def test_receipt(mock_hmc, monkeypatch, operation, status, body):
    auth = prepare(mock_hmc, monkeypatch)
    deleting = operation == "delete"
    path = VG if deleting else MAPS
    post = mock_hmc.post(path).respond(status, text=body)
    before = (
        repository(IMAGE)
        if deleting
        else vios(MAPPING + (MOUNT if operation == "unmount" else ""))
    )
    after = repository() if deleting else vios(MAPPING)
    mock_hmc.get(path).mock(
        side_effect=lambda request: httpx.Response(
            200, text=after if post.called else before, headers=TAG
        )
    )
    async with client() as hmc:
        if not body and status == 202 and operation == "mount":
            with pytest.raises(api.HMCOperationError):
                await write(hmc, operation)
        else:
            result = await write(hmc, operation)
            assert isinstance(result, api.StorageMutationResult)
            if body:
                assert result.job.job_id == "J1" and result.job.job_href == JOB_URL
            else:
                assert result.job is None
            assert result.lpar_uuid == (None if deleting else LPAR)
    assert auth.await_count == (not deleting)
    assert post.call_count == 1
    request = post.calls.last.request
    assert request.headers["If-Match"] == "bound"
    assert (b"seed.iso" in request.content) == (operation == "mount")
    assert (b"keep" if deleting else b"work") in request.content


@pytest.mark.parametrize("operation", ["delete", "unmount"])
@pytest.mark.parametrize("after", ["retained", "partial", "missing"])
async def test_unverified_removal(mock_hmc, monkeypatch, operation, after):
    prepare(mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else "")
    path = VG if operation == "delete" else MAPS
    post = mock_hmc.post(path).respond(202)
    source = repository(IMAGE) if path == VG else vios(MOUNT)
    absent = repository() if path == VG else vios()

    def read(request):
        if not post.called or after == "retained":
            return httpx.Response(200, text=source, headers=TAG)
        if after == "missing":
            return httpx.Response(204)
        return httpx.Response(200, text=absent, headers={"Content-Range": "rows 1/2"})

    mock_hmc.get(path).mock(side_effect=read)
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await write(hmc, operation)
    assert post.call_count == 1


@pytest.mark.parametrize(
    "operation,reason",
    [
        ("mount", "owner"),
        ("unmount", "owner"),
        ("mount", "absent"),
        ("mount", "occupied"),
        ("unmount", "absent"),
        ("unmount", "ambiguous"),
        ("delete", "referenced"),
        ("delete", "partial"),
        ("delete", "absent"),
    ],
)
async def test_refusal(mock_hmc, monkeypatch, operation, reason):
    rows = "" if reason in {"partial", "absent"} else MOUNT
    if reason == "ambiguous":
        rows += MOUNT.replace("vtopt0", "vtopt1")
    prepare(
        mock_hmc,
        monkeypatch,
        image="other" if reason == "absent" else IMAGE,
        stamp=STAMP.replace("agent", "other") if reason == "owner" else STAMP,
        mapping=rows,
    )
    if reason == "partial":
        mock_hmc.get(MAPS).respond(204)
    async with client() as hmc:
        with pytest.raises(
            PermissionError if reason == "owner" else (ValueError, api.HMCError)
        ):
            await write(hmc, operation)
    assert not any(c.request.method == "POST" for c in mock_hmc.calls)


@pytest.mark.parametrize(
    "outcome", ["ok", "cleanup", "collision", "failure", "digest", "size", "denied"]
)
async def test_upload(mock_hmc, monkeypatch, outcome):

    prepare(mock_hmc, monkeypatch)
    mock_hmc.get(ISO_URL).respond(200, content=TEST_CONTENT)
    create = mock_hmc.put(FILE_PATH).respond(200, text=FILE_RESPONSE)
    contents = mock_hmc.put(CONTENTS_PATH).respond(500 if outcome == "failure" else 204)
    cleanup = mock_hmc.delete(DELETE_PATH).respond(500 if outcome == "cleanup" else 204)

    def inventory(request):
        visible = contents.called or outcome == "collision"
        return httpx.Response(200, text=repository(IMAGE) if visible else repository())

    mock_hmc.get(VG).mock(side_effect=inventory)
    config = api.HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- mock HMC
            "verify_ssl": True,
            "iso_url_allowlist": "" if outcome == "denied" else ISO_HOST,
        }
    )
    async with api.HMCClient(config) as hmc:
        call = api.upload_iso(
            hmc,
            VIOS,
            GROUP,
            IMAGE,
            ISO_URL,
            system_name_or_uuid=SYSTEM,
            expected_sha256="0" * 64 if outcome == "digest" else TEST_SHA256,
            expected_size=len(TEST_CONTENT) + (outcome == "size"),
        )
        if outcome == "ok":
            result = await call
            assert result.source_sha256 == TEST_SHA256 and result.status == "uploaded"
            assert contents.calls.last.request.content == TEST_CONTENT
        elif outcome == "cleanup":
            with pytest.raises(api.HMCError) as error:
                await call
            assert any(
                "only the release failed" in note for note in error.value.__notes__
            )
            assert contents.call_count == 1
        else:
            error = {"collision": FileExistsError, "failure": api.HMCError}.get(
                outcome, ValueError
            )
            with pytest.raises(error):
                await call
    assert (
        create.call_count
        == cleanup.call_count
        == int(outcome in ("ok", "failure", "cleanup"))
    )


@pytest.mark.parametrize("other", [None, MIXED.upper(), "invalid"])
async def test_delete_uses_unique_original_group(mock_hmc, monkeypatch, other):
    prepare(mock_hmc, monkeypatch)
    image = repository(IMAGE).replace(GROUP, MIXED)
    rows = [image]
    if other:
        rows.append(image.replace(MIXED, other))
    mock_hmc.get(GROUPS).respond(200, text=feed(*rows))
    path = VG.replace(GROUP, MIXED)
    mock_hmc.get(path).respond(
        200, text=image.replace(MIXED, MIXED.upper()), headers=TAG
    )
    post = mock_hmc.post(path).respond(202, text=JOB)
    async with client() as hmc:
        call = api.delete_optical_media(
            hmc, VIOS, MIXED.lower(), IMAGE, system_name_or_uuid=SYSTEM
        )
        if other:
            with pytest.raises(api.HMCError):
                await call
            assert_no_mutating_requests(mock_hmc)
        else:
            assert (await call).job.job_id == "J1"
            assert post.call_count == 1


@pytest.mark.parametrize("conflict", ["disk", "image", "alias", "physical"])
async def test_group_contradiction(mock_hmc, monkeypatch, conflict):
    prepare(mock_hmc, monkeypatch)
    if conflict == "physical":
        body = repository(IMAGE).replace(
            "</VolumeGroup>",
            "<PhysicalVolumes><PhysicalVolume>"
            "<VolumeName>hdisk0</VolumeName><UniqueDeviceID>abc</UniqueDeviceID>"
            "</PhysicalVolume></PhysicalVolumes></VolumeGroup>",
        )
        mock_hmc.get(GROUPS).respond(200, text=feed(body))
    elif conflict == "image":
        mock_hmc.get(GROUPS).respond(200, text=feed(repository(IMAGE, "sibling.iso")))
    elif conflict == "disk":
        mock_hmc.get(VG).respond(
            200, text=repository(IMAGE).replace("keep", "lost"), headers=TAG
        )
    else:
        image = repository(IMAGE).replace(
            "</MediaName>", "</MediaName><MediaUDID> disk-one </MediaUDID>"
        )
        mock_hmc.get(VG).respond(200, text=image, headers=TAG)
        mock_hmc.get(GROUPS).respond(200, text=feed(image))
        mock_hmc.get(MAPS).respond(200, text=vios(MOUNT.replace(IMAGE, "alias.iso")))
    post = mock_hmc.post(VG).respond(202, text=JOB)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await write(hmc, "delete")
    assert not post.called


async def test_retained_id_after_removal(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    before = repository(IMAGE).replace(
        "</MediaName>", "</MediaName><MediaUDID> U7 </MediaUDID>"
    )
    mock_hmc.get(GROUPS).respond(200, text=feed(before))
    post = mock_hmc.post(VG).respond(202)
    mock_hmc.get(VG).mock(
        side_effect=lambda request: httpx.Response(
            200,
            text=before.replace(IMAGE, "renamed.iso") if post.called else before,
            headers=TAG,
        )
    )
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await write(hmc, "delete")
    assert post.call_count == 1


@pytest.mark.parametrize("conflict", [True, False])
async def test_disk_target_and_residue(mock_hmc, monkeypatch, conflict):
    prepare(mock_hmc, monkeypatch, mapping=MAPPING if conflict else "")
    post = mock_hmc.post(MAPS).respond(
        500,
        text="<HttpErrorResponse><Message>VTD vtscsi0 name is already used in "
        "another mapping</Message></HttpErrorResponse>",
    )
    async with client() as hmc:
        with pytest.raises(
            api.HMCError, match="occupied" if conflict else "server adapter"
        ) as caught:
            await api.mount_optical_media(
                hmc,
                VIOS,
                LPAR,
                system_name_or_uuid=SYSTEM,
                media_name=IMAGE,
                target_device="vtscsi0",
            )
    assert "vtscsi0" in str(caught.value)
    assert post.call_count == int(not conflict)


async def test_empty_group_inventory_refuses_mount(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    mock_hmc.get(VG).respond(200)
    async with client() as hmc:
        with pytest.raises(api.HMCError, match="Missing group inventory"):
            await write(hmc, "mount")
    assert not any(call.request.method == "POST" for call in mock_hmc.calls)


@pytest.mark.parametrize("operation", ["mount", "unmount", "delete"])
async def test_session_expiry_preserves_status(mock_hmc, monkeypatch, operation):
    prepare(mock_hmc, monkeypatch)
    removal = operation != "mount"
    path = MAPS if operation == "unmount" else VG
    post = mock_hmc.post(VG if operation == "delete" else MAPS).respond(202)
    before = vios(MOUNT) if operation == "unmount" else repository(IMAGE)

    def read(request):
        if removal and not post.called:
            return httpx.Response(200, text=before, headers=TAG)
        return httpx.Response(401)

    mock_hmc.get(path).mock(side_effect=read)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await write(hmc, operation)
    assert caught.value.status_code == 401
    if removal:
        assert isinstance(caught.value, api.HMCOperationError)
        assert "Reconcile" in str(caught.value)
    assert post.call_count == int(removal)
    assert sum(call.request.method == "PUT" for call in mock_hmc.calls) == 1


@pytest.mark.parametrize("operation", ["mount", "delete", "unmount"])
async def test_conflict_without_replay(mock_hmc, monkeypatch, operation):
    prepare(mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else "")
    post = mock_hmc.post(VG if operation == "delete" else MAPS).respond(412)
    async with client() as hmc:
        with pytest.raises(api.HMCError) as caught:
            await write(hmc, operation)
    assert caught.value.status_code == 412 and post.call_count == 1


@pytest.mark.parametrize("operation", ["delete", "unmount"])
async def test_invalid_job_does_not_prove_removal(mock_hmc, monkeypatch, operation):
    prepare(mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else "")
    post = mock_hmc.post(VG if operation == "delete" else MAPS).respond(
        202, text=JOB.replace(">J1<", ">J2<")
    )
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await write(hmc, operation)
    assert post.call_count == 1


@pytest.mark.parametrize("operation", ["mount", "unmount", "delete"])
async def test_other_job_cannot_prove_media_submission(
    mock_hmc, monkeypatch, operation
):
    prepare(mock_hmc, monkeypatch, mapping=MOUNT if operation == "unmount" else "")
    path = VG if operation == "delete" else MAPS
    post = mock_hmc.post(path).respond(
        202, text=live_fixture("rest-poweron-submit")["body"]
    )
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await write(hmc, operation)
    assert post.call_count == 1


@pytest.mark.parametrize("suffix", ["", "?group=ViosSCSIMapping", "?group=Other"])
async def test_mapping_job_request_url(mock_hmc, monkeypatch, suffix):
    prepare(mock_hmc, monkeypatch)
    href = f"VirtualIOServer/{VIOS}{suffix}"
    job = JOB.replace("<JobID>", f'<RequestURL href="{href}"/><JobID>')
    post = mock_hmc.post(MAPS).respond(202, text=job)
    async with client() as hmc:
        if suffix == "?group=Other":
            with pytest.raises(api.HMCOperationError):
                await write(hmc, "mount")
        else:
            result = await write(hmc, "mount")
            assert result.job.job_id == "J1"
    assert post.call_count == 1


async def test_invalid_sibling_size_after_delete(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    before = repository(IMAGE, "keep.iso")
    mock_hmc.get(GROUPS).respond(200, text=feed(before))
    after = repository("keep.iso").replace(
        "</MediaName>", "</MediaName><Size>invalid</Size>"
    )
    post = mock_hmc.post(VG).respond(202)
    mock_hmc.get(VG).mock(
        side_effect=lambda request: httpx.Response(
            200, headers=TAG, text=after if post.called else before
        )
    )
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await write(hmc, "delete")
    assert post.call_count == 1


@pytest.mark.parametrize("operation", ["mount", "unmount", "delete", "readback"])
async def test_vios_name_must_still_match(mock_hmc, monkeypatch, operation):
    prepare(mock_hmc, monkeypatch)
    before = vios(MOUNT) if operation in {"unmount", "readback"} else vios()
    post = mock_hmc.post(VG if operation == "delete" else MAPS).respond(202)

    def grouped(request):
        xml = vios() if post.called else before
        if operation != "readback" or post.called:
            xml = xml.replace(">vios<", ">other<")
        return httpx.Response(200, headers=TAG, text=xml)

    mock_hmc.get(MAPS).mock(side_effect=grouped)
    async with client() as hmc:
        with pytest.raises(
            api.HMCOperationError if operation == "readback" else api.HMCError
        ):
            if operation == "delete":
                await api.delete_optical_media(
                    hmc, "vios", GROUP, IMAGE, system_name_or_uuid=SYSTEM
                )
            else:
                submit = (
                    api.mount_optical_media
                    if operation == "mount"
                    else api.unmount_optical_media
                )
                await submit(
                    hmc, "vios", LPAR, system_name_or_uuid=SYSTEM, media_name=IMAGE
                )
    assert post.call_count == int(operation == "readback")
