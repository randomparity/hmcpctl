"""Replay the checked-in HMC envelopes through the guarded public storage client."""

from __future__ import annotations

import copy
import json
import xml.etree.ElementTree as ET  # nosec B405

import httpx
import pytest
from conftest import make_config, volume_group_with_repository
from defusedxml import ElementTree as DET
from storage.volume_group_fixtures import (
    DISK,
    GROUP,
    GROUP_PATH,
    GROUPS,
    INVENTORY_VIOS_PATH,
    PEERS,
    SYSTEM,
    VIOS,
    VIOS_PATH,
    capture,
    change,
    eligible_vios,
    extended_group,
    feed,
    pv_element,
    release_virtual_disk_mapping,
    respond,
    serialized,
)

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.volume_groups import delete_volume_group
from hmcpctl.xmlutil import ATOM_NS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "extend",
        "unchanged capture",
        "with media",
        "annotated media",
        "uncertain reordered media",
        "accepted changed medium",
        "accepted changed size",
        "supplementary changed size",
        "uncertain changed medium",
        "all occupied",
        "missing transport",
        "changed local name",
        "wrong added identity",
        "wrong added secondary identity",
        "contradictory backing",
        "duplicate Atom",
        "shared rootvg device",
    ],
)
async def test_captured_extend(mock_hmc, case):
    group = (
        volume_group_with_repository()
        if case
        in (
            "with media",
            "annotated media",
            "uncertain reordered media",
            "accepted changed medium",
            "accepted changed size",
            "supplementary changed size",
            "uncertain changed medium",
        )
        else capture("rest-volume-group")
    )
    entry = eligible_vios()
    repo = DET.fromstring(group).find(
        ".//{*}MediaRepositories/{*}VirtualMediaRepository"
    )
    if case == "annotated media":
        for field in (
            "RepositoryName",
            "RepositorySize",
            "MediaName",
            "MediaUDID",
            "Size",
            "MountType",
        ):
            for scalar in repo.findall(".//{*}" + field):
                scalar.set("ksv", "V1_14_0")
    if case == "supplementary changed size":
        change(repo.find(".//{*}VirtualOpticalMedia"), "Size", "1.2345")
    if repo is not None:
        entry.find(".//{*}MediaRepositories").append(copy.deepcopy(repo))
    if case == "all occupied":
        change(pv_element(entry, DISK), "AvailableForUsage", "false")
    peer = copy.deepcopy(entry)
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    if case != "contradictory backing":
        release_virtual_disk_mapping(mapping)
    listing = feed(GROUPS, group)
    if case == "missing transport":
        pv = pv_element(entry, DISK)
        pv.remove(pv.find("{*}IsISCSIBacked"))
    if case == "changed local name":
        change(pv_element(peer, DISK), "VolumeName", "different-name")
    if case == "contradictory backing":
        change(
            mapping.find(".//{*}VirtualSCSIMapping/{*}ServerAdapter"),
            "BackingDeviceName",
            "other",
        )
    if case == "duplicate Atom":
        metadata = entry.find(".//{*}VirtualIOServer/{*}Metadata")
        metadata.append(copy.deepcopy(metadata.find("{*}Atom")))
    if case == "shared rootvg device":
        rootvg = group.replace("clientvg1", "rootvg").replace("dev-299", "root-alias")
        rootvg = rootvg.replace(GROUP, SYSTEM).replace(GROUP.upper(), SYSTEM.upper())
        listing = feed(GROUPS, group, rootvg)
    respond(
        mock_hmc,
        VIOS_PATH,
        capture("rest-vios-entry")
        if case == "unchanged capture"
        else serialized(entry),
    )
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(peer)))
    respond(mock_hmc, GROUPS, listing)
    after = extended_group(
        entry,
        identity="replaced" if case == "wrong added identity" else None,
        original=group,
    )
    if case == "annotated media":
        after_tree = DET.fromstring(after)
        for field in (
            "RepositoryName",
            "RepositorySize",
            "MediaName",
            "MediaUDID",
            "Size",
            "MountType",
        ):
            for scalar in after_tree.findall(".//{*}" + field):
                scalar.set("ksv", "V1_14_0")
        after = serialized(after_tree)
    if case == "wrong added secondary identity":
        changed = DET.fromstring(after)
        change(pv_element(changed, DISK), "VolumeUniqueID", "different-volume")
        after = serialized(changed)
    if case in (
        "with media",
        "annotated media",
        "uncertain reordered media",
        "accepted changed medium",
        "accepted changed size",
        "uncertain changed medium",
    ):
        reordered = DET.fromstring(after)
        media = reordered.find(".//{*}OpticalMedia")
        first = media.find("{*}VirtualOpticalMedia")
        media.remove(first)
        media.append(first)
        if "changed medium" in case:
            change(first, "MediaUDID", "different-medium")
        if case == "accepted changed size":
            change(first, "Size", "1.2345")
        after = serialized(reordered)
    detail = mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=group),
            httpx.Response(200, text=group, headers={"ETag": '"1"'}),
            httpx.Response(200, text=after),
        ]
    )
    post = mock_hmc.post(GROUP_PATH).mock(
        return_value=httpx.Response(
            500 if case.startswith("uncertain") else 200, text=group
        )
    )
    errors = {
        "uncertain reordered media": "readback shows physical volumes",
        "accepted changed medium": "changed repositories",
        "accepted changed size": "changed repositories",
        "supplementary changed size": "disagree about repository ownership",
        "uncertain changed medium": "state unverified.*changed repositories",
        "unchanged capture": "StoragePools and VolumeGroup inventory disagree",
        "all occupied": "does not report.*available",
        "missing transport": "cannot determine",
        "changed local name": "name and device identity",
        "wrong added identity": "changed disk identities.*dev-368",
        "wrong added secondary identity": "changed disk identities.*dev-368",
        "contradictory backing": "conflicting backing identities",
        "duplicate Atom": "ambiguous Atom",
        "shared rootvg device": "conflicting physical-volume ownership",
    }
    async with HMCClient(make_config()) as hmc:
        if case in ("extend", "with media", "annotated media"):
            result = await hmc.extend_volume_group(VIOS, GROUP, [DISK])
            pvs = result["Resource"]["PhysicalVolumes"]["PhysicalVolume"]
            assert {(pv["VolumeName"], pv["UniqueDeviceID"]) for pv in pvs} == {
                ("dev-299", "<REDACTED-DEVID>"),
                (DISK, f"fixture-{DISK}"),
            }
        else:
            with pytest.raises((HMCError, ValueError), match=errors[case]):
                await hmc.extend_volume_group(VIOS, GROUP, [DISK])
    assert post.call_count == (
        case
        in (
            "extend",
            "with media",
            "annotated media",
            "wrong added identity",
            "wrong added secondary identity",
            "uncertain reordered media",
            "accepted changed medium",
            "accepted changed size",
            "uncertain changed medium",
        )
    )
    if post.called:
        assert detail.call_count == 3
        assert [
            pv.findtext("{*}VolumeName")
            for pv in DET.fromstring(post.calls.last.request.content).findall(
                ".//{*}PhysicalVolumes/{*}PhysicalVolume"
            )
        ] == ["dev-299", DISK]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reduce", "delete", "wrong empty feed"])
async def test_captured_reduce_and_delete(mock_hmc, operation):
    group = capture("rest-volume-group")
    vios = eligible_vios()
    change(pv_element(vios, DISK), "AvailableForUsage", "false")
    release_virtual_disk_mapping(vios)
    before = extended_group(vios) if operation == "reduce" else group
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    mock_hmc.get(GROUPS).mock(
        side_effect=[
            httpx.Response(200, text=feed(GROUPS, before)),
            httpx.Response(
                200, text=feed(PEERS if operation == "wrong empty feed" else GROUPS)
            ),
        ]
    )
    mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=before),
            httpx.Response(200, text=before, headers={"ETag": '"one"'}),
            httpx.Response(200, text=group),
        ]
    )
    post = mock_hmc.post(GROUP_PATH).mock(return_value=httpx.Response(200, text=group))
    delete = mock_hmc.delete(GROUP_PATH).mock(return_value=httpx.Response(204))
    async with HMCClient(make_config()) as hmc:
        if operation == "reduce":
            result = await hmc.reduce_volume_group(VIOS, GROUP, DISK)
            assert (
                result["Resource"]["PhysicalVolumes"]["PhysicalVolume"]["VolumeName"]
                == "dev-299"
            )
        elif operation == "delete":
            assert (
                await hmc.delete_volume_group(VIOS, GROUP, acknowledge_data_loss=True)
                is None
            )
        else:
            with pytest.raises(HMCError, match="state unverified.*SELF link"):
                await hmc.delete_volume_group(VIOS, GROUP, acknowledge_data_loss=True)
    assert post.call_count == (operation == "reduce")
    assert delete.call_count == (operation != "reduce")


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["name", "system", "uuid", "ambiguous detail"])
async def test_storage_operation_checks_authorized_selector(mock_hmc, conflict):
    entry = capture("rest-vios-entry")
    detail = DET.fromstring(entry)
    vios = detail.find(".//{*}VirtualIOServer")
    if conflict == "name":
        change(vios, "PartitionName", "other-vios")
    elif conflict == "system":
        vios.find("{*}AssociatedManagedSystem").set(
            "href", f"/rest/api/uom/ManagedSystem/{GROUP}"
        )
    elif conflict == "uuid":
        change(vios, "PartitionUUID", GROUP)
    respond(mock_hmc, PEERS, feed(PEERS, entry))
    respond(
        mock_hmc,
        INVENTORY_VIOS_PATH,
        feed(INVENTORY_VIOS_PATH, entry, entry)
        if conflict == "ambiguous detail"
        else serialized(detail),
    )
    delete = mock_hmc.delete(f"{INVENTORY_VIOS_PATH}/VolumeGroup/{GROUP}")
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(
            HMCError, match="authorized target|conflicting identity|exactly one"
        ):
            await delete_volume_group(
                hmc,
                "sys-R1-vios1",
                GROUP,
                acknowledge_data_loss=True,
                system_name_or_uuid=SYSTEM,
            )
    assert not delete.called


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["reduce", "delete"])
@pytest.mark.parametrize(
    "conflict",
    [
        "member identity",
        "missing PartitionUUID",
        "missing type",
        "wrong type",
        "missing name",
        "missing system",
        "grouped name",
        "grouped system",
    ],
)
async def test_captured_destructive_inputs_require_consistent_identity(
    mock_hmc, operation, conflict
):
    vios = eligible_vios()
    change(pv_element(vios, DISK), "AvailableForUsage", "false")
    release_virtual_disk_mapping(vios)
    group = extended_group(vios)
    resource = vios.find(".//{*}VirtualIOServer")
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    if conflict == "member identity":
        change(pv_element(vios, DISK), "UniqueDeviceID", "different")
    elif conflict.startswith("missing "):
        key = {
            "missing PartitionUUID": "PartitionUUID",
            "missing type": "PartitionType",
            "missing name": "PartitionName",
            "missing system": "AssociatedManagedSystem",
        }[conflict]
        resource.remove(resource.find("{*}" + key))
    elif conflict == "wrong type":
        change(resource, "PartitionType", "AIX/Linux")
    elif conflict == "grouped name":
        change(mapping.find(".//{*}VirtualIOServer"), "PartitionName", "other-vios")
    else:
        mapping.find(".//{*}VirtualIOServer/{*}AssociatedManagedSystem").set(
            "href", f"/rest/api/uom/ManagedSystem/{GROUP}"
        )
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, GROUPS, feed(GROUPS, group))
    respond(mock_hmc, GROUP_PATH, group)
    post = mock_hmc.post(GROUP_PATH)
    delete = mock_hmc.delete(GROUP_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(
            HMCError,
            match="physical inventory|incomplete partition|managed system|authorized target|missing or ambiguous|partition type differs",
        ):
            if operation == "reduce":
                await hmc.reduce_volume_group(VIOS, GROUP, DISK)
            else:
                await hmc.delete_volume_group(VIOS, GROUP, acknowledge_data_loss=True)
    assert not post.called and not delete.called


@pytest.mark.parametrize(
    "name",
    [
        "rest-vios-entry",
        "rest-vios-scsi-mapping",
        "rest-ms-vios-feed-media",
        "rest-volume-group",
    ],
)
def test_actual_inventory_views_and_same_resource_node(name):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    raw = capture(name)
    root = DET.fromstring(raw)
    request = next(
        link.get("href")
        for link in root.findall(f"{{{ATOM_NS}}}link")
        if link.get("rel", "").casefold() == "self"
    )
    collection = name == "rest-ms-vios-feed-media"
    kind = "VolumeGroup" if name == "rest-volume-group" else "VirtualIOServer"
    ((node, entry),) = parsed_inventory(
        raw.encode(), request, kind, collection=collection
    )
    assert node.tag.endswith("}" + kind)
    assert entry["ResourceType"] == kind
    if kind == "VolumeGroup":
        ((bare, bare_entry),) = parsed_inventory(ET.tostring(node), request, kind)
        assert bare.tag == node.tag
        assert bare_entry["Resource"] == entry["Resource"]


@pytest.mark.parametrize(
    "change",
    [
        "wrong origin",
        "projection",
        "empty href",
        "foreign field",
        "duplicate group identity",
        "child on scalar",
        "content type",
        "unexpected scalar attribute",
        "xml base",
    ],
)
def test_capture_rejects_conflicting_storage_identity(change):
    from hmcpctl.client.volume_group_inventory import parsed_inventory

    root = DET.fromstring(capture("rest-volume-group"))
    group = root.find(".//{*}content")[0]
    link = root.find(f"{{{ATOM_NS}}}link")
    request = link.get("href")
    if change == "wrong origin":
        link.set("href", request.replace("hmc.test", "elsewhere.test"))
    elif change == "projection":
        link.set("href", request + "?page=2")
    elif change == "empty href":
        link.set("href", "")
    elif change == "foreign field":
        group.find("{*}VirtualDisks").tag = "{urn:example}VirtualDisks"
    elif change == "duplicate group identity":
        group.append(copy.deepcopy(group.find("{*}GroupSerialID")))
    elif change == "child on scalar":
        group.find("{*}UniqueDeviceID").append(copy.deepcopy(group.find("{*}Metadata")))
    elif change == "content type":
        root.find(".//{*}content").set(
            "type", "application/vnd.ibm.powervm.uom+xml; type=VirtualIOServer"
        )
    elif change == "unexpected scalar attribute":
        group.find("{*}GroupSerialID").set("href", "/other")
    else:
        root.set(
            "{http://www.w3.org/XML/1998/namespace}base", "https://elsewhere.test/"
        )
    with pytest.raises(HMCError):
        parsed_inventory(ET.tostring(root), request, "VolumeGroup")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "GroupSerialID",
        "UniqueDeviceID",
        "ReservePolicy",
        "ReservePolicyAlgorithm",
        "AvailableForUsage",
    ],
)
@pytest.mark.parametrize("phase", ["prepared", "accepted", "uncertain"])
async def test_captured_stable_storage_identity_before_and_after_submit(
    mock_hmc, field, phase
):
    vios = eligible_vios()
    group = capture("rest-volume-group")
    changed = DET.fromstring(group if phase == "prepared" else extended_group(vios))
    target = (
        changed.find(".//{*}content")[0]
        if field in ("GroupSerialID", "UniqueDeviceID")
        else pv_element(changed, "dev-299")
    )
    change(target, field, "different")
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, GROUPS, feed(GROUPS, group))
    mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=group),
            httpx.Response(
                200,
                text=serialized(changed) if phase == "prepared" else group,
                headers={"ETag": '"one"'},
            ),
            httpx.Response(200, text=serialized(changed)),
        ]
    )
    post = mock_hmc.post(GROUP_PATH).mock(
        return_value=httpx.Response(500 if phase == "uncertain" else 200, text=group)
    )
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(
            (ValueError, HMCError),
            match="changed since|unverified|partial|conflicting availability",
        ):
            await hmc.extend_volume_group(VIOS, GROUP, [DISK])
    assert post.call_count == (phase != "prepared")


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["VIOS name", "managed system name"])
async def test_scoped_name_is_unique_in_both_directions(
    mock_hmc, monkeypatch, selector
):
    original = capture("rest-vios-entry")
    renamed = DET.fromstring(original)
    change(renamed.find(".//{*}VirtualIOServer"), "PartitionName", "other-vios")
    respond(mock_hmc, PEERS, feed(PEERS, original, serialized(renamed)))

    async def systems(_, *, require_complete):
        assert require_complete
        return [
            {"UUID": SYSTEM, "SystemName": "authorized"},
            {"UUID": SYSTEM.upper(), "SystemName": "other"},
        ]

    if selector == "managed system name":
        monkeypatch.setattr(HMCClient, "_system_summaries", systems)
    delete = mock_hmc.delete(GROUP_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="duplicate VIOS|conflicting names"):
            await delete_volume_group(
                hmc,
                "sys-R1-vios1",
                GROUP,
                system_name_or_uuid=SYSTEM if selector == "VIOS name" else "authorized",
                acknowledge_data_loss=True,
            )
    assert not delete.called


@pytest.mark.parametrize(
    "observation",
    [
        "last-page",
        "first-page",
        "qualified href",
        "member availability",
        "child group owner",
    ],
)
def test_qualified_capture_evidence_refuses_contradictions(observation):
    from hmcpctl.client.volume_group_inventory import parsed_inventory
    from hmcpctl.documents.storage import volume_group_state

    if observation in ("last-page", "first-page"):
        root = DET.fromstring(feed(GROUPS, capture("rest-volume-group")))
        ET.SubElement(
            root,
            f"{{{ATOM_NS}}}link",
            {"rel": observation.split("-")[0], "href": GROUPS + "?page=2"},
        )
        with pytest.raises(HMCError):
            parsed_inventory(
                ET.tostring(root),
                "https://hmc.test" + GROUPS,
                "VolumeGroup",
                collection=True,
            )
    elif observation == "qualified href":
        root = DET.fromstring(capture("rest-vios-entry"))
        link = root.find(".//{*}StoragePools/{*}link")
        href = link.attrib.pop("href")
        link.set("{urn:example}href", href)
        with pytest.raises(HMCError):
            parsed_inventory(
                ET.tostring(root), "https://hmc.test" + VIOS_PATH, "VirtualIOServer"
            )
    elif observation == "child group owner":
        root = DET.fromstring(capture("rest-volume-group"))
        disks = root.find(".//{*}VirtualDisks")
        ns = disks.tag.split("}")[0] + "}"
        disk = ET.SubElement(disks, ns + "VirtualDisk")
        ET.SubElement(disk, ns + "DiskName").text = "retained"
        ET.SubElement(
            disk, ns + "VolumeGroup", {"rel": "related", "href": GROUPS + "/" + SYSTEM}
        )
        with pytest.raises(HMCError):
            parsed_inventory(
                ET.tostring(root), "https://hmc.test" + GROUP_PATH, "VolumeGroup"
            )
    else:
        root = DET.fromstring(capture("rest-volume-group"))
        change(pv_element(root, "dev-299"), "AvailableForUsage", "true")
        with pytest.raises(HMCError):
            ((_, entry),) = parsed_inventory(
                ET.tostring(root), "https://hmc.test" + GROUP_PATH, "VolumeGroup"
            )
            volume_group_state(entry, GROUP, "membership update")


def test_repository_state_ignores_only_media_order():
    from hmcpctl.documents.storage import volume_group_state
    from hmcpctl.xmlutil import parse_feed

    row = parse_feed(volume_group_with_repository())[0]
    changed = copy.deepcopy(row)
    media = changed["Resource"]["MediaRepositories"]["VirtualMediaRepository"][
        "OpticalMedia"
    ]["VirtualOpticalMedia"]
    media.reverse()

    def state(value):
        return volume_group_state(value, GROUP, "membership update")

    assert state(row) == state(changed)
    media[0]["MediaUDID"] = "other"
    assert state(row) != state(changed)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unreadable",
    [None, {}, {"UUID": GROUP}, {"SystemName": "other", "UUID": "invalid"}],
)
async def test_named_system_requires_identified_competing_rows(
    mock_hmc, monkeypatch, unreadable
):
    async def systems(_, *, require_complete):
        assert require_complete
        return [{"SystemName": "selected", "UUID": SYSTEM}, unreadable]

    monkeypatch.setattr(HMCClient, "_system_summaries", systems)
    delete = mock_hmc.delete(GROUP_PATH)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError, match="incomplete managed-system"):
            await delete_volume_group(
                hmc,
                VIOS,
                GROUP,
                system_name_or_uuid="selected",
                acknowledge_data_loss=True,
            )
    assert not delete.called


@pytest.mark.asyncio
@pytest.mark.parametrize("by_name", [True, False])
async def test_search_requires_unique_name_in_independent_system_feed(
    mock_hmc, by_name
):
    vios = eligible_vios()
    release_virtual_disk_mapping(vios)
    original = serialized(vios)
    peer_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    peer_path = f"/rest/api/uom/VirtualIOServer/{peer_uuid.upper()}"
    peer = DET.fromstring(
        original.replace(VIOS, peer_uuid).replace(VIOS.upper(), peer_uuid.upper())
    )
    body = peer.find(".//{*}VirtualIOServer")
    for key in ("PhysicalVolumes", "StoragePools", "MediaRepositories"):
        collection = body.find("{*}" + key)
        if collection is not None:
            for child in list(collection):
                if not child.tag.endswith("}Metadata"):
                    collection.remove(child)
    group = capture("rest-volume-group")
    search = "/rest/api/uom/VirtualIOServer/search/(PartitionName==sys-R1-vios1)"
    respond(mock_hmc, search, feed(search, original))
    respond(mock_hmc, PEERS, feed(PEERS, original, serialized(peer)))
    vios_path = INVENTORY_VIOS_PATH if by_name else VIOS_PATH
    groups = vios_path + "/VolumeGroup"
    respond(mock_hmc, vios_path, original)
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    respond(mock_hmc, vios_path + "?group=ViosSCSIMapping", serialized(mapping))
    respond(
        mock_hmc,
        peer_path + "?group=ViosSCSIMapping",
        serialized(mapping)
        .replace(VIOS, peer_uuid)
        .replace(VIOS.upper(), peer_uuid.upper()),
    )
    respond(mock_hmc, peer_path + "/VolumeGroup", feed(peer_path + "/VolumeGroup"))
    respond(mock_hmc, groups + "/" + GROUP, group)
    mock_hmc.get(groups).mock(
        side_effect=[
            httpx.Response(200, text=feed(groups, group)),
            httpx.Response(200, text=feed(groups)),
        ]
    )
    delete = mock_hmc.delete(groups + "/" + GROUP).mock(
        return_value=httpx.Response(204)
    )
    async with HMCClient(make_config()) as hmc:
        if by_name:
            with pytest.raises(HMCError, match="ambiguous in the managed-system"):
                await delete_volume_group(
                    hmc, "sys-R1-vios1", GROUP, acknowledge_data_loss=True
                )
        else:
            await delete_volume_group(hmc, VIOS, GROUP, acknowledge_data_loss=True)
    assert delete.call_count == (not by_name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "missing mapped disk",
        "missing repository",
        "secondary volume ID",
        "attribute target",
        "equivalent disk link",
        "mapping agrees",
        "mapping conflicts",
        "mapping target ID conflict",
    ],
)
async def test_extend_reconciles_captured_storage_evidence(mock_hmc, case):
    before = DET.fromstring(capture("rest-volume-group"))
    vios = eligible_vios()
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    backing = mapping.find(".//{*}Storage/{*}VirtualDisk")
    namespace = backing.tag.rpartition("}")[0] + "}"
    ET.SubElement(
        backing, namespace + "VolumeGroup", {"href": GROUP_PATH, "rel": "related"}
    )
    if case in (
        "equivalent disk link",
        "attribute target",
        "mapping agrees",
        "mapping conflicts",
        "mapping target ID conflict",
    ):
        before.find(".//{*}VirtualDisks").append(copy.deepcopy(backing))
    if case in ("mapping agrees", "mapping conflicts", "mapping target ID conflict"):
        embedded = copy.deepcopy(mapping.find(".//{*}VirtualSCSIMapping"))
        if case == "mapping target ID conflict":
            change(
                embedded.find("{*}TargetDevice")[0],
                "UniqueDeviceID",
                "different-target-id",
            )
        if case == "mapping conflicts":
            other = embedded.find("{*}Storage/{*}VirtualDisk")
            change(other, "DiskName", "another-disk")
            change(other, "UniqueDeviceID", "another-disk-id")
            change(
                embedded.find("{*}ServerAdapter"), "BackingDeviceName", "another-disk"
            )
            before.find(".//{*}VirtualDisks").append(copy.deepcopy(other))
        vios.find(".//{*}VirtualSCSIMappings").append(embedded)
    if case == "attribute target":
        target = mapping.find(".//{*}TargetDevice")[0]
        name = target.find("{*}TargetName")
        target.set("TargetName", name.text)
        for child in list(target):
            target.remove(child)
    elif case not in (
        "missing mapped disk",
        "equivalent disk link",
        "mapping agrees",
        "mapping conflicts",
        "mapping target ID conflict",
    ):
        release_virtual_disk_mapping(mapping)
    if case == "secondary volume ID":
        change(pv_element(vios, "dev-299"), "VolumeUniqueID", "another-volume")
    if case == "missing repository":
        repo = DET.fromstring(volume_group_with_repository()).find(
            ".//{*}VirtualMediaRepository"
        )
        vios.find(".//{*}MediaRepositories").append(repo)
    group = serialized(before)
    after = DET.fromstring(extended_group(vios, original=group))
    if case == "equivalent disk link":
        after.find(".//{*}VirtualDisk/{*}VolumeGroup").set(
            "href", "https://hmc.test" + GROUP_PATH
        )
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, GROUPS, feed(GROUPS, group))
    mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=group),
            httpx.Response(200, text=group, headers={"ETag": '"one"'}),
            httpx.Response(200, text=serialized(after)),
        ]
    )
    post = mock_hmc.post(GROUP_PATH).mock(return_value=httpx.Response(200, text=group))
    async with HMCClient(make_config()) as hmc:
        if case in ("equivalent disk link", "mapping agrees"):
            result = await hmc.extend_volume_group(VIOS, GROUP, [DISK])
            assert result["Resource"]["VirtualDisks"]["VirtualDisk"]["VolumeGroup"][
                "href"
            ] == (
                "https://hmc.test" + GROUP_PATH
                if case == "equivalent disk link"
                else GROUP_PATH
            )
        else:
            message = {
                "missing mapped disk": "cannot attribute mapped",
                "missing repository": "repository ownership",
                "secondary volume ID": "differs from the VIOS physical inventory",
                "attribute target": "TargetName",
                "mapping conflicts": "mapping .*conflicting storage identities",
                "mapping target ID conflict": "mapping .*conflicting storage identities",
            }[case]
            with pytest.raises(HMCError, match=message):
                await hmc.extend_volume_group(VIOS, GROUP, [DISK])
    assert post.call_count == (case in ("equivalent disk link", "mapping agrees"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "named system",
        "repeated UUID",
        "equivalent UUID",
        "distinct UUID",
        "conflicting name",
        "partial quick",
        "different system name",
        "SystemName",
        "UUID",
    ],
)
async def test_system_quick_http_evidence_precedes_delete(mock_hmc, case):
    quick = capture("rest-ms-quick-all")
    if case in ("SystemName", "UUID"):
        field = f'"{case}":'
        assert field in quick
        quick = quick.replace(field, field + '"conflicting-fixture-value",' + field, 1)
    if case in (
        "repeated UUID",
        "equivalent UUID",
        "distinct UUID",
        "conflicting name",
    ):
        rows = json.loads(quick)
        row = next(row for row in rows if row["SystemName"] == "sys-R1")
        repeated = dict(row)
        if case in ("equivalent UUID", "conflicting name"):
            repeated["UUID"] = row["UUID"].upper()
        if case == "distinct UUID":
            repeated["UUID"] = "ffffffff-abcd-4ef0-8abc-000000000003"
        if case == "conflicting name":
            repeated["SystemName"] = "other-system"
        rows.append(repeated)
        quick = json.dumps(rows)
    path = "/rest/api/uom/ManagedSystem/quick/All"
    mock_hmc.get(path).mock(
        return_value=httpx.Response(
            200,
            text=quick,
            headers={"Link": "<" + path + '?page=2>; rel="next"'}
            if case == "partial quick"
            else {},
        )
    )
    vios = eligible_vios()
    if case == "different system name":
        change(vios.find(".//{*}VirtualIOServer"), "SystemName", "another-system")
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    respond(mock_hmc, INVENTORY_VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(
        mock_hmc, INVENTORY_VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping)
    )
    group = capture("rest-volume-group")
    groups = INVENTORY_VIOS_PATH + "/VolumeGroup"
    mock_hmc.get(groups).mock(
        side_effect=[
            httpx.Response(200, text=feed(groups, group)),
            httpx.Response(200, text=feed(groups)),
        ]
    )
    respond(mock_hmc, groups + "/" + GROUP, group)
    delete = mock_hmc.delete(groups + "/" + GROUP).mock(
        return_value=httpx.Response(204)
    )
    selected = case in ("named system", "repeated UUID", "equivalent UUID")
    async with HMCClient(make_config()) as hmc:
        if selected:
            await delete_volume_group(
                hmc,
                VIOS,
                GROUP,
                system_name_or_uuid="sys-R1",
                acknowledge_data_loss=True,
            )
        else:
            with pytest.raises(
                (HMCError, ValueError),
                match="incomplete quick summary|system name conflicts|duplicate fields|Ambiguous managed-system name|conflicting names",
            ):
                await delete_volume_group(
                    hmc,
                    VIOS,
                    GROUP,
                    system_name_or_uuid="sys-R1",
                    acknowledge_data_loss=True,
                )
    assert delete.call_count == selected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 500])
@pytest.mark.parametrize(
    "case",
    [
        "retained backing",
        "annotated group name",
        "annotated GroupSerialID",
        "annotated UniqueDeviceID",
        "later result",
        "first result",
    ],
)
async def test_delete_readback_checks_backing_identity_and_offset(
    mock_hmc, case, status
):
    vios = eligible_vios()
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    group = capture("rest-volume-group")
    replacement = group.replace(GROUP, SYSTEM).replace(GROUP.upper(), SYSTEM.upper())
    observed = DET.fromstring(replacement)
    resource = observed.find(".//{*}content")[0]
    retained = {
        "annotated group name": "GroupName",
        "annotated GroupSerialID": "GroupSerialID",
        "annotated UniqueDeviceID": "UniqueDeviceID",
    }.get(case)
    for key in ("GroupName", "GroupSerialID", "UniqueDeviceID"):
        if retained == key:
            resource.find("{*}" + key).set("ksv", "V1_14_0")
        elif retained is not None or key == "GroupName":
            change(resource, key, "different-" + key)
    retained_row = case == "retained backing" or retained is not None
    after = DET.fromstring(
        feed(GROUPS, serialized(observed)) if retained_row else feed(GROUPS)
    )
    ET.SubElement(after, "{http://a9.com/-/spec/opensearch/1.1/}startIndex").text = (
        "2" if case == "later result" else "1"
    )
    mock_hmc.get(GROUPS).mock(
        side_effect=[
            httpx.Response(200, text=feed(GROUPS, group)),
            httpx.Response(200, text=serialized(after)),
        ]
    )
    respond(mock_hmc, GROUP_PATH, group)
    delete = mock_hmc.delete(GROUP_PATH).mock(return_value=httpx.Response(status))
    async with HMCClient(make_config()) as hmc:
        if case == "first result" and status == 204:
            await hmc.delete_volume_group(VIOS, GROUP, acknowledge_data_loss=True)
        else:
            message = (
                "group backing"
                if retained_row
                else {
                    "later result": "result offset",
                    "first result": "readback shows the group absent",
                }[case]
            )
            with pytest.raises(HMCError, match=message):
                await hmc.delete_volume_group(VIOS, GROUP, acknowledge_data_loss=True)
    assert delete.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 500])
async def test_renamed_group_readback_identifies_both_names(mock_hmc, status):
    vios = eligible_vios()
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    release_virtual_disk_mapping(mapping)
    group = capture("rest-volume-group")
    changed = DET.fromstring(extended_group(vios))
    change(changed.find(".//{*}content")[0], "GroupName", "renamed")
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, PEERS, feed(PEERS, serialized(vios)))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, GROUPS, feed(GROUPS, group))
    mock_hmc.get(GROUP_PATH).mock(
        side_effect=[
            httpx.Response(200, text=group),
            httpx.Response(200, text=group, headers={"ETag": '"one"'}),
            httpx.Response(200, text=serialized(changed)),
        ]
    )
    post = mock_hmc.post(GROUP_PATH).mock(
        return_value=httpx.Response(status, text=group)
    )
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(
            HMCError, match="expected group name 'clientvg1', observed 'renamed'"
        ):
            await hmc.extend_volume_group(VIOS, GROUP, [DISK])
    assert post.call_count == 1
