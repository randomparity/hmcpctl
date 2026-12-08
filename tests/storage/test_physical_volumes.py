"""Free physical-volume listing over the guarded storage reads (#2102, ADR 0402).

Each case serves admitted HMC XML through respx, so classification runs over the same
parsed shapes the volume-group guards read.
"""

from __future__ import annotations

import httpx
import pytest
from conftest import make_config

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.physical_volumes import list_physical_volumes

VIOS = "11111111-1111-1111-1111-111111111111"
SYSTEM = "44444444-4444-4444-4444-444444444444"
VG = "22222222-2222-2222-2222-222222222222"
ROOTVG = "33333333-3333-3333-3333-333333333333"
VIOS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS}"
UOM = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
LOCAL = {"IsFibreChannelBacked": "false", "IsISCSIBacked": "false"}


def _disk(name: str, available: str | None = "true", **fields: str) -> str:
    values = {"VolumeCapacity": "286102", "VolumeState": "active", **LOCAL, **fields}
    if available is not None:
        values["AvailableForUsage"] = available
    body = "".join(f"<{key}>{value}</{key}>" for key, value in values.items())
    return (
        '<PhysicalVolume schemaVersion="V1_0"><Metadata><Atom/></Metadata>'
        f"<UniqueDeviceID>UDID-{name}</UniqueDeviceID>"
        f"<VolumeName>{name}</VolumeName>{body}</PhysicalVolume>"
    )


def _member(name: str, udid: str | None = None) -> str:
    return (
        '<PhysicalVolume schemaVersion="V1_0"><Metadata><Atom/></Metadata>'
        f"<UniqueDeviceID>{udid or 'UDID-' + name}</UniqueDeviceID>"
        f"<AvailableForUsage>false</AvailableForUsage>"
        f"<VolumeName>{name}</VolumeName></PhysicalVolume>"
    )


def _mapping(disk: str, udid: str | None = None, adapter: str = "vhost0") -> str:
    return (
        '<VirtualSCSIMapping schemaVersion="V1_0"><Metadata><Atom/></Metadata>'
        f"<ServerAdapter><AdapterName>{adapter}</AdapterName>"
        f"<BackingDeviceName>{disk}</BackingDeviceName></ServerAdapter>"
        f"<Storage><PhysicalVolume><VolumeName>{disk}</VolumeName>"
        f"<UniqueDeviceID>{udid or 'UDID-' + disk}</UniqueDeviceID>"
        "</PhysicalVolume></Storage>"
        "<TargetDevice><PhysicalVolumeVirtualTargetDevice>"
        "<TargetName>vtscsi0</TargetName></PhysicalVolumeVirtualTargetDevice>"
        "</TargetDevice></VirtualSCSIMapping>"
    )


def _vios(
    disks: list[str],
    mappings: tuple[str, ...] = (),
    *,
    state: str = "running",
    rmc: str = "active",
) -> str:
    return f"""<entry xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:{VIOS}</id>
  <content type="application/vnd.ibm.powervm.uom+xml; type=VirtualIOServer">
    <VirtualIOServer:VirtualIOServer xmlns:VirtualIOServer="{UOM}" xmlns="{UOM}"
        schemaVersion="V1_0">
      <Metadata><Atom><AtomID>{VIOS}</AtomID></Atom></Metadata>
      <PartitionName>vios-R1</PartitionName>
      <PartitionState>{state}</PartitionState>
      <PartitionType>Virtual IO Server</PartitionType>
      <PartitionUUID>{VIOS}</PartitionUUID>
      <ResourceMonitoringControlState>{rmc}</ResourceMonitoringControlState>
      <AssociatedManagedSystem rel="related"
          href="/rest/api/uom/ManagedSystem/{SYSTEM}"/>
      <PhysicalVolumes group="ViosStorage" schemaVersion="V1_0">
        <Metadata><Atom/></Metadata>{"".join(disks)}
      </PhysicalVolumes>
      <VirtualSCSIMappings group="ViosSCSIMapping" schemaVersion="V1_0">
        <Metadata><Atom/></Metadata>{"".join(mappings)}
      </VirtualSCSIMappings>
    </VirtualIOServer:VirtualIOServer>
  </content>
</entry>"""


def _group_entry(uuid: str, name: str, members: list[str]) -> str:
    return f"""<entry>
    <id>urn:uuid:{uuid}</id>
    <content type="application/vnd.ibm.powervm.uom+xml; type=VolumeGroup">
      <VolumeGroup:VolumeGroup xmlns:VolumeGroup="{UOM}" xmlns="{UOM}"
          schemaVersion="V1_0">
        <Metadata><Atom><AtomID>{uuid}</AtomID></Atom></Metadata>
        <GroupName>{name}</GroupName>
        <PhysicalVolumes schemaVersion="V1_0">
          <Metadata><Atom/></Metadata>{"".join(members)}
        </PhysicalVolumes>
      </VolumeGroup:VolumeGroup>
    </content>
  </entry>"""


def _groups(*entries: str) -> str:
    return f'<feed xmlns="http://www.w3.org/2005/Atom">{"".join(entries)}</feed>'


ROOT_GROUP = _group_entry(ROOTVG, "rootvg", [_member("hdisk0")])


def _serve(mock_hmc, vios: str, groups: httpx.Response | str | None = None):
    mock_hmc.get(url__eq=f"https://hmc.test{VIOS_PATH}").mock(
        return_value=httpx.Response(200, text=vios)
    )
    if not isinstance(groups, httpx.Response):
        groups = httpx.Response(200, text=groups or _groups(ROOT_GROUP))
    group_route = mock_hmc.get(f"{VIOS_PATH}/VolumeGroup").mock(return_value=groups)
    view_route = mock_hmc.get(f"{VIOS_PATH}?group=ViosSCSIMapping").mock(
        return_value=httpx.Response(200, text=vios)
    )
    return group_route, view_route


async def _states(mock_hmc) -> dict[str, tuple[str, str | None]]:
    async with HMCClient(make_config()) as hmc:
        rows = await list_physical_volumes(hmc, VIOS)
    return {row.name: (row.state, row.reason) for row in rows}


@pytest.mark.asyncio
async def test_classifies_free_grouped_mapped_and_rootvg(mock_hmc):
    vios = _vios(
        [
            _disk("hdisk0", "false"),
            _disk("hdisk-A"),
            _disk("hdisk-B", "false"),
            _disk("hdisk-C", "false"),
        ],
        (_mapping("hdisk-C"),),
    )
    groups = _groups(ROOT_GROUP, _group_entry(VG, "vg-R1", [_member("hdisk-B")]))
    _serve(mock_hmc, vios, groups)

    async with HMCClient(make_config()) as hmc:
        rows = {row.name: row for row in await list_physical_volumes(hmc, VIOS)}

    assert rows["hdisk-A"].state == "free"
    assert rows["hdisk-A"].reason is None
    assert rows["hdisk-A"].capacity_mib == 286102
    assert rows["hdisk-A"].unique_device_id == "UDID-hdisk-A"
    assert (rows["hdisk-B"].state, rows["hdisk-B"].volume_group) == (
        "volume_group",
        "vg-R1",
    )
    assert (rows["hdisk0"].state, rows["hdisk0"].volume_group) == (
        "volume_group",
        "rootvg",
    )
    assert (rows["hdisk-C"].state, rows["hdisk-C"].mapped_by) == ("mapped", ("vhost0",))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("disk", "reason"),
    [
        (_disk("hdisk-A", None), "AvailableForUsage None"),
        (_disk("hdisk-A", "false"), "AvailableForUsage 'false'"),
        (_disk("hdisk-A", IsFibreChannelBacked="true"), "IsFibreChannelBacked"),
        (
            _disk("hdisk-A").replace("<IsISCSIBacked>false</IsISCSIBacked>", ""),
            "IsISCSIBacked",
        ),
    ],
)
async def test_unprovable_free_disk_is_unknown(mock_hmc, disk, reason):
    _serve(mock_hmc, _vios([_disk("hdisk0", "false"), disk]))

    state, why = (await _states(mock_hmc))["hdisk-A"]

    assert state == "unknown"
    assert reason in (why or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["group", "mapping"])
async def test_claimed_disk_reported_available_is_unknown(mock_hmc, claim):
    mappings = (_mapping("hdisk-B"),) if claim == "mapping" else ()
    member = (
        [_group_entry(VG, "vg-R1", [_member("hdisk-B")])] if claim == "group" else []
    )
    vios = _vios([_disk("hdisk0", "false"), _disk("hdisk-B")], mappings)
    _serve(mock_hmc, vios, _groups(ROOT_GROUP, *member))

    state, why = (await _states(mock_hmc))["hdisk-B"]

    assert state == "unknown"
    assert "available although it is in use" in (why or "")


@pytest.mark.asyncio
async def test_group_without_members_aborts_the_listing(mock_hmc):
    groups = _groups(ROOT_GROUP, _group_entry(VG, "vg-R1", []))
    _serve(mock_hmc, _vios([_disk("hdisk0", "false"), _disk("hdisk-A")]), groups)

    with pytest.raises(HMCError, match="lists no physical volumes"):
        await _states(mock_hmc)


@pytest.mark.asyncio
async def test_member_that_is_also_mapped_is_unknown(mock_hmc):
    vios = _vios(
        [_disk("hdisk0", "false"), _disk("hdisk-B", "false")], (_mapping("hdisk-B"),)
    )
    groups = _groups(ROOT_GROUP, _group_entry(VG, "vg-R1", [_member("hdisk-B")]))
    _serve(mock_hmc, vios, groups)

    state, why = (await _states(mock_hmc))["hdisk-B"]

    assert state == "unknown"
    assert "volume group lists the disk and a mapping" in (why or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "rmc"), [("not activated", "inactive"), ("running", "inactive")]
)
async def test_stale_vios_reports_every_disk_unknown_without_more_reads(
    mock_hmc, state, rmc
):
    groups, view = _serve(mock_hmc, _vios([_disk("hdisk-A")], state=state, rmc=rmc))

    states = await _states(mock_hmc)

    assert states["hdisk-A"][0] == "unknown"
    assert "may be stale" in (states["hdisk-A"][1] or "")
    assert not view.called
    assert not groups.called


@pytest.mark.asyncio
async def test_failed_group_read_aborts_the_listing(mock_hmc):
    _serve(mock_hmc, _vios([_disk("hdisk-A")]), httpx.Response(500))

    with pytest.raises(HMCError):
        await _states(mock_hmc)


@pytest.mark.asyncio
async def test_malformed_mapping_aborts_the_listing(mock_hmc):
    broken = _mapping("hdisk-A").replace(
        "<BackingDeviceName>hdisk-A</BackingDeviceName>",
        "<BackingDeviceName>hdisk-Z</BackingDeviceName>",
    )
    _serve(mock_hmc, _vios([_disk("hdisk0", "false"), _disk("hdisk-A")], (broken,)))

    with pytest.raises(HMCError, match="conflicting backing identities"):
        await _states(mock_hmc)


@pytest.mark.asyncio
@pytest.mark.parametrize("claim", ["mapping", "group"])
async def test_name_and_device_id_on_different_disks_abort(mock_hmc, claim):
    disks = [_disk("hdisk0", "false"), _disk("hdisk-A"), _disk("hdisk-B")]
    mappings = (_mapping("hdisk-A", "UDID-hdisk-B"),) if claim == "mapping" else ()
    member = [_member("hdisk-A", "UDID-hdisk-B")] if claim == "group" else []
    groups = _groups(ROOT_GROUP, *([_group_entry(VG, "vg-R1", member)] * bool(member)))
    _serve(mock_hmc, _vios(disks, mappings), groups)

    with pytest.raises(HMCError, match="select different VIOS disks"):
        await _states(mock_hmc)
