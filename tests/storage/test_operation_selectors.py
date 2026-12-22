"""Managed-system scoping for VIOS storage operations."""

from __future__ import annotations

import pytest
from conftest import captured_lpar_entry, make_config
from storage.volume_group_fixtures import feed

from hmcpctl.client.core import HMCClient
from hmcpctl.operations.storage.resources import list_volume_groups

SYSTEM_UUID = "00000000-0000-0000-0000-000000000001"
VIOS_UUID = "00000000-0000-0000-0000-000000000002"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, "system-a"])
async def test_vios_selectors_respect_supplied_system(mock_hmc, scope):
    quick = mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        200, json=[{"UUID": SYSTEM_UUID, "SystemName": "system-a"}]
    )
    path = f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/VirtualIOServer"
    vios = captured_lpar_entry(VIOS_UUID, "shared-vios").replace(
        "LogicalPartition", "VirtualIOServer"
    )
    scoped = mock_hmc.get(path).respond(
        200, text='<feed xmlns="http://www.w3.org/2005/Atom">' + vios + "</feed>"
    )
    groups = f"/rest/api/uom/VirtualIOServer/{VIOS_UUID}/VolumeGroup"
    query = mock_hmc.get(groups).respond(200, text=feed(groups))
    async with HMCClient(make_config()) as hmc:
        assert (
            await list_volume_groups(
                hmc, "shared-vios" if scope else VIOS_UUID, system_name_or_uuid=scope
            )
            == []
        )
    assert quick.called == scoped.called == bool(scope)
    assert query.called


VG_UUID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
OTHER_VG = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["rootvg", VG_UUID.upper()])
async def test_volume_group_selector_is_scoped_and_returns_canonical_uuid(selector):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage.resources import create_virtual_disk

    client = AsyncMock()
    client.list_volume_groups.return_value = [
        {"UUID": VG_UUID, "Resource": {"GroupName": "rootvg", "FreeSpace": "bad"}},
        {"UUID": OTHER_VG, "Resource": {"GroupName": "other"}},
    ]
    await create_virtual_disk(client, VIOS_UUID, selector, "disk01", 1024)
    client.list_volume_groups.assert_awaited_once_with(VIOS_UUID)
    client.create_virtual_disk.assert_awaited_once_with(
        VIOS_UUID, VG_UUID, "disk01", 1024
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selector", "rows"),
    [
        ("Rootvg", [{"UUID": VG_UUID, "Resource": {"GroupName": "rootvg"}}]),
        (VG_UUID, [{"UUID": OTHER_VG, "Resource": {"GroupName": "rootvg"}}]),
        ("rootvg", []),
        ("rootvg", [{"UUID": VG_UUID}, {"UUID": OTHER_VG}]),
        ("rootvg", [{"Resource": {"GroupName": "rootvg"}}]),
        ("rootvg", [{"UUID": "../escape", "Resource": {"GroupName": "rootvg"}}]),
        (
            "rootvg",
            [
                {"UUID": VG_UUID, "Resource": {"GroupName": "rootvg"}},
                {"UUID": OTHER_VG, "Resource": {"GroupName": "rootvg"}},
            ],
        ),
        (VG_UUID, [{"UUID": VG_UUID}, {"UUID": VG_UUID}]),
        (
            "rootvg",
            [
                {"UUID": VG_UUID, "Resource": {"GroupName": "rootvg"}},
                {"UUID": OTHER_VG, "Resource": None},
            ],
        ),
        (VG_UUID, [{"UUID": VG_UUID}, {"Resource": {"GroupName": "other"}}]),
    ],
)
async def test_volume_group_resolution_refuses_unproven_identity_before_write(
    selector, rows
):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage.resources import create_virtual_disk

    client = AsyncMock()
    client.list_volume_groups.return_value = rows
    with pytest.raises(ValueError, match="Candidates:.*list-vgs"):
        await create_virtual_disk(client, VIOS_UUID, selector, "disk01", 1024)
    client.create_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
async def test_volume_group_lookup_read_failure_propagates_before_write():
    from unittest.mock import AsyncMock

    from hmcpctl.errors import HMCError
    from hmcpctl.operations.storage.resources import delete_virtual_disk

    client = AsyncMock()
    client.list_volume_groups.side_effect = HMCError("inventory unavailable")
    with pytest.raises(HMCError, match="inventory unavailable"):
        await delete_virtual_disk(client, VIOS_UUID, VG_UUID, "disk01")
    client.delete_virtual_disk.assert_not_awaited()
    client.list_storage_mappings.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "arguments", "client_method", "tail"),
    [
        ("create_media_repository", (1024,), "create_media_repository", (1024,)),
        (
            "create_optical_media",
            ("install.iso", 1024),
            "create_optical_media",
            ("install.iso", 1024),
        ),
        ("delete_media_repository", (), "delete_media_repository", ()),
        (
            "delete_optical_media",
            ("install.iso",),
            "delete_optical_media",
            ("install.iso",),
        ),
        ("get_media_repository", (), "get_media_repository", ()),
        (
            "list_optical_media",
            (),
            "_media_inventory",
            ([{"UUID": VG_UUID, "Resource": {"GroupName": "rootvg"}}], None),
        ),
        ("delete_virtual_disk", ("disk01",), "delete_virtual_disk", ("disk01",)),
    ],
)
async def test_volume_group_operation_resolves_name_before_client_call(
    operation, arguments, client_method, tail
):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage import optical, resources

    client = AsyncMock()
    client.list_volume_groups.return_value = [
        {"UUID": VG_UUID, "Resource": {"GroupName": "rootvg"}}
    ]
    client.list_optical_media.return_value = []
    client._media_inventory.return_value = []
    client.list_optical_mappings.return_value = []
    client.list_storage_mappings.return_value = []
    owner = resources if operation == "delete_virtual_disk" else optical
    await getattr(owner, operation)(client, VIOS_UUID, "rootvg", *arguments)
    getattr(client, client_method).assert_awaited_with(VIOS_UUID, VG_UUID, *tail)


@pytest.mark.asyncio
async def test_volume_group_diagnostics_show_safe_candidates():
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage.resources import resolve_volume_group_uuid

    client = AsyncMock()
    client.list_volume_groups.return_value = [
        {"UUID": VG_UUID, "Resource": {"GroupName": "other\nvg"}}
    ]
    with pytest.raises(ValueError) as raised:
        await resolve_volume_group_uuid(client, VIOS_UUID, "missing")
    message = str(raised.value)
    assert "'other\\nvg'" in message
    assert VG_UUID in message and VIOS_UUID in message
    assert "\n" not in message


LPAR_UUID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
LPAR_HREF = (
    f"https://hmc.test/rest/api/uom/ManagedSystem/{SYSTEM_UUID}"
    f"/LogicalPartition/{LPAR_UUID.upper()}"
)


def _mapping(disk_name="vd-A", partition=True):
    mapping = {"Storage": {"VirtualDisk": {"DiskName": disk_name}}}
    if partition:
        mapping["AssociatedLogicalPartition"] = {"href": LPAR_HREF}
    return mapping


def _growth_client(*mappings):
    from unittest.mock import AsyncMock

    from hmcpctl.client.client_storage import SizeGrowth

    client = AsyncMock()
    client.list_volume_groups.return_value = [
        {"UUID": VG_UUID, "Resource": {"GroupName": "vg-R1"}}
    ]
    client._guarded_mapping_view.return_value = {
        "Resource": {"VirtualSCSIMappings": {"VirtualSCSIMapping": list(mappings)}}
    }
    client.extend_virtual_disk.return_value = SizeGrowth("vd-A", 1, 2)
    return client


@pytest.fixture
def authorizer(monkeypatch):
    from hmcpctl.operations.storage import resources

    calls = []

    async def authorize(hmc, lpar, *, ownership_override, system_name_or_uuid=None):
        calls.append((lpar, ownership_override))
        if lpar == OTHER_VG:
            raise PermissionError("not owned")
        return lpar.lower()

    monkeypatch.setattr(resources, "resolve_and_authorize_lpar_mutation", authorize)
    return calls


async def _extend_disk(client, **kwargs):
    from hmcpctl.operations.storage.resources import extend_virtual_disk

    return await extend_virtual_disk(client, VIOS_UUID, "vg-R1", "vd-A", 2, **kwargs)


@pytest.mark.asyncio
async def test_unmapped_disk_growth_needs_no_partition_owner(authorizer):
    client = _growth_client(_mapping(disk_name="vd-B"))

    result = await _extend_disk(client)

    assert authorizer == []
    assert result.mapped_lpar_uuids == () and not result.rescan_required
    client._guarded_mapping_view.assert_awaited_once_with(VIOS_UUID)
    args = client.extend_virtual_disk.await_args
    assert args.args == (VIOS_UUID, VG_UUID, "vd-A", 2)
    assert callable(args.kwargs["partition_size"])


@pytest.mark.asyncio
async def test_mapped_disk_growth_authorizes_its_partition(authorizer):
    client = _growth_client(_mapping(), _mapping())

    result = await _extend_disk(client, ownership_override=True)

    assert authorizer == [(LPAR_UUID.upper(), True)] * 2
    assert result.mapped_lpar_uuids == (LPAR_UUID,)
    assert result.rescan_required
    assert result.growth.size_gib == 2


@pytest.mark.asyncio
async def test_unauthorized_partition_blocks_the_growth(monkeypatch, authorizer):
    from hmcpctl.operations.storage import resources

    monkeypatch.setattr(resources, "mapping_lpar_uuid", lambda mapping: OTHER_VG)
    client = _growth_client(_mapping())

    with pytest.raises(PermissionError):
        await _extend_disk(client)

    client.extend_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
async def test_mapping_without_partition_blocks_the_growth(authorizer):
    client = _growth_client(_mapping(partition=False))

    with pytest.raises(ValueError, match="names no client partition"):
        await _extend_disk(client)

    assert authorizer == []
    client.extend_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
async def test_unreadable_mappings_block_the_growth(authorizer):
    from hmcpctl.errors import HMCError

    client = _growth_client()
    client._guarded_mapping_view.side_effect = HMCError(
        "VIOS mapping collection missing or malformed"
    )

    with pytest.raises(HMCError, match="missing or malformed"):
        await _extend_disk(client)

    client.extend_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
async def test_partition_size_is_read_with_lsvg(monkeypatch, authorizer):
    from hmcpctl.operations.storage import resources

    commands = []

    async def identity(hmc, vios_uuid):
        assert vios_uuid == VIOS_UUID
        return "sys-R1", 3

    async def run(config, command, *, max_output_bytes):
        commands.append(command)
        return "VG STATE:     active     PP SIZE:   1024 megabyte(s)\n"

    monkeypatch.setattr(resources, "_vios_native_identity", identity)
    monkeypatch.setattr(resources, "run_hmc_command", run)
    client = _growth_client()
    await _extend_disk(client)
    read = client.extend_virtual_disk.await_args.kwargs["partition_size"]

    assert await read("vg-R1") == 1024
    assert commands == ["viosvrcmd -m sys-R1 --id 3 -c 'lsvg vg-R1'"]


@pytest.mark.asyncio
async def test_repository_growth_resolves_its_group():
    from hmcpctl.operations.storage.optical import resize_media_repository

    client = _growth_client()
    client.resize_media_repository.return_value = "grown"

    assert await resize_media_repository(client, VIOS_UUID, "vg-R1", 11) == "grown"
    args = client.resize_media_repository.await_args
    assert args.args == (VIOS_UUID, VG_UUID, 11)
    assert callable(args.kwargs["partition_size"])


_VG = "0b5e1a2c-0000-4000-8000-00000000a001"
_LINK = "https://hmc-R1:12443/rest/api/uom/VirtualIOServer/V/VolumeGroup/{vg}/VirtualDisk/{name}"


def _linked(name: str, vg: str = _VG) -> dict[str, object]:
    return {"Storage": {"VirtualDisk": {"href": _LINK.format(vg=vg, name=name)}}}


@pytest.mark.parametrize(
    ("mapping", "matches"),
    [
        (_linked("lv1"), True),
        (_linked("lv1/"), True),
        (_linked("lv1", _VG.upper()), True),
        (_linked("lv10"), False),
        (_linked("xlv1"), False),
        (_linked("lv1", "0b5e1a2c-0000-4000-8000-00000000b002"), False),
        (
            {
                "Storage": {
                    "VirtualDisk": {
                        "href": "https://hmc-R1/rest/api/uom/VirtualDisk/lv1"
                    }
                }
            },
            True,
        ),
        ({"Storage": ""}, False),
        ({}, False),
    ],
)
def test_disk_mappings_match_the_whole_disk_name_in_its_group(
    mapping: dict[str, object], matches: bool
) -> None:
    from hmcpctl.operations.storage.resources import disk_mappings

    assert disk_mappings([mapping], _VG, "lv1") == ([mapping] if matches else [])


@pytest.mark.asyncio
async def test_growth_authorizes_every_mapping_before_reporting_distinct_clients(
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage import resources

    second = _mapping()
    second["AssociatedLogicalPartition"]["href"] = LPAR_HREF.replace(
        LPAR_UUID.upper(), LPAR_UUID
    )
    authorize = AsyncMock(side_effect=lambda hmc, lpar, **kwargs: lpar)
    monkeypatch.setattr(resources, "resolve_and_authorize_lpar_mutation", authorize)
    result = await _extend_disk(_growth_client(_mapping(), second))
    assert [c.args[1] for c in authorize.await_args_list] == [
        LPAR_UUID.upper(),
        LPAR_UUID,
    ]
    assert result.mapped_lpar_uuids == (LPAR_UUID.upper(),)


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["inline", "path", "both"])
async def test_invalid_disk_group_evidence_refuses_delete(shape):
    from hmcpctl.operations.storage.resources import delete_virtual_disk

    mapping = _linked("vd-A", "bad") if shape == "path" else _mapping()
    if shape != "path":
        backing = mapping["Storage"]["VirtualDisk"]
        backing["VolumeGroup"] = {"href": "/VolumeGroup/bad"}
        if shape == "both":
            backing["href"] = _LINK.format(vg=VG_UUID, name="vd-A")
    hmc = _growth_client()
    hmc.list_storage_mappings.return_value = [mapping]
    with pytest.raises(ValueError, match="UUID"):
        await delete_virtual_disk(hmc, VIOS_UUID, VG_UUID, "vd-A")
    hmc.delete_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
async def test_malformed_link_cannot_become_a_client_name(authorizer):
    mapping = _mapping()
    mapping["AssociatedLogicalPartition"]["href"] = LPAR_HREF.replace(
        LPAR_UUID.upper(), "invalid"
    )
    hmc = _growth_client(mapping)
    with pytest.raises(ValueError, match="UUID"):
        await _extend_disk(hmc)
    assert authorizer == []
    hmc.extend_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["path", "inline", "both"])
@pytest.mark.parametrize("group", [VG_UUID.upper(), OTHER_VG, "bad"])
async def test_parsed_disk_mapping_considers_wrapped_links(shape, group):
    from hmcpctl.errors import HMCError
    from hmcpctl.operations.storage.resources import delete_virtual_disk
    from hmcpctl.xmlutil import parse_feed

    href = _LINK.format(vg=group, name="vd-A")
    attrs = f' href="{href}"' if shape != "inline" else ""
    body = "<Metadata><Atom/></Metadata>"
    if shape != "path":
        inline_group = VG_UUID if shape == "both" else group
        body += (
            '<DiskName ksv="V1_0">vd-A</DiskName>'
            f'<VolumeGroup href="/VolumeGroup/{inline_group}"><Metadata/></VolumeGroup>'
        )
    mapping = parse_feed(
        f"<VirtualSCSIMapping><Storage><VirtualDisk{attrs}>{body}</VirtualDisk>"
        "</Storage></VirtualSCSIMapping>"
    )[0]["Resource"]
    hmc = _growth_client()
    hmc.list_storage_mappings.return_value = [mapping]
    if group == OTHER_VG and shape != "both":
        await delete_virtual_disk(hmc, VIOS_UUID, VG_UUID, "vd-A")
        hmc.delete_virtual_disk.assert_awaited_once()
    else:
        expected = HMCError if group == VG_UUID.upper() else ValueError
        with pytest.raises(expected, match="UUID|mapped|conflicting"):
            await delete_virtual_disk(hmc, VIOS_UUID, VG_UUID, "vd-A")
        hmc.delete_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "groups",
    [
        f'<VolumeGroup href="/VolumeGroup/{VG_UUID}"/><VolumeGroup href="/VolumeGroup/{OTHER_VG}"/>',
        "<VolumeGroup/>",
        '<VolumeGroup rel="related"/>',
        "<VolumeGroup>invalid</VolumeGroup>",
    ],
)
@pytest.mark.parametrize("operation", ["delete", "grow"])
async def test_conflicting_disk_group_blocks_delete_and_growth(groups, operation):
    from hmcpctl.operations.storage.resources import delete_virtual_disk
    from hmcpctl.xmlutil import parse_feed

    href = _LINK.format(vg=OTHER_VG, name="vd-A")
    row = parse_feed(
        f'<VirtualSCSIMapping><Storage><VirtualDisk href="{href}">'
        f"<DiskName>vd-A</DiskName>{groups}</VirtualDisk></Storage></VirtualSCSIMapping>"
    )[0]["Resource"]
    hmc = _growth_client(row)
    hmc.list_storage_mappings.return_value = [row]
    with pytest.raises(ValueError, match="VolumeGroup"):
        if operation == "delete":
            await delete_virtual_disk(hmc, VIOS_UUID, VG_UUID, "vd-A")
        else:
            await _extend_disk(hmc)
    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.extend_virtual_disk.assert_not_awaited()
