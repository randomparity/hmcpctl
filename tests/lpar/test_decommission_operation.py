"""Journaled ``hmc_decommission_lpar``: body, classifiers, result and handler (ADR 0320)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from itertools import chain, repeat
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from lpar.test_decommission_tool import (
    ADAPTER_FAULTS,
    CONTRADICTIONS,
    LPAR_UUID,
    OTHER_LPAR_UUID,
    RESPONSE_FAULTS,
    SYSTEM_UUID,
    VIOS_UUID,
    _client,
    _complete_storage_detail,
    _contradict,
    _lpar,
    _patch_common,
    _storage_detail,
    agreeing_adapter_evidence,
    edit_adapter_feed,
    serve_deletes,
    vscsi_row,
)
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS

from hmcpctl.errors import HMCError
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import BodyResult, OperationRequest
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.lpar.decommission import core as ops
from hmcpctl.operations.lpar.decommission.core import (
    EFFECT_KINDS,
    adapter_key,
    decommission_lpar,
    unmap_key,
)
from hmcpctl.operations.lpar.decommission.operation import (
    DEFAULT_ARGUMENTS,
    TOOL_NAME,
    decommission_body,
    decommission_classifiers,
    deletes_owned,
    preview,
    result_from_record,
)
from hmcpctl.server_tools.lpar.decommission import decommission_handler
from hmcpctl.tool_catalog import TOOL_SECURITY

hmc_decommission_lpar = decommission_handler(
    TOOL_SECURITY, lambda _name: True, lambda *_args: None
)
ARGUMENTS = {
    **DEFAULT_ARGUMENTS,
    "system_name_or_uuid": "system-a",
    "lpar_name_or_uuid": "aix-prod",
    "poll_interval": 1,
}
UNMAP = unmap_key(VIOS_UUID, "vhost0/vtscsi0")
ADAPTERS = [
    adapter_key(uuid)
    for uuid in (
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2",
        "cccccccc-cccc-cccc-cccc-ccccccccccc2",
        "dddddddd-dddd-dddd-dddd-ddddddddddd2",
    )
]


def _factory(hmc: Any):
    @asynccontextmanager
    async def opened(_connection: str, _host: str):
        yield hmc

    return opened


def _submit(
    hmc: Any,
    continuation: str = "none",
    request_id: str = "r1",
    arguments: dict[str, Any] = ARGUMENTS,
):
    request = OperationRequest(
        TOOL_NAME,
        "hmcpctl",
        "<default>",
        "hmc.test",
        request_id,
        arguments if continuation == "none" else {},
    )
    return engine.submit(
        request,
        decommission_body(
            arguments, _factory(hmc), authorized_vios=frozenset({VIOS_UUID})
        ),
        classifiers=decommission_classifiers(_factory(hmc)),
        continuation=continuation,
        wait_seconds=30,
    )


@pytest.fixture
def hmc(monkeypatch):
    calls: list[str] = []
    _patch_common(monkeypatch, calls)
    client = _client()
    client.calls = calls
    return client


def _statuses(record: OperationRecord) -> dict[str, str]:
    return {effect.key: effect.status for effect in record.effects}


def test_a_clean_run_journals_each_write_and_completes(hmc):
    record = _submit(hmc)

    assert (record.state, record.outcome) == ("terminal", "completed")
    assert list(_statuses(record)) == [
        "power_off",
        UNMAP,
        *ADAPTERS,
        "delete_lpar",
    ]
    assert set(_statuses(record).values()) == {"applied"}
    assert record.system_uuid == SYSTEM_UUID and record.partition_uuid == LPAR_UUID
    result = result_from_record(record)
    assert result.resource_deleted is True and result.workflow_completed is True
    assert result.operation == record
    assert [s.step for s in result.steps] == [
        "power_off",
        "detach_storage_mappings",
        "detach_adapters",
        "delete_lpar",
    ]


def test_a_repeat_returns_the_operation_and_writes_nothing(hmc):
    first = _submit(hmc)
    again = _submit(hmc)

    assert again.operation_id == first.operation_id
    assert hmc.submit_job.await_count == 1
    assert hmc.delete_logical_partition.await_count == 1


def test_a_failed_detach_pauses_and_resume_continues_without_repeating(hmc):
    hmc.delete_storage_mapping.side_effect = [HMCError("HTTP 500"), None]

    paused = _submit(hmc)
    assert (paused.state, paused.outcome) == ("paused", "needs_attention")
    assert _statuses(paused) == {"power_off": "applied", UNMAP: "uncertain"}
    result = result_from_record(paused)
    assert result.steps[1].step == "detach_storage_mappings"
    assert result.steps[1].status == "error"

    # The mapping is still listed, so the detach is classified not applied and rerun;
    # the partition now reads off because this operation powered it off.
    hmc.get_logical_partition.return_value = _lpar(state="not activated")
    resumed = _submit(hmc, "resume")
    assert resumed.outcome == "completed"
    assert hmc.submit_job.await_count == 1
    assert hmc.delete_storage_mapping.await_count == 2
    power = result_from_record(resumed).steps[0]
    assert (power.step, power.status) == ("power_off", "ok")
    assert power.result["already_off"] is False


def test_abandon_writes_nothing(hmc):
    hmc.delete_storage_mapping.side_effect = HMCError("HTTP 500")
    _submit(hmc)
    abandoned = _submit(hmc, "abandon")

    assert (abandoned.state, abandoned.outcome) == ("terminal", "abandoned")
    assert hmc.delete_storage_mapping.await_count == 1
    assert hmc.delete_logical_partition.await_count == 0


def test_a_resume_after_the_delete_landed_reads_nothing(hmc):
    hmc.delete_logical_partition.side_effect = HMCError("connection reset")
    paused = _submit(hmc)
    assert _statuses(paused)["delete_lpar"] == "uncertain"

    hmc.list_logical_partitions.return_value = []
    hmc.get_logical_partition.reset_mock()
    resumed = _submit(hmc, "resume")

    assert (resumed.state, resumed.outcome) == ("terminal", "completed")
    hmc.get_logical_partition.assert_not_awaited()
    result = result_from_record(resumed)
    assert result.resource_deleted is True and result.workflow_completed is True
    assert result.lpar_uuid == LPAR_UUID
    assert result.blast_radius["lpar_uuid"] == LPAR_UUID
    assert any("inventory is unavailable" in w for w in result.warnings)


def test_incomplete_vscsi_inventory_pauses_with_no_effect_but_holds_the_guard(
    monkeypatch,
):
    _patch_common(monkeypatch, [])
    hmc = _client(complete=False)

    record = _submit(hmc)

    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert record.effects == ()
    assert record.partition_uuid == LPAR_UUID
    assert result_from_record(record).steps[1].status == "error"
    with pytest.raises(ValueError):
        result_from_record(replace(record, system_uuid=None))


def test_a_partition_another_operation_holds_ends_failed(hmc):
    async def hold(ctx):
        ctx.guard(SYSTEM_UUID, LPAR_UUID)
        return BodyResult("needs_attention")

    request = OperationRequest("hmc_power_lpar", "hmcpctl", "<default>", "h", "p", {})
    engine.submit(request, hold, wait_seconds=10)

    record = _submit(hmc)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "partition_busy" in record.warnings[0]
    hmc.submit_job.assert_not_awaited()


def test_the_guard_takes_lower_cased_uuids(monkeypatch):
    _patch_common(monkeypatch, [])

    async def upper(_hmc, _value):
        return SYSTEM_UUID.replace("1", "A")

    monkeypatch.setattr(ops, "resolve_system_uuid", upper)
    guarded: list[tuple[str, str]] = []
    journal = SimpleNamespace(
        set_phase=lambda _name: None,
        guard=lambda system, lpar: guarded.append((system, lpar)),
        recorded=lambda _key: None,
    )

    async def effect(_key, _kind, _target, write):
        return await write()

    journal.effect = effect
    hmc = _client()
    hmc._system_summaries.return_value[0]["UUID"] = SYSTEM_UUID.replace("1", "a")
    asyncio.run(
        decommission_lpar(
            hmc,
            "aix-prod",
            system_name_or_uuid="system-a",
            dry_run=True,
            journal=journal,
        )
    )
    assert guarded == [(SYSTEM_UUID.replace("1", "a"), LPAR_UUID)]


def test_a_resumed_ownership_refusal_names_no_selector(hmc, monkeypatch):
    hmc.delete_storage_mapping.side_effect = HMCError("HTTP 500")
    _submit(hmc)

    async def refuse(*_args, **_kwargs):
        raise PermissionError("LPAR 'aix-prod' is owned by another agent")

    monkeypatch.setattr(ops, "authorize_decommission_lpar_ownership_snapshot", refuse)
    resumed = _submit(hmc, "resume")

    assert (resumed.state, resumed.outcome) == ("paused", "needs_attention")
    assert resumed.warnings == ("HMCOperationError: HTTP status unavailable",)
    assert "aix-prod" not in " ".join(resumed.warnings)


# --- classifiers -----------------------------------------------------------------


def _classify(hmc: Any, key: str, target: str):
    kind = EFFECT_KINDS["unmap" if key.startswith("unmap.") else key]
    effect = EffectRecord(key, kind, target, "uncertain", None)
    classifier = decommission_classifiers(_factory(hmc))[kind]
    ctx = SimpleNamespace(
        host="hmc.test",
        connection="<default>",
        partition=(SYSTEM_UUID, LPAR_UUID),
        earlier_result={},
    )
    return asyncio.run(classifier(ctx, effect))


@pytest.mark.parametrize(
    ("state", "status"),
    [("not activated", "applied"), ("running", "needs_attention")],
)
def test_power_off_classifies_by_partition_state(state, status):
    hmc = _client()
    hmc.get_quick_property.return_value = state
    assert _classify(hmc, "power_off", f"lpar:{LPAR_UUID}").status == status


UNMAP_TARGET = f"vios:{VIOS_UUID}/mapping:vhost0/vtscsi0"


@pytest.mark.parametrize(
    ("holder", "status"),
    [
        (vscsi_row(LPAR_UUID), "not_applied"),
        (vscsi_row(LPAR_UUID.upper(), "VirtualDisk", "disk0"), "not_applied"),
        (vscsi_row(OTHER_LPAR_UUID), "needs_attention"),
        (vscsi_row(LPAR_UUID, target="vtscsi1"), "applied"),
        (None, "applied"),
    ],
)
def test_unmap_classifies_by_the_vios_mappings(holder, status):
    hmc = _client()
    detail = hmc.get_vios_storage_detail.return_value
    unloaded = vscsi_row(LPAR_UUID, "VirtualOpticalMedia", "", "vhost2", "vtopt0")
    del unloaded["Storage"], unloaded["ServerAdapter"]["BackingDeviceName"]
    rows = [unloaded] if holder is None else [holder, unloaded]
    detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"] = rows

    verdict = _classify(hmc, UNMAP, UNMAP_TARGET)

    assert verdict.status == status
    if status == "applied":
        assert verdict.identity == {
            "vios_uuid": VIOS_UUID,
            "mapping_id": "vhost0/vtscsi0",
        }
    loaded = f"vios:{VIOS_UUID}/mapping:vhost2/vtopt0"
    key = unmap_key(VIOS_UUID, "vhost2/vtopt0")
    assert _classify(hmc, key, loaded).status == "not_applied"


@pytest.mark.parametrize("fault", CONTRADICTIONS)
def test_unmap_stays_open_on_contradictory_evidence(fault):
    hmc = _client()
    detail = hmc.get_vios_storage_detail.return_value
    _contradict(detail, fault)
    with pytest.raises(HMCError, match=f"{VIOS_UUID} returned incomplete"):
        _classify(hmc, UNMAP, UNMAP_TARGET)


@pytest.mark.parametrize("detail", [None, {"Resource": {}}, _storage_detail()])
def test_unmap_stays_open_on_an_incomplete_read(detail):
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = detail
    with pytest.raises(HMCError, match="incomplete"):
        _classify(hmc, UNMAP, UNMAP_TARGET)


@pytest.mark.parametrize(
    ("key", "target"),
    [
        (unmap_key(OTHER_LPAR_UUID, "vhost0/vtscsi0"), UNMAP_TARGET),
        (unmap_key(VIOS_UUID, "vhost0/vtscsi1"), UNMAP_TARGET),
        (UNMAP, f"vios:{OTHER_LPAR_UUID}/mapping:vhost0/vtscsi0"),
        (UNMAP, f"lpar:{VIOS_UUID}/mapping:vhost0/vtscsi0"),
        (UNMAP, f"vios:{VIOS_UUID}/vhost0/vtscsi0"),
        (UNMAP, "vios:vios1/mapping:vhost0/vtscsi0"),
        (unmap_key(VIOS_UUID, ""), f"vios:{VIOS_UUID}/mapping:"),
    ],
)
def test_unmap_replay_refuses_an_unguarded_target_before_reading(key, target):
    hmc = _client()
    assert _classify(hmc, key, target).status == "needs_attention"
    hmc._request_with_uuid_path_arguments.assert_not_awaited()


def _pause_after_the_unmap(hmc) -> None:
    hmc.delete_adapter.side_effect = HMCError("HTTP 500")
    paused = _submit(hmc)
    assert _statuses(paused)[UNMAP] == "applied"
    hmc.delete_adapter.side_effect = None
    hmc.list_adapters.side_effect = None
    hmc.list_adapters.return_value = []
    hmc.get_logical_partition.return_value = _lpar(state="not activated")


def test_a_relisted_unmap_stops_teardown(hmc):
    _pause_after_the_unmap(hmc)

    record = _submit(hmc, "resume")

    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert hmc.delete_storage_mapping.await_count == 1
    hmc.delete_logical_partition.assert_not_awaited()
    [warning] = [w for w in result_from_record(record).warnings if "listed again" in w]
    assert VIOS_UUID in warning and "vhost0/vtscsi0" in warning

    detail = hmc.get_vios_storage_detail.return_value["Resource"]
    detail["VirtualSCSIMappings"]["VirtualSCSIMapping"].pop(0)
    assert _submit(hmc, "resume").outcome == "completed"
    assert hmc.delete_storage_mapping.await_count == 1


def test_a_refusal_after_an_applied_unmap_keeps_its_warning(hmc):
    _pause_after_the_unmap(hmc)
    _contradict(hmc.get_vios_storage_detail.return_value, "backing name")

    record = _submit(hmc, "resume")

    assert record.outcome == "needs_attention"
    hmc.delete_logical_partition.assert_not_awaited()
    assert any(
        "conflicting backing identities" in warning and VIOS_UUID in warning
        for warning in result_from_record(record).warnings
    )


_LISTED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2"
_GONE = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa9"


def _classify_adapter(
    hmc: Any,
    uuid: str = _LISTED,
    *,
    adapter_type: str = "ClientNetworkAdapter",
    lpar: str = f"lpar:{LPAR_UUID}",
    key: str | None = None,
    partition: tuple[str, str] | None = (SYSTEM_UUID, LPAR_UUID),
):
    kind = EFFECT_KINDS["adapter"]
    effect = EffectRecord(
        key or adapter_key(uuid),
        kind,
        f"{lpar}/{adapter_type}:{uuid}",
        "uncertain",
        None,
    )
    ctx = SimpleNamespace(host="h", connection="<default>", partition=partition)
    return asyncio.run(decommission_classifiers(_factory(hmc))[kind](ctx, effect))


def test_adapter_classifies_by_the_partition_inventory():
    hmc = _client()
    edit_adapter_feed(hmc, agreeing_adapter_evidence)
    assert _classify_adapter(hmc).status == "not_applied"
    verdict = _classify_adapter(hmc, _GONE)
    assert verdict.status == "applied"
    assert verdict.identity == {"type": "ClientNetworkAdapter", "uuid": _GONE}


@pytest.mark.parametrize("empty", ["204", "feed"])
def test_adapter_absence_accepts_supported_empty_responses(empty):
    hmc = _client()
    if empty == "204":
        hmc.adapter_request.side_effect = lambda *_a, **_k: httpx.Response(204)
    else:
        hmc.list_adapters.side_effect = lambda *_a: []
    assert _classify_adapter(hmc).status == "applied"


@pytest.mark.parametrize("fault", [*ADAPTER_FAULTS, *RESPONSE_FAULTS])
def test_adapter_absence_needs_a_complete_agreeing_inventory(fault):
    hmc = _client()
    edit_adapter_feed(hmc, fault)
    if fault in ("empty 200", "204 with body"):
        with pytest.raises(HMCError, match="Incomplete ClientNetworkAdapter"):
            _classify_adapter(hmc, _GONE)
        return
    verdict = _classify_adapter(hmc, _GONE)
    assert verdict.status == "needs_attention"
    assert "Incomplete ClientNetworkAdapter" in verdict.reason
    assert LPAR_UUID not in verdict.reason
    assert "sekret" not in verdict.reason


def test_unlisted_partition_leaves_the_adapter_open_without_naming_it():
    hmc = _client()
    hmc.list_logical_partitions.return_value = []
    verdict = _classify_adapter(hmc, _GONE)
    assert verdict.status == "needs_attention"
    assert verdict.reason == "the guarded partition could not be verified"


def test_unknown_partition_number_cannot_confirm_an_adapter_owner():
    hmc = _client()
    row: dict[str, Any] = _lpar()
    del row["Resource"]["PartitionID"]
    hmc.list_logical_partitions.return_value = [row]
    hmc.get_logical_partition.return_value = row
    edit_adapter_feed(hmc, agreeing_adapter_evidence)
    verdict = _classify_adapter(hmc, _GONE)
    assert verdict.status == "needs_attention"
    assert "partition ID" in verdict.reason


@pytest.mark.parametrize(
    "saved",
    [
        {"lpar": f"lpar:{VIOS_UUID}"},
        {"lpar": f"vios:{LPAR_UUID}"},
        {"adapter_type": "VirtualEthernetAdapter"},
        {"key": adapter_key(_GONE)},
        {"uuid": "not-a-uuid", "key": "adapter.not-a-uuid"},
        {"partition": None},
    ],
)
def test_adapter_replay_refuses_an_unguarded_target_before_reading(saved):
    hmc = _client()
    assert _classify_adapter(hmc, **saved).status == "needs_attention"
    hmc._request_with_uuid_path_arguments.assert_not_awaited()


def test_adapter_listed_under_another_kind_stays_open():
    verdict = _classify_adapter(_client(), adapter_type="VirtualNICDedicated")
    assert verdict.status == "needs_attention"


def test_adapter_journal_keeps_lowercase_text_and_the_observed_request(hmc):
    edit_adapter_feed(hmc, agreeing_adapter_evidence)
    record = _submit(hmc)
    assert record.outcome == "completed"
    effect = next(e for e in record.effects if e.key == adapter_key(_LISTED))
    assert effect.key == f"adapter.{_LISTED}"
    assert effect.target == f"lpar:{LPAR_UUID}/ClientNetworkAdapter:{_LISTED}"
    assert effect.identity == {"type": "ClientNetworkAdapter", "uuid": _LISTED}
    hmc.delete_adapter.assert_any_await(
        LPAR_UUID, "ClientNetworkAdapter", _LISTED.upper()
    )


@pytest.mark.parametrize("page", ["NEXT", "prev"])
def test_resume_never_settles_an_adapter_delete_from_a_partial_feed(hmc, page):
    hmc.delete_adapter.side_effect = HMCError("connection reset")
    assert _statuses(_submit(hmc))[ADAPTERS[0]] == "uncertain"
    hmc.list_adapters.side_effect = lambda *_a: []
    hmc.get_logical_partition.return_value = _lpar(state="not activated")
    edit_adapter_feed(hmc, page)
    paused = _submit(hmc, "resume")
    assert paused.outcome == "needs_attention"
    assert _statuses(paused)[ADAPTERS[0]] == "uncertain"
    assert "Incomplete ClientNetworkAdapter" in paused.warnings[0]
    hmc.delete_logical_partition.assert_not_awaited()


def test_delete_classifies_by_the_system_partition_list():
    hmc = _client()
    assert _classify(hmc, "delete_lpar", f"lpar:{LPAR_UUID}").status == "not_applied"
    hmc.list_logical_partitions.return_value = []
    assert _classify(hmc, "delete_lpar", f"lpar:{LPAR_UUID}").status == "applied"


# --- result rebuild ----------------------------------------------------------------


def _record(effects, *, state="paused", outcome="needs_attention", result=None):
    return OperationRecord(
        "0" * 32,
        "r",
        TOOL_NAME,
        "<default>",
        SYSTEM_UUID,
        LPAR_UUID,
        state,
        "tearing_down",
        outcome,
        tuple(effects),
        (),
        False,
        (),
        (),
        result,
        "t",
        "t",
    )


def test_a_running_record_rebuilds_a_valid_result_without_writes_in_flight():
    effects = [
        EffectRecord("power_off", "lpar.power_off", f"lpar:{LPAR_UUID}", "applied", {}),
        EffectRecord(UNMAP, "vios.storage_unmap", "vios:v", "intended", None),
    ]
    running = _record(effects, state="running", outcome=None)
    result = result_from_record(running)
    assert [(s.step, s.status) for s in result.steps] == [("power_off", "ok")]
    assert result.workflow_completed is False and result.resource_deleted is False
    paused = result_from_record(replace(running, state="paused"))
    assert [(s.step, s.status) for s in paused.steps] == [
        ("power_off", "ok"),
        ("detach_storage_mappings", "error"),
    ]


def test_a_record_paused_before_any_guard_rebuilds_an_empty_identity():
    record = replace(_record([]), system_uuid=None, partition_uuid=None)
    result = result_from_record(record)
    assert result.lpar_uuid == "" and result.steps == ()


# --- the MCP handler -------------------------------------------------------------


@pytest.fixture
def served(hmc, monkeypatch):
    @asynccontextmanager
    async def opened(_profile=None):
        yield hmc

    monkeypatch.setattr("hmcpctl._app.client_from_env", opened)
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.HMCClient", lambda _config: opened()
    )
    return hmc


def _recorded(request_id: str):
    return engine.recorded_arguments("hmcpctl", request_id, TOOL_NAME)


def test_the_tool_requires_request_id():
    with pytest.raises(TypeError, match="request_id"):
        hmc_decommission_lpar(system_name_or_uuid="s", lpar_name_or_uuid="l")  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="request_id"):
        hmc_decommission_lpar(request_id="", system_name_or_uuid="s")


def test_a_dry_run_records_nothing(served):
    result = hmc_decommission_lpar(
        request_id="d1",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        dry_run=True,
    )
    assert result.dry_run is True and result.operation is None
    assert _recorded("d1") is None
    served.submit_job.assert_not_awaited()


def test_a_dry_run_reads_no_operation_store(served, monkeypatch, tmp_path):
    # A store-id sentinel without its store is a lost store (ADR 0190 Decision 1).
    (tmp_path / "store-id").write_text("x")
    monkeypatch.setenv(store.STATE_DIR_ENV, str(tmp_path))
    result = hmc_decommission_lpar(
        request_id="d2",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        dry_run=True,
    )
    assert result.dry_run is True
    with pytest.raises(store.OperationRefused):
        hmc_decommission_lpar(
            request_id="d2", system_name_or_uuid="system-a", lpar_name_or_uuid="x"
        )


def test_a_refused_inventory_records_nothing(served):
    served.list_logical_partitions.return_value = []
    with pytest.raises(ValueError):
        hmc_decommission_lpar(
            request_id="n1", system_name_or_uuid="system-a", lpar_name_or_uuid="x"
        )
    assert _recorded("n1") is None


def test_a_new_request_needs_both_selectors(served):
    with pytest.raises(ValueError, match="lpar_name_or_uuid"):
        hmc_decommission_lpar(request_id="m1", system_name_or_uuid="system-a")


def test_a_continuation_without_a_record_is_not_found(served):
    with pytest.raises(store.OperationRefused, match="no operation"):
        hmc_decommission_lpar(request_id="none", continuation="resume")


def test_request_id_alone_continues_an_immediate_start(served):
    served.delete_storage_mapping.side_effect = HMCError("HTTP 500")
    first = hmc_decommission_lpar(
        request_id="i1",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        immediate=True,
        wait_seconds=30,
    )
    assert first.operation is not None and first.operation.outcome == "needs_attention"

    abandoned = hmc_decommission_lpar(request_id="i1", continuation="abandon")

    assert abandoned.operation is not None
    assert abandoned.operation.outcome == "abandoned"
    assert _recorded("i1")["immediate"] is True


def test_a_dry_run_cannot_continue(served):
    with pytest.raises(ValueError, match="dry_run"):
        hmc_decommission_lpar(request_id="c1", dry_run=True, continuation="resume")


OWNED = {**ARGUMENTS, "storage_cleanup": "delete_owned"}
VG_UUID = "66666666-6666-6666-6666-666666666666"


def _owned_disks(hmc: Any, *names: str) -> None:
    """Ledger the partition's disks, as provision does, and list them in their group."""

    async def seed(ctx):
        for index, name in enumerate(names):
            identity = {"vios_uuid": VIOS_UUID, "vg_uuid": VG_UUID, "disk_name": name}
            ctx.ledger_add(
                f"d{index}", "virtual_disk", SYSTEM_UUID, LPAR_UUID, identity
            )
        return BodyResult("completed")

    request = OperationRequest("seed", "hmcpctl", "<default>", "hmc.test", "seed", {})
    engine.submit(request, seed, wait_seconds=30)
    hmc.list_vios.return_value = [{"UUID": VIOS_UUID}]
    hmc.get_vios_storage_detail.return_value = _complete_storage_detail()
    hmc.get_volume_group.return_value = {
        "Resource": {"VirtualDisks": {"VirtualDisk": [{"DiskName": n} for n in names]}}
    }


def test_retain_reads_no_ledger_and_returns_no_storage(hmc):
    _owned_disks(hmc, "lpar-a-root")

    record = _submit(hmc)

    assert record.outcome == "completed"
    hmc.get_volume_group.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()
    assert result_from_record(record).storage is None
    assert deletes_owned({}) is False


def test_delete_owned_deletes_the_owned_disk_after_the_partition(hmc):
    _owned_disks(hmc, "lpar-a-root")

    record = _submit(hmc, arguments=OWNED)

    assert (record.state, record.outcome, record.phase) == (
        "terminal",
        "completed",
        "cleaning_storage",
    )
    keys = list(_statuses(record))
    assert keys.index("delete_lpar") < len(keys) - 1
    assert keys[-1].startswith("disk.")
    hmc.delete_virtual_disk.assert_awaited_once_with(
        VIOS_UUID, VG_UUID, "lpar-a-root", require_complete=True
    )
    result = result_from_record(record, delete_owned=True)
    assert [s.step for s in result.steps] == [
        "power_off",
        "detach_storage_mappings",
        "detach_adapters",
        "delete_lpar",
    ]
    assert result.storage == {
        "deleted": (
            {
                "kind": "virtual_disk",
                "vios_uuid": VIOS_UUID,
                "vg_uuid": VG_UUID,
                "disk_name": "lpar-a-root",
            },
        ),
        "retained": (),
        "pending": (),
    }


def test_delete_owned_reports_confirmed_deletion_after_a_lost_delete_reply(hmc):
    _owned_disks(hmc, "disk-a")
    detail = hmc.get_vios_storage_detail.return_value["Resource"]
    detail["VirtualFibreChannelMappings"]["VirtualFibreChannelMapping"] = [
        {"UUID": "unresolved"}
    ]
    hmc.delete_logical_partition.side_effect = HMCError("connection reset")

    paused = _submit(hmc, arguments=OWNED)
    earlier = result_from_record(paused, delete_owned=True)
    assert _statuses(paused)["delete_lpar"] == "uncertain"
    assert not earlier.resource_deleted and not earlier.workflow_completed
    assert earlier.steps[-1].status == "error"
    hmc.delete_virtual_disk.assert_not_awaited()

    hmc.list_logical_partitions.return_value = []
    resumed = _submit(hmc, "resume", arguments=OWNED)
    assert resumed.outcome == "completed"
    assert _statuses(resumed)["delete_lpar"] == "applied"
    hmc.delete_logical_partition.assert_awaited_once_with(LPAR_UUID)
    result = result_from_record(resumed, delete_owned=True)
    deletion = result.steps[-1]
    assert (result.resource_deleted, result.workflow_completed, deletion.status) == (
        True,
        True,
        "ok",
    )
    assert deletion.step == "delete_lpar"
    assert deletion.result == {"lpar_uuid": LPAR_UUID}
    assert result.steps[:-1] == earlier.steps[:-1]
    assert result.blast_radius == earlier.blast_radius
    assert result.warnings == tuple(paused.result["warnings"])
    assert result.warnings
    assert [item["disk_name"] for item in result.storage["deleted"]] == ["disk-a"]


def test_an_unreadable_group_pauses_and_resume_cleans_without_the_partition(hmc):
    _owned_disks(hmc, "lpar-a-root")
    group = hmc.get_volume_group.return_value
    hmc.get_volume_group.side_effect = chain([HMCError("HTTP 500")], repeat(group))

    paused = _submit(hmc, arguments=OWNED)

    assert (paused.state, paused.outcome) == ("paused", "needs_attention")
    assert _statuses(paused)["delete_lpar"] == "applied"
    incomplete = result_from_record(paused, delete_owned=True)
    assert incomplete.resource_deleted and not incomplete.workflow_completed
    retained = incomplete.storage["retained"]
    assert [item["reason"] for item in retained] == ["inventory_incomplete"]
    lookups = hmc.list_logical_partitions.await_count

    resumed = _submit(hmc, "resume", arguments=OWNED)

    assert (resumed.state, resumed.outcome) == ("terminal", "completed")
    assert hmc.list_logical_partitions.await_count == lookups
    hmc.delete_virtual_disk.assert_awaited_once()
    result = result_from_record(resumed, delete_owned=True)
    assert result.resource_deleted is True and result.workflow_completed is True
    assert len(result.storage["deleted"]) == 1


def test_deleted_spans_every_run_of_the_operation(hmc):
    _owned_disks(hmc, "disk-a", "disk-b")
    serve_deletes(hmc, None, HMCError("connection reset"))

    paused = _submit(hmc, arguments=OWNED)

    assert paused.outcome == "needs_attention"
    pending = result_from_record(paused, delete_owned=True).storage["pending"]
    assert len(pending) == 1
    hmc.get_volume_group.return_value = {"Resource": {"VirtualDisks": ""}}

    resumed = _submit(hmc, "resume", arguments=OWNED)

    assert resumed.outcome == "completed"
    storage = result_from_record(resumed, delete_owned=True).storage
    assert sorted(item["disk_name"] for item in storage["deleted"]) == [
        "disk-a",
        "disk-b",
    ]
    assert storage["pending"] == ()


def test_the_dry_run_plans_owned_storage(hmc):
    _owned_disks(hmc, "lpar-a-root")

    result = asyncio.run(preview(hmc, OWNED))

    assert result.dry_run is True
    assert result.storage["pending"] == (
        {
            "kind": "virtual_disk",
            "vios_uuid": VIOS_UUID,
            "vg_uuid": VG_UUID,
            "disk_name": "lpar-a-root",
        },
    )
    hmc.delete_virtual_disk.assert_not_awaited()


def _gated(permitted=lambda _name: True, denied: str | None = None):
    """The handler under gates that record each delegated check."""
    checks: list[tuple[str, dict[str, Any]]] = []

    def authorize(name, _security, arguments):
        checks.append((name, dict(arguments)))
        if name == denied:
            raise PermissionError(f"{name} denied")

    return decommission_handler(TOOL_SECURITY, permitted, authorize), checks


def _owned_call(handler, **extra):
    return handler(
        request_id="o1",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        storage_cleanup="delete_owned",
        poll_interval=1,
        wait_seconds=30,
        **extra,
    )


def test_delete_owned_without_the_window_is_refused_and_records_nothing(served):
    with pytest.raises(ValueError, match="exclusive_writer_window"):
        _owned_call(hmc_decommission_lpar)
    assert _recorded("o1") is None


def test_an_unpermitted_specialist_refuses_delete_owned(served):
    _owned_disks(served, "lpar-a-root")
    handler, _ = _gated(permitted=lambda name: name != "hmc_delete_virtual_disk")

    with pytest.raises(PermissionError, match="hmc_delete_virtual_disk"):
        _owned_call(handler, exclusive_writer_window=True)
    assert _recorded("o1") is None
    served.submit_job.assert_not_awaited()


def test_a_denied_vios_refuses_delete_owned(served):
    _owned_disks(served, "lpar-a-root")
    handler, _ = _gated(denied="hmc_detach_storage_mapping")

    with pytest.raises(PermissionError):
        _owned_call(handler, exclusive_writer_window=True)
    assert _recorded("o1") is None


def test_delete_owned_authorizes_each_specialist_on_the_owning_vios(served):
    _owned_disks(served, "lpar-a-root")
    handler, checks = _gated()

    result = _owned_call(handler, exclusive_writer_window=True)

    assert result.operation.outcome == "completed"
    delegated = [(name, args) for name, args in checks if name != TOOL_NAME]
    assert [name for name, _ in delegated] == [
        "hmc_detach_storage_mapping",
        "hmc_unmount_optical_media",
        "hmc_delete_optical_media",
        "hmc_delete_virtual_disk",
    ]
    assert {args["vios_name_or_uuid"] for _, args in delegated} == {VIOS_UUID}
    assert {args["system_name_or_uuid"] for _, args in delegated} == {"system-a"}
    assert len(result.storage["deleted"]) == 1


def test_a_bare_resume_of_delete_owned_needs_the_window(served):
    _owned_disks(served, "lpar-a-root")
    served.delete_storage_mapping.side_effect = HMCError("HTTP 500")
    paused = _owned_call(hmc_decommission_lpar, exclusive_writer_window=True)
    assert paused.operation.outcome == "needs_attention"

    with pytest.raises(ValueError, match="exclusive_writer_window"):
        hmc_decommission_lpar(request_id="o1", continuation="resume")


def test_a_resume_after_the_delete_authorizes_against_the_recorded_targets(served):
    _owned_disks(served, "lpar-a-root")
    group = served.get_volume_group.return_value
    # The first read is the new request's preview; the run's own read fails.
    served.get_volume_group.side_effect = chain(
        [group, HMCError("HTTP 500")], repeat(group)
    )
    paused = _owned_call(hmc_decommission_lpar, exclusive_writer_window=True)
    assert paused.resource_deleted is True
    assert paused.operation.outcome == "needs_attention"
    served.list_logical_partitions.return_value = []
    handler, checks = _gated()

    resumed = handler(
        request_id="o1",
        continuation="resume",
        exclusive_writer_window=True,
        wait_seconds=30,
    )

    assert resumed.operation.outcome == "completed"
    assert len(resumed.storage["deleted"]) == 1
    vioses = {
        args.get("vios_name_or_uuid") for name, args in checks if name != TOOL_NAME
    }
    assert vioses == {VIOS_UUID}


def test_a_legacy_record_without_storage_cleanup_resumes_as_retain(served):
    _owned_disks(served, "lpar-a-root")
    served.delete_storage_mapping.side_effect = [HMCError("HTTP 500"), None]
    hmc_decommission_lpar(
        request_id="L1",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        poll_interval=1,
        wait_seconds=30,
    )
    with store.session() as conn, store.write_transaction(conn):
        row = conn.execute(
            "SELECT request_json FROM operations WHERE request_id = 'L1'"
        ).fetchone()
        request = json.loads(row["request_json"])
        del request["arguments"]["storage_cleanup"]
        conn.execute(
            "UPDATE operations SET request_json = ? WHERE request_id = 'L1'",
            (json.dumps(request),),
        )

    resumed = hmc_decommission_lpar(
        request_id="L1", continuation="resume", wait_seconds=30
    )

    assert resumed.operation.outcome == "completed"
    assert resumed.storage is None
    served.delete_virtual_disk.assert_not_awaited()


def test_a_delete_owned_dry_run_warns_without_the_window(served):
    _owned_disks(served, "lpar-a-root")

    result = hmc_decommission_lpar(
        request_id="d1",
        system_name_or_uuid="system-a",
        lpar_name_or_uuid="aix-prod",
        storage_cleanup="delete_owned",
        dry_run=True,
    )

    assert result.operation is None
    assert len(result.storage["pending"]) == 1
    assert any("exclusive_writer_window" in w for w in result.warnings)
    assert _recorded("d1") is None


def test_a_failed_resume_reports_earlier_retentions_it_deleted_only_as_deleted(hmc):
    _owned_disks(hmc, "disk-a", "disk-b")
    group = hmc.get_volume_group.return_value
    hmc.get_volume_group.side_effect = chain([HMCError("HTTP 500")], repeat(group))
    paused = _submit(hmc, arguments=OWNED)
    retained = result_from_record(paused, delete_owned=True).storage["retained"]
    assert [item["reason"] for item in retained] == ["inventory_incomplete"] * 2
    serve_deletes(hmc, None, HMCError("changed", 412))

    failed = _submit(hmc, "resume", arguments=OWNED)

    assert (failed.state, failed.outcome) == ("terminal", "failed")
    storage = result_from_record(failed, delete_owned=True).storage
    assert [item["disk_name"] for item in storage["deleted"]] == ["disk-a"]
    assert storage["retained"] == (
        {
            "kind": "virtual_disk",
            "vios_uuid": VIOS_UUID,
            "vg_uuid": VG_UUID,
            "disk_name": "disk-b",
            "reason": "precondition_failed",
        },
    )


def test_a_failed_run_still_reports_its_other_retained_items(hmc):
    _owned_disks(hmc, "disk-a", "disk-b")
    hmc.get_volume_group.return_value = {
        "Resource": {"VirtualDisks": {"VirtualDisk": [{"DiskName": "disk-b"}]}}
    }
    serve_deletes(hmc, HMCError("changed", 412))

    failed = _submit(hmc, arguments=OWNED)

    assert (failed.state, failed.outcome) == ("terminal", "failed")
    result = result_from_record(failed, delete_owned=True)
    assert result.resource_deleted is True
    assert result.blast_radius["lpar_name"] == "aix-prod"
    reasons = {item["disk_name"]: item["reason"] for item in result.storage["retained"]}
    assert reasons == {"disk-a": "absent", "disk-b": "precondition_failed"}
    assert "disk-b" in failed.warnings[0]


def test_a_resume_after_the_delete_keeps_the_first_runs_inventory(hmc):
    _owned_disks(hmc, "lpar-a-root")
    group = hmc.get_volume_group.return_value
    hmc.get_volume_group.side_effect = chain([HMCError("HTTP 500")], repeat(group))
    _submit(hmc, arguments=OWNED)

    resumed = _submit(hmc, "resume", arguments=OWNED)

    result = result_from_record(resumed, delete_owned=True)
    assert resumed.outcome == "completed"
    assert result.blast_radius["lpar_name"] == "aix-prod"
    assert not any("inventory is unavailable" in w for w in result.warnings)
    assert len(result.storage["deleted"]) == 1


@pytest.mark.parametrize("failed", [False, True])
def test_terminal_reclamation_preserves_unreadable_and_readable_namesakes(hmc, failed):
    _owned_disks(hmc, "data", "fail" if failed else "extra")
    other_group = "77777777-7777-7777-7777-777777777777"
    malformed = [
        {"disk_name": "partial", "extra": [None, 7, {"flag": True}]},
        {"disk_name": "partial", "extra": {"second": False}},
    ]
    with store.session() as conn, store.write_transaction(conn):
        for index, identity in enumerate(
            [
                {"vios_uuid": VIOS_UUID, "vg_uuid": other_group, "disk_name": "data"},
                *malformed,
            ]
        ):
            store.add_ledger(
                conn,
                "expired",
                key=f"kept{index}",
                kind="virtual_disk",
                system_uuid=SYSTEM_UUID,
                partition_uuid=LPAR_UUID,
                identity=identity,
            )
        store.add_ledger(
            conn,
            "expired",
            key="partition",
            kind="partition",
            system_uuid=SYSTEM_UUID,
            partition_uuid=LPAR_UUID,
            identity={"lpar_uuid": LPAR_UUID},
        )
    original = hmc.get_volume_group.return_value
    hmc.get_volume_group.side_effect = lambda _vios, group: (
        {"Resource": {"VirtualDisks": ""}} if group == other_group else original
    )
    if failed:
        serve_deletes(hmc, None, HMCError("changed", 412))
    record = _submit(hmc, arguments=OWNED)
    assert record.outcome == ("failed" if failed else "completed")
    for observed in (record, _submit(hmc, arguments=OWNED)):
        retained = result_from_record(observed, delete_owned=True).storage["retained"]
        assert [
            r["ledger_identity"] for r in retained if r["reason"] == "unreadable_record"
        ] == malformed
        assert any(r.get("vg_uuid") == other_group for r in retained)
    with store.session() as conn:
        assert conn.execute("SELECT count(*) FROM ledger").fetchone()[0] == 0


@pytest.mark.parametrize("failed", [False, True])
def test_oversized_terminal_provenance_keeps_ledger(hmc, monkeypatch, failed):
    _owned_disks(hmc, "data")
    if failed:
        serve_deletes(hmc, HMCError("changed", 412))
    else:
        hmc.get_volume_group.return_value = {"Resource": {"VirtualDisks": ""}}
    monkeypatch.setattr(store, "MAX_RESULT_BYTES", 1)
    record = _submit(hmc, arguments=OWNED)
    assert (record.state, record.outcome) == (
        ("terminal", "failed") if failed else ("paused", "needs_attention")
    )
    assert record.result is None
    assert _statuses(record)["delete_lpar"] == "applied"
    with store.session() as conn:
        assert conn.execute("SELECT count(*) FROM ledger").fetchone()[0] == 1


@pytest.mark.parametrize("limit", [0, 1, 2, 2 + len(ADAPTERS)])
def test_full_effect_journal_fails_before_another_decommission_write(
    hmc, monkeypatch, limit
):
    monkeypatch.setattr(store, "MAX_EFFECTS", limit)
    record = _submit(hmc)
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert record.warnings == (
        f"OperationFailed: effect_limit: an operation records at most {limit} effects",
    )
    assert len(record.effects) == limit
    hmc.delete_logical_partition.assert_not_awaited()


def test_ownership_refusal_after_power_off_pauses_without_another_write(
    hmc, monkeypatch
):
    authorize = AsyncMock(side_effect=[None, None, PermissionError("private selector")])
    monkeypatch.setattr(
        ops, "authorize_decommission_lpar_ownership_snapshot", authorize
    )
    record = _submit(hmc)
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert record.warnings == ("HMCOperationError: HTTP status unavailable",)
    hmc.submit_job.assert_awaited_once()
    hmc.delete_storage_mapping.assert_not_awaited()


@pytest.mark.parametrize("key", ["power_off", "delete_lpar"])
@pytest.mark.parametrize(
    "target", [*INVALID_UUIDS, MIXED, f"{LPAR_UUID}/", f"vios:{LPAR_UUID}"]
)
def test_partition_replay_rejects_wrong_target(hmc, key, target):
    value = target if target.startswith("vios:") else f"lpar:{target}"
    assert _classify(hmc, key, value).status == "needs_attention"
    hmc.get_quick_property.assert_not_awaited()
    hmc.list_logical_partitions.assert_not_awaited()


@pytest.mark.parametrize("uuid", VALID_UUIDS)
def test_partition_replay_recognizes_listing_case(hmc, uuid):
    ctx = SimpleNamespace(
        host="hmc.test",
        connection="",
        partition=(SYSTEM_UUID, uuid.upper()),
        earlier_result={},
    )
    hmc.list_logical_partitions.return_value = [_lpar(uuid.lower())]
    checks = decommission_classifiers(_factory(hmc))
    for key, status in (("power_off", "applied"), ("delete_lpar", "not_applied")):
        effect = EffectRecord(key, EFFECT_KINDS[key], f"lpar:{uuid}", "uncertain", None)
        assert asyncio.run(checks[effect.kind](ctx, effect)).status == status
    hmc.get_quick_property.assert_awaited_once_with(
        "LogicalPartition", uuid, "PartitionState"
    )


@pytest.mark.parametrize("stored", [True, False])
def test_partition_replay_checks_applied_effects(hmc, stored):
    record = _submit(hmc)
    delete = record.effects[-1]
    record = replace(
        record,
        state="paused",
        outcome="needs_attention",
        result=record.result if stored else None,
        effects=(*record.effects[:-1], replace(delete, target=f"lpar:{MIXED}")),
    )
    with pytest.raises(ValueError):
        result_from_record(record)


@pytest.mark.parametrize("changed", [False, True])
def test_partition_replay_inline_power(hmc, changed):
    hmc.list_logical_partitions.return_value = [_lpar(MIXED)]
    hmc.get_logical_partition.return_value = _lpar(MIXED)
    hmc.delete_storage_mapping.side_effect = HMCError("stop")
    record = _submit(hmc)
    assert record.partition_uuid == MIXED.lower()
    power = record.effects[0]
    assert power.target == f"lpar:{MIXED.lower()}"
    hmc.submit_job.assert_awaited_once()
    assert f"/{MIXED}/" in hmc.submit_job.await_args.args[0]
    saved = replace(power, target=f"lpar:{LPAR_UUID if changed else MIXED.upper()}")
    with store.session() as conn:
        row = store.get_operation(conn, record.operation_id)
    ctx = engine.OperationContext(row, {power.key: saved}, "resume", {})
    ctx.inline = True
    inventory = SimpleNamespace(lpar_uuid=MIXED, state="not activated")
    replay = ops._power_step_with_errors(
        hmc, inventory, ctx, immediate=False, polling=ops.DEFAULT_POLLING
    )
    if changed:
        with pytest.raises((ValueError, engine.AwaitingEvidence)):
            asyncio.run(replay)
    else:
        assert asyncio.run(replay).status == "ok"


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "parent", "partial", "absent"]
)
def test_partition_replay_needs_scoped_evidence(hmc, fault):
    rows = hmc.list_logical_partitions.return_value = [_lpar(VIOS_UUID)]
    if fault == "partial":
        original = hmc._request_with_uuid_path_arguments.side_effect

        async def partial(*args, **kwargs):
            response = await original(*args, **kwargs)
            response.headers["Content-Range"] = "items 1-1/2"
            return response

        hmc._request_with_uuid_path_arguments.side_effect = partial
    elif fault == "duplicate":
        rows.append(rows[0])
    elif fault == "missing":
        del rows[0]["UUID"]
    elif fault == "parent":
        rows[0]["Resource"]["AssociatedManagedSystem"] = {
            "href": f"/rest/api/uom/ManagedSystem/{LPAR_UUID}",
            "rel": "related",
        }
    if fault == "absent":
        assert (
            _classify(hmc, "power_off", f"lpar:{LPAR_UUID}").status == "needs_attention"
        )
        assert _classify(hmc, "delete_lpar", f"lpar:{LPAR_UUID}").status == "applied"
    else:
        for key in ("power_off", "delete_lpar"):
            with pytest.raises(HMCError):
                _classify(hmc, key, f"lpar:{LPAR_UUID}")
    hmc.get_quick_property.assert_not_awaited()


@pytest.mark.parametrize(
    "fault", ["guard", "system", "kind", "key", "identity", "absent"]
)
def test_partition_replay_inline_delete(hmc, fault):
    target = MIXED.upper() if fault == "absent" else MIXED
    guard = (
        None
        if fault == "guard"
        else ("invalid" if fault == "system" else SYSTEM_UUID, MIXED)
    )
    ctx = SimpleNamespace(
        host="hmc.test", connection="", partition=guard, inline=True, earlier_result={}
    )
    key = "power_off" if fault == "key" else "delete_lpar"
    kind = EFFECT_KINDS["power_off" if fault == "kind" else "delete_lpar"]
    identity = {"lpar_uuid": LPAR_UUID} if fault == "identity" else None
    effect = EffectRecord(key, kind, f"lpar:{target}", "uncertain", identity)
    hmc.get_logical_partition.side_effect = HMCError("missing", status_code=404)
    check = decommission_classifiers(_factory(hmc))[EFFECT_KINDS["delete_lpar"]]
    result = asyncio.run(check(ctx, effect))
    if fault == "absent":
        assert result.status == "applied" and result.identity == {
            "lpar_uuid": MIXED.lower()
        }
        hmc.get_logical_partition.assert_awaited_once_with(target)
    else:
        assert result.status == "needs_attention"
        hmc.get_logical_partition.assert_not_awaited()


@pytest.mark.parametrize("fault", ["step", "result", "radius", "key", "partial"])
def test_partition_replay_rejects_disagreeing_earlier_result(hmc, fault):
    record = _submit(hmc)
    if fault == "step":
        record.result["steps"][-1]["result"]["lpar_uuid"] = MIXED
    elif fault == "result":
        record.result["lpar_uuid"] = MIXED
    elif fault in ("radius", "partial"):
        if fault == "partial":
            del record.result["lpar_uuid"]
        record.result["blast_radius"]["lpar_uuid"] = MIXED
    else:
        delete = replace(record.effects[-1], key="other")
        record = replace(record, effects=(*record.effects[:-1], delete))
    with pytest.raises(ValueError):
        result_from_record(record)


@pytest.mark.parametrize("fault", ["effect", "stored", "key", "partial"])
def test_partition_replay_body_checks_before_completion(hmc, fault):
    record = _submit(hmc)
    with store.session() as conn:
        row = store.get_operation(conn, record.operation_id)
    delete = record.effects[-1]
    if fault == "effect":
        delete = replace(delete, target=f"lpar:{MIXED}")
    elif fault == "key":
        delete = replace(delete, key="other")
    ctx = engine.OperationContext(row, {delete.key: delete}, "resume", {})
    if fault == "partial":
        del record.result["lpar_uuid"]
        record.result["blast_radius"]["lpar_uuid"] = MIXED
        ctx.earlier_result = record.result
    elif fault == "stored":
        ctx.earlier_result = {**ctx.earlier_result, "lpar_uuid": MIXED}
    hmc.reset_mock()
    with pytest.raises(engine.AwaitingEvidence):
        asyncio.run(decommission_body(ARGUMENTS, _factory(hmc))(ctx))
    assert not hmc.mock_calls


@pytest.mark.parametrize("fault", ["kind", "result"])
def test_partition_replay_reconcile(hmc, fault):
    hmc.delete_logical_partition.side_effect = HMCError("lost")
    record = _submit(hmc)
    with store.session() as conn:
        row = store.get_operation(conn, record.operation_id)
    delete = record.effects[-1]
    if fault == "kind":
        delete = replace(delete, kind=EFFECT_KINDS["adapter"])
    ctx = engine.OperationContext(
        row, {delete.key: delete}, "resume", decommission_classifiers(_factory(hmc))
    )
    if fault == "result":
        ctx.earlier_result = {**ctx.earlier_result, "lpar_uuid": MIXED}
    hmc.list_logical_partitions.return_value = []
    hmc.reset_mock()
    assert asyncio.run(ctx.reconcile())
    assert ctx.recorded(delete.key) == delete
    assert not hmc.mock_calls
