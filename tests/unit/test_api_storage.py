"""Storage observations must reject ambiguous or incomplete captured inventory."""

from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405 -- serialization only

import pytest
from conftest import (
    captured_lpar_entry,
    live_fixture,
    make_config,
    volume_group_with_repository,
)
from defusedxml import ElementTree as DET
from storage.volume_group_fixtures import feed

from hmcpctl import api

pytestmark = pytest.mark.asyncio
SYSTEM = "00000003-abcd-4ef0-8abc-000000000003"
CLIENT = "00000004-abcd-4ef0-8abc-000000000004"
VIOS = "00000005-abcd-4ef0-8abc-000000000005"
GROUP = "00000050-abcd-4ef0-8abc-000000000050"
SERVER = f"/rest/api/uom/VirtualIOServer/{VIOS}"
GROUPS = f"{SERVER}/VolumeGroup"
SWITCHES = f"/rest/api/uom/ManagedSystem/{SYSTEM}/VirtualSwitch"
UOM = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"


def client() -> api.HMCClient:
    return api.HMCClient(make_config())


def groups(router, *entries):
    xml = feed(GROUPS, *entries)
    router.get(GROUPS).respond(200, text=xml)


def disk_group(case):
    entry = DET.fromstring(live_fixture("rest-volume-group")["body"])
    resource = entry.find(".//{*}VolumeGroup")
    disks = resource.find("{*}VirtualDisks")
    if case == "absent":
        resource.remove(disks)
    elif case == "empty":
        assert disks is not None
    elif case == "capacity":
        resource.find("{*}GroupCapacity").text = "NaN"
    else:
        for index in range(2 if case in {"duplicate", "same_id"} else 1):
            disk = ET.SubElement(disks, UOM + "VirtualDisk")
            if case != "unnamed":
                ET.SubElement(disk, UOM + "DiskName").text = (
                    f"work{index}" if case == "same_id" else "work"
                )
            if case != "minimal":
                ET.SubElement(disk, UOM + "UniqueDeviceID").text = "disk-1"
                ET.SubElement(disk, UOM + "DiskCapacity").text = (
                    "bad" if case == "invalid" else "1.0801"
                )
    return ET.tostring(entry, encoding="unicode")


@pytest.mark.parametrize("case", ["absent", "empty", "minimal", "full"])
async def test_disk_collection_evidence(mock_hmc, case):
    groups(mock_hmc, disk_group(case))
    async with client() as hmc:
        expected = {
            "absent": None,
            "empty": (),
            "minimal": (api.VirtualDiskIdentity("work", None, None),),
            "full": (api.VirtualDiskIdentity("work", "disk-1", 1106.0224),),
        }
        assert await api.list_volume_groups(hmc, VIOS) == (
            api.VolumeGroup(GROUP, "clientvg1", 558.5, 558.5, None, expected[case]),
        )


@pytest.mark.parametrize(
    "case", ["duplicate", "same_id", "unnamed", "invalid", "capacity"]
)
async def test_unusable_disks_and_capacity(mock_hmc, case):
    groups(mock_hmc, disk_group(case))
    async with client() as hmc:
        with pytest.raises(
            ValueError if case in {"invalid", "capacity"} else api.HMCError
        ):
            await api.list_volume_groups(hmc, VIOS)


@pytest.mark.parametrize("selector", [GROUP.upper(), "clientvg1"])
async def test_media_name_or_uuid(mock_hmc, selector):
    xml = volume_group_with_repository()
    groups(mock_hmc, xml)
    detail = mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml)
    async with client() as hmc:
        assert await api.list_optical_media(hmc, VIOS, selector) == (
            api.OpticalMedia("media-1", 928.0512),
            api.OpticalMedia("media-2", 987.9552),
        )
        assert detail.call_count == 1
        mock_hmc.get(f"{GROUPS}/{GROUP}").respond(
            200, text=volume_group_with_repository(media=False)
        )
        assert await api.list_optical_media(hmc, VIOS, selector) == ()


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "wrong",
        "duplicate",
        "size",
        "absent",
        "rename",
        "paged",
        "duplicate_media",
    ],
)
async def test_media_scope_and_size_fail_closed(mock_hmc, case):
    xml = volume_group_with_repository()
    if case == "duplicate":
        groups(mock_hmc, xml, xml)
    else:
        groups(mock_hmc, xml)
    if case == "size":
        xml = xml.replace(">0.9063<", ">bad<")
    elif case == "absent":
        xml = xml.replace("OpticalMedia", "Unavailable")
    elif case == "wrong":
        xml = xml.replace(GROUP, CLIENT)
    elif case == "rename":
        xml = xml.replace("clientvg1", "different")
    elif case == "duplicate_media":
        xml = xml.replace("media-1", "media-2")
    headers = {"Link": '<?page=2>; rel="next"'} if case == "paged" else {}
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml, headers=headers)
    async with client() as hmc:
        with pytest.raises(ValueError if case in {"size", "missing"} else api.HMCError):
            await api.list_optical_media(
                hmc, VIOS, "none" if case == "missing" else GROUP
            )


async def test_switches(mock_hmc):
    root = DET.fromstring(live_fixture("rest-virtual-switch-feed")["body"])
    identifier = root.findtext(".//{*}entry/{*}id")
    root.find(".//{*}AtomID").text = identifier.upper()
    mock_hmc.get(SWITCHES).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        result = await api.list_virtual_switches(hmc, SYSTEM)
        assert isinstance(result, tuple)
        assert result[0] == api.VirtualSwitch(identifier, 0, "vswitch-1", "Veb")


@pytest.mark.parametrize(
    "case", ["invalid", "duplicate", "same_number", "partial", "missing", "padded"]
)
async def test_switch_identity(mock_hmc, case):
    root = DET.fromstring(live_fixture("rest-virtual-switch-feed")["body"])
    if case == "duplicate":
        entry = root.find("{*}entry")
        root.append(DET.fromstring(ET.tostring(entry)))
    elif case == "padded":
        root.find(".//{*}AtomID").text += " "
    elif case == "same_number":
        root.findall(".//{*}SwitchID")[1].text = "00"
    elif case in {"missing", "invalid"}:
        root.find(".//{*}SwitchID").text = "bad" if case == "invalid" else ""
    headers = {"Content-Range": "bytes 0-300/500"} if case == "partial" else {}
    mock_hmc.get(SWITCHES).respond(200, content=ET.tostring(root), headers=headers)
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_virtual_switches(hmc, SYSTEM)


def mappings(case):
    root = DET.fromstring(live_fixture("rest-vios-scsi-mapping")["body"])
    vios = root.find(".//{*}VirtualIOServer")
    container = vios.find("{*}VirtualSCSIMappings")
    row = container.find("{*}VirtualSCSIMapping")
    if case == "missing":
        vios.remove(container)
    elif case == "empty":
        container.remove(row)
    elif case == "duplicate":
        container.append(DET.fromstring(ET.tostring(row)))
    elif case == "garbled":
        ET.SubElement(container, UOM + "Unknown")
    elif case in {"optical", "conflict"}:
        disk = row.find("{*}Storage/{*}VirtualDisk")
        disk.tag = UOM + "VirtualOpticalMedia"
        disk.find("{*}DiskName").tag = UOM + "MediaName"
        if case == "optical":
            row.find("{*}TargetDevice/{*}LogicalVolumeVirtualTargetDevice").tag = (
                UOM + "VirtualOpticalTargetDevice"
            )
    else:
        edit_mapping_row(row, case)
    return ET.tostring(root)


def edit_mapping_row(row, case):
    if case == "missing_client":
        row.remove(row.find("{*}AssociatedLogicalPartition"))
    elif case == "other_host":
        row.find("{*}AssociatedLogicalPartition").set(
            "href",
            f"https://other.test/rest/api/uom/ManagedSystem/{SYSTEM}/LogicalPartition/{CLIENT}",
        )
    elif case == "bad_client":
        row.find("{*}AssociatedLogicalPartition").set(
            "href", f"https://hmc.test/Unknown/{CLIENT}"
        )
    elif case == "no_storage":
        row.remove(row.find("{*}Storage"))
    elif case == "no_target":
        row.remove(row.find("{*}TargetDevice"))


async def test_mapping_identity_and_filter(mock_hmc):
    mock_hmc.get(SERVER).respond(200, content=mappings("optical"))
    async with client() as hmc:
        (row,) = await api.list_optical_mappings(hmc, VIOS, CLIENT)
        assert row.raw["Storage"]
        assert row.mapping_id == "dev-369/dev-256" and row.target_device == "dev-256"
        assert row.lpar_uuid.lower() == CLIENT and row.media_name == "dev-297"
        assert await api.list_optical_mappings(hmc, VIOS, GROUP) == ()
        for case in ("disk", "empty"):
            mock_hmc.get(SERVER).respond(200, content=mappings(case))
            assert await api.list_optical_mappings(hmc, VIOS) == ()


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "bad_client",
        "other_host",
        "missing_client",
        "no_storage",
        "no_target",
        "garbled",
        "conflict",
        "204",
        "foreign",
    ],
)
async def test_unclassified_rows_cannot_prove_absence(mock_hmc, case):
    body = mappings(case)
    if case == "foreign":
        body = body.replace(VIOS.upper().encode(), CLIENT.upper().encode())
    mock_hmc.get(SERVER).respond(
        204 if case == "204" else 200, content=b"" if case == "204" else body
    )
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_optical_mappings(hmc, VIOS, GROUP)


@pytest.mark.parametrize(
    "kind", ["VirtualSCSIMapping", "VirtualDisk", "VirtualOpticalMedia"]
)
async def test_misplaced_member_does_not_prove_absence(mock_hmc, kind):
    sources = {
        "VirtualSCSIMapping": mappings("optical"),
        "VirtualDisk": disk_group("full"),
        "VirtualOpticalMedia": volume_group_with_repository(),
    }
    root = DET.fromstring(sources[kind])
    parent = root.find(f".//{{*}}{kind}/..")
    member = parent.find(UOM + kind)
    parent.remove(member)
    ET.SubElement(parent, UOM + "Metadata").append(member)
    xml = ET.tostring(root, encoding="unicode")
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            if kind == "VirtualSCSIMapping":
                mock_hmc.get(SERVER).respond(200, text=xml)
                await api.list_optical_mappings(hmc, VIOS)
            elif kind == "VirtualDisk":
                groups(mock_hmc, xml)
                await api.list_volume_groups(hmc, VIOS)
            else:
                groups(mock_hmc, volume_group_with_repository())
                mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml)
                await api.list_optical_media(hmc, VIOS, GROUP)


def partition_feed(kind, identifier, parent=SYSTEM, extra=""):
    entry = captured_lpar_entry(identifier, "web01").replace(
        "</LogicalPartition>",
        f'<AssociatedManagedSystem rel="related" href="/rest/api/uom/ManagedSystem/{parent}"/>{extra}</LogicalPartition>',
    )
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        + entry.replace("LogicalPartition", kind)
        + "</feed>"
    )


@pytest.mark.parametrize(
    "case",
    ["client_name", "client_uuid", "client_self", "vios_name", "vios_scope", "valid"],
)
async def test_verify_selectors_before_mapping_absence(mock_hmc, case):
    frame = f"/rest/api/uom/ManagedSystem/{SYSTEM}"
    scope = None if case.endswith("name") else SYSTEM
    vios = "other" if case == "vios_name" else VIOS
    lpar = "other" if case == "client_name" else "web01"
    server = partition_feed(
        "VirtualIOServer", VIOS, CLIENT if case == "vios_scope" else SYSTEM
    )
    mock_hmc.get(f"{frame}/VirtualIOServer").respond(200, text=server)
    mock_hmc.get(path__startswith="/rest/api/uom/VirtualIOServer/search/").respond(
        200, text=server
    )
    partition = partition_feed(
        "LogicalPartition",
        GROUP if case == "client_uuid" else CLIENT,
        extra=f"<PartitionUUID>{CLIENT}</PartitionUUID>",
    )
    if case == "client_self":
        partition = partition_feed("LogicalPartition", GROUP).replace(
            "<entry>",
            f'<entry><link rel="SELF" href="{frame}/LogicalPartition/{CLIENT}"/>',
        )
    mock_hmc.get(f"{frame}/LogicalPartition").respond(200, text=partition)
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
        200, text=partition
    )
    mock_hmc.get(SERVER).respond(200, content=mappings("optical"))
    xml = volume_group_with_repository()
    groups(mock_hmc, xml)
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml)
    async with client() as hmc:
        if case == "valid":
            rows = await api.list_optical_mappings(
                hmc, vios, lpar, system_name_or_uuid=scope
            )
            assert rows and rows[0].lpar_uuid == CLIENT.upper()
            return
        with pytest.raises(api.HMCError):
            await api.list_optical_mappings(hmc, vios, lpar, system_name_or_uuid=scope)
        if case.startswith("vios"):
            with pytest.raises(api.HMCError):
                await api.list_volume_groups(hmc, vios, system_name_or_uuid=scope)
            with pytest.raises(api.HMCError):
                await api.list_optical_media(
                    hmc, vios, GROUP, system_name_or_uuid=scope
                )


async def test_media_misplaced_outside_repository_is_not_absent(mock_hmc):
    xml = volume_group_with_repository()
    groups(mock_hmc, xml)
    root = DET.fromstring(xml)
    group = root.find(".//{*}VolumeGroup")
    media = group.find(".//{*}OpticalMedia")
    for row in media.findall("{*}VirtualOpticalMedia"):
        media.remove(row)
        group.append(row)
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, content=ET.tostring(root))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_optical_media(hmc, VIOS, GROUP)


async def test_conflicting_optical_association_before_filter(mock_hmc):
    root = DET.fromstring(mappings("optical"))
    link = root.find(".//{*}VirtualSCSIMapping/{*}AssociatedLogicalPartition")
    ET.SubElement(link, UOM + "rel").text = "related"
    ET.SubElement(
        link, UOM + "href"
    ).text = f"/rest/api/uom/ManagedSystem/{SYSTEM}/LogicalPartition/{GROUP}"
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_optical_mappings(hmc, VIOS, CLIENT)


@pytest.mark.parametrize("field", ["DiskCapacity", "GroupCapacity", "FreeSpace"])
async def test_storage_projection_rejects_nested_capacity(mock_hmc, field):
    root = DET.fromstring(disk_group("full"))
    value = root.find(f".//{{*}}{field}")
    ET.SubElement(value, UOM + "text").text = "10"
    groups(mock_hmc, ET.tostring(root, encoding="unicode"))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_volume_groups(hmc, VIOS)


@pytest.mark.parametrize("case", ["client", "different", "wrong-parent", "slot"])
async def test_scoped_mapping_cross_checks_adapter_and_href_before_filter(
    mock_hmc, case
):
    frame = f"/rest/api/uom/ManagedSystem/{SYSTEM}"
    mock_hmc.get(f"{frame}/VirtualIOServer").respond(
        200, text=partition_feed("VirtualIOServer", VIOS)
    )
    mock_hmc.get(f"{frame}/LogicalPartition").respond(
        200,
        text=partition_feed(
            "LogicalPartition", CLIENT, extra="<PartitionID>1</PartitionID>"
        ),
    )
    root = DET.fromstring(mappings("optical"))
    row = root.find(".//{*}VirtualSCSIMapping")
    link = row.find("{*}AssociatedLogicalPartition")
    link.set("href", f"{frame}/LogicalPartition/{GROUP}")
    if case != "client":
        row.find("{*}ClientAdapter/{*}LocalPartitionID").text = "2"
        row.find("{*}ServerAdapter/{*}RemoteLogicalPartitionID").text = "2"
    if case == "wrong-parent":
        link.set("href", link.get("href").replace(SYSTEM, VIOS))
    if case == "slot":
        row.find("{*}ServerAdapter/{*}RemoteSlotNumber").text = "7"
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        result = api.list_optical_mappings(
            hmc, VIOS, CLIENT, system_name_or_uuid=SYSTEM
        )
        if case == "different":
            assert await result == ()
        else:
            with pytest.raises(api.HMCError):
                await result


async def test_annotated_leaves_are_observed(mock_hmc):
    entry = DET.fromstring(disk_group("full"))
    for tag in (
        "DiskName",
        "DiskCapacity",
        "GroupName",
        "UniqueDeviceID",
        "GroupCapacity",
    ):
        entry.find(f".//{{*}}{tag}").set("ksv", "V1_3_0")
    groups(mock_hmc, ET.tostring(entry, encoding="unicode"))
    media = DET.fromstring(volume_group_with_repository())
    for tag in ("Size", "MediaName"):
        media.find(f".//{{*}}{tag}").set("ksv", "V1_3_0")
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, content=ET.tostring(media))
    async with client() as hmc:
        (group,) = await api.list_volume_groups(hmc, VIOS)
        assert group.name == "clientvg1" and group.capacity_gib == 558.5
        assert group.disks == (api.VirtualDiskIdentity("work", "disk-1", 1106.0224),)
        images = await api.list_optical_media(hmc, VIOS, group.name)
        assert images[0] == api.OpticalMedia("media-1", 928.0512)


async def test_excess_free_space_retains_diagnostic(mock_hmc):
    entry = DET.fromstring(disk_group("empty"))
    entry.find(".//{*}FreeSpace").text = "600"
    groups(mock_hmc, ET.tostring(entry, encoding="unicode"))
    async with client() as hmc:
        (group,) = await api.list_volume_groups(hmc, VIOS)
        assert group.free_space_gib is None and group.free_space_diagnostic


@pytest.mark.parametrize("kind", ["mapping", "media", "switch", "group"])
async def test_incomplete_inventory_never_establishes_absence(mock_hmc, kind):
    if kind == "mapping":
        row = DET.fromstring(mappings("optical"))
        ET.SubElement(
            row, "{http://www.w3.org/2005/Atom}link", rel="next", href="?page=2"
        )
        mock_hmc.get(SERVER).respond(200, content=ET.tostring(row))
    elif kind == "switch":
        mock_hmc.get(SWITCHES).respond(204)
    elif kind == "media":
        groups(mock_hmc, volume_group_with_repository())
        xml = volume_group_with_repository().replace(
            "media-id-1", "&lt;REDACTED-DEVID&gt;"
        )
        mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml)
    else:
        mock_hmc.get(GROUPS).respond(
            200, text=feed(GROUPS), headers={"Content-Range": "bytes 0-100/1000"}
        )
    async with client() as hmc:
        call, args = {
            "mapping": (api.list_optical_mappings, (VIOS,)),
            "media": (api.list_optical_media, (VIOS, GROUP)),
            "switch": (api.list_virtual_switches, (SYSTEM,)),
            "group": (api.list_volume_groups, (VIOS,)),
        }[kind]
        with pytest.raises(api.HMCError):
            await call(hmc, *args)
        assert hmc.is_logged_on


@pytest.mark.parametrize("case", ["unloaded", "adapter", "target", "backing"])
async def test_misplaced_mapping_evidence_cannot_be_ignored(mock_hmc, case):
    root = DET.fromstring(mappings("optical"))
    row = root.find(".//{*}VirtualSCSIMapping")
    if case == "unloaded":
        storage = row.find("{*}Storage")
        row.remove(storage)
        adapter = row.find("{*}ServerAdapter")
        adapter.remove(adapter.find("{*}BackingDeviceName"))
        row.find("{*}Metadata").append(storage[0])
    elif case == "adapter":
        server = row.find("{*}ServerAdapter")
        server.find("{*}AdapterName").text = " dev-369"
    elif case == "target":
        row.find("{*}TargetDevice")[0].text = "unreadable"
    else:
        row.find("{*}Storage")[0].text = "unreadable"
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await api.list_optical_mappings(hmc, VIOS, GROUP)


async def test_optional_switch_fields_and_annotated_identity(mock_hmc):
    root = DET.fromstring(live_fixture("rest-virtual-switch-feed")["body"])
    switch = root.find(".//{*}VirtualSwitch")
    switch.find("{*}SwitchID").set("ksv", "V1_3_0")
    for name in ("SwitchName", "SwitchMode"):
        switch.remove(switch.find("{*}" + name))
    mock_hmc.get(SWITCHES).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        first, _ = await api.list_virtual_switches(hmc, SYSTEM)
        assert first.switch_id == 0 and first.name is None and first.mode is None


async def test_mapping_keeps_the_installed_client_hold(mock_hmc):
    from hmcpctl.resource_identity import PartitionGuard, guarding_partitions

    guarded = []
    mock_hmc.get(SERVER).respond(200, content=mappings("empty"))
    with guarding_partitions(PartitionGuard(guarded.append, lambda: True)):
        async with client() as hmc:
            assert await api.list_optical_mappings(hmc, VIOS, CLIENT) == ()
    assert guarded == [CLIENT]


@pytest.mark.parametrize("duplicate", ["id", "name", "neither"])
async def test_disk_ownership_across_the_vios(mock_hmc, duplicate):
    first = disk_group("full")
    second = other_group(first)
    if duplicate != "id":
        second = second.replace("disk-1", "disk-2")
    if duplicate != "name":
        second = second.replace(">work<", ">second<")
    groups(mock_hmc, first, second)
    async with client() as hmc:
        if duplicate == "neither":
            assert len(await api.list_volume_groups(hmc, VIOS)) == 2
        else:
            with pytest.raises(api.HMCError):
                await api.list_volume_groups(hmc, VIOS)


@pytest.mark.parametrize("case", ["listing", "detail", "vios", "unscoped", "valid"])
async def test_media_group_parent_follows_selected_system(mock_hmc, case):
    frame = f"/rest/api/uom/ManagedSystem/{SYSTEM}"
    mock_hmc.get(f"{frame}/VirtualIOServer").respond(
        200, text=partition_feed("VirtualIOServer", VIOS)
    )

    def group(system):
        root = DET.fromstring(volume_group_with_repository(media=False))
        node = root.find(".//{*}VolumeGroup")
        ET.SubElement(
            node,
            UOM + "AssociatedManagedSystem",
            rel="related",
            href=f"/rest/api/uom/ManagedSystem/{system}",
        )
        if case == "vios":
            ET.SubElement(
                node,
                UOM + "AssociatedVirtualIOServer",
                rel="related",
                href=f"/rest/api/uom/VirtualIOServer/{CLIENT}",
            )
        return ET.tostring(root, encoding="unicode")

    groups(mock_hmc, group(CLIENT if case == "listing" else SYSTEM))
    detail = mock_hmc.get(f"{GROUPS}/{GROUP}").respond(
        200, text=group(CLIENT if case in {"detail", "unscoped"} else SYSTEM)
    )
    scope = None if case == "unscoped" else SYSTEM
    async with client() as hmc:
        if case in {"listing", "vios"}:
            with pytest.raises(api.HMCError):
                await api.list_volume_groups(hmc, VIOS, system_name_or_uuid=scope)
        if case == "valid":
            assert (
                await api.list_optical_media(
                    hmc, VIOS, GROUP, system_name_or_uuid=scope
                )
                == ()
            )
            return
        with pytest.raises(api.HMCError):
            await api.list_optical_media(hmc, VIOS, GROUP, system_name_or_uuid=scope)
        assert detail.called == (case in {"detail", "unscoped"})


@pytest.mark.parametrize("matches", [False, True])
async def test_grouped_read_matches_named_vios_before_filtering(mock_hmc, matches):
    root = DET.fromstring(mappings("empty"))
    selector = "web01"
    if matches:
        root.find(".//{*}VirtualIOServer/{*}PartitionName").text = selector
    server = partition_feed("VirtualIOServer", VIOS)
    mock_hmc.get(path__startswith="/rest/api/uom/VirtualIOServer/search/").respond(
        200, text=server
    )
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        if matches:
            assert await api.list_optical_mappings(hmc, selector) == ()
        else:
            with pytest.raises(api.HMCError, match="optical mappings"):
                await api.list_optical_mappings(hmc, selector)


@pytest.mark.parametrize(
    "case", ["valid", "wrong_uuid", "wrong_parent", "missing_repository", "listing"]
)
async def test_bare_volume_group_is_verified_for_detail_only(mock_hmc, case):
    xml = volume_group_with_repository(media=False)
    group = DET.fromstring(xml).find(".//{*}VolumeGroup")
    if case == "wrong_uuid":
        group.find("{*}Metadata/{*}Atom/{*}AtomID").text = CLIENT
    elif case == "wrong_parent":
        ET.SubElement(
            group,
            UOM + "AssociatedVirtualIOServer",
            rel="related",
            href=f"/rest/api/uom/VirtualIOServer/{CLIENT}",
        )
    elif case == "missing_repository":
        group.remove(group.find("{*}MediaRepositories"))
    body = ET.tostring(group)
    if case == "listing":
        mock_hmc.get(GROUPS).respond(200, content=body)
    else:
        groups(mock_hmc, xml)
        mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, content=body)
    async with client() as hmc:
        if case == "valid":
            assert await api.list_optical_media(hmc, VIOS, GROUP) == ()
        else:
            with pytest.raises(api.HMCError):
                await api.list_optical_media(hmc, VIOS, GROUP)


@pytest.mark.parametrize("field", ["GroupSerialID", "UniqueDeviceID"])
@pytest.mark.parametrize(
    "case",
    ["different", "annotated", "missing_listing", "missing_detail", "bare_different"],
)
async def test_group_backing_identity_across_media_reads(mock_hmc, field, case):
    def group(detail):
        root = DET.fromstring(volume_group_with_repository(media=False))
        group = root.find(".//{*}VolumeGroup")
        value = group.find(UOM + field)
        if (detail and case == "missing_detail") or (
            not detail and case == "missing_listing"
        ):
            group.remove(value)
        elif detail:
            value.set("ksv", "V1_3_0")
            if case.endswith("different"):
                value.text = "other-device"
        return ET.tostring(
            group if detail and case == "bare_different" else root, encoding="unicode"
        )

    groups(mock_hmc, group(False))
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=group(True))
    async with client() as hmc:
        if case.endswith("different"):
            with pytest.raises(api.HMCError):
                await api.list_optical_media(hmc, VIOS, GROUP)
        else:
            assert await api.list_optical_media(hmc, VIOS, GROUP) == ()


@pytest.mark.parametrize("selector", [CLIENT, GROUP])
@pytest.mark.parametrize("extra", ["./", "../LogicalPartition/", ""])
async def test_mapping_uses_original_client_path(mock_hmc, selector, extra):
    root = DET.fromstring(mappings("optical"))
    link = root.find(".//{*}VirtualSCSIMapping/{*}AssociatedLogicalPartition")
    link.set(
        "href",
        f"/rest/api/uom/ManagedSystem/{SYSTEM.upper()}/LogicalPartition/{extra}{CLIENT.upper()}",
    )
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        if extra:
            with pytest.raises(api.HMCError):
                await api.list_optical_mappings(hmc, VIOS, selector)
        else:
            rows = await api.list_optical_mappings(hmc, VIOS, selector)
            assert [row.lpar_uuid for row in rows] == (
                [CLIENT.upper()] if selector == CLIENT else []
            )


def other_group(xml, duplicate=None):
    root = DET.fromstring(
        xml.replace(GROUP, CLIENT).replace("clientvg1", "other-group")
    )
    group = root.find(".//{*}VolumeGroup")
    for field in ("UniqueDeviceID", "GroupSerialID"):
        node = group.find(UOM + field)
        if node is not None:
            if field != duplicate:
                node.text = f"second-{field}"
            node.set("ksv", "V1_3_0")
    return ET.tostring(root, encoding="unicode")


@pytest.mark.parametrize("field", ["GroupSerialID", "UniqueDeviceID"])
@pytest.mark.parametrize("case", ["same", "missing", "detail", "distinct"])
async def test_unique_group_backing_across_vios(mock_hmc, field, case):
    xml = volume_group_with_repository(media=False)
    second = other_group(xml, field if case in {"same", "detail"} else None)

    def without_id(entry):
        root = DET.fromstring(entry)
        node = root.find(".//{*}VolumeGroup")
        node.remove(node.find(UOM + field))
        return ET.tostring(root, encoding="unicode")

    first = without_id(xml) if case in {"detail", "missing"} else xml
    if case == "missing":
        second = without_id(second)
    groups(mock_hmc, first, second)
    detail = mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, text=xml)
    async with client() as hmc:
        if case == "same":
            with pytest.raises(api.HMCError):
                await api.list_volume_groups(hmc, VIOS)
        if case in {"same", "detail"}:
            with pytest.raises(api.HMCError):
                await api.list_optical_media(hmc, VIOS, GROUP)
            assert detail.called == (case == "detail")
        else:
            assert len(await api.list_volume_groups(hmc, VIOS)) == 2
            assert await api.list_optical_media(hmc, VIOS, GROUP) == ()


@pytest.mark.parametrize("kind", ["repository", "mapping", "switch"])
async def test_nested_media_rejection_has_linear_cost(mock_hmc, monkeypatch, kind):
    from hmcpctl.client import inventory

    if kind == "switch":
        root = DET.fromstring(live_fixture("rest-virtual-switch-feed")["body"])
        parent = ET.SubElement(
            root.find(".//{*}VirtualSwitch"), UOM + "VirtualOpticalMedia"
        )
        path = SWITCHES
    else:
        mapping = kind == "mapping"
        root = DET.fromstring(
            mappings("optical") if mapping else volume_group_with_repository()
        )
        parent = root.find(".//{*}VirtualOpticalMedia")
        path = SERVER if mapping else f"{GROUPS}/{GROUP}"
    for _ in range(128):
        parent = ET.SubElement(parent, UOM + "Metadata")
        parent = ET.SubElement(parent, UOM + "VirtualOpticalMedia")

    # Count tag visits in the shared reader, allowing multiple full placement passes.
    visits = 0
    localname = inventory.localname

    def count_visit(tag):
        nonlocal visits
        visits += 1
        return localname(tag)

    monkeypatch.setattr(inventory, "localname", count_visit)
    route = mock_hmc.get(path).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            if kind == "switch":
                await hmc.list_virtual_switches(SYSTEM)
            elif kind == "mapping":
                await hmc.list_optical_mappings(VIOS, GROUP)
            else:
                await hmc.list_optical_media(VIOS, GROUP)
    assert route.call_count == 1
    assert 0 < visits <= 32 * sum(1 for _ in root.iter())


@pytest.mark.parametrize("field", ["MediaName", "MediaUDID", "Size", "MountType"])
@pytest.mark.parametrize("container", ["Resource", "Metadata"])
async def test_nested_image_evidence_is_rejected_before_projection(
    mock_hmc, field, container
):
    xml = volume_group_with_repository()
    root = DET.fromstring(xml)
    image = root.find(".//{*}VirtualOpticalMedia")
    nested = ET.SubElement(image, UOM + container)
    ET.SubElement(nested, UOM + field).text = "media-2" if field == "MediaName" else "1"
    groups(mock_hmc, xml)
    mock_hmc.get(f"{GROUPS}/{GROUP}").respond(200, content=ET.tostring(root))
    mapping = DET.fromstring(mappings("optical"))
    mapping.find(".//{*}VirtualOpticalMedia").append(nested)
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(mapping))
    async with client() as hmc:
        with pytest.raises(api.HMCError):
            await hmc.list_optical_media(VIOS, GROUP)
        with pytest.raises(api.HMCError):
            await api.list_optical_media(hmc, VIOS, GROUP)
        with pytest.raises(api.HMCError):
            await api.list_optical_mappings(hmc, VIOS, GROUP)


@pytest.mark.parametrize(
    "case", ["nested", "duplicate", "misplaced", "empty", "annotated", "missing"]
)
async def test_mapping_address_checked_before_provisioning(mock_hmc, case):
    from hmcpctl.operations.lpar.provisioning.media import device_path

    root = DET.fromstring(mappings("optical"))
    target = root.find(".//{*}VirtualOpticalTargetDevice")
    address = target.find("{*}LogicalUnitAddress")
    if case == "nested":
        text = address.text
        address.clear()
        ET.SubElement(address, UOM + "text").text = text
    elif case == "duplicate":
        target.append(DET.fromstring(ET.tostring(address)))
    elif case == "misplaced":
        target.remove(address)
        ET.SubElement(target, UOM + "Metadata").append(address)
    elif case == "empty":
        address.text = ""
    elif case == "annotated":
        address.set("ksv", "V1_3_0")
    else:
        target.remove(address)
    mock_hmc.get(SERVER).respond(200, content=ET.tostring(root))
    async with client() as hmc:
        if case in {"annotated", "missing"}:
            (row,) = await api.list_optical_mappings(hmc, VIOS, CLIENT)
            expected = (
                "/vdevice/v-scsi@30000002/disk@8100000000000000"
                if case == "annotated"
                else None
            )
            assert device_path(row.raw) == expected
        else:
            for selector in (CLIENT, GROUP):
                with pytest.raises(api.HMCError):
                    await api.list_optical_mappings(hmc, VIOS, selector)


def media_detail(field, *, visible=False):
    root = DET.fromstring(volume_group_with_repository(media=visible))
    group = root.find(".//{*}VolumeGroup")
    if field == "parent":
        ET.SubElement(
            group,
            UOM + "AssociatedManagedSystem",
            rel="related",
            href=f"/rest/api/uom/ManagedSystem/{CLIENT}",
        )
    elif field == "identity":
        group.find("{*}Metadata/{*}Atom/{*}AtomID").text = CLIENT
    elif field:
        group.find(UOM + field).text = "changed"
    if visible:
        group.find(".//{*}MediaName").text = "test.iso"
    return ET.tostring(root, encoding="unicode")


def observed_group(mock_hmc):
    xml = volume_group_with_repository(media=False)
    root = DET.fromstring(xml)
    node = root.find(".//{*}VolumeGroup")
    ET.SubElement(
        node,
        UOM + "AssociatedManagedSystem",
        rel="related",
        href=f"/rest/api/uom/ManagedSystem/{SYSTEM}",
    )
    groups(mock_hmc, ET.tostring(root, encoding="unicode"))


@pytest.mark.parametrize(
    "field", ["GroupName", "GroupSerialID", "UniqueDeviceID", "parent", None]
)
async def test_delete_checks_selected_group_before_repository_write(mock_hmc, field):
    from hmcpctl.operations.storage.optical import delete_media_repository

    observed_group(mock_hmc)
    path = f"{GROUPS}/{GROUP}"
    detail = mock_hmc.get(path).respond(
        200, text=media_detail(field), headers={"ETag": '"etag-1"'}
    )
    post = mock_hmc.post(path).respond(200, text=media_detail(None))
    async with client() as hmc:
        if field:
            with pytest.raises(api.HMCError):
                await delete_media_repository(hmc, VIOS, GROUP)
        else:
            await delete_media_repository(hmc, VIOS, GROUP)
    assert post.called == (field is None)
    assert detail.call_count == (2 if field is None else 1)


@pytest.mark.parametrize(
    "stage", ["repository", "collision", "transfer", "visibility", "valid"]
)
@pytest.mark.parametrize("field", ["GroupSerialID", "parent", "identity"])
async def test_upload_keeps_selected_group_through_visibility(
    mock_hmc, tmp_path, monkeypatch, stage, field
):
    from unittest.mock import AsyncMock

    import httpx

    from hmcpctl.operations.storage.iso_upload import upload_iso

    observed_group(mock_hmc)
    path = f"{GROUPS}/{GROUP}"
    detail = mock_hmc.get(path).mock(
        side_effect=[
            httpx.Response(
                200,
                text=media_detail(
                    field if stage == step else None, visible=step == "visibility"
                ),
            )
            for step in ("repository", "collision", "transfer", "visibility")
        ]
    )
    staged = tmp_path / "test.iso"
    staged.write_bytes(b"iso")
    download = AsyncMock(return_value=(staged, "digest", 3))
    monkeypatch.setattr(
        "hmcpctl.operations.storage.iso_upload._download_iso_from_url", download
    )
    async with api.HMCClient(make_config(iso_url_allowlist="images.test")) as hmc:
        hmc._web_file_create = AsyncMock(return_value=CLIENT)
        hmc._web_file_upload = AsyncMock()
        hmc._web_file_delete = AsyncMock()
        request = upload_iso(
            hmc, VIOS, GROUP, "test.iso", "https://images.test/test.iso"
        )
        if stage == "valid":
            assert (await request).status == "uploaded"
        else:
            with pytest.raises(api.HMCError):
                await request
        assert download.called == (stage not in {"collision", "repository"})
        assert hmc._web_file_create.called == (stage in {"visibility", "valid"})
        assert hmc._web_file_delete.called == hmc._web_file_create.called
        assert (
            detail.call_count
            == {
                "repository": 1,
                "collision": 2,
                "transfer": 3,
                "visibility": 4,
                "valid": 4,
            }[stage]
        )


def upload_observation(*, parent=None, serial=None, device=None, visible=False):
    root = DET.fromstring(media_detail(None, visible=visible))
    group = root.find(".//{*}VolumeGroup")
    if parent:
        ET.SubElement(
            group,
            UOM + "AssociatedManagedSystem",
            rel="related",
            href=f"/rest/api/uom/ManagedSystem/{parent}",
        )
    for field, value in (("GroupSerialID", serial), ("UniqueDeviceID", device)):
        item = group.find(UOM + field)
        if value is None:
            group.remove(item)
        else:
            item.text = value
            item.set("ksv", "V1_3_0")
    return ET.tostring(root, encoding="unicode")


@pytest.mark.parametrize(
    ("stage", "field"),
    [
        (stage, field)
        for stage in ("before_transfer", "during_poll", "after_omission")
        for field in ("parent", "serial", "device")
    ]
    + [("valid", "parent"), ("scoped", "parent")],
)
async def test_upload_retains_late_group_identity(
    mock_hmc, tmp_path, monkeypatch, stage, field
):
    from unittest.mock import AsyncMock

    import httpx

    from hmcpctl.operations.storage.iso_upload import upload_iso

    groups(mock_hmc, upload_observation())
    scope = None
    if stage == "scoped":
        scope = SYSTEM.upper()
        entry = DET.fromstring(partition_feed("VirtualIOServer", VIOS))
        node = entry.find(".//{*}VirtualIOServer")
        node.remove(node.find("{*}AssociatedManagedSystem"))
        mock_hmc.get(f"/rest/api/uom/ManagedSystem/{scope}/VirtualIOServer").respond(
            200, content=ET.tostring(entry)
        )
    original = {"parent": SYSTEM, "serial": "serial-1", "device": "storage-1"}
    changed = {field: CLIENT}
    if stage == "before_transfer":
        reads = [{}, {field: original[field]}, changed]
    elif stage == "during_poll":
        reads = [{}, {}, {}, {field: original[field]}, {}, changed]
    else:
        reads = [
            {"serial": "serial-1"},
            {"parent": SYSTEM},
            {"device": "storage-1"},
            {},
            {**original, "parent": SYSTEM.upper()}
            if stage in {"valid", "scoped"}
            else changed,
        ]
    responses = [
        httpx.Response(
            200,
            text=upload_observation(
                **data, visible=index >= 3 and index == len(reads) - 1
            ),
        )
        for index, data in enumerate(reads)
    ]
    if stage == "before_transfer":
        responses.append(httpx.Response(200, text=upload_observation(visible=True)))
    detail = mock_hmc.get(f"{GROUPS}/{GROUP}").mock(side_effect=responses)
    staged = tmp_path / "test.iso"
    staged.write_bytes(b"iso")
    monkeypatch.setattr(
        "hmcpctl.operations.storage.iso_upload._download_iso_from_url",
        AsyncMock(return_value=(staged, "digest", 3)),
    )
    monkeypatch.setattr(
        "hmcpctl.operations.storage.iso_upload.VISIBILITY_POLL_SECONDS", 0
    )
    async with api.HMCClient(make_config(iso_url_allowlist="images.test")) as hmc:
        hmc._web_file_create = AsyncMock(return_value=CLIENT)
        hmc._web_file_upload = AsyncMock()
        hmc._web_file_delete = AsyncMock()
        request = upload_iso(
            hmc,
            VIOS,
            GROUP,
            "test.iso",
            "https://images.test/test.iso",
            system_name_or_uuid=scope,
        )
        if stage in {"valid", "scoped"}:
            assert (await request).status == "uploaded"
        else:
            with pytest.raises(api.HMCError):
                await request
        assert hmc._web_file_create.called == (stage != "before_transfer")
        assert hmc._web_file_delete.called == hmc._web_file_create.called
        assert detail.call_count == len(reads)
        assert not staged.exists()


@pytest.mark.parametrize(
    "case",
    [
        "vios",
        "self",
        "origin",
        "duplicate",
        "partial",
        "page",
        "no_repository",
        "empty_repository_list",
        "not_found",
        "no_content",
        "empty_body",
    ],
)
async def test_upload_rejects_unverified_first_lookup(mock_hmc, monkeypatch, case):
    from unittest.mock import AsyncMock

    import httpx

    from hmcpctl.operations.storage.iso_upload import upload_iso

    observed_group(mock_hmc)
    path = f"{GROUPS}/{GROUP}"
    xml = media_detail(None)
    entry = DET.fromstring(xml)
    group = entry.find(".//{*}VolumeGroup")
    headers = {
        "partial": {"Content-Range": "bytes 0-100/200"},
        "page": {"Link": '<?page=2>; rel="next"'},
    }.get(case, {})
    if case == "vios":
        ET.SubElement(
            group,
            UOM + "AssociatedVirtualIOServer",
            rel="related",
            href=f"/rest/api/uom/VirtualIOServer/{CLIENT}",
        )
    elif case in {"self", "origin"}:
        link = entry.find("{*}link[@rel='SELF']")
        link.set(
            "href",
            f"{GROUPS}/{CLIENT}" if case == "self" else f"https://other.test{path}",
        )
    elif case == "no_repository":
        group.remove(group.find("{*}MediaRepositories"))
    elif case == "empty_repository_list":
        group.find("{*}MediaRepositories").clear()
    body = ET.tostring(entry, encoding="unicode")
    if case == "duplicate":
        body = feed(path, xml, xml)
    status = {"not_found": 404, "no_content": 204}.get(case, 200)
    if status != 200 or case == "empty_body":
        body = ""
    route = mock_hmc.get(path).mock(
        side_effect=[
            httpx.Response(status, text=body, headers=headers),
            httpx.Response(200, text=xml),
        ]
    )
    download = AsyncMock(side_effect=AssertionError("must refuse before downloading"))
    monkeypatch.setattr(
        "hmcpctl.operations.storage.iso_upload._download_iso_from_url", download
    )
    missing = case in {
        "no_repository",
        "empty_repository_list",
        "not_found",
        "no_content",
        "empty_body",
    }
    async with api.HMCClient(make_config(iso_url_allowlist="images.test")) as hmc:
        hmc._web_file_create = AsyncMock()
        with pytest.raises(ValueError if missing else api.HMCError) as caught:
            await upload_iso(
                hmc, VIOS, GROUP, "test.iso", "https://images.test/test.iso"
            )
        if missing:
            assert "holds no media repository" in str(caught.value)
        assert route.call_count == 1
        download.assert_not_awaited()
        hmc._web_file_create.assert_not_awaited()
