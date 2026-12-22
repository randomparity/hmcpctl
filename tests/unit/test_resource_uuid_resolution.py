"""UUID equivalence, duplicate policies and pre-write containment in resolution."""

from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from conftest import captured_lpar_entry, make_config, mock_system_summaries
from resource_uuid_cases import INVALID_UUIDS, MIXED, NIL, NON_STRING_UUIDS, VALID_UUIDS

from hmcpctl.client.client_resolution import (
    ambiguity_candidate_ids,
    ambiguous_parent_details,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCCLIError, HMCError, HMCTransportError, HMCValidationError
from hmcpctl.operations.lpar.core import delete_lpar
from hmcpctl.operations.lpar.profiles import sync
from hmcpctl.operations.systems.core import power_system
from hmcpctl.resource_identity import (
    resolve_lpar_uuid,
    resolve_vios_uuid,
    summary_matching,
)
from hmcpctl.ssh import selectors
from hmcpctl.ssh.lpar import _match_uuid_name

SYSTEM = "eeeeeeee-1111-2222-3333-444444444444"
PARENT = {"UUID": SYSTEM, "SystemName": "Frame", "State": "operating"}
CHILDREN = [{"UUID": MIXED}, {"UUID": NIL}]


@pytest.mark.parametrize("value", VALID_UUIDS)
def test_equivalent_summaries_preserve_the_selected_row(value):
    first = dict(PARENT, UUID=value)
    rows = [first, dict(first, UUID=value.swapcase()), {"UUID": None}]
    assert summary_matching(rows, "Frame") is first
    assert summary_matching(rows, value.swapcase()) is first
    assert summary_matching(rows, "frame") is None
    assert first["UUID"] == value


@pytest.mark.parametrize("selector", ["Frame", SYSTEM.upper()])
@pytest.mark.parametrize(
    "change", [{"SystemName": "frame"}, {"State": "no connection"}]
)
def test_conflicting_summary_aliases_fail_in_either_order(selector, change):
    alias = dict(PARENT, UUID=SYSTEM.upper(), **change)
    error = HMCError if selector == "Frame" else ValueError
    for rows in ([PARENT, alias], [alias, PARENT]):
        with pytest.raises(error, match="[Cc]onflicting"):
            summary_matching(rows, selector)


@pytest.mark.parametrize("invalid", [*INVALID_UUIDS, *NON_STRING_UUIDS])
@pytest.mark.asyncio
async def test_invalid_identity_cannot_supply_a_write_target(invalid):
    hmc = AsyncMock()
    hmc.list_system_summaries.return_value = [dict(PARENT, UUID=invalid)]
    with pytest.raises(ValueError, match="UUID metadata"):
        await power_system(hmc, "Frame", power_on=True)
    hmc.power_on_system.assert_not_awaited()


@pytest.mark.asyncio
async def test_name_conflict_prevents_power_and_ssh_fallback(monkeypatch):
    hmc = AsyncMock(spec=HMCClient)
    hmc.list_system_summaries.return_value = [
        PARENT,
        dict(PARENT, UUID=SYSTEM.upper(), SystemName="Other"),
    ]
    fallback = AsyncMock()
    monkeypatch.setattr(selectors, "resolve_system_cli_name", fallback)
    with pytest.raises(HMCError, match="conflicting names"):
        await power_system(hmc, "Frame", power_on=True)
    with pytest.raises(ValueError, match="Conflicting"):
        await selectors.resolve_system_name(hmc, SYSTEM)
    hmc.power_on_system.assert_not_awaited()
    fallback.assert_not_awaited()


@pytest.mark.parametrize("invalid", [*INVALID_UUIDS, *NON_STRING_UUIDS])
def test_invalid_identity_cannot_prove_a_distinct_candidate(invalid):
    with pytest.raises(ValueError, match="candidate UUID metadata"):
        ambiguity_candidate_ids([{"UUID": invalid}, {"UUID": NIL}], "LPAR", "a")


def test_case_aliases_are_repeated_candidates():
    with pytest.raises(ValueError, match="not distinct"):
        ambiguity_candidate_ids([{"UUID": MIXED}, {"UUID": MIXED.lower()}], "VIOS", "a")


@pytest.mark.asyncio
async def test_parent_join_uses_one_read_and_reports_original_ids():
    reads = AsyncMock(return_value=[{"UUID": MIXED.upper()}, {"UUID": NIL}])
    summaries = [PARENT, dict(PARENT, UUID=SYSTEM.upper())]
    result = await ambiguous_parent_details(CHILDREN, summaries, "LPAR", "x", reads)
    reads.assert_awaited_once_with(SYSTEM)
    assert result == f"{NIL} on 'Frame' ({SYSTEM}), {MIXED} on 'Frame' ({SYSTEM})"


@pytest.mark.asyncio
@pytest.mark.parametrize("same_system", [True, False])
async def test_child_alias_in_two_observations_is_not_unique(same_system):
    alias = {"UUID": MIXED.lower()}
    summaries = [PARENT]
    if same_system:
        reads = AsyncMock(return_value=[*CHILDREN, alias])
    else:
        summaries.append(dict(PARENT, UUID=NIL, SystemName="Other"))
        reads = AsyncMock(side_effect=[CHILDREN, [alias]])
    with pytest.raises(ValueError, match=f"{MIXED} must each belong to exactly one"):
        await ambiguous_parent_details(CHILDREN, summaries, "VIOS", "x", reads)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "parents",
    [
        [dict(PARENT, UUID="malformed")],
        [PARENT, dict(PARENT, UUID=SYSTEM.upper(), State="no connection")],
    ],
)
async def test_unusable_parent_refused_before_child_read(parents):
    reads = AsyncMock(return_value=CHILDREN)
    with pytest.raises(ValueError, match="cannot identify|Conflicting"):
        await ambiguous_parent_details(CHILDREN, parents, "LPAR", "x", reads)
    reads.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("resolver", [resolve_lpar_uuid, resolve_vios_uuid])
async def test_invalid_named_uuid_refused(resolver):
    hmc = AsyncMock()
    hmc.find_partition_by_name.return_value = {"UUID": "invalid"}
    hmc.find_vios_by_name.return_value = {"UUID": "invalid"}
    with pytest.raises(ValueError, match="UUID"):
        await resolver(hmc, "partition")


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [UUID(MIXED), NIL])
async def test_wrong_or_non_string_member_cannot_authorize_override(other):
    hmc = AsyncMock()
    hmc.list_logical_partitions.return_value = [{"UUID": other}]
    hmc.get_logical_partition.return_value = {"Resource": {"PartitionName": "a"}}
    hmc.get_quick_property.return_value = "not activated"
    with pytest.raises(ValueError, match="does not belong"):
        await delete_lpar(
            hmc, MIXED, system_name_or_uuid=SYSTEM, ownership_override=True
        )
    hmc.get_logical_partition.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.parametrize("row", [f" {MIXED}", MIXED + " ", MIXED.replace("-", "")])
def test_ssh_uuid_field_must_be_valid(row):
    with pytest.raises(HMCCLIError, match="Could not resolve"):
        _match_uuid_name(f"{row},target", MIXED, "LPAR")


def test_ssh_rejects_conflicting_names_and_keeps_embedded_commas():
    rows = f"{MIXED},Name,1\n{MIXED.upper()},Name,1"
    assert _match_uuid_name(rows, MIXED.lower(), "LPAR") == "Name,1"
    with pytest.raises(HMCValidationError, match="Conflicting"):
        _match_uuid_name(f"{rows}\n{MIXED},name,1", MIXED, "LPAR")


@pytest.mark.asyncio
async def test_equivalent_summaries_preserve_scoped_request_spelling(mock_hmc):
    mock_system_summaries(
        mock_hmc, (SYSTEM.upper(), "Frame", "operating"), (SYSTEM, "Frame", "operating")
    )
    path = f"/rest/api/uom/ManagedSystem/{SYSTEM.upper()}/LogicalPartition"
    feed = f'<feed xmlns="http://www.w3.org/2005/Atom">{captured_lpar_entry(MIXED.lower(), "x")}</feed>'
    listing = mock_hmc.get(path).respond(200, text=feed)
    async with HMCClient(make_config()) as hmc:
        assert await resolve_lpar_uuid(hmc, MIXED, system_name_or_uuid="Frame") == MIXED
    assert listing.call_count == 1


@pytest.mark.asyncio
async def test_conflicting_cli_names_stop_profile_sync_even_with_override(monkeypatch):
    hmc = AsyncMock()
    hmc.list_system_summaries.side_effect = [[PARENT], HMCTransportError("unavailable")]
    hmc.list_logical_partitions.return_value = [{"UUID": MIXED.upper()}]
    hmc.get_logical_partition.return_value = {"Resource": {"PartitionName": "Guest"}}
    listing = AsyncMock(return_value=f"{SYSTEM},Other\n{SYSTEM.upper()},Frame")
    monkeypatch.setattr("hmcpctl.ssh.lpar.run_hmc_command", listing)
    write = AsyncMock()
    monkeypatch.setattr(sync, "sync_lpar_profile", write)
    with pytest.raises(HMCValidationError, match="Conflicting CLI names"):
        await sync.synchronize_lpar_profile(
            hmc, MIXED, system_name_or_uuid="Frame", ownership_override=True
        )
    listing.assert_awaited_once()
    write.assert_not_awaited()


@pytest.mark.asyncio
async def test_boolean_and_number_are_conflicting_summary_evidence():
    hmc = AsyncMock()
    hmc.list_system_summaries.return_value = [
        dict(PARENT, MaximumPartitions=1),
        dict(PARENT, UUID=SYSTEM.upper(), MaximumPartitions=True),
    ]
    with pytest.raises(HMCError, match="conflicting"):
        await power_system(hmc, "Frame", power_on=True)
    hmc.power_on_system.assert_not_awaited()
