"""ST9's comparison of a storage adapter's two listings (#2543).

The arm runs through the registered tools, over mocked HTTP and scripted SSH.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict

import httpx
import pytest
from resource_uuid_cases import MIXED
from storage.volume_group_fixtures import feed
from test_live_network_arm import (
    _FC_KIND,
    _SCSI_KIND,
    ADD_TOOL,
    FOREIGN,
    LPAR,
    REMOTE_FIELDS,
    STORAGE,
    VIOS,
    VIOS_ID,
    FakeHMC,
    _fc_text,
    _manual,
    _observation,
    _paired_added,
    _results,
    _storage_deletes,
    native_ssh,
)
from test_live_network_rest import OWNER, _entry, routes

from hmcpctl.errors import HMCError

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
from live_test import network_native, network_pairing

__all__ = ["native_ssh", "routes"]
OWN = FOREIGN.upper()
PAIR = "C050760000AA0000 C050760000AA0001"
OPERATION = {_SCSI_KIND: "adapter.add_vscsi", _FC_KIND: "adapter.add_vfc"}
#: The server slot that each kind's existing client uses, and that client's slot.
USED = {_SCSI_KIND: ("11", "2"), _FC_KIND: ("31", "31")}
FIELDS = (
    *("lpar_name", "lpar_id", "slot_num", "adapter_type"),
    *("remote_lpar_id", "remote_slot_num", "wwpns"),
)


def _rows(*lines):
    return [dict(zip(FIELDS, line.split(",", 6), strict=False)) for line in lines]


def _native(kind):
    server, client = USED[kind]
    ports = ",c050760000aa0001,c050760000aa0000" if kind == _FC_KIND else ""
    return [
        f"{VIOS},1,{server},server,3,{client}",
        f"{LPAR},3,{client},client,1,{server}{ports}",
    ]


class Hmc(FakeHMC):
    """The scripted HMC, with its storage adapters behind the registered tools."""

    #: The side, kind and phase of one fault, its pattern and the replacement.
    fault = ("", "", "", "", "")
    lost = ""
    reorder = False
    scsi_reads = 0
    #: The kind whose native listing fails.
    down = ""

    def _new_uuid(self):
        return super()._new_uuid().replace("0000", "ABCD", 1)

    def damaged(self, side, kind, text):
        """The text as the HMC sends it, with the fault of the current phase."""
        phase = "added" if _paired_added(self, kind) else "baseline"
        phase = "deleted" if _storage_deletes(self, kind) else phase
        if self.fault[:3] == (side, kind, phase):
            return re.sub(*self.fault[3:], text, flags=re.MULTILINE)
        return text

    def ordered(self, records):
        self.reorder = self.reorder and -self.reorder
        return records[:: self.reorder or 1]

    async def ssh(self, _config, cmd, **_kwargs):
        kind = _FC_KIND if "--rsubtype fc" in cmd else _SCSI_KIND
        if kind == self.down:
            raise HMCError("the listing failed")
        if kind == _FC_KIND:
            rows = [*self.fc, *self.shown(kind)]
            text = "\n".join(",".join(row.values()) for row in rows)
        else:
            text = self._hmc_run_command({"cmd": cmd})[1].rstrip()
            self.scsi_reads += "--rsubtype scsi" in cmd
            # The first read selects the serving VIOS, before the baseline.
            if "--rsubtype scsi" not in cmd or self.scsi_reads == 1:
                return text + "\n"
        lines = self.ordered(self.damaged("native", kind, text).splitlines())
        if kind == _FC_KIND:
            return "".join(map(_fc_text, _rows(*lines)))
        return "".join(f"{line}\n" for line in lines)

    def http(self, kind):
        def element(name, value):
            if isinstance(value, dict):
                return f'<{name} href="{value["href"]}" rel="related"/>'
            return f'<{name} ksv="V1_2_0">{value}</{name}>'

        def entry(identity, resource):
            fields = {"AdapterType": "Client", **resource}
            body = "".join(element(*item) for item in fields.items())
            return _entry(kind, identity, body, OWNER)

        def read(_request):
            entries = [entry(*item) for item in self.adapters[kind].items()]
            last = [self.damaged("rest", kind, text) for text in entries[-1:]]
            entries[-1:] = filter(None, last)
            text = feed(f"{OWNER}/{kind}", *self.ordered(entries))
            return httpx.Response(200, text=text)

        def add(request):
            text = request.content.decode()

            def number(name):
                found = re.search(rf"<{name}\b[^>]*>(\d+)</", text)
                return found and int(found[1])

            partition, slot = REMOTE_FIELDS[kind]
            status, reply = self._add_client(
                kind,
                {
                    "vios_partition_id": number(partition),
                    "vios_slot": number(slot),
                    "slot_number": number("VirtualSlotNumber"),
                },
            )
            if status != "PASS":
                taken = f"HSCL1234 slot {number('VirtualSlotNumber')} in use"
                error = "HttpErrorResponse"
                body = f"<{error}><Message>{taken}</Message></{error}>"
                return httpx.Response(400, text=body)
            if self.lost == "add":
                return httpx.Response(504)
            # The reply spells the UUID otherwise than the listing does.
            return httpx.Response(
                200, text=entry(reply["UUID"].lower(), reply["Resource"])
            )

        def delete(request):
            identity = request.url.path.rsplit("/", 1)[1]
            known = self.adapters[kind].pop(identity, None)
            return httpx.Response(504 if self.lost or not known else 204)

        return read, add, delete


@pytest.fixture
def st9(native_ssh, routes):
    """Return a function that runs ST9 against one Hmc."""

    async def run(hmc):
        for kind in STORAGE:
            read, add, delete = hmc.http(kind)
            path = f"{OWNER}/{kind}"
            routes.get(path).mock(side_effect=read)
            routes.put(path).mock(side_effect=add)
            routes.delete(path__startswith=f"{path}/").mock(side_effect=delete)
        tools = {*ADD_TOOL.values(), "hmc_list_adapters", "hmc_delete_adapter"}
        return await native_ssh(hmc, "", tools)

    return run


def _hmc(**options):
    """Both kinds have one client on the one server slot assigned to the partition."""
    hmc = Hmc(fc=_rows(*_native(_FC_KIND)))
    hmc.pair(_FC_KIND, "31", "31", PAIR)
    vars(hmc).update(options)
    return hmc


@pytest.mark.asyncio
@pytest.mark.parametrize("reorder", [False, True])
async def test_round_trip(st9, reorder):
    hmc = _hmc(reorder=reorder)
    before = {kind: list(hmc.adapters[kind]) for kind in STORAGE}
    state = await st9(hmc)
    assert _manual(state) == []
    titles = [row["tool"] for row in state.results]
    assert "hmc_run_command (vSCSI adapters, after add)" in titles
    assert "hmc_list_fc_ports (vFC adapters, after add)" in titles
    for kind in STORAGE:
        assert _results(state)[OPERATION[kind]] == "passed"
        (deleted,) = _storage_deletes(hmc, kind)
        assert deleted.startswith("ABCD") and deleted not in before[kind]
        assert list(hmc.adapters[kind]) == before[kind]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize("clients", [0, 1])
async def test_missing_slot(st9, kind, clients):
    """The VIOS has only an open server slot, which the client may already use."""
    hmc = _hmc()
    server = USED[kind][0]
    row = f"{VIOS},1,{server},server,any,any"
    rows = [row, _native(kind)[1]] if clients else [row]
    if not clients:
        hmc.adapters[kind].clear()
    hmc.fault = ("native", kind, "baseline", r"\A(.|\n)+", "\n".join(rows))
    state = await st9(hmc)
    skipped = [r for r in state.results if r["status"] == "SKIP"]
    assert any(
        r["tool"].startswith(ADD_TOOL[kind]) and "no server slot" in r["note"]
        for r in skipped
    )
    assert ADD_TOOL[kind] not in hmc.mutations()


def _faults(kind):
    number, remote = REMOTE_FIELDS[kind]
    server, client = USED[kind]
    faults = {
        "client name": ("native", f"^{LPAR},", "other,"),
        "client number": ("native", f"(^{LPAR}|server),3,", r"\1,4,"),
        "client slot": ("native", rf"(server|^{LPAR}),3,{client}\b", r"\1,3,78"),
        "server slot": ("native", rf"(client|^{VIOS}),1,{server}\b", r"\1,1,77"),
        "VIOS number": ("native", f"(client|^{VIOS}),1,", r"\1,2,"),
        "row absent": ("native", r"\n.*\Z", ""),
        "extra server": ("native", r"\Z", "\nvios-B,2,40,server,3,99"),
        "REST VIOS number": ("rest", rf"(<{number} [^>]*>)1", r"\g<1>2"),
        "REST server slot": ("rest", rf"(<{remote} [^>]*>)\d+", r"\g<1>77"),
        "REST peer": ("rest", VIOS_ID, FOREIGN),
        "REST peer omitted": ("rest", "<ConnectingPartition [^>]*>", ""),
        "REST client omitted": ("rest", "<LocalPartitionID .*</LocalPartitionID>", ""),
        "REST adapter absent": ("rest", ".+", ""),
    }
    if kind == _FC_KIND:
        faults["ports"] = ("native", r"\w{16},\w{16}\Z", f"{'c' * 16},{'d' * 16}")
        shared = "\nlp7,7,4,client,1,9,c050760000aa0001,c050760000ee0000"
        faults["shared port"] = ("native", r"\Z", shared)
        faults["one port"] = ("native", r"\w{16},\w{16}\Z", "c" * 16)
        faults["REST ports"] = ("rest", r"\b\w{16} \w{16}\b", f"{'c' * 16} {'d' * 16}")
    return faults


CASES = [(kind, fault) for kind in STORAGE for fault in _faults(kind)]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["baseline", "added", "deleted"])
@pytest.mark.parametrize(("kind", "fault"), CASES)
async def test_disagreement(st9, kind, fault, phase):
    side, *change = _faults(kind)[fault]
    hmc = _hmc(fault=(side, kind, phase, *change))
    state = await st9(hmc)
    stop = _manual(state)[0]
    assert _paired_added(hmc, kind) == (phase != "baseline")
    assert bool(_storage_deletes(hmc, kind)) == (phase == "deleted")
    if phase == "baseline":
        assert ADD_TOOL[kind] not in hmc.mutations()
    else:
        assert _observation(state, OPERATION[kind])["cleanup"] == "failed"
        # The row says what differs, not only that something does.
        reason = re.search(r"(?:proven\)|unconfirmed|changed): (.*) \(", stop)
        assert reason and reason[1] not in {"the add failed", "the delete failed"}
        expected = {"REST peer": "VIOS link", "row absent": "one listing only"}
        assert expected.get(fault, "") in reason[1]
    if phase == "added":
        (own,) = [key for key in hmc.native if key in hmc.adapters[kind]]
        assert f"claimed UUID {own.lower()}; ownership not proven): " in stop
    # ST9 stops: no later kind and no label is changed.
    later = {"hmc_set_vios_fc_port_label"}
    later |= {ADD_TOOL[_FC_KIND]} if kind == _SCSI_KIND else set()
    assert later.isdisjoint(hmc.mutations())


@pytest.mark.asyncio
async def test_incomplete_new_ports(st9):
    """A new vFC adapter without a native pair stays. An old one proves nothing."""
    hmc = _hmc(fault=("native", _FC_KIND, "added", r",\w{16},\w{16}\Z", ""))
    hmc.fc[1].pop("wwpns")
    state = await st9(hmc)
    assert _storage_deletes(hmc, _FC_KIND) == []
    assert "port pair is incomplete" in _manual(state)[0]


@pytest.mark.asyncio
async def test_own_port_twice(st9):
    hmc = _hmc()
    hmc.pair(_FC_KIND, "32", "32", PAIR)
    hmc.fc += _rows(f"{VIOS},1,32,server,3,32", f"{LPAR},3,32,client,1,32")
    assert "same port" in _manual(await st9(hmc))[0]
    assert ADD_TOOL[_FC_KIND] not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["add", "delete"])
async def test_interrupted(st9, lost):
    """The HMC does the work and its reply is lost."""
    hmc = _hmc(lost=lost)
    state = await st9(hmc)
    (own,) = hmc.native
    assert len(_storage_deletes(hmc, _SCSI_KIND)) == (lost == "delete")
    assert (own in hmc.adapters[_SCSI_KIND]) == (lost == "add")
    expected = "ownership not proven" if lost == "add" else own
    assert expected in _manual(state)[0]
    assert ADD_TOOL[_FC_KIND] not in hmc.mutations()


def test_added_client_row():
    """Only the run's own client row may name a server slot that has a client."""
    rows = _rows(*_native(_SCSI_KIND), f"{LPAR},3,25,client,1,11")
    assert network_native.checked(rows, (LPAR, "25")) == rows
    server = _rows(f"{VIOS},1,40,server,3,25")
    twice = _rows(*_native(_SCSI_KIND), f"{LPAR},3,25,server,1,11")
    cases = ((rows, "26"), ([*rows, *server], "25"), (twice, "25"))
    for bad, slot in cases:
        with pytest.raises(network_native.BadListing, match="competes"):
            network_native.checked(bad, (LPAR, slot))


def _agreed(uuid=OWN, slot="26", server="31", ports=PAIR):
    pair = frozenset(ports.casefold().split())
    adapter = network_pairing.Adapter(slot, ("1", server), pair, pair, uuid)
    return network_pairing.Agreed({uuid.casefold(): adapter}, {"31": "31"})


@pytest.mark.parametrize(
    "fault", ["", "slot", "server", "request", "ports", "known", "other", "slots"]
)
def test_added(fault):
    """The reply, both listings and the request must show the same new adapter."""
    old = _agreed(MIXED, "31", ports="C050760000CC0000 C050760000CC0001")
    new = _agreed(server="32" if fault == "server" else "31")
    before = new if fault == "known" else old
    kept = {} if fault == "other" else before.adapters
    slots = {"31": "31", "40": "9"} if fault == "slots" else before.server_slots
    after = network_pairing.Agreed({**kept, **new.adapters}, slots)
    number, remote = REMOTE_FIELDS[_FC_KIND]
    reply = {"VirtualSlotNumber": "27" if fault == "slot" else "26", number: "1"}
    reply |= {remote: "31", "WWPNs": PAIR.replace("A0", "B0", fault == "ports")}
    created = {"UUID": FOREIGN.lower(), "Resource": reply}
    server = ("1", "32" if fault == "request" else "31")
    if fault:
        with pytest.raises(network_pairing.Disagreement):
            network_pairing.added(_FC_KIND, before, after, created, server)
        return
    found = network_pairing.added(_FC_KIND, before, after, created, server)
    assert found == OWN


SAVED = {
    "new": 0,
    "before the change": 0,
    "wrapped": 0,
    "foreign": 2,
    "cut": 2,
    "one": 2,
}


@pytest.mark.parametrize("saved", SAVED)
def test_recovery_exit(st9, monkeypatch, tmp_path, capsys, saved):
    import asyncio

    import live_test_recovery as recovery

    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    rows = json.loads(json.dumps(state.results, default=str))
    by_title = {row["tool"]: row for row in rows}
    if saved == "before the change":
        rows = [
            row
            for row in rows
            if not re.search("(vSCSI|vFC) adapters, after add", row["tool"])
        ]
        assert len(rows) == len(state.results) - 2
    elif saved == "wrapped":
        for tool in ADD_TOOL.values():
            fields = by_title[f"{tool} (paired)"]["data"]["Resource"]
            slot = fields["VirtualSlotNumber"]
            text = slot["text"] if isinstance(slot, dict) else slot
            fields["VirtualSlotNumber"] = {"@attrs": {"ksv": "V1"}, "text": f"0{text}"}
    elif saved == "foreign":
        title = "hmc_run_command (vSCSI adapters, after add)"
        by_title[title]["data"].append("lp7,7,4,client,1,11\n")
    elif saved == "cut":
        # Another whole copy that starts with the same text proves nothing here.
        label = "hmc_run_command (vSCSI adapters, {})".format
        whole = by_title[label("after delete")]["data"]
        whole += "".join(f"lp7,7,{n},server,any,any\n" for n in range(100, 200))
        by_title[label("after delete")]["data"] = whole.splitlines(keepends=True)
        by_title[label("after add")]["data"] = whole[:2000]
    elif saved == "one":
        hmc.down = _FC_KIND
        for row in rows:
            if "(vFC adapters" in row["tool"] and "after add" not in row["tool"]:
                row.update(status="FAIL", data="the listing failed")
    path = tmp_path / "results.json"
    document = {
        "run": {"group": "network", "subtasks": [9], "partial": False},
        "artifacts": asdict(state.artifacts),
        "config": asdict(state.config),
        "results": rows,
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    done = len(hmc.mutations())
    code = recovery.main(["--results", str(path)])
    assert code == SAVED[saved], capsys.readouterr().out
    assert len(hmc.mutations()) == done
