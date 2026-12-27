"""ST9's approved target (#2498): the setting, the check, and the arm that uses it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import live_fixture
from test_live_network_arm import (
    FOREIGN,
    LPAR,
    LPAR_ID,
    SYSTEM,
    SYSTEM_ID,
    VIOS,
    VIOS_ID,
    FakeHMC,
    _results,
    _state,
    network,
)

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
import live_test_preflight as preflight
from live_test import config as live_config
from live_test import network_rest, network_target, runner
from live_test.inventory import ReadOnlyClient
from live_test.recovery import network as recovery
from live_test.recovery.common import StateUnreadable

HMC_ID = "33333333-3333-4333-8333-333333333333"
OTHER_VIOS_ID = "44444444-4444-4444-8444-444444444444"
SWITCH_IDS = [f"5555555{n}-5555-4555-8555-555555555555" for n in range(3)]
APPROVED: dict[str, Any] = {
    "hmc_uuid": HMC_ID.upper(),
    "system_name": SYSTEM,
    "system_uuid": SYSTEM_ID,
    "partition_name": LPAR,
    "partition_uuid": LPAR_ID,
    # Neither the lowest trunked switch nor a VLAN of the configured range.
    "switch_id": 1,
    "vlan_id": 3500,
}
FRAME = f"https://hmc.test:443/rest/api/uom/ManagedSystem/{SYSTEM_ID}"


def _linked(switch: int) -> dict[str, str]:
    href = f"{FRAME}/VirtualSwitch/{SWITCH_IDS[switch]}"
    return {"href": href, "rel": "related"}


def _trunk(slot: int, switch: int) -> dict[str, Any]:
    """A trunk adapter with the fields of the captured VIOS responses."""
    return {
        "LocalPartitionID": "1",
        "VirtualSlotNumber": str(slot),
        "PortVLANID": "1",
        "AssociatedVirtualSwitch": {"link": _linked(switch)},
        "VirtualSwitchID": str(switch),
    }


def _vios(identity: str, name: str, number: int, trunks: object) -> dict[str, Any]:
    group: dict[str, Any] = {"@attrs": {"group": "ViosNetwork"}, "Metadata": {}}
    if trunks:
        group["TrunkAdapter"] = trunks
    return {
        "UUID": identity,
        "Resource": {
            "PartitionName": name,
            "PartitionID": str(number),
            "TrunkAdapters": group,
        },
    }


def _switch(number: int) -> dict[str, Any]:
    return {
        "UUID": SWITCH_IDS[number],
        "link": f"{FRAME}/VirtualSwitch/{SWITCH_IDS[number]}",
        "Resource": {"SwitchID": str(number)},
    }


def _network(identity: str, vlan: object) -> dict[str, Any]:
    return {"UUID": identity, "Resource": {"NetworkVLANID": vlan, "NetworkName": "n"}}


def _lpar(identity: str, name: str, number: int) -> dict[str, Any]:
    fields = {"PartitionName": name, "PartitionID": str(number)}
    return {"UUID": identity, "Resource": fields}


def _valid() -> dict[str, Any]:
    """Readings that show the approved target, as the tools return them."""
    return {
        "console": {"UUID": HMC_ID, "Resource": {"ManagementConsoleName": "hmc"}},
        "system": {"UUID": SYSTEM_ID, "Resource": {"SystemName": SYSTEM}},
        "rows": [
            {
                "name": LPAR,
                "lpar_id": "3",
                "state": "Not Activated",
                "resource_config": "1",
            }
        ],
        "client": {"UUID": LPAR_ID, "Resource": {}},
        "lpars": {
            "entries": [_lpar(LPAR_ID, LPAR, 3), _lpar(FOREIGN, "other", 4)],
            "unreadable_systems": [],
        },
        "vioses": {
            "entries": [
                _vios(VIOS_ID, VIOS, 1, [_trunk(2, 0), _trunk(4, 1)]),
                _vios(OTHER_VIOS_ID, "vios-B", 2, []),
            ],
            "unreadable_systems": [],
        },
        "switches": [_switch(0), _switch(1), _switch(2)],
        "networks": [
            _network("0000000e-0000-4000-8000-00000000000e", "3100"),
            _network("0000000f-0000-4000-8000-00000000000f", "1"),
        ],
    }


def _check(seen: dict[str, Any], **approved: Any) -> str:
    target = network_target.Target(**{**APPROVED, **approved})
    return network_target.check(target, network_target.Readings(**seen))


def _reversed(value: Any) -> Any:
    """The same readings with every list in the opposite order."""
    if isinstance(value, list):
        return [_reversed(item) for item in reversed(value)]
    if isinstance(value, dict):
        return {key: _reversed(item) for key, item in value.items()}
    return value


def _at(seen: Any, path: tuple) -> Any:
    for step in path:
        seen = seen[step]
    return seen


def _put(*path: Any, value: Any) -> Callable[[dict], None]:
    return lambda seen: _at(seen, path[:-1]).__setitem__(path[-1], value)


def _add(*path: Any, value: Any) -> Callable[[dict], None]:
    return lambda seen: _at(seen, path).append(value)


def _drop(*path: Any) -> Callable[[dict], None]:
    return lambda seen: _at(seen, path[:-1]).__delitem__(path[-1])


_RESOURCE = ("vioses", "entries", 0, "Resource")
_GROUP = (*_RESOURCE, "TrunkAdapters")
_TRUNKS = (*_GROUP, "TrunkAdapter")
_ON_VIOS = f"trunk adapters of VIOS {VIOS}: "

#: One change to valid readings, and the reading and difference the refusal names.
FAULTS: list[tuple[Callable[[dict], None], str]] = [
    (_put("console", value=None), "HMC console: "),
    (_put("console", "UUID", value=FOREIGN), f"HMC console: UUID is '{FOREIGN}'"),
    (_put("system", value=None), "system: "),
    (_put("system", "UUID", value=FOREIGN), "system: UUID is"),
    (
        _put("system", "Resource", "SystemName", value=SYSTEM.upper()),
        f"system: name is '{SYSTEM.upper()}', approved '{SYSTEM}'",
    ),
    (_drop("system", "Resource", "SystemName"), "system: "),
    (_put("rows", value=None), "partition state: not exactly one row"),
    (_add("rows", value={"name": LPAR}), "partition state: not exactly one row"),
    (_put("rows", 0, "name", value="other"), "partition state: name is 'other'"),
    (_put("rows", 0, "state", value="Running"), "partition state: state is 'Running'"),
    (
        _put("rows", 0, "resource_config", value="0"),
        "partition state: resource_config is '0', approved '1'",
    ),
    (_put("rows", 0, "lpar_id", value="4"), "partition listing: partition ID is '3'"),
    (_put("lpars", value=None), "partition listing: "),
    (_put("lpars", "unreadable_systems", value=["x"]), "partition listing: Incomplete"),
    (
        _put("lpars", "entries", 0, "UUID", value=OTHER_VIOS_ID),
        f"partition listing: UUID is '{OTHER_VIOS_ID}'",
    ),
    (_drop("lpars", "entries", 0), "partition listing: "),
    (
        _add("lpars", "entries", value=_lpar(LPAR_ID, LPAR, 3)),
        "partition listing: Duplicate",
    ),
    (
        _add("lpars", "entries", value=_lpar(OTHER_VIOS_ID, LPAR, 5)),
        "partition listing: Duplicate",
    ),
    (_put("client", value=None), "partition: "),
    (_put("client", "UUID", value=FOREIGN), "partition: UUID is"),
    (_put("client", "Resource", value={"PartitionState": "running"}), "partition: "),
    (_put("vioses", value=None), "VIOS listing: "),
    (_put("vioses", "unreadable_systems", value=["x"]), "VIOS listing: Incomplete"),
    (
        _add("vioses", "entries", value=_vios(VIOS_ID, VIOS, 1, [_trunk(4, 1)])),
        "VIOS listing: Duplicate",
    ),
    (
        _add("vioses", "entries", value=_vios(FOREIGN, "vios-C", 6, [])),
        "VIOS listing: Duplicate",
    ),
    (_put("switches", value=None), "switch listing: not a complete listing"),
    (_drop("switches", 1), "switch listing: approved switch 1 is not listed"),
    (_add("switches", value=_switch(1)), "switch listing: UUID"),
    (
        _add("switches", value={"UUID": FOREIGN, "Resource": {"SwitchID": "1"}}),
        "switch listing: switch 1 is listed twice",
    ),
    (_put("switches", 2, "Resource", "SwitchID", value="x"), "switch listing: "),
    (_put("switches", 2, "UUID", value="sw-2"), "switch listing: "),
    (
        _put("switches", 2, "link", value=f"{FRAME}/VirtualSwitch/{FOREIGN}"),
        "switch listing: UUID is",
    ),
    (_drop(*_GROUP), _ON_VIOS),
    (_put(*_TRUNKS, value="x"), _ON_VIOS),
    (
        _put(*_TRUNKS, 0, "LocalPartitionID", value="2"),
        _ON_VIOS + "slot 2 owner is 2, approved 1",
    ),
    (_drop(*_TRUNKS, 0, "LocalPartitionID"), _ON_VIOS),
    (_drop(*_TRUNKS, 0, "VirtualSwitchID"), _ON_VIOS),
    (_drop(*_TRUNKS, 0, "AssociatedVirtualSwitch"), _ON_VIOS),
    (_add(*_TRUNKS, value=_trunk(4, 1)), _ON_VIOS + "slot 4 is listed twice"),
    (
        _put(*_TRUNKS, 0, "VirtualSwitchID", value="1"),
        _ON_VIOS + "slot 2 names switch 1 but links another",
    ),
    (_put(*_TRUNKS, value=_trunk(2, 0)), "trunk adapters: none is on approved"),
    (_put("networks", value=None), "network listing: not a complete listing"),
    (
        _put("networks", 1, "Resource", "NetworkVLANID", value="3500"),
        "network listing: network 0000000f-0000-4000-8000-00000000000f uses approved",
    ),
    (_put("networks", 1, "Resource", "NetworkVLANID", value="x"), "network listing: "),
    (
        _add("networks", value=_network("0000000E-0000-4000-8000-00000000000E", "7")),
        "network listing: UUID",
    ),
]


@pytest.mark.parametrize("order", [deepcopy, _reversed])
def test_check_accepts_the_approved_target(order):
    _check(order(_valid()))
    # A lone trunk adapter parses as a mapping, and some leaves carry attributes.
    seen = _valid()
    wrapped = {"@attrs": {"ksv": "V1_2_0"}, "text": "1"}
    _put(*_TRUNKS, value={**_trunk(4, 1), "VirtualSwitchID": wrapped})(seen)
    _check(order(seen))


@pytest.mark.parametrize("order", [deepcopy, _reversed])
@pytest.mark.parametrize(("change", "words"), FAULTS)
def test_check_names_the_reading_that_differs(change, words, order):
    seen = _valid()
    change(seen)
    with pytest.raises(network_target.Refused) as refusal:
        _check(order(seen))
    assert str(refusal.value).startswith(words)


def test_check_reads_captured_trunk_adapters():
    from defusedxml.ElementTree import fromstring

    from hmcpctl.xmlutil import parse_atom_entry

    captured = parse_atom_entry(fromstring(live_fixture("rest-vios-entry")["body"]))
    created = parse_atom_entry(fromstring(live_fixture("rest-vios-create")["body"]))
    system = "00000003-abcd-4ef0-8abc-000000000003"
    switches = {0: "0000000a-abcd-4ef0-8abc-00000000000a"}
    assert network_target._trunked(captured["Resource"], switches, system) == {0}
    assert network_target._trunked(created["Resource"], switches, system) == set()


def test_switch_of_reads_captured_networks():
    from hmcpctl.xmlutil import parse_complete_feed

    body = live_fixture("rest-virtual-network-feed")["body"]
    system = "00000003-abcd-4ef0-8abc-000000000003"
    assert [
        network_rest.switch_of(row["Resource"], network_rest.NETWORK, system)
        for row in parse_complete_feed(body, network_rest.NETWORK)
    ] == [(0, "0000000a-abcd-4ef0-8abc-00000000000a")] * 2


@pytest.mark.parametrize("kind", [network_rest.NETWORK, "ClientNetworkAdapter"])
def test_switch_of_refuses_incomplete_evidence(kind):
    link = {"href": f"{FRAME}/VirtualSwitch/{SWITCH_IDS[1].upper()}", "rel": "related"}
    number, field, wrap = (
        ("VswitchID", "AssociatedSwitch", lambda value: value)
        if kind == network_rest.NETWORK
        else ("VirtualSwitchID", "AssociatedVirtualSwitch", lambda v: {"link": v})
    )
    fields = {number: "1", field: wrap(link)}
    assert network_rest.switch_of(fields, kind, SYSTEM_ID) == (1, SWITCH_IDS[1])
    elsewhere = link["href"].replace(SYSTEM_ID, FOREIGN)
    network_path = link["href"].replace("VirtualSwitch", "VirtualNetwork")
    for fault in (
        {number: None},
        {number: "x"},
        {number: "-1"},
        {field: None},
        {field: ""},
        {field: wrap(None)},
        {field: wrap({"rel": "related"})},
        {field: wrap({"href": elsewhere})},
        {field: wrap({"href": network_path})},
    ):
        with pytest.raises(ValueError, match="REST|exact"):
            network_rest.switch_of({**fields, **fault}, kind, SYSTEM_ID)


def test_check_switch_requires_the_verified_switch():
    target = network_target.Target(**APPROVED)
    verified = _check(_valid())
    assert verified == SWITCH_IDS[1]
    listing = _valid()["switches"]
    network_target.check_switch(target, _reversed(listing), verified)
    moved = [_switch(0), {**_switch(2), "Resource": {"SwitchID": "1"}}]
    for seen, words in (
        (None, "not a complete listing"),
        ([_switch(0)], "approved switch 1 is not listed"),
        (moved, f"switch 1 UUID is '{SWITCH_IDS[2]}', approved '{SWITCH_IDS[1]}'"),
    ):
        with pytest.raises(network_target.Refused) as refusal:
            network_target.check_switch(target, seen, verified)
        assert str(refusal.value) == f"switch listing: {words}"


def _load(tmp_path: Path, text: str) -> live_config.LiveTestConfig:
    path = tmp_path / ".env"
    example = Path(__file__).parents[1] / ".env.example"
    path.write_text(f"{example.read_text()}\n{network_target.SETTING}='{text}'\n")
    return live_config.LiveTestConfig.from_env_file(path)


def test_setting_loads_and_older_results_decode(tmp_path):
    text = json.dumps(APPROVED)
    config = _load(tmp_path, text)
    target = network_target.configured(config.network_target_json)
    assert target is not None and target.model_dump() == APPROVED
    assert _load(tmp_path, "").network_target_json == ""
    assert network_target.configured("") is None
    saved = json.loads(json.dumps(asdict(config)))
    assert live_config.decode_saved_config(saved) == config
    del saved["network_target_json"]
    assert live_config.decode_saved_config(saved).network_target_json == ""


@pytest.mark.parametrize(
    "text",
    [
        "private-value",
        "[]",
        json.dumps({k: v for k, v in APPROVED.items() if k != "vlan_id"}),
        json.dumps({**APPROVED, "private-value": 1}),
        json.dumps(APPROVED)[:-1] + ', "vlan_id": 3501}',
        *(
            json.dumps({**APPROVED, key: value})
            for key, value in (
                ("hmc_uuid", "private-value"),
                ("system_name", ""),
                ("switch_id", True),
                ("switch_id", "1"),
                ("switch_id", -1),
                ("vlan_id", 0),
                ("vlan_id", 4095),
            )
        ),
    ],
)
def test_setting_refuses_a_malformed_target_without_its_value(tmp_path, text):
    with pytest.raises(live_config.LiveInputError) as error:
        _load(tmp_path, text)
    assert network_target.SETTING in str(error.value)
    assert "private-value" not in str(error.value) and SYSTEM not in str(error.value)


class ApprovedHMC(FakeHMC):
    """A fake HMC whose reads are the valid readings after one change."""

    def __init__(self, change: Callable[[dict], None] = lambda seen: None, **knobs):
        super().__init__(**knobs)
        self.read = _valid()
        change(self.read)
        listed = self.read["networks"] or []
        self.fixed_networks = [
            entry for entry in listed if entry["Resource"]["NetworkVLANID"] != "3100"
        ]

    def _served(self, name: str) -> tuple[str, Any]:
        data = self.read[name]
        return ("FAIL", "HTTP 500") if data is None else ("PASS", deepcopy(data))

    def _hmc_get_console_info(self, kwargs):
        return self._served("console")

    def _hmc_get_system(self, kwargs):
        return self._served("system")

    def _hmc_run_command(self, kwargs):
        if not kwargs["cmd"].startswith("lssyscfg"):
            return super()._hmc_run_command(kwargs)
        status, rows = self._served("rows")
        if status != "PASS":
            return status, rows
        columns = ("name", "lpar_id", "state", "resource_config")
        return "PASS", "".join(
            ",".join(row.get(column, "") for column in columns) + "\n" for row in rows
        )

    def _hmc_get_lpar(self, kwargs):
        return self._served("client")

    def _hmc_list_lpars(self, kwargs):
        return self._served("lpars")

    def _hmc_list_vios(self, kwargs):
        return self._served("vioses")

    def _hmc_list_virtual_switches(self, kwargs):
        return self._served("switches")

    def _hmc_list_virtual_networks(self, kwargs):
        if self.read["networks"] is None:
            return "FAIL", "HTTP 500"
        status, data = super()._hmc_list_virtual_networks(kwargs)
        for row in data:
            row["Resource"] |= {"VswitchID": "1", "AssociatedSwitch": _linked(1)}
        return status, data + deepcopy(self.fixed_networks)

    def _hmc_list_adapters(self, kwargs):
        status, data = super()._hmc_list_adapters(kwargs)
        for fields in (row["Resource"] for row in data):
            if "VirtualSwitchID" in fields:
                link = _linked(int(fields["VirtualSwitchID"]))
                fields["AssociatedVirtualSwitch"] = {"link": link}
        return status, data


def _approved_state(monkeypatch, hmc: FakeHMC, **approved: Any):
    state = _state(monkeypatch, hmc)
    text = json.dumps({**APPROVED, **approved})
    state.config = replace(state.config, network_target_json=text)
    return state


async def _st9(monkeypatch, hmc: FakeHMC, **approved: Any):
    state = _approved_state(monkeypatch, hmc, **approved)
    await network.mutate_virtual_networking(object(), state)
    return state


async def _recovery_reads_clean(hmc: FakeHMC, state) -> bool:
    """Run the unchanged recovery check against an HMC that is sound again."""
    document = {
        "config": asdict(state.config),
        "artifacts": asdict(state.artifacts),
        "results": json.loads(json.dumps(state.results, default=str)),
    }
    inputs = recovery.network_inputs_from_document(document, [9])
    assert inputs is not None
    sound = ApprovedHMC()

    async def call(tool, **kwargs):
        return sound.answer(tool, kwargs)

    try:
        findings = await recovery.check_network(call, inputs)
    except StateUnreadable:
        return False
    assert findings == []
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "approved", "words", "clean"),
    [
        (_put("console", value=None), {}, "HMC console: ", True),
        (_put("console", "UUID", value=FOREIGN), {}, "HMC console: UUID", True),
        # Recovery reads only the approved system, which is not the run's here.
        (lambda seen: None, {"system_uuid": FOREIGN}, "system: UUID", False),
        (lambda seen: None, {"system_name": "other"}, "system: name", False),
        (lambda seen: None, {"partition_name": "other"}, "partition state: ", True),
        (lambda seen: None, {"partition_uuid": FOREIGN}, "partition listing: ", True),
        (_put("lpars", value=None), {}, "partition listing: ", True),
        (_put("client", "UUID", value=FOREIGN), {}, "partition: UUID", False),
        (_put("vioses", value=None), {}, "VIOS listing: ", False),
        (_put("vioses", "unreadable_systems", value=["x"]), {}, "VIOS listing", False),
        (_put("switches", value=None), {}, "switch listing: ", True),
        (lambda seen: None, {"switch_id": 7}, "switch listing: approved", True),
        (_put(*_TRUNKS, 1, "LocalPartitionID", value="2"), {}, "trunk adapters", True),
        (lambda seen: None, {"switch_id": 2}, "trunk adapters: none is on", True),
        (_put("networks", value=None), {}, "network listing: ", True),
        (lambda seen: None, {"vlan_id": 3100}, "network listing: network", True),
    ],
)
async def test_st9_refuses_before_any_write(
    monkeypatch, change, approved, words, clean
):
    hmc = ApprovedHMC(change)

    state = await _st9(monkeypatch, hmc, **approved)

    assert hmc.mutations() == []
    last = state.results[-1]
    assert (last["tool"], last["status"]) == ("network target", "FAIL")
    assert last["data"].startswith(f"not the approved target: {words}")
    assert not state.observations
    assert await _recovery_reads_clean(hmc, state) is clean


@pytest.mark.asyncio
async def test_st9_writes_only_to_the_approved_pair(monkeypatch):
    hmc = ApprovedHMC()

    state = await _st9(monkeypatch, hmc)

    writes = {
        (kwargs.get("vlan_id", kwargs.get("port_vlan_id")), kwargs["virtual_switch_id"])
        for tool, kwargs in hmc.calls
        if tool in ("hmc_create_virtual_network", "hmc_add_network_adapter")
    }
    assert writes == {(3500, 1)}
    assert set(_results(state).values()) == {"passed"}
    assert _results(state)["adapter.add_vscsi"] == "passed"


@pytest.mark.asyncio
async def test_st9_checks_the_target_before_the_storage_exercises(monkeypatch):
    """An unreadable client-adapter listing skips the VLAN round trip only."""

    def unreadable(hmc):
        listed = hmc._hmc_list_adapters
        hmc._hmc_list_adapters = lambda kwargs: (
            ("FAIL", "HTTP 500")
            if kwargs["adapter_type"] == "ClientNetworkAdapter"
            else listed(kwargs)
        )
        return hmc

    approved = unreadable(ApprovedHMC())
    await _st9(monkeypatch, approved)
    assert "hmc_create_virtual_network" not in approved.mutations()
    assert "hmc_add_vscsi_adapter" in approved.mutations()

    refused = unreadable(ApprovedHMC(_put("console", "UUID", value=FOREIGN)))
    await _st9(monkeypatch, refused)
    assert refused.mutations() == []


@pytest.mark.asyncio
async def test_st9_without_the_setting_makes_no_new_read(monkeypatch):
    hmc = FakeHMC()
    state = _state(monkeypatch, hmc)
    await network.mutate_virtual_networking(object(), state)
    assert "hmc_get_console_info" not in [tool for tool, _ in hmc.calls]
    assert not [row for row in state.results if "approved target" in row["tool"]]


#: The reads the check needs: each tool, and the reading it gives.
READS = {
    "hmc_get_console_info": "console",
    "hmc_get_system": "system",
    "hmc_run_command": "rows",
    "hmc_get_lpar": "client",
    "hmc_list_lpars": "lpars",
    "hmc_list_vios": "vioses",
    "hmc_list_virtual_switches": "switches",
    "hmc_list_virtual_networks": "networks",
}


def _verdicts(state, subtask: int) -> list[tuple[str, Any]]:
    return [
        (row["status"], row["data"])
        for row in state.results
        if (row["subtask"], row["tool"]) == (subtask, "network target")
    ]


def _preflight(monkeypatch, capsys, hmc: FakeHMC, config) -> tuple[int, str]:
    """Run `--group network` with *hmc* behind the served client."""

    class Served:
        async def call_tool(self, tool, arguments):
            status, data = hmc.answer(tool, arguments)
            if status != "PASS":
                raise RuntimeError(data)
            return SimpleNamespace(data=data)

    @asynccontextmanager
    async def served_client():
        yield Served()

    async def admitted(_system):
        return "admitted"

    monkeypatch.setattr(runner, "served_client", served_client)
    monkeypatch.setattr(preflight, "_probe_environment", admitted)
    monkeypatch.setattr(preflight, "_check_configuration", lambda _group: (config, ""))
    monkeypatch.setattr(preflight, "_check_credentials", lambda: (True, {}))
    capsys.readouterr()
    code = preflight.main(["--group", "network"])
    return code, capsys.readouterr().out


@pytest.mark.parametrize(("change", "words"), [(lambda seen: None, ""), *FAULTS])
def test_preflight_st2_and_st9_agree_on_the_same_readings(
    monkeypatch, capsys, change, words
):
    hmc = ApprovedHMC(change)
    with monkeypatch.context() as patched:
        config = _approved_state(patched, hmc).config
        code, output = _preflight(patched, capsys, hmc, config)
    called = [tool for tool, _ in hmc.calls]
    assert called == list(READS)[: len(called)]

    hmc = ApprovedHMC(change)
    state = _approved_state(monkeypatch, hmc)
    asyncio.run(network.inventory_network(object(), state))
    assert hmc.mutations() == []
    ((status, verdict),) = _verdicts(state, 2)
    asyncio.run(network.mutate_virtual_networking(object(), state))

    if not words:
        assert (code, status) == (0, "PASS") and called == list(READS)
        assert "network target OK" in output and "the runner would start" in output
        assert _verdicts(state, 9) == [] and hmc.mutations()
        return
    assert status == "FAIL" and verdict.startswith(f"not the approved target: {words}")
    # ST9 may stop on its own earlier precondition, and then records no verdict.
    assert _verdicts(state, 9) in ([], [("FAIL", verdict)]) and hmc.mutations() == []
    assert code == 2 and "the runner would start" not in output
    unread = [tool for tool, name in READS.items() if hmc.read[name] is None]
    reason = f"{unread[0]} could not be read" if unread else verdict.split(": ", 1)[1]
    assert f"not the approved network target: {reason}\n" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [lambda seen: None, _drop("switches", 1)])
async def test_recovery_reads_a_file_with_st2_target_rows(monkeypatch, change):
    hmc = ApprovedHMC(change)
    state = _approved_state(monkeypatch, hmc)
    await network.inventory_network(object(), state)
    await network.mutate_virtual_networking(object(), state)
    rows = [row["tool"] for row in state.results if row["subtask"] == 2]
    assert rows[-9:] == [*(f"{tool} (approved target)" for tool in READS), rows[-1]]
    assert await _recovery_reads_clean(hmc, state)


@pytest.mark.asyncio
async def test_st2_without_the_setting_makes_no_new_read(monkeypatch):
    hmc = FakeHMC()
    state = _state(monkeypatch, hmc)
    await network.inventory_network(object(), state)
    assert [tool for tool, _ in hmc.calls] == [
        "hmc_list_virtual_switches",
        "hmc_list_virtual_networks",
        "hmc_list_network_bridges",
        "hmc_list_sea_adapters",
        "hmc_list_fc_ports",
        "hmc_list_vios_fc_port_labels",
        "hmc_list_vios_vfc_group_labels",
        *["hmc_list_adapters"] * 4,
    ]
    assert not [row for row in state.results if "target" in row["tool"]]


@pytest.mark.asyncio
async def test_a_read_only_client_refuses_writes_and_other_commands():
    class Unreachable:
        async def call_tool(self, tool, arguments):
            pytest.fail(f"called {tool}")

    reads = ReadOnlyClient(Unreachable(), "lssyscfg -r lpar")  # type: ignore[arg-type]
    for tool, arguments in (
        ("hmc_create_virtual_network", {}),
        ("hmc_run_command", {"cmd": "chsyscfg -r lpar"}),
    ):
        with pytest.raises(PermissionError, match=tool):
            await reads.call_tool(tool, arguments)


def test_a_refusal_hides_a_host_name_in_an_hmc_reply(monkeypatch, capsys):
    name = "sys-r1.lab.example.test"
    hmc = ApprovedHMC(_put("system", "Resource", "SystemName", value=name))
    config = _approved_state(monkeypatch, hmc).config
    code, output = _preflight(monkeypatch, capsys, hmc, config)
    assert code == 2 and "<REDACTED-HOST>" in output
    assert name not in output


def test_a_partition_name_no_command_can_carry_is_refused(monkeypatch, capsys):
    hmc = ApprovedHMC(lambda seen: None)
    state = _approved_state(monkeypatch, hmc)
    state.config = replace(state.config, lp3_name="guest,R1")
    code, output = _preflight(monkeypatch, capsys, hmc, state.config)
    assert code == 2 and hmc.calls == []
    assert "preflight refused: not the approved network target: " in output
    asyncio.run(network._inventory_target(object(), state))
    ((status, verdict),) = _verdicts(state, 2)
    assert status == "FAIL" and verdict.startswith("not the approved target: ")
    assert hmc.mutations() == []


@pytest.mark.usefixtures("isolated_live_profile_dir")
def test_a_failed_target_read_never_prints_the_hmc_address(monkeypatch, capfd):
    """The real in-process server logs a failed tool with its traceback."""
    for key, value in {
        "HMC_HOST": "127.0.0.1",
        "HMC_PORT": "1",
        "HMC_USER": "operator",
        "HMC_PASSWORD": "unused",  # pragma: allowlist secret — synthetic test credential
        "HMC_VERIFY_SSL": "true",
    }.items():
        monkeypatch.setenv(key, value)
    config = live_config.LiveTestConfig(system_name=SYSTEM, lp3_name=LPAR)
    target = network_target.Target(**APPROVED)

    refusal = asyncio.run(preflight._target_refusal(config, target))

    assert refusal == "hmc_get_console_info could not be read"
    assert capfd.readouterr() == ("", "")
