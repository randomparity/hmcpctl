"""Persistent-memory volume client paths and guarded operations (#643, ADR 0373).

Volume bodies are the tokenized V10R3 captures in ``tests/fixtures/pmem/``;
system and partition entries carry the admission fields that capture read.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from conftest import make_config
from resource_uuid_cases import INVALID_UUIDS, NIL, NON_STRING_UUIDS

from hmcpctl.client.core import HMCClient
from hmcpctl.documents.persistent_memory import PersistentMemoryVolume
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.memory import persistent
from hmcpctl.operations.lpar.memory.persistent import (
    create_persistent_memory_volume,
    delete_persistent_memory_volume,
    get_persistent_memory_volume,
    list_persistent_memory_volumes,
    rename_persistent_memory_volume,
)
from hmcpctl.resource_identity import ResourceNotFoundError
from hmcpctl.xmlutil import parse_feed

FIXTURES = Path(__file__).parents[1] / "fixtures" / "pmem"
SYSTEM = "00000001-abcd-4ef0-8abc-000000000001"
LPAR = "00000005-ABCD-4EF0-8ABC-000000000005"
VOLUME = "00000004-ABCD-4EF0-8ABC-000000000004"
COLLECTION = f"/rest/api/uom/ManagedSystem/{SYSTEM}/VirtualPersistentMemoryVolume"


def _volume_entry(**fields: str | None) -> dict[str, Any]:
    entry = parse_feed((FIXTURES / "volume-feed.xml").read_text())[0]
    if "Uuid" in fields:
        entry["UUID"] = fields["Uuid"]
        entry["Resource"]["Metadata"]["Atom"]["AtomID"] = fields["Uuid"]
    for field, value in fields.items():
        if value is None:
            entry["Resource"].pop(field, None)
        else:
            entry["Resource"][field] = value
    return entry


def _system(
    capable: str = "true", types: str | None = "dram", block: str | None = "256"
) -> dict[str, Any]:
    configuration: dict[str, Any] = {}
    if types is not None:
        configuration["SupportedPersistentMemoryDeviceTypes"] = types
    if block is not None:
        configuration["DramPersistentMemoryVolumeBlockSize"] = block
    return {
        "Resource": {
            "AssociatedSystemCapabilities": {"PersistentMemoryCapable": capable},
            "AssociatedPersistentMemoryConfiguration": configuration,
        }
    }


def _lpar(
    state: str = "not activated",
    kind: str = "AIX/Linux",
    current: str | None = "0",
    maximum: str | None = "4",
    partition_id: str = "1",
) -> dict[str, Any]:
    configuration: dict[str, Any] = {}
    if current is not None:
        configuration["CurrentDramPersistentMemoryVolumes"] = current
    if maximum is not None:
        configuration["MaximumDramPersistentMemoryVolumes"] = maximum
    return {
        "Resource": {
            "PartitionID": partition_id,
            "PartitionType": kind,
            "PartitionState": state,
            "AssociatedPersistentMemoryConfiguration": configuration,
        }
    }


class FakeHMC:
    """The client boundary: reads answer from state, writes are recorded."""

    def __init__(self, volumes: list[dict[str, Any]] | None = None) -> None:
        self.config = make_config()
        self.volumes = list(volumes or [])
        self.system = _system()
        self.lpar = _lpar()
        self.writes: list[tuple[str, Any]] = []
        self.write_error: HMCError | None = None
        self.read_error_after_write: HMCError | None = None
        self.apply_writes = True
        self.get_managed_system = AsyncMock(side_effect=lambda _u: self.system)
        self.get_logical_partition = AsyncMock(side_effect=lambda _u: self.lpar)
        self.created: dict[str, Any] = _volume_entry(
            Uuid="00000051-ABCD-4EF0-8ABC-000000000051", Name="new-vol"
        )

    def _read_guard(self) -> None:
        if self.writes and self.read_error_after_write is not None:
            raise self.read_error_after_write

    async def list_persistent_memory_volumes(
        self, system_uuid: str
    ) -> list[dict[str, Any]]:
        self._read_guard()
        return list(self.volumes)

    async def get_persistent_memory_volume(
        self, system_uuid: str, volume_uuid: str
    ) -> dict[str, Any] | None:
        self._read_guard()
        return next(
            (v for v in self.volumes if v["Resource"]["Uuid"]["text"] == volume_uuid),
            None,
        )

    async def create_persistent_memory_volume(self, system_uuid: str, xml: str):
        self.writes.append(("create", xml))
        if self.write_error:
            raise self.write_error
        if self.apply_writes:
            self.volumes.append(self.created)
        return self.created

    async def update_persistent_memory_volume(self, system_uuid, volume_uuid, xml):
        self.writes.append(("update", xml))
        if self.write_error:
            raise self.write_error
        if self.apply_writes:
            name = xml.split("<Name", 1)[1].split(">", 1)[1].split("<", 1)[0]
            self.volumes = [_volume_entry(Name=name)]

    async def delete_persistent_memory_volume(self, system_uuid, volume_uuid):
        self.writes.append(("delete", volume_uuid))
        if self.write_error:
            raise self.write_error
        if self.apply_writes:
            self.volumes = []


@pytest.fixture
def guard():
    with patch.object(
        persistent,
        "resolve_and_authorize_lpar_mutation",
        AsyncMock(return_value=LPAR),
    ) as mock:
        yield mock


# -- client paths -------------------------------------------------------------


@pytest.mark.asyncio
async def test_client_lists_collection_and_reads_empty_collection(mock_hmc):
    feed = (FIXTURES / "volume-feed.xml").read_text()
    route = mock_hmc.get(COLLECTION).mock(
        side_effect=[httpx.Response(200, text=feed), httpx.Response(204)]
    )
    async with HMCClient(make_config()) as client:
        assert len(await client.list_persistent_memory_volumes(SYSTEM)) == 1
        assert await client.list_persistent_memory_volumes(SYSTEM) == []
    assert route.call_count == 2
    assert all(not call.request.url.query for call in route.calls)


@pytest.mark.asyncio
async def test_client_writes_use_adr_0178_headers(mock_hmc):
    entry = (FIXTURES / "volume-entry.xml").read_text()
    put = mock_hmc.put(COLLECTION).mock(return_value=httpx.Response(200, text=entry))
    post = mock_hmc.post(f"{COLLECTION}/{VOLUME}").mock(
        return_value=httpx.Response(200, text=entry)
    )
    delete = mock_hmc.delete(f"{COLLECTION}/{VOLUME}").mock(
        return_value=httpx.Response(204)
    )
    get = mock_hmc.get(f"{COLLECTION}/{VOLUME}").mock(
        return_value=httpx.Response(200, text=entry)
    )
    async with HMCClient(make_config()) as client:
        created = await client.create_persistent_memory_volume(SYSTEM, "<x/>")
        await client.update_persistent_memory_volume(SYSTEM, VOLUME, "<x/>")
        await client.delete_persistent_memory_volume(SYSTEM, VOLUME)
        read = await client.get_persistent_memory_volume(SYSTEM, VOLUME)
    assert created["UUID"] == "00000051-ABCD-4EF0-8ABC-000000000051"
    assert read["UUID"] == created["UUID"]
    for route in (put, post):
        headers = route.calls.last.request.headers
        assert headers["Accept"] == "*/*"
        assert headers["Content-Type"].endswith("type=VirtualPersistentMemoryVolume")
    assert delete.called and get.called


@pytest.mark.asyncio
async def test_client_refuses_non_uuid_volume(mock_hmc):
    async with HMCClient(make_config()) as client:
        with pytest.raises(ValueError):
            await client.delete_persistent_memory_volume(SYSTEM, "../x")


# -- reads --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_by_partition_keeps_only_its_volumes():
    other = _volume_entry(
        Uuid="00000009-ABCD-4EF0-8ABC-000000000009", AssociatedPartitionId="9"
    )
    unassigned = _volume_entry(
        Uuid="00000008-ABCD-4EF0-8ABC-000000000008", AssociatedPartitionId=None
    )
    hmc = FakeHMC([_volume_entry(), other, unassigned])
    with patch.object(persistent, "resolve_lpar_uuid", AsyncMock(return_value=LPAR)):
        volumes = await list_persistent_memory_volumes(hmc, SYSTEM, "example-lpar")
    assert [v.uuid for v in volumes] == [VOLUME]


@pytest.mark.asyncio
async def test_list_all_volumes():
    hmc = FakeHMC([_volume_entry()])
    assert len(await list_persistent_memory_volumes(hmc, SYSTEM)) == 1


@pytest.mark.asyncio
async def test_get_by_name_and_uuid():
    hmc = FakeHMC([_volume_entry()])
    by_name = await get_persistent_memory_volume(hmc, SYSTEM, "example-vol")
    by_uuid = await get_persistent_memory_volume(hmc, SYSTEM, VOLUME)
    assert by_name == by_uuid


@pytest.mark.asyncio
async def test_get_unknown_uuid_and_name_raise_not_found():
    hmc = FakeHMC([])
    with pytest.raises(ResourceNotFoundError):
        await get_persistent_memory_volume(hmc, SYSTEM, VOLUME)
    with pytest.raises(ResourceNotFoundError):
        await get_persistent_memory_volume(hmc, SYSTEM, "absent")


@pytest.mark.asyncio
async def test_get_ambiguous_name_raises():
    hmc = FakeHMC(
        [_volume_entry(), _volume_entry(Uuid="00000009-ABCD-4EF0-8ABC-000000000009")]
    )
    with pytest.raises(ValueError, match="matches 2 volumes"):
        await get_persistent_memory_volume(hmc, SYSTEM, "example-vol")


# -- create -------------------------------------------------------------------


def _refusal_cases() -> list[Any]:
    return [
        pytest.param(
            {"system": _system(capable="false")},
            "PersistentMemoryCapable",
            id="incapable",
        ),
        pytest.param({"system": _system(types="pmem")}, "dram", id="no-dram"),
        pytest.param({"system": _system(block=None)}, "BlockSize", id="block-absent"),
        pytest.param({"system": _system(block="0")}, "BlockSize", id="block-zero"),
        pytest.param({"size_mib": 100}, "multiple", id="misaligned"),
        pytest.param({"size_mib": 0}, "positive", id="zero"),
        pytest.param({"lpar": _lpar(state="running")}, "inactive", id="active"),
        pytest.param({"lpar": _lpar(kind="Virtual IO Server")}, "AIX/Linux", id="vios"),
        pytest.param({"lpar": _lpar(current="4")}, "4 of its 4", id="at-maximum"),
        pytest.param({"lpar": _lpar(maximum=None)}, "Maximum", id="maximum-absent"),
        pytest.param({"name": "example-vol"}, "already exists", id="name-in-use"),
        pytest.param({"name": "bad name"}, "1-64", id="bad-name"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "message"), _refusal_cases())
async def test_create_refuses_without_writing(guard, change, message):
    hmc = FakeHMC([_volume_entry()])
    hmc.system = change.get("system", hmc.system)
    hmc.lpar = change.get("lpar", hmc.lpar)
    with pytest.raises(ValueError, match=message):
        await create_persistent_memory_volume(
            hmc,
            "example-lpar",
            change.get("name", "new-vol"),
            change.get("size_mib", 256),
            system_name_or_uuid=SYSTEM,
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_create_rejects_non_boolean_affinity(guard):
    with pytest.raises(TypeError, match="affinity"):
        await create_persistent_memory_volume(
            FakeHMC(), "lp", "new-vol", 256, system_name_or_uuid=SYSTEM, affinity=1
        )
    guard.assert_not_called()


@pytest.mark.asyncio
async def test_create_verified_sends_captured_document(guard):
    hmc = FakeHMC()
    result = await create_persistent_memory_volume(
        hmc, "example-lpar", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "verified"
    assert result.observed is not None and result.observed.name == "new-vol"
    ((kind, document),) = hmc.writes
    assert kind == "create"
    assert (
        "<AssociatedPartitionId" in document
        and ">1</AssociatedPartitionId>" in document
    )
    guard.assert_awaited_once_with(
        hmc, "example-lpar", system_name_or_uuid=SYSTEM, ownership_override=False
    )


@pytest.mark.asyncio
async def test_create_mismatch_when_not_yet_visible(guard):
    hmc = FakeHMC()
    hmc.apply_writes = False
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "mismatch"
    assert "re-read" in result.warnings[-1]


@pytest.mark.asyncio
async def test_create_mismatch_on_differing_readback(guard):
    hmc = FakeHMC()
    hmc.created = _volume_entry(Name="new-vol", Size="512")
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "mismatch"
    assert "size_mib" in result.warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "label"),
    [("AssociatedPartitionId", "9", "partition"), ("Affinity", "true", "affinity")],
)
async def test_create_mismatch_on_other_partition_or_affinity(
    guard, field, value, label
):
    hmc = FakeHMC()
    hmc.created = _volume_entry(Name="new-vol", **{field: value})
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "mismatch"
    assert label in result.warnings[0]


@pytest.mark.asyncio
async def test_create_readback_unavailable(guard):
    hmc = FakeHMC()
    hmc.read_error_after_write = HMCError("GET failed", 503, "")
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "readback-unavailable"


@pytest.mark.asyncio
async def test_create_write_outcome_unknown_reports_readback(guard):
    hmc = FakeHMC()
    hmc.write_error = HMCError("PUT failed", 500, "")
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "write-outcome-unknown"
    assert result.observed is None
    assert "no replay" in result.warnings[0]


# -- rename -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rename_verified_resends_size_and_partition(guard):
    hmc = FakeHMC([_volume_entry()])
    result = await rename_persistent_memory_volume(
        hmc, "lp", "example-vol", "renamed", system_name_or_uuid=SYSTEM
    )
    assert result.status == "verified"
    ((kind, document),) = hmc.writes
    assert kind == "update"
    assert ">256</Size>" in document and ">1</AssociatedPartitionId>" in document


@pytest.mark.asyncio
async def test_rename_mismatch_when_name_unchanged(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.apply_writes = False
    result = await rename_persistent_memory_volume(
        hmc, "lp", VOLUME, "renamed", system_name_or_uuid=SYSTEM
    )
    assert result.status == "mismatch"


@pytest.mark.asyncio
async def test_rename_write_error_is_outcome_unknown(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.write_error = HMCError("POST failed", 500, "")
    result = await rename_persistent_memory_volume(
        hmc, "lp", VOLUME, "renamed", system_name_or_uuid=SYSTEM
    )
    assert result.status == "write-outcome-unknown"
    assert result.observed is not None and result.observed.name == "example-vol"


@pytest.mark.asyncio
async def test_rename_readback_unavailable(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.read_error_after_write = HMCError("GET failed", 503, "")
    result = await rename_persistent_memory_volume(
        hmc, "lp", VOLUME, "renamed", system_name_or_uuid=SYSTEM
    )
    assert result.status == "readback-unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "new_name", "message"),
    [
        pytest.param(
            {"AssociatedPartitionId": "9"},
            "renamed",
            "not the selected",
            id="other-partition",
        ),
        pytest.param(
            {"AssociatedPartitionId": None}, "renamed", "not assigned", id="unassigned"
        ),
        pytest.param({}, "example-vol", "already named", id="same-name"),
        pytest.param({}, "a b", "1-64", id="bad-name"),
    ],
)
async def test_rename_refuses_without_writing(guard, entry, new_name, message):
    hmc = FakeHMC([_volume_entry(**entry)])
    with pytest.raises(ValueError, match=message):
        await rename_persistent_memory_volume(
            hmc, "lp", VOLUME, new_name, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_rename_refuses_name_in_use(guard):
    other = _volume_entry(Uuid="00000009-ABCD-4EF0-8ABC-000000000009", Name="taken")
    hmc = FakeHMC([_volume_entry(), other])
    with pytest.raises(ValueError, match="already exists"):
        await rename_persistent_memory_volume(
            hmc, "lp", VOLUME, "taken", system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


# -- delete -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_requires_acknowledgement(guard):
    hmc = FakeHMC([_volume_entry()])
    with pytest.raises(ValueError, match="acknowledge_data_loss"):
        await delete_persistent_memory_volume(
            hmc, "lp", VOLUME, system_name_or_uuid=SYSTEM
        )
    guard.assert_not_called()
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_refuses_active_partition(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.lpar = _lpar(state="running")
    with pytest.raises(ValueError, match="inactive"):
        await delete_persistent_memory_volume(
            hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_refuses_volume_of_other_partition(guard):
    hmc = FakeHMC([_volume_entry(AssociatedPartitionId="9")])
    with pytest.raises(ValueError, match="not the selected"):
        await delete_persistent_memory_volume(
            hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_verified_absent(guard):
    hmc = FakeHMC([_volume_entry()])
    result = await delete_persistent_memory_volume(
        hmc, "lp", "example-vol", acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
    )
    assert (result.status, hmc.writes) == ("verified", [("delete", VOLUME)])


@pytest.mark.asyncio
async def test_delete_mismatch_when_still_present(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.apply_writes = False
    result = await delete_persistent_memory_volume(
        hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
    )
    assert result.status == "mismatch"
    assert isinstance(result.observed, PersistentMemoryVolume)


@pytest.mark.asyncio
async def test_delete_write_error_and_unreadable(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.write_error = HMCError("DELETE failed", 500, "")
    unknown = await delete_persistent_memory_volume(
        hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
    )
    assert unknown.status == "write-outcome-unknown"
    assert unknown.observed is not None
    hmc = FakeHMC([_volume_entry()])
    hmc.read_error_after_write = HMCError("GET failed", 503, "")
    unreadable = await delete_persistent_memory_volume(
        hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
    )
    assert unreadable.status == "readback-unavailable"


# -- fail-closed reads and doubly failed writes ---------------------------------


@pytest.mark.asyncio
async def test_create_refuses_unreadable_partition_and_counts(guard):
    hmc = FakeHMC()
    hmc.lpar = None
    with pytest.raises(ValueError, match="PartitionID"):
        await create_persistent_memory_volume(
            hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
        )
    hmc.lpar = _lpar(current=None)
    with pytest.raises(ValueError, match="CurrentDram"):
        await create_persistent_memory_volume(
            hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_volume_selector_must_be_a_non_empty_string(guard):
    with pytest.raises(TypeError, match="volume"):
        await get_persistent_memory_volume(FakeHMC(), SYSTEM, "")
    with pytest.raises(TypeError, match="volume"):
        await rename_persistent_memory_volume(
            FakeHMC(), "lp", "", "renamed", system_name_or_uuid=SYSTEM
        )


@pytest.mark.asyncio
async def test_failed_write_with_failed_readback_reports_no_observation(guard):
    error = HMCError("refused", 500, "")
    created = FakeHMC()
    created.write_error = created.read_error_after_write = error
    renamed = FakeHMC([_volume_entry()])
    renamed.write_error = renamed.read_error_after_write = error
    deleted = FakeHMC([_volume_entry()])
    deleted.write_error = deleted.read_error_after_write = error
    results = [
        await create_persistent_memory_volume(
            created, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
        ),
        await rename_persistent_memory_volume(
            renamed, "lp", VOLUME, "x", system_name_or_uuid=SYSTEM
        ),
        await delete_persistent_memory_volume(
            deleted,
            "lp",
            VOLUME,
            acknowledge_data_loss=True,
            system_name_or_uuid=SYSTEM,
        ),
    ]
    assert [(r.status, r.observed) for r in results] == [
        ("write-outcome-unknown", None)
    ] * 3
    assert all("also failed" in r.warnings[-1] for r in results)


@pytest.mark.asyncio
async def test_failed_delete_reports_whether_the_volume_is_gone(guard):
    gone = FakeHMC([_volume_entry()])

    async def delete_then_fail(_system: str, _volume: str) -> None:
        gone.volumes = []
        raise HMCError("DELETE failed", 500, "")

    gone.delete_persistent_memory_volume = delete_then_fail
    result = await delete_persistent_memory_volume(
        gone,
        "lp",
        VOLUME.lower(),
        acknowledge_data_loss=True,
        system_name_or_uuid=SYSTEM,
    )
    assert result.status == "write-outcome-unknown"
    assert "no longer lists" in result.warnings[-1]


@pytest.mark.asyncio
async def test_failed_create_and_rename_report_their_readback(guard):
    created = FakeHMC()
    created.write_error = HMCError("PUT failed", 500, "")
    renamed = FakeHMC([_volume_entry()])
    renamed.write_error = HMCError("POST failed", 500, "")
    create = await create_persistent_memory_volume(
        created, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    rename = await rename_persistent_memory_volume(
        renamed, "lp", VOLUME, "x", system_name_or_uuid=SYSTEM
    )
    assert "0 volume(s)" in create.warnings[-1]
    assert "'example-vol'" in rename.warnings[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["create", "rename", "delete"])
async def test_ownership_refusal_prevents_every_write(action):
    hmc = FakeHMC([_volume_entry()])
    refusal = AsyncMock(side_effect=PermissionError("foreign ownership token"))
    calls = {
        "create": lambda: create_persistent_memory_volume(
            hmc, "lp", "new", 256, system_name_or_uuid=SYSTEM
        ),
        "rename": lambda: rename_persistent_memory_volume(
            hmc, "lp", VOLUME, "x", system_name_or_uuid=SYSTEM
        ),
        "delete": lambda: delete_persistent_memory_volume(
            hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
        ),
    }
    with (
        patch.object(persistent, "resolve_and_authorize_lpar_mutation", refusal),
        pytest.raises(PermissionError),
    ):
        await calls[action]()
    assert hmc.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", INVALID_UUIDS + NON_STRING_UUIDS)
async def test_malformed_projected_volume_cannot_be_deleted_by_name(guard, bad):
    hmc = FakeHMC([_volume_entry(Uuid=bad)])
    with pytest.raises(ValueError):
        await delete_persistent_memory_volume(
            hmc,
            "lp",
            "example-vol",
            acknowledge_data_loss=True,
            system_name_or_uuid=SYSTEM,
        )
    assert hmc.writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", ["system", "lpar"])
@pytest.mark.parametrize("bad", [NIL, None, "malformed"])
async def test_create_refuses_conflicting_admission_identity(guard, detail, bad):
    hmc = FakeHMC()
    getattr(hmc, detail)["UUID"] = bad
    with pytest.raises(ValueError):
        await create_persistent_memory_volume(
            hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_delete_preserves_volume_spelling_after_case_only_partition_match(guard):
    hmc = FakeHMC([_volume_entry()])
    hmc.lpar["UUID"] = LPAR.lower()
    result = await delete_persistent_memory_volume(
        hmc,
        "lp",
        VOLUME.lower(),
        acknowledge_data_loss=True,
        system_name_or_uuid=SYSTEM,
    )
    assert result.status == "verified"
    assert hmc.writes == [("delete", VOLUME)]


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [NIL, VOLUME.lower(), VOLUME + " "])
async def test_rename_readback_requires_selected_volume(guard, observed):
    hmc = FakeHMC([_volume_entry()])
    hmc.get_persistent_memory_volume = AsyncMock(
        return_value=_volume_entry(Uuid=observed, Name="renamed")
    )
    result = await rename_persistent_memory_volume(
        hmc, "lp", VOLUME, "renamed", system_name_or_uuid=SYSTEM
    )
    assert result.status == (
        "verified" if observed == VOLUME.lower() else "readback-unavailable"
    )
    assert len(hmc.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["entry", "metadata", "association"])
@pytest.mark.parametrize("bad", [NIL, "invalid"])
async def test_conflicting_volume_identity_refuses_delete(guard, field, bad):
    entry = _volume_entry()
    if field == "entry":
        entry["UUID"] = bad
    elif field == "metadata":
        entry["Resource"]["Metadata"]["Atom"]["AtomID"] = bad
    else:
        entry["Resource"]["AssociatedPartition"]["href"] = f"/LogicalPartition/{bad}"
    hmc = FakeHMC([entry])
    with pytest.raises(ValueError):
        await delete_persistent_memory_volume(
            hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_create_admits_matching_system_and_partition_aliases(guard):
    hmc = FakeHMC()
    hmc.system["UUID"] = SYSTEM.upper()
    hmc.lpar["UUID"] = LPAR.lower()
    result = await create_persistent_memory_volume(
        hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
    )
    assert result.status == "verified"
    assert len(hmc.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "association",
    [
        [{"href": f"/LogicalPartition/{LPAR}"}, {"href": f"/LogicalPartition/{NIL}"}],
        {"href": f"/VirtualIOServer/{LPAR}"},
        {"href": f"https://other.test/rest/api/uom/LogicalPartition/{LPAR}"},
        {"href": f"/LogicalPartition/{NIL}/LogicalPartition/{LPAR}"},
        {"href": f"/rest/api/uom/ManagedSystem/{NIL}/LogicalPartition/{LPAR}"},
        None,
    ],
)
async def test_malformed_assignment_cannot_authorize_delete(guard, association):
    entry = _volume_entry()
    entry["Resource"]["AssociatedPartition"] = association
    hmc = FakeHMC([entry])
    with pytest.raises(ValueError):
        await delete_persistent_memory_volume(
            hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
        )
    assert hmc.writes == []


@pytest.mark.asyncio
async def test_omitted_assignment_link_keeps_numeric_authorization(guard):
    hmc = FakeHMC([_volume_entry(AssociatedPartition=None)])
    result = await delete_persistent_memory_volume(
        hmc, "lp", VOLUME, acknowledge_data_loss=True, system_name_or_uuid=SYSTEM
    )
    assert result.status == "verified"
    assert hmc.writes == [("delete", VOLUME)]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["rename", "create"])
@pytest.mark.parametrize(
    "observed,expected",
    [
        (None, "verified"),
        (LPAR.lower(), "verified"),
        (NIL, "mismatch"),
        ("bad", "readback-unavailable"),
    ],
)
async def test_assignment_readback_compares_supplied_partition(
    guard, action, observed, expected
):
    entry = _volume_entry(Name="new-vol", AssociatedPartition=None)
    if observed is not None:
        entry["Resource"]["AssociatedPartition"] = {
            "href": f"/rest/api/uom/ManagedSystem/{SYSTEM.upper()}/LogicalPartition/{observed}"
        }
    if action == "rename":
        hmc = FakeHMC([_volume_entry(AssociatedPartition=None)])
        hmc.get_persistent_memory_volume = AsyncMock(return_value=entry)
        result = await rename_persistent_memory_volume(
            hmc, "lp", VOLUME, "new-vol", system_name_or_uuid=SYSTEM
        )
    else:
        hmc = FakeHMC()
        hmc.created = entry
        result = await create_persistent_memory_volume(
            hmc, "lp", "new-vol", 256, system_name_or_uuid=SYSTEM
        )
    assert result.status == expected
    assert len(hmc.writes) == 1


@pytest.mark.asyncio
async def test_partition_filter_excludes_conflicting_association():
    entry = _volume_entry()
    entry["Resource"]["AssociatedPartition"]["href"] = f"/LogicalPartition/{NIL}"
    with patch.object(persistent, "resolve_lpar_uuid", AsyncMock(return_value=LPAR)):
        assert (
            await list_persistent_memory_volumes(FakeHMC([entry]), SYSTEM, "lp") == []
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["example-vol", VOLUME.lower()])
@pytest.mark.parametrize("operation", ["rename", "delete"])
async def test_conflicting_assignment_under_another_name_blocks_write(
    guard, selector, operation
):
    other = _volume_entry(Uuid=VOLUME.lower(), Name="other", AssociatedPartitionId="2")
    other["Resource"]["AssociatedPartition"]["href"] = f"/LogicalPartition/{NIL}"
    hmc = FakeHMC([_volume_entry(), other])
    with pytest.raises(ValueError, match="matches 2 volumes"):
        if operation == "rename":
            await rename_persistent_memory_volume(
                hmc, "lp", selector, "new-vol", system_name_or_uuid=SYSTEM
            )
        else:
            await delete_persistent_memory_volume(
                hmc,
                "lp",
                selector,
                acknowledge_data_loss=True,
                system_name_or_uuid=SYSTEM,
            )
    assert hmc.writes == []
