"""hmc_reconfigure_lpar's added and detached virtual disks (ADR 0322, #1846).

An add creates, maps and ledger-owns a disk, then force-saves the default profile so
the client adapter survives a profile activation; a detach removes only the one
planned mapping. The fake HMC models one VIOS with one volume group.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from resource_uuid_cases import INVALID_UUIDS, MIXED, NON_STRING_UUIDS, VALID_UUIDS
from unit.test_lpar_reconfigure import ARGS, LPAR, OTHER, SYS, FakeHMC, _effects
from unit.test_lpar_reconfigure import hmc as base_hmc  # noqa: F401 - a fixture

from hmcpctl.errors import HMCError, HMCValidationError
from hmcpctl.jobs import job_outcome
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import OperationRequest
from hmcpctl.operations.lpar.profiles import persist as profile_persist
from hmcpctl.operations.lpar.profiles.core import (
    PartitionProfileOutcome,
    ProfileOverwrite,
)
from hmcpctl.operations.lpar.reconfiguration import core as reconfigure
from hmcpctl.operations.lpar.reconfiguration.core import ReconfigurePatch

VIOS = "0000000c-0000-4000-8000-000000000000"
VG = "0000000c-0000-4000-9000-000000000000"
ADD = {"vios_uuid": VIOS, "vg_uuid": VG, "name": "data1", "capacity_mib": 2048}


def _mapping(name, lpar, adapter, target="vtscsi0"):
    return {
        "Resource": {
            "ServerAdapter": {"AdapterName": adapter},
            "TargetDevice": {
                "LogicalVolumeVirtualTargetDevice": {"TargetName": target}
            },
            "AssociatedLogicalPartition": {
                "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{lpar.upper()}"
            },
            "Storage": {"VirtualDisk": {"DiskName": name}},
        }
    }


def _profile_entry(name, slots):
    adapters = [{"VirtualSlotNumber": str(slot)} for slot in slots]
    return {
        "Resource": {
            "ProfileName": name,
            "IOConfigurationInstance": {
                "ProfileVirtualIOAdapters": {
                    "ProfileVirtualIOAdapterSubclass": {
                        "ProfileVirtualSCSIClientAdapter": adapters
                    }
                }
            },
        }
    }


class StorageMixin:
    """VIOS storage, client adapters and the profile feed the save reads back."""

    def storage(self):
        self.disks = {"root1"}
        # (disk name, client lpar, server adapter, client slot)
        self.maps = [("root1", LPAR, "vhost0", 2), ("shared", OTHER, "vhost1", 2)]
        self.saved_slots = {2}
        self.recovery = []
        self.level = "1060"
        self.disk_error = None
        self.free_gib = 100

    async def list_volume_groups(self, vios):
        assert vios == VIOS
        disks = [{"DiskName": name} for name in sorted(self.disks)]
        resource = {
            "GroupName": "datavg",
            "FreeSpace": str(self.free_gib),
            "VirtualDisks": {"VirtualDisk": disks},
        }
        return [{"UUID": VG, "Resource": resource}]

    async def create_virtual_disk(self, vios, vg, name, capacity):
        assert (vios, vg, capacity) == (VIOS, VG, 2048)
        self.calls.append(f"create {name}")
        if self.disk_error is not None:
            raise self.disk_error
        self.disks.add(name)

    async def map_storage_to_lpar(self, vios, kind, name, lpar, target):
        assert (vios, kind, target) == (VIOS, "VirtualDisk", None)
        self.calls.append(f"map {name}")
        slot = 2 + sum(1 for m in self.maps if m[1] == lpar)
        self.maps.append((name, lpar, f"vhost{len(self.maps)}", slot))

    async def list_storage_mappings(self, vios, lpar=None):
        assert vios == VIOS and lpar is None
        return [_mapping(n, lpar_, a) for n, lpar_, a, _ in self.maps]

    async def delete_storage_mapping(self, vios, mapping_id, lpar):
        self.calls.append(f"detach {mapping_id}")
        self.maps = [
            m
            for m in self.maps
            if not (f"{m[2]}/vtscsi0" == mapping_id and m[1] == lpar)
        ]

    async def get_console_info(self):
        info = {"Version": "10", "Release": "3", "ServicePackName": self.level}
        return {"Resource": {"VersionInfo": info}}

    async def list_child(self, parent, uuid, child):
        assert (parent, uuid) == ("LogicalPartition", LPAR)
        if child == "LogicalPartitionProfile":
            return [_profile_entry("default", self.saved_slots)] + [
                _profile_entry(name, ()) for name in self.recovery
            ]
        if child != "VirtualSCSIClientAdapter":
            return []
        slots = [slot for _, lpar, _, slot in self.maps if lpar == uuid]
        return [{"Resource": {"VirtualSlotNumber": str(slot)}} for slot in slots]


@pytest.fixture
def hmc(base_hmc, monkeypatch):  # noqa: F811 - the fixture, by parameter name
    fake = base_hmc
    fake.__class__ = type("DiskHMC", (StorageMixin, FakeHMC), {})
    fake.storage()
    fake.saves = []

    async def read(hmc, lpar_name_or_uuid, profile_selector, *, system_name_or_uuid):
        assert (system_name_or_uuid, lpar_name_or_uuid, profile_selector) == (
            SYS,
            LPAR,
            "default",
        )
        return SimpleNamespace(etag=f"E{fake.etag}")

    async def save(hmc, lpar_name_or_uuid, name, *, system_name_or_uuid, **kwargs):
        fake.calls.append("save")
        fake.saves.append(kwargs)
        fake.recovery.append(f"hmcprec-{len(fake.recovery):016x}")
        fake.saved_slots = {
            slot
            for _, lpar_name_or_uuid, _, slot in fake.maps
            if lpar_name_or_uuid == LPAR
        }
        return PartitionProfileOutcome(
            action="save",
            system_uuid=SYS,
            partition_uuid=LPAR,
            partition_type="LogicalPartition",
            profile_name="default",
            profile_uuid=None,
            execution="unknown",
            requested_change="unverified",
            job=job_outcome("save-job", {"Resource": {"Status": "RUNNING"}}),
            recovery_verified=True,
            error=None,
        )

    async def vios_on(_hmc, vios, *, system_name_or_uuid):
        if (vios, system_name_or_uuid) != (VIOS, SYS):
            raise LookupError("VIOS is not on the system")
        return vios

    monkeypatch.setattr(reconfigure, "resolve_vios_uuid", vios_on)
    monkeypatch.setattr(profile_persist, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(profile_persist, "POLL_SECONDS", 0)
    monkeypatch.setattr(profile_persist, "read_partition_profile", read)
    monkeypatch.setattr(profile_persist, "save_current_partition_profile", save)
    return fake


def _run(patch, *, continuation="none", allow_disruption=False):
    model = ReconfigurePatch(**patch)
    request = OperationRequest(
        "hmc_reconfigure_lpar",
        "agent-a",
        "<default>",
        "hmc.test",
        "d1",
        {**ARGS, "patch": patch, "allow_disruption": allow_disruption},
    )
    return engine.submit(
        request,
        reconfigure.reconfigure_body(model, allow_disruption, "sysA", "web1"),
        continuation=continuation,
        wait_seconds=10,
        classifiers=reconfigure.RECONFIGURE_CLASSIFIERS,
    )


def _ledger():
    with store.read_session() as conn:
        return store.ledger_entries(conn, "virtual_disk", SYS)


def _writes(fake):
    return [c for c in fake.calls if c != "authorize"]


# ---------------------------------------------------------------------------
# The patch model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("disks", "message"),
    [
        ({}, "at least one add or detach"),
        ({"add": [ADD, ADD]}, "same VIOS and disk name twice"),
        ({"add": [ADD], "detach": [{"vios_uuid": VIOS, "name": "data1"}]}, "twice"),
        ({"add": [{**ADD, "capacity_mib": 1000}]}, "multiple of 1024"),
        ({"add": [{**ADD, "name": "a" * 16}]}, "limits backing-device names"),
        ({"add": [{**ADD, "name": " "}]}, "must not be blank"),
        ({"add": [{**ADD, "vios_uuid": "vios1"}]}, "pattern"),
        ({"add": [{**ADD, "name": f"d{i}"} for i in range(5)]}, "at most 4"),
    ],
)
def test_the_patch_refuses_malformed_disks(disks, message):
    with pytest.raises(ValueError, match=message):
        ReconfigurePatch(disks=disks)


@pytest.mark.parametrize(
    "other", [{"boot": "root_disk"}, {"installer_media": "detach"}]
)
def test_an_add_cannot_share_a_patch_with_the_installer_legs(other):
    with pytest.raises(ValueError, match="split the patch"):
        ReconfigurePatch(disks={"add": [ADD]}, **other)
    ReconfigurePatch(disks={"detach": [{"vios_uuid": VIOS, "name": "x"}]}, **other)


def test_disks_need_the_window_and_their_tools():
    patch = ReconfigurePatch(
        disks={"add": [ADD], "detach": [{"vios_uuid": VIOS, "name": "root1"}]}
    )
    assert patch.needs_window
    assert reconfigure.delegated_tools(patch) == (
        "hmc_create_virtual_disk",
        "hmc_map_storage_to_lpar",
        "hmc_save_current_partition_profile",
        "hmc_detach_storage_mapping",
    )
    assert reconfigure.disk_vios_uuids(patch, "hmc_create_virtual_disk") == (VIOS,)
    assert reconfigure.disk_vios_uuids(patch, "hmc_modify_lpar") == ()
    assert reconfigure.delegated_tools(ReconfigurePatch(name="x")) == (
        "hmc_modify_lpar",
        "hmc_rename_lpar",
    )


def test_the_largest_patch_fits_the_recorded_plan():
    adds = [{**ADD, "name": f"{i}" * 15} for i in range(4)]
    detaches = [{"vios_uuid": VIOS, "name": f"{i + 4}" * 15} for i in range(4)]
    disks = {
        "add": [{**a, "vios_uuid": VIOS, "vg_uuid": VG} for a in adds],
        "detach": [{**d, "mapping_id": "vhost1023/vtscsi1023"} for d in detaches],
    }
    plan = {
        "basis": {"name": "n" * 256},
        "changes": reconfigure._disk_changes(disks, True),
        "disks": disks,
        "save": "p" * 31,
        "system_uuid": SYS,
        "lpar_uuid": LPAR,
        "profile_uuid": SYS,
        "profile_name": "p" * 31,
        "profile_etag": "e" * 64,
        "rename": {"before": "n" * 256, "after": "m" * 256},
    }
    assert len(json.dumps(plan, sort_keys=True)) < store.MAX_IDENTITY_BYTES


# ---------------------------------------------------------------------------
# Adds
# ---------------------------------------------------------------------------


def test_an_add_creates_maps_owns_and_saves_the_default_profile(hmc):
    hmc.state = "not activated"
    record = _run({"disks": {"add": [ADD]}})
    assert (record.state, record.outcome) == ("terminal", "completed"), record.warnings
    assert _writes(hmc) == ["create data1", "map data1", "save"]
    assert _effects(record)[1:] == [
        ("disk:0", "vios.virtual_disk", "applied"),
        ("map:0", "vios.storage_map", "applied"),
        ("profile_save", "lpar.profile_save", "applied"),
    ]
    assert [(op, lpar, ident) for op, lpar, ident in _ledger()] == [
        (
            record.operation_id,
            LPAR,
            {"vios_uuid": VIOS, "vg_uuid": VG, "disk_name": "data1"},
        )
    ]
    assert hmc.saves == [
        {"overwrite": ProfileOverwrite("E1"), "exclusive_writer_window": True}
    ]
    change = record.result["changes"][0]
    assert (change["field"], change["applied"], change["after"]["name"]) == (
        "disks.add",
        "profile",
        "data1",
    )
    assert any("hmcprec-0000000000000000" in w for w in record.result["warnings"])


def test_an_add_to_a_running_partition_is_live(hmc):
    record = _run({"disks": {"add": [ADD]}})
    assert record.outcome == "completed"
    assert record.result["changes"][0]["applied"] == "live"


@pytest.mark.parametrize(
    ("state", "rmc"), [("running", "inactive"), ("open firmware", "inactive")]
)
def test_an_add_to_an_activated_partition_needs_rmc(hmc, state, rmc):
    hmc.state, hmc.rmc = state, rmc
    record = _run({"disks": {"add": [ADD]}})
    assert (record.outcome, record.effects) == ("failed", ())
    assert "running with RMC active" in record.warnings[0]


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        (lambda f: f.disks.add("data1"), "already has a virtual disk"),
        (lambda f: setattr(f, "level", "1050"), "10.3.1060"),
        (lambda f: setattr(f, "free_gib", 1), "GiB free"),
        (
            lambda f: f.profile.find(".//{*}DesiredMemory").__setattr__("text", "1024"),
            "desired memory differs",
        ),
    ],
)
def test_add_refusals_write_nothing(hmc, setup, message):
    setup(hmc)
    record = _run({"disks": {"add": [ADD]}})
    assert (record.outcome, record.effects) == ("failed", ())
    assert message in record.warnings[0]
    assert _writes(hmc) == []


def test_a_vios_on_another_managed_system_is_refused(hmc):
    other = {**ADD, "vios_uuid": "0000000d-0000-4000-8000-000000000000"}
    record = _run({"disks": {"add": [other]}})
    assert (record.outcome, record.effects) == ("failed", ())
    assert "is not on managed system" in record.warnings[0]


def test_a_volume_group_missing_from_the_vios_is_refused(hmc):
    record = _run({"disks": {"add": [{**ADD, "vg_uuid": SYS}]}})
    assert "is not on VIOS" in record.warnings[0]


def test_an_add_with_a_pending_change_is_refused(hmc):
    hmc.state, hmc.rmc = "running", "active"
    record = _run({"memory_mib": 2048, "disks": {"add": [ADD]}})
    assert (record.outcome, record.effects) == ("failed", ())
    assert "pending_activation" in record.warnings[0]


def test_a_failed_save_pauses_with_the_disk_owned_and_warns(hmc, monkeypatch):
    hmc.state = "not activated"

    async def refused(*_args, **_kwargs):
        return PartitionProfileOutcome(
            action="save",
            system_uuid=SYS,
            partition_uuid=LPAR,
            partition_type="LogicalPartition",
            profile_name="default",
            profile_uuid=None,
            execution="rejected",
            requested_change="unverified",
            job=None,
            recovery_verified=False,
            error="refused",
        )

    monkeypatch.setattr(profile_persist, "save_current_partition_profile", refused)
    record = _run({"disks": {"add": [ADD]}})
    assert record.outcome == "needs_attention"
    assert _effects(record)[-1] == ("profile_save", "lpar.profile_save", "not_applied")
    assert len(_ledger()) == 1
    [warning] = [w for w in record.result["warnings"] if "configuration only" in w]
    assert "resume to save" not in warning
    assert "hmc_save_current_partition_profile" in warning


def test_resume_after_a_refused_save_never_submits_the_save_again(hmc, monkeypatch):
    hmc.state = "not activated"
    saves = []

    async def refused(*_args, **_kwargs):
        saves.append("save")
        return PartitionProfileOutcome(
            action="save",
            system_uuid=SYS,
            partition_uuid=LPAR,
            partition_type="LogicalPartition",
            profile_name="default",
            profile_uuid=None,
            execution="rejected",
            requested_change="unverified",
            job=None,
            recovery_verified=False,
            error="refused",
        )

    monkeypatch.setattr(profile_persist, "save_current_partition_profile", refused)
    assert _run({"disks": {"add": [ADD]}}).outcome == "needs_attention"
    resumed = _run({"disks": {"add": [ADD]}}, continuation="resume")
    assert resumed.outcome == "needs_attention"
    assert saves == ["save"]


def test_resume_after_an_uncertain_disk_classifies_ledgers_and_saves(hmc):
    hmc.state = "not activated"
    hmc.disk_error = HMCError("lost reply")
    record = _run({"disks": {"add": [ADD]}})
    assert record.outcome == "needs_attention"
    assert _ledger() == []
    hmc.disk_error = None
    hmc.disks.add("data1")  # the lost reply's write had landed
    record = _run({"disks": {"add": [ADD]}}, continuation="resume")
    assert (record.state, record.outcome) == ("terminal", "completed")
    assert _writes(hmc).count("create data1") == 1
    assert len(_ledger()) == 1


def test_resume_after_an_uncertain_save_classifies_by_readback(hmc, monkeypatch):
    hmc.state = "not activated"
    real = profile_persist.save_current_partition_profile

    async def raised_after_landing(*args, **kwargs):
        await real(*args, **kwargs)
        hmc.saved_slots = set()
        raise HMCError("job status misread")

    monkeypatch.setattr(
        profile_persist, "save_current_partition_profile", raised_after_landing
    )
    record = _run({"disks": {"add": [ADD]}})
    assert record.outcome == "needs_attention"
    assert _effects(record)[-1][2] == "uncertain"
    assert any(
        "step=save, the helper raised HMCError, codes=none" in w
        for w in record.result["warnings"]
    )
    hmc.saved_slots = {2, 3}
    record = _run({"disks": {"add": [ADD]}}, continuation="resume")
    assert (record.state, record.outcome) == ("terminal", "completed")
    assert _writes(hmc).count("save") == 1


async def _classify(kind, effect_key, plan, ctx_partition=(SYS, LPAR), *, target=None):
    if target is None:
        target = (
            f"lpar:{ctx_partition[1]}"
            if kind == "vios.storage_map"
            else f"vios:{VIOS.upper()}"
        )
    effect = SimpleNamespace(
        key=effect_key, kind=kind, target=target, status="uncertain"
    )
    ctx = SimpleNamespace(
        connection="<default>",
        host="hmc.test",
        partition=ctx_partition,
        operation_id="op-1",
        recorded=lambda key: SimpleNamespace(
            status="applied",
            identity=plan,
            kind=reconfigure.PLAN_KIND,
            target=f"lpar:{ctx_partition[1]}",
        ),
    )
    return await reconfigure.RECONFIGURE_CLASSIFIERS[kind](ctx, effect)


def _disk_plan(**extra):
    return {
        "system_uuid": SYS,
        "lpar_uuid": LPAR,
        "profile_patch": None,
        "current": None,
        "rename": None,
        "disks": {
            "add": [{**ADD}],
            "detach": [
                {"vios_uuid": VIOS, "name": "root1", "mapping_id": "vhost0/vtscsi0"}
            ],
        },
        **extra,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("disk_leg", [{}, {"disks": None}])
@pytest.mark.parametrize(
    ("kind", "key"),
    [
        ("vios.virtual_disk", "disk:0"),
        ("vios.storage_map", "map:0"),
        ("vios.storage_unmap", "unmap:0"),
    ],
)
async def test_disk_classifiers_refuse_plan_without_disk_leg(
    monkeypatch, disk_leg, kind, key
):
    def unexpected_client(*args):
        pytest.fail("disk classifier opened an HMC client before validating its plan")

    monkeypatch.setattr(reconfigure, "open_client", unexpected_client)
    with pytest.raises(HMCValidationError, match="disk leg"):
        await _classify(kind, key, {"lpar_uuid": LPAR, **disk_leg})


@pytest.mark.parametrize(
    ("leg", "fault"),
    [
        (leg, fault)
        for leg in ("add", "detach")
        for fault in (
            "unreadable",
            "target",
            "missing",
            "invalid",
            "client_link",
            "missing_id",
            "duplicate",
            "foreign",
            "kind",
            "pool",
            "disk_parent",
            "group_parent",
            "empty_link",
            "truncated",
            "conflict",
            "before",
            "after",
        )
    ]
    + [("detach", "reused"), ("detach", "changed"), ("add", "group")],
)
def test_resume_keeps_uncertain_mapping_on_inconclusive_inventory(
    hmc, monkeypatch, leg, fault
):
    hmc.state = "not activated"
    item = ADD if leg == "add" else {"vios_uuid": VIOS, "name": "root1"}
    patch = {"disks": {leg: [item]}}
    original_map = hmc.map_storage_to_lpar

    async def interrupted(*args):
        if leg == "add":
            await original_map(*args)
        else:
            hmc.calls.append("detach")
        raise HMCError("lost response")

    method = "map_storage_to_lpar" if leg == "add" else "delete_storage_mapping"
    monkeypatch.setattr(hmc, method, interrupted)
    first = _run(patch)
    assert first.effects[-1].status == "uncertain"
    before = _writes(hmc)
    listing = hmc.list_storage_mappings

    async def unreadable(vios):
        rows = await listing(vios)
        target = rows[-1 if leg == "add" else 0]["Resource"]
        if fault == "missing_id":
            del target["TargetDevice"]
        elif fault == "missing":
            del target["AssociatedLogicalPartition"]
        elif fault == "invalid":
            target["AssociatedLogicalPartition"]["href"] = "/LogicalPartition/bad"
        elif fault == "client_link":
            target["AssociatedLogicalPartition"]["href"] += "\n"
        elif fault == "unreadable":
            del target["Storage"]
            del target["ServerAdapter"]["AdapterName"]
        elif fault == "target":
            target["TargetDevice"] = {"PhysicalVolumeVirtualTargetDevice": {}}
        elif fault == "pool":
            _pool(target, item["name"])
        elif fault == "kind":
            target["Storage"] = {"PhysicalVolume": {"VolumeName": item["name"]}}
            target["TargetDevice"] = {
                "PhysicalVolumeVirtualTargetDevice": {"TargetName": "vtscsi0"}
            }
        elif fault == "duplicate":
            rows.append({"Resource": target})
        elif fault == "foreign":
            target["AssociatedLogicalPartition"]["href"] = f"/LogicalPartition/{OTHER}"
        elif fault == "reused":
            target["Storage"]["VirtualDisk"]["DiskName"] = "different"
        elif fault == "changed":
            target["ServerAdapter"]["AdapterName"] = "vhost8"
        elif fault in ("disk_parent", "group_parent"):
            disk = target["Storage"]["VirtualDisk"]
            link = f"/rest/api/uom/VirtualIOServer/{OTHER}/VolumeGroup/{VG}"
            if fault == "disk_parent":
                disk["@attrs"] = {"href": f"{link}/VirtualDisk/{item['name']}"}
            else:
                disk["VolumeGroup"] = {"href": link, "rel": "related"}
        elif fault in ("truncated", "conflict", "empty_link"):
            _contradictory_groups(target, item["name"], fault)
        elif fault == "group":
            target["Storage"]["VirtualDisk"]["href"] = (
                f"/VolumeGroup/{OTHER}/VirtualDisk/{item['name']}"
            )
        else:
            conflict = _mapping("other", OTHER, target["ServerAdapter"]["AdapterName"])
            rows.insert(0 if fault == "before" else len(rows), conflict)
        return rows

    monkeypatch.setattr(hmc, "list_storage_mappings", unreadable)
    resumed = _run(patch, continuation="resume")
    assert _writes(hmc) == before
    assert resumed.outcome == "needs_attention"
    assert resumed.effects[-1].status == "uncertain"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "key", "target"),
    [
        ("vios.storage_map", "map:0", f"lpar:{OTHER}"),
        ("vios.storage_unmap", "unmap:0", f"lpar:{VIOS}"),
        ("vios.virtual_disk", "disk:0", f"vios:{OTHER}"),
    ],
)
async def test_disk_classifiers_refuse_wrong_guard_or_target(hmc, kind, key, target):
    with pytest.raises(HMCValidationError, match="target"):
        await _classify(kind, key, _disk_plan(), target=target)
    with pytest.raises(HMCValidationError, match="guard"):
        await _classify(kind, key, _disk_plan(), ctx_partition=(SYS, OTHER))
    assert not _writes(hmc)


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [LPAR, LPAR.upper()])
async def test_disk_map_and_unmap_classifiers(hmc, saved):
    plan = _disk_plan(lpar_uuid=saved)
    assert (
        await _classify("vios.virtual_disk", "disk:0", plan)
    ).status == "not_applied"
    assert (await _classify("vios.storage_map", "map:0", plan)).status == "not_applied"
    assert (
        await _classify("vios.storage_unmap", "unmap:0", plan)
    ).status == "not_applied"
    hmc.disks.add("data1")
    await hmc.map_storage_to_lpar(VIOS, "VirtualDisk", "data1", LPAR, None)
    await hmc.delete_storage_mapping(VIOS, "vhost0/vtscsi0", LPAR)
    disk = await _classify("vios.virtual_disk", "disk:0", plan)
    assert (disk.status, disk.identity["disk_name"]) == ("applied", "data1")
    assert (await _classify("vios.storage_map", "map:0", plan)).status == "applied"
    assert (await _classify("vios.storage_unmap", "unmap:0", plan)).status == "applied"


def _contradictory_groups(row, name, fault):
    disk = row["Storage"]["VirtualDisk"]
    prefix = f"/rest/api/uom/VirtualIOServer/{VIOS}/VolumeGroup"
    link = "" if fault == "empty_link" else f"{prefix}/{OTHER}"
    if fault == "conflict":
        link += f"/VirtualDisk/{name}"
        disk["VolumeGroup"] = {"href": f"{prefix}/{VG}", "rel": "related"}
    disk["@attrs"] = {"href": link}


def _pool(row, name):
    row["Storage"] = {"LogicalUnit": {"UnitName": name}}
    row["TargetDevice"] = {
        "SharedStoragePoolLogicalUnitVirtualTargetDevice": {"TargetName": "vtscsi8"}
    }


@pytest.mark.parametrize(
    "fault", ["truncated", "conflict", "empty_link", "client_link"]
)
@pytest.mark.parametrize("stage", ["plan", "write"])
def test_detach_refuses_inconsistent_mapping_links(hmc, fault, stage):
    hmc.state = "not activated"
    original = hmc.list_storage_mappings
    calls = 0

    async def listing(vios):
        nonlocal calls
        calls += 1
        rows = await original(vios)
        if stage == "plan" or calls > 1:
            if fault == "client_link":
                rows[0]["Resource"]["AssociatedLogicalPartition"]["href"] += ";bad"
            else:
                _contradictory_groups(rows[0]["Resource"], "root1", fault)
        return rows

    hmc.list_storage_mappings = listing
    record = _run({"disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}})
    assert record.outcome == "failed"
    assert not _writes(hmc)
    assert calls == (1 if stage == "plan" else 2)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("stage", ["plan", "write", "foreign", "mixed"])
def test_detach_requires_unique_id_across_names(hmc, reverse, stage):
    hmc.state = "not activated"
    original = hmc.list_storage_mappings
    calls = 0

    async def listing(vios):
        nonlocal calls
        calls += 1
        rows = await original(vios)
        if stage == "mixed" or (stage == "foreign" and calls > 1):
            rows.append(_mapping("root1", OTHER, "vhost2", "vtscsi2"))
        elif stage == "plan" or calls > 1:
            rows.append(_mapping("other", OTHER, "vhost0"))
        return rows[::-1] if reverse else rows

    hmc.list_storage_mappings = listing
    record = _run(
        {
            **({"name": "web2"} if stage == "mixed" else {}),
            "disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]},
        }
    )
    assert record.outcome == "failed"
    assert not _writes(hmc)
    assert calls == (1 if stage in ("plan", "mixed") else 2)


@pytest.mark.parametrize("failure", ["stale", "unavailable"])
def test_map_retry_requires_fresh_absence(hmc, monkeypatch, failure):
    hmc.state = "not activated"
    patch = {"disks": {"add": [ADD]}}

    async def interrupted(*args):
        hmc.calls.append("map data1")
        raise HMCError("lost reply")

    attach = hmc.map_storage_to_lpar
    monkeypatch.setattr(hmc, "map_storage_to_lpar", interrupted)
    assert _run(patch).effects[-1].status == "uncertain"
    resolver = reconfigure.resolve_vios_uuid
    observe = hmc.list_storage_mappings
    reads = iter([[], [_mapping("data1", LPAR, "vhost3")]])
    vioses = iter([VIOS, OTHER])

    async def resolve(*args, **kwargs):
        return next(vioses)

    async def listing(vios):
        return next(reads)

    if failure == "unavailable":
        monkeypatch.setattr(reconfigure, "resolve_vios_uuid", resolve)
    hmc.list_storage_mappings = listing
    resumed = _run(patch, continuation="resume")
    assert resumed.outcome == "needs_attention"
    assert resumed.state == "paused"
    assert _writes(hmc).count("map data1") == 1
    assert len(_ledger()) == 1
    if failure == "unavailable":
        monkeypatch.setattr(reconfigure, "resolve_vios_uuid", resolver)
        hmc.list_storage_mappings = observe
        hmc.map_storage_to_lpar = attach
        assert _run(patch, continuation="resume").outcome == "completed"
        assert _writes(hmc).count("create data1") == 1


@pytest.mark.asyncio
async def test_replay_requires_vios_on_saved_system(hmc, monkeypatch):
    async def moved(*args, **kwargs):
        return OTHER

    monkeypatch.setattr(reconfigure, "resolve_vios_uuid", moved)
    with pytest.raises(engine.OperationFailed, match="VIOS"):
        await _classify("vios.storage_map", "map:0", _disk_plan())
    assert not _writes(hmc)


@pytest.mark.parametrize("client", [*INVALID_UUIDS, *NON_STRING_UUIDS])
def test_mapping_cannot_confirm_absence_for_invalid_clients(client):
    with pytest.raises((HMCError, ValueError)):
        reconfigure._mapping_ids(
            [_mapping("data1", LPAR, "vhost1")], "data1", client, vios_uuid=VIOS
        )


@pytest.mark.parametrize("client", INVALID_UUIDS)
def test_mapping_checks_original_client_segment(client):
    row = _mapping("data1", LPAR, "vhost1")
    row["Resource"]["AssociatedLogicalPartition"]["href"] = (
        f"/LogicalPartition/{client}"
    )
    with pytest.raises((HMCError, ValueError)):
        reconfigure._mapping_ids([row], "data1", MIXED, vios_uuid=VIOS)


@pytest.mark.parametrize("container", ["Storage", "TargetDevice"])
def test_disk_matching_ignores_metadata_but_refuses_extra_devices(container):
    mapping = _mapping("data1", LPAR, "vhost1")
    device = mapping["Resource"][container]
    device["@attrs"] = {"ksv": "V1_1_0"}
    assert reconfigure._mapping_ids([mapping], "data1", LPAR, vios_uuid=VIOS) == [
        "vhost1/vtscsi0"
    ]
    device["extra"] = {}
    with pytest.raises(HMCError):
        reconfigure._mapping_ids([mapping], "data1", LPAR, vios_uuid=VIOS)


@pytest.mark.parametrize("client", VALID_UUIDS)
@pytest.mark.parametrize(
    "parent",
    [
        "",
        f"/VolumeGroup/{VG}",
        f"/rest/api/uom/VirtualIOServer/{VIOS.upper()}/VolumeGroup/{VG.upper()}",
    ],
)
def test_disk_matching_preserves_names_and_compares_client_and_parent_keys(
    client, parent
):
    rows = [_mapping("data1", client, "vhost1"), _mapping("pool", OTHER, "vhost2")]
    disk = rows[0]["Resource"]["Storage"]["VirtualDisk"]
    disk["@attrs"] = {"href": f"{parent}/VirtualDisk/data1"}
    if parent:
        disk["VolumeGroup"] = {"href": parent, "rel": "related"}
    _pool(rows[1]["Resource"], "unrelated")
    assert reconfigure._mapping_ids(rows, "data1", client, vios_uuid=VIOS) == [
        "vhost1/vtscsi0"
    ]
    assert not reconfigure._mapping_ids(rows, "Data1", client, vios_uuid=VIOS)


@pytest.mark.asyncio
async def test_replay_checks_group_parent_and_preserves_saved_spelling(hmc):
    plan = _disk_plan()
    plan["disks"]["add"][0]["vg_uuid"] = VG.upper()
    hmc.disks.add(ADD["name"])
    verdict = await _classify("vios.virtual_disk", "disk:0", plan)
    assert verdict.identity["vg_uuid"] == VG.upper()
    groups = await hmc.list_volume_groups(VIOS)
    groups[0]["Resource"]["AssociatedManagedSystem"] = {
        "href": f"/rest/api/uom/ManagedSystem/{OTHER}"
    }

    async def stale(vios):
        return groups

    hmc.list_volume_groups = stale
    with pytest.raises(HMCError, match="parent"):
        await _classify("vios.virtual_disk", "disk:0", plan)


@pytest.mark.asyncio
async def test_a_disk_another_operation_owns_needs_attention(hmc):
    hmc.disks.add("data1")
    with store.session() as conn, store.write_transaction(conn):
        store.add_ledger(
            conn,
            "op-other",
            key="root_disk",
            kind="virtual_disk",
            system_uuid=SYS,
            partition_uuid=LPAR,
            identity={"vios_uuid": VIOS, "vg_uuid": VG, "disk_name": "data1"},
        )
    verdict = await _classify("vios.virtual_disk", "disk:0", _disk_plan())
    assert verdict.status == "needs_attention"


@pytest.mark.parametrize(
    "disks",
    [{"add": [ADD]}, {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}],
)
def test_a_rename_with_disks_completes_and_resumes_past_the_rename(hmc, disks):
    hmc.state = "not activated"
    record = _run({"name": "web2", "disks": disks})
    assert (record.state, record.outcome) == ("terminal", "completed"), record.warnings
    assert hmc.name == "web2"
    assert _writes(hmc)[0] == "the partition name" and len(_writes(hmc)) > 1


def test_a_resume_after_the_rename_continues_to_the_disk(hmc, monkeypatch):
    hmc.state = "not activated"
    hmc.disk_error = HMCError("lost reply")
    record = _run({"name": "web2", "disks": {"add": [ADD]}})
    assert record.outcome == "needs_attention"
    hmc.disk_error = None
    record = _run({"name": "web2", "disks": {"add": [ADD]}}, continuation="resume")
    assert (record.state, record.outcome) == ("terminal", "completed"), record.warnings
    assert "data1" in hmc.disks


# ---------------------------------------------------------------------------
# Detaches
# ---------------------------------------------------------------------------


def test_a_detach_removes_only_its_mapping_and_keeps_the_disk(hmc):
    hmc.state = "not activated"
    record = _run({"disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}})
    assert (record.state, record.outcome) == ("terminal", "completed")
    assert _writes(hmc) == ["detach vhost0/vtscsi0"]
    assert [m[0] for m in hmc.maps] == ["shared"]
    assert hmc.disks == {"root1"}
    assert _ledger() == []
    assert record.result["changes"][0]["field"] == "disks.detach"


def test_a_detach_from_an_activated_partition_needs_allow_disruption(hmc):
    patch = {"disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}}
    record = _run(patch)
    assert (record.outcome, record.effects) == ("failed", ())
    assert "allow_disruption=true" in record.warnings[0]


def test_a_detach_from_an_activated_partition_with_allow_disruption(hmc):
    patch = {"disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}}
    record = _run(patch, allow_disruption=True)
    assert record.outcome == "completed"
    assert record.result["changes"][0]["applied"] == "live"


@pytest.mark.parametrize("name", ["shared", "absent"])
def test_a_detach_needs_one_mapping_to_this_partition(hmc, name):
    hmc.state = "not activated"
    record = _run({"disks": {"detach": [{"vios_uuid": VIOS, "name": name}]}})
    assert (record.outcome, record.effects) == ("failed", ())
    assert "exactly one is needed" in record.warnings[0]


def test_a_mapping_changed_since_planning_is_not_detached(hmc, monkeypatch):
    hmc.state = "not activated"
    real = reconfigure._apply

    async def moved(ctx, client, plan, wire):
        hmc.maps = [("root1", LPAR, "vhost9", 2), *hmc.maps[1:]]
        await real(ctx, client, plan, wire)

    monkeypatch.setattr(reconfigure, "_apply", moved)
    record = _run({"disks": {"detach": [{"vios_uuid": VIOS, "name": "root1"}]}})
    assert record.outcome == "failed"
    assert "no longer maps the planned disk" in record.warnings[0]
    assert _writes(hmc) == []


@pytest.mark.parametrize("has_handle", [False, True])
@pytest.mark.parametrize("legacy_record", [False, True])
@pytest.mark.parametrize("matches", [False, True])
def test_pending_force_save_is_only_reconciled_on_resume(
    hmc, monkeypatch, has_handle, legacy_record, matches
):
    hmc.state = "not activated"
    original_save = profile_persist.save_current_partition_profile

    async def pending(*args, **kwargs):
        before = set(hmc.saved_slots)
        outcome = await original_save(*args, **kwargs)
        hmc.saved_slots = before
        return replace(outcome, job=outcome.job if has_handle else None)

    monkeypatch.setattr(profile_persist, "save_current_partition_profile", pending)
    patch = {"disks": {"add": [ADD]}}
    first = _run(patch)
    assert first.outcome == "needs_attention"
    assert _effects(first)[-1] == ("profile_save", profile_persist.KIND, "uncertain")
    assert len(hmc.saves) == 1
    if legacy_record:
        with store.session() as conn, store.write_transaction(conn):
            store.record_outcome(
                conn, first.operation_id, "profile_save", "not_applied", None
            )
    if matches:
        hmc.saved_slots = {
            slot for _, partition, _, slot in hmc.maps if partition == LPAR
        }
    resumed = _run(patch, continuation="resume")
    assert len(hmc.saves) == 1
    assert len(hmc.recovery) == 1
    if matches:
        assert resumed.outcome == "completed", resumed.warnings
        assert _effects(resumed)[-1] == (
            "profile_save",
            profile_persist.KIND,
            "applied",
        )
    else:
        assert resumed.outcome == "needs_attention"
        assert _effects(resumed)[-1] == (
            "profile_save",
            profile_persist.KIND,
            "uncertain",
        )


@pytest.mark.asyncio
async def test_uncertain_add_requires_disk_inventory(hmc, monkeypatch):
    async def groups_without_disks(vios):
        return [{"UUID": VG, "Resource": {"GroupName": "datavg"}}]

    monkeypatch.setattr(hmc, "list_volume_groups", groups_without_disks)
    with pytest.raises(HMCError, match="VirtualDisks"):
        await _classify("vios.virtual_disk", "disk:0", _disk_plan())


@pytest.mark.parametrize(
    "conflict", ["duplicate", "parent", "atom", "alias", "resolution"]
)
def test_contradictory_disk_target_stops_create(hmc, monkeypatch, conflict):
    read = hmc.list_volume_groups

    async def groups(vios):
        rows = await read(vios)
        if conflict == "duplicate":
            rows.append(
                {
                    "UUID": VG.upper(),
                    "Resource": {"GroupName": "other", "VirtualDisks": {}},
                }
            )
        if conflict == "parent":
            rows[0]["Resource"]["AssociatedManagedSystem"] = {
                "href": f"/rest/api/uom/ManagedSystem/{OTHER}"
            }
        if conflict == "alias":
            rows.append(
                {
                    "UUID": OTHER,
                    "Resource": {
                        "Metadata": {"Atom": {"AtomID": VG}},
                        "VirtualDisks": {},
                    },
                }
            )
        if conflict == "atom":
            rows[0]["Resource"]["Metadata"] = {"Atom": {"AtomID": OTHER}}
        return rows

    async def wrong(*_args, **_kwargs):
        return OTHER

    if conflict == "resolution":
        monkeypatch.setattr(reconfigure, "resolve_vios_uuid", wrong)
    hmc.list_volume_groups = groups
    hmc.state = "not activated"
    assert _run({"disks": {"add": [ADD]}}).outcome == "failed"
    assert _writes(hmc) == []


def test_disk_wire_spelling_and_ledger_identity(hmc, monkeypatch):
    read, create, attach = (
        hmc.list_volume_groups,
        hmc.create_virtual_disk,
        hmc.map_storage_to_lpar,
    )
    sent = []

    async def resolve(_hmc, vios, *, system_name_or_uuid):
        sent.append(vios)
        return VIOS

    async def groups(vios):
        sent.append(vios)
        rows = await read(vios.lower())
        rows[0]["Resource"]["AssociatedManagedSystem"] = {
            "href": f"/rest/api/uom/ManagedSystem/{SYS.upper()}"
        }
        return rows

    async def disk(vios, vg, name, capacity):
        sent.extend([vios, vg])
        return await create(vios.lower(), vg.lower(), name, capacity)

    async def mapping(vios, *args):
        sent.append(vios)
        return await attach(vios.lower(), *args)

    monkeypatch.setattr(reconfigure, "resolve_vios_uuid", resolve)
    hmc.list_volume_groups = groups
    hmc.create_virtual_disk = disk
    hmc.map_storage_to_lpar = mapping
    hmc.state = "not activated"
    item = {**ADD, "vios_uuid": VIOS.upper(), "vg_uuid": VG.upper(), "name": "Data1"}
    assert _run({"disks": {"add": [item]}}).outcome == "completed"
    assert sent == [VIOS.upper(), VIOS.upper(), VIOS.upper(), VG.upper(), VIOS.upper()]
    assert _ledger()[0][2] == {"vios_uuid": VIOS, "vg_uuid": VG, "disk_name": "Data1"}


def test_case_aliases_share_capacity_but_disk_names_are_exact(hmc):
    hmc.free_gib = 3
    hmc.state = "not activated"
    second = {**ADD, "vg_uuid": VG.upper(), "name": "Data1"}
    record = _run({"disks": {"add": [ADD, second]}})
    assert record.outcome == "failed" and "free" in record.warnings[-1]
    assert _writes(hmc) == []
