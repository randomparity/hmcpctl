"""A false empty collection must not authorize a network write."""

from unittest.mock import AsyncMock

import pytest
from conftest import captured_system_entry
from lifecycle_fixtures import (
    FRAME,
    LPAR,
    OTHER,
    PART,
    PARTITION,
    SYSTEM,
    client,
    feed,
    fleet,
    frame_summaries,
)

from hmcpctl._api_network import add_network_adapter
from hmcpctl.documents.adapters import ClientNetworkAdapterSpec
from hmcpctl.errors import HMCCLIError, HMCError

pytestmark = pytest.mark.asyncio
PATH = PART + "/ClientNetworkAdapter"
IDENTITY = f"lpar,2,{LPAR},Not Activated,1"
EMPTY = "No results were found."


async def refused(router):
    put = router.put(PATH).respond(201)
    async with client() as hmc:
        with pytest.raises(HMCError):
            await add_network_adapter(
                hmc, LPAR, ClientNetworkAdapterSpec(42), system_name_or_uuid=SYSTEM
            )
    assert not put.called


@pytest.mark.parametrize(
    "position,answer",
    [
        (0, "other,2," + LPAR + ",Not Activated,1"),
        (0, IDENTITY.replace(",2,", ",3,")),
        (0, IDENTITY.replace(LPAR, OTHER)),
        (0, IDENTITY.replace("Not Activated", "Running")),
        (0, IDENTITY[:-1] + "0"),
        (0, IDENTITY + ",extra"),
        (0, IDENTITY + "\n" + IDENTITY),
        (0, IDENTITY + "\n[stderr]\nwarning"),
        (0, '"unterminated'),
        (0, ""),
        (1, "2,4"),
        (1, ""),
        (1, " " + EMPTY),
        (1, EMPTY + "\n\n"),
        (1, EMPTY + "\n[stderr]\nwarning"),
        (1, HMCCLIError("command failed")),
        (2, IDENTITY.replace(LPAR, OTHER)),
        (2, IDENTITY[:-1] + "0"),
    ],
)
async def test_refuse_uncertain_cli(mock_hmc, monkeypatch, position, answer):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).respond(204)
    replies = [IDENTITY + "\r\n", EMPTY + "\r\n", IDENTITY]
    replies[position] = answer
    cli = AsyncMock(side_effect=replies)
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    assert cli.await_count == position + 1
    for index, call in enumerate(cli.await_args_list):
        assert call.kwargs == {"include_stderr": True, "max_output_bytes": 4096}
        if index != 1:
            assert call.args[1] == (
                "lssyscfg -r lpar -m '8375-42A*SERIAL0' --filter lpar_ids=2 "
                "-F name,lpar_id,uuid,state,resource_config"
            )


@pytest.mark.parametrize(
    "status,body,headers",
    [
        (200, "", {}),
        (200, "<feed", {}),
        (206, "", {}),
        (204, " ", {}),
        (204, "", {"Link": "</other>"}),
        (204, "", {"Content-Range": "bytes 0-1/2"}),
        (204, "", {"Content-Length": "1"}),
        (204, "", {"Transfer-Encoding": "chunked"}),
        (204, "", {"Warning": "stale"}),
        (204, "", {"Content-Encoding": "gzip"}),
    ],
)
async def test_unclean_rest_never_queries_cli(
    mock_hmc, monkeypatch, status, body, headers
):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PATH).respond(status, text=body, headers=headers)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    cli.assert_not_awaited()


@pytest.mark.parametrize(
    "before,after",
    [
        ("not activated", "running"),
        ("<PartitionID>2</PartitionID>", ""),
        (">2</PartitionID>", ">0</PartitionID>"),
        (SYSTEM, OTHER),
        ("frame", "renamed"),
        ("operating", "recovery"),
        ("SERIAL0", "bad*serial"),
        ("SERIAL0", ""),
    ],
)
async def test_refuse_unbound_target(mock_hmc, monkeypatch, before, after):
    fleet(mock_hmc, monkeypatch)
    frame = captured_system_entry(SYSTEM, "frame")
    if before in frame:
        mock_hmc.get(FRAME).respond(200, text=feed(frame.replace(before, after)))
    else:
        mock_hmc.get(PART).respond(200, text=PARTITION.replace(before, after))
    mock_hmc.get(PATH).respond(204)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    cli.assert_not_awaited()


@pytest.mark.parametrize("conflict", ["mismatch", "duplicate"])
async def test_refuse_conflicting_mtms(mock_hmc, monkeypatch, conflict):
    fleet(mock_hmc, monkeypatch)
    rows = [{"UUID": SYSTEM, "SystemName": "frame", "State": "operating"}]
    if conflict == "duplicate":
        rows.append(
            {
                "UUID": OTHER,
                "SystemName": "other",
                "State": "operating",
                "MTMS": "8375-42A*SERIAL0",
            }
        )
    else:
        rows[0]["MTMS"] = "8375-42A*SERIAL1"
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(200, json=rows)
    mock_hmc.get(PATH).respond(204)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    cli.assert_not_awaited()


async def test_refuse_reassigned_system_name(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    summaries = frame_summaries(mock_hmc, True)
    mock_hmc.get(PATH).respond(204)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    assert summaries.call_count == 2
    cli.assert_not_awaited()


async def test_disconnected_system_blocks_first_add(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    frame = mock_hmc.get(FRAME)
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
        200, json=[{"UUID": SYSTEM, "SystemName": "frame", "State": "no connection"}]
    )
    mock_hmc.get(PATH).respond(204)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    await refused(mock_hmc)
    assert not frame.called
    cli.assert_not_awaited()
