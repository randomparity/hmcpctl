"""Transport-layer tests for optical mapping inventory and operations."""

from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import live_fixture, make_config
from storage.volume_group_fixtures import optical_inventory

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
from hmcpctl.operations.storage import optical

UOM_NS = "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/"
VIOS_UUID = "00000000-0000-0000-0000-000000000003"
LPAR_UUID = "00000000-0000-0000-0000-000000000002"
SYSTEM_UUID = "00000000-0000-0000-0000-000000000004"

OPTICAL_MAPPINGS_FEED = optical_inventory(VIOS_UUID, LPAR_UUID, SYSTEM_UUID)
EMPTY_MAPPINGS_FEED = optical_inventory(VIOS_UUID, LPAR_UUID, SYSTEM_UUID, empty=True)

CREATE_MAPPING_RESPONSE = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <content>
      <VirtualSCSIMapping>
        <UUID>mapping-uuid-new-001</UUID>
        <Storage>
          <VirtualOpticalMedia>
            <MediaName>test.iso</MediaName>
          </VirtualOpticalMedia>
        </Storage>
        <TargetDevice>cd1</TargetDevice>
        <AssociatedLogicalPartition rel="related" href="https://hmc.example.invalid:12443/rest/api/uom/ManagedSystem/00000000-0000-4000-8000-000000000001/LogicalPartition/lpar-uuid-001"/>
      </VirtualSCSIMapping>
    </content>
  </entry>
</feed>
"""

VIOS_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS_UUID}?group=ViosSCSIMapping"


@pytest.mark.asyncio
async def test_list_optical_mappings_filters_optical_only(mock_hmc):
    """list_optical_mappings returns only VirtualOpticalMedia-backed mappings."""
    mock_hmc.get(VIOS_PATH).mock(
        return_value=httpx.Response(200, text=OPTICAL_MAPPINGS_FEED)
    )

    config = make_config()
    async with HMCClient(config) as hmc:
        mappings = await hmc.list_optical_mappings(VIOS_UUID)

    assert len(mappings) == 2
    assert all(m.get("Storage", {}).get("VirtualOpticalMedia") for m in mappings)

    media_names = [m["Storage"]["VirtualOpticalMedia"]["MediaName"] for m in mappings]
    assert "aix72.iso" in media_names
    assert "rhel8.iso" in media_names


@pytest.mark.asyncio
async def test_list_optical_mappings_empty(mock_hmc):
    """list_optical_mappings returns empty list for no mappings."""
    mock_hmc.get(VIOS_PATH).mock(
        return_value=httpx.Response(200, text=EMPTY_MAPPINGS_FEED)
    )

    config = make_config()
    async with HMCClient(config) as hmc:
        mappings = await hmc.list_optical_mappings(VIOS_UUID)

    assert mappings == []


@pytest.mark.asyncio
async def test_list_optical_mappings_propagates_bad_request(mock_hmc):
    """A rejected documented group is an API error, not an empty inventory."""
    mock_hmc.get(VIOS_PATH).mock(return_value=httpx.Response(400, text="bad request"))

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError) as raised:
            await hmc.list_optical_mappings(VIOS_UUID)

    assert raised.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [CREATE_MAPPING_RESPONSE, ""])
@pytest.mark.parametrize("consumer", ["client", "operation"])
async def test_create_optical_mapping_submits_document(
    mock_hmc, monkeypatch, consumer, response
):
    """create_optical_mapping submits a focused document to the VIOS endpoint."""
    mock_hmc.get(VIOS_PATH).mock(
        return_value=httpx.Response(
            200,
            text=f'<VirtualIOServer xmlns="{UOM_NS}">'
            f"<Metadata><Atom><AtomID>{VIOS_UUID}</AtomID></Atom></Metadata>"
            f'<PartitionUUID kb="ROO">{VIOS_UUID}</PartitionUUID>'
            f'<AssociatedManagedSystem kb="CUD" kxe="false" rel="related" '
            f'href="https://hmc.example.invalid:12443/rest/api/uom/ManagedSystem/{SYSTEM_UUID}"/>'
            "<VirtualSCSIMappings/></VirtualIOServer>",
            headers={"ETag": "etag-1"},
        )
    )
    post_route = mock_hmc.post(VIOS_PATH).mock(
        return_value=httpx.Response(200, text=response)
    )

    config = make_config()
    async with HMCClient(config) as hmc:
        if consumer == "client":
            result = await hmc.create_optical_mapping(
                VIOS_UUID, "test.iso", LPAR_UUID, target_device="cd1"
            )
            if result is not None:
                assert result["ResourceType"] == "VirtualSCSIMapping"
            resource = result["Resource"] if result is not None else None
        else:
            location = ChangeLocation("Disabled", "current-configuration")
            monkeypatch.setattr(
                optical,
                "resolve_and_authorize_lpar_mutation",
                AsyncMock(return_value=LPAR_UUID),
            )
            monkeypatch.setattr(
                optical, "read_change_location", AsyncMock(return_value=location)
            )
            result = await optical.mount_optical_media(
                hmc, VIOS_UUID, LPAR_UUID, media_name="test.iso", target_device="cd1"
            )
            assert result.change_location == location
            assert result.lpar_uuid == LPAR_UUID
            resource = result.raw
            assert resource is None or "Resource" not in resource

    assert post_route.called
    req_body = post_route.calls.last.request.content.decode()
    assert "VirtualOpticalMedia" in req_body
    assert "test.iso" in req_body
    assert LPAR_UUID in req_body
    assert "<TargetDevice" in req_body
    assert '<TargetName kb="CUR" kxe="false">cd1</TargetName>' in req_body
    if not response:
        assert resource is None
        return
    assert resource["UUID"] == "mapping-uuid-new-001"
    assert resource["Storage"]["VirtualOpticalMedia"]["MediaName"] == "test.iso"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["valid", "slot", "contradiction", "misplaced", "page"]
)
async def test_admit_only_verified_empty_backings(mock_hmc, case):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    xml = live_fixture("rest-vios-scsi-mapping-unmapped-adapter")["body"]
    root = DET.fromstring(xml)
    vios = root.findtext("{*}id")
    path = f"/rest/api/uom/VirtualIOServer/{vios}?group=ViosSCSIMapping"
    rows = root.find(".//{*}VirtualSCSIMappings")
    drive, unmapped, _ = rows.findall("{*}VirtualSCSIMapping")
    if case == "slot":
        adapter = unmapped.find("{*}ServerAdapter")
        adapter.remove(adapter.find("{*}RemoteSlotNumber"))
    elif case == "contradiction":
        unmapped.append(drive.find("{*}AssociatedLogicalPartition"))
    elif case == "misplaced":
        rows.remove(drive)
        root.append(drive)
    headers = {"Link": '<?page=2>; rel="next"'} if case == "page" else {}
    mock_hmc.get(path).respond(200, text=serialized(root), headers=headers)
    async with HMCClient(make_config()) as hmc:
        if case == "valid":
            assert await hmc.list_optical_mappings(vios) == []
        else:
            with pytest.raises(HMCError):
                await hmc.list_optical_mappings(vios)


@pytest.mark.asyncio
async def test_misplaced_backed_mapping_outside_atom_content(mock_hmc):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    root = DET.fromstring(OPTICAL_MAPPINGS_FEED)
    rows = root.find(".//{*}VirtualSCSIMappings")
    member = rows.findall("{*}VirtualSCSIMapping")[1]
    rows.remove(member)
    root.append(member)
    mock_hmc.get(VIOS_PATH).respond(200, text=serialized(root))
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError):
            await hmc.list_optical_mappings(VIOS_UUID, LPAR_UUID)


@pytest.mark.parametrize(
    "case", ["target", "owner", "slot", "device", "mapped-adapter"]
)
@pytest.mark.asyncio
async def test_target_and_adapter_ownership_cover_all_clients(mock_hmc, case):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    root = DET.fromstring(OPTICAL_MAPPINGS_FEED)
    disk, _, second = root.findall(".//{*}VirtualSCSIMapping")
    if case == "target":
        second.find(".//{*}TargetName").text = "vtopt0"
    elif case == "device":
        second.find("{*}ServerAdapter/{*}UniqueDeviceID").text = "server-0"
    elif case == "owner":
        second.find(".//{*}AdapterName").text = "vhost0"
    elif case == "slot":
        second.find("{*}ServerAdapter/{*}VirtualSlotNumber").text = "4"
        second.find("{*}ClientAdapter/{*}RemoteSlotNumber").text = "4"
    else:
        for child in list(disk):
            if not child.tag.endswith(("Metadata", "ServerAdapter")):
                disk.remove(child)
        server = disk.find("{*}ServerAdapter")
        server.remove(server.find("{*}BackingDeviceName"))
        server.find("{*}AdapterName").text = "vhost0"
    mock_hmc.get(VIOS_PATH).respond(200, text=serialized(root))
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError):
            await hmc.list_optical_mappings(VIOS_UUID, LPAR_UUID)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_row", ["unloaded", "unmapped", "disk", "none"])
async def test_vios_partition_identity_across_mapping_rows(mock_hmc, changed_row):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    root = DET.fromstring(
        live_fixture("rest-vios-scsi-mapping-unmapped-adapter")["body"]
    )
    vios = root.findtext("{*}id")
    server = root.find(".//{*}VirtualIOServer")
    server.remove(server.find("{*}PartitionID"))
    rows = server.findall("{*}VirtualSCSIMappings/{*}VirtualSCSIMapping")
    for name, row in zip(("unloaded", "unmapped", "disk"), rows, strict=True):
        if name == changed_row:
            row.find("{*}ServerAdapter/{*}LocalPartitionID").text = "101"
            remote = row.find("{*}ClientAdapter/{*}RemoteLogicalPartitionID")
            if remote is not None:
                remote.text = "101"
    path = f"/rest/api/uom/VirtualIOServer/{vios}?group=ViosSCSIMapping"
    mock_hmc.get(path).respond(200, text=serialized(root))
    async with HMCClient(make_config()) as hmc:
        if changed_row == "none":
            assert await hmc.list_optical_mappings(vios) == []
        else:
            with pytest.raises(HMCError):
                await hmc.list_optical_mappings(vios)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_field", "client_field", "slot", "valid"),
    [
        ("VirtualSlotNumber", "RemoteSlotNumber", "5", False),
        ("VirtualSlotNumber", "RemoteSlotNumber", "8", False),
        ("RemoteSlotNumber", "VirtualSlotNumber", "8", False),
        ("VirtualSlotNumber", "RemoteSlotNumber", "03", True),
        ("RemoteSlotNumber", "VirtualSlotNumber", "02", True),
    ],
)
async def test_client_only_slot_evidence_is_reconciled_across_rows(
    mock_hmc, server_field, client_field, slot, valid
):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    root = DET.fromstring(
        live_fixture("rest-vios-scsi-mapping-unmapped-adapter")["body"]
    )
    vios = root.findtext("{*}id")
    unloaded = root.find(".//{*}VirtualSCSIMapping")
    server = unloaded.find("{*}ServerAdapter")
    server.remove(server.find("{*}" + server_field))
    unloaded.find("{*}ClientAdapter/{*}" + client_field).text = slot
    path = f"/rest/api/uom/VirtualIOServer/{vios}?group=ViosSCSIMapping"
    mock_hmc.get(path).respond(200, text=serialized(root))
    async with HMCClient(make_config()) as hmc:
        if valid:
            assert await hmc.list_optical_mappings(vios) == []
        else:
            with pytest.raises(HMCError):
                await hmc.list_optical_mappings(vios)


@pytest.mark.asyncio
@pytest.mark.parametrize("client_only", [True, False])
async def test_one_adapter_owns_each_client_slot(mock_hmc, client_only):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import serialized

    root = DET.fromstring(
        live_fixture("rest-vios-scsi-mapping-unmapped-adapter")["body"]
    )
    vios = root.findtext("{*}id")
    drive, unmapped, disk = root.findall(".//{*}VirtualSCSIMapping")
    for row in (drive, disk):
        server = row.find("{*}ServerAdapter")
        if client_only:
            server.remove(server.find("{*}RemoteSlotNumber"))
        else:
            server.find("{*}RemoteSlotNumber").text = "4"
        row.find("{*}ClientAdapter/{*}VirtualSlotNumber").text = "4"
    assert unmapped.findtext("{*}ServerAdapter/{*}RemoteSlotNumber") == "4"
    path = f"/rest/api/uom/VirtualIOServer/{vios}?group=ViosSCSIMapping"
    mock_hmc.get(path).respond(200, text=serialized(root))
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError):
            await hmc.list_optical_mappings(vios)
