"""Managed-system scoping for VIOS storage operations."""

from __future__ import annotations

from typing import cast

import pytest

from hmcpctl.client.core import HMCClient
from hmcpctl.operations.storage.resources import list_volume_groups

SYSTEM_UUID = "00000000-0000-0000-0000-000000000001"
VIOS_UUID = "00000000-0000-0000-0000-000000000002"


class _StorageClient:
    def __init__(self) -> None:
        self.system_queries: list[str] = []
        self.vios_queries: list[tuple[str, str | None]] = []
        self.volume_group_queries: list[str] = []

    async def list_system_summaries(self) -> list[dict[str, str]]:
        self.system_queries.append("quick/All")
        return [{"UUID": SYSTEM_UUID, "SystemName": "system-a"}]

    async def find_vios_by_name(
        self, name: str, *, system_uuid: str | None = None
    ) -> dict[str, str]:
        self.vios_queries.append((name, system_uuid))
        return {"UUID": VIOS_UUID}

    async def list_volume_groups(self, vios_uuid: str) -> list[dict[str, object]]:
        self.volume_group_queries.append(vios_uuid)
        return []


@pytest.mark.asyncio
async def test_vios_name_is_resolved_with_managed_system_scope() -> None:
    client = _StorageClient()

    await list_volume_groups(
        cast(HMCClient, client), "shared-vios", system_name_or_uuid="system-a"
    )

    assert client.system_queries == ["quick/All"]
    assert client.vios_queries == [("shared-vios", SYSTEM_UUID)]
    assert client.volume_group_queries == [VIOS_UUID]


@pytest.mark.asyncio
async def test_vios_uuid_needs_no_managed_system_scope() -> None:
    client = _StorageClient()

    await list_volume_groups(cast(HMCClient, client), VIOS_UUID)

    assert client.system_queries == []
    assert client.vios_queries == []
    assert client.volume_group_queries == [VIOS_UUID]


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
        ("list_optical_media", (), "list_optical_media", ()),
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
        if lpar == "denied":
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

    monkeypatch.setattr(resources, "mapping_lpar_uuid", lambda mapping: "denied")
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
