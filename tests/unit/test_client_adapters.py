"""Direct contracts for the adapter client mixin delegation boundary."""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hmcpctl.client.client_adapters import AdaptersMixin
from hmcpctl.client.client_contracts import ADAPTER_TYPES, validate_adapter_type
from hmcpctl.documents.adapters import ClientNetworkAdapterSpec


def test_adapter_type_validation_accepts_only_the_published_vocabulary():
    for adapter_type in ADAPTER_TYPES:
        assert validate_adapter_type(adapter_type) == adapter_type

    with pytest.raises(ValueError, match="Invalid adapter_type"):
        validate_adapter_type("not-an-adapter")  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_type", ["ClientNetworkAdapter", "VirtualSCSIClientAdapter"]
)
@pytest.mark.parametrize("allow_empty_network", [False, True])
async def test_list_and_delete_adapter_delegate_to_child_resources(
    monkeypatch, adapter_type, allow_empty_network
):
    client = SimpleNamespace(
        list_child=AsyncMock(return_value=[{"UUID": "adapter-1"}]),
        delete_child=AsyncMock(),
    )
    feed = AsyncMock(return_value=[{"UUID": "adapter-1"}])
    monkeypatch.setattr(
        "hmcpctl.client.client_adapters._complete_network_adapter_feed", feed
    )
    adapters = await AdaptersMixin.list_adapters(
        client, "lpar-1", adapter_type, allow_empty_network=allow_empty_network
    )
    await AdaptersMixin.delete_adapter(client, "lpar-1", adapter_type, "adapter-1")
    assert adapters == [{"UUID": "adapter-1"}]
    if adapter_type == "ClientNetworkAdapter":
        feed.assert_awaited_once_with(client, "lpar-1", allow_empty=allow_empty_network)
        client.list_child.assert_not_awaited()
    else:
        client.list_child.assert_awaited_once_with(
            "LogicalPartition", "lpar-1", adapter_type
        )
        feed.assert_not_awaited()
    client.delete_child.assert_awaited_once_with(
        "LogicalPartition", "lpar-1", adapter_type, "adapter-1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "arguments", "controls", "adapter_type", "xml_fragment"),
    [
        (
            AdaptersMixin.add_vscsi_adapter,
            ("lpar-1", 2, 12, 4),
            {},
            "VirtualSCSIClientAdapter",
            "VirtualSCSIClientAdapter",
        ),
        (
            AdaptersMixin.add_vfc_adapter,
            ("lpar-1", 2, 12, 4),
            {},
            "VirtualFibreChannelClientAdapter",
            "VirtualFibreChannelClientAdapter",
        ),
        (
            AdaptersMixin.add_network_adapter,
            (
                "lpar-1",
                ClientNetworkAdapterSpec(
                    port_vlan_id=200,
                    slot_number=4,
                    virtual_switch_id=0,
                    tagged=True,
                    mac_address="020000000001",
                ),
            ),
            {},
            "ClientNetworkAdapter",
            "ClientNetworkAdapter",
        ),
    ],
)
async def test_add_adapter_builds_document_and_creates_child(
    method, arguments, controls, adapter_type, xml_fragment
):
    client = SimpleNamespace(create_child=AsyncMock(return_value={"UUID": "adapter-1"}))

    result = await method(client, *arguments, **controls)

    assert result == {"UUID": "adapter-1"}
    resource, lpar_uuid, actual_adapter_type, xml = client.create_child.await_args.args
    assert (resource, lpar_uuid, actual_adapter_type) == (
        "LogicalPartition",
        "lpar-1",
        adapter_type,
    )
    assert xml_fragment in xml


def test_network_adapter_takes_only_the_lpar_and_the_spec():
    parameters = inspect.signature(AdaptersMixin.add_network_adapter).parameters

    assert list(parameters) == ["self", "lpar_uuid", "spec"]


@pytest.mark.asyncio
async def test_list_and_delete_adapter_reject_unknown_adapter_types():
    client = SimpleNamespace(list_child=AsyncMock(), delete_child=AsyncMock())

    with pytest.raises(ValueError, match="Invalid adapter_type"):
        await AdaptersMixin.list_adapters(client, "lpar-1", "UnknownAdapter")
    with pytest.raises(ValueError, match="Invalid adapter_type"):
        await AdaptersMixin.delete_adapter(
            client, "lpar-1", "UnknownAdapter", "adapter-1"
        )

    client.list_child.assert_not_awaited()
    client.delete_child.assert_not_awaited()


@pytest.mark.asyncio
async def test_network_creation_selected_xml_uses_one_real_child_put(mock_hmc):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.xmlutil import parse_feed

    partition = "11111111-1111-4111-8111-111111111111"
    feed = '<feed xmlns="http://www.w3.org/2005/Atom"/>'
    route = mock_hmc.put(
        f"/rest/api/uom/LogicalPartition/{partition}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(200, text=feed))
    async with HMCClient(make_config()) as client:
        await client.add_network_adapter(
            partition,
            ClientNetworkAdapterSpec(
                port_vlan_id=100,
                tagged=True,
                addl_vlan_ids=[2],
                allowed_os_mac_addrs="none",
                qos_priority=0,
                vsi_manager_id=1,
                vsi_type_id=2,
                vsi_type_version=3,
            ),
        )
    assert route.call_count == 1
    resource = parse_feed(route.calls[0].request.content.decode())[0]["Resource"]
    assert resource["TaggedVLANIDs"] == "2"
    assert resource["AllowedOperatingSystemMACAddresses"] == "NONE"
    assert resource["QualityOfServicePriority"] == "0"
    assert resource["QualityOfServicePriorityEnabled"] == "true"
    assert resource["VirtualStationInterfaceManagerID"] == "1"
    assert resource["VirtualStationInterfaceTypeID"] == "2"
    assert resource["VirtualStationInterfaceTypeVersion"] == "3"
    assert "X-HMC-Schema-Version" not in route.calls[0].request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, body",
    [
        (200, ""),
        (204, ""),
        (200, "<broken"),
        (200, "<feed/>"),
        (200, '<entry xmlns="http://www.w3.org/2005/Atom"/>'),
        (
            200,
            '<feed xmlns="http://www.w3.org/2005/Atom"><link rel="next" href="/more"/></feed>',
        ),
    ],
)
@pytest.mark.parametrize("allow_empty_network", [False, True])
async def test_network_creation_feed_refuses_missing_or_incomplete_inventory(
    mock_hmc, status, body, allow_empty_network
):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    partition = "11111111-1111-4111-8111-111111111111"
    route = mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{partition}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(status, text=body))
    async with HMCClient(make_config()) as client:
        if status == 204 and allow_empty_network:
            assert (
                await client.list_adapters(
                    partition, "ClientNetworkAdapter", allow_empty_network=True
                )
                == []
            )
        else:
            with pytest.raises(HMCError):
                await client.list_adapters(
                    partition,
                    "ClientNetworkAdapter",
                    allow_empty_network=allow_empty_network,
                )
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_network_creation_feed_accepts_positively_empty_atom_feed(mock_hmc):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    partition = "11111111-1111-4111-8111-111111111111"
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{partition}/ClientNetworkAdapter"
    ).mock(
        return_value=httpx.Response(
            200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>'
        )
    )
    async with HMCClient(make_config()) as client:
        assert await client.list_adapters(partition, "ClientNetworkAdapter") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        (
            "<id>urn:uuid:11111111-1111-4111-8111-111111111111</id>"
            "<id>urn:uuid:22222222-2222-4222-8222-222222222222</id>"
            "<content><ClientNetworkAdapter/></content>"
        ),
        (
            "<id>urn:uuid:11111111-1111-4111-8111-111111111111</id>"
            "<content><ClientNetworkAdapter/></content>"
            "<content><ClientNetworkAdapter/></content>"
        ),
        (
            "<id>urn:uuid:11111111-1111-4111-8111-111111111111</id>"
            "<content><ClientNetworkAdapter/><ClientNetworkAdapter/></content>"
        ),
        (
            "<id>urn:uuid:11111111-1111-4111-8111-111111111111<Nested/></id>"
            "<content><ClientNetworkAdapter/></content>"
        ),
    ],
)
@pytest.mark.parametrize("allow_empty_network", [False, True])
async def test_creation_inventory_refuses_ambiguous_raw_atom_entries(
    mock_hmc, entry, allow_empty_network
):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    partition = "11111111-1111-4111-8111-111111111111"
    route = mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{partition}/ClientNetworkAdapter"
    ).mock(
        return_value=httpx.Response(
            200,
            text=f'<feed xmlns="http://www.w3.org/2005/Atom"><entry>{entry}</entry></feed>',
        )
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="unambiguous"):
            await client.list_adapters(
                partition,
                "ClientNetworkAdapter",
                allow_empty_network=allow_empty_network,
            )
    assert route.call_count == 1


@pytest.mark.asyncio
async def test_creation_inventory_preserves_one_valid_contained_entry(mock_hmc):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    identity = "11111111-1111-4111-8111-111111111111"
    xml = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        f"<id>urn:uuid:{identity}</id><content>"
        '<ClientNetworkAdapter xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">'
        "<VirtualStationInterfaceTypeID>0</VirtualStationInterfaceTypeID>"
        "</ClientNetworkAdapter></content></entry></feed>"
    )
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(200, text=xml))
    async with HMCClient(make_config()) as client:
        result = await client.list_adapters(identity, "ClientNetworkAdapter")
    assert len(result) == 1
    assert result[0]["UUID"] == identity
    assert result[0]["ResourceType"] == "ClientNetworkAdapter"
    assert result[0]["Resource"]["VirtualStationInterfaceTypeID"] == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body", [(204, ""), (200, "")])
async def test_network_listing_refuses_missing_http_inventory(mock_hmc, status, body):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    identity = "11111111-1111-4111-8111-111111111111"
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(status, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="unavailable"):
            await client.list_adapters(identity, "ClientNetworkAdapter")


@pytest.mark.asyncio
async def test_network_listing_accepts_positive_complete_empty_feed(mock_hmc):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    identity = "11111111-1111-4111-8111-111111111111"
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(
        return_value=httpx.Response(
            200, text='<feed xmlns="http://www.w3.org/2005/Atom"/>'
        )
    )
    async with HMCClient(make_config()) as client:
        assert await client.list_adapters(identity, "ClientNetworkAdapter") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers,body",
    [
        (
            {"Link": '</more>; rel="next"'},
            '<feed xmlns="http://www.w3.org/2005/Atom"/>',
        ),
        (
            {"Content-Range": "items 0-0/2"},
            '<feed xmlns="http://www.w3.org/2005/Atom"/>',
        ),
        (
            {},
            '<feed xmlns="http://www.w3.org/2005/Atom"><link rel="NEXT" href="/more"/></feed>',
        ),
    ],
)
@pytest.mark.parametrize("allow_empty_network", [False, True])
async def test_network_listing_refuses_explicit_continuation(
    mock_hmc, headers, body, allow_empty_network
):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    identity = "11111111-1111-4111-8111-111111111111"
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(200, text=body, headers=headers))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="complete"):
            await client.list_adapters(
                identity,
                "ClientNetworkAdapter",
                allow_empty_network=allow_empty_network,
            )


@pytest.mark.asyncio
async def test_network_listing_reads_an_empty_collection_when_allowed(mock_hmc):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    identity = "11111111-1111-4111-8111-111111111111"
    mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(204, text=""))
    async with HMCClient(make_config()) as client:
        assert (
            await client.list_adapters(
                identity, "ClientNetworkAdapter", allow_empty_network=True
            )
            == []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "adapter_type", ["VirtualSCSIClientAdapter", "VirtualFibreChannelClientAdapter"]
)
async def test_storage_adapter_read_gets_the_typed_instance_path(
    mock_hmc, adapter_type
):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    partition = "11111111-1111-4111-8111-111111111111"
    adapter = "22222222-2222-4222-8222-222222222222"
    entry = (
        '<entry xmlns="http://www.w3.org/2005/Atom">'
        f"<id>{adapter}</id><content><{adapter_type} "
        'xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">'
        f"<LocalPartitionID>7</LocalPartitionID></{adapter_type}></content></entry>"
    )
    route = mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{partition}/{adapter_type}/{adapter}"
    ).mock(return_value=httpx.Response(200, text=entry))
    async with HMCClient(make_config()) as hmc:
        result = await hmc.get_storage_adapter(partition, adapter_type, adapter)
    assert route.called
    assert result is not None and result["UUID"] == adapter
    assert route.calls.last.request.headers["Accept"].endswith(f"type={adapter_type}")


@pytest.mark.asyncio
async def test_storage_adapter_read_refuses_a_non_uuid_path_argument(mock_hmc):
    from conftest import make_config

    from hmcpctl.client.core import HMCClient

    async with HMCClient(make_config()) as hmc:
        with pytest.raises(ValueError, match="adapter_uuid"):
            await hmc.get_storage_adapter(
                "11111111-1111-4111-8111-111111111111",
                "VirtualSCSIClientAdapter",
                "../ManagedSystem",
            )


@pytest.mark.asyncio
async def test_storage_adapter_read_refuses_other_types():
    client = SimpleNamespace(_get=AsyncMock())

    with pytest.raises(ValueError, match="Invalid adapter_type"):
        await AdaptersMixin.get_storage_adapter(
            client, "lpar-1", "ClientNetworkAdapter", "adapter-1"
        )
    client._get.assert_not_awaited()
