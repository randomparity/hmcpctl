"""Grow a virtual disk or the media repository by whole-group read-modify-write (#1979).

The fixture is the checked-in VolumeGroup capture with synthetic disks and a
repository added in the shape the 2026-12-07 capture recorded: fractional
``FreeSpace``, whole-GiB ``DiskCapacity`` and ``RepositorySize``, and a medium
mounted ``rw``.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405
from decimal import Decimal

import httpx
import pytest
from conftest import make_config
from defusedxml import ElementTree as DET
from storage.volume_group_fixtures import (
    GROUP,
    GROUP_PATH,
    GROUPS,
    VIOS,
    capture,
    feed,
    serialized,
)

from hmcpctl.client.client_storage import SizeGrowth
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.resources import lsvg_command, partition_size_mib

UOM = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
ETAG = "-1864286751"
MAYBE = "may have been applied"


def _child(parent, tag, text=None, **attrib):
    element = ET.SubElement(parent, f"{{{UOM}}}{tag}", attrib)
    element.text = text
    return element


def _metadata(parent):
    _child(_child(parent, "Metadata"), "Atom")


def _disk(parent, name, gib):
    disk = _child(parent, "VirtualDisk", schemaVersion="V1_0")
    _metadata(disk)
    if gib is not None:
        _child(disk, "DiskCapacity", gib, kb="CUR", kxe="false")
    _child(disk, "DiskLabel", "None", kb="CUR", kxe="false")
    _child(disk, "DiskName", name, kb="CUR", kxe="false")
    _child(
        disk,
        "VolumeGroup",
        href=f"https://hmc.test:443{GROUP_PATH}",
        rel="related",
        kb="ROR",
        kxe="false",
    )
    _child(disk, "UniqueDeviceID", f"UDID-{name}", kb="ROR", kxe="false")


def _repository(group, size):
    repositories = _child(group, "MediaRepositories", schemaVersion="V1_0")
    _metadata(repositories)
    repository = _child(repositories, "VirtualMediaRepository", schemaVersion="V1_0")
    _metadata(repository)
    optical = _child(repository, "OpticalMedia", schemaVersion="V1_0")
    _metadata(optical)
    medium = _child(optical, "VirtualOpticalMedia", schemaVersion="V1_0")
    _metadata(medium)
    _child(medium, "MediaName", "install-A.iso")
    _child(medium, "MediaUDID", "UDID-install-A")
    _child(medium, "MountType", "rw")
    _child(medium, "Size", "0.1016")
    _child(repository, "RepositoryName", "VMLibrary")
    if size is not None:
        _child(repository, "RepositorySize", size)
    # The XSD places MediaRepositories before PhysicalVolumes.
    group.remove(repositories)
    names = [child.tag.rpartition("}")[2] for child in group]
    group.insert(names.index("PhysicalVolumes"), repositories)


def _document(
    *,
    disks=(("vd-A", "1"), ("vd-B", "128")),
    repository="10",
    free="447.5",
    name="vg-R1",
):
    entry = DET.fromstring(capture("rest-volume-group"))
    group = entry.find(".//{*}content/{*}VolumeGroup")
    for field in ("FreeSpace", "AvailableSize"):
        group.find(f"{{*}}{field}").text = free
    group.find("{*}GroupName").text = name
    collection = group.find("{*}VirtualDisks")
    for disk_name, gib in disks:
        _disk(collection, disk_name, gib)
    if repository is not False:
        _repository(group, repository)
    return serialized(entry)


def _response(document, *, etag=ETAG):
    return httpx.Response(200, text=document, headers={"ETag": etag} if etag else {})


def _listed(mock_hmc, document):
    mock_hmc.get(GROUPS).respond(200, text=feed(GROUPS, document))


def _requests(mock_hmc):
    """Every request but the session's own logon and logoff."""
    sent = [(call.request.method, call.request.url.path) for call in mock_hmc.calls]
    return [(method, path) for method, path in sent if "/uom/" in path]


#: The group listing is the only read the whole-group check adds (#2510).
_ONE_GROWTH = [
    ("GET", GROUPS),
    ("GET", GROUP_PATH),
    ("POST", GROUP_PATH),
    ("GET", GROUP_PATH),
]


def _routes(mock_hmc, before, after=None, *, post=None):
    _listed(mock_hmc, before)
    gets = [_response(before), _response(after or before)]
    mock_hmc.get(GROUP_PATH).mock(side_effect=gets)
    return mock_hmc.post(GROUP_PATH).mock(
        side_effect=post or [_response(after or before)]
    )


def _grown(disk="1", repository="10", free="446.5"):
    return _document(
        disks=(("vd-A", disk), ("vd-B", "128")), repository=repository, free=free
    )


class _PartitionSize:
    def __init__(self, mib=512, error=None):
        self.mib, self.error, self.names = mib, error, []

    async def __call__(self, name):
        self.names.append(name)
        if self.error:
            raise self.error
        return self.mib


async def _extend(name="vd-A", size_gib=2, partition_size=None):
    async with HMCClient(make_config()) as hmc:
        return await hmc.extend_virtual_disk(
            VIOS,
            GROUP,
            name,
            size_gib,
            partition_size=partition_size or _PartitionSize(),
        )


async def _resize(size_gib=11, partition_size=None):
    async with HMCClient(make_config()) as hmc:
        return await hmc.resize_media_repository(
            VIOS, GROUP, size_gib, partition_size=partition_size or _PartitionSize()
        )


def _shape(element):
    return (
        element.tag,
        sorted(element.attrib.items()),
        (element.text or "").strip(),
        [_shape(child) for child in element],
    )


def _group(document):
    root = DET.fromstring(document)
    if root.tag == f"{{{UOM}}}VolumeGroup":
        return root
    return root.find(".//{*}content/{*}VolumeGroup")


def _disk_capacity(group, name):
    for disk in group.iter(f"{{{UOM}}}VirtualDisk"):
        if disk.findtext(f"{{{UOM}}}DiskName") == name:
            return disk.find(f"{{{UOM}}}DiskCapacity")
    raise AssertionError(name)


@pytest.mark.asyncio
async def test_extend_disk_posts_only_its_capacity(mock_hmc):
    before = _document()
    route = _routes(mock_hmc, before, _grown(disk="2"))
    sizes = _PartitionSize()

    result = await _extend(partition_size=sizes)

    assert result == SizeGrowth("vd-A", Decimal(1), 2)
    assert _requests(mock_hmc) == _ONE_GROWTH
    assert sizes.names == ["vg-R1"]
    request = route.calls.last.request
    assert request.headers["If-Match"] == ETAG
    expected = _group(before)
    _disk_capacity(expected, "vd-A").text = "2"
    posted = _group(request.content)
    assert _shape(posted) == _shape(expected)
    assert _disk_capacity(posted, "vd-B").text == "128"
    assert posted.findtext(".//{*}VirtualOpticalMedia/{*}MountType") == "rw"
    assert posted.findtext(".//{*}PhysicalVolume/{*}VolumeName") == "dev-299"


@pytest.mark.asyncio
async def test_resize_repository_posts_only_its_size(mock_hmc):
    before = _document()
    route = _routes(mock_hmc, before, _grown(repository="11"))
    sizes = _PartitionSize()

    result = await _resize(partition_size=sizes)

    assert result == SizeGrowth("VMLibrary", Decimal(10), 11)
    assert _requests(mock_hmc) == _ONE_GROWTH
    assert sizes.names == ["vg-R1"]
    expected = _group(before)
    expected.find(".//{*}RepositorySize").text = "11"
    posted = _group(route.calls.last.request.content)
    assert _shape(posted) == _shape(expected)
    assert posted.findtext(".//{*}VirtualOpticalMedia/{*}MountType") == "rw"


@pytest.mark.asyncio
@pytest.mark.parametrize("size_gib", [0, -1, True, 2.0, "2", 1_048_577])
async def test_target_must_be_whole_gib_in_range(mock_hmc, size_gib):
    route = _routes(mock_hmc, _document())

    with pytest.raises(ValueError, match="size_gib"):
        await _extend(size_gib=size_gib)

    assert not route.calls


def _refused_document(case):
    if case == "rootvg":
        return _document(name="rootvg")
    if case == "missing":
        return _document(disks=(("vd-B", "128"),))
    if case == "duplicate":
        return _document(disks=(("vd-A", "1"), ("vd-A", "1")))
    if case == "no capacity":
        return _document(disks=(("vd-A", None), ("vd-B", "128")))
    if case == "odd capacity":
        return _document(disks=(("vd-A", "1e3"), ("vd-B", "128")))
    return _document()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "size_gib", "error", "status"),
    [
        ("rootvg", 2, ValueError, None),
        ("missing", 2, HMCError, 404),
        ("duplicate", 2, HMCError, 409),
        ("no capacity", 2, HMCError, 409),
        ("odd capacity", 2, HMCError, 409),
        ("same size", 1, HMCError, 409),
        ("over free space", 449, HMCError, 409),
    ],
)
async def test_disk_refusals_write_nothing(mock_hmc, case, size_gib, error, status):
    route = _routes(mock_hmc, _refused_document(case))

    with pytest.raises(error) as raised:
        await _extend(size_gib=size_gib)

    assert not route.calls
    if status is not None:
        assert raised.value.status_code == status
        assert MAYBE not in str(raised.value)


@pytest.mark.asyncio
async def test_shrinking_is_refused(mock_hmc):
    route = _routes(mock_hmc, _document())

    with pytest.raises(HMCError, match="growth only") as raised:
        await _extend(name="vd-B", size_gib=64)

    assert raised.value.status_code == 409
    assert not route.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("document", "status"),
    [(_document(repository=False), 404), (_document(repository=None), 409)],
)
async def test_repository_refusals_write_nothing(mock_hmc, document, status):
    route = _routes(mock_hmc, document)

    with pytest.raises(HMCError) as raised:
        await _resize()

    assert raised.value.status_code == status
    assert not route.calls


@pytest.mark.asyncio
async def test_unaligned_target_is_refused(mock_hmc):
    route = _routes(mock_hmc, _document())

    with pytest.raises(HMCError, match="3072 MiB") as raised:
        await _extend(partition_size=_PartitionSize(mib=3072))

    assert raised.value.status_code == 409
    assert not route.calls


@pytest.mark.asyncio
async def test_unreadable_partition_size_writes_nothing(mock_hmc):
    route = _routes(mock_hmc, _document())

    with pytest.raises(HMCError, match="lsvg failed"):
        await _extend(partition_size=_PartitionSize(error=HMCError("lsvg failed")))

    assert not route.calls


@pytest.mark.asyncio
async def test_missing_etag_writes_nothing(mock_hmc):
    _listed(mock_hmc, _document())
    mock_hmc.get(GROUP_PATH).mock(return_value=_response(_document(), etag=None))
    route = mock_hmc.post(GROUP_PATH)

    with pytest.raises(HMCError, match="no ETag"):
        await _extend()

    assert not route.calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "readback",
    [
        _grown(disk="1"),
        _document(disks=(("vd-A", "2"), ("vd-B", "129")), free="446.5"),
        _document(disks=(("vd-A", "2"),), free="446.5"),
    ],
    ids=["old size", "other disk changed", "other disk gone"],
)
async def test_readback_mismatch_may_have_been_applied(mock_hmc, readback):
    route = _routes(mock_hmc, _document(), readback)

    with pytest.raises(HMCError, match=MAYBE) as raised:
        await _extend()

    assert route.call_count == 1
    assert "Nothing was retried" in str(raised.value)


@pytest.mark.asyncio
async def test_repository_media_change_may_have_been_applied(mock_hmc):
    readback = _grown(repository="11").replace(">rw<", ">ro<")
    route = _routes(mock_hmc, _document(), readback)

    with pytest.raises(HMCError, match=MAYBE):
        await _resize()

    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [httpx.Response(503, text="busy"), httpx.ReadTimeout("slow")],
    ids=["5xx", "timeout"],
)
async def test_failed_post_may_have_been_applied(mock_hmc, failure):
    route = _routes(mock_hmc, _document(), post=[failure])

    with pytest.raises(HMCError, match=MAYBE) as raised:
        await _extend()

    assert route.call_count == 1
    assert "do not re-run until" in str(raised.value)


@pytest.mark.asyncio
async def test_failed_readback_may_have_been_applied(mock_hmc):
    _listed(mock_hmc, _document())
    mock_hmc.get(GROUP_PATH).mock(
        side_effect=[_response(_document()), httpx.Response(500, text="down")]
    )
    route = mock_hmc.post(GROUP_PATH).mock(return_value=_response(_grown(disk="2")))

    with pytest.raises(HMCError, match=MAYBE):
        await _extend()

    assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [412, 400])
async def test_refused_post_was_not_applied(mock_hmc, status):
    route = _routes(
        mock_hmc, _document(), post=[httpx.Response(status, text="refused")]
    )

    with pytest.raises(HMCError) as raised:
        await _extend()

    assert raised.value.status_code == status
    assert MAYBE not in str(raised.value)
    assert route.call_count == 1


#: ``lsvg <vg>`` as a VIOS printed it on a live run; the name and identifier are
#: synthetic, padded to keep the original columns.
LSVG = """\
VOLUME GROUP:       vg-R1                    VG IDENTIFIER:  0000000000000000000000000000000a
VG STATE:           active                   PP SIZE:        512 megabyte(s)
VG PERMISSION:      read/write               TOTAL PPs:      1117 (571904 megabytes)
MAX LVs:            1024                     FREE PPs:       897 (459264 megabytes)
LVs:                2                        USED PPs:       220 (112640 megabytes)
OPEN LVs:           2                        QUORUM:         2 (Enabled)
TOTAL PVs:          1                        VG DESCRIPTORS: 2
STALE PVs:          0                        STALE PPs:      0
ACTIVE PVs:         1                        AUTO ON:        yes
MAX PPs per VG:     1048576                  MAX PVs:        1024
LTG size (Dynamic): 1024 kilobyte(s)         AUTO SYNC:      no
HOT SPARE:          no                       BB POLICY:      relocatable
MIRROR POOL STRICT: off
PV RESTRICTION:     none                     INFINITE RETRY: no
DISK BLOCK SIZE:    512                      CRITICAL VG:    no
FS SYNC OPTION:     no                       CRITICAL PVs:   no
ENCRYPTION:         yes
"""
_PP_SIZE = "PP SIZE:        512 megabyte(s)"


def test_partition_size_parses_lsvg():
    assert partition_size_mib(LSVG) == 512


@pytest.mark.parametrize(
    "listing",
    [
        "",
        LSVG.replace(_PP_SIZE, ""),
        LSVG.replace(_PP_SIZE, "PP SIZE:        1 gigabyte(s)"),
        LSVG.replace(_PP_SIZE, "PP SIZE:        512 megabyte(s)x"),
        LSVG + "PP SIZE:        1024 megabyte(s)\n",
        LSVG + "PP SIZE:        1 gigabyte(s)\n",
    ],
    ids=["empty", "absent", "gigabytes", "suffixed", "ambiguous", "second-unit"],
)
def test_partition_size_refuses_unreadable_listing(listing):
    with pytest.raises(HMCError, match="partition size"):
        partition_size_mib(listing)


def test_lsvg_command_quotes_the_system_and_names_the_group():
    assert lsvg_command("sys R1", 3, "vg-R1") == (
        "viosvrcmd -m 'sys R1' --id 3 -c 'lsvg vg-R1'"
    )


@pytest.mark.parametrize(
    ("vios_id", "name"),
    [
        (3, "vd A"),
        (3, "vd;A"),
        (3, "a" * 16),
        (3, ""),
        (3, "-p"),
        (0, "vd-A"),
        (True, "vd-A"),
    ],
)
def test_lsvg_command_refuses_unsafe_input(vios_id, name):
    with pytest.raises(ValueError):
        lsvg_command("sys-R1", vios_id, name)
