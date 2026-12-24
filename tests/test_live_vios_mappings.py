"""The private read of every disk mapping on one VIOS, from raw HMC replies."""

import sys
from copy import deepcopy
from pathlib import Path

import pytest
from conftest import assert_no_mutating_requests, live_fixture
from defusedxml import ElementTree as DET
from live_connection import offline_hmc_config
from storage.volume_group_fixtures import SYSTEM, VIOS, optical_inventory, serialized

from hmcpctl.errors import HMCError

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from live_test import network_mappings

CLIENT = "00000004-abcd-4ef0-8abc-000000000004"
SECOND = "00000006-abcd-4ef0-8abc-000000000006"
THIRD = "00000007-abcd-4ef0-8abc-000000000007"
DETAIL = f"/rest/api/uom/VirtualIOServer/{VIOS}?group=ViosSCSIMapping"
DISK = "dev-369/dev-256"


class Reply:
    """An editable reply: a disk (client 1), then optical rows for clients 2 and 3."""

    def __init__(self):
        self.root = DET.fromstring(optical_inventory(VIOS, SECOND, THIRD))
        self.node = self.root.find(".//{*}VirtualIOServer")
        self.group = self.node.find("{*}VirtualSCSIMappings")
        self.disk, self.second, self.third = self.group.findall("{*}VirtualSCSIMapping")

    def add(self, row):
        self.group.append(deepcopy(row))
        return self.group[-1]


def put(row, path, value):
    row.find(path).text = value


def drop(row, *paths):
    for path in paths:
        parent, _, _ = path.rpartition("/")
        owner = row.find(parent) if parent else row
        owner.remove(row.find(path))


def retag(element, name):
    element.tag = element.tag.rpartition("}")[0] + "}" + name


def slots(row, *, server=None, client=None):
    for value, near, far in (
        (server, "Server", "Client"),
        (client, "Client", "Server"),
    ):
        if value:
            put(row, f"{{*}}{near}Adapter/{{*}}VirtualSlotNumber", value)
            put(row, f"{{*}}{far}Adapter/{{*}}RemoteSlotNumber", value)


def no_client_slot(row):
    drop(row, "{*}ClientAdapter/{*}VirtualSlotNumber")
    drop(row, "{*}ServerAdapter/{*}RemoteSlotNumber")


def no_client_number(row):
    drop(row, "{*}ClientAdapter/{*}LocalPartitionID")
    drop(row, "{*}ServerAdapter/{*}RemoteLogicalPartitionID")


def empty_drive(row):
    drop(row, "{*}Storage", "{*}ServerAdapter/{*}BackingDeviceName")


def adapter_only(reply, *, server, client):
    """An adapter with no mapping that names partition 1 by number alone."""
    row = reply.add(reply.disk)
    slots(row, server=server, client=client)
    put(row, "{*}ServerAdapter/{*}AdapterName", "vhost9")
    put(row, "{*}ServerAdapter/{*}UniqueDeviceID", "server-9")
    empty_drive(row)
    drop(row, "{*}AssociatedLogicalPartition", "{*}ClientAdapter", "{*}TargetDevice")


def pool(row, name="pool_lu"):
    unit = row.find("{*}Storage/{*}VirtualDisk")
    retag(unit.find("{*}DiskName"), "UnitName")
    retag(unit, "LogicalUnit")
    retag(
        row.find("{*}TargetDevice/*"), "SharedStoragePoolLogicalUnitVirtualTargetDevice"
    )
    put(row, "{*}Storage/*/{*}UnitName", name)
    put(row, "{*}ServerAdapter/{*}BackingDeviceName", name.strip())


def masked_pool(row):
    """A second field holds the unpadded name."""
    pool(row, " pool_lu")
    put(row, "{*}Storage/*/{*}DiskLabel", "pool_lu")


def physical(row, name):
    unit = row.find("{*}Storage/{*}VirtualDisk")
    retag(unit.find("{*}DiskName"), "VolumeName")
    retag(unit, "PhysicalVolume")
    retag(row.find("{*}TargetDevice/*"), "PhysicalVolumeVirtualTargetDevice")
    put(row, "{*}Storage/*/{*}VolumeName", name)
    put(row, "{*}ServerAdapter/{*}BackingDeviceName", name.strip())


def tape(row):
    unit = row.find("{*}Storage/{*}VirtualDisk")
    retag(unit.find("{*}DiskName"), "TapeName")
    retag(unit, "VirtualTape")


def shared_client(reply, slot):
    """Only the disk row, which has no client slot, links client 1 to its number."""
    adapter_only(reply, server="9", client=slot)
    no_client_slot(reply.disk)
    link = reply.disk.find("{*}AssociatedLogicalPartition").get("href")
    reply.second.find("{*}AssociatedLogicalPartition").set("href", link)
    slots(reply.second, client="7")
    no_client_number(reply.second)


async def read(monkeypatch, mock_hmc, body, **reply):
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    route = mock_hmc.get(DETAIL).respond(**{"status_code": 200, "text": body} | reply)
    try:
        return await network_mappings.read_all(SYSTEM, VIOS, 100)
    finally:
        assert route.call_count == 1
        assert [c.request.method for c in mock_hmc.calls].count("GET") == 1
        assert_no_mutating_requests(mock_hmc)


@pytest.mark.asyncio
async def test_each_mapping_carries_its_identity_backing_target_and_slots(
    monkeypatch, mock_hmc
):
    reply = Reply()
    pool(reply.disk)
    empty_drive(reply.third)
    no_client_slot(reply.second)
    adapter_only(reply, server="9", client="9")
    result = await read(monkeypatch, mock_hmc, serialized(reply.root))
    fields = ("client", "kind", "name", "device", "server_slot", "client_slot")
    assert {
        key: tuple(row[field] for field in fields)
        for key, row in result.pop("mappings").items()
    } == {
        DISK: (CLIENT, "LogicalUnit", "pool_lu", "dev-256", "3", "2"),
        "vhost0/vtopt0": (
            SECOND,
            "VirtualOpticalMedia",
            "aix72.iso",
            "vtopt0",
            "4",
            None,
        ),
        "vhost1/vtopt1": (THIRD, "empty optical", "", "vtopt1", "5", "2"),
    }
    assert result == {
        "system": SYSTEM,
        "server": VIOS,
        "server_id": 100,
        "unmapped": ["vhost9"],
    }


def second_target(reply):
    row = reply.add(reply.second)
    put(row, "{*}TargetDevice/*/{*}TargetName", "vtopt9")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("edit", "count"),
    [
        pytest.param(lambda r: r.group.clear(), 0, id="empty inventory"),
        pytest.param(second_target, 4, id="several targets on one adapter"),
        pytest.param(lambda r: shared_client(r, "8"), 3, id="distinct client slots"),
        pytest.param(lambda r: r.group.remove(r.disk), 2, id="other clients only"),
    ],
)
async def test_valid_inventories_are_accepted(monkeypatch, mock_hmc, edit, count):
    reply = Reply()
    edit(reply)
    result = await read(monkeypatch, mock_hmc, serialized(reply.root))
    assert len(result["mappings"]) == count


ADAPTER = "{*}ServerAdapter/{*}AdapterName"
TARGET = "{*}TargetDevice/*/{*}TargetName"
SERVER_NUMBER = "{*}ServerAdapter/{*}RemoteLogicalPartitionID"
CLIENT_LINK = "{*}AssociatedLogicalPartition"


def relink(element, uuid):
    element.set("href", element.get("href").rpartition("/")[0] + "/" + uuid)


FAULTS = {
    "missing adapter name": (lambda r: drop(r.disk, ADAPTER), "AdapterName"),
    "missing target name": (lambda r: drop(r.disk, TARGET), "TargetName"),
    "slash in target name": (lambda r: put(r.disk, TARGET, "a/b"), "target identity"),
    "slash in adapter name": (
        lambda r: put(r.disk, ADAPTER, "a/b"),
        "target identity",
    ),
    "duplicate mapping ID": (lambda r: r.add(r.disk), "Duplicate inventory"),
    "target on two adapters": (
        lambda r: put(r.third, TARGET, "vtopt0"),
        "Duplicate inventory",
    ),
    "adapter with two clients": (
        lambda r: put(r.third, ADAPTER, "vhost0"),
        "Contradictory",
    ),
    "shared server slot": (lambda r: slots(r.third, server="4"), "Contradictory"),
    "slot taken by an unmapped adapter": (
        lambda r: adapter_only(r, server="3", client="9"),
        "Contradictory",
    ),
    "slot ends disagree": (
        lambda r: put(r.disk, "{*}ServerAdapter/{*}RemoteSlotNumber", "9"),
        "Conflicting adapter",
    ),
    "shared client slot": (lambda r: shared_client(r, "7"), "Contradictory"),
    "client without a number": (
        lambda r: no_client_number(r.disk),
        "Missing mapping client number",
    ),
    "one number for two clients": (
        lambda r: (
            put(r.third, SERVER_NUMBER, "2"),
            put(r.third, "{*}ClientAdapter/{*}LocalPartitionID", "2"),
        ),
        "Contradictory",
    ),
    "no client": (lambda r: drop(r.disk, CLIENT_LINK), "AssociatedLogicalPartition"),
    "VIOS as its own client": (
        lambda r: relink(r.disk.find(CLIENT_LINK), VIOS),
        "conflicting mapping client",
    ),
    "unknown backing": (lambda r: tape(r.disk), "unidentified backing"),
    "backing names disagree": (
        lambda r: put(r.disk, "{*}Storage/*/{*}DiskName", "other"),
        "conflicting backing",
    ),
    "storage missing": (lambda r: drop(r.disk, "{*}Storage"), "ambiguous backing"),
    "disk target with no backing": (
        lambda r: empty_drive(r.disk),
        "ambiguous backing",
    ),
    "linked backing": (
        lambda r: r.disk.find("{*}Storage/*").set("href", "/elsewhere"),
        "linked backing",
    ),
    "padded pool name": (lambda r: pool(r.disk, " pool_lu"), "Inexact"),
    "padded volume name": (lambda r: physical(r.disk, " hdisk9"), "Inexact"),
    "masked pool name": (lambda r: masked_pool(r.disk), "Inexact"),
    "no container": (lambda r: r.node.remove(r.group), "VirtualSCSIMappings"),
    "two containers": (lambda r: r.node.append(r.group), "VirtualSCSIMappings"),
    "misplaced row": (lambda r: r.node.append(r.disk), "Misplaced"),
    "other system": (
        lambda r: relink(r.node.find("{*}AssociatedManagedSystem"), THIRD),
        "VIOS identity",
    ),
    "other VIOS": (
        lambda r: put(r.node, "{*}PartitionUUID", THIRD),
        "dentity",
    ),
    "other VIOS number": (lambda r: put(r.node, "{*}PartitionID", "99"), "identity"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", FAULTS)
async def test_unsafe_inventories_are_errors(monkeypatch, mock_hmc, fault):
    edit, reason = FAULTS[fault]
    reply = Reply()
    edit(reply)
    with pytest.raises(HMCError) as error:
        await read(monkeypatch, mock_hmc, serialized(reply.root))
    assert reason in f"{error.value} {error.value.__cause__}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ({"status_code": 500}, "500"),
        ({"status_code": 204, "text": ""}, "Missing VIOS detail"),
        ({"text": ""}, "Missing VIOS detail"),
        ({"text": serialized(Reply().root)[:-40]}, "XML"),
        ({"headers": {"Link": '</next>; rel="next"'}}, "Incomplete GET"),
    ],
    ids=["error", "no content", "empty body", "truncated", "paginated"],
)
async def test_incomplete_replies_are_errors(monkeypatch, mock_hmc, reply, reason):
    with pytest.raises(HMCError) as error:
        await read(monkeypatch, mock_hmc, serialized(Reply().root), **reply)
    assert reason in f"{error.value} {error.value.__cause__}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capture", "count", "unmapped"),
    [
        ("rest-vios-scsi-mapping", 1, []),
        ("rest-vios-scsi-mapping-unmapped-adapter", 2, ["dev-18"]),
        ("rest-vios-scsi-mapping-replace-storage", 3, []),
        ("rest-vios-groups-comma-v11r2", 14, []),
        ("rest-ms-vios-feed-media", 13, []),
    ],
)
async def test_captured_mappings_are_accepted(
    monkeypatch, mock_hmc, capture, count, unmapped
):
    """Put each captured collection in the envelope this read requests."""
    captured = DET.fromstring(live_fixture(capture)["body"])
    system = captured.find(".//{*}VirtualIOServer/{*}AssociatedManagedSystem")
    reply = Reply()
    reply.node.remove(reply.group)
    group = captured.find(".//{*}VirtualSCSIMappings")
    if capture.endswith("replace-storage"):
        # The export gave both adapters the same redacted device ID.
        for adapter in group.findall("{*}VirtualSCSIMapping/{*}ServerAdapter"):
            name = adapter.findtext("{*}AdapterName")
            put(adapter, "{*}UniqueDeviceID", f"id-{name}")
    reply.node.append(group)
    body = serialized(reply.root).replace(system.get("href").rsplit("/", 1)[1], SYSTEM)
    result = await read(monkeypatch, mock_hmc, body)
    assert len(result["mappings"]) == count
    assert result["unmapped"] == unmapped
