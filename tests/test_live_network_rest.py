"""REST ownership in ST9, including registered reads and independent recovery."""

from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from conftest import mock_system_summaries
from live_connection import offline_hmc_config
from resource_uuid_cases import INVALID_UUIDS, MIXED
from storage.volume_group_fixtures import feed
from test_live_network_arm import (
    ADD_TOOL,
    FOREIGN,
    LPAR,
    LPAR_ID,
    REMOTE_FIELDS,
    STORAGE,
    SYSTEM,
    SYSTEM_ID,
    VIOS,
    VIOS_ID,
    FakeHMC,
    _manual,
    _paired_added,
    _results,
    _run,
    _storage_deletes,
    runner,
)

# test_live_network_arm installs the scripts path before live_test is importable.
# isort: split
from live_test.recovery import network as recovery

pytestmark = pytest.mark.asyncio
UOM = "/rest/api/uom"
FRAME = f"{UOM}/ManagedSystem/{SYSTEM_ID}"
OWNER = f"{UOM}/LogicalPartition/{LPAR_ID}"
PEER = f"{FRAME}/VirtualIOServer/{VIOS_ID}"
PORTS = "C050760000AA0000 c050760000aa0001"


def _entry(kind, identity, fields, parent=UOM):
    return (
        '<entry xmlns="http://www.w3.org/2005/Atom">'
        f'<id>{identity}</id><link rel="SELF" href="{parent}/{kind}/{identity}"/>'
        f'<content><{kind} xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">'
        f"<Metadata><Atom><AtomID>{identity.lower()}</AtomID></Atom></Metadata>"
        f"{fields}</{kind}></content></entry>"
    )


def _partition(kind, identity, name, number):
    return _entry(
        kind,
        identity,
        f"<PartitionName>{name}</PartitionName>"
        f'<PartitionID ksv="V1_2_0">{number}</PartitionID>'
        f"<PartitionUUID>{identity.upper()}</PartitionUUID>"
        f'<AssociatedManagedSystem href="{FRAME}" rel="related"/>'
        f'<SystemName ksv="V1_14_0">{SYSTEM}</SystemName>',
        FRAME,
    )


def _adapter(kind, identity, slot):
    number, remote = REMOTE_FIELDS[kind]
    port = f'<WWPNs ksv="V1_2_0">{PORTS}</WWPNs>' if kind == STORAGE[1] else ""
    return _entry(
        kind,
        identity,
        '<AdapterType ksv="V1_2_0">Client</AdapterType>'
        f"<LocalPartitionID>3</LocalPartitionID><VirtualSlotNumber>{slot}</VirtualSlotNumber>"
        f'<{number} ksv="V1_2_0">1</{number}><{remote}>{11 if kind == STORAGE[0] else 31}</{remote}>'
        f'<ConnectingPartition href="{PEER}" rel="related" ksv="V1_3_0"/>{port}',
        OWNER,
    )


@pytest.fixture
def routes(mock_hmc, monkeypatch):
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    monkeypatch.setattr(
        "hmcpctl.ssh.profiles.run_hmc_command", AsyncMock(return_value="")
    )
    mock_system_summaries(mock_hmc, (SYSTEM_ID, SYSTEM, "operating"))
    system = _entry("ManagedSystem", SYSTEM_ID, f"<SystemName>{SYSTEM}</SystemName>")
    client = _partition("LogicalPartition", LPAR_ID, LPAR, 3)
    server = _partition("VirtualIOServer", VIOS_ID, VIOS, 1)
    mock_hmc.get(FRAME).respond(200, text=system)
    mock_hmc.get(OWNER).respond(200, text=client)
    for kind, row in (("LogicalPartition", client), ("VirtualIOServer", server)):
        path = f"{FRAME}/{kind}"
        mock_hmc.get(path).respond(200, text=feed(path, row))
    return mock_hmc


async def _read(client, tool, **options):
    status, data = await runner.RunState().call(
        client, tool, system_name_or_uuid=SYSTEM, **options
    )
    assert status == "PASS", data
    return data


def _with_baselines(hmc, rows):
    """The rows after the baselines that ST9 always saves before it adds an adapter."""
    titles = [row["tool"] for row in rows]
    baselines = []
    for kind, native, data in (
        (STORAGE[0], "hmc_run_command (vSCSI adapters, baseline)", hmc.scsi),
        (STORAGE[1], "hmc_list_fc_ports (vFC adapters, baseline)", hmc.fc),
    ):
        listing = f"hmc_list_adapters ({kind}, "
        if any(t.startswith((ADD_TOOL[kind], f"{listing}after")) for t in titles):
            baselines.append(_row(native, data))
            if f"{listing}baseline)" not in titles:
                listed = FakeHMC()._hmc_list_adapters({"adapter_type": kind})[1]
                baselines.append(_row(f"{listing}baseline)", listed))
    return [*baselines, *rows]


async def _recover(hmc, rows):
    document = {
        "config": {"system_name": SYSTEM, "lp3_name": LPAR},
        "artifacts": {},
        "results": json.loads(json.dumps(_with_baselines(hmc, rows))),
    }
    inputs = recovery.network_inputs_from_document(document, [9])
    assert inputs is not None

    async def call(tool, **kwargs):
        return hmc.answer(tool, kwargs)

    return await recovery.check_network(call, inputs)


def _row(tool, data):
    return {"subtask": 9, "status": "PASS", "tool": tool, "data": data}


async def test_registered_complete_owners(monkeypatch, routes):
    async with runner.served_client() as client:
        lpars = await _read(client, "hmc_list_lpars")
        vioses = await _read(client, "hmc_list_vios")
    hmc = FakeHMC()
    monkeypatch.setattr(hmc, "_hmc_list_lpars", lambda _: ("PASS", lpars))
    monkeypatch.setattr(hmc, "_hmc_list_vios", lambda _: ("PASS", vioses))
    await _run(monkeypatch, hmc)
    assert all(_paired_added(hmc, kind) for kind in STORAGE)
    assert (
        await _recover(
            hmc,
            [
                _row("hmc_list_lpars (paired owners)", lpars),
                _row("hmc_list_vios (trunk adapters)", vioses),
            ],
        )
        == []
    )


async def test_registered_complete_inventory(monkeypatch, routes):
    bad = "<text>other</text><value>competitor</value>"
    async with runner.served_client() as client:
        for kind, tool in (
            ("LogicalPartition", "hmc_list_lpars"),
            ("VirtualIOServer", "hmc_list_vios"),
        ):
            path = f"{FRAME}/{kind}"
            target = (
                (LPAR_ID, LPAR, 3) if kind == "LogicalPartition" else (VIOS_ID, VIOS, 1)
            )
            peer = _partition(kind, FOREIGN, bad, 9)
            for order in (True, False):
                entries = [_partition(kind, *target), peer]
                routes.get(path).respond(
                    200, text=feed(path, *(entries if order else entries[::-1]))
                )
                data = await _read(client, tool)
                assert len(data["entries"]) == 2
                hmc = FakeHMC()
                with monkeypatch.context() as patch:
                    patch.setattr(hmc, "_" + tool, lambda _, data=data: ("PASS", data))
                    await _run(patch, hmc)
                assert not set(ADD_TOOL.values()).intersection(hmc.mutations())


async def test_registered_probes(monkeypatch, routes):
    async with runner.served_client() as client:
        routes.get(FRAME).respond(
            200,
            text=_entry("ManagedSystem", SYSTEM_ID, "<SystemName>other</SystemName>"),
        )
        system = await _read(client, "hmc_get_system")
        path = f"{FRAME}/LogicalPartition"
        bad = _partition("LogicalPartition", LPAR_ID, LPAR, 3).replace(
            f">{SYSTEM}</SystemName>", ">other</SystemName>"
        )
        routes.get(path).respond(200, text=feed(path, bad))
        partition = await _read(client, "hmc_get_lpar", lpar_name_or_uuid=LPAR)
    assert partition["Resource"]["SystemName"]["text"] == "other"
    for tool, data in (("hmc_get_system", system), ("hmc_get_lpar", partition)):
        hmc = FakeHMC()
        monkeypatch.setattr(hmc, "_" + tool, lambda _, data=data: ("PASS", data))
        await _run(monkeypatch, hmc)
        assert not hmc.mutations()
        with pytest.raises(recovery.StateUnreadable):
            await _recover(hmc, [_row(tool, data)])


def _supply_listing(hmc, kind, data):
    original = hmc._hmc_list_adapters

    def read(kwargs):
        if kwargs["adapter_type"] != kind:
            return original(kwargs)
        added = _storage_deletes(hmc, kind)
        if _paired_added(hmc, kind) and not added:
            return original(kwargs)
        return "PASS", deepcopy(data)

    hmc._hmc_list_adapters = read


@pytest.mark.parametrize("kind", STORAGE)
async def test_registered_lists(monkeypatch, routes, kind):
    path = f"{OWNER}/{kind}"
    options = {"lpar_name_or_uuid": LPAR, "adapter_type": kind}
    existing = _adapter(kind, FOREIGN, 2)
    defect = (
        _adapter(kind, MIXED, 6).replace("Client</AdapterType>", "Server</AdapterType>")
        if kind == STORAGE[0]
        else _adapter(kind, MIXED, 6).replace(
            PORTS, f"<text>{PORTS}</text><other>conflict</other>"
        )
    )
    async with runner.served_client() as client:
        routes.get(path).respond(200, text=feed(path))
        assert await _read(client, "hmc_list_adapters", **options) == []
        routes.get(path).respond(200, text=feed(path, existing))
        valid = await _read(client, "hmc_list_adapters", **options)
        hmc = FakeHMC()
        _supply_listing(hmc, kind, valid)
        assert (
            await _recover(hmc, [_row(f"hmc_list_adapters ({kind}, baseline)", valid)])
            == []
        )
        for entries in ((existing, defect), (defect, existing)):
            routes.get(path).respond(200, text=feed(path, *entries))
            data = await _read(client, "hmc_list_adapters", **options)
            assert (
                len(data) == 2
                and data[0]["paired_identity"]["remote_partition_id"] == 1
            )
            hmc = FakeHMC()
            _supply_listing(hmc, kind, data)
            with monkeypatch.context() as patch:
                await _run(patch, hmc)
            assert ADD_TOOL[kind] not in hmc.mutations()
            with pytest.raises(recovery.StateUnreadable):
                await _recover(
                    hmc, [_row(f"hmc_list_adapters ({kind}, baseline)", data)]
                )


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize("role", ["Client", "Server"])
async def test_registered_creation_reply(monkeypatch, routes, kind, role):
    path = f"{OWNER}/{kind}"
    entry = _adapter(kind, MIXED, 6).replace(
        "Client</AdapterType>", f"{role}</AdapterType>"
    )
    async with runner.served_client() as client:
        routes.put(path).respond(200, text=entry)
        response = await _read(
            client,
            ADD_TOOL[kind],
            lpar_name_or_uuid=LPAR,
            vios_partition_id=1,
            vios_slot=11 if kind == STORAGE[0] else 31,
        )
    await _exercise_add(monkeypatch, kind, response, valid=role == "Client")


async def _exercise_add(monkeypatch, kind, response, *, valid):
    hmc = FakeHMC()
    original = getattr(hmc, "_" + ADD_TOOL[kind])

    def add(kwargs):
        if kwargs["slot_number"] is not None:
            return original(kwargs)
        number, slot = REMOTE_FIELDS[kind]
        fields = {
            "VirtualSlotNumber": "6",
            number: "1",
            slot: "11" if kind == STORAGE[0] else "31",
            "LocalPartitionID": "3",
            "ConnectingPartition": {"href": PEER},
        }
        if kind == STORAGE[1]:
            fields["WWPNs"] = PORTS
        hmc.adapters[kind][MIXED.upper()] = fields
        hmc.show(kind, MIXED.upper(), fields)
        return "PASS", response

    monkeypatch.setattr(hmc, "_" + ADD_TOOL[kind], add)
    state = await _run(monkeypatch, hmc)
    assert _paired_added(hmc, kind)
    assert _storage_deletes(hmc, kind) == ([MIXED.upper()] if valid else [])
    assert bool(_manual(state)) is not valid


def _client(kind):
    number, slot = REMOTE_FIELDS[kind]
    paired = {
        "remote_partition_id": 1,
        "remote_slot": 11 if kind == STORAGE[0] else 31,
        "remote_vios_uuid": VIOS_ID.upper(),
    }
    fields = {
        "VirtualSlotNumber": "6",
        number: "1",
        slot: str(paired["remote_slot"]),
        "ConnectingPartition": {"href": PEER},
        "LocalPartitionID": "3",
        "AdapterType": {"@attrs": {"ksv": "V1_3_0"}, "text": "Client"},
    }
    if kind == STORAGE[1]:
        paired["wwpns"] = PORTS.lower().split()
        fields["WWPNs"] = PORTS
    return {
        "UUID": MIXED,
        "ResourceType": kind,
        "Resource": fields,
        "paired_identity": paired,
    }


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "role",
        "ambiguous",
        "wrong parent",
        "wrong system",
        "link",
        "id",
        "projection",
    ],
)
async def test_add_needs_one_owner(monkeypatch, kind, fault):
    row = _client(kind)
    fields = row["Resource"]
    if fault == "role":
        fields["AdapterType"] = "Server"
    elif fault == "ambiguous":
        fields["AdapterType"]["other"] = "Server"
    elif fault == "wrong parent":
        row["link"] = f"{UOM}/LogicalPartition/{FOREIGN}/{kind}/{MIXED}"
    elif fault == "wrong system":
        fields["ConnectingPartition"]["href"] = PEER.replace(SYSTEM_ID, FOREIGN)
    elif fault == "link":
        fields["ConnectingPartition"]["href"] = f"{FRAME}/LogicalPartition/{LPAR_ID}"
    elif fault == "id":
        fields["Metadata"] = {"Atom": {"AtomID": FOREIGN}}
    elif fault == "projection":
        row["paired_identity"] = None
    await _exercise_add(monkeypatch, kind, row, valid=not fault)


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("remote_partition_id", True),
        ("remote_slot", 77),
        ("remote_vios_uuid", FOREIGN),
        ("wwpns", list(reversed(PORTS.split()))),
    ],
)
async def test_conflicting_creation_projection(monkeypatch, kind, key, value):
    row = _client(kind)
    row["paired_identity"][key] = value
    await _exercise_add(monkeypatch, kind, row, valid=False)


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    "phase", ["baseline", "after add", "creation", "collision", "current"]
)
async def test_recovery_withholds_clean_for_each_supplied_conflict(kind, phase):
    row = _client(kind)
    bad = deepcopy(row)
    bad["Resource"]["AdapterType"] = "Server"
    hmc = FakeHMC()
    _supply_listing(hmc, kind, [bad if phase == "current" else row])
    baseline = [bad if phase == "baseline" else row]
    rows = [_row(f"hmc_list_adapters ({kind}, baseline)", baseline)]
    if phase == "creation":
        rows.append(_row(f"{ADD_TOOL[kind]} (paired)", bad))
    if phase == "collision":
        rows.append(_row(f"{ADD_TOOL[kind]} (slot collision)", bad))
    if phase == "after add":
        rows.append(_row(f"hmc_list_adapters ({kind}, after add)", [bad]))
    with pytest.raises(recovery.StateUnreadable):
        await _recover(hmc, rows)


@pytest.mark.parametrize("tool", ["hmc_list_lpars", "hmc_list_vios"])
@pytest.mark.parametrize(
    "fault",
    ["duplicate", "foreign", "ambiguous", "role", "id", "name", "type", "bad envelope"],
)
async def test_complete_owner_feeds(monkeypatch, tool, fault):
    hmc = FakeHMC()
    data = getattr(hmc, "_" + tool)({})[1]
    row = data["entries"][0]
    resource = row["Resource"]
    if fault == "duplicate":
        data["entries"].append(deepcopy(row))
    elif fault == "foreign":
        resource["AssociatedManagedSystem"] = {"href": f"{UOM}/ManagedSystem/{FOREIGN}"}
    elif fault == "ambiguous":
        resource["PartitionName"] = {
            "text": resource["PartitionName"],
            "other": "another",
        }
    elif fault == "role":
        row["ResourceType"] = "ManagedSystem"
    elif fault == "id":
        resource["PartitionUUID"] = FOREIGN
    elif fault == "name":
        resource["SystemName"] = SYSTEM.upper()
    elif fault == "type":
        resource["PartitionType"] = (
            "AIX/Linux" if tool == "hmc_list_vios" else "Virtual IO Server"
        )
    else:
        assert fault == "bad envelope"
        data["unreadable_systems"] = ["other"]
    monkeypatch.setattr(hmc, "_" + tool, lambda _, data=data: ("PASS", data))
    await _run(monkeypatch, hmc)
    assert not set(ADD_TOOL.values()).intersection(hmc.mutations())
    with pytest.raises(recovery.StateUnreadable):
        await _recover(hmc, [_row(f"hmc_list_adapters ({STORAGE[1]}, baseline)", [])])


@pytest.mark.parametrize("identity", INVALID_UUIDS)
async def test_invalid_supplied_parent(monkeypatch, identity):
    hmc = FakeHMC()
    data = {"UUID": LPAR_ID, "Resource": {"PartitionUUID": identity}}
    monkeypatch.setattr(hmc, "_hmc_get_lpar", lambda _, data=data: ("PASS", data))
    await _run(monkeypatch, hmc)
    assert not hmc.mutations()


async def test_equivalent_uuid_case_across_reads(monkeypatch):
    hmc = FakeHMC()
    read = hmc._hmc_list_adapters
    kind = STORAGE[0]
    calls = 0

    def vary(kwargs):
        nonlocal calls
        status, data = read(kwargs)
        if kwargs["adapter_type"] == kind:
            calls += 1
            if calls > 1:
                data[0]["UUID"] = data[0]["UUID"].lower()
        return status, data

    hmc._hmc_list_adapters = vary
    state = await _run(monkeypatch, hmc)
    assert _results(state)["adapter.add_vscsi"] == "passed"
    assert not [row for row in state.results if row["status"] == "FAIL"]
    baseline = read({"adapter_type": kind})[1]
    assert (
        await _recover(hmc, [_row(f"hmc_list_adapters ({kind}, baseline)", baseline)])
        == []
    )


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    "fault", ["peer", "crossed number", "alias", "alternate", "client", "reuse"]
)
async def test_unselected_adapter_ownership(monkeypatch, kind, fault):
    row = _client(kind)
    fields = row["Resource"]
    if fault == "peer":
        fields["ConnectingPartition"]["href"] = f"{FRAME}/VirtualIOServer/{FOREIGN}"
        row["paired_identity"]["remote_vios_uuid"] = FOREIGN
    elif fault == "crossed number":
        fields[REMOTE_FIELDS[kind][0]] = "9"
        row["paired_identity"]["remote_partition_id"] = 9
    elif fault == "alias":
        row["uuid"] = FOREIGN
    elif fault == "alternate":
        other = STORAGE[1] if kind == STORAGE[0] else STORAGE[0]
        fields[REMOTE_FIELDS[other][0]] = "9"
    elif fault == "client":
        row["link"] = f"{FRAME}/LogicalPartition/{FOREIGN}/{kind}/{MIXED}"
    elif fault == "reuse":
        row["UUID"] = VIOS_ID
    await _unselected_conflict(monkeypatch, kind, row)


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("ConnectingPartition", {"href": PEER, "other": FOREIGN}),
        ("ConnectingPartition", {"href": "https://[" + PEER}),
        ("ConnectingPartition", {"href": f"{FRAME}/LogicalPartition/{LPAR_ID}{PEER}"}),
        ("ConnectingPartition", {"href": PEER, "ksv": ["V1_3_0", "V1_4_0"]}),
        ("AdapterType", {"text": "Client", "@attrs": {"ksv": ["Client"]}}),
        ("AdapterType", {"text": "Client", "@attrs": {"text": "Server"}}),
        ("SystemName", SYSTEM + " "),
    ],
)
async def test_unselected_adapter_fields(monkeypatch, kind, field, value):
    row = _client(kind)
    row["Resource"][field] = value
    await _unselected_conflict(monkeypatch, kind, row)


async def _unselected_conflict(monkeypatch, kind, row):
    data = [row, {"UUID": FOREIGN, "Resource": {"VirtualSlotNumber": "2"}}]
    hmc = FakeHMC()
    _supply_listing(hmc, kind, data)
    await _run(monkeypatch, hmc)
    assert ADD_TOOL[kind] not in hmc.mutations()
    with pytest.raises(recovery.StateUnreadable):
        await _recover(hmc, [_row(f"hmc_list_adapters ({kind}, baseline)", data)])


@pytest.mark.parametrize(
    "ports",
    [
        None,
        "bad",
        PORTS.split()[0],
        "0" * 16 + " " + "0" * 16,
        [PORTS],
        {"text": PORTS, "alternate": "bad"},
    ],
)
async def test_raw_port_conflict_not_optional(monkeypatch, ports):
    kind = STORAGE[1]
    row = _client(kind)
    row["Resource"]["WWPNs"] = ports
    row["paired_identity"]["wwpns"] = None
    await _exercise_add(monkeypatch, kind, row, valid=False)


@pytest.mark.parametrize(
    "label", ["hmc_list_lpars (paired owners)", "hmc_list_vios (trunk adapters)"]
)
async def test_saved_unreadable_inventory_cannot_give_clean_recovery(label):
    hmc = FakeHMC()
    failure = {**_row(label, "HTTP 500"), "status": "FAIL"}
    with pytest.raises(recovery.StateUnreadable):
        await _recover(
            hmc, [failure, _row(f"hmc_list_adapters ({STORAGE[1]}, baseline)", [])]
        )


@pytest.mark.parametrize("kind", STORAGE)
async def test_recorded_refusal_is_not_a_creation_reply(kind):
    hmc = FakeHMC()
    refused = {
        **_row(f"{ADD_TOOL[kind]} (slot collision)", "device refused"),
        "note": "device refused probe",
    }
    fresh = hmc._hmc_list_adapters({"adapter_type": kind})[1]
    assert (
        await _recover(
            hmc, [refused, _row(f"hmc_list_adapters ({kind}, baseline)", fresh)]
        )
        == []
    )


@pytest.mark.parametrize("uuid", [FOREIGN, SYSTEM_ID])
async def test_registered_system_uuid(monkeypatch, routes, uuid):
    system = _entry(
        "ManagedSystem", SYSTEM_ID, f'<SystemUUID ksv="V1_2_0">{uuid}</SystemUUID>'
    )
    async with runner.served_client() as client:
        routes.get(FRAME).respond(200, text=system)
        data = await _read(client, "hmc_get_system")
    hmc = FakeHMC()
    monkeypatch.setattr(hmc, "_hmc_get_system", lambda _: ("PASS", data))
    await _run(monkeypatch, hmc)
    saved = [_row("hmc_get_system", data)]
    if uuid == SYSTEM_ID:
        assert all(_paired_added(hmc, kind) for kind in STORAGE)
        assert await _recover(hmc, saved) == []
    else:
        assert not hmc.mutations()
        with pytest.raises(recovery.StateUnreadable):
            await _recover(FakeHMC(), saved)
        with pytest.raises(recovery.StateUnreadable):
            await _recover(
                hmc, [_row(f"hmc_list_adapters ({STORAGE[0]}, baseline)", [])]
            )


_METADATA = f"<Atom><AtomID>{MIXED.lower()}</AtomID></Atom>"


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    ("original", "replacement", "valid"),
    [
        (
            "</Metadata>",
            f'</Metadata><AdapterUUID ksv="V1_2_0">{MIXED.upper()}</AdapterUUID>',
            True,
        ),
        (
            "</Metadata>",
            f'</Metadata><AdapterUUID ksv="V1_2_0">{FOREIGN}</AdapterUUID>',
            False,
        ),
        (
            "</Metadata>",
            f"</Metadata><ManagedSystemUUID>{FOREIGN}</ManagedSystemUUID>",
            False,
        ),
        (
            "</Metadata>",
            "</Metadata><ResourceType>VirtualIOServer</ResourceType>",
            False,
        ),
        ("</Metadata>", f'</Metadata><uuid ksv="V1_2_0">{FOREIGN}</uuid>', False),
        ("</Metadata>", f'</Metadata><uuid ksv="V1_2_0">{MIXED.upper()}</uuid>', True),
        ("</Metadata>", f"</Metadata><PartitionUUID>{FOREIGN}</PartitionUUID>", False),
        (
            "</Metadata>",
            f'</Metadata><PartitionUUID ksv="V1_2_0">{LPAR_ID}</PartitionUUID>',
            True,
        ),
        ("</Metadata>", f"</Metadata><AtomID>{FOREIGN}</AtomID>", False),
        ("</Metadata>", "</Metadata><PortVLANID>1</PortVLANID>", False),
        (
            "</Metadata>",
            "</Metadata><PortVLANID>1</PortVLANID><PortVLANID>3</PortVLANID>",
            False,
        ),
        ("</Metadata>", f"</Metadata><Atom><AtomID>{FOREIGN}</AtomID></Atom>", False),
        ("<AdapterType ", '<AdapterType AdapterType="Server" ', False),
        ("<Atom>", f'<Atom AtomID="{FOREIGN}">', False),
        (_METADATA, f'<Atom ksv="V1_2_0">{FOREIGN}</Atom>', False),
        (_METADATA, f'<Atom AtomID="{FOREIGN}"/>', False),
        (_METADATA, "<Atom/>", True),
        ("<Metadata>", f'<Metadata AdapterUUID="{FOREIGN}">', False),
        ("<AdapterType ", '<AdapterType ksv2="meta" ', True),
    ],
)
async def test_registered_adapter_identity_and_metadata(
    monkeypatch, routes, kind, original, replacement, valid
):
    path = f"{OWNER}/{kind}"
    wire = _adapter(kind, MIXED, 6)
    assert wire.count(original) == 1
    entry = wire.replace(original, replacement)
    options = {"lpar_name_or_uuid": LPAR}
    async with runner.served_client() as client:
        routes.put(path).respond(200, text=entry)
        routes.get(path).respond(200, text=feed(path, entry))
        listed = await _read(client, "hmc_list_adapters", **options, adapter_type=kind)
        created = await _read(
            client,
            ADD_TOOL[kind],
            **options,
            vios_partition_id=1,
            vios_slot=11 if kind == STORAGE[0] else 31,
        )
    with monkeypatch.context() as patch:
        await _exercise_add(patch, kind, created, valid=valid)
    hmc = FakeHMC()
    _supply_listing(hmc, kind, listed)
    baseline = _row(f"hmc_list_adapters ({kind}, baseline)", listed)
    add = _row(f"{ADD_TOOL[kind]} (paired)", created)
    if valid:
        server = "11" if kind == STORAGE[0] else "31"
        lines = f"{VIOS},1,{server},server,3,6\n{LPAR},3,6,client,1,{server}\n"
        hmc.scsi = lines if kind == STORAGE[0] else hmc.scsi
        hmc.fc = recovery.network._csv_rows(lines, recovery.network._SCSI_FIELDS)
        assert await _recover(hmc, [baseline, add]) == []
    else:
        with monkeypatch.context() as patch:
            await _run(patch, hmc)
        assert ADD_TOOL[kind] not in hmc.mutations()
        with pytest.raises(recovery.StateUnreadable):
            await _recover(FakeHMC(), [baseline])
        with pytest.raises(recovery.StateUnreadable):
            await _recover(hmc, [_row(f"hmc_list_adapters ({kind}, baseline)", [])])
        with pytest.raises(recovery.StateUnreadable):
            await _recover(FakeHMC(), [add])


@pytest.mark.parametrize("kind", STORAGE)
async def test_flattened_add_cannot_prove_ownership(monkeypatch, kind):
    reply = _client(kind)
    reply.update(reply.pop("Resource"))
    del reply["paired_identity"]
    await _exercise_add(monkeypatch, kind, reply, valid=False)
    with pytest.raises(recovery.StateUnreadable):
        await _recover(FakeHMC(), [_row(f"{ADD_TOOL[kind]} (paired)", reply)])


@pytest.mark.parametrize("fault", ["null", "missing", "config", "dispatch", "name"])
async def test_conflicting_probe_in_bad_document(fault):
    document = {
        "config": {"system_name": SYSTEM, "lp3_name": LPAR},
        "artifacts": {},
        "results": [
            _row(
                "hmc_get_system",
                {"UUID": SYSTEM_ID, "Resource": {"SystemName": "other"}},
            )
        ],
    }
    if fault == "null":
        document["artifacts"] = None
    elif fault == "missing":
        del document["artifacts"]
    elif fault == "config":
        document["config"] = None
    elif fault == "name":
        document["config"]["system_name"] = False
    inputs = recovery.network_inputs_from_document(
        document, [2] if fault == "dispatch" else [2, 9]
    )
    assert inputs is not None
    call = AsyncMock(side_effect=AssertionError("unexpected device read"))
    with pytest.raises(recovery.StateUnreadable):
        await recovery.check_network(call, inputs)
    call.assert_not_awaited()


@pytest.mark.parametrize("unreadable", ["saved", "current"])
async def test_unreadable_owner_keeps_independent_drift(unreadable):
    hmc = FakeHMC()
    kind = "ClientNetworkAdapter"
    original = hmc._hmc_list_adapters({"adapter_type": kind})[1]
    hmc.adapters[kind][FOREIGN] = {"VirtualSlotNumber": "5"}
    hmc.groups.add("hmcl-remaining")
    rows = [
        _row(f"hmc_list_adapters ({kind}, baseline)", original),
        _row(f"hmc_list_adapters ({STORAGE[0]}, baseline)", []),
    ]
    if unreadable == "saved":
        rows.append(
            _row(
                "hmc_list_lpars (paired owners)",
                {"entries": [], "unreadable_systems": []},
            )
        )
    else:
        hmc.vios_status = "FAIL"
    with pytest.raises(recovery.StateUnreadable, match="REST ownership") as caught:
        await _recover(hmc, rows)
    assert [f.what for f in caught.value.findings] == [
        "ClientNetworkAdapter off its baseline",
        "vFC group label left",
    ]


def _complete_observation(kind):
    hmc = FakeHMC()
    if kind in STORAGE:
        entry = _client(kind)
        entry["Resource"].update(PartitionUUID=LPAR_ID, AdapterUUID=MIXED)
        row = _row(f"hmc_list_adapters ({kind}, after add)", [entry])
    elif kind == "ManagedSystem":
        entry = {"UUID": SYSTEM_ID, "Resource": {}}
        row = _row("hmc_get_system", entry)
    elif kind == "LogicalPartition":
        listing = hmc._hmc_list_lpars({})[1]
        entry = listing["entries"][0]
        entry["Resource"].update(
            PartitionUUID=LPAR_ID,
            PartitionState="not activated",
            PartitionType="AIX/Linux",
        )
        row = _row("hmc_list_lpars (paired owners)", listing)
    else:
        listing = hmc._hmc_list_vios({})[1]
        entry = listing["entries"][0]
        entry["Resource"].pop("TrunkAdapters", None)
        entry["Resource"].update(
            PartitionUUID=VIOS_ID,
            PartitionState="running",
            PartitionType="Virtual IO Server",
        )
        row = _row("hmc_list_vios (trunk adapters)", listing)
    identity = entry["UUID"]
    entry["link"] = f"{UOM}/{kind}/{identity}"
    resource = entry["Resource"]
    resource["Metadata"] = {"Atom": {"AtomID": identity}}
    for target in (entry, resource):
        target.update(
            UUID=identity,
            uuid=identity.lower(),
            ResourceType=kind,
            SystemName=SYSTEM,
            SystemUUID=SYSTEM_ID,
            ManagedSystemUUID=SYSTEM_ID,
            AssociatedManagedSystem={"href": FRAME},
        )
    return row, entry


_ROLES = ("ManagedSystem", "LogicalPartition", "VirtualIOServer", *STORAGE)


def _positions(entry):
    fields = entry["Resource"]
    metadata = fields["Metadata"]
    return [entry, fields, metadata, metadata["Atom"]]


def _known_claims():
    claims = {"text", "href", "value", "PortVLANID"}
    for kind in _ROLES:
        _, entry = _complete_observation(kind)
        for position in _positions(entry):
            claims.update(position)
        claims.update(entry.get("paired_identity", {}))
    return claims


@pytest.mark.parametrize("kind", _ROLES)
async def test_ownership_positions(kind):
    row, entry = _complete_observation(kind)
    positions = _positions(entry)
    if kind in STORAGE:
        positions.append(entry["paired_identity"])
    if kind in ("LogicalPartition", "VirtualIOServer"):
        positions.append(row["data"])
    assert await _recover(FakeHMC(), [row]) == []
    claims = _known_claims()
    for position in positions:
        for key in sorted(claims - position.keys()):
            position[key] = FOREIGN
            with pytest.raises(recovery.StateUnreadable):
                await _recover(FakeHMC(), [row])
            del position[key]


@pytest.mark.parametrize("kind", _ROLES)
async def test_ownership_attributes(kind):
    row, entry = _complete_observation(kind)
    positions = _positions(entry)
    if kind in ("LogicalPartition", "VirtualIOServer"):
        positions.append(row["data"])
    for position in positions:
        position["@attrs"] = {"ksv": "V1_2_0"}
        assert await _recover(FakeHMC(), [row]) == []
        for key in sorted(_known_claims()):
            position["@attrs"] = {key: FOREIGN}
            with pytest.raises(recovery.StateUnreadable):
                await _recover(FakeHMC(), [row])
        del position["@attrs"]


@pytest.mark.parametrize("kind", STORAGE)
async def test_sparse_owner_controls(kind):
    baseline = [{"UUID": MIXED, "Resource": {"VirtualSlotNumber": "7"}}]
    hmc = FakeHMC()
    _supply_listing(hmc, kind, baseline)
    rows = [
        _row("hmc_get_system", {"UUID": SYSTEM_ID}),
        _row("hmc_get_lpar", {"UUID": LPAR_ID}),
        _row(f"hmc_list_adapters ({kind}, baseline)", baseline),
    ]
    assert await _recover(hmc, rows) == []


@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize("fault", ["add", "later", "baseline", "current"])
async def test_each_adapter_retains_independent_residue(kind, fault):
    hmc = FakeHMC()
    rows = []
    bad = _client(kind)
    bad["Resource"]["AdapterType"] = "Server"
    for adapter in STORAGE:
        original = hmc._hmc_list_adapters({"adapter_type": adapter})[1]
        if fault == "baseline" and kind == adapter:
            original = [bad]
        rows.append(_row(f"hmc_list_adapters ({adapter}, baseline)", original))
        hmc.adapters[adapter][MIXED] = {"VirtualSlotNumber": "9"}
    if fault == "add":
        rows.append(_row(f"{ADD_TOOL[kind]} (paired)", bad))
    elif fault == "later":
        rows.append(_row(f"hmc_list_adapters ({kind}, after add)", [bad]))
    elif fault == "current":
        _supply_listing(hmc, kind, [bad])
    with pytest.raises(recovery.StateUnreadable, match="REST ownership") as caught:
        await _recover(hmc, rows)
    assert {f.what for f in caught.value.findings} == {
        f"{adapter} off its baseline"
        for adapter in STORAGE
        if adapter != kind or fault in ("add", "later")
    }
    assert not hmc.mutations()


@pytest.mark.parametrize("kind", ["LogicalPartition", "VirtualIOServer"])
async def test_unselected_partition_state(kind):
    row, _ = _complete_observation(kind)
    fields = {"PartitionName": "other", "PartitionID": "5", "PartitionState": "running"}
    row["data"]["entries"].append({"UUID": FOREIGN, "Resource": fields})
    assert await _recover(FakeHMC(), [row]) == []
    fields["PartitionState"] = ["running", "not activated"]
    with pytest.raises(recovery.StateUnreadable):
        await _recover(FakeHMC(), [row])


async def test_unreadable_sibling_does_not_hide_paired_residue():
    hmc = FakeHMC()
    rows = [_row("hmc_list_adapters (ClientNetworkAdapter, baseline)", "bad")]
    for kind in STORAGE:
        rows.append(_row(f"hmc_list_adapters ({kind}, baseline)", []))
        hmc.adapters[kind][MIXED] = {"VirtualSlotNumber": "9"}
    with pytest.raises(recovery.StateUnreadable) as caught:
        await _recover(hmc, rows)
    assert {f.what for f in caught.value.findings} == {
        f"{kind} off its baseline" for kind in STORAGE
    }
