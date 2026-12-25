"""Whole-group writes refuse a reply that lost something (#2489, ADR 0554).

The base is the captured group with the captured repository. The added disks, volume
and parent links, every damaged reply and every listing are constructed.
"""

from __future__ import annotations

import copy
import os
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET

import pytest
from conftest import make_config, volume_group_with_repository
from defusedxml import ElementTree as DET
from storage.volume_group_fixtures import (
    GROUP,
    GROUP_PATH,
    GROUPS,
    SYSTEM,
    VIOS,
    VIOS_PATH,
    capture,
    feed,
    serialized,
)

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.xmlutil import ATOM_NS

UOM = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
OTHER = "00000099-abcd-4ef0-8abc-000000000099"
WRITES = {
    "create_virtual_disk": ("new", 1024),
    "delete_virtual_disk": ("disk-1",),
    "create_optical_media": ("new.iso", 1024),
    "delete_optical_media": ("media-1",),
    "create_media_repository": (2048,),
    "delete_media_repository": (),
}


def _disk(name: str) -> ET.Element:
    disk = ET.Element(UOM + "VirtualDisk", {"schemaVersion": "V1_0"})
    for tag, text in (
        ("DiskCapacity", "1"),
        ("DiskName", name),
        ("UniqueDeviceID", f"id-{name}"),
    ):
        ET.SubElement(disk, UOM + tag, {"kb": "CUR", "kxe": "false"}).text = text
    return disk


def _group(contents: str = "images") -> ET.Element:
    """The captured group, two disks and a second volume; repository per *contents*."""
    body = (
        capture("rest-volume-group")
        if contents == "bare"
        else volume_group_with_repository(media=contents == "images")
    )
    entry = DET.fromstring(body)
    _find(entry, "VirtualDisks").extend([_disk("disk-1"), _disk("disk-2")])
    volumes = _find(entry, "PhysicalVolumes")
    second = copy.deepcopy(volumes.find(UOM + "PhysicalVolume"))
    for tag in ("VolumeName", "UniqueDeviceID", "VolumeUniqueID"):
        _find(second, tag).text = f"second-{tag}"
    volumes.append(second)
    return entry


def _find(root: ET.Element, tag: str, at: int = 0) -> ET.Element:
    return list(root.iter(UOM + tag))[at]


def _drop(tag: str, at: int = -1):
    def edit(entry: ET.Element) -> None:
        target = _find(entry, tag, at)
        next(parent for parent in entry.iter() if target in list(parent)).remove(target)

    return edit


def _repeat(tag: str, **renamed: str):
    """Send one element twice, side by side."""

    def edit(entry: ET.Element) -> None:
        target = _find(entry, tag)
        twin = copy.deepcopy(target)
        for field, text in renamed.items():
            _find(twin, field).text = text
        next(parent for parent in entry.iter() if target in list(parent)).append(twin)

    return edit


def _set(tag: str, text: str, at: int = 0):
    def edit(entry: ET.Element) -> None:
        _find(entry, tag, at).text = text

    return edit


def _mark(tag: str, attribute: str):
    return lambda entry: _find(entry, tag).set(attribute, "true")


def _parent(kind: str, uuid: str):
    def edit(entry: ET.Element) -> None:
        link = {"href": f"/rest/api/uom/{kind}/{uuid}", "rel": "related"}
        ET.SubElement(_find(entry, "VolumeGroup"), f"{UOM}Associated{kind}", link)

    return edit


def _next_link(entry: ET.Element) -> None:
    ET.SubElement(entry, f"{{{ATOM_NS}}}link", {"rel": "next", "href": GROUP_PATH})


def _only_volumes(entry: ET.Element) -> None:
    for _ in range(2):
        _drop("PhysicalVolume")(entry)


def _another_group(entry: ET.Element) -> None:
    entry.find(f"{{{ATOM_NS}}}id").text = _find(entry, "AtomID").text = OTHER


NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"
# What the reply must hold for the damage to apply, the damage, and the reason given.
DAMAGE = {
    "lost disk": ("bare", _drop("VirtualDisk"), "VirtualDisk 'disk-2' is missing"),
    "lost disk list": ("bare", _drop("VirtualDisks"), "VirtualDisks is missing"),
    "lost volume": ("bare", _drop("PhysicalVolume"), "PhysicalVolume .* is missing"),
    "no volume": ("bare", _only_volumes, "no physical volume"),
    "no volume list": ("bare", _drop("PhysicalVolumes"), "no physical volume"),
    "lost disk size": ("bare", _drop("DiskCapacity"), "'disk-2': DiskCapacity is miss"),
    "empty disk size": ("bare", _set("DiskCapacity", ""), "DiskCapacity: is empty"),
    "lost group field": ("bare", _drop("GroupCapacity"), "GroupCapacity is missing"),
    "disk twice": ("bare", _repeat("VirtualDisk"), "duplicate VirtualDisk"),
    "volume twice": ("bare", _repeat("PhysicalVolume"), "duplicate PhysicalVolume"),
    "two disk lists": ("bare", _repeat("VirtualDisks"), "invalid shape"),
    "two volume lists": ("bare", _repeat("PhysicalVolumes"), "invalid shape"),
    "group attribute": ("bare", _mark("GroupCapacity", NIL), "unexpected attribute"),
    "disk attribute": ("bare", _mark("VirtualDisk", "partial"), "unexpected attribute"),
    "padded group": (
        "bare",
        _set("GroupName", " clientvg1"),
        "Ambiguous inventory name",
    ),
    "padded volume": (
        "bare",
        _set("VolumeName", " dev-299"),
        "Ambiguous inventory name",
    ),
    "padded disk": ("bare", _set("DiskName", "disk-1\n"), "Ambiguous inventory name"),
    "another group": ("bare", _another_group, "Unexpected detail identity"),
    "another VIOS": ("bare", _parent("VirtualIOServer", OTHER), "parent"),
    "next link": ("bare", _next_link, "Incomplete paginated inventory"),
    "lost repository": (
        "repository",
        _drop("VirtualMediaRepository"),
        "VirtualMediaRepository 'VMLibrary' is missing",
    ),
    "lost repository list": (
        "repository",
        _drop("MediaRepositories"),
        "MediaRepositories is missing",
    ),
    "lost image list": ("repository", _drop("OpticalMedia"), "OpticalMedia is missing"),
    "repository twice": (
        "repository",
        _repeat("VirtualMediaRepository"),
        "duplicate VirtualMediaRepository",
    ),
    "second repository": (
        "repository",
        _repeat("VirtualMediaRepository", RepositoryName="second"),
        "more than one media repository",
    ),
    "two repository lists": (
        "repository",
        _repeat("MediaRepositories"),
        "invalid shape",
    ),
    "two image lists": ("repository", _repeat("OpticalMedia"), "invalid shape"),
    "lost image": (
        "images",
        _drop("VirtualOpticalMedia"),
        "VirtualOpticalMedia 'media-2' is missing",
    ),
    "image twice": (
        "images",
        _repeat("VirtualOpticalMedia"),
        "duplicate VirtualOpticalMedia",
    ),
    "image ID twice": (
        "images",
        _repeat("VirtualOpticalMedia", MediaName="media-3"),
        "Duplicate inventory identifier",
    ),
    "padded image": (
        "images",
        _set("MediaName", "media-1 "),
        "Ambiguous inventory name",
    ),
}


def _routes(mock_hmc, reply: str | bytes, listed: ET.Element | None, headers=None):
    entries = [] if listed is None else [serialized(listed)]
    mock_hmc.get(GROUPS).respond(200, text=feed(GROUPS, *entries))
    mock_hmc.get(GROUP_PATH).respond(
        200, content=reply, headers={"ETag": '"v1"', **(headers or {})}
    )
    return mock_hmc.post(GROUP_PATH).respond(200, content=reply)


async def _write(method: str, *arguments):
    async with HMCClient(make_config()) as hmc:
        return await getattr(hmc, method)(VIOS, GROUP, *(arguments or WRITES[method]))


async def _refused(method: str, post, reason: str) -> HMCError:
    with pytest.raises(HMCError, match=f"(?s)Refusing to change .*{reason}") as caught:
        await _write(method)
    assert "Nothing was written. Retry, or inspect" in str(caught.value)
    assert not post.called
    return caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize("damage", DAMAGE)
async def test_a_damaged_reply_is_refused_unwritten(mock_hmc, method, damage):
    contents, edit, reason = DAMAGE[damage]
    # The other methods need an image; the repository writes need none, if possible.
    if contents != "images" and "repository" not in method:
        contents = "images"
    reply = _group(contents)
    edit(reply)
    post = _routes(mock_hmc, serialized(reply), _group(contents))

    error = await _refused(method, post, reason)

    assert error.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize(
    ("reply", "headers"),
    [
        (None, {"Content-Range": "items 0-0/2"}),
        (None, {"Link": f'<{GROUP_PATH}>; rel="next"'}),
        (b"", {}),
        (b"<VolumeGroup", {}),
        (b"<html/>", {}),
        (feed(GROUP_PATH).encode(), {}),
        (feed(GROUP_PATH, *[serialized(_group())] * 2).encode(), {}),
    ],
    ids=["range", "link", "empty", "cut off", "not a group", "no entry", "two entries"],
)
async def test_an_unreadable_reply_is_refused_unwritten(
    mock_hmc, method, reply, headers
):
    whole = serialized(_group())
    post = _routes(mock_hmc, whole if reply is None else reply, _group(), headers)

    await _refused(method, post, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
async def test_a_reply_with_a_next_page_is_refused_unwritten(mock_hmc, method):
    root = DET.fromstring(feed(GROUP_PATH, serialized(_group())))
    _next_link(root)
    post = _routes(mock_hmc, serialized(root), _group())

    await _refused(method, post, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
async def test_an_unlisted_group_is_refused_unwritten(mock_hmc, method):
    post = _routes(mock_hmc, serialized(_group()), None)

    await _refused(method, post, "does not match any listed group")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
async def test_an_error_reply_keeps_its_status(mock_hmc, method):
    post = _routes(mock_hmc, b"", _group())
    mock_hmc.get(GROUP_PATH).respond(404, text="gone")

    with pytest.raises(HMCError) as caught:
        await _write(method)

    assert caught.value.status_code == 404
    assert not post.called


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
async def test_an_unreadable_listing_stops_the_write(mock_hmc, method):
    post = _routes(mock_hmc, serialized(_group()), _group())
    mock_hmc.get(GROUPS).respond(200, text="<html/>")

    with pytest.raises(HMCError):
        await _write(method)

    assert not post.called


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize(
    ("listed", "vios"),
    [(SYSTEM, None), (None, SYSTEM)],
    ids=["listing names another", "VIOS names another"],
)
async def test_another_system_is_refused_unwritten(mock_hmc, method, listed, vios):
    reply, listing = _group(), _group()
    _parent("ManagedSystem", OTHER)(reply)
    if listed:
        _parent("ManagedSystem", listed)(listing)
    post = _routes(mock_hmc, serialized(reply), listing)
    if vios:
        mock_hmc.get(VIOS_PATH).respond(200, text=capture("rest-vios-entry"))

    await _refused(method, post, "")


@pytest.mark.asyncio
@pytest.mark.parametrize("listed", [True, False])
async def test_a_reply_naming_the_right_system_is_written(mock_hmc, listed):
    reply, listing = _group(), _group()
    _parent("ManagedSystem", SYSTEM)(reply)
    if listed:
        _parent("ManagedSystem", SYSTEM)(listing)
    post = _routes(mock_hmc, serialized(reply), listing)
    mock_hmc.get(VIOS_PATH).respond(200, text=capture("rest-vios-entry"))

    await _write("create_virtual_disk")

    assert post.call_count == 1


def _shape(element: ET.Element) -> str:
    return ET.canonicalize(serialized(element), strip_text=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "contents", "arguments", "tag", "at"),
    [
        ("create_virtual_disk", "images", (), "VirtualDisk", 0),
        ("delete_virtual_disk", "images", (), "VirtualDisk", None),
        ("create_optical_media", "images", (), "VirtualOpticalMedia", 2),
        ("delete_optical_media", "images", (), "VirtualOpticalMedia", None),
        ("create_media_repository", "bare", (), "MediaRepositories", 0),
        ("delete_media_repository", "repository", (), "MediaRepositories", None),
    ],
)
async def test_a_complete_group_is_posted_with_the_one_edit(
    mock_hmc, method, contents, arguments, tag, at
):
    post = _routes(mock_hmc, serialized(_group(contents)), _group(contents))

    await _write(method, *arguments)

    [call] = post.calls
    posted = DET.fromstring(call.request.content)
    expected = _find(_group(contents), "VolumeGroup")
    if at is None:
        _drop(tag, 0)(expected)
    else:
        _drop(tag, at)(posted)
    assert _shape(posted) == _shape(expected)
    assert call.request.headers["If-Match"] == '"v1"'


@pytest.mark.asyncio
@pytest.mark.parametrize("contents", ["bare", "repository", "images"])
async def test_the_untouched_captures_are_editable(mock_hmc, contents):
    body = (
        capture("rest-volume-group")
        if contents == "bare"
        else volume_group_with_repository(media=contents == "images")
    )
    post = _routes(mock_hmc, body, DET.fromstring(body))

    await _write("create_virtual_disk")

    assert post.call_count == 1


@pytest.mark.asyncio
async def test_a_reply_may_show_more_than_the_listing(mock_hmc):
    listing = _group()
    for tag in ("VirtualDisks", "MediaRepositories", "GroupCapacity"):
        _drop(tag)(listing)
    _set("FreeSpace", "1")(listing)
    post = _routes(mock_hmc, serialized(_group()), listing)

    await _write("delete_virtual_disk")

    assert post.call_count == 1


@pytest.mark.asyncio
async def test_an_absent_item_is_reported_as_before(mock_hmc):
    post = _routes(mock_hmc, serialized(_group("bare")), _group("bare"))

    with pytest.raises(HMCError, match="expected exactly one") as caught:
        await _write("delete_virtual_disk", "absent")
    assert caught.value.status_code == 404
    assert await _write("delete_optical_media") is None
    assert await _write("delete_media_repository") is None
    unfilled = _group("repository")
    _drop("OpticalMedia")(unfilled)
    post = _routes(mock_hmc, serialized(unfilled), unfilled)
    assert await _write("delete_optical_media") is None
    assert not post.called


def test_the_posted_document_has_no_generated_prefixes():
    """The HMC rejects ns0 prefixes, and the prefix registry is process-wide."""
    script = textwrap.dedent(
        f"""
        import asyncio, httpx
        from hmcpctl.client.client_optical_media import OpticalMediaMixin
        from hmcpctl.client.client_storage import StorageMixin

        class FakeClient(StorageMixin, OpticalMediaMixin):
            def _uom_headers(self, *_args, **_kwargs):
                return {{}}

            async def _request_with_uuid_path_arguments(
                self, method, path, *, uuid_path_arguments, **kwargs
            ):
                if method == "POST":
                    print(kwargs["content"])
                body = {serialized(_group())!r}
                if path == {GROUPS!r}:
                    body = {feed(GROUPS, serialized(_group()))!r}
                return httpx.Response(
                    200,
                    text=body,
                    headers={{"ETag": "v1"}},
                    request=httpx.Request(method, "https://hmc.test" + path),
                )

        asyncio.run(FakeClient().delete_virtual_disk({VIOS!r}, {GROUP!r}, "disk-1"))
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )

    assert "VolumeGroup" in result.stdout and "disk-2" in result.stdout
    assert "ns0:" not in result.stdout
