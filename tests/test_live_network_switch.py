"""ST9 on an approved target (#2505): its requests and readings over mocked HTTP."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from defusedxml.ElementTree import fromstring
from live_connection import offline_hmc_config
from resource_uuid_cases import MIXED
from storage.volume_group_fixtures import feed
from test_live_network_arm import (
    FOREIGN,
    LPAR,
    LPAR_ID,
    SYSTEM,
    SYSTEM_ID,
    VIOS,
    VIOS_ID,
    _manual,
    _results,
    network,
    runner,
)
from test_live_network_rest import FRAME, OWNER, UOM, _entry, _partition
from test_live_network_target import APPROVED, HMC_ID, SWITCH_IDS

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
from live_test import config as live_config
from live_test.recovery import network as recovery

pytestmark = pytest.mark.asyncio
VLAN = APPROVED["vlan_id"]
SWITCH = APPROVED["switch_id"]
NETWORKS = f"{FRAME}/VirtualNetwork"
ADAPTERS = f"{OWNER}/ClientNetworkAdapter"
#: The UUIDs the HMC gives the run's objects. The mixed case must reach each DELETE.
RUN_NETWORK = MIXED
RUN_ADAPTER = MIXED.replace("aBCd", "bBCd")
SECOND = MIXED.replace("aBCd", "cBCd")


@dataclass
class Row:
    """A network or client adapter; `link` is the UUID its switch link names."""

    vlan: int
    switch: int | None = SWITCH
    link: str | None = SWITCH_IDS[SWITCH]
    name: str = ""
    system: str = SYSTEM_ID

    def xml(self, kind: str, identity: str) -> str:
        href = f"{UOM}/ManagedSystem/{self.system}/VirtualSwitch/{self.link}"
        link = f'href="{href}" rel="related"'
        if kind == "VirtualNetwork":
            fields = f"<NetworkName>{self.name}</NetworkName>"
            fields += f"<NetworkVLANID>{self.vlan}</NetworkVLANID>"
            number, link = "VswitchID", f"<AssociatedSwitch {link}/>"
        else:
            fields = f"<PortVLANID>{self.vlan}</PortVLANID>"
            number, link = (
                "VirtualSwitchID",
                f"<AssociatedVirtualSwitch><link {link}/></AssociatedVirtualSwitch>",
            )
        if self.switch is not None:
            fields += f"<{number}>{self.switch}</{number}>"
        parent = FRAME if kind == "VirtualNetwork" else OWNER
        return _entry(kind, identity, fields + (link if self.link else ""), parent)


class HTTP:
    """An HMC that keeps its networks and adapters, and every write sent to it."""

    def __init__(self) -> None:
        self.systems = {SYSTEM: SYSTEM_ID}
        self.partition = LPAR_ID
        self.switches = dict(enumerate(SWITCH_IDS))
        self.networks = {
            "0000000E-0000-4000-8000-00000000000E": Row(3100, 0, None, "no-link"),
            "0000000f-0000-4000-8000-00000000000f": Row(1, 0, SWITCH_IDS[0], "linked"),
        }
        self.adapters = {
            "0000c0a0-0000-4000-8000-000000000000": Row(1, 0, SWITCH_IDS[0]),
            "0000c0a1-0000-4000-8000-000000000000": Row(2, 0, None),
        }
        #: What a write stores for the run's object, given the row the request asks for.
        self.stores: Callable[[str, Row], Row] = lambda kind, row: row
        #: Replies that replace the usual one, by (method, kind) and count from 1.
        self.replies: dict[tuple[str, str, int], Callable[[], httpx.Response]] = {}
        #: Changes made just before a request is answered, by the same key.
        self.events: dict[tuple[str, str, int], Callable[[], Any]] = {}
        self.duplicates = False
        self.counts: Counter[tuple[str, str]] = Counter()
        self.writes: list[tuple[str, str, bytes]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        kind = next(
            p for p in reversed(path.split("/")) if p[:1].isupper() and "-" not in p
        )
        if kind == "All":
            kind = "quick"
        self.counts[method, kind] += 1
        key = (method, kind, self.counts[method, kind])
        self.events.pop(key, lambda: None)()
        if method != "GET":
            self.writes.append((method, path, request.content))
        answer = getattr(self, f"_{method.lower()}")(path, kind, request)
        return self.replies[key]() if key in self.replies else answer

    def _get(self, path: str, kind: str, _request) -> httpx.Response:
        if kind == "quick":
            body = [
                {"UUID": key, "SystemName": name, "State": "operating"}
                for name, key in self.systems.items()
            ]
            return httpx.Response(200, json=body)
        rows = {
            f"{UOM}/ManagementConsole": self._console,
            FRAME: self._system,
            OWNER: lambda: [_partition("LogicalPartition", LPAR_ID, LPAR, 3)],
            f"{FRAME}/LogicalPartition": self._partitions,
            f"{FRAME}/VirtualIOServer": self._vioses,
            f"{FRAME}/VirtualSwitch": self._switches,
            NETWORKS: lambda: self._rows("VirtualNetwork", self.networks),
            ADAPTERS: lambda: self._rows("ClientNetworkAdapter", self.adapters),
        }
        if path not in rows:
            return httpx.Response(404, text=f"unexpected {path}")
        listed = rows[path]()
        single = path in (FRAME, OWNER)
        return httpx.Response(200, text=listed[0] if single else feed(path, *listed))

    @staticmethod
    def _console() -> list[str]:
        name = "<ManagementConsoleName>hmc</ManagementConsoleName>"
        return [_entry("ManagementConsole", HMC_ID, name)]

    def _system(self) -> list[str]:
        (name,) = [name for name, key in self.systems.items() if key == SYSTEM_ID]
        fields = f"<SystemName>{name}</SystemName>"
        return [_entry("ManagedSystem", SYSTEM_ID, fields)]

    def _partitions(self) -> list[str]:
        other = FOREIGN if self.partition == LPAR_ID else LPAR_ID
        return [
            _partition("LogicalPartition", self.partition, LPAR, 3),
            _partition("LogicalPartition", other, "other", 4),
        ]

    @staticmethod
    def _vioses() -> list[str]:
        trunk = (
            "<TrunkAdapters><TrunkAdapter><LocalPartitionID>1</LocalPartitionID>"
            "<VirtualSlotNumber>4</VirtualSlotNumber><AssociatedVirtualSwitch>"
            f'<link href="{FRAME}/VirtualSwitch/{SWITCH_IDS[SWITCH]}" rel="related"/>'
            f"</AssociatedVirtualSwitch><VirtualSwitchID>{SWITCH}</VirtualSwitchID>"
            "</TrunkAdapter></TrunkAdapters>"
        )
        row = _partition("VirtualIOServer", VIOS_ID, VIOS, 1)
        return [row.replace("</VirtualIOServer>", trunk + "</VirtualIOServer>")]

    def _switches(self) -> list[str]:
        return [
            _entry(
                "VirtualSwitch",
                identity,
                f"<SwitchID>{number}</SwitchID><SwitchMode>Veb</SwitchMode>"
                f"<SwitchName>ETHERNET{number}</SwitchName>",
                FRAME,
            )
            for number, identity in self.switches.items()
        ]

    @staticmethod
    def _rows(kind: str, rows: dict[str, Row]) -> list[str]:
        return [row.xml(kind, identity) for identity, row in rows.items()]

    def _put(self, path: str, kind: str, request) -> httpx.Response:
        sent = _sent(request.content)
        network_write = kind == "VirtualNetwork"
        taken = network_write and any(
            row.vlan == int(sent["NetworkVLANID"]) for row in self.networks.values()
        )
        if taken and not self.duplicates:
            text = f"HSCL1234 VLAN {sent['NetworkVLANID']} already in use"
            return _refusal(409, text)
        if network_write:
            identity, rows = SECOND if taken else RUN_NETWORK, self.networks
            number = int(sent["VswitchID"])
            row = Row(int(sent["NetworkVLANID"]), number, name=sent["NetworkName"])
        else:
            identity, rows = RUN_ADAPTER, self.adapters
            number = int(sent["VirtualSwitchID"])
            row = Row(int(sent["PortVLANID"]), number)
        rows[identity] = self.stores(kind, replace(row, link=self.switches[number]))
        return httpx.Response(200, text=row.xml(kind, identity))

    def _delete(self, path: str, kind: str, _request) -> httpx.Response:
        rows = self.networks if kind == "VirtualNetwork" else self.adapters
        if rows.pop(path.rsplit("/", 1)[1], None) is None:
            return httpx.Response(404)
        return httpx.Response(204)

    def sent(self) -> list[tuple[str, str]]:
        """Each write but the refused delete of a random UUID, as (method, path)."""
        known = {RUN_NETWORK, RUN_ADAPTER, SECOND, *self.networks, *self.adapters}
        return [
            (method, path)
            for method, path, _ in self.writes
            if method == "PUT" or path.rsplit("/", 1)[1] in known
        ]


def _refusal(status: int, text: str) -> httpx.Response:
    body = f"<HttpErrorResponse><Message>{text}</Message></HttpErrorResponse>"
    return httpx.Response(status, text=body)


def _sent(body: bytes) -> dict[str, str]:
    """The leaf fields of a request document, with its switch link."""
    fields = {}
    for node in fromstring(body).iter():
        name = node.tag.rpartition("}")[2]
        fields[name] = node.get("href") or (node.text or "").strip()
    return fields


CREATE = ("PUT", NETWORKS)
ADD = ("PUT", ADAPTERS)
REMOVE_ADAPTER = ("DELETE", f"{ADAPTERS}/{RUN_ADAPTER}")
REMOVE_NETWORK = ("DELETE", f"{NETWORKS}/{RUN_NETWORK}")
ROUND_TRIP = [CREATE, ADD, REMOVE_ADAPTER, REMOVE_NETWORK]
DUPLICATE_TEST = [CREATE, CREATE, REMOVE_NETWORK]


@pytest.fixture
def hmc(mock_hmc, monkeypatch) -> HTTP:
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    served = HTTP()
    mock_hmc.route(path__startswith=UOM).mock(side_effect=served.answer)

    async def command(_config, cmd, **_options):
        if "resource_config" in cmd:
            return f"{LPAR},3,Not Activated,1\n"
        # No VIOS serves the partition, so only the Ethernet steps run.
        return "No results were found.\n" if "--rsubtype scsi" in cmd else ""

    monkeypatch.setattr(
        "hmcpctl.ssh.profiles.run_hmc_command", AsyncMock(side_effect=command)
    )
    monkeypatch.setattr(
        "hmcpctl.server_tools.command.run_hmc_command", AsyncMock(side_effect=command)
    )
    return served


async def _st9():
    """Run ST9 through the registered tools with the approved target set."""
    config = live_config.LiveTestConfig(
        system_name=SYSTEM, lp3_name=LPAR, network_target_json=json.dumps(APPROVED)
    )
    state = runner.RunState(config=config, group="network")
    async with runner.served_client() as client:
        await network.mutate_virtual_networking(client, state)
    return state


async def _recovered(hmc: HTTP, state) -> list[Any]:
    """The findings of the unchanged recovery check on this run's file."""
    document = {
        "config": asdict(state.config),
        "artifacts": asdict(state.artifacts),
        "results": json.loads(json.dumps(state.results, default=str)),
    }
    inputs = recovery.network_inputs_from_document(document, [9])
    assert inputs is not None
    async with runner.served_client() as client:

        async def call(tool, **kwargs):
            # These two reads use the command channel, which no Ethernet row needs.
            if tool in ("hmc_list_fc_ports", "hmc_list_vios_vfc_group_labels"):
                return "PASS", []
            return await state.call(client, tool, **kwargs)

        return await recovery.check_network(call, inputs)


def _failed(state) -> list[str]:
    return [row["tool"] for row in state.results if row["status"] == "FAIL"]


def _skipped(state, tool="remaining round trips") -> str:
    (row,) = [row for row in state.results if row["tool"] == tool]
    assert row["status"] == "SKIP"
    return row["note"]


async def test_writes_and_deletes_stay_on_the_approved_target(hmc):
    before = dict(hmc.networks), dict(hmc.adapters)

    state = await _st9()

    assert _failed(state) == [] and set(_results(state).values()) == {"passed"}
    assert hmc.sent() == ROUND_TRIP + DUPLICATE_TEST
    first, add, second, duplicate = (
        _sent(b) for method, _, b in hmc.writes if method == "PUT"
    )
    for sent in (first, second, duplicate):
        assert (sent["NetworkVLANID"], sent["VswitchID"]) == (str(VLAN), str(SWITCH))
        link = f"{FRAME}/VirtualSwitch/{SWITCH_IDS[SWITCH]}"
        assert sent["AssociatedSwitch"].endswith(link)
    assert (add["PortVLANID"], add["VirtualSwitchID"]) == (str(VLAN), str(SWITCH))
    assert (hmc.networks, hmc.adapters) == before
    assert [r["tool"] for r in state.results if "switches (before" in r["tool"]] == [
        "hmc_list_virtual_switches (before create)",
        "hmc_list_virtual_switches (before adapter add)",
        "hmc_list_virtual_switches (before create)",
        "hmc_list_virtual_switches (before duplicate VLAN)",
    ]
    assert await _recovered(hmc, state) == []


#: A stored row that does not show the verified switch, VLAN or system.
CONFLICTS: dict[str, dict[str, Any]] = {
    "no link": {"link": None},
    "no ID": {"switch": None},
    "another link": {"link": SWITCH_IDS[2]},
    "another ID": {"switch": 2},
    "another switch": {"switch": 2, "link": SWITCH_IDS[2]},
    "another system": {"system": FOREIGN},
    "another VLAN": {"vlan": VLAN + 1},
}


def _store(hmc: HTTP, wanted: str, **change: Any) -> None:
    hmc.stores = lambda kind, row: replace(row, **change) if kind == wanted else row


@pytest.mark.parametrize("fault", [*CONFLICTS, "second addition"])
async def test_a_network_without_the_verified_switch_is_left(hmc, fault):
    if fault == "second addition":
        hmc.events["GET", "VirtualNetwork", 2] = lambda: hmc.networks.update(
            {SECOND: Row(VLAN + 1, name="foreign")}
        )
    else:
        _store(hmc, "VirtualNetwork", **CONFLICTS[fault])

    state = await _st9()

    assert hmc.sent() == [CREATE] and RUN_NETWORK in hmc.networks
    assert any("switch link" in text for text in _manual(state))


@pytest.mark.parametrize("fault", [*CONFLICTS, "second addition", "reply link"])
async def test_an_adapter_without_the_verified_switch_is_left(hmc, fault):
    if fault == "second addition":
        hmc.events["GET", "ClientNetworkAdapter", 2] = lambda: hmc.adapters.update(
            {SECOND: Row(VLAN + 1)}
        )
    elif fault == "reply link":
        reply = Row(VLAN, link=SWITCH_IDS[2]).xml("ClientNetworkAdapter", RUN_ADAPTER)
        hmc.replies["PUT", "ClientNetworkAdapter", 1] = lambda: httpx.Response(
            200, text=reply
        )
    else:
        _store(hmc, "ClientNetworkAdapter", **CONFLICTS[fault])

    state = await _st9()

    assert ("DELETE", REMOVE_ADAPTER[1]) not in hmc.sent()
    assert RUN_ADAPTER in hmc.adapters
    assert "switch link" in _manual(state)[0]


@pytest.mark.parametrize("fault", ["link", "ID"])
@pytest.mark.parametrize(
    ("kind", "read"), [("VirtualNetwork", 3), ("ClientNetworkAdapter", 3)]
)
async def test_a_switch_that_changes_before_the_delete_stops_it(hmc, kind, read, fault):
    rows = hmc.networks if kind == "VirtualNetwork" else hmc.adapters
    identity = RUN_NETWORK if kind == "VirtualNetwork" else RUN_ADAPTER

    def change():
        field = {"link": SWITCH_IDS[2]} if fault == "link" else {"switch": 2}
        rows[identity] = replace(rows[identity], **field)

    hmc.events["GET", kind, read] = change

    state = await _st9()

    assert identity in rows
    assert not [path for method, path in hmc.sent() if path.endswith(identity)]
    assert "switch link" in _manual(state)[0]


@pytest.mark.parametrize("change", ["rebound", "gone", "unread"])
@pytest.mark.parametrize(
    ("read", "sent"),
    # The create tool lists the switches too, so ST9's own reads are 2, 4, 5 and 7.
    [
        (2, []),
        (4, [CREATE, REMOVE_NETWORK]),
        (5, ROUND_TRIP),
        (7, [*ROUND_TRIP, CREATE, REMOVE_NETWORK]),
    ],
)
async def test_a_moved_switch_stops_the_next_write(hmc, change, read, sent):
    before = dict(hmc.networks), dict(hmc.adapters)
    key = ("GET", "VirtualSwitch", read)
    if change == "rebound":
        hmc.events[key] = lambda: hmc.switches.update(
            {SWITCH: SWITCH_IDS[2], 2: SWITCH_IDS[SWITCH]}
        )
    elif change == "gone":
        hmc.events[key] = lambda: hmc.switches.pop(SWITCH)
    else:
        hmc.replies[key] = lambda: _refusal(500, "unavailable")

    state = await _st9()

    assert hmc.sent() == sent and (hmc.networks, hmc.adapters) == before
    (verdict,) = [r for r in state.results if r["tool"] == "network target"]
    assert verdict["status"] == "FAIL"
    assert verdict["data"].startswith("not the approved target: switch listing: ")
    # Recorded only when the stop also keeps the storage and label writes from running.
    assert _skipped(state) == "stopped after the approved switch moved"
    assert await _recovered(hmc, state) == []


@pytest.mark.parametrize("moved", ["system", "partition"])
async def test_a_moved_name_is_not_followed(hmc, moved):
    def move():
        if moved == "system":
            hmc.systems = {SYSTEM: FOREIGN, "renamed": SYSTEM_ID}
        else:
            hmc.partition = FOREIGN

    hmc.events["PUT", "VirtualNetwork", 1] = move

    state = await _st9()

    assert hmc.sent() == ROUND_TRIP + DUPLICATE_TEST
    assert _failed(state) == []


@pytest.mark.parametrize("link", [SWITCH_IDS[SWITCH], None])
async def test_an_accepted_duplicate_is_removed_only_on_the_verified_switch(hmc, link):
    before = dict(hmc.networks)
    hmc.duplicates = True
    hmc.stores = lambda kind, row: (
        replace(row, link=link) if row.name.endswith("-dup") else row
    )

    state = await _st9()

    if link:
        removed = [("DELETE", f"{NETWORKS}/{key}") for key in (RUN_NETWORK, SECOND)]
        assert hmc.sent() == [*ROUND_TRIP, CREATE, CREATE, *removed]
        assert hmc.networks == before and _manual(state) == []
    else:
        assert hmc.sent() == [*ROUND_TRIP, CREATE, CREATE]
        assert {RUN_NETWORK, SECOND} <= hmc.networks.keys()
        assert "switch link" in _manual(state)[0]


async def test_an_add_that_failed_but_took_effect_is_left(hmc):
    hmc.replies["PUT", "ClientNetworkAdapter", 1] = lambda: _refusal(500, "lost")

    state = await _st9()

    assert hmc.sent() == [CREATE, ADD]
    assert RUN_ADAPTER in hmc.adapters and RUN_NETWORK in hmc.networks
    texts = _manual(state)
    assert len(texts) == 2
    assert all(SYSTEM_ID in text and LPAR_ID in text for text in texts)


async def test_a_duplicate_that_failed_but_took_effect_is_left(hmc):
    def lost():
        hmc.networks[SECOND] = Row(VLAN, name=_sent(hmc.writes[-1][2])["NetworkName"])
        return _refusal(500, "lost")

    hmc.replies["PUT", "VirtualNetwork", 3] = lost

    state = await _st9()

    assert hmc.sent() == [*ROUND_TRIP, CREATE, CREATE]
    (text,) = _manual(state)
    assert f"hmcpctl-live-vlan{VLAN}-" in text and "switch link" in text


@pytest.mark.parametrize("applied", [False, True])
@pytest.mark.parametrize("kind", ["ClientNetworkAdapter", "VirtualNetwork"])
async def test_a_failed_reversal_is_reported(hmc, kind, applied):
    rows = hmc.networks if kind == "VirtualNetwork" else hmc.adapters
    identity = RUN_NETWORK if kind == "VirtualNetwork" else RUN_ADAPTER
    key = ("DELETE", kind, 1)
    kept: list[Row] = []
    hmc.events[key] = lambda: kept.append(rows[identity])

    def refuse():
        if not applied:
            rows[identity] = kept[0]
        return _refusal(500, "busy")

    hmc.replies[key] = refuse

    state = await _st9()

    assert "FAIL" in {r["status"] for r in state.results if "delete)" in r["tool"]}
    assert (identity in rows) is not applied
    # An unacknowledged network delete that a fresh read confirms leaves nothing.
    if not (applied and kind == "VirtualNetwork"):
        assert "switch link" in _manual(state)[0]


@pytest.mark.parametrize("existing", ["linked", "no link"])
@pytest.mark.parametrize(
    ("kind", "read", "removed"),
    [
        ("VirtualNetwork", 3, False),
        ("ClientNetworkAdapter", 3, False),
        ("ClientNetworkAdapter", 4, True),
    ],
)
async def test_an_existing_object_that_changes_switch_stops_cleanup(
    hmc, kind, read, removed, existing
):
    rows = hmc.networks if kind == "VirtualNetwork" else hmc.adapters
    linked, bare = sorted(rows, key=lambda key: rows[key].link is None)

    def change():
        if existing == "linked":
            rows[linked] = replace(rows[linked], switch=2, link=SWITCH_IDS[2])
        else:
            rows[bare] = replace(rows[bare], switch=2)

    hmc.events["GET", kind, read] = change

    state = await _st9()

    identity = RUN_NETWORK if kind == "VirtualNetwork" else RUN_ADAPTER
    assert (identity not in rows) is removed and _manual(state)
    assert [t for t in _failed(state) if t.startswith("network baseline compare")]
