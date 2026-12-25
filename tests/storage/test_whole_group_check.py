"""Whole-group writes refuse a reply that lost something (#2489, #2510, ADR 0554).

The base is the captured group with the captured repository. The added disks, volume
and parent links, every damaged reply and every listing are constructed.
"""

from __future__ import annotations

import copy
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
    "extend_virtual_disk": ("disk-1", 2),
    "resize_media_repository": (16,),
}
GROWTH = ("extend_virtual_disk", "resize_media_repository")


def _disk(name: str) -> ET.Element:
    disk = ET.Element(UOM + "VirtualDisk", {"schemaVersion": "V1_0"})
    for tag, text in (
        ("DiskCapacity", "1"),
        ("DiskName", name),
        ("UniqueDeviceID", f"id-{name}"),
    ):
        ET.SubElement(disk, UOM + tag, {"kb": "CUR", "kxe": "false"}).text = text
    return disk


def _captured(contents: str) -> str:
    if contents == "bare":
        return capture("rest-volume-group")
    return volume_group_with_repository(media=contents == "images")


def _group(contents: str = "images") -> ET.Element:
    """The captured group with two disks and a second volume."""
    entry = DET.fromstring(_captured(contents))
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
IMAGE, REPOSITORY = "VirtualOpticalMedia", "VirtualMediaRepository"
PADDED = "Ambiguous inventory name"
# By what the group holds: each damage to the reply, and the reason the refusal gives.
DAMAGE = {
    "bare": {
        "lost disk": (_drop("VirtualDisk"), "VirtualDisk 'disk-2' is missing"),
        "lost disk list": (_drop("VirtualDisks"), "VirtualDisks is missing"),
        "lost volume": (_drop("PhysicalVolume"), "PhysicalVolume .* is missing"),
        "no volume": (_only_volumes, "no physical volume"),
        "no volume list": (_drop("PhysicalVolumes"), "no physical volume"),
        "lost size": (_drop("DiskCapacity"), "'disk-2': DiskCapacity is missing"),
        "empty size": (_set("DiskCapacity", ""), "DiskCapacity: is empty"),
        "lost field": (_drop("GroupCapacity"), "GroupCapacity is missing"),
        "disk twice": (_repeat("VirtualDisk"), "duplicate VirtualDisk"),
        "volume twice": (_repeat("PhysicalVolume"), "duplicate PhysicalVolume"),
        "two disk lists": (_repeat("VirtualDisks"), "invalid shape"),
        "two volume lists": (_repeat("PhysicalVolumes"), "invalid shape"),
        "group attribute": (_mark("GroupCapacity", NIL), "unexpected attribute"),
        "disk attribute": (_mark("VirtualDisk", "partial"), "unexpected attribute"),
        "padded group": (_set("GroupName", " clientvg1"), PADDED),
        "padded volume": (_set("VolumeName", " dev-299"), PADDED),
        "padded disk": (_set("DiskName", "disk-1\n"), PADDED),
        "another group": (_another_group, "Unexpected detail identity"),
        "another VIOS": (_parent("VirtualIOServer", OTHER), "parent"),
        "next link": (_next_link, "Incomplete paginated inventory"),
    },
    "repository": {
        "lost repository": (_drop(REPOSITORY), "'VMLibrary' is missing"),
        "lost repositories": (_drop("MediaRepositories"), "MediaRepositories is miss"),
        "lost image list": (_drop("OpticalMedia"), "OpticalMedia is missing"),
        "unnamed": (_drop("RepositoryName"), "RepositoryName identity"),
        "repository twice": (_repeat(REPOSITORY), f"duplicate {REPOSITORY}"),
        "second": (_repeat(REPOSITORY, RepositoryName="b"), "more than one media rep"),
        "two repository lists": (_repeat("MediaRepositories"), "invalid shape"),
        "two image lists": (_repeat("OpticalMedia"), "invalid shape"),
    },
    "images": {
        "lost image": (_drop(IMAGE), "'media-2' is missing"),
        "image twice": (_repeat(IMAGE), f"duplicate {IMAGE}"),
        "image ID twice": (_repeat(IMAGE, MediaName="b"), "Duplicate inventory id"),
        "padded image": (_set("MediaName", "media-1 "), PADDED),
    },
}


def _routes(mock_hmc, reply: str | bytes, listed: ET.Element, headers=None):
    mock_hmc.get(GROUPS).respond(200, text=feed(GROUPS, serialized(listed)))
    mock_hmc.get(GROUP_PATH).respond(
        200, content=reply, headers={"ETag": '"v1"', **(headers or {})}
    )
    return mock_hmc.post(GROUP_PATH).respond(200, content=reply)


async def _partition_size(_name: str) -> int:
    return 512


async def _write(method: str, *arguments):
    options = {"partition_size": _partition_size} if method in GROWTH else {}
    async with HMCClient(make_config()) as hmc:
        return await getattr(hmc, method)(
            VIOS, GROUP, *(arguments or WRITES[method]), **options
        )


async def _refused(method: str, post, reason: str) -> HMCError:
    with pytest.raises(HMCError, match=f"(?s)Refusing to change .*{reason}") as caught:
        await _write(method)
    assert "Nothing was written. Retry, or inspect" in str(caught.value)
    assert not post.called
    return caught.value


@pytest.mark.asyncio
@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize(
    ("contents", "damage"), [(held, name) for held in DAMAGE for name in DAMAGE[held]]
)
async def test_a_damaged_reply_is_refused_unwritten(mock_hmc, method, contents, damage):
    edit, reason = DAMAGE[contents][damage]
    # The image and growth writes need a repository; creating or deleting one would refuse
    # one in use.
    if method in GROWTH or "repository" not in method:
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
        (
            feed(GROUP_PATH, serialized(_group()))
            .replace('rel="SELF"', 'rel="next"', 1)
            .encode(),
            {},
        ),
    ],
    ids=[
        "range",
        "link",
        "empty",
        "cut-off",
        "not-a-group",
        "no-entry",
        "two-entries",
        "next-page",
    ],
)
async def test_an_unreadable_reply_is_refused_unwritten(
    mock_hmc, method, reply, headers
):
    whole = serialized(_group())
    post = _routes(mock_hmc, whole if reply is None else reply, _group(), headers)

    await _refused(method, post, "")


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
@pytest.mark.parametrize("listing", [feed(GROUPS), "<html/>"], ids=["empty", "html"])
async def test_a_listing_without_the_group_stops_the_write(mock_hmc, method, listing):
    post = _routes(mock_hmc, serialized(_group()), _group())
    mock_hmc.get(GROUPS).respond(200, text=listing)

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
    ("method", "contents", "tag", "at"),
    [
        ("create_virtual_disk", "images", "VirtualDisk", 0),
        ("delete_virtual_disk", "images", "VirtualDisk", None),
        ("create_optical_media", "images", "VirtualOpticalMedia", 2),
        ("delete_optical_media", "images", "VirtualOpticalMedia", None),
        ("create_media_repository", "bare", "MediaRepositories", 0),
        ("delete_media_repository", "repository", "MediaRepositories", None),
    ],
)
async def test_a_complete_group_is_posted_with_the_one_edit(
    mock_hmc, monkeypatch, method, contents, tag, at
):
    post = _routes(mock_hmc, serialized(_group(contents)), _group(contents))
    # The HMC rejects ns0 prefixes. The registry that prevents them is process-wide.
    monkeypatch.setattr(ET, "_namespace_map", {})

    await _write(method)

    [call] = post.calls
    assert b"ns0:" not in call.request.content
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
    body = _captured(contents)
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
