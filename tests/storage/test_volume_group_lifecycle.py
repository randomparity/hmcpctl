"""Volume-group extend, reduce and delete (#1978, ADR 0379).

Client tests drive the REST writers through respx: extend and reduce are a
nested-document read-modify-write POST of the whole group, delete is a DELETE of
the group's own URL. Operation tests drive the guards and readback through a
fake client, and assert that no write follows a refusal.
"""

from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest
from conftest import make_config
from defusedxml import ElementTree as DET
from resource_uuid_cases import MIXED
from storage.volume_group_fixtures import feed, serialized

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCTransportError
from hmcpctl.operations.storage.volume_groups import (
    delete_volume_group,
    extend_volume_group,
    reduce_volume_group,
)
from hmcpctl.xmlutil import localname

VIOS = "11111111-1111-1111-1111-111111111111"
VG = "22222222-2222-2222-2222-222222222222"
OTHER_VG = "33333333-3333-3333-3333-333333333333"
VG_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}/VolumeGroup/{VG}"
VGS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}/VolumeGroup"
ETAG = '"etag-1"'


def _pv(name: str) -> str:
    return f"""
          <PhysicalVolume schemaVersion="V1_0">
            <Metadata><Atom/></Metadata>
            <UniqueDeviceID kb="ROR" kxe="false">UDID-{name}</UniqueDeviceID>
            <AvailableForUsage>false</AvailableForUsage>
            <VolumeName kb="CUR" kxe="false">{name}</VolumeName>
          </PhysicalVolume>"""


def _feed(*pvs: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>urn:uuid:{VG}</id>
    <content type="application/vnd.ibm.powervm.uom+xml; type=VolumeGroup">
      <VolumeGroup:VolumeGroup xmlns:VolumeGroup="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/" xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/" schemaVersion="V1_0">
        <Metadata><Atom><AtomID>{VG}</AtomID></Atom></Metadata>
        <FreeSpace kb="ROR" kxe="false">279</FreeSpace>
        <GroupCapacity kb="CUR" kxe="false">279</GroupCapacity>
        <GroupName kb="CUR" kxe="false">vg-R1</GroupName>
        <PhysicalVolumes kb="CUD" kxe="false" schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>{"".join(_pv(name) for name in pvs)}
        </PhysicalVolumes>
        <VirtualDisks kb="CUD" kxe="false" schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>
        </VirtualDisks>
      </VolumeGroup:VolumeGroup>
    </content>
  </entry>
</feed>"""


def _routes(mock_hmc, feed: str, *, etag: str | None = ETAG):
    mock_hmc.get(VG_PATH).mock(
        return_value=httpx.Response(
            200, text=feed, headers={"ETag": etag} if etag else {}
        )
    )
    return mock_hmc.post(VG_PATH).mock(return_value=httpx.Response(200, text=feed))


def _with_system(document: str, system: str) -> str:
    link = f'<AssociatedManagedSystem rel="related" href="/rest/api/uom/ManagedSystem/{system}"/>'
    return document.replace("<FreeSpace ", link + "<FreeSpace ")


def _vios_routes(mock_hmc, *, system=OTHER_VG, free_other=False):
    path = f"/rest/api/uom/VirtualIOServer/{VIOS}"
    vios = _mapping_feed().replace(OTHER_VG, system)
    if free_other:
        free = _pv("other").replace(
            "false</AvailableForUsage>",
            "true</AvailableForUsage><IsFibreChannelBacked>false</IsFibreChannelBacked>"
            "<IsISCSIBacked>false</IsISCSIBacked>",
        )
        vios = vios.replace(_pv("other"), free)
    mock_hmc.get(url__eq="https://hmc.test" + path).mock(
        return_value=httpx.Response(200, text=vios)
    )
    mock_hmc.get(f"/rest/api/uom/ManagedSystem/{system}/VirtualIOServer").mock(
        return_value=httpx.Response(200, text=vios)
    )
    mock_hmc.get(path + "?group=ViosSCSIMapping").mock(
        return_value=httpx.Response(200, text=vios)
    )


def _posted_members(route) -> list[str]:
    root = DET.fromstring(route.calls.last.request.content)
    return [el.text or "" for el in root.iter() if localname(el.tag) == "VolumeName"]


# Client writers ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_extend_appends_named_pvs(mock_hmc):
    route = _routes(mock_hmc, _feed("hdisk-R1"))

    async with HMCClient(make_config()) as hmc:
        await hmc._extend_volume_group(VIOS, VG, ["hdisk-R2", "hdisk-R3"])

    request = route.calls.last.request
    assert request.headers["If-Match"] == ETAG
    assert request.headers["Content-Type"].endswith("type=VolumeGroup")
    assert _posted_members(route) == ["hdisk-R1", "hdisk-R2", "hdisk-R3"]
    root = DET.fromstring(request.content)
    new = [el for el in root.iter() if localname(el.tag) == "PhysicalVolume"][-1]
    assert new.attrib == {"schemaVersion": "V1_0"}
    assert [localname(child.tag) for child in new] == ["Metadata", "VolumeName"]
    assert [localname(el.tag) for el in root.iter()].count("VirtualDisks") == 1


@pytest.mark.asyncio
async def test_reduce_removes_one_member(mock_hmc):
    route = _routes(mock_hmc, _feed("hdisk-R1", "hdisk-R2"))

    async with HMCClient(make_config()) as hmc:
        await hmc._reduce_volume_group(VIOS, VG, "hdisk-R1")

    assert route.calls.last.request.headers["If-Match"] == ETAG
    assert _posted_members(route) == ["hdisk-R2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("members", "requested", "status"),
    [
        (("hdisk-R1",), ["hdisk-R1"], 409),
        (("hdisk-R1",), ["hdisk-R2", "hdisk-R2"], 409),
        (("hdisk-R1",), [], 409),
    ],
)
async def test_extend_refuses_member_or_duplicate(mock_hmc, members, requested, status):
    route = _routes(mock_hmc, _feed(*members))

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError) as raised:
            await hmc._extend_volume_group(VIOS, VG, requested)

    assert raised.value.status_code == status
    assert not route.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("members", "target", "status", "text"),
    [
        (("hdisk-R1",), "hdisk-R1", 409, "last physical volume"),
        (("hdisk-R1", "hdisk-R2"), "hdisk-R9", 404, "expected exactly one"),
        (("hdisk-R1", "hdisk-R1"), "hdisk-R1", 409, "expected exactly one"),
    ],
)
async def test_reduce_refuses_last_or_absent(mock_hmc, members, target, status, text):
    route = _routes(mock_hmc, _feed(*members))

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match=text) as raised:
            await hmc._reduce_volume_group(VIOS, VG, target)

    assert raised.value.status_code == status
    assert not route.called


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "reduce"])
async def test_rmw_refuses_missing_etag(mock_hmc, operation):
    route = _routes(mock_hmc, _feed("hdisk-R1", "hdisk-R2"), etag=None)

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="no ETag"):
            if operation == "extend":
                await hmc._extend_volume_group(VIOS, VG, ["hdisk-R3"])
            else:
                await hmc._reduce_volume_group(VIOS, VG, "hdisk-R2")

    assert not route.called


@pytest.mark.asyncio
async def test_delete_sends_delete(mock_hmc):
    route = mock_hmc.delete(VG_PATH).mock(return_value=httpx.Response(204))
    post = mock_hmc.post(VG_PATH)

    async with HMCClient(make_config()) as hmc:
        await hmc._delete_volume_group(VIOS, VG)

    assert route.call_count == 1
    assert not post.called


@pytest.mark.asyncio
async def test_client_delete_5xx_reports_possible_side_effect(mock_hmc):
    _vios_routes(mock_hmc)
    group = _feed("hdisk-R1")
    listing = mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=group))
    mock_hmc.get(VG_PATH).mock(return_value=httpx.Response(200, text=group))
    mapping = _mapping_feed()
    mock_hmc.get(f"/rest/api/uom/VirtualIOServer/{VIOS}?group=ViosSCSIMapping").mock(
        return_value=httpx.Response(200, text=mapping)
    )
    delete = mock_hmc.delete(VG_PATH).mock(
        return_value=httpx.Response(500, text="temporary failure")
    )

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="may be partial"):
            await hmc.delete_volume_group(VIOS, VG, acknowledge_data_loss=True)

    assert listing.call_count == 2
    assert delete.call_count == 1


def _mapping_feed() -> str:
    return (
        _feed("hdisk-R1", "hdisk-R2", "member", "other")
        .replace("VolumeGroup", "VirtualIOServer")
        .replace(VG, VIOS)
        .replace(
            "<PhysicalVolumes ",
            f"<PartitionType>Virtual IO Server</PartitionType><PartitionUUID>{VIOS}</PartitionUUID><PartitionName>local-vios</PartitionName><AssociatedManagedSystem rel='related' href='/rest/api/uom/ManagedSystem/{OTHER_VG}'/><VirtualSCSIMappings/><PhysicalVolumes ",
        )
    )


# Guarded operations -----------------------------------------------------------


def _group(
    name: str = "vg-R1",
    pvs: tuple[str, ...] = ("hdisk-R1",),
    *,
    disks: tuple[str, ...] = (),
    repository: str | None = None,
    capacity: str | None = "279",
    free: str | None = "279",
    uuid: str = VG,
) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "GroupName": name,
        "PhysicalVolumes": {
            "PhysicalVolume": [
                {"VolumeName": pv, "UniqueDeviceID": f"UDID-{pv}"} for pv in pvs
            ]
        },
        "VirtualDisks": {"VirtualDisk": [{"DiskName": disk} for disk in disks]},
    }
    if capacity is not None:
        resource["GroupCapacity"] = capacity
    if free is not None:
        resource["FreeSpace"] = free
    if repository:
        resource["MediaRepositories"] = {
            "VirtualMediaRepository": {"RepositoryName": repository}
        }
    return {"UUID": uuid, "Resource": resource}


class FakeHMC:
    """Records writes; reads come from mutable state the writes update."""

    def __init__(
        self,
        group: dict[str, Any],
        *,
        vios_pvs: list[dict[str, str]] | None = None,
        others: list[dict[str, Any]] | None = None,
        mappings: list[dict[str, Any]] | None = None,
    ) -> None:
        self.group: dict[str, Any] | None = group
        self.vios_pvs = list(vios_pvs or [])
        existing = {pv["VolumeName"] for pv in self.vios_pvs}
        for pv in (
            group["Resource"].get("PhysicalVolumes", {}).get("PhysicalVolume", [])
        ):
            if pv["VolumeName"] not in existing:
                self.vios_pvs.append(
                    {**copy.deepcopy(pv), "AvailableForUsage": "false"}
                )
        self.others = others or []
        for group_row in self.others:
            for pv in (
                group_row["Resource"]
                .get("PhysicalVolumes", {})
                .get("PhysicalVolume", [])
            ):
                if pv["VolumeName"] not in {p["VolumeName"] for p in self.vios_pvs}:
                    self.vios_pvs.append(
                        {**copy.deepcopy(pv), "AvailableForUsage": "false"}
                    )
        self.mappings = mappings or []
        self.writes: list[tuple[str, Any]] = []
        self.write_error: Exception | None = None
        self.apply_write = True
        self.after_write: dict[str, Any] | None = None
        self.read_error: Exception | None = None

    async def _guarded_groups(self, vios_uuid):
        assert vios_uuid == VIOS
        return ([self.group] if self.group else []) + self.others

    async def _guarded_group(self, vios_uuid, vg_uuid):
        if self.writes and self.read_error:
            raise self.read_error
        return copy.deepcopy(self.group) if vg_uuid == VG else None

    async def _guarded_peers(self, system_uuid):
        return [await self._guarded_vios(VIOS)]

    async def _guarded_vios(self, vios_uuid):
        return {
            "UUID": VIOS,
            "Resource": {
                "PartitionType": "Virtual IO Server",
                "PartitionName": "local-vios",
                "PartitionUUID": VIOS,
                "AssociatedManagedSystem": {
                    "href": f"/rest/api/uom/ManagedSystem/{OTHER_VG}"
                },
                "PhysicalVolumes": {"PhysicalVolume": self.vios_pvs},
            },
        }

    async def _guarded_mapping_view(self, vios_uuid, expected):
        return {
            "Resource": {"VirtualSCSIMappings": {"VirtualSCSIMapping": self.mappings}}
        }

    def _members(self) -> list[dict[str, str]]:
        assert self.group is not None
        return self.group["Resource"]["PhysicalVolumes"]["PhysicalVolume"]

    async def _write(self, kind, payload, apply):
        self.writes.append((kind, payload))
        if self.apply_write:
            apply()
        if self.after_write is not None:
            self.group = self.after_write
        if self.write_error:
            raise self.write_error

    async def _extend_volume_group(self, vios_uuid, vg_uuid, names, *, expected):
        await self._write(
            "extend",
            names,
            lambda: self._members().extend(
                {
                    "VolumeName": n,
                    "UniqueDeviceID": next(
                        pv["UniqueDeviceID"]
                        for pv in self.vios_pvs
                        if pv["VolumeName"] == n
                    ),
                }
                for n in names
            ),
        )

    async def _reduce_volume_group(self, vios_uuid, vg_uuid, name, *, expected):
        def apply():
            members = self._members()
            members[:] = [pv for pv in members if pv["VolumeName"] != name]

        await self._write("reduce", name, apply)

    async def _delete_volume_group(self, vios_uuid, vg_uuid):
        await self._write("delete", vg_uuid, lambda: setattr(self, "group", None))


def _mapped(name: str, identity: str | None = None) -> dict[str, Any]:
    return {
        "ServerAdapter": {"AdapterName": "vhost1", "BackingDeviceName": name},
        "Storage": {
            "PhysicalVolume": {
                "VolumeName": name,
                "UniqueDeviceID": identity or f"UDID-{name}",
            }
        },
        "TargetDevice": {"PhysicalVolumeVirtualTargetDevice": {"TargetName": "target"}},
    }


def _free(name: str, available: str = "true") -> dict[str, str]:
    return {
        "VolumeName": name,
        "AvailableForUsage": available,
        "IsFibreChannelBacked": "false",
        "IsISCSIBacked": "false",
        "UniqueDeviceID": f"UDID-{name}",
    }


@pytest.mark.asyncio
async def test_extend_ok():
    hmc = FakeHMC(_group(), vios_pvs=[_free("hdisk-R1", "false"), _free("hdisk-R2")])

    result = await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])

    assert hmc.writes == [("extend", ["hdisk-R2"])]
    members = result.raw["Resource"]["PhysicalVolumes"]["PhysicalVolume"]
    assert [pv["VolumeName"] for pv in members] == ["hdisk-R1", "hdisk-R2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vios_pvs", "others", "mappings", "reason"),
    [
        ([_free("hdisk-R2", "false")], [], [], "does not report.*available"),
        ([], [], [], "does not list"),
        ([_free("hdisk-R2"), _free("hdisk-R2")], [], [], "duplicate PhysicalVolume"),
        (
            [_free("hdisk-R2")],
            [_group("vg-R2", ("hdisk-R2",), uuid=OTHER_VG)],
            [],
            "another volume group",
        ),
        (
            [_free("hdisk-R2")],
            [],
            [_mapped("hdisk-R2")],
            "virtual SCSI mapping",
        ),
    ],
)
async def test_extend_refuses_unavailable_grouped_or_mapped_pv(
    vios_pvs, others, mappings, reason
):
    hmc = FakeHMC(_group(), vios_pvs=vios_pvs, others=others, mappings=mappings)

    with pytest.raises((ValueError, HMCError), match=reason):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])

    assert hmc.writes == []


@pytest.mark.asyncio
async def test_extend_refuses_existing_member_by_name():
    hmc = FakeHMC(_group(), vios_pvs=[_free("hdisk-R1")])

    with pytest.raises(ValueError, match="already a member of 'vg-R1'"):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R1"])

    assert hmc.writes == []


@pytest.mark.asyncio
async def test_operations_refuse_rootvg():
    for call in (
        lambda hmc: extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"]),
        lambda hmc: reduce_volume_group(hmc, VIOS, VG, "hdisk-R1"),
        lambda hmc: delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True),
        lambda hmc: delete_volume_group(hmc, VIOS, VG),
    ):
        hmc = FakeHMC(
            _group("rootvg", ("hdisk-R1", "hdisk-R3")), vios_pvs=[_free("hdisk-R2")]
        )
        with pytest.raises(ValueError, match="rootvg"):
            await call(hmc)
        assert hmc.writes == []


@pytest.mark.asyncio
async def test_reduce_ok():
    hmc = FakeHMC(_group(pvs=("hdisk-R1", "hdisk-R2")))

    result = await reduce_volume_group(hmc, VIOS, VG, "hdisk-R2")

    assert hmc.writes == [("reduce", "hdisk-R2")]
    members = result.raw["Resource"]["PhysicalVolumes"]["PhysicalVolume"]
    assert [pv["VolumeName"] for pv in members] == ["hdisk-R1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("group", "text"),
    [
        (_group(pvs=("hdisk-R1", "hdisk-R2"), disks=("vd-1",)), "virtual disks"),
        (_group(pvs=("hdisk-R1", "hdisk-R2"), repository="VMLibrary"), "repository"),
        (_group(pvs=("hdisk-R1", "hdisk-R2"), free="241"), "38 GiB allocated"),
    ],
)
async def test_reduce_and_delete_refuse_nonempty_group(group, text):
    for call in (
        lambda hmc: reduce_volume_group(hmc, VIOS, VG, "hdisk-R2"),
        lambda hmc: delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True),
    ):
        hmc = FakeHMC(copy.deepcopy(group))
        with pytest.raises(ValueError, match=text):
            await call(hmc)
        assert hmc.writes == []


@pytest.mark.asyncio
async def test_group_reporting_free_above_capacity_refuses_delete():
    hmc = FakeHMC(_group(free="280"))
    with pytest.raises(HMCError, match="inconsistent"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert hmc.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["capacity", "free"])
async def test_guard_fails_closed_on_missing_capacity(missing):
    hmc = FakeHMC(_group(**{missing: None}))

    with pytest.raises(HMCError, match="refusing to guess"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    assert hmc.writes == []


@pytest.mark.asyncio
async def test_guard_fails_closed_on_unnamed_disk():
    group = _group()
    group["Resource"]["VirtualDisks"] = {"VirtualDisk": {"DiskCapacity": "1"}}
    hmc = FakeHMC(group)

    with pytest.raises(HMCError, match="no readable DiskName"):
        await reduce_volume_group(hmc, VIOS, VG, "hdisk-R1")

    assert hmc.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("consent", [False, None, "yes"])
async def test_delete_requires_acknowledgement(consent):
    hmc = FakeHMC(_group())

    with pytest.raises(ValueError, match="acknowledge_data_loss"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=consent)

    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_refuses_mapped_member_pv():
    mapping = _mapped("hdisk-R1")
    hmc = FakeHMC(_group(), mappings=[mapping])

    with pytest.raises(ValueError, match="back virtual SCSI mappings"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_ok():
    hmc = FakeHMC(_group())

    result = await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    assert hmc.writes == [("delete", VG)]
    assert result.raw is None


@pytest.mark.asyncio
async def test_extend_readback_mismatch_reports_partial():
    hmc = FakeHMC(_group(), vios_pvs=[_free("hdisk-R2"), _free("hdisk-R3")])
    hmc.apply_write = False
    hmc.after_write = _group(pvs=("hdisk-R1", "hdisk-R2"))

    with pytest.raises(HMCError, match="may be partial"):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2", "hdisk-R3"])


@pytest.mark.asyncio
async def test_reduce_readback_changed_disks_reports_partial():
    hmc = FakeHMC(_group(pvs=("hdisk-R1", "hdisk-R2")))
    hmc.apply_write = False
    hmc.after_write = _group(pvs=("hdisk-R1",), disks=("vd-x",))

    with pytest.raises(HMCError, match="disks and repositories unchanged"):
        await reduce_volume_group(hmc, VIOS, VG, "hdisk-R2")


@pytest.mark.asyncio
async def test_delete_readback_still_listed_reports_partial():
    hmc = FakeHMC(_group())
    hmc.apply_write = False

    with pytest.raises(HMCError, match="still listed"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)


@pytest.mark.asyncio
async def test_write_timeout_reports_partial_with_readback():
    hmc = FakeHMC(_group(), vios_pvs=[_free("hdisk-R2")])
    hmc.write_error = HMCTransportError("timed out")

    with pytest.raises(
        HMCError, match="timed out.*readback shows physical volumes"
    ) as raised:
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])

    assert "hdisk-R2" in str(raised.value)
    assert "may be partial" in str(raised.value)


@pytest.mark.asyncio
async def test_write_4xx_reports_partial_with_readback():
    hmc = FakeHMC(_group())
    hmc.apply_write = False
    hmc.write_error = HMCError("DELETE failed", 409, "<HSCL/>")

    with pytest.raises(HMCError, match="the group still listed") as raised:
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_write_412_propagates_unchanged():
    hmc = FakeHMC(_group(pvs=("hdisk-R1", "hdisk-R2")))
    hmc.apply_write = False
    hmc.write_error = HMCError("changed since read", 412)

    with pytest.raises(HMCError) as raised:
        await reduce_volume_group(hmc, VIOS, VG, "hdisk-R2")

    assert "may be partial" not in str(raised.value)
    assert raised.value.status_code == 412


@pytest.mark.asyncio
async def test_readback_failure_reports_unverified():
    hmc = FakeHMC(_group(pvs=("hdisk-R1", "hdisk-R2")))
    hmc.read_error = HMCTransportError("connection reset")

    with pytest.raises(HMCError, match="state unverified"):
        await reduce_volume_group(hmc, VIOS, VG, "hdisk-R2")


@pytest.mark.asyncio
async def test_failed_write_with_failed_readback_reports_unverified():
    hmc = FakeHMC(_group(), vios_pvs=[_free("hdisk-R2")])
    hmc.write_error = HMCTransportError("timed out")
    hmc.read_error = HMCTransportError("connection reset")

    with pytest.raises(HMCError, match="state unverified"):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("collection", ["VirtualDisks", "MediaRepositories"])
async def test_extend_readback_detects_same_named_child_changes(collection, failed):
    before = _group(disks=("disk-A",), repository="repo-A")
    after = copy.deepcopy(before)
    after["Resource"]["PhysicalVolumes"]["PhysicalVolume"].append(
        {"VolumeName": "hdisk-R2", "UniqueDeviceID": "UDID-hdisk-R2"}
    )
    if collection == "VirtualDisks":
        after["Resource"]["VirtualDisks"]["VirtualDisk"][0]["DiskCapacity"] = "20"
    else:
        after["Resource"]["MediaRepositories"]["VirtualMediaRepository"][
            "RepositorySize"
        ] = "10"
    hmc = FakeHMC(before, vios_pvs=[_free("hdisk-R2")])
    hmc.after_write = after
    if failed:
        hmc.write_error = HMCTransportError("interrupted")
    explanation = (
        "changed virtual disks.*disk-A"
        if collection == "VirtualDisks"
        else "changed repositories.*repo-A"
    )
    with pytest.raises(HMCError, match=explanation):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["mismatched UUID", "wrong name", "missing members"])
async def test_delete_requires_matching_identified_detail(change, monkeypatch):
    hmc = FakeHMC(_group())
    detail = _group()
    if change == "mismatched UUID":
        detail["UUID"] = OTHER_VG
    elif change == "wrong name":
        detail["Resource"]["GroupName"] = "different"
    else:
        del detail["Resource"]["PhysicalVolumes"]

    async def get_detail(vios, group):
        return detail

    monkeypatch.setattr(hmc, "_guarded_group", get_detail)
    with pytest.raises(HMCError):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_extend_rejects_incomplete_neighbor_membership():
    neighbor = _group("neighbor", uuid=OTHER_VG)
    del neighbor["Resource"]["PhysicalVolumes"]
    hmc = FakeHMC(_group(), others=[neighbor], vios_pvs=[_free("hdisk-R2")])
    with pytest.raises(HMCError, match="incomplete physical-volume"):
        await extend_volume_group(hmc, VIOS, VG, ["hdisk-R2"])
    assert not hmc.writes


@pytest.mark.asyncio
async def test_delete_rejects_unnamed_physical_backing():
    mapping = _mapped("member")
    del mapping["Storage"]["PhysicalVolume"]["VolumeName"]
    hmc = FakeHMC(_group(), mappings=[mapping])
    with pytest.raises(HMCError, match="conflicting backing identities"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert not hmc.writes


@pytest.mark.asyncio
async def test_membership_uses_final_identified_etagged_document(mock_hmc):
    _vios_routes(mock_hmc)
    feed = _feed("hdisk-R1", "hdisk-R2")
    changed = feed.replace(">279</FreeSpace>", ">178</FreeSpace>")
    mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=feed))
    mock_hmc.get(VG_PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed),
            httpx.Response(200, text=changed, headers={"ETag": ETAG}),
        ]
    )
    route = mock_hmc.post(VG_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(ValueError, match="changed since its safety checks"):
            await reduce_volume_group(hmc, VIOS, VG, "hdisk-R1")
    assert not route.called


@pytest.mark.asyncio
async def test_delete_readback_requires_identifiable_complete_inventory(monkeypatch):
    hmc = FakeHMC(_group())

    async def list_groups(vios):
        return [{"Resource": {"GroupName": "unknown"}}] if hmc.writes else [_group()]

    monkeypatch.setattr(hmc, "_guarded_groups", list_groups)
    with pytest.raises(HMCError, match="state unverified"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)


@pytest.mark.asyncio
async def test_mapping_read_requires_grouped_vios_response(mock_hmc):
    path = f"/rest/api/uom/VirtualIOServer/{VIOS}?group=ViosSCSIMapping"
    raw = _mapping_feed().replace("<VirtualSCSIMappings/>", "")
    mock_hmc.get(path).mock(return_value=httpx.Response(200, text=raw))
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="mapping collection"):
            await hmc._guarded_mapping_view(VIOS)


@pytest.mark.asyncio
async def test_guarded_client_rejects_contradictory_collection(mock_hmc):
    _vios_routes(mock_hmc)
    occupied = _feed("member").replace(">279</FreeSpace>", ">169</FreeSpace>")
    mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=occupied))
    mock_hmc.get(VG_PATH).mock(return_value=httpx.Response(200, text=_feed("member")))
    deletion = mock_hmc.delete(VG_PATH)

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="listing and detail disagree"):
            await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    assert not deletion.called


@pytest.mark.asyncio
async def test_client_requires_delete_consent(mock_hmc):
    _vios_routes(mock_hmc)
    group = _feed("member")
    mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=group))
    mock_hmc.get(VG_PATH).mock(return_value=httpx.Response(200, text=group))
    deletion = mock_hmc.delete(VG_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(ValueError, match="acknowledge_data_loss=True"):
            await hmc.delete_volume_group(VIOS, VG)
    assert not deletion.called


@pytest.mark.asyncio
async def test_client_rejects_ambiguous_post_document(mock_hmc):
    _vios_routes(mock_hmc)
    original = _feed("member", "other")
    start = original.index("<content")
    end = original.index("</content>") + len("</content>")
    repeated = original[:end] + original[start:end] + original[end:]
    mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=original))
    mock_hmc.get(VG_PATH).mock(
        side_effect=[
            httpx.Response(200, text=original),
            httpx.Response(200, text=repeated, headers={"ETag": ETAG}),
        ]
    )
    post = mock_hmc.post(VG_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="ambiguous content"):
            await hmc.reduce_volume_group(VIOS, VG, "other")
    assert not post.called


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "reduce"])
@pytest.mark.parametrize("phase", ["final", "readback", "appears", "disappears"])
async def test_membership_checks_system_at_each_read(mock_hmc, operation, phase):
    extending = operation == "extend"
    _vios_routes(mock_hmc, system=MIXED, free_other=extending)
    before, after = _feed("member"), _feed("member", "other")
    if not extending:
        before, after = after, before
    detail = _with_system(before, MIXED.upper()) if phase == "disappears" else before
    final = before
    if phase == "final":
        final = _with_system(before, OTHER_VG)
    elif phase == "appears":
        final = _with_system(before, MIXED.lower())
    if phase == "readback":
        after = _with_system(after, OTHER_VG)
    mock_hmc.get(VGS_PATH).respond(200, text=before)
    reads = mock_hmc.get(VG_PATH).mock(
        side_effect=[
            httpx.Response(200, text=detail),
            httpx.Response(200, text=final, headers={"ETag": ETAG}),
            httpx.Response(200, text=after),
        ]
    )
    post = mock_hmc.post(VG_PATH).respond(200, text=after)
    async with HMCClient(make_config()) as hmc:
        change = (
            hmc.extend_volume_group(VIOS, VG, ["other"])
            if extending
            else hmc.reduce_volume_group(VIOS, VG, "other")
        )
        if phase == "final":
            with pytest.raises(HMCError, match="Conflicting VolumeGroup parent"):
                await change
            assert reads.call_count == 2
            assert not post.called
            return
        if phase == "readback":
            with pytest.raises(
                HMCError,
                match="unverified after the write.*Conflicting VolumeGroup parent",
            ):
                await change
        else:
            await change
    assert post.call_count == 1
    assert reads.call_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("malformation", ["physical target", "claimed adapter"])
async def test_delete_refuses_incomplete_backing(malformation):
    row: dict[str, Any] = {"ServerAdapter": {"AdapterName": "vhost01"}}
    if malformation == "physical target":
        row["TargetDevice"] = {
            "PhysicalVolumeVirtualTargetDevice": {"TargetName": "test"}
        }
    else:
        row["ServerAdapter"]["BackingDeviceName"] = "hdisk-R1"
    hmc = FakeHMC(_group(), mappings=[row])
    with pytest.raises(HMCError, match="backing storage"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert not hmc.writes


@pytest.mark.asyncio
async def test_grouped_mapping_rejects_disagreeing_vios_ids(mock_hmc):
    raw = _mapping_feed().replace(
        f"<PartitionUUID>{VIOS}</PartitionUUID>",
        f"<PartitionUUID>{OTHER_VG}</PartitionUUID>",
    )
    mock_hmc.get(f"/rest/api/uom/VirtualIOServer/{VIOS}?group=ViosSCSIMapping").mock(
        return_value=httpx.Response(200, text=raw)
    )
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="conflicting identity"):
            await hmc._guarded_mapping_view(VIOS)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["child link", "missing collection"])
async def test_client_detects_unverified_children_after_reduce(mock_hmc, change):
    _vios_routes(mock_hmc)
    before = _feed("member", "other")
    after = _feed("member")
    if change == "child link":
        after = after.replace(
            "<VirtualDisks ", '<MediaRepositories href="/other"/><VirtualDisks '
        )
    else:
        start = after.index("<VirtualDisks ")
        after = (
            after[:start]
            + after[after.index("</VirtualDisks>") + len("</VirtualDisks>") :]
        )
    mock_hmc.get(VGS_PATH).mock(return_value=httpx.Response(200, text=before))
    mock_hmc.get(VG_PATH).mock(
        side_effect=[
            httpx.Response(200, text=before),
            httpx.Response(200, text=before, headers={"ETag": ETAG}),
            httpx.Response(200, text=after),
        ]
    )
    post = mock_hmc.post(VG_PATH).mock(return_value=httpx.Response(200, text=before))
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="unverified|may be partial"):
            await hmc.reduce_volume_group(VIOS, VG, "other")
    assert post.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing survivor", "conflicting inner UUID"])
async def test_delete_requires_consistent_survivor_inventory(monkeypatch, change):
    survivor = _group("other", ("different",), uuid=OTHER_VG)
    hmc = FakeHMC(_group(), others=[survivor])

    async def listing(vios):
        if not hmc.writes:
            return [_group(), survivor]
        if change == "missing survivor":
            return []
        row = copy.deepcopy(survivor)
        row["Resource"]["Metadata"] = {"Atom": {"AtomID": VG}}
        return [row]

    monkeypatch.setattr(hmc, "_guarded_groups", listing)
    with pytest.raises(HMCError, match="state unverified"):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert hmc.writes == [("delete", VG)]


@pytest.mark.asyncio
@pytest.mark.parametrize("write_fails", [False, True])
async def test_post_write_pin_error_preserves_phase_and_exception(write_fails):
    hmc = FakeHMC(_group(pvs=("primary", "extra")))
    hmc.read_error = HMCTLSFingerprintError("pin mismatch")
    if write_fails:
        hmc.write_error = HMCTransportError("reply interrupted")
    with pytest.raises(
        HMCTLSFingerprintError, match="state unverified after the write"
    ) as raised:
        await reduce_volume_group(hmc, VIOS, VG, "extra")
    assert "pin mismatch" in str(raised.value)
    assert ("reply interrupted" in str(raised.value)) == write_fails
    assert len(hmc.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [[], ["same", "same"]])
async def test_client_refuses_invalid_names_before_io(mock_hmc, names):
    listing = mock_hmc.get(VGS_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(ValueError, match="distinct physical volume names"):
            await hmc.extend_volume_group(VIOS, VG, names)
    assert not listing.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "peer_status",
    [
        "available",
        "occupied",
        "missing inventory",
        "mapped",
        "hidden group",
        "wrong group system",
        "hidden mapping",
        "unrelated name",
        "consistent projection",
        "renamed peer disk",
        "changed peer identity",
    ],
)
async def test_san_extend_verifies_same_device_across_vios(monkeypatch, peer_status):
    system = "44444444-4444-4444-4444-444444444444"
    local_disk = {
        **_free("local"),
        "IsFibreChannelBacked": "true",
        "UniqueDeviceID": "shared",
    }
    peer_disk = {
        **local_disk,
        "VolumeName": "peer",
        "AvailableForUsage": "false" if peer_status == "occupied" else "true",
    }
    local = {
        "UUID": VIOS,
        "Resource": {
            "PartitionType": "Virtual IO Server",
            "PartitionName": "local-vios",
            "PartitionUUID": VIOS,
            "AssociatedManagedSystem": {
                "href": f"/rest/api/uom/ManagedSystem/{system}"
            },
            "PhysicalVolumes": {
                "PhysicalVolume": [local_disk, _free("hdisk-R1", "false")]
            },
        },
    }
    peer = {
        "UUID": OTHER_VG,
        "Resource": {}
        if peer_status == "missing inventory"
        else {"PhysicalVolumes": {"PhysicalVolume": peer_disk}},
    }
    if peer_status in ("hidden group", "hidden mapping", "unrelated name"):
        peer["Resource"]["PhysicalVolumes"] = {"PhysicalVolume": _free("other-pv")}
    if peer_status == "wrong group system":
        peer["Resource"]["PhysicalVolumes"] = {
            "PhysicalVolume": _free("other-pv", "false")
        }
    peer["Resource"]["PartitionUUID"] = OTHER_VG
    peer["Resource"]["PartitionType"] = "Virtual IO Server"
    peer["Resource"]["PartitionName"] = "peer-vios"
    peer["Resource"]["AssociatedManagedSystem"] = local["Resource"][
        "AssociatedManagedSystem"
    ]
    hmc = FakeHMC(_group(), vios_pvs=[local_disk])

    async def _guarded_vios(uuid):
        return local

    async def _guarded_peers(uuid):
        assert uuid == system
        return [local, peer]

    async def groups(uuid):
        if uuid == VIOS:
            return [hmc.group]
        if peer_status == "wrong group system":
            group = _group(pvs=("other-pv",))
            group["Resource"]["AssociatedManagedSystem"] = {
                "href": f"/rest/api/uom/ManagedSystem/{MIXED}"
            }
            return [group]
        if peer_status == "hidden group":
            group = _group(pvs=("hidden-member",))
            group["Resource"]["PhysicalVolumes"]["PhysicalVolume"][0][
                "UniqueDeviceID"
            ] = "shared"
            return [group]
        return []

    async def mappings(uuid, expected):
        if uuid == OTHER_VG and peer_status == "mapped":
            return [_mapped("peer", "shared")]
        if uuid == OTHER_VG and peer_status == "hidden mapping":
            return [_mapped("hidden-mapping", "shared")]
        if uuid == OTHER_VG and peer_status == "unrelated name":
            return [_mapped("local", "different-identity")]
        return []

    monkeypatch.setattr(hmc, "_guarded_vios", _guarded_vios)
    monkeypatch.setattr(hmc, "_guarded_peers", _guarded_peers, raising=False)
    monkeypatch.setattr(hmc, "_guarded_groups", groups)

    async def projection(uuid, expected):
        resource = {
            "VirtualSCSIMappings": {
                "VirtualSCSIMapping": await mappings(uuid, expected)
            }
        }
        if uuid == OTHER_VG and peer_status in (
            "consistent projection",
            "renamed peer disk",
            "changed peer identity",
        ):
            observed = peer_disk.copy()
            if peer_status == "changed peer identity":
                observed["UniqueDeviceID"] = "different"
            elif peer_status == "renamed peer disk":
                observed["VolumeName"] = "another-name"
            resource["PhysicalVolumes"] = {"PhysicalVolume": observed}
        return {"Resource": resource}

    monkeypatch.setattr(hmc, "_guarded_mapping_view", projection)
    if peer_status in ("available", "unrelated name", "consistent projection"):
        await extend_volume_group(hmc, VIOS, VG, ["local"])
        assert hmc.writes == [("extend", ["local"])]
    else:
        with pytest.raises(HMCError):
            await extend_volume_group(hmc, VIOS, VG, ["local"])
        assert not hmc.writes


@pytest.mark.parametrize("count", [64, 65])
def test_mcp_extend_caps_before_client(monkeypatch, count):
    from hmcpctl.server_tools.storage import resources

    calls = []
    monkeypatch.setattr(resources, "with_client", lambda *a, **kw: calls.append(True))
    names = [f"hdisk{i}" for i in range(count)]
    if count == 64:
        resources.hmc_extend_volume_group(VIOS, VG, names)
    else:
        with pytest.raises(ValueError, match="up to 64"):
            resources.hmc_extend_volume_group(VIOS, VG, names)
    assert len(calls) == (count == 64)


@pytest.mark.asyncio
@pytest.mark.parametrize("names", [["hdisk"] * 65, ["x" * 257]])
async def test_client_oversize_input_precedes_inventory(mock_hmc, names):
    request = mock_hmc.get(f"/rest/api/uom/VirtualIOServer/{VIOS}")
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(ValueError, match="64|256"):
            await hmc.extend_volume_group(VIOS, VG, names)
    assert not request.called


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_reduce_readback_must_remain_empty(failed):
    hmc = FakeHMC(_group(pvs=("primary", "extra")))
    hmc.after_write = _group(pvs=("primary",), free="200")
    if failed:
        hmc.write_error = HMCTransportError("interrupted")
    with pytest.raises(HMCError, match="free 200 of 279 GiB"):
        await reduce_volume_group(hmc, VIOS, VG, "extra")
    assert len(hmc.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "reduce"])
@pytest.mark.parametrize("header", ["Content-Range", "Link"])
async def test_membership_document_rejects_partial_transport(
    mock_hmc, operation, header
):
    feed = _feed("primary", "extra")
    mock_hmc.get(VG_PATH).mock(
        return_value=httpx.Response(
            200, text=feed, headers={"ETag": ETAG, header: "partial"}
        )
    )
    write = mock_hmc.post(VG_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="incomplete"):
            if operation == "extend":
                await hmc._extend_volume_group(VIOS, VG, ["new"])
            else:
                await hmc._reduce_volume_group(VIOS, VG, "extra")
    assert not write.called


@pytest.mark.asyncio
async def test_extend_writes_only_authorized_names(monkeypatch):
    original = ["allowed"]
    hmc = FakeHMC(_group(), vios_pvs=[_free("allowed"), _free("other")])
    get = hmc._guarded_vios

    async def change_caller_names(uuid):
        original[:] = ["other"]
        return await get(uuid)

    monkeypatch.setattr(hmc, "_guarded_vios", change_caller_names)
    await extend_volume_group(hmc, VIOS, VG, original)
    assert hmc.writes == [("extend", ["allowed"])]


@pytest.mark.asyncio
async def test_registered_mcp_bounds_list_before_items():
    from fastmcp.exceptions import ValidationError
    from fastmcp.tools import FunctionTool

    from hmcpctl.server_tools.storage.resources import hmc_extend_volume_group

    tool = FunctionTool.from_function(hmc_extend_volume_group)
    schema = tool.parameters["properties"]["physical_volumes"]
    assert (schema["minItems"], schema["maxItems"], schema["items"]["maxLength"]) == (
        1,
        64,
        256,
    )
    with pytest.raises(ValidationError, match="up to 64"):
        await tool.run(
            {"vios_name_or_uuid": VIOS, "vg": VG, "physical_volumes": [None] * 65}
        )


@pytest.mark.parametrize(
    ("system", "expected"), [("", None), ("  ", None), (" scoped ", "scoped")]
)
def test_optional_storage_system_is_bounded_before_normalization(system, expected):
    from hmcpctl.documents.storage import checked_storage_system

    assert checked_storage_system(system) == expected
    with pytest.raises(ValueError, match="256"):
        checked_storage_system(" " * 257)


@pytest.mark.parametrize(
    ("command", "arguments"),
    [
        ("extend-vg", ["--pv", "same", "--pv", "same"]),
        ("reduce-vg", ["--pv", " "]),
        ("delete-vg", ["--system", "x" * 257]),
    ],
)
def test_invalid_cli_inputs_are_usage_errors_before_confirmation(
    monkeypatch, command, arguments
):
    from typer.testing import CliRunner

    from hmcpctl.cli import app
    from hmcpctl.cli_commands.storage import resources

    def unexpected(*args, **kwargs):
        pytest.fail("invalid arguments reached confirmation or HMC")

    monkeypatch.setattr(resources, "with_client", unexpected)
    monkeypatch.setattr(resources, "_confirm_storage", unexpected)
    result = CliRunner().invoke(app, ["storage", command, VIOS, "--vg", VG, *arguments])
    assert result.exit_code == 2
    assert "Invalid value" in result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reduce", "delete"])
@pytest.mark.parametrize(
    "claim",
    [
        "physical mapping",
        "conflicting mapping",
        "peer group",
        "occupied path",
        "free alias",
    ],
)
async def test_destructive_member_ownership_on_another_vios(
    monkeypatch, operation, claim
):
    hmc = FakeHMC(_group(pvs=("primary", "extra")))
    other = "44444444-4444-4444-4444-444444444444"
    local = await hmc._guarded_vios(VIOS)
    peer = copy.deepcopy(local)
    peer["UUID"] = peer["Resource"]["PartitionUUID"] = other
    peer["Resource"]["PartitionName"] = "other-vios"
    peer_disk = {
        **_free(
            "alias", "false" if claim in ("occupied path", "peer group") else "true"
        ),
        "UniqueDeviceID": "UDID-extra",
    }
    peer["Resource"]["PhysicalVolumes"] = {"PhysicalVolume": [peer_disk]}
    if claim == "physical mapping":
        peer["Resource"]["PhysicalVolumes"] = {"PhysicalVolume": []}
        peer["Resource"]["VirtualSCSIMappings"] = {
            "VirtualSCSIMapping": _mapped("alias", "UDID-extra")
        }
    if claim == "conflicting mapping":
        peer["Resource"]["VirtualSCSIMappings"] = {
            "VirtualSCSIMapping": _mapped("alias", "conflicting-device")
        }
    peer_group = _group("peer-root", ("alias",), uuid=OTHER_VG)
    peer_group["Resource"]["PhysicalVolumes"]["PhysicalVolume"][0]["UniqueDeviceID"] = (
        "UDID-extra"
    )

    async def peers(system):
        return [local, peer]

    async def groups(uuid):
        if uuid == VIOS:
            return [hmc.group] if hmc.group is not None else []
        return [peer_group] if claim == "peer group" else []

    monkeypatch.setattr(hmc, "_guarded_peers", peers)
    monkeypatch.setattr(hmc, "_guarded_groups", groups)

    async def run():
        if operation == "reduce":
            return await reduce_volume_group(hmc, VIOS, VG, "extra")
        return await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)

    if claim == "free alias":
        await run()
        assert len(hmc.writes) == 1
    else:
        with pytest.raises(HMCError):
            await run()
        assert not hmc.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claim",
    [
        "embedded mapping",
        "neighbor aliases",
        "unattributed repository",
        "unattributed virtual disk",
        "unattributed optical medium",
    ],
)
async def test_local_positive_claims_disagree_with_empty_group(monkeypatch, claim):
    hmc = FakeHMC(_group())
    view = await hmc._guarded_vios(VIOS)
    resource = view["Resource"]
    if claim == "neighbor aliases":
        resource["PhysicalVolumes"]["PhysicalVolume"].append(
            {**_free("alias"), "UniqueDeviceID": "UDID-hdisk-R1"}
        )
    elif claim == "unattributed repository":
        resource["MediaRepositories"] = {
            "VirtualMediaRepository": {
                "RepositoryName": "VMLibrary",
                "RepositorySize": "15",
            }
        }
    else:
        mapping = _mapped("hdisk-R1")
        if claim == "unattributed virtual disk":
            mapping["Storage"] = {"VirtualDisk": {"DiskName": "hdisk-R1"}}
            mapping["TargetDevice"] = {
                "LogicalVolumeVirtualTargetDevice": {"TargetName": "vtscsi0"}
            }
        elif claim == "unattributed optical medium":
            mapping["Storage"] = {"VirtualOpticalMedia": {"MediaName": "hdisk-R1"}}
            mapping["TargetDevice"] = {
                "VirtualOpticalTargetDevice": {"TargetName": "vtopt0"}
            }
        resource["VirtualSCSIMappings"] = {"VirtualSCSIMapping": mapping}

    async def detail(_):
        return view

    monkeypatch.setattr(hmc, "_guarded_vios", detail)
    with pytest.raises((HMCError, ValueError)):
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert not hmc.writes


@pytest.mark.asyncio
async def test_peer_inspection_budget_precedes_per_peer_reads(monkeypatch):
    hmc = FakeHMC(_group(), vios_pvs=[_free("candidate")])
    detail = await hmc._guarded_vios(VIOS)

    async def oversized(_):
        return [detail] * 65

    async def forbidden(*args):
        pytest.fail("exceeded inspection budget before a projected read")

    monkeypatch.setattr(hmc, "_guarded_peers", oversized)
    monkeypatch.setattr(hmc, "_guarded_mapping_view", forbidden)
    with pytest.raises(HMCError, match="64 VIOS"):
        await extend_volume_group(hmc, VIOS, VG, ["candidate"])
    assert not hmc.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("valid", [True, False])
async def test_ssp_backing_target_from_captured_schema(valid):
    mapping = {
        "ServerAdapter": {"AdapterName": "vhost1", "BackingDeviceName": "unit"},
        "Storage": {"LogicalUnit": {"UnitName": "unit"}},
        "TargetDevice": {
            "SharedStoragePoolLogicalUnitVirtualTargetDevice"
            if valid
            else "LogicalVolumeVirtualTargetDevice": {"TargetName": "vtscsi0"}
        },
    }
    hmc = FakeHMC(_group(), mappings=[mapping])
    if valid:
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert len(hmc.writes) == 1
    else:
        with pytest.raises(HMCError, match="target kind"):
            await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert not hmc.writes


@pytest.mark.parametrize("names", [["one"], ["first", "second"]])
def test_cli_retry_preserves_repeatable_pv(names):
    import shlex

    from typer.testing import CliRunner

    from hmcpctl.cli import app

    options = [token for name in names for token in ("--pv", name)]
    result = CliRunner().invoke(
        app,
        ["storage", "extend-vg", VIOS, "--vg", VG, *options],
        env={"COLUMNS": "500"},
    )
    assert result.exit_code == 2
    retry = shlex.split(result.stderr.split("Bash/Zsh:", 1)[1])
    assert [retry[n + 1] for n, t in enumerate(retry) if t == "--pv"] == names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", ["matched", "views disagree", "two owners", "empty view"]
)
async def test_repository_on_other_group_needs_one_consistent_owner(monkeypatch, state):
    neighbor = _group(
        "neighbor", ("other-disk",), uuid=OTHER_VG, repository="VMLibrary"
    )
    repo = neighbor["Resource"]["MediaRepositories"]["VirtualMediaRepository"]
    repo["RepositorySize"] = "15"
    repo["OpticalMedia"] = {
        "VirtualOpticalMedia": [{"MediaName": "disc", "MediaUDID": "id"}]
    }
    others = [neighbor]
    if state == "two owners":
        others.append(
            _group(
                "third",
                ("third-disk",),
                uuid="44444444-4444-4444-4444-444444444444",
                repository="VMLibrary",
            )
        )
    hmc = FakeHMC(_group(), others=others)
    selected = await hmc._guarded_vios(VIOS)
    observed = copy.deepcopy(repo)
    if state == "views disagree":
        observed["RepositorySize"] = "16"
    selected["Resource"]["MediaRepositories"] = (
        "" if state == "empty view" else {"VirtualMediaRepository": observed}
    )
    selected["Resource"]["VirtualSCSIMappings"] = {
        "VirtualSCSIMapping": {
            "ServerAdapter": {"AdapterName": "vhost", "BackingDeviceName": "disc"},
            "Storage": {
                "VirtualOpticalMedia": {"MediaName": "disc", "MediaUDID": "id"}
            },
            "TargetDevice": {"VirtualOpticalTargetDevice": {"TargetName": "vtopt0"}},
        }
    }

    async def detail(_):
        return selected

    monkeypatch.setattr(hmc, "_guarded_vios", detail)
    if state == "matched":
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert len(hmc.writes) == 1
    else:
        with pytest.raises(HMCError, match="repository"):
            await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert not hmc.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "reduce"])
async def test_retained_member_must_be_separate_from_peer_rootvg(
    monkeypatch, operation
):
    base = _group(pvs=("retained", "remove"))
    hmc = FakeHMC(base, vios_pvs=[_free("add")])
    peer_uuid = "44444444-4444-4444-4444-444444444444"
    local = await hmc._guarded_vios(VIOS)
    peer = copy.deepcopy(local)
    peer["UUID"] = peer["Resource"]["PartitionUUID"] = peer_uuid
    peer["Resource"]["PartitionName"] = "other-vios"
    peer["Resource"]["PhysicalVolumes"] = {
        "PhysicalVolume": {
            **_free("system-disk", "false"),
            "UniqueDeviceID": "UDID-retained",
        }
    }
    root = _group("rootvg", ("system-disk",), uuid=OTHER_VG)
    root["Resource"]["PhysicalVolumes"]["PhysicalVolume"][0]["UniqueDeviceID"] = (
        "UDID-retained"
    )

    async def peers(_):
        return [local, peer]

    async def groups(uuid):
        return [base if uuid == VIOS else root]

    monkeypatch.setattr(hmc, "_guarded_peers", peers)
    monkeypatch.setattr(hmc, "_guarded_groups", groups)
    with pytest.raises(HMCError):
        if operation == "extend":
            await extend_volume_group(hmc, VIOS, VG, ["add"])
        else:
            await reduce_volume_group(hmc, VIOS, VG, "remove")
    assert not hmc.writes


@pytest.mark.parametrize("shape", ["two targets", "missing target name"])
def test_populated_mapping_needs_one_identified_target(shape):
    from hmcpctl.client.volume_group_lifecycle import _backings

    row = _mapped("member")
    target = {"TargetName": "target"}
    row["TargetDevice"] = {
        "PhysicalVolumeVirtualTargetDevice": [target, target]
        if shape == "two targets"
        else {}
    }
    with pytest.raises(HMCError, match="target"):
        list(_backings([row], {}, VIOS))


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting", [False, True])
async def test_explicit_rootvg_association_for_unlisted_virtual_disk(conflicting):
    root = _group("rootvg", ("system-disk",), uuid=OTHER_VG)
    del root["Resource"]["VirtualDisks"]
    peers = [root]
    if conflicting:
        peers.append(
            _group(
                "neighbor",
                ("neighbor-disk",),
                disks=("mapped",),
                uuid="44444444-4444-4444-4444-444444444444",
            )
        )
    mapping = {
        "ServerAdapter": {"AdapterName": "vhost0", "BackingDeviceName": "mapped"},
        "Storage": {
            "VirtualDisk": {
                "DiskName": "mapped",
                "VolumeGroup": {"rel": "related", "href": VGS_PATH + "/" + OTHER_VG},
            }
        },
        "TargetDevice": {"LogicalVolumeVirtualTargetDevice": {"TargetName": "vtscsi0"}},
    }
    hmc = FakeHMC(_group(), others=peers, mappings=[mapping])
    if conflicting:
        with pytest.raises(HMCError, match="attribute mapped"):
            await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert not hmc.writes
    else:
        await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
        assert len(hmc.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["extend", "reduce", "delete"])
@pytest.mark.parametrize("field", ["GroupSerialID", "UniqueDeviceID"])
async def test_independent_group_cannot_claim_selected_backing(operation, field):
    selected = _group(pvs=("first", "second"))
    other = _group("other-group", pvs=("other-device",), uuid=OTHER_VG)
    selected["Resource"][field] = "same-backing"
    other["Resource"][field] = {"@attrs": {"ksv": "V1_14_0"}, "text": "same-backing"}
    hmc = FakeHMC(selected, others=[other], vios_pvs=[_free("candidate")])
    with pytest.raises(
        HMCError, match="another UUID identifies the selected group backing"
    ):
        if operation == "extend":
            await extend_volume_group(hmc, VIOS, VG, ["candidate"])
        elif operation == "reduce":
            await reduce_volume_group(hmc, VIOS, VG, "second")
        else:
            await delete_volume_group(hmc, VIOS, VG, acknowledge_data_loss=True)
    assert not hmc.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "success",
        "duplicate",
        "missing survivor",
        "retained backing",
        "wrong listing",
        "wrong detail",
        "wrong listing system",
        "wrong detail system",
        "wrong survivor system",
    ],
)
async def test_delete_uses_original_paths_and_compares_group_keys(mock_hmc, case):
    system = "b" + MIXED[1:]
    group = "c" + MIXED[1:]
    survivor = group.lower() if case == "duplicate" else "d" + MIXED[1:]
    path = f"/rest/api/uom/VirtualIOServer/{MIXED}"
    peers = f"/rest/api/uom/ManagedSystem/{system}/VirtualIOServer"
    groups = path + "/VolumeGroup"
    detail = f"{groups}/{group}"
    vios = _mapping_feed().replace(VIOS, MIXED.upper()).replace(OTHER_VG, system)
    mock_hmc.get(url__eq="https://hmc.test" + path).respond(200, text=vios)
    mock_hmc.get(peers).respond(200, text=vios)
    mock_hmc.get(path + "?group=ViosSCSIMapping").respond(200, text=vios)
    target = _feed("hdisk-R1").replace(VG, group)
    owner_path = path.replace(MIXED, MIXED.upper())
    owner = f'<AssociatedVirtualIOServer rel="related" href="{owner_path}"/>'
    target = target.replace("<FreeSpace ", owner + "<FreeSpace ")
    other = _feed("other").replace(VG, survivor).replace("vg-R1", "neighbor")
    if case == "wrong listing system":
        target = _with_system(target, MIXED)
    elif case == "success":
        target = _with_system(target, system.upper())
    before = feed(
        groups,
        serialized(DET.fromstring(target)[0]),
        serialized(DET.fromstring(other)[0]),
    )
    if case == "wrong listing":
        before = before.replace(MIXED.upper(), survivor)
    elif case == "wrong detail":
        target = target.replace(MIXED.upper(), survivor)
    elif case == "wrong listing system":
        target = target.replace(MIXED, system)
    elif case == "wrong detail system":
        target = _with_system(target, MIXED)
    after = other.replace(survivor, survivor.upper())
    if case == "missing survivor":
        after = feed(groups)
    elif case == "retained backing":
        after = after.replace("neighbor", "vg-R1")
    elif case == "wrong survivor system":
        after = _with_system(after, MIXED)
    mock_hmc.get(groups).mock(
        side_effect=[httpx.Response(200, text=before), httpx.Response(200, text=after)]
    )
    mock_hmc.get(detail).respond(200, text=target.replace(group, group.lower()))
    delete = mock_hmc.delete(detail).respond(204)
    async with HMCClient(make_config()) as hmc:
        if case == "success":
            await hmc.delete_volume_group(
                MIXED, group.upper(), acknowledge_data_loss=True
            )
        else:
            message = {
                "duplicate": "duplicate UUID",
                "wrong listing": "Conflicting AssociatedVirtualIOServer",
                "wrong detail": "Conflicting AssociatedVirtualIOServer",
                "wrong listing system": "Conflicting VolumeGroup parent",
                "wrong detail system": "Conflicting VolumeGroup parent",
                "wrong survivor system": "unverified after the DELETE.*Conflicting VolumeGroup parent",
                "missing survivor": "missing previously listed",
                "retained backing": "selected group backing",
            }[case]
            with pytest.raises(HMCError, match=message):
                await hmc.delete_volume_group(
                    MIXED, group.upper(), acknowledge_data_loss=True
                )
    assert delete.call_count == (
        case
        in {"success", "missing survivor", "retained backing", "wrong survivor system"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("top_level", [True, False])
async def test_requested_vios_preserves_inventory_spelling(top_level):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage.volume_groups import _target

    hmc = AsyncMock()
    system = "abc" + OTHER_VG[3:]
    hmc._system_summaries.return_value = [
        {"UUID": system.upper(), "SystemName": "system"}
    ]
    row = await FakeHMC(_group())._guarded_vios(VIOS)
    row["Resource"]["PartitionUUID"] = MIXED
    row["Resource"]["AssociatedManagedSystem"]["href"] = (
        f"/rest/api/uom/ManagedSystem/{system}"
    )
    row["UUID"] = MIXED
    detail = dict(row, UUID=MIXED.lower())
    if not top_level:
        del row["UUID"]
    hmc._guarded_peers.return_value = [row]
    hmc._guarded_vios.return_value = detail
    selected, _ = await _target(hmc, MIXED.upper(), "system")
    hmc._guarded_peers.assert_awaited_once_with(system.upper())
    hmc._guarded_vios.assert_awaited_once_with(MIXED)
    assert selected == MIXED
