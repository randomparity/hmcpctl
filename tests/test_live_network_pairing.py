"""ST9's comparison of a storage adapter's two listings (#2543).

The arm runs through the registered tools, over mocked HTTP and scripted SSH.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, replace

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
        "VIOS name": ("native", f"^{VIOS},", "vios-Z,"),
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
        faults["foreign triple"] = ("native", r"\Z", f"{shared},c050760000ee0001")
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


@pytest.fixture
def recover(monkeypatch, tmp_path, capsys):
    """Return a function that gives recovery's exit code and output for a run's rows."""
    import live_test_recovery as recovery

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)

    def run(hmc, state, rows=None):
        document = {
            "run": {"group": "network", "subtasks": [9], "partial": False},
            "artifacts": asdict(state.artifacts),
            "config": asdict(state.config),
            "results": _saved(state) if rows is None else rows,
        }
        path = tmp_path / "results.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        done = len(hmc.mutations())
        capsys.readouterr()  # what the run printed
        code = recovery.main(["--results", str(path)])
        assert len(hmc.mutations()) == done
        output = capsys.readouterr().out
        assert "hmc_delete_adapter" not in output and "rmhwres" not in output
        return code, output

    return run


def _saved(state):
    return json.loads(json.dumps(state.results, default=str))


def _repair(hmc):
    """Take the run's own adapters away, and end the fault."""
    hmc.fault = ("",) * 5
    for own in hmc.native:
        for adapters in hmc.adapters.values():
            adapters.pop(own, None)


MOMENTS = {
    "baseline": "at the baseline",
    "added": "after the add",
    "deleted": "after the delete",
    "now": "now",
}


@pytest.mark.parametrize("phase", MOMENTS)
@pytest.mark.parametrize(("kind", "fault"), CASES)
def test_recovery_disagreement(st9, recover, kind, fault, phase):
    """A pair that disagrees is never clean, saved or fresh."""
    side, *change = _faults(kind)[fault]
    hmc = _hmc()
    if phase != "now":
        hmc.fault = (side, kind, phase, *change)
    state = asyncio.run(st9(hmc))
    if phase == "now":
        assert recover(hmc, state)[0] == 0
        hmc.fault = (side, kind, "deleted", *change)
    else:
        _repair(hmc)
    code, output = recover(hmc, state)
    assert code == 2, output
    if fault in ("REST peer", "REST VIOS number"):
        reason = "REST ownership"  # the REST reader refuses the row
    elif (fault, phase) == ("client name", "added"):
        reason = "Inspect saved result"  # the new row is no longer the run's own
    else:
        reason = f"they disagree {MOMENTS[phase]}: "
    assert reason in output


OPEN_SLOTS = "".join(f"{VIOS},1,{n},server,any,any\n" for n in range(100, 200))


def _free_slot(st9):
    """A server slot that names the slot of ST9's new client.

    The native rows of that client are then sound, also after a failed delete.
    """
    probe = _hmc()
    asyncio.run(st9(probe))
    slot = next(iter(probe.native.values()))["slot_num"]
    return f"{VIOS},1,5,server,3,{slot}\n"


@pytest.mark.parametrize("shown", [False, True])
def test_recovery_cut_leftover(st9, recover, shown):
    """What a cut listing no longer shows is not taken from the fresh one."""
    hmc = _hmc()
    slot = f"{VIOS},1,40,server,3,98\n"
    assigned = _free_slot(st9) + slot + hmc.scsi
    # Slot 40 of another partition does not show the VIOS's own slot 40.
    other = "other,4,40,server,any,any\n"
    hmc.scsi = assigned + OPEN_SLOTS if shown else other + OPEN_SLOTS + assigned
    http = hmc.http
    hmc.http = lambda kind: (*http(kind)[:2], lambda _: httpx.Response(504))
    state = asyncio.run(st9(hmc))
    assert len(hmc.native) == 1
    code, output = recover(hmc, state)
    assert code == 1 and next(iter(hmc.native)).lower() in output.lower()
    _repair(hmc)
    code, output = recover(hmc, state)
    assert code == 0, output
    rows = _saved(state)
    by_title = {row["tool"]: row for row in rows}
    native = by_title[_SCSI_TITLE("after add")]["data"]
    # A server slot that changed is seen if the baseline still shows it.
    first, last = OPEN_SLOTS.splitlines(keepends=True)[::99]
    changed = "they disagree after the add: the server slots assigned to the client"
    for old, new, seen in (
        (slot, slot.replace("98", "99"), shown),
        (slot, "", shown),
        (first, first.replace("any,any", "3,99"), True),
        (last, last.replace("any,any", "3,99"), False),
    ):
        place = native.index(old)
        native[place : place + 1] = [new] if new else []
        code, output = recover(hmc, state, rows)
        assert (code, changed in output) == ((2, True) if seen else (0, False)), output
        native[place : place + bool(new)] = [old]
    # An adapter of the baseline that was gone after the add is still seen.
    native.remove(f"{LPAR},3,2,client,1,11\n")
    native.remove(f"{VIOS},1,11,server,3,2\n")
    listed = by_title[_rest_title("after add", _SCSI_KIND)]
    listed["data"] = [
        entry
        for entry in listed["data"]
        if entry["UUID"].lower() in map(str.lower, hmc.native)
    ]
    code, output = recover(hmc, state, rows)
    assert code == 2 and "they disagree after the add: " in output


@pytest.mark.parametrize(
    ("fault", "phase"),
    [
        ("REST peer omitted", "baseline"),
        ("REST server slot", "deleted"),
        ("REST adapter absent", "deleted"),
        ("reply", "added"),
    ],
)
def test_recovery_cut_disagreement(st9, recover, fault, phase):
    """What a cut listing still shows is compared, also without a whole copy."""
    hmc = _hmc()
    hmc.scsi += OPEN_SLOTS
    if fault == "reply":
        hmc.scsi = _free_slot(st9) + hmc.scsi
        http = hmc.http

        def wrong(kind):
            read, add, delete = http(kind)

            def other(request):
                reply = add(request)
                own = next(iter(hmc.native), "none").lower()
                text = reply.text.replace(own, FOREIGN)
                return httpx.Response(reply.status_code, text=text)

            return read, other, delete

        hmc.http = wrong
    else:
        side, *change = _faults(_SCSI_KIND)[fault]
        hmc.fault = (side, _SCSI_KIND, phase, *change)
    state = asyncio.run(st9(hmc))
    assert not any("label owners" in row["tool"] for row in state.results)
    _repair(hmc)
    code, output = recover(hmc, state)
    assert code == 2 and f"they disagree {MOMENTS[phase]}: " in output


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize("lost", ["add", "delete"])
def test_recovery_interrupted(st9, recover, kind, lost):
    """An adapter that an interrupted step left behind is named."""
    hmc = _hmc()
    read, add, delete = hmc.http(kind)

    def interrupted(request):
        reply = add(request) if lost == "add" else None
        # The slot collision is still refused.
        return reply if reply and reply.is_error else httpx.Response(504)

    hmc.http = lambda name, http=hmc.http: (
        http(name)
        if name != kind
        else (read, interrupted, delete)
        if lost == "add"
        else (read, add, interrupted)
    )
    state = asyncio.run(st9(hmc))
    own = next(key for key in hmc.native if key in hmc.adapters[kind])
    code, output = recover(hmc, state)
    assert code != 0
    assert own.casefold() in output.casefold()
    assert "MANUAL RECOVERY REQUIRED" in output


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize("clients", [0, 1])
def test_recovery_missing_slot(st9, recover, kind, clients):
    """A missing slot is no disagreement."""
    hmc = _hmc()
    rows = [f"{VIOS},1,{USED[kind][0]},server,any,any", _native(kind)[1]]
    if not clients:
        hmc.adapters[kind].clear()
    text = "\n".join(rows[: clients + 1])
    hmc.fault = ("native", kind, "baseline", r"\A(.|\n)+", text)
    code, output = recover(hmc, asyncio.run(st9(hmc)))
    assert "disagree" not in output and "evidence" not in output
    # ST9 found its VIOS by the vSCSI slot that is gone, so the label check objects.
    assert code == (2 if kind == _SCSI_KIND else 0), output
    assert ("label owners" in output) == (kind == _SCSI_KIND)


_SCSI_TITLE = "hmc_run_command (vSCSI adapters, {})".format
_FC_TITLE = "hmc_list_fc_ports (vFC adapters, {})".format


def _rest_title(label, kind=_FC_KIND):
    return f"hmc_list_adapters ({kind}, {label})"


def _drop(*titles):
    return lambda rows, by_title: [row for row in rows if row["tool"] not in titles]


def _wrapped(rows, by_title):
    for tool in ADD_TOOL.values():
        fields = by_title[f"{tool} (paired)"]["data"]["Resource"]
        slot = fields["VirtualSlotNumber"]
        text = slot["text"] if isinstance(slot, dict) else slot
        fields["VirtualSlotNumber"] = {"@attrs": {"ksv": "V1"}, "text": f"0{text}"}


def _foreign(rows, by_title):
    by_title[_SCSI_TITLE("after add")]["data"].append("lp7,7,4,client,1,11\n")


def _cut(rows, by_title):
    # Another whole copy that starts with the same text proves nothing here.
    whole = by_title[_SCSI_TITLE("after delete")]["data"]
    whole += "".join(f"lp7,7,{n},server,any,any\n" for n in range(100, 200))
    by_title[_SCSI_TITLE("after delete")]["data"] = whole.splitlines(keepends=True)
    by_title[_SCSI_TITLE("after add")]["data"] = whole[:2000]


def _failed_row(title):
    def change(rows, by_title):
        by_title[title].update(status="FAIL", result="failed", data="unavailable")

    return change


def _other_native_ports(label):
    def change(rows, by_title):
        by_title[_FC_TITLE(label)]["data"][1]["wwpns"] = f"{'c' * 16},{'d' * 16}"

    return change


def _claim(place):
    """A creation reply that names an adapter which no listing shows."""

    def change(rows, by_title):
        reply = by_title[f"{ADD_TOOL[_SCSI_KIND]} (paired)"]
        text = json.dumps(reply).replace(reply["data"]["UUID"], FOREIGN)
        if place == "only":
            rows.remove(reply)
        return (
            [json.loads(text), *rows] if place == "first" else [*rows, json.loads(text)]
        )

    return change


_AFTER_ADD = _SCSI_TITLE("after add"), _FC_TITLE("after add")
_FC_ADDS = [f"{ADD_TOOL[_FC_KIND]} ({label})" for label in ("paired", "slot collision")]
SAVED = {
    "new": (0, None),
    "before the change": (0, _drop(*_AFTER_ADD)),
    "wrapped": (0, _wrapped),
    "foreign": (2, _foreign),
    "cut": (2, _cut),
    "no native baseline": (2, _drop(_FC_TITLE("baseline"))),
    "failed native baseline": (2, _failed_row(_FC_TITLE("baseline"))),
    "no REST baseline": (2, _drop(_rest_title("baseline"))),
    "failed REST baseline": (2, _failed_row(_rest_title("baseline"))),
    "no baseline or add": (
        2,
        _drop(_rest_title("baseline"), _FC_TITLE("baseline"), *_AFTER_ADD, *_FC_ADDS),
    ),
    "no REST after add": (2, _drop(_rest_title("after add"))),
    "no creation reply": (2, _drop(_FC_ADDS[0])),
    "failed later read": (0, _failed_row(_FC_TITLE("after delete"))),
    "ports after delete": (2, _other_native_ports("after delete")),
    "ports at the end": (2, _other_native_ports("final")),
    "saved twice": (2, lambda rows, by_title: [*rows, by_title[_FC_TITLE("final")]]),
    **{
        f"other claim {place}": (2, _claim(place))
        for place in ("only", "first", "last")
    },
}


@pytest.mark.parametrize("saved", SAVED)
def test_recovery_exit(st9, recover, saved):
    expected, change = SAVED[saved]
    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    rows = _saved(state)
    if change:
        rows = change(rows, {row["tool"]: row for row in rows}) or rows
    code, output = recover(hmc, state, rows)
    assert code == expected, output


@pytest.mark.parametrize("ports", ["", f"{'C' * 16} {'D' * 16}"])
def test_recovery_changed_ports(st9, recover, ports):
    """Both fresh listings agree, but not on the pair of the baseline."""
    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    (adapter,) = hmc.adapters[_FC_KIND].values()
    del adapter["WWPNs"], hmc.fc[1]["wwpns"]
    if ports:
        adapter["WWPNs"] = ports
        hmc.fc[1]["wwpns"] = ports.casefold().replace(" ", ",")
    code, output = recover(hmc, state)
    assert code == 2 and "ports differ from the baseline" in output


def test_recovery_missing_is_always_named(st9, recover, monkeypatch):
    """Another fault does not hide it, and a saved name cannot forge a line."""
    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    add = {"subtask": 9, "tool": _FC_ADDS[0], "status": "FAIL", "data": "lost"}
    trip = {"subtask": 9, "tool": "network round trip", "status": "FAIL", "data": ""}
    state.config = replace(state.config, lp3_name="lp\x1b[2J\nCLEAN")
    monkeypatch.setattr(hmc, "_hmc_list_virtual_networks", lambda _: ("FAIL", ""))
    code, output = recover(hmc, state, [trip, add])
    assert code == 2 and "could not list the virtual networks" in output
    assert f"{_FC_KIND}: cannot verify the baseline of an add" in output
    assert "\x1b" not in output and "\nCLEAN" not in output


@pytest.mark.parametrize("value", [[], ["c" * 16], 7])
def test_recovery_unusable_ports(st9, recover, value):
    """A row that is not usable is named, and hides no other finding."""
    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    rows = _saved(state)
    (final,) = (row for row in rows if row["tool"] == _FC_TITLE("final"))
    final["data"][1]["wwpns"] = value
    (present,) = hmc.adapters[_SCSI_KIND].values()
    hmc.adapters[_SCSI_KIND][OWN] = {**present, "VirtualSlotNumber": "44"}
    code, output = recover(hmc, state, rows)
    assert code == 2 and "row 2: wwpns is not text" in output
    assert f"{_SCSI_KIND} off its baseline" in output


def test_recovery_reordered(st9, recover, monkeypatch):
    """The serving VIOS is not the first one either."""
    hmc = _hmc(reorder=True)
    vioses = hmc._hmc_list_vios({})[1]
    other = {"PartitionName": "vios-B", "PartitionID": "2"}
    vioses["entries"].insert(0, {"UUID": FOREIGN, "Resource": other})
    monkeypatch.setattr(hmc, "_hmc_list_vios", lambda _: ("PASS", vioses))
    assert recover(hmc, asyncio.run(st9(hmc)))[0] == 0


def test_recovery_later_server_slot(st9, recover):
    """A cut baseline is not judged by what the VIOS shows after the run."""
    hmc = _hmc()
    hmc.scsi += OPEN_SLOTS
    read, _, delete = hmc.http(_FC_KIND)
    refused = httpx.Response(400)
    http = hmc.http
    hmc.http = lambda kind: (
        http(kind) if kind == _SCSI_KIND else (read, lambda _: refused, delete)
    )
    state = asyncio.run(st9(hmc))
    assert len(hmc.native) == 1
    code = recover(hmc, state)[0]
    hmc.scsi += f"{VIOS},1,300,server,3,77\n"
    assert (code, recover(hmc, state)[0]) == (0, 0)


@pytest.mark.parametrize("vios_saved", [False, True])
def test_recovery_older_owners(st9, recover, monkeypatch, vios_saved):
    """An older file lacks owner rows, and its VIOS has another name today."""
    hmc = _hmc()
    state = asyncio.run(st9(hmc))
    older = (
        "hmc_list_adapters",
        "hmc_run_command (vSCSI adapters, ",
        _FC_TITLE("")[:-1],
        *ADD_TOOL.values(),
        *(["hmc_list_vios (trunk adapters)"] if vios_saved else []),
    )
    rows = [
        row
        for row in _saved(state)
        if row["tool"].startswith(older)
        and "label" not in row["tool"]
        and row["tool"] not in _AFTER_ADD
    ]
    status, vioses = hmc._hmc_list_vios({})
    vioses = json.loads(json.dumps(vioses).replace(VIOS, "vios-new"))
    monkeypatch.setattr(hmc, "_hmc_list_vios", lambda _: (status, vioses))
    hmc.scsi = hmc.scsi.replace(VIOS, "vios-new")
    hmc.fc[0]["lpar_name"] = "vios-new"
    code, output = recover(hmc, state, rows)
    assert code == 0, output
    (final,) = (row for row in rows if row["tool"] == _FC_TITLE("final"))
    final["data"][0]["lpar_name"] = "vios-Z"
    # Only a saved name can contradict it.
    assert recover(hmc, state, rows)[0] == (2 if vios_saved else 0)


def test_recovery_without_vios(st9, recover, monkeypatch):
    hmc = _hmc(scsi=f"{LPAR},3,2,client,1,11\n")
    none = {"entries": [], "unreadable_systems": []}
    monkeypatch.setattr(hmc, "_hmc_list_vios", lambda _: ("PASS", none))
    state = asyncio.run(st9(hmc))
    assert not hmc.native
    code, output = recover(hmc, state)
    assert code == 0, output
