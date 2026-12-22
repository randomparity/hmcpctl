"""Unscoped listings read system by system and name what they skip (ADR 0197, #1309)."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from conftest import live_fixture

from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCTransportError
from hmcpctl.operations.systems.fleet import (
    FleetListing,
    UnreadableSystem,
    read_fleet,
    read_fleet_quick_all,
)

R1_UUID = "11111111-1111-1111-1111-111111111111"
E2_UUID = "22222222-2222-2222-2222-222222222222"


def _system(uuid: str | None, name: str, state: object, detailed: str = ""):
    """A ManagedSystem/quick/All summary, keyed as tests/fixtures/live/rest-ms-quick-all.json."""
    summary = {"SystemName": name, "State": state, "StateDetail": detailed}
    return {"UUID": uuid, **summary} if uuid else summary


def _hmc(systems, *rereads):
    hmc = AsyncMock()
    hmc.list_system_summaries.side_effect = [systems, *rereads]
    return hmc


def _reader(by_uuid):
    async def read(uuid: str):
        result = by_uuid[uuid]
        if isinstance(result, Exception):
            raise result
        return result

    return AsyncMock(side_effect=read)


@pytest.mark.asyncio
async def test_skips_and_names_a_system_that_is_not_operating():
    hmc = _hmc(
        [
            _system(R1_UUID, "sys-R1", "No Connection", "Connecting"),
            _system(E2_UUID, "sys-E2", "operating"),
        ]
    )
    read = _reader({E2_UUID: [{"UUID": "lpar-1"}]})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing == FleetListing(
        [
            {
                "UUID": "lpar-1",
                "ManagedSystem": {"UUID": E2_UUID, "SystemName": "sys-E2"},
            }
        ],
        [UnreadableSystem("sys-R1", R1_UUID, "No Connection", "Connecting")],
    )
    read.assert_awaited_once_with(E2_UUID)


@pytest.mark.asyncio
async def test_state_comparison_ignores_case_and_padding():
    hmc = _hmc([_system(E2_UUID, "sys-E2", " Operating ")])
    read = _reader({E2_UUID: [{"UUID": "lpar-1"}]})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing.unreadable_systems == []
    assert listing.entries == [
        {"UUID": "lpar-1", "ManagedSystem": {"UUID": E2_UUID, "SystemName": "sys-E2"}}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [None, 7])
async def test_a_system_without_a_state_string_is_unreadable(state):
    hmc = _hmc([_system(E2_UUID, "sys-E2", state)])
    read = _reader({})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing.unreadable_systems == [
        UnreadableSystem("sys-E2", E2_UUID, None, None)
    ]
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_system_without_a_uuid_is_named_and_not_read():
    hmc = _hmc([_system(None, "sys-R1", "operating")])
    read = _reader({})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing.unreadable_systems == [
        UnreadableSystem("sys-R1", None, "operating", None)
    ]
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_uuid_that_is_not_uuid_shaped_is_named_and_not_read():
    hmc = _hmc([_system("../ManagedSystem", "sys-R1", "operating")])
    read = _reader({})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing.unreadable_systems == [
        UnreadableSystem("sys-R1", "../ManagedSystem", "operating", None)
    ]
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_summary_that_is_not_an_object_is_named_and_not_read():
    read = _reader({})

    listing = await read_fleet(_hmc(["sys-R1"]), read, "LPARs")

    assert listing.unreadable_systems == [UnreadableSystem(None, None, None, None)]
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_fleet_over_the_discovery_bound_is_refused_before_any_read():
    systems = [
        _system(f"{index:08d}-0000-0000-0000-000000000000", f"sys-{index}", "operating")
        for index in range(101)
    ]
    read = _reader({})

    with pytest.raises(ValueError, match="supply managed-system scope"):
        await read_fleet(_hmc(systems), read, "LPARs")
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_system_that_stops_operating_mid_read_is_named():
    hmc = _hmc(
        [
            _system(R1_UUID, "sys-R1", "operating"),
            _system(E2_UUID, "sys-E2", "operating"),
        ],
        [_system(R1_UUID, "sys-R1", "No Connection", "Connecting")],
    )
    read = _reader({R1_UUID: HMCError("refused", 204), E2_UUID: [{"UUID": "lpar-2"}]})

    listing = await read_fleet(hmc, read, "LPARs")

    assert listing == FleetListing(
        [
            {
                "UUID": "lpar-2",
                "ManagedSystem": {"UUID": E2_UUID, "SystemName": "sys-E2"},
            }
        ],
        [UnreadableSystem("sys-R1", R1_UUID, "No Connection", "Connecting")],
    )


@pytest.mark.asyncio
async def test_an_error_from_a_system_still_operating_fails_the_listing():
    hmc = _hmc(
        [_system(E2_UUID, "sys-E2", "operating")],
        [_system(E2_UUID, "sys-E2", "operating")],
    )
    error = HMCError("server error", 500)

    with pytest.raises(HMCError) as raised:
        await read_fleet(hmc, _reader({E2_UUID: error}), "LPARs")
    assert raised.value is error


@pytest.mark.asyncio
async def test_a_failed_state_reread_keeps_the_original_error():
    hmc = _hmc([_system(E2_UUID, "sys-E2", "operating")], HMCError("also down", 500))
    error = HMCError("server error", 500)

    with pytest.raises(HMCError) as raised:
        await read_fleet(hmc, _reader({E2_UUID: error}), "LPARs")
    assert raised.value is error


@pytest.mark.asyncio
async def test_a_system_missing_from_the_reread_keeps_the_original_error():
    hmc = _hmc([_system(E2_UUID, "sys-E2", "operating")], [])
    error = HMCError("server error", 500)

    with pytest.raises(HMCError) as raised:
        await read_fleet(hmc, _reader({E2_UUID: error}), "LPARs")
    assert raised.value is error


@pytest.mark.asyncio
async def test_the_reread_matches_the_failed_system_by_uuid():
    hmc = _hmc(
        [
            _system(R1_UUID, "sys-R1", "operating"),
            _system(E2_UUID, "sys-E2", "operating"),
        ],
        [
            _system(R1_UUID, "sys-R1", "No Connection"),
            _system(E2_UUID, "sys-E2", "operating"),
        ],
    )
    error = HMCError("server error", 500)

    with pytest.raises(HMCError) as raised:
        await read_fleet(hmc, _reader({R1_UUID: [], E2_UUID: error}), "LPARs")
    assert raised.value is error


@pytest.mark.asyncio
async def test_the_captured_no_connection_systems_are_named_and_not_read():
    """quick/All as captured while two systems had no connection (#1309)."""
    body = json.loads(live_fixture("rest-ms-quick-all-no-connection-v11r2")["body"])
    read = AsyncMock(return_value=[])

    listing = await read_fleet(_hmc(body), read, "LPARs")

    assert [
        (s.system_name, s.state, s.detailed_state) for s in listing.unreadable_systems
    ] == [
        ("sys-R11", "no connection", None),
        ("sys-R8", "no connection", None),
    ]
    assert read.await_count == 9


@pytest.mark.asyncio
async def test_fleet_retains_parent_without_mutation_or_extra_reads():
    shared = {"UUID": "same-child", "Resource": {"PartitionName": "same-name"}}
    hmc = _hmc(
        [
            _system(R1_UUID, "sys-R1", "operating"),
            _system(E2_UUID, "sys-E2", "operating"),
        ]
    )
    read = _reader({R1_UUID: [shared], E2_UUID: [shared]})
    listing = await read_fleet(hmc, read, "LPARs")
    assert [entry["ManagedSystem"] for entry in listing.entries] == [
        {"UUID": R1_UUID, "SystemName": "sys-R1"},
        {"UUID": E2_UUID, "SystemName": "sys-E2"},
    ]
    assert "ManagedSystem" not in shared
    assert all(entry["Resource"] == shared["Resource"] for entry in listing.entries)
    assert read.await_count == 2
    hmc.list_system_summaries.assert_awaited_once_with()
    assert len(hmc.mock_calls) == 1


QUICK_SYSTEM = "00000002-abcd-4ef0-8abc-000000000002"
QUICK_ITEMS = json.loads(live_fixture("rest-lpar-quick-all")["body"])


def _bulk_hmc(systems, answer):
    """One summary read only: the bulk path and its fallback share it (ADR 0248)."""
    hmc = _hmc(systems)
    if isinstance(answer, Exception):
        hmc.list_quick_all.side_effect = answer
    else:
        hmc.list_quick_all.return_value = answer
    return hmc


@pytest.mark.asyncio
async def test_bulk_read_projects_each_item():
    hmc = _bulk_hmc(
        [
            _system(QUICK_SYSTEM.upper(), "sys-R1", "operating"),
            _system(E2_UUID, "sys-E2", "Power Off"),
        ],
        QUICK_ITEMS,
    )
    read = _reader({})

    listing = await read_fleet_quick_all(hmc, "LogicalPartition", read, "LPARs")

    hmc.list_system_summaries.assert_awaited_once_with()
    hmc.list_quick_all.assert_awaited_once_with("LogicalPartition")
    read.assert_not_awaited()
    assert listing == FleetListing(
        [
            {
                "UUID": item["UUID"],
                "title": None,
                "link": None,
                "ResourceType": "LogicalPartition",
                "Resource": item,
                "ManagedSystem": {"UUID": QUICK_SYSTEM.upper(), "SystemName": "sys-R1"},
            }
            for item in QUICK_ITEMS
        ]
    )


@pytest.mark.asyncio
async def test_bulk_entry_falls_back_to_href_and_item_name():
    hmc = _bulk_hmc([_system(E2_UUID, "sys-E2", "operating")], QUICK_ITEMS[:1])

    listing = await read_fleet_quick_all(hmc, "LogicalPartition", _reader({}), "LPARs")

    assert listing.entries[0]["ManagedSystem"] == {
        "UUID": QUICK_SYSTEM,
        "SystemName": QUICK_ITEMS[0]["SystemName"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first",
    [
        _system(R1_UUID, "sys-R1", "no connection"),
        _system(R1_UUID, "sys-R1", "standby"),
        _system(None, "sys-R1", "operating"),
    ],
)
async def test_gate_reads_per_system_when_a_system_is_not_ready(first):
    hmc = _bulk_hmc([first, _system(E2_UUID, "sys-E2", "operating")], QUICK_ITEMS)
    read = _reader({E2_UUID: [{"UUID": "lpar-1"}]})

    listing = await read_fleet_quick_all(hmc, "LogicalPartition", read, "LPARs")

    hmc.list_system_summaries.assert_awaited_once_with()
    hmc.list_quick_all.assert_not_awaited()
    read.assert_awaited_once_with(E2_UUID)
    assert [entry["UUID"] for entry in listing.entries] == ["lpar-1"]
    assert len(listing.unreadable_systems) == 1


@pytest.mark.asyncio
async def test_an_empty_fleet_sends_no_bulk_request():
    hmc = _bulk_hmc([], QUICK_ITEMS)

    listing = await read_fleet_quick_all(hmc, "LogicalPartition", _reader({}), "LPARs")

    assert listing == FleetListing([])
    hmc.list_quick_all.assert_not_awaited()


def _with(**changes):
    return [{**QUICK_ITEMS[0], **changes}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "cause"),
    [
        (HMCError("GET failed", 404, "<Message>secret-host</Message>"), "HTTP 404"),
        (HMCError("GET failed", 500, "internal"), "HTTP 500"),
        (HMCTransportError("GET timed out at secret-host"), "HMCTransportError"),
        (["not an object"], "unplaceable item"),
        (_with(UUID="not-a-uuid"), "unplaceable item"),
        (_with(AssociatedManagedSystem=None), "unplaceable item"),
        (_with(AssociatedManagedSystem=7), "unplaceable item"),
        (
            _with(AssociatedManagedSystem="https://h/rest/api/uom/LogicalPartition/x"),
            "unplaceable item",
        ),
        (
            _with(AssociatedManagedSystem="https://h/rest/api/uom/ManagedSystem/nope"),
            "unplaceable item",
        ),
    ],
)
async def test_unplaceable_bulk_answer_falls_back(answer, cause, caplog):
    hmc = _bulk_hmc([_system(E2_UUID, "sys-E2", "operating")], answer)
    read = _reader({E2_UUID: [{"UUID": "lpar-1"}]})

    listing = await read_fleet_quick_all(hmc, "LogicalPartition", read, "LPARs")

    hmc.list_system_summaries.assert_awaited_once_with()
    hmc.list_quick_all.assert_awaited_once()
    read.assert_awaited_once_with(E2_UUID)
    assert listing == FleetListing(
        [{"UUID": "lpar-1", "ManagedSystem": {"UUID": E2_UUID, "SystemName": "sys-E2"}}]
    )
    [record] = caplog.records
    assert record.levelname == "WARNING"
    message = record.getMessage()
    assert cause in message and "reading each managed system" in message
    assert "secret-host" not in message


@pytest.mark.asyncio
async def test_bulk_read_refuses_more_than_the_discovery_limit():
    hmc = _bulk_hmc(
        [_system(E2_UUID, f"sys-{n}", "operating") for n in range(101)], QUICK_ITEMS
    )

    with pytest.raises(ValueError, match="supply managed-system scope"):
        await read_fleet_quick_all(hmc, "LogicalPartition", _reader({}), "LPARs")
    hmc.list_quick_all.assert_not_awaited()


@pytest.mark.parametrize("stage", ["bulk", "scoped", "state-reread"])
@pytest.mark.asyncio
async def test_pin_mismatch_stops_fleet_without_fallback_requests(stage):
    failure = HMCTLSFingerprintError("pin mismatch")
    systems = [
        _system(R1_UUID, "first", "operating"),
        _system(E2_UUID, "second", "operating"),
    ]
    hmc = _hmc(systems, failure if stage == "state-reread" else systems)
    hmc.list_quick_all.side_effect = failure
    read = AsyncMock(
        side_effect=HMCError("ordinary read failure")
        if stage == "state-reread"
        else failure
    )
    with pytest.raises(HMCTLSFingerprintError) as caught:
        if stage == "bulk":
            await read_fleet_quick_all(hmc, "LogicalPartition", read, "LPARs")
        else:
            await read_fleet(hmc, read, "LPARs")
    assert caught.value is failure
    assert hmc.list_system_summaries.await_count == (
        2 if stage == "state-reread" else 1
    )
    assert read.await_count == (0 if stage == "bulk" else 1)


@pytest.mark.asyncio
async def test_state_reread_keeps_reported_uuid_case():
    from resource_uuid_cases import MIXED

    hmc = _hmc(
        [_system(MIXED, "system", "operating")],
        [
            _system("bad", "other", "operating"),
            _system(MIXED.upper(), "system", "standby"),
        ],
    )
    listing = await read_fleet(hmc, _reader({MIXED: HMCError("refused")}), "LPARs")
    assert listing.unreadable_systems[0].system_uuid == MIXED.upper()


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("state", ["standby", "operating"])
async def test_state_reread_requires_consistent_aliases(reverse, state):
    from resource_uuid_cases import MIXED

    rows = [
        _system(MIXED.upper(), "system", "standby"),
        _system(MIXED, "system", state),
    ]
    if reverse:
        rows.reverse()
    hmc = _hmc([_system(MIXED, "system", "operating")], rows)
    read = _reader({MIXED: HMCError("scoped failure")})
    if state == "operating":
        with pytest.raises(HMCError, match="scoped failure"):
            await read_fleet(hmc, read, "LPARs")
    else:
        listing = await read_fleet(hmc, read, "LPARs")
        assert listing.unreadable_systems[0].system_uuid == rows[0]["UUID"]
