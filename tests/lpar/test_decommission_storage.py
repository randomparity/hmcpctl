"""``delete_owned`` cleanup: ownership, the same-pass check, effects and ledger (ADR 0323)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, fromstring, tostring

import httpx
import pytest
from conftest import live_fixture, volume_group_with_repository
from lpar.test_decommission_tool import (
    ATOM,
    UOM,
    group_response,
    serve_deletes,
    vios_response,
    vscsi_row,
)
from resource_uuid_cases import MIXED

from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCValidationError
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import BodyResult, OperationRequest
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.lpar.decommission import storage as cleanup
from hmcpctl.operations.lpar.decommission.core import EFFECT_KINDS, unmap_key
from hmcpctl.operations.lpar.decommission.storage import (
    OwnedItem,
    clean_storage,
    delete_key,
    plan_storage,
    storage_classifiers,
)

SYSTEM = "11111111-1111-1111-1111-111111111111"
LPAR = "22222222-2222-2222-2222-222222222222"
OTHER_LPAR = "33333333-3333-3333-3333-333333333333"
VIOS = "44444444-4444-4444-4444-444444444444"
VIOS_B = "55555555-5555-5555-5555-555555555555"
VG = "66666666-6666-6666-6666-666666666666"
REPO_VG = "77777777-7777-7777-7777-777777777777"
OTHER_VG = "88888888-8888-8888-8888-888888888888"
DISK = {"vios_uuid": VIOS, "vg_uuid": VG, "disk_name": "lpar-a-root"}
MEDIA = {"vios_uuid": VIOS, "media_name": "hmcpctl_0123456789ab.iso"}
DISK_ITEM = OwnedItem("virtual_disk", VIOS, "lpar-a-root", VG)
MEDIA_ITEM = OwnedItem("installer_media", VIOS, "hmcpctl_0123456789ab.iso")


def _factory(hmc: Any):
    @asynccontextmanager
    async def opened(_connection: str, _host: str):
        yield hmc

    return opened


def _mapping(
    client: str, storage: dict[str, Any], target: str = "vtscsi0", adapter="vhost0"
) -> dict[str, Any]:
    [(kind, backing)] = storage.items()
    names = [value for key, value in backing.items() if key.endswith("Name")]
    row = vscsi_row(client.upper(), kind, *names, adapter=adapter, target=target)
    row["Storage"][kind].update(backing)
    return row


def _detail(*mappings: dict[str, Any]) -> dict[str, Any]:
    block = {"VirtualSCSIMapping": list(mappings)} if mappings else ""
    return {"Resource": {"VirtualSCSIMappings": block}}


def _disk_ref(name: str = "lpar-a-root") -> dict[str, Any]:
    return {"VirtualDisk": {"DiskName": name}}


def _group_link(group: str, vios: str = VIOS) -> dict[str, str]:
    href = f"/rest/api/uom/VirtualIOServer/{vios}/VolumeGroup/{group.upper()}"
    return {"href": href, "rel": "related"}


def _group(*names: str) -> dict[str, Any]:
    return {
        "Resource": {"VirtualDisks": {"VirtualDisk": [{"DiskName": n} for n in names]}}
    }


@pytest.fixture
def hmc() -> AsyncMock:
    client = AsyncMock()
    client.list_vios.return_value = [{"UUID": VIOS.upper()}]
    client.get_vios_storage_detail.return_value = _detail()
    client._rest_base_url = "https://hmc.test"
    client._uom_headers = Mock(side_effect=lambda kind, **_: {"Accept": kind})
    client._system_summaries.return_value = [{"UUID": SYSTEM, "State": "operating"}]

    async def request(_method, path, *, headers, uuid_path_arguments):
        if headers == {"Accept": "VolumeGroup"}:
            group = uuid_path_arguments["vg_uuid"].lower()
            media = group in {REPO_VG, MIXED.lower()}
            return await group_response(client, path, uuid_path_arguments, media=media)
        assert headers == {"Accept": "VirtualIOServer"}
        return await vios_response(client, path, uuid_path_arguments)

    client._request_with_uuid_path_arguments.side_effect = request
    client.get_volume_group.return_value = _group("lpar-a-root", "lpar-a-root-x")
    client.list_volume_groups.return_value = [
        {"UUID": VG, "Resource": {}},
        {
            "UUID": REPO_VG,
            "Resource": {"MediaRepositories": {"VirtualMediaRepository": {}}},
        },
    ]
    client.list_optical_media.return_value = [{"MediaName": MEDIA["media_name"]}]
    serve_deletes(client)
    return client


def _seed(*rows: tuple[str, str, str, dict[str, Any]], request_id: str = "seed") -> str:
    """Ledger rows written by an earlier operation, as provision or reconfigure does."""

    async def body(ctx):
        for key, kind, lpar, identity in rows:
            ctx.ledger_add(key, kind, SYSTEM, lpar, identity)
        return BodyResult("completed")

    request = OperationRequest(
        "seed_tool", "agent", "<default>", "hmc.test", request_id, {}
    )
    return engine.submit(request, body, wait_seconds=30).operation_id


def _run(
    hmc: AsyncMock,
    *,
    authorized: frozenset[str] = frozenset({VIOS, VIOS_B}),
    continuation: str = "none",
) -> OperationRecord:
    async def body(ctx):
        ctx.guard(SYSTEM, LPAR)
        retained, failure = await clean_storage(
            hmc, ctx, SYSTEM, LPAR, authorized_vios=authorized
        )
        result = {"retained": [dict(r) for r in retained]}
        if failure is not None:
            raise engine.OperationFailed(failure, result=result)
        return BodyResult("completed", result)

    classifiers = {
        **storage_classifiers(_factory(hmc)),
        EFFECT_KINDS["unmap"]: _unmapped,
    }
    request = OperationRequest(
        "cleanup_tool", "agent", "<default>", "hmc.test", "d1", {}
    )
    return engine.submit(
        request,
        body,
        classifiers=classifiers,
        continuation=continuation,
        wait_seconds=30,
    )


async def _unmapped(_ctx, effect):
    return engine.Classification("applied", {"target": effect.target})


def _rows() -> list[tuple[str | None, dict[str, Any]]]:
    with store.session() as conn:
        return [
            (lpar, identity)
            for kind in ("virtual_disk", "installer_media")
            for _, lpar, identity in store.ledger_entries(conn, kind, SYSTEM)
        ]


def _reasons(record: OperationRecord) -> list[str]:
    return [entry["reason"] for entry in record.result["retained"]]


def test_only_a_ledgered_disk_is_deleted_and_its_entry_removed(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))

    record = _run(hmc)

    assert (record.state, record.outcome) == ("terminal", "completed")
    hmc.delete_virtual_disk.assert_awaited_once_with(
        VIOS, VG, "lpar-a-root", require_complete=True
    )
    assert [e.key for e in record.effects] == [delete_key(DISK_ITEM)]
    assert record.effects[0].kind == "vios.virtual_disk_delete"
    assert record.effects[0].target == f"vios:{VIOS}/vg:{VG}/disk:lpar-a-root"
    assert record.effects[0].identity == DISK
    assert record.result == {"retained": []}
    assert _rows() == []


def test_without_a_store_nothing_is_owned(hmc):
    assert cleanup.owned_items(SYSTEM, LPAR) == ((), ())


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, ""])
async def test_assess_refuses_disk_with_missing_volume_group(hmc, group):
    item = OwnedItem("virtual_disk", VIOS, "disk0", group)

    with pytest.raises(HMCValidationError, match="volume-group UUID"):
        await cleanup.assess(hmc, SYSTEM, LPAR, (item,))

    hmc.get_volume_group.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()


@pytest.mark.parametrize(
    "malformed",
    [
        *({"vg_uuid": value} for value in (None, "", 0, "bad", f"{VG}\n")),
        *({"vios_uuid": value} for value in (None, "bad", f"{VIOS}\n")),
        {"disk_name": ""},
    ],
)
def test_an_unreadable_row_is_retained_without_hmc_reads(hmc, malformed):
    identity = {**DISK, **malformed}
    _seed(("root_disk", "virtual_disk", LPAR, identity))

    record = _run(hmc)

    assert (record.state, record.outcome) == ("terminal", "completed")
    assert record.result["retained"] == [
        {
            "kind": "virtual_disk",
            "reason": "unreadable_record",
            "ledger_identity": identity,
        }
    ]
    assert record.effects == ()
    assert hmc.mock_calls == []
    assert _rows() == [(LPAR, identity)]


def test_a_disk_mapped_to_another_client_is_retained_with_its_entry(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    hmc.get_vios_storage_detail.return_value = _detail(
        _mapping(OTHER_LPAR, _disk_ref())
    )

    record = _run(hmc)

    hmc.delete_virtual_disk.assert_not_awaited()
    assert _reasons(record) == ["referenced"]
    assert _rows() == [(LPAR, DISK)]


def test_a_mapping_naming_another_group_does_not_reference_the_disk(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    other = {
        "VirtualDisk": {
            "DiskName": "lpar-a-root",
            "VolumeGroup": _group_link(REPO_VG),
        }
    }
    hmc.get_vios_storage_detail.return_value = _detail(_mapping(OTHER_LPAR, other))

    record = _run(hmc)

    assert record.result == {"retained": []}
    hmc.delete_virtual_disk.assert_awaited_once()


def test_an_identity_ledgered_for_another_partition_is_retained(hmc):
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("added_disk:0", "virtual_disk", OTHER_LPAR, DISK),
    )

    record = _run(hmc)

    hmc.delete_virtual_disk.assert_not_awaited()
    assert _reasons(record) == ["ledgered_elsewhere"]


@pytest.mark.parametrize(
    "breakage",
    [
        "unreadable_vios",
        "vios_without_uuid",
        "missing_collection",
        "unverified_client",
        "unnamed_storage",
        "duplicate_vios",
        "another_vios",
        "unreadable_block",
        "mapping_without_id",
        "owner_vios_unlisted",
    ],
)
def test_incomplete_inventory_retains_every_owned_item(hmc, breakage):
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("installer_media", "installer_media", LPAR, MEDIA),
    )
    hmc.list_vios.return_value = [{"UUID": VIOS}, {"UUID": VIOS_B}]
    details = {VIOS: _detail(), VIOS_B: _detail()}
    if breakage == "unreadable_vios":
        details[VIOS_B] = HMCError("boom")
    elif breakage == "vios_without_uuid":
        hmc.list_vios.return_value = [{"UUID": VIOS}, {"UUID": ""}]
    elif breakage == "missing_collection":
        details[VIOS_B] = {"Resource": {}}
    elif breakage == "unverified_client":
        mapping = _mapping(OTHER_LPAR, {"PhysicalVolume": {"VolumeName": "hdisk1"}})
        del mapping["AssociatedLogicalPartition"]
        details[VIOS_B] = _detail(mapping)
    elif breakage == "unnamed_storage":
        mapping = _mapping(OTHER_LPAR, _disk_ref())
        mapping["Storage"] = {"VirtualDisk": {}}
        details[VIOS_B] = _detail(mapping)
    elif breakage == "duplicate_vios":
        hmc.list_vios.return_value = [{"UUID": VIOS}, {"UUID": VIOS}]
    elif breakage == "another_vios":
        details[VIOS_B] = {**_detail(), "UUID": VIOS}
    elif breakage == "unreadable_block":
        details[VIOS_B] = {"Resource": {"VirtualSCSIMappings": "unparsed"}}
    elif breakage == "mapping_without_id":
        mapping = _mapping(LPAR, _disk_ref())
        del mapping["ServerAdapter"]
        details[VIOS] = _detail(mapping)
    else:
        hmc.list_vios.return_value = [{"UUID": VIOS_B}]

    async def detail(uuid):
        value = details[uuid]
        if isinstance(value, Exception):
            raise value
        return value

    hmc.get_vios_storage_detail.side_effect = detail

    record = _run(hmc)

    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.delete_optical_media.assert_not_awaited()
    assert _reasons(record) == ["inventory_incomplete"] * 2
    assert len(_rows()) == 2


@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("client", [LPAR, OTHER_LPAR])
@pytest.mark.parametrize(
    "section", [("PhysicalVolume", "VolumeName"), ("LogicalUnit", "UnitName")]
)
@pytest.mark.parametrize(
    "link",
    [
        {"VirtualDisk": {"href": f"{_group_link(VG)['href']}/VirtualDisk/lpar-a-root"}},
        {"VirtualDisk": {"href": f"/rest/api/uom/{VG}"}},
        {"VolumeGroup": _group_link(VG, VIOS_B)},
    ],
)
def test_a_contradictory_backing_retains_the_disk(hmc, section, link, client, first):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    kind, field = section
    row = _mapping(client, {kind: {field: "backing0", **link}}, "vtscsi1", "vhost1")
    rows = [_mapping(LPAR, _disk_ref())]
    rows.insert(0 if first else 1, row)
    hmc.get_vios_storage_detail.return_value = _detail(*rows)

    record = _run(hmc)

    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()
    assert _reasons(record) == ["inventory_incomplete"]
    assert _rows() == [(LPAR, DISK)]


@pytest.mark.parametrize(
    ("client", "reason"),
    [(LPAR, "inventory_incomplete"), (OTHER_LPAR, "referenced")],
)
@pytest.mark.parametrize(
    ("owned", "section"),
    [
        ("virtual_disk", ("PhysicalVolume", "VolumeName")),
        ("virtual_disk", ("LogicalUnit", "UnitName")),
        ("virtual_disk", ("VirtualOpticalMedia", "MediaName")),
        ("installer_media", ("PhysicalVolume", "VolumeName")),
        ("installer_media", ("LogicalUnit", "UnitName")),
        ("installer_media", ("VirtualDisk", "DiskName")),
    ],
)
def test_an_item_listed_as_another_kind_is_retained(
    hmc, owned, section, client, reason
):
    disk = owned == "virtual_disk"
    details = DISK if disk else MEDIA
    _seed(("root_disk" if disk else owned, owned, LPAR, details))
    kind, field = section
    name = details["disk_name" if disk else "media_name"]
    backing = {field: name, "VolumeGroup": _group_link(VG if disk else REPO_VG)}
    hmc.get_vios_storage_detail.return_value = _detail(
        _mapping(client, {kind: backing})
    )

    record = _run(hmc)

    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.delete_optical_media.assert_not_awaited()
    assert _reasons(record) == [reason]
    assert _rows() == [(LPAR, details)]


def test_a_relisted_unmap_stops_cleanup(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    hmc.get_vios_storage_detail.return_value = _detail(_mapping(LPAR, _disk_ref()))
    serve_deletes(hmc, HMCError("connection reset"))
    paused = _run(hmc)
    assert [effect.status for effect in paused.effects] == ["applied", "uncertain"]

    resumed = _run(hmc, continuation="resume")

    assert hmc.delete_storage_mapping.await_count == 1
    assert hmc.delete_virtual_disk.await_count == 1
    [entry] = resumed.result["retained"]
    assert (entry["reason"], entry["vios_uuid"], entry["mapping_id"]) == (
        "inventory_incomplete",
        VIOS,
        "vhost0/vtscsi0",
    )
    assert _rows() == [(LPAR, DISK)]


@pytest.mark.parametrize("earlier_run", [False, True])
def test_one_mapping_shared_by_two_groups_is_removed_once(hmc, earlier_run):
    """The unlinked mapping names a disk in either group (ADR 0554 Decision 6)."""
    second = {**DISK, "vg_uuid": OTHER_VG}
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("added_disk:0", "virtual_disk", LPAR, second),
    )
    hmc.get_vios_storage_detail.return_value = _detail(_mapping(LPAR, _disk_ref()))
    if earlier_run:
        serve_deletes(hmc, HMCError("connection reset"))
        paused = _run(hmc)
        assert [e.status for e in paused.effects] == ["applied", "uncertain"]

    record = _run(hmc, continuation="resume" if earlier_run else "none")

    hmc.delete_storage_mapping.assert_awaited_once()
    if earlier_run:
        assert hmc.delete_virtual_disk.await_count == 1
        assert [
            (entry["reason"], entry["mapping_id"])
            for entry in record.result["retained"]
        ] == [("inventory_incomplete", "vhost0/vtscsi0")] * 2
        assert len(_rows()) == 2
    else:
        assert record.result == {"retained": []}
        assert [call.args[1] for call in hmc.delete_virtual_disk.await_args_list] == [
            VG,
            OTHER_VG,
        ]
        assert _rows() == []


def test_a_remaining_mapping_to_this_partition_is_unmapped_before_the_delete(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    hmc.get_vios_storage_detail.return_value = _detail(_mapping(LPAR, _disk_ref()))

    record = _run(hmc)

    writes = [name for name, *_ in hmc.mock_calls if name.startswith("delete_")]
    assert writes == ["delete_storage_mapping", "delete_virtual_disk"]
    hmc.delete_storage_mapping.assert_awaited_once_with(VIOS, "vhost0/vtscsi0", LPAR)
    assert [e.key for e in record.effects] == [
        unmap_key(VIOS, "vhost0/vtscsi0"),
        delete_key(DISK_ITEM),
    ]


def test_media_is_deleted_from_the_one_repository_group(hmc):
    _seed(("installer_media", "installer_media", LPAR, MEDIA))

    record = _run(hmc)

    hmc.delete_optical_media.assert_awaited_once_with(
        VIOS, REPO_VG, MEDIA["media_name"], require_complete=True
    )
    effect = record.effects[0]
    assert (effect.key, effect.kind) == (
        delete_key(MEDIA_ITEM),
        "vios.optical_media_delete",
    )
    assert effect.identity == {**MEDIA, "vg_uuid": REPO_VG}
    assert _rows() == []


@pytest.mark.parametrize("repositories", [0, 2])
def test_media_without_one_repository_group_is_retained(hmc, repositories):
    _seed(("installer_media", "installer_media", LPAR, MEDIA))
    repository = {"MediaRepositories": {"VirtualMediaRepository": {}}}
    hmc.list_volume_groups.return_value = [
        {"UUID": uuid, "Resource": repository} for uuid in (VG, REPO_VG)[:repositories]
    ]

    record = _run(hmc)

    hmc.delete_optical_media.assert_not_awaited()
    assert _reasons(record) == ["repository_unresolved"]


@pytest.mark.parametrize(
    ("names", "reason"), [((), "absent"), (("lpar-a-root",) * 2, "ambiguous")]
)
def test_an_absent_or_duplicated_disk_is_retained_with_its_entry(hmc, names, reason):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    hmc.get_volume_group.return_value = _group(*names)

    record = _run(hmc)

    hmc.delete_virtual_disk.assert_not_awaited()
    assert _reasons(record) == [reason]
    assert _rows() == [(LPAR, DISK)]


def _parent(kind: str, href: str):
    def edit(entry: Element) -> None:
        group = entry.find(f"{ATOM}content/{UOM}VolumeGroup")
        SubElement(group, f"{UOM}Associated{kind}", href=href, rel="related")

    return edit


def _entry_link(href: str):
    return lambda entry: SubElement(entry, ATOM + "link", rel="related", href=href)


def _drop(*tags: str):
    def edit(entry: Element) -> None:
        for parent in [*entry.iter()]:
            for child in [*parent]:
                if child.tag in {UOM + tag for tag in tags}:
                    parent.remove(child)

    return edit


def _another_group(entry: Element) -> None:
    entry.find(ATOM + "id").text = OTHER_VG
    next(entry.iter(UOM + "AtomID")).text = OTHER_VG


_API = "/rest/api/uom"
_SYSTEM_LINK = f"{_API}/ManagedSystem/{SYSTEM}"
GROUP_FAULTS = {
    "another group": _another_group,
    "no collection": _drop("VirtualDisks", "OpticalMedia"),
    "moved repository": _drop("VirtualDisks", "MediaRepositories"),
    "unnamed row": _drop("DiskName", "MediaName"),
    "other system": _parent("ManagedSystem", f"{_API}/ManagedSystem/{OTHER_LPAR}"),
    "newline system": _parent("ManagedSystem", f"{_SYSTEM_LINK}\n"),
    "encoded newline": _parent("ManagedSystem", f"{_SYSTEM_LINK}%0A"),
    "other VIOS": _parent("VirtualIOServer", f"{_API}/VirtualIOServer/{VIOS_B}"),
    "scoped VIOS": _entry_link(f"{_SYSTEM_LINK}/VirtualIOServer/{VIOS_B}"),
    "scoped system": _entry_link(
        f"{_API}/ManagedSystem/{VIOS_B}/VirtualIOServer/{VIOS}"
    ),
    "untyped UUID": _entry_link(f"urn:uuid:{OTHER_VG}"),
}
RESPONSE_FAULTS = {
    "no content": {"status_code": 204},
    "empty body": {"status_code": 200},
    "partial": {"status_code": 200, "headers": {"Content-Range": "items 0-0/2"}},
}


def _edit_group(hmc: AsyncMock, fault: str) -> None:
    """Break every later group reply in one way."""
    request = hmc._request_with_uuid_path_arguments.side_effect

    async def edited(method, path, **kwargs):
        response = await request(method, path, **kwargs)
        if "/VolumeGroup/" not in path:
            return response
        if fault in RESPONSE_FAULTS:
            body = {"text": response.text} if fault == "partial" else {}
            return httpx.Response(
                **RESPONSE_FAULTS[fault], **body, request=response.request
            )
        entry = fromstring(response.text)
        GROUP_FAULTS[fault](entry)
        text = tostring(entry, encoding="unicode")
        return httpx.Response(200, text=text, request=response.request)

    hmc._request_with_uuid_path_arguments.side_effect = edited


OWNED = pytest.mark.parametrize(
    ("kind", "identity"), [("virtual_disk", DISK), ("installer_media", MEDIA)]
)


@OWNED
@pytest.mark.parametrize("fault", [*GROUP_FAULTS, *RESPONSE_FAULTS])
def test_an_unproven_group_retains_the_item(hmc, kind, identity, fault):
    _seed(("owned", kind, LPAR, identity))
    _edit_group(hmc, fault)

    record = _run(hmc)

    assert _reasons(record) == ["inventory_incomplete"]
    assert record.effects == ()
    assert _rows() == [(LPAR, identity)]


@OWNED
@pytest.mark.parametrize("fault", [*GROUP_FAULTS, *RESPONSE_FAULTS])
def test_replay_leaves_an_unproven_delete_open(hmc, kind, identity, fault):
    _seed(("owned", kind, LPAR, identity))
    serve_deletes(hmc, HMCError("connection reset"))
    _run(hmc)
    hmc.get_volume_group.return_value = _group()
    hmc.list_optical_media.return_value = []
    _edit_group(hmc, fault)
    if fault == "unnamed row":
        hmc.get_volume_group.return_value = _group("x")
        hmc.list_optical_media.return_value = [{"MediaName": "x"}]

    resumed = _run(hmc, continuation="resume")

    assert (resumed.state, resumed.outcome) == ("paused", "needs_attention")
    assert [effect.status for effect in resumed.effects] == ["uncertain"]
    assert _rows() == [(LPAR, identity)]


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("href", [f"{_SYSTEM_LINK}\n", f"{_API}/ManagedSystem/{VIOS}"])
def test_a_vios_of_another_system_proves_nothing(hmc, href, replay):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    if replay:
        serve_deletes(hmc, HMCError("connection reset"))
        _run(hmc)
        hmc.get_volume_group.return_value = _group()
    detail = _detail()
    detail["Resource"]["AssociatedManagedSystem"] = {"href": href, "rel": "related"}
    hmc.get_vios_storage_detail.return_value = detail

    record = _run(hmc, continuation="resume" if replay else "none")

    if replay:
        assert [effect.status for effect in record.effects] == ["uncertain"]
    else:
        assert _reasons(record) == ["inventory_incomplete"]
        hmc.delete_virtual_disk.assert_not_awaited()
    assert _rows() == [(LPAR, DISK)]


@OWNED
def test_a_worker_delete_that_removed_nothing_is_uncertain(hmc, kind, identity):
    _seed(("owned", kind, LPAR, identity))
    hmc.delete_virtual_disk.side_effect = None
    hmc.delete_optical_media.side_effect = None

    record = _run(hmc)

    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert [effect.status for effect in record.effects] == ["uncertain"]
    assert _rows() == [(LPAR, identity)]


def _classify(hmc: AsyncMock, effect: EffectRecord, partition=(SYSTEM, LPAR)):
    ctx = SimpleNamespace(connection="", host="", partition=partition)
    return asyncio.run(storage_classifiers(_factory(hmc))[effect.kind](ctx, effect))


def _saved(item: OwnedItem, target: str) -> EffectRecord:
    kind = cleanup.DELETE_KINDS[item.kind]
    return EffectRecord(delete_key(item), kind, target, "uncertain", None)


@pytest.mark.parametrize(
    ("item", "target"),
    [
        (DISK_ITEM, f"vios:{VIOS_B}/vg:{VG}/disk:lpar-a-root"),
        (DISK_ITEM, f"vios:{VIOS}/vg:{OTHER_VG}/disk:lpar-a-root"),
        (DISK_ITEM, f"vios:{VIOS}/vg:{VG}/disk:other"),
        (DISK_ITEM, f"vios:{VIOS}/vg:{VG}/media:lpar-a-root"),
        (DISK_ITEM, f"vios:{VIOS}/vg:{VG}\n/disk:lpar-a-root"),
        (DISK_ITEM, f"vios:{VIOS}/vg:{VG}"),
        (MEDIA_ITEM, f"vios:{VIOS}/vg:bad/media:{MEDIA['media_name']}"),
        (MEDIA_ITEM, f"vg:{VIOS}/vg:{REPO_VG}/media:{MEDIA['media_name']}"),
    ],
)
def test_replay_refuses_a_disagreeing_target_before_any_read(hmc, item, target):
    verdict = _classify(hmc, _saved(item, target))

    assert (verdict.status, verdict.reason) == (
        "needs_attention",
        "unverified delete target",
    )
    assert hmc.mock_calls == []


@pytest.mark.parametrize(
    ("kind", "group"),
    [("vios.virtual_disk_delete", OTHER_VG), ("vios.optical_media_delete", VG)],
)
def test_a_disagreeing_applied_receipt_keeps_the_ledger_row(hmc, kind, group):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    target = f"vios:{VIOS}/vg:{group}/disk:lpar-a-root"
    effect = EffectRecord(delete_key(DISK_ITEM), kind, target, "applied", {})
    journal = SimpleNamespace(recorded=lambda key: effect, ledger_remove=None)

    with pytest.raises(engine.AwaitingEvidence):
        asyncio.run(
            cleanup.clean_storage(
                hmc, journal, SYSTEM, LPAR, authorized_vios=frozenset({VIOS})
            )
        )

    assert hmc.mock_calls == []


def test_replay_needs_the_guarded_partition(hmc):
    effect = _saved(DISK_ITEM, f"vios:{VIOS}/vg:{VG}/disk:lpar-a-root")
    assert _classify(hmc, effect, partition=None).status == "needs_attention"
    assert hmc.mock_calls == []


@pytest.mark.parametrize("group", [MIXED, MIXED.lower()])
def test_replay_accepts_a_saved_media_receipt(hmc, group):
    name = "a:b/c.iso"
    item = OwnedItem("installer_media", VIOS, name)
    effect = _saved(item, f"vios:{VIOS}/vg:{group}/media:{name}")
    identity = {"vios_uuid": VIOS, "vg_uuid": group, "media_name": name}
    assert _classify(hmc, effect) == engine.Classification("applied", identity)
    hmc.list_optical_media.return_value = [{"MediaName": name}]
    assert _classify(hmc, effect).status == "not_applied"


def test_a_media_request_keeps_the_listed_group_spelling(hmc):
    _seed(("installer_media", "installer_media", LPAR, MEDIA))
    hmc.list_volume_groups.return_value[1]["UUID"] = MIXED

    record = _run(hmc)

    hmc.delete_optical_media.assert_awaited_once_with(
        VIOS, MIXED, MEDIA["media_name"], require_complete=True
    )
    [effect] = record.effects
    assert (
        effect.target == f"vios:{VIOS}/vg:{MIXED.lower()}/media:{MEDIA['media_name']}"
    )
    assert effect.identity == {**MEDIA, "vg_uuid": MIXED.lower()}


@pytest.mark.parametrize(
    ("kind", "body", "names"),
    [
        ("virtual_disk", live_fixture("rest-volume-group")["body"], []),
        ("installer_media", live_fixture("rest-volume-group")["body"], None),
        ("installer_media", volume_group_with_repository(), ["media-1", "media-2"]),
        ("installer_media", volume_group_with_repository(media=False), []),
    ],
)
def test_the_captured_group_is_readable(hmc, kind, body, names):
    """The capture has no disks and no repository; the captured one is spliced in."""
    path = urlsplit(live_fixture("rest-volume-group")["path"]).path
    vios, group = path.split("/")[5], path.split("/")[7]
    request = httpx.Request("GET", f"https://hmc.test{path}")
    response = httpx.Response(200, text=body, request=request)
    hmc._media_response = AsyncMock(return_value=response)
    read = cleanup._group_names(hmc, SYSTEM, kind, vios, group)
    if names is None:
        with pytest.raises(HMCError, match="optical media"):
            asyncio.run(read)
    else:
        assert asyncio.run(read) == names


@pytest.mark.parametrize("lpar", [OTHER_LPAR, None, "bad"])
@pytest.mark.parametrize(
    ("foreign", "kept"),
    [
        (DISK, True),
        ({**DISK, "vg_uuid": "bad"}, True),
        ({"disk_name": "lpar-a-root"}, True),
        ({**DISK, "vg_uuid": OTHER_VG}, False),
        ({**DISK, "vg_uuid": "bad", "disk_name": "another"}, False),
        ({"disk_name": ["lpar-a-root"]}, False),
    ],
)
def test_a_row_that_may_name_the_item_retains_it(hmc, lpar, foreign, kept):
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("added_disk:0", "virtual_disk", lpar, foreign),
    )

    record = _run(hmc)

    assert _reasons(record) == (["ledgered_elsewhere"] if kept else [])
    assert hmc.delete_virtual_disk.await_count == (0 if kept else 1)


def test_an_uppercase_ledger_row_is_owned_and_removed(hmc):
    group = "ABCDEF01-2345-6789-ABCD-EF0123456789"
    _seed(("root_disk", "virtual_disk", LPAR, {**DISK, "vg_uuid": group}))

    _run(hmc)

    hmc.delete_virtual_disk.assert_awaited_once_with(
        VIOS, group.lower(), "lpar-a-root", require_complete=True
    )
    assert _rows() == []


def test_an_item_on_an_unauthorized_vios_is_retained(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))

    record = _run(hmc, authorized=frozenset({VIOS_B}))

    hmc.delete_virtual_disk.assert_not_awaited()
    assert _reasons(record) == ["not_authorized"]


def test_rows_from_two_operations_for_one_disk_are_removed_together(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK), request_id="provision")
    _seed(
        ("added_disk:0", "virtual_disk", LPAR, {**DISK, "extra": "x"}),
        request_id="reconfigure",
    )

    _run(hmc)

    hmc.delete_virtual_disk.assert_awaited_once()
    assert _rows() == []


def test_an_uncertain_delete_pauses_and_resume_classifies_it(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    serve_deletes(hmc, HMCError("connection reset"))

    paused = _run(hmc)

    assert (paused.state, paused.outcome) == ("paused", "needs_attention")
    assert paused.effects[0].status == "uncertain"
    assert _rows() == [(LPAR, DISK)]
    hmc.get_volume_group.return_value = _group("lpar-a-root-x")

    resumed = _run(hmc, continuation="resume")

    assert (resumed.state, resumed.outcome) == ("terminal", "completed")
    assert resumed.effects[0].status == "applied"
    assert resumed.effects[0].identity == DISK
    assert hmc.delete_virtual_disk.await_count == 1
    assert _rows() == []


def test_a_listed_disk_classifies_not_applied_and_is_deleted_again(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    serve_deletes(hmc, HMCError("connection reset"))
    _run(hmc)

    resumed = _run(hmc, continuation="resume")

    assert resumed.outcome == "completed"
    assert hmc.delete_virtual_disk.await_count == 2


def test_a_duplicated_name_after_an_uncertain_delete_needs_attention(hmc):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    serve_deletes(hmc, HMCError("connection reset"))
    _run(hmc)
    hmc.get_volume_group.return_value = _group("lpar-a-root", "lpar-a-root")

    resumed = _run(hmc, continuation="resume")

    assert (resumed.state, resumed.outcome) == ("paused", "needs_attention")
    assert "share the name" in resumed.warnings[0]


def test_a_412_retains_that_item_finishes_the_others_and_fails(hmc):
    second = {**DISK, "disk_name": "lpar-a-root-x"}
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("added_disk:0", "virtual_disk", LPAR, second),
    )
    serve_deletes(hmc, HMCError("changed", 412))

    record = _run(hmc)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "precondition_failed" in record.warnings[0]
    assert "hmc_delete_virtual_disk" in record.warnings[0]
    assert [e.status for e in record.effects] == ["not_applied", "applied"]
    assert _rows() == [(LPAR, DISK)]
    assert _reasons(record) == ["precondition_failed"]


def test_a_run_that_stopped_before_the_ledger_write_finishes_it(hmc, monkeypatch):
    _seed(("root_disk", "virtual_disk", LPAR, DISK))
    real = store.remove_ledger
    calls: list[int] = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("store write lost")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "remove_ledger", flaky)
    paused = _run(hmc)
    assert paused.outcome == "needs_attention"
    assert paused.effects[0].status == "applied"
    hmc.get_volume_group.return_value = _group("lpar-a-root-x")

    resumed = _run(hmc, continuation="resume")

    assert resumed.outcome == "completed"
    assert resumed.result == {"retained": []}
    assert hmc.delete_virtual_disk.await_count == 1
    assert _rows() == []


def test_the_dry_run_plan_lists_deletable_items_as_pending(hmc):
    _seed(
        ("root_disk", "virtual_disk", LPAR, DISK),
        ("installer_media", "installer_media", LPAR, MEDIA),
    )
    hmc.get_vios_storage_detail.return_value = _detail(
        _mapping(LPAR, _disk_ref()),
        _mapping(
            OTHER_LPAR,
            {"VirtualOpticalMedia": {"MediaName": MEDIA["media_name"]}},
            target="vtscsi1",
            adapter="vhost1",
        ),
    )

    plan = asyncio.run(plan_storage(hmc, SYSTEM, LPAR))

    assert plan == {
        "deleted": (),
        "retained": ({"kind": "installer_media", **MEDIA, "reason": "referenced"},),
        "pending": ({"kind": "virtual_disk", **DISK},),
    }
    hmc.delete_virtual_disk.assert_not_awaited()


def test_the_journal_reads_applied_deletes_as_deleted_and_open_ones_as_pending():
    applied = EffectRecord(
        "disk.0", "vios.virtual_disk_delete", "vios:v/vg:g/disk:d", "applied", DISK
    )
    open_ = EffectRecord(
        "media.0", "vios.optical_media_delete", "vios:v/vg:g/media:m", "uncertain", None
    )
    other = EffectRecord("delete_lpar", "lpar.delete", "lpar:x", "applied", {})

    effects = [applied, open_, other]

    assert cleanup.deleted_from_effects(effects) == ({"kind": "virtual_disk", **DISK},)
    assert cleanup.pending_from_effects(effects) == (
        {"kind": "installer_media", "target": "vios:v/vg:g/media:m"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,item",
    [
        ("list_vios", DISK_ITEM),
        ("get_vios_storage_detail", DISK_ITEM),
        ("get_volume_group", DISK_ITEM),
        ("list_volume_groups", MEDIA_ITEM),
        ("list_optical_media", MEDIA_ITEM),
    ],
)
async def test_assessment_preserves_fatal_tls_and_stops_reads(hmc, method, item):
    failure = HMCTLSFingerprintError("pin mismatch")
    getattr(hmc, method).side_effect = failure

    with pytest.raises(HMCTLSFingerprintError) as caught:
        await cleanup.assess(hmc, SYSTEM, LPAR, (item, DISK_ITEM, MEDIA_ITEM))

    assert caught.value is failure
    assert hmc.mock_calls[-1][0] == method
    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.delete_optical_media.assert_not_awaited()
