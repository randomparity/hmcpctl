"""Typed observation and hold semantics over the caller's client."""

import pytest
from lifecycle_fixtures import (
    FRAME,
    LPAR,
    MAPPING,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    SYSTEM,
    VIOS,
    VIOS_PATH,
    client,
    feed,
    fleet,
    vios,
)

from hmcpctl import api
from hmcpctl.operations.logical import engine
from hmcpctl.operations.lpar.workflow_contract import PARTITION_LEDGER

pytestmark = pytest.mark.asyncio


def _inventory(router, monkeypatch):
    fleet(router, monkeypatch)
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    router.get(PART + "/ClientNetworkAdapter").respond(204)
    detail = vios(MAPPING).replace(
        "</VirtualIOServer>", "<VirtualFibreChannelMappings/></VirtualIOServer>"
    )
    return router.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=detail
    )


@pytest.mark.parametrize("action", ["inspect", "prepare", "release"])
async def test_unrelated_parent(mock_hmc, monkeypatch, action):
    _inventory(mock_hmc, monkeypatch)
    async with client() as hmc:

        async def prepare():
            return await api.prepare_host_handoff(
                hmc,
                LPAR,
                action="prepare",
                system_name_or_uuid=SYSTEM,
                hold=True,
                consumer_label="first",
            )

        held = (await prepare()).hold if action == "release" else None
        listing = mock_hmc.get(PARTITIONS).respond(
            200, text=feed(PARTITION.replace(SYSTEM, OTHER))
        )
        with pytest.raises(api.HMCError, match="parent"):
            if held:
                await api.prepare_host_handoff(
                    hmc,
                    LPAR,
                    action="release",
                    system_name_or_uuid=SYSTEM,
                    hold_id=held.hold_id,
                )
            elif action == "prepare":
                await prepare()
            else:
                await api.inspect_lpar(
                    hmc, "lpar", system_name_or_uuid=SYSTEM, include=("rmc",)
                )
        listing.respond(200, text=feed(PARTITION))
        current = await api.prepare_host_handoff(
            hmc, LPAR, system_name_or_uuid=SYSTEM, action="prepare"
        )
        assert current.hold == held


async def test_inspect_mapping(mock_hmc, monkeypatch):
    grouped = _inventory(mock_hmc, monkeypatch)
    async with client() as hmc:

        async def inspect():
            return await api.inspect_lpar(
                hmc,
                LPAR,
                system_name_or_uuid=SYSTEM,
                include=("resources", "profile_drift", "rmc"),
            )

        result = await inspect()
        assert result.uuid == LPAR and result.profile_drift.status == "unavailable"
        assert result.resources.storage_source.status == "ok"
        (mapping,) = result.resources.mappings
        assert (mapping.vios_uuid, mapping.client_uuid, mapping.mapping_id) == (
            VIOS,
            LPAR,
            "vhost0/vtscsi0",
        )
        assert mapping.server_adapter == "vhost0" and mapping.target_device == "vtscsi0"
        grouped.respond(200, text=vios(MAPPING))
        unavailable = await inspect()
        assert unavailable.resources.storage_source.status == "unavailable"
        with pytest.raises(ValueError, match="section"):
            await api.inspect_lpar(
                hmc, LPAR, system_name_or_uuid=SYSTEM, include=("other",)
            )


async def test_handoff_hold(mock_hmc, monkeypatch):
    _inventory(mock_hmc, monkeypatch)
    async with client() as hmc:

        async def prepare(label=None):
            return await api.prepare_host_handoff(
                hmc,
                LPAR,
                system_name_or_uuid=SYSTEM,
                action="prepare",
                consumer_label=label,
                hold=label is not None,
            )

        async def release(token):
            return await api.prepare_host_handoff(
                hmc, LPAR, system_name_or_uuid=SYSTEM, action="release", hold_id=token
            )

        result = await prepare("first")
        assert result.hold.agent_id == "agent" and result.hold.hold_id
        assert result.document.hold.hold_id is None
        assert result.document.observed.adapters.items == ()
        assert result.document.observed.resources.mappings[0].client_uuid == LPAR
        assert result.document.references.connection == "<default>"
        assert result.document.unchecked_tools
        assert (await prepare()).hold == result.hold
        with pytest.raises(api.OperationRefused, match="partition_held"):
            await prepare("second")
        assert (await release(result.hold.hold_id)).document is None
        assert (await prepare()).hold is None
        second = (await prepare("second")).hold
        assert second.hold_id != result.hold.hold_id
        assert (await release(result.hold.hold_id)).hold.consumer_label == "second"


@pytest.mark.parametrize(
    "network,invalid",
    [
        ({"address": "192.0.2.1/24", "routes": [], "dns": []}, False),
        ({"routes": [{"destination": "0.0.0.0/0", "gateway": "192.0.2.1"}]}, False),
        ({"routes": [{"destination": "0.0.0.0/0"}]}, True),
        ({"routes": [{"destination": "bogus", "gateway": "1.2.3.4"}]}, True),
        ({"dns": ["bad"]}, True),
        ("broken", True),
    ],
)
async def test_handoff_declared(mock_hmc, monkeypatch, network, invalid):
    _inventory(mock_hmc, monkeypatch)

    async def declare(ctx):
        ctx.ledger_add("partition", PARTITION_LEDGER, SYSTEM, LPAR, {"lpar_uuid": LPAR})
        return engine.BodyResult("configured")

    engine.submit(
        engine.OperationRequest(
            "hmc_provision_lpar",
            "agent",
            "<default>",
            "hmc.test",
            "installed",
            {"install": {"network": network}},
        ),
        declare,
    )
    async with client() as hmc:
        result = await api.prepare_host_handoff(
            hmc, LPAR, system_name_or_uuid=SYSTEM, action="prepare"
        )
        declaration = result.document.declared
        if invalid:
            assert declaration.source == "unavailable" and declaration.network is None
        elif network.get("address"):
            assert declaration.network.routes == declaration.network.dns == ()
        else:
            assert declaration.network.dns is None
            assert declaration.network.routes[0].gateway == "192.0.2.1"
