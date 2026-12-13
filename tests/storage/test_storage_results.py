"""Operation-boundary projections for VIOS storage inventory."""

from dataclasses import asdict
from pathlib import Path
from typing import cast

import pytest

from hmcpctl.client.client_parse import parse_hmc_feed
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.optical import list_optical_media
from hmcpctl.operations.storage.resources import (
    StorageMutationResult,
    list_storage_mappings,
    list_volume_groups,
)

VIOS_UUID = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize(
    "raw,resource",
    [
        (None, None),
        ({"resource": None}, {"resource": None}),
        ({"name": "disk"}, {"name": "disk"}),
        ({"Resource": {"name": "disk"}}, {"name": "disk"}),
        (
            {"resource": {"Resource": {"name": "disk"}}},
            {"resource": {"Resource": {"name": "disk"}}},
        ),
    ],
)
def test_storage_mutation_exposes_resource_without_changing_raw(raw, resource):
    result = StorageMutationResult.from_raw(raw)
    assert result.raw is raw
    assert result.resource == resource
    assert result.job is None


_OBSERVED_FEED = (
    '<feed xmlns="http://www.w3.org/2005/Atom"><entry><content>'
    '<VirtualIOServer xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">'
    + Path(__file__).with_name("vscsi_mapping_v10r3.xml").read_text(encoding="utf-8")
    + "</VirtualIOServer></content></entry></feed>"
)


def _observed_mappings() -> list[dict]:
    """The observed V10R3 mapping (#940): no UUID, absolute system-scoped LPAR link."""
    resource = parse_hmc_feed(_OBSERVED_FEED, "observed")[0]["Resource"]
    return [resource["VirtualSCSIMappings"]["VirtualSCSIMapping"]]


class _StorageClient:
    async def list_volume_groups(self, _vios_uuid: str):
        return [
            {
                "UUID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                "Resource": {"GroupName": "rootvg", "FreeSpace": "10"},
            }
        ]

    async def _media_inventory(
        self, _vios_uuid: str, _vg_uuid: str, _listing: list[dict], _system: str | None
    ):
        return [{"MediaName": "install.iso", "Size": "1"}]

    async def list_storage_mappings(self, _vios_uuid: str, _lpar_uuid=None):
        return _observed_mappings()


@pytest.mark.asyncio
async def test_storage_inventory_translates_hmc_resources() -> None:
    client = cast(HMCClient, _StorageClient())

    volume_groups = await list_volume_groups(client, VIOS_UUID)
    optical_media = await list_optical_media(
        client, VIOS_UUID, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    )
    mappings = await list_storage_mappings(client, VIOS_UUID)

    assert asdict(volume_groups[0]) == {
        "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "name": "rootvg",
        "capacity_gib": None,
        "free_space_gib": 10,
        "free_space_diagnostic": None,
    }
    assert asdict(optical_media[0]) == {
        "name": "install.iso",
        "size_mib": 1024,
    }
    assert asdict(mappings[0]) == {
        "id": "vhost0/vtscsi0",
        "lpar_uuid": "00000000-0000-4000-8000-0000000000AA",
        "backing_kind": "VirtualDisk",
        "backing_name": "vd-R1",
    }


@pytest.mark.asyncio
async def test_volume_group_rejects_missing_required_name() -> None:
    class MissingName:
        async def list_volume_groups(self, _vios_uuid: str):
            return [{"UUID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "Resource": {}}]

    with pytest.raises(HMCError, match="GroupName"):
        await list_volume_groups(cast(HMCClient, MissingName()), VIOS_UUID)


def _vg_client(resource: dict[str, object]) -> HMCClient:
    class _Client:
        async def list_volume_groups(self, _vios_uuid: str):
            return [
                {
                    "UUID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
                    "Resource": {"GroupName": "rootvg", **resource},
                }
            ]

    return cast(HMCClient, _Client())


@pytest.mark.asyncio
async def test_volume_group_accepts_fractional_capacity_strings() -> None:
    """The HMC reports these fields as decimal strings with a fractional part.

    Observed live on V10R3 / POWER10: rejecting them failed the whole
    volume-group projection for a well-formed HMC reply.
    """
    groups = await list_volume_groups(
        _vg_client({"GroupCapacity": "279.25", "FreeSpace": "558.9111"}), VIOS_UUID
    )

    assert groups[0].capacity_gib == pytest.approx(279.25)
    assert groups[0].free_space_gib is None
    assert groups[0].free_space_diagnostic == "free_space_exceeds_capacity"


@pytest.mark.asyncio
async def test_volume_group_keeps_integral_values_as_int() -> None:
    """An integral value stays an int so rendered output gains no '.0' suffix."""
    groups = await list_volume_groups(
        _vg_client({"GroupCapacity": "102400", "FreeSpace": "0"}), VIOS_UUID
    )

    assert groups[0].capacity_gib == 102400
    assert not isinstance(groups[0].capacity_gib, float)
    assert groups[0].free_space_gib == 0
    assert not isinstance(groups[0].free_space_gib, float)


@pytest.mark.parametrize("value", ["279.0", "279.000"])
@pytest.mark.asyncio
async def test_volume_group_keeps_integral_float_strings_as_int(value: str) -> None:
    groups = await list_volume_groups(_vg_client({"GroupCapacity": value}), VIOS_UUID)

    assert groups[0].capacity_gib == 279
    assert not isinstance(groups[0].capacity_gib, float)


@pytest.mark.parametrize("value", ["9007199254740993", "9007199254740993.0"])
@pytest.mark.asyncio
async def test_volume_group_parses_an_integral_value_exactly(value: str) -> None:
    """2**53 + 1 is the smallest integer `float` cannot hold.

    Both spellings must yield the same number, so the integral path cannot go
    through `float()` — it would round both to 9007199254740992.
    """
    groups = await list_volume_groups(_vg_client({"GroupCapacity": value}), VIOS_UUID)

    assert groups[0].capacity_gib == 9007199254740993


@pytest.mark.asyncio
async def test_volume_group_absent_capacity_stays_none() -> None:
    groups = await list_volume_groups(_vg_client({}), VIOS_UUID)

    assert groups[0].capacity_gib is None
    assert groups[0].free_space_gib is None
    assert groups[0].free_space_diagnostic is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "abc",
        "279.25.1",
        "-5",
        "1e5",
        "NaN",
        "Infinity",
        "279,25",
        " 279.25 ",
        "٢٧٩",  # Arabic-Indic digits: `\d` would admit these, `[0-9]` does not.
        "279.25\n",  # A trailing newline: `$` would admit this, `\Z` does not.
        "9" * 21,  # Wider than any storage quantity; `int()` past 4300 digits raises.
        "1" * 21 + ".5",  # Likewise fractional, where `float()` would reach `inf`.
    ],
)
@pytest.mark.asyncio
async def test_volume_group_rejects_non_decimal_capacity(value: str) -> None:
    """A value that is not a plain bounded decimal raises, naming operation and field.

    The empty string is a deliberate rejection rather than a synonym for absent:
    an HMC that sends `<FreeSpace/>` is not reporting "no value", it is sending a
    malformed one, and `HMCError` names the field so the reply can be diagnosed.
    """
    with pytest.raises(
        HMCError, match="list_volume_groups returned an invalid GroupCapacity"
    ):
        await list_volume_groups(_vg_client({"GroupCapacity": value}), VIOS_UUID)


@pytest.mark.asyncio
async def test_volume_group_rejects_bool_capacity() -> None:
    """`True` is an `int` subclass; admitting it would report a capacity of 1."""
    with pytest.raises(HMCError, match="GroupCapacity"):
        await list_volume_groups(_vg_client({"GroupCapacity": True}), VIOS_UUID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("size_gib", "size_mib"),
    [("1.0801", 1106.0224), ("0.5", 512), ("20", 20480), (None, None)],
)
async def test_optical_media_reports_the_gib_size_field_in_mib(
    size_gib, size_mib
) -> None:
    """The live medium carries Size in GiB (#963); size_mib is that value times 1024."""

    class _Client(_StorageClient):
        async def _media_inventory(
            self,
            _vios_uuid: str,
            _vg_uuid: str,
            _listing: list[dict],
            _system: str | None,
        ):
            return [{"MediaName": "install.iso", "Size": size_gib}]

    media = await list_optical_media(
        cast(HMCClient, _Client()), VIOS_UUID, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    )

    assert media[0].size_mib == size_mib
    assert type(media[0].size_mib) is type(size_mib)


@pytest.mark.asyncio
async def test_storage_mapping_without_adapter_name_is_listed_with_null_id() -> None:
    class Unidentified:
        async def list_storage_mappings(self, _vios_uuid: str, _lpar_uuid=None):
            mapping = _observed_mappings()[0]
            del mapping["ServerAdapter"]["AdapterName"]
            return [mapping]

    mappings = await list_storage_mappings(cast(HMCClient, Unidentified()), VIOS_UUID)

    assert [(m.id, m.backing_name) for m in mappings] == [(None, "vd-R1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw,job_id,status",
    [
        (None, None, None),
        ({"UUID": "resource-id", "Resource": {"DiskName": "disk"}}, None, None),
        ({"JobID": "job-id", "Status": "RUNNING"}, "job-id", "RUNNING"),
        ({"Resource": {"JobID": "job-id"}}, "job-id", None),
        (
            {"UUID": "entry-id", "Resource": {"Status": "COMPLETED_OK"}},
            "entry-id",
            "COMPLETED_OK",
        ),
        (
            {"link": "/rest/api/uom/jobs/job-id", "Resource": {"Status": "RUNNING"}},
            "job-id",
            "RUNNING",
        ),
        (
            {"Resource": {"JobID": "job-id", "Status": "COMPLETED_WITH_ERROR"}},
            "job-id",
            "COMPLETED_WITH_ERROR",
        ),
        ({"Resource": {"Status": "RUNNING"}}, None, None),
    ],
)
async def test_mutation_operation_owns_job_interpretation(raw, job_id, status):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage.resources import create_volume_group

    client = AsyncMock(spec=HMCClient)
    client.create_volume_group.return_value = raw
    result = await create_volume_group(client, VIOS_UUID, "vg", ["hdisk1"])

    assert result.raw is raw
    if job_id is None:
        assert result.job is None
    else:
        assert result.job.job_id == job_id
        assert result.job.status == status
        assert result.job.timed_out == (
            status not in {"COMPLETED_OK", "COMPLETED_WITH_ERROR"}
        )
        assert bool(result.job.error) == (status == "COMPLETED_WITH_ERROR")
    client.create_volume_group.assert_awaited_once_with(VIOS_UUID, "vg", ["hdisk1"])


@pytest.mark.parametrize(
    "status,code,outcome",
    [("RUNNING", 0, "submitted"), ("COMPLETED_WITH_ERROR", 1, "failed")],
)
def test_cli_uses_real_mutation_operation_and_preserves_details(
    monkeypatch, status, code, outcome
):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from typer.testing import CliRunner

    from hmcpctl import cli
    from hmcpctl.cli_commands.storage import resources

    raw = {
        "UUID": "entry-id",
        "link": "/rest/api/uom/jobs/job-id",
        "Resource": {"JobID": "job-id", "Status": status},
    }
    client = AsyncMock(spec=HMCClient)
    client.create_volume_group.return_value = raw
    monkeypatch.setattr(
        resources, "with_client", lambda operation: asyncio.run(operation(client))
    )
    arguments = [
        "storage",
        "create-vg",
        VIOS_UUID,
        "--name",
        "vg",
        "--pvs",
        "hdisk1",
        "--yes",
    ]
    rendered = CliRunner().invoke(cli.app, [*arguments, "--json"])
    assert rendered.exit_code == code, rendered.output
    summary = json.loads(rendered.stdout)
    assert summary["outcome"] == outcome
    assert summary["job_id"] == "job-id"
    assert summary["job_href"] == raw["link"]
    assert summary["verification"] == "returned job status"
    detailed = CliRunner().invoke(cli.app, [*arguments, "--details"])
    assert detailed.exit_code == code, detailed.output
    assert json.loads(detailed.stdout) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"UUID": "volume-id", "Resource": {"GroupName": "vg"}},
        {
            "link": "/rest/api/uom/jobs/job-id",
            "Resource": {"JobID": "job-id", "Status": "RUNNING"},
        },
    ],
)
async def test_mcp_mutation_wire_and_schema_exclude_internal_result(monkeypatch, raw):
    import contextlib
    import json
    from unittest.mock import AsyncMock

    from fastmcp import Client

    from hmcpctl.authorization.access_policy import compile_access_policy
    from hmcpctl.server import TOOL_SECURITY, create_mcp

    name = "hmc_create_volume_group"
    client = AsyncMock(spec=HMCClient)
    client.create_volume_group.return_value = raw

    @contextlib.asynccontextmanager
    async def open_client(*_args, **_kwargs):
        yield client

    monkeypatch.setenv("HMC_HOST", "hmc.test")
    monkeypatch.setattr("hmcpctl._app.client_from_env", open_client)
    policy = compile_access_policy(
        {
            "policies": {
                "test": {
                    "grants": [
                        {
                            "tools": [name],
                            "connections": ["<default>"],
                            "targets": "all-targets",
                        }
                    ]
                }
            }
        },
        "test",
        TOOL_SECURITY,
        "test-storage.toml",
    )
    async with Client(create_mcp(policy, catalog="registered")) as mcp:
        tool = next(tool for tool in await mcp.list_tools() if tool.name == name)
        assert tool.output_schema == {
            "properties": {
                "result": {
                    "anyOf": [
                        {"additionalProperties": True, "type": "object"},
                        {"type": "null"},
                    ]
                }
            },
            "required": ["result"],
            "type": "object",
            "x-fastmcp-wrap-result": True,
        }
        response = await mcp.call_tool(
            name,
            {
                "vios_name_or_uuid": VIOS_UUID,
                "name": "vg",
                "physical_volumes": ["hdisk1"],
            },
        )
        if raw is None:
            assert response.content == []
            assert response.structured_content == {"result": None}
        else:
            assert json.loads(response.content[0].text) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["map", "mount"])
@pytest.mark.parametrize(
    "provider,expected_resource,job_id",
    [
        (None, None, None),
        ({"UUID": "disk-id"}, {"UUID": "disk-id"}, None),
        ({"Resource": {"DiskName": "disk"}}, {"DiskName": "disk"}, None),
        (
            {"JobID": "job-id", "Status": "RUNNING"},
            {"JobID": "job-id", "Status": "RUNNING"},
            "job-id",
        ),
        (
            {"UUID": "entry-id", "Resource": {"Status": "COMPLETED_OK"}},
            {"Status": "COMPLETED_OK"},
            "entry-id",
        ),
        (
            {"Resource": {"JobID": "job-id", "Status": "COMPLETED_WITH_ERROR"}},
            {"JobID": "job-id", "Status": "COMPLETED_WITH_ERROR"},
            "job-id",
        ),
    ],
)
async def test_mapping_operation_retains_provider_and_typed_facts(
    monkeypatch, operation, provider, expected_resource, job_id
):
    from unittest.mock import AsyncMock, Mock, call

    from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
    from hmcpctl.operations.storage import optical
    from hmcpctl.operations.storage import resources as storage

    resources = optical if operation == "mount" else storage

    lpar_uuid = "00000000-0000-0000-0000-000000000002"
    location = ChangeLocation("Disabled", "current-configuration")
    client = AsyncMock(spec=HMCClient)
    timeline = Mock()
    for name, value in (
        ("resolve_vios_uuid", VIOS_UUID),
        ("resolve_and_authorize_lpar_mutation", lpar_uuid),
        ("read_change_location", location),
    ):
        boundary = AsyncMock(return_value=value)
        monkeypatch.setattr(resources, name, boundary)
        timeline.attach_mock(boundary, name)
    timeline.attach_mock(client, "client")
    if operation == "map":
        client.map_storage_to_lpar.return_value = provider
        result = await resources.map_storage(
            client, "vios", "lpar", kind="VirtualDisk", storage_name="disk"
        )
        request = call.client.map_storage_to_lpar(
            VIOS_UUID, "VirtualDisk", "disk", lpar_uuid, None
        )
    else:
        client.create_optical_mapping.return_value = (
            {"Resource": provider} if provider is not None else None
        )
        result = await resources.mount_optical_media(
            client, "vios", "lpar", media_name="install.iso"
        )
        request = call.client.create_optical_mapping(
            VIOS_UUID, "install.iso", lpar_uuid, None
        )
    assert result.raw is provider
    assert result.resource == expected_resource
    assert result.lpar_uuid == lpar_uuid
    assert result.change_location is location
    assert (result.job.job_id if result.job else None) == job_id
    assert timeline.mock_calls == [
        call.resolve_vios_uuid(client, "vios", system_name_or_uuid=None),
        call.resolve_and_authorize_lpar_mutation(
            client, "lpar", ownership_override=False, system_name_or_uuid=None
        ),
        call.read_change_location(client, lpar_uuid),
        request,
    ]


@pytest.mark.asyncio
async def test_mount_preserves_malformed_provider_entry_error(monkeypatch):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.storage import optical as resources

    client = AsyncMock(spec=HMCClient)
    client.create_optical_mapping.return_value = {}
    monkeypatch.setattr(
        resources, "resolve_vios_uuid", AsyncMock(return_value=VIOS_UUID)
    )
    monkeypatch.setattr(
        resources,
        "resolve_and_authorize_lpar_mutation",
        AsyncMock(return_value=VIOS_UUID),
    )
    monkeypatch.setattr(resources, "read_change_location", AsyncMock())
    with pytest.raises(KeyError, match="Resource"):
        await resources.mount_optical_media(
            client, VIOS_UUID, VIOS_UUID, media_name="install.iso"
        )
    client.create_optical_mapping.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["detach", "unmount"])
async def test_mapping_removal_has_only_typed_location(monkeypatch, operation):
    from unittest.mock import AsyncMock

    from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
    from hmcpctl.operations.storage import optical
    from hmcpctl.operations.storage import resources as storage

    resources = optical if operation == "unmount" else storage

    lpar_uuid = "00000000-0000-0000-0000-000000000002"
    location = ChangeLocation("Disabled", "current-configuration")
    mapping = {
        "ServerAdapter": {"AdapterName": "vhost0"},
        "TargetDevice": {"VirtualOpticalTargetDevice": {"TargetName": "vtopt1"}},
        "AssociatedLogicalPartition": {
            "href": f"/rest/api/uom/LogicalPartition/{lpar_uuid}"
        },
        "Storage": {"VirtualOpticalMedia": {"MediaName": "install.iso"}},
    }
    client = AsyncMock(spec=HMCClient)
    client.list_storage_mappings.return_value = [mapping]
    client.list_optical_mappings.return_value = [mapping]
    for name, value in (
        ("resolve_vios_uuid", VIOS_UUID),
        ("resolve_and_authorize_lpar_mutation", lpar_uuid),
        ("read_change_location", location),
    ):
        monkeypatch.setattr(resources, name, AsyncMock(return_value=value))
    if operation == "detach":
        result = await resources.detach_storage_mapping(client, "vios", "vhost0/vtopt1")
        client.list_storage_mappings.assert_awaited_once_with(VIOS_UUID)
        client.list_optical_mappings.assert_not_called()
    else:
        result = await resources.unmount_optical_media(
            client, "vios", "lpar", media_name="install.iso"
        )
        client.list_optical_mappings.assert_awaited_once_with(VIOS_UUID, lpar_uuid)
        client.list_storage_mappings.assert_not_called()
    assert result.raw is None
    assert result.resource is None
    assert result.job is None
    assert result.change_location is location
    client.delete_storage_mapping.assert_awaited_once_with(
        VIOS_UUID, "vhost0/vtopt1", lpar_uuid
    )
