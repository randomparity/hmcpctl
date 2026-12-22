"""Network identities require independent complete observations."""

from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import assert_no_mutating_requests
from lifecycle_fixtures import (
    LPAR,
    OTHER,
    PART,
    PARTITION,
    PROFILE,
    STAMP,
    SYSTEM,
    client,
    entry,
    feed,
    fleet,
)
from resource_uuid_cases import MIXED

from hmcpctl import _api_network as network
from hmcpctl import api
from hmcpctl.documents.adapters import ClientNetworkAdapterSpec
from hmcpctl.errors import HMCError, HMCOperationError
from hmcpctl.operations.virtualization import pcie

pytestmark = pytest.mark.asyncio
PATH = PART + "/ClientNetworkAdapter"
ADAPTER = entry(
    "ClientNetworkAdapter",
    OTHER,
    """
<MACAddress>001122334455</MACAddress><PortVLANID>42</PortVLANID>
<VirtualSlotNumber>4</VirtualSlotNumber><VirtualSwitchID>0</VirtualSwitchID>
<TaggedVLANIDs>2 3</TaggedVLANIDs>""",
)
SAME_SLOT = ADAPTER.replace(OTHER, PROFILE)
OLD = SAME_SLOT.replace(">4<", ">5<").replace("001122334455", "001122334466")


async def add(hmc, **kw):
    return await network.add_network_adapter(
        hmc,
        LPAR,
        ClientNetworkAdapterSpec(42, tagged=True, **kw),
        system_name_or_uuid=SYSTEM,
    )


@pytest.mark.parametrize(
    "row",
    [
        OLD.replace(
            "</ClientNetworkAdapter>",
            f"<AdapterUUID> {PROFILE}</AdapterUUID></ClientNetworkAdapter>",
        ),
        OLD.replace("</AtomID>", " </AtomID>"),
    ],
)
async def test_padded_identity_prevents_adapter_add(mock_hmc, monkeypatch, row):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).respond(200, text=feed(row))
    mock_hmc.put(PATH).respond(201, text=ADAPTER)
    async with client() as hmc:
        with pytest.raises(HMCError):
            await add(hmc)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("existing", [True, False])
async def test_adapter_identity_across_reads(mock_hmc, monkeypatch, existing):
    fleet(mock_hmc, monkeypatch)
    before = ADAPTER.replace(OTHER, MIXED) if existing else OLD
    after = ADAPTER.replace(OTHER, MIXED.upper())
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed(before)),
            httpx.Response(200, text=feed(after) if existing else feed(OLD, after)),
        ]
    )
    put = mock_hmc.put(PATH).respond(201, text=ADAPTER.replace(OTHER, MIXED.lower()))
    async with client() as hmc:
        result = await add(hmc)
    assert put.call_count == 1
    if existing:
        assert result.adapter is None
    else:
        assert result.adapter.uuid == MIXED.lower()


@pytest.mark.parametrize(
    "body,after,found",
    [
        ("", feed(OLD, ADAPTER), True),
        (ADAPTER, feed(OLD, ADAPTER), True),
        ("", feed(OLD), False),
        (OLD, feed(OLD, ADAPTER), False),
        (ADAPTER.replace(">42<", ">43<"), feed(OLD, ADAPTER), False),
        (
            ADAPTER.replace(">001122334455<", ">550011223344<"),
            feed(OLD, ADAPTER),
            False,
        ),
        (feed(OLD, ADAPTER), feed(OLD, ADAPTER), False),
        (ADAPTER, feed(OLD, ADAPTER.replace(">42<", ">43<")), False),
        ("", feed(OLD, ADAPTER, ADAPTER), False),
    ],
)
async def test_correlates_only_one_new_matching_adapter(
    mock_hmc, monkeypatch, body, after, found
):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed(OLD)),
            httpx.Response(200, text=after),
        ]
    )
    put = mock_hmc.put(PATH).respond(201, text=body)
    async with client() as hmc:
        result = await add(hmc)
    assert result.lpar_uuid == LPAR and put.call_count == 1
    assert result.creation_verification is None
    assert result.adapter == (
        network.NetworkAdapterIdentity(OTHER, "001122334455", 42, 4, 0)
        if found
        else None
    )


@pytest.mark.parametrize(
    "observed,status",
    [
        (ADAPTER, "verified"),
        (ADAPTER.replace("2 3", "3 4"), "mismatched"),
        ("", "unavailable"),
    ],
)
async def test_extended_evidence(mock_hmc, monkeypatch, observed, status):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed()),
            httpx.Response(200, text=feed(observed)),
        ]
    )
    mock_hmc.put(PATH).respond(201, text=ADAPTER)
    async with client() as hmc:
        result = await add(hmc, addl_vlan_ids=[2, 3])
    assert result.creation_verification.checked_fields == ("addl_vlan_ids",)
    assert result.creation_verification.status == status


@pytest.mark.parametrize("status", [500, 202])
async def test_no_speculative_add(mock_hmc, monkeypatch, status):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).respond(200, text=feed())
    put = mock_hmc.put(PATH).respond(status)
    async with client() as hmc:
        with pytest.raises(HMCOperationError if status == 202 else HMCError):
            await add(hmc)
    assert put.call_count == 1


@pytest.mark.parametrize("foreign", [True, False])
async def test_sriov_keeps_exact_profile_target_and_ownership(
    mock_hmc, monkeypatch, foreign
):
    fleet(mock_hmc, monkeypatch, STAMP.replace("agent", "other") if foreign else STAMP)
    env = AsyncMock(
        return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
    )
    monkeypatch.setattr(pcie, "read_sriov_environment", env)
    monkeypatch.setattr(
        pcie,
        "read_sriov_lpar_state",
        AsyncMock(return_value={"state": "Not Activated"}),
    )
    profiles = AsyncMock(
        return_value={"name": "saved", "sriov_eth_logical_ports": "none"}
    )
    monkeypatch.setattr(pcie, "read_sriov_profile_ports", profiles)
    selector = pcie.InventorySelector("1", "0", "3")
    args = {"system_name_or_uuid": SYSTEM, "profile_name": "saved"}
    async with client() as hmc:
        if foreign:
            with pytest.raises(PermissionError):
                await network.assign_sriov_logical_port(
                    hmc, LPAR, selector, Decimal(2), **args
                )
            env.assert_not_awaited()
        else:
            result = await network.unassign_sriov_logical_port(
                hmc, LPAR, selector, **args
            )
            assert result.profile_before == "none" and not result.changed
            profiles.assert_awaited_once_with(hmc.config, "frame", "lpar", "saved")


@pytest.mark.parametrize("baseline", [True, False])
async def test_incomplete_network_read_cannot_prove_a_new_adapter(
    mock_hmc, monkeypatch, baseline
):
    fleet(mock_hmc, monkeypatch)
    monkeypatch.setattr(
        "hmcpctl.ssh.transport.run_hmc_command", AsyncMock(return_value="")
    )
    before = httpx.Response(204) if baseline else httpx.Response(200, text=feed())
    after = httpx.Response(200, text=feed(OLD)) if baseline else httpx.Response(204)
    mock_hmc.get(PATH).mock(side_effect=[before, after])
    put = mock_hmc.put(PATH).respond(201)
    async with client() as hmc:
        if baseline:
            with pytest.raises(HMCError):
                await add(hmc)
            assert not put.called
        else:
            assert (await add(hmc)).adapter is None
            assert put.call_count == 1


@pytest.mark.parametrize("mac", ["001122334455", "001122334456"])
@pytest.mark.parametrize("wrapper", [True, False])
async def test_uuidless_add_still_needs_matching_acknowledgement(
    mock_hmc, monkeypatch, mac, wrapper
):
    fleet(mock_hmc, monkeypatch)
    seen = mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed(OLD)),
            httpx.Response(200, text=feed(OLD, ADAPTER)),
        ]
    )
    raw = ADAPTER[ADAPTER.index("<ClientNetworkAdapter") :].partition("</content>")[0]
    raw = raw.partition("<Metadata>")[0] + raw.partition("</Metadata>")[2]
    body = (
        ADAPTER.partition("<id>")[0] + "<content>" + raw + "</content></entry>"
        if wrapper
        else raw
    )
    mock_hmc.put(PATH).respond(201, text=body.replace("001122334455", mac))
    async with client() as hmc:
        result = await add(hmc)
    assert seen.call_count == 2
    assert (result.adapter is not None) == (mac == "001122334455")


@pytest.mark.parametrize("when", ["before", "after", "response"])
async def test_foreign_ethernet_owner_is_not_a_match(mock_hmc, monkeypatch, when):
    fleet(mock_hmc, monkeypatch)
    foreign = ADAPTER.replace(
        "<MACAddress>", "<LocalPartitionID>3</LocalPartitionID><MACAddress>"
    )
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed(foreign if when == "before" else "")),
            httpx.Response(200, text=feed(foreign if when == "after" else ADAPTER)),
        ]
    )
    put = mock_hmc.put(PATH).respond(
        201, text=foreign if when == "response" else ADAPTER
    )
    async with client() as hmc:
        if when == "before":
            with pytest.raises(HMCError):
                await add(hmc)
            assert not put.called
        else:
            assert (await add(hmc)).adapter is None
            assert put.call_count == 1


async def test_add_reports_sync_on_checked_target(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    detail = mock_hmc.get(PART).mock(
        side_effect=[
            httpx.Response(200, text=PARTITION),
            httpx.Response(
                200, text=PARTITION.replace(LPAR, OTHER).replace("Disabled", "On")
            ),
        ]
    )
    mock_hmc.get(PATH).respond(200, text=feed())
    mock_hmc.put(PATH).respond(201)
    async with client() as hmc:
        result = await add(hmc)
    assert result.change_location.current_profile_sync == "Disabled"
    assert detail.call_count == 1


@pytest.mark.parametrize("body", ["", ADAPTER])
@pytest.mark.parametrize(
    "existing", [SAME_SLOT, SAME_SLOT.replace("001122334455", "001122334466")]
)
async def test_no_correlation_when_existing_adapter_claims_slot(
    mock_hmc, monkeypatch, body, existing
):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(200, text=feed(existing)),
            httpx.Response(200, text=feed(existing, ADAPTER)),
        ]
    )
    put = mock_hmc.put(PATH).respond(201, text=body)
    async with client() as hmc:
        result = await add(hmc, addl_vlan_ids=[2, 3])
    assert put.call_count == 1 and result.adapter is None
    assert result.creation_verification.status == "unavailable"
    assert result.creation_verification.unavailable_fields == ("addl_vlan_ids",)


@pytest.mark.parametrize("system", [None, "", "   "])
@pytest.mark.parametrize(
    "operation,args,kwargs",
    [
        (api.delete_lpar, (), {}),
        (api.set_lpar_ownership_description, ("new",), {}),
        (
            api.assign_sriov_logical_port,
            (pcie.InventorySelector("1", "0", "3"), Decimal(2)),
            {"profile_name": "saved"},
        ),
        (
            api.unassign_sriov_logical_port,
            (pcie.InventorySelector("1", "0", "3"),),
            {"profile_name": "saved"},
        ),
    ],
)
async def test_required_scope_precedes_discovery(
    mock_hmc, operation, args, kwargs, system
):
    async with client() as hmc:
        logged_in = mock_hmc.calls.call_count
        with pytest.raises(ValueError, match="system_name_or_uuid"):
            await operation(hmc, LPAR, *args, **kwargs, system_name_or_uuid=system)
        assert mock_hmc.calls.call_count == logged_in


@pytest.mark.parametrize("after", [feed(ADAPTER), None])
async def test_first_add_needs_independent_readback(mock_hmc, monkeypatch, after):
    fleet(mock_hmc, monkeypatch)
    identity = f"lpar,2,{LPAR},Not Activated,1\n"
    cli = AsyncMock(side_effect=[identity, "No results were found.\n", identity])
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    mock_hmc.get(PATH).mock(
        side_effect=[
            httpx.Response(204),
            httpx.Response(200, text=after) if after else httpx.Response(204),
        ]
    )
    put = mock_hmc.put(PATH).respond(201, text=ADAPTER)
    async with client() as hmc:
        result = await add(hmc, addl_vlan_ids=[2, 3])
    assert put.call_count == 1 and cli.await_count == 3
    assert (result.adapter is not None) == bool(after)
    assert result.creation_verification.status == (
        "verified" if after else "unavailable"
    )
