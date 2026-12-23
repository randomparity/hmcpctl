"""hmc_reconfigure_lpar's installer-media detach and root-disk boot (#1844, ADR 0321).

The partition's provision ledger names the medium and the root disk; the fake HMC holds
the optical mappings, the root disk mapping and the pending boot string.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from conftest import live_fixture
from unit.test_lpar_reconfigure import LPAR, OTHER, SYS, FakeHMC, _effects, _run
from unit.test_lpar_reconfigure import hmc as hmc  # noqa: PLC0414 - fixture import

from hmcpctl.errors import (
    HMCError,
    HMCTLSFingerprintError,
    HMCValidationError,
    LparUpdateError,
)
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import EffectNotApplied, OperationFailed
from hmcpctl.operations.lpar.reconfiguration import core as reconfigure
from hmcpctl.operations.lpar.reconfiguration import media as reconfigure_media
from hmcpctl.operations.lpar.reconfiguration.core import ReconfigurePatch

VIOS = "0000000c-0000-4000-d000-000000000000"
MEDIA = "hmcpctl_000000000001.iso"
DISK = "lpar_a_root"
DISK_PATH = "/vdevice/v-scsi@30000002/disk@8100000000000000"
OPTICAL_PATH = "/vdevice/v-scsi@30000004/disk@8100000000000000"
PROVISION = "00000000000000000000000000000001"
BOTH = {"boot": "root_disk", "installer_media": "detach"}


def _ledger(operation=PROVISION, key="partition", kind="partition", identity=None):
    with store.session() as conn, store.write_transaction(conn):
        store.add_ledger(
            conn,
            operation,
            key=key,
            kind=kind,
            system_uuid=SYS,
            partition_uuid=LPAR,
            identity=identity or {"lpar_uuid": LPAR, "name": "web1"},
        )


def _provisioned(media=True, disk=True):
    _ledger()
    if media:
        _ledger(
            key="installer_media",
            kind="installer_media",
            identity={"vios_uuid": VIOS, "media_name": MEDIA},
        )
    if disk:
        _ledger(
            key="root_disk",
            kind="virtual_disk",
            identity={"vios_uuid": VIOS, "vg_uuid": "vg", "disk_name": DISK},
        )


def _vscsi(slot, storage, lpar=LPAR):
    target = (
        "LogicalVolumeVirtualTargetDevice"
        if "VirtualDisk" in storage
        else "VirtualOpticalTargetDevice"
    )
    return {
        "Resource": {
            "AssociatedLogicalPartition": {"href": f"/LogicalPartition/{lpar}"},
            "ClientAdapter": {"VirtualSlotNumber": str(slot)},
            "ServerAdapter": {"AdapterName": "vhost0"},
            "TargetDevice": {target: {"LogicalUnitAddress": "0x8100000000000000"}},
            "Storage": storage,
        }
    }


class MediaHMC:
    """The VIOS and boot state, on the base fake's partition and profile."""

    def __init__(self, fake: FakeHMC):
        self.fake = fake
        self.mounted = [MEDIA]
        self.optical_client = LPAR
        self.vios = [VIOS]
        self.disk_mappings = [_vscsi(2, {"VirtualDisk": {"DiskName": DISK}})]
        self.pending: str | None = None
        self.unmount_error: Exception | None = None
        self.boot_error: Exception | None = None
        self.list_error: Exception | None = None

    async def list_vios(self, system):
        assert system == SYS
        return [{"UUID": value} for value in self.vios]

    async def list_optical_mappings(self, vios, lpar):
        assert (vios, lpar) == (VIOS, LPAR)
        if self.list_error is not None:
            raise self.list_error
        return [
            _vscsi(
                4, {"VirtualOpticalMedia": {"MediaName": name}}, self.optical_client
            )["Resource"]
            for name in self.mounted
        ]

    async def list_storage_mappings(self, vios):
        assert vios == VIOS
        return self.disk_mappings

    async def read_boot(self, _hmc, lpar, *, system_name_or_uuid):
        assert (lpar, system_name_or_uuid) == (LPAR, SYS)
        return {"pending_boot_string": self.pending}

    async def set_boot(self, _hmc, lpar, devices, *, system_name_or_uuid):
        assert (lpar, system_name_or_uuid) == (LPAR, SYS)
        self.fake.calls.append("boot")
        if self.boot_error is not None:
            raise self.boot_error
        self.pending = " ".join(devices)

    async def unmount(self, _hmc, vios, lpar, *, system_name_or_uuid, media_name):
        assert (vios, lpar, system_name_or_uuid) == (VIOS, LPAR, SYS)
        self.fake.calls.append("unmount")
        if self.unmount_error is not None:
            raise self.unmount_error
        self.mounted.remove(media_name)


@pytest.fixture
def media(hmc, monkeypatch):
    fake = MediaHMC(hmc)
    hmc.list_vios = fake.list_vios
    hmc.list_optical_mappings = fake.list_optical_mappings
    hmc.list_storage_mappings = fake.list_storage_mappings
    monkeypatch.setattr(reconfigure_media, "read_lpar_boot_order", fake.read_boot)
    monkeypatch.setattr(reconfigure_media, "set_lpar_boot_order", fake.set_boot)
    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", fake.unmount)
    return fake


def _writes(fake: MediaHMC):
    return [c for c in fake.fake.calls if c in {"boot", "unmount", "profile"}]


# ---------------------------------------------------------------------------
# Ownership from the ledger (ADR 0321 Decision 1)
# ---------------------------------------------------------------------------


def test_provision_owned_returns_the_recorded_identity():
    _provisioned()
    assert reconfigure_media.provision_owned(SYS, LPAR, "installer_media") == {
        "vios_uuid": VIOS,
        "media_name": MEDIA,
    }


def test_provision_owned_reads_only_the_requested_partitions_resources():
    _provisioned()
    with store.session() as conn, store.write_transaction(conn):
        conn.execute("UPDATE ledger SET partition_uuid = upper(partition_uuid)")
        conn.execute(
            "INSERT INTO ledger SELECT operation_id, 'other-media', kind, system_uuid, "
            "'other-partition', 'unreadable', created_at FROM ledger WHERE key='installer_media'"
        )
    assert reconfigure_media.provision_owned(SYS, LPAR, "installer_media") == {
        "vios_uuid": VIOS,
        "media_name": MEDIA,
    }


def test_provision_owned_refuses_without_a_store():
    with pytest.raises(OperationFailed, match="no operation store"):
        reconfigure_media.provision_owned(SYS, LPAR, "installer_media")


@pytest.mark.parametrize(
    "seed",
    [
        pytest.param(lambda: _provisioned(media=False), id="no-media-entry"),
        pytest.param(lambda: _ledger(), id="partition-only"),
        pytest.param(
            lambda: (_provisioned(), _ledger(operation="0" * 31 + "2")),
            id="two-provisions",
        ),
        pytest.param(
            lambda: (
                _provisioned(),
                _ledger(
                    key="second",
                    kind="installer_media",
                    identity={"vios_uuid": VIOS, "media_name": "other.iso"},
                ),
            ),
            id="two-media-entries",
        ),
        pytest.param(
            lambda: (
                _ledger(),
                _ledger(
                    key="installer_media",
                    kind="installer_media",
                    identity={"vios_uuid": VIOS},
                ),
            ),
            id="missing-field",
        ),
        pytest.param(
            lambda: (
                _ledger(
                    operation="0" * 31 + "2",
                    key="installer_media",
                    kind="installer_media",
                    identity={"vios_uuid": VIOS, "media_name": MEDIA},
                ),
                _ledger(),
            ),
            id="another-operations-media",
        ),
    ],
)
def test_provision_owned_refuses_anything_but_one_entry(seed):
    seed()
    with pytest.raises(OperationFailed):
        reconfigure_media.provision_owned(SYS, LPAR, "installer_media")


# ---------------------------------------------------------------------------
# Planning, writes and verification through the operation body
# ---------------------------------------------------------------------------


def test_boot_then_detach_are_journaled_after_the_profile_and_verified(media):
    _provisioned()
    media.pending = OPTICAL_PATH
    record = _run({"memory_mib": 1024, **BOTH})
    assert (record.state, record.outcome) == ("terminal", "completed")
    assert _effects(record) == [
        ("plan", "lpar.reconfigure_plan", "applied"),
        ("profile", "lpar.profile_write", "applied"),
        ("current", "lpar.current_config", "applied"),
        ("boot", "lpar.boot_order", "applied"),
        ("media_detach", "vios.optical_unmount", "applied"),
    ]
    assert _writes(media) == ["profile", "boot", "unmount"]
    assert (media.pending, media.mounted) == (DISK_PATH, [])
    applied = {c["field"]: c["applied"] for c in record.result["changes"]}
    assert applied == {
        "memory_mib": "live",
        "boot": "next_activation",
        "installer_media": "live",
    }
    assert record.result["observed"]["boot"] == DISK_PATH
    assert record.result["observed"]["installer_media"] == "detached"
    assert any("install had finished" in w for w in record.result["warnings"])


def test_detached_media_and_a_set_boot_order_plan_nothing(media):
    _provisioned()
    media.mounted, media.pending = [], DISK_PATH
    record = _run(BOTH)
    assert (record.outcome, record.result["changes"]) == ("completed", [])
    assert _effects(record) == [("plan", "lpar.reconfigure_plan", "applied")]
    assert _writes(media) == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda m: setattr(m, "mounted", [MEDIA, MEDIA]), "mapped 2 times"),
        (lambda m: setattr(m, "disk_mappings", []), "mapped 0 times"),
        (
            lambda m: setattr(
                m, "disk_mappings", [_vscsi("x", {"VirtualDisk": {"DiskName": DISK}})]
            ),
            "no client slot",
        ),
        (
            lambda m: setattr(m, "list_error", HMCError("down", 503)),
            "could not be read",
        ),
    ],
)
def test_planning_refusals_write_nothing(media, change, message):
    _provisioned()
    change(media)
    record = _run(BOTH)
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert message in record.warnings[-1] or message in str(record)
    assert _effects(record) == []
    assert _writes(media) == []


def test_an_unprovisioned_partition_is_refused_before_any_effect(media):
    record = _run({"installer_media": "detach"})
    assert record.outcome == "failed"
    assert _effects(record) == []


def test_a_refused_unmount_still_mapped_fails_when_nothing_else_landed(media):
    _provisioned()
    media.unmount_error = HMCError("VIOS refused", 500)
    record = _run({"installer_media": "detach"})
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert _effects(record)[-1] == (
        "media_detach",
        "vios.optical_unmount",
        "not_applied",
    )
    assert media.mounted == [MEDIA]


def _refused_detach_after_boot(media):
    _provisioned()
    media.unmount_error = HMCError("VIOS refused", 500)
    first = _run(BOTH)
    assert (first.state, first.outcome) == ("paused", "needs_attention")
    assert ("boot", "lpar.boot_order", "applied") in _effects(first)
    assert _effects(first)[-1] == (
        "media_detach",
        "vios.optical_unmount",
        "not_applied",
    )
    assert "power the partition off" in " ".join(first.result["warnings"])
    media.unmount_error = None
    return first


@pytest.mark.parametrize("client", [LPAR, LPAR.upper()])
def test_a_refused_unmount_after_the_boot_write_pauses_and_resume_retries(
    media, client
):
    _refused_detach_after_boot(media)
    media.optical_client = client
    done = _run(BOTH, continuation="resume")
    assert (done.state, done.outcome) == ("terminal", "completed")
    assert media.mounted == []
    assert _writes(media) == ["boot", "unmount", "unmount"]


@pytest.mark.parametrize(
    "change",
    [
        lambda m: setattr(m, "optical_client", LPAR + "\t"),
        lambda m: setattr(m, "optical_client", OTHER),
        lambda m: setattr(m, "list_error", HMCError("down", 503)),
        lambda m: setattr(m, "mounted", [MEDIA, MEDIA]),
    ],
)
def test_detach_retry_requires_one_readable_mapping_to_the_same_client(media, change):
    first = _refused_detach_after_boot(media)
    change(media)
    paused = _run(BOTH, continuation="resume")
    assert _writes(media) == ["boot", "unmount"]
    assert (paused.state, paused.outcome) == ("paused", "needs_attention")
    assert paused.effects == first.effects


@pytest.mark.parametrize("mounted", [[], [MEDIA.upper()]])
def test_detach_retry_observes_exact_media_already_absent(media, mounted):
    _refused_detach_after_boot(media)
    media.mounted = mounted.copy()
    done = _run(BOTH, continuation="resume")
    assert _writes(media) == ["boot", "unmount"]
    assert (done.state, done.outcome) == ("terminal", "completed")
    assert done.effects[-1].status == "applied"
    assert done.effects[-1].identity == {"vios_uuid": VIOS, "media_name": MEDIA}
    assert media.mounted == mounted


def test_an_unmount_that_errors_but_landed_is_applied(media, monkeypatch):
    _provisioned()

    async def lost_answer(_hmc, vios, lpar, *, system_name_or_uuid, media_name):
        media.mounted.remove(media_name)
        raise HMCError("timeout", 504)

    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", lost_answer)
    record = _run({"installer_media": "detach"})
    assert record.outcome == "completed"
    assert any("HTTP 504" in w for w in record.result["warnings"])


def test_a_captured_half_done_detach_past_the_guard_warns_of_the_client_adapter(
    media, monkeypatch
):
    _provisioned()
    _as_captured_on_a_running_client(media)
    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", media.unmount)
    record = _run({"installer_media": "detach"})
    assert record.outcome == "completed"
    assert media.mounted == []
    assert any("leftover client vSCSI adapter" in w for w in record.result["warnings"])


def test_an_unclassifiable_unmount_is_uncertain_and_resume_classifies_it(media):
    _provisioned()
    media.unmount_error = HMCError("timeout", 504)
    reads = iter([None, HMCError("down", 503)])

    async def flaky(vios, lpar):
        error = next(reads, None)
        if error is not None:
            raise error
        return await MediaHMC.list_optical_mappings(media, vios, lpar)

    media.fake.list_optical_mappings = flaky
    first = _run({"installer_media": "detach"})
    assert first.outcome == "needs_attention"
    assert _effects(first)[-1] == ("media_detach", "vios.optical_unmount", "uncertain")
    media.mounted = []
    done = _run({"installer_media": "detach"}, continuation="resume")
    assert done.outcome == "completed"
    assert _effects(done)[-1] == ("media_detach", "vios.optical_unmount", "applied")


def test_detach_skips_the_partition_basis(media, monkeypatch):
    _provisioned()
    plan_media = reconfigure.plan_media

    async def plan_then_halt(hmc, system_uuid, lpar_uuid, **kwargs):
        planned = await plan_media(hmc, system_uuid, lpar_uuid, **kwargs)
        # The installer halts between planning and the write: state and RMC change.
        media.fake.state, media.fake.rmc = "not activated", "inactive"
        return planned

    monkeypatch.setattr(reconfigure, "plan_media", plan_then_halt)
    record = _run({"installer_media": "detach"})
    assert record.outcome == "completed"
    assert media.mounted == []


def _as_captured_on_a_running_client(media: MediaHMC) -> None:
    """The #1844 Q5 answer: the VIOS side goes, the client adapter stays, then a 500."""
    captured = live_fixture("rest-vios-optical-unmount-running-no-rmc")

    async def unmount(_hmc, vios, lpar, *, system_name_or_uuid, media_name):
        media.fake.calls.append("unmount")
        media.mounted.remove(media_name)
        raise HMCError("possible side effect", captured["status"], captured["body"])

    media.unmount = unmount


def test_the_captured_running_unmount_is_the_half_done_detach_the_guard_refuses():
    body = live_fixture("rest-vios-optical-unmount-running-no-rmc")["body"]
    assert "REST0126" in body and "HSCL2957" in body


@pytest.mark.parametrize(
    ("state", "rmc"), [("running", "inactive"), ("open firmware", "")]
)
def test_detach_refuses_an_activated_partition_without_rmc(
    media, monkeypatch, state, rmc
):
    _provisioned()
    _as_captured_on_a_running_client(media)
    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", media.unmount)
    media.fake.state, media.fake.rmc = state, rmc
    record = _run({"installer_media": "detach"})
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "Power the partition off, then detach" in str(record)
    assert _effects(record) == []
    assert (_writes(media), media.mounted) == ([], [MEDIA])


def test_detach_rechecks_rmc_before_its_write(media, monkeypatch):
    _provisioned()
    _as_captured_on_a_running_client(media)
    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", media.unmount)
    plan_media = reconfigure.plan_media

    async def plan_then_lose_rmc(hmc, system_uuid, lpar_uuid, **kwargs):
        planned = await plan_media(hmc, system_uuid, lpar_uuid, **kwargs)
        media.fake.rmc = "inactive"
        return planned

    monkeypatch.setattr(reconfigure, "plan_media", plan_then_lose_rmc)
    record = _run(BOTH)
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert ("boot", "lpar.boot_order", "applied") in _effects(record)
    assert "media_detach" not in [key for key, _, _ in _effects(record)]
    assert media.mounted == [MEDIA]


def test_sync_on_refuses_pending_profile_values_with_a_boot_write(media):
    _provisioned()
    media.fake.sync = "On"
    record = _run({"memory_mib": 600, "boot": "root_disk"})
    assert record.outcome == "failed"
    assert _writes(media) == []


def test_a_rejected_boot_write_fails_without_attention(media):
    _provisioned()
    media.boot_error = LparUpdateError("refused", "rejected", 409)
    record = _run({"boot": "root_disk"})
    assert record.outcome == "failed"
    assert _effects(record)[-1] == ("boot", "lpar.boot_order", "not_applied")


def test_an_unknown_boot_write_resumes_by_the_pending_string(media):
    _provisioned()
    media.boot_error = LparUpdateError("unverified", "unknown", 500)
    first = _run({"boot": "root_disk"})
    assert _effects(first)[-1] == ("boot", "lpar.boot_order", "uncertain")
    media.pending, media.boot_error = DISK_PATH, None
    done = _run({"boot": "root_disk"}, continuation="resume")
    assert (done.outcome, _effects(done)[-1][2]) == ("completed", "applied")


# ---------------------------------------------------------------------------
# Writes and classifiers in isolation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "legs,pending,mounted,done,evidence",
    [
        ({}, None, [MEDIA], True, {}),
        ({"boot": None, "media": None}, None, [MEDIA], True, {}),
        (
            {"boot": {"before": None, "after": DISK_PATH}},
            DISK_PATH,
            [MEDIA],
            True,
            {"boot": DISK_PATH},
        ),
        (
            {"boot": {"before": None, "after": DISK_PATH}},
            None,
            [MEDIA],
            False,
            {"boot": None},
        ),
        (
            {"media": {"vios_uuid": VIOS, "media_name": MEDIA}},
            None,
            [],
            True,
            {"installer_media": "detached"},
        ),
        (
            {"media": {"vios_uuid": VIOS, "media_name": MEDIA}},
            None,
            [MEDIA],
            False,
            {"installer_media": "mounted"},
        ),
        (
            {
                "boot": {"before": None, "after": DISK_PATH},
                "media": {"vios_uuid": VIOS, "media_name": MEDIA},
            },
            DISK_PATH,
            [],
            True,
            {"boot": DISK_PATH, "installer_media": "detached"},
        ),
        (
            {
                "boot": {"before": None, "after": DISK_PATH},
                "media": {"vios_uuid": VIOS, "media_name": MEDIA},
            },
            OPTICAL_PATH,
            [],
            False,
            {"boot": OPTICAL_PATH, "installer_media": "detached"},
        ),
    ],
)
def test_observed_reads_only_recorded_media_legs(
    media, monkeypatch, legs, pending, mounted, done, evidence
):
    media.pending, media.mounted = pending, mounted
    boot_read = AsyncMock(wraps=media.read_boot)
    media_read = AsyncMock(wraps=media.list_optical_mappings)
    monkeypatch.setattr(reconfigure_media, "read_lpar_boot_order", boot_read)
    monkeypatch.setattr(media.fake, "list_optical_mappings", media_read)
    plan = {"system_uuid": SYS, "lpar_uuid": LPAR, **legs}

    assert asyncio.run(reconfigure_media.observed(media.fake, plan)) == (done, evidence)
    assert boot_read.await_count == int(legs.get("boot") is not None)
    assert media_read.await_count == int(legs.get("media") is not None)
    assert media.fake.calls == []


@pytest.mark.parametrize(
    "error", [ValueError("no identity"), PermissionError("owner"), LookupError("gone")]
)
def test_media_write_refusals_before_the_post_are_not_applied(media, error):
    media.unmount_error = error
    plan = {
        "lpar_uuid": LPAR,
        "system_uuid": SYS,
        "media": {"vios_uuid": VIOS, "media_name": MEDIA},
    }
    write = reconfigure_media.media_write(media.fake, plan)
    with pytest.raises(EffectNotApplied):
        asyncio.run(write())


def test_media_write_reraises_when_the_listing_also_fails(media):
    media.unmount_error = HMCError("timeout", 504)
    media.list_error = HMCError("down", 503)
    plan = {
        "lpar_uuid": LPAR,
        "system_uuid": SYS,
        "media": {"vios_uuid": VIOS, "media_name": MEDIA},
    }
    with pytest.raises(HMCError, match="timeout"):
        asyncio.run(reconfigure_media.media_write(media.fake, plan)())


@pytest.mark.parametrize("failure_at", ["unmount", "readback"])
def test_media_write_propagates_tls_identity_failure_without_recovery(
    media, failure_at
):
    mismatch = HMCTLSFingerprintError("pinned certificate identity mismatch")
    media.unmount_error = (
        mismatch if failure_at == "unmount" else HMCError("unmount failed", 500)
    )
    listing = AsyncMock(return_value=[])
    if failure_at == "readback":
        listing.side_effect = mismatch
    media.fake.list_optical_mappings = listing
    plan = {
        "lpar_uuid": LPAR,
        "system_uuid": SYS,
        "media": {"vios_uuid": VIOS, "media_name": MEDIA},
    }
    with pytest.raises(HMCTLSFingerprintError) as raised:
        asyncio.run(reconfigure_media.media_write(media.fake, plan)())
    assert raised.value is mismatch
    assert listing.await_count == (0 if failure_at == "unmount" else 1)
    assert media.fake.calls == ["unmount"]


@pytest.mark.parametrize(
    ("mounted", "status"),
    [([], "applied"), ([MEDIA], "not_applied"), ([MEDIA, MEDIA], "needs_attention")],
)
def test_media_classifier(media, mounted, status):
    media.mounted = mounted
    plan = {
        "lpar_uuid": LPAR,
        "system_uuid": SYS,
        "media": {"vios_uuid": VIOS, "media_name": MEDIA},
    }
    classify = reconfigure_media.media_classifier(
        lambda _ctx: plan, lambda _c, _host: media.fake
    )
    ctx = type("Ctx", (), {"connection": "<default>", "host": "hmc.test"})()
    assert asyncio.run(classify(ctx, None)).status == status


@pytest.mark.parametrize(
    ("pending", "status"),
    [
        (DISK_PATH, "applied"),
        (OPTICAL_PATH, "not_applied"),
        ("other", "needs_attention"),
    ],
)
def test_boot_classifier(media, pending, status):
    media.pending = pending
    plan = {
        "lpar_uuid": LPAR,
        "system_uuid": SYS,
        "boot": {"before": OPTICAL_PATH, "after": DISK_PATH},
    }
    classify = reconfigure_media.boot_classifier(
        lambda _ctx: plan, lambda _c, _host: media.fake
    )
    ctx = type("Ctx", (), {"connection": "<default>", "host": "hmc.test"})()
    assert asyncio.run(classify(ctx, None)).status == status


def test_patch_accepts_only_the_literal_values():
    assert ReconfigurePatch(boot="root_disk").needs_window is False
    assert ReconfigurePatch(installer_media="detach").needs_window is True
    with pytest.raises(ValueError):
        ReconfigurePatch(boot="disk")
    with pytest.raises(ValueError):
        ReconfigurePatch(installer_media="eject")


@pytest.mark.parametrize("drift", ["partition", "medium"])
def test_worker_checks_binding_before_planning_any_mixed_write(media, drift):
    _provisioned()
    binding = reconfigure_media.InstallerMedia(
        SYS,
        OTHER if drift == "partition" else LPAR,
        VIOS,
        "old.iso" if drift == "medium" else MEDIA,
    )
    patch = ReconfigurePatch(name="web2", installer_media="detach")
    request = engine.OperationRequest(
        "hmc_reconfigure_lpar", "agent-a", "<default>", "hmc.test", "r1", {}
    )
    listing = AsyncMock(wraps=media.fake.list_optical_mappings)
    media.fake.list_optical_mappings = listing
    result = engine.submit(
        request,
        reconfigure.reconfigure_body(
            patch,
            False,
            "sysA",
            "web1",
            authorized_media=binding,
        ),
        wait_seconds=10,
    )
    assert result.outcome == "failed"
    assert not result.effects and media.fake.name == "web1" and media.mounted == [MEDIA]
    listing.assert_not_awaited()


@pytest.mark.parametrize("drift", ["medium", "effect"])
def test_resume_classifier_checks_binding_before_accessing_the_vios(media, drift):
    _provisioned()
    first = _run({"installer_media": "detach"})
    binding = reconfigure_media.InstallerMedia(SYS, LPAR, VIOS, MEDIA)
    with store.session() as conn, store.write_transaction(conn):
        store.record_intent(
            conn,
            first.operation_id,
            "media_detach",
            "vios.optical_unmount",
            f"lpar:{OTHER if drift == 'effect' else LPAR}",
        )
        if drift == "medium":
            conn.execute("DELETE FROM ledger WHERE kind='installer_media'")
    listing = AsyncMock(wraps=media.fake.list_optical_mappings)
    media.fake.list_optical_mappings = listing
    ctx = engine.OperationContext.load(
        first.operation_id, "resume", reconfigure.media_classifiers(binding)
    )
    assert asyncio.run(ctx.reconcile())
    listing.assert_not_awaited()
    assert ctx.has_uncertain()


def test_journal_only_admission_rolls_back_an_executable_transition(media):
    _provisioned()
    first = _run({"installer_media": "detach"})
    with store.session() as conn, store.write_transaction(conn):
        store.set_state(conn, first.operation_id, "paused", "needs_attention")
    request = engine.OperationRequest(
        "hmc_reconfigure_lpar", "agent-a", "<default>", "hmc.test", "r1", {}
    )
    admission = engine.Admission(first.operation_id, journal_only=True)
    with pytest.raises(store.OperationRefused, match="cannot start a worker"):
        engine.submit(request, AsyncMock(), continuation="resume", admission=admission)
    with store.read_session() as conn:
        assert conn is not None
        assert store.read_record(conn, first.operation_id).state == "paused"


def test_replaced_record_cannot_inherit_journal_authority(media):
    _provisioned()
    first = _run({"installer_media": "detach"})
    request = engine.OperationRequest(
        "hmc_reconfigure_lpar", "agent-a", "<default>", "hmc.test", "r1", {}
    )
    admission = engine.Admission("0" * 32, journal_only=True)
    with pytest.raises(store.OperationRefused, match="changed during admission"):
        engine.submit(request, AsyncMock(), continuation="abandon", admission=admission)
    with store.read_session() as conn:
        assert conn is not None
        assert store.read_record(conn, first.operation_id).outcome == "completed"


def test_admission_and_initial_evidence_roll_back_together(media):
    request = engine.OperationRequest(
        "hmc_reconfigure_lpar", "agent-a", "<default>", "hmc.test", "r1", {}
    )
    binding = reconfigure_media.InstallerMedia(SYS, LPAR, VIOS, MEDIA).effect()
    assert binding.identity is not None
    binding.identity["media_name"] = "x" * store.MAX_IDENTITY_BYTES
    with pytest.raises(ValueError, match="bytes"):
        engine.submit(
            request,
            AsyncMock(),
            admission=engine.Admission(None, initial_effect=binding),
        )
    with store.read_session() as conn:
        assert conn is not None and store.find_operation(conn, "agent-a", "r1") is None


@pytest.mark.parametrize(
    ("write", "leg"),
    [
        (reconfigure_media.boot_write, "boot"),
        (reconfigure_media.media_write, "media"),
    ],
)
@pytest.mark.asyncio
async def test_write_requires_its_planned_leg(write, leg):
    hmc = Mock()
    with pytest.raises(HMCValidationError, match=leg):
        await write(hmc, {"lpar_uuid": LPAR, "system_uuid": SYS})()
    assert hmc.mock_calls == []


@pytest.mark.parametrize(
    ("classifier", "leg"),
    [
        (reconfigure_media.boot_classifier, "boot"),
        (reconfigure_media.media_classifier, "media"),
    ],
)
@pytest.mark.asyncio
async def test_classifier_requires_its_planned_leg_before_opening(classifier, leg):
    opener = Mock()
    classify = classifier(lambda _ctx: {"lpar_uuid": LPAR, "system_uuid": SYS}, opener)
    with pytest.raises(HMCValidationError, match=leg):
        await classify(Mock(), Mock())
    opener.assert_not_called()


@pytest.mark.parametrize("client", [OTHER, "malformed"])
def test_root_mapping_conflicting_client_blocks_boot(media, client):
    _provisioned()
    media.disk_mappings.append(_vscsi(3, {"VirtualDisk": {"DiskName": DISK}}, client))
    assert _run({"boot": "root_disk"}).outcome == "failed"
    assert _writes(media) == []


def test_root_boot_refuses_a_client_changed_by_url_parsing(media):
    _provisioned()
    client = LPAR[:8] + "\t" + LPAR[8:]
    media.disk_mappings = [_vscsi(2, {"VirtualDisk": {"DiskName": DISK}}, client)]
    assert _run({"boot": "root_disk"}).outcome == "failed"
    assert not _writes(media)


def test_root_mapping_matches_only_exact_disk_and_valid_client(media):
    _provisioned()
    media.disk_mappings = [
        _vscsi(3, {"VirtualDisk": {"DiskName": DISK.upper()}}),
        _vscsi(2, {"VirtualDisk": {"DiskName": DISK}}, LPAR.upper()),
    ]
    assert _run({"boot": "root_disk"}).outcome == "completed"
    assert media.pending == DISK_PATH


@pytest.mark.asyncio
async def test_boot_uses_canonical_ledger_keys_and_original_wire_values(
    media, monkeypatch
):
    _provisioned()
    pending = AsyncMock(return_value={"pending_boot_string": None})
    monkeypatch.setattr(reconfigure_media, "read_lpar_boot_order", pending)
    boot, _ = await reconfigure_media.plan_boot(media, SYS.upper(), LPAR.upper())
    assert boot["after"] == DISK_PATH
    pending.assert_awaited_once_with(
        media, LPAR.upper(), system_name_or_uuid=SYS.upper()
    )


@pytest.mark.parametrize("case", ["wrong_field", "duplicate", "multiple", "wrapped"])
def test_root_boot_needs_one_unambiguous_disk_name(media, case):
    _provisioned()
    wrapped = {"DiskName": {"text": DISK, "@attrs": {"ksv": "V1"}}}
    if case == "wrong_field":
        media.disk_mappings = [_vscsi(2, {"VirtualDisk": {"VolumeName": DISK}})]
    elif case == "duplicate":
        media.disk_mappings.append(_vscsi(3, {"VirtualDisk": wrapped}, OTHER))
    elif case == "multiple":
        media.disk_mappings[0]["Resource"]["Storage"]["PhysicalVolume"] = {
            "VolumeName": DISK
        }
    else:
        media.disk_mappings = [_vscsi(2, {"VirtualDisk": wrapped})]
    result = _run({"boot": "root_disk"})
    if case == "wrapped":
        assert result.outcome == "completed"
        assert media.pending == DISK_PATH
    else:
        assert result.outcome == "failed"
        assert _writes(media) == []


def test_optical_target_cannot_supply_the_root_disk_path(media):
    _provisioned()
    resource = media.disk_mappings[0]["Resource"]
    resource["TargetDevice"] = {
        "VirtualOpticalTargetDevice": {"LogicalUnitAddress": "0x8100000000000000"}
    }
    result = _run({"boot": "root_disk"})
    assert result.outcome == "failed"
    assert _writes(media) == []


def test_recorded_media_accepts_case_variants_of_admission_but_keeps_guard():
    binding = reconfigure_media.InstallerMedia(SYS, LPAR, VIOS, MEDIA)
    plan = SimpleNamespace(
        key="plan",
        kind="reconfiguration",
        status="applied",
        target=f"lpar:{LPAR}",
        identity={
            "system_uuid": SYS,
            "lpar_uuid": LPAR,
            "media": {"vios_uuid": VIOS.upper(), "media_name": MEDIA},
        },
    )
    record = SimpleNamespace(
        system_uuid=SYS.upper(),
        partition_uuid=LPAR.upper(),
        effects=(binding.effect(), plan),
    )
    assert reconfigure_media.recorded_media(
        record, plan_key=plan.key, plan_kind=plan.kind
    ) == ((SYS.upper(), LPAR.upper()), binding)
    plan.target = f"lpar:{OTHER}"
    with pytest.raises(OperationFailed, match="guard"):
        reconfigure_media.recorded_media(record, plan_key=plan.key, plan_kind=plan.kind)


def test_saved_guard_and_media_preserve_case_but_detect_a_second_owner():
    _provisioned()
    media = reconfigure_media.InstallerMedia.from_ledger(SYS.upper(), LPAR.upper())
    media.check_plan(
        {
            "system_uuid": SYS,
            "lpar_uuid": LPAR,
            "media": {"vios_uuid": VIOS.upper(), "media_name": MEDIA},
        }
    )
    with pytest.raises(OperationFailed):
        media.check_plan(
            {
                "system_uuid": SYS,
                "lpar_uuid": LPAR,
                "media": {"vios_uuid": VIOS, "media_name": MEDIA.upper()},
            }
        )
    with store.session() as conn, store.write_transaction(conn):
        store.add_ledger(
            conn,
            "other",
            key="partition",
            kind="partition",
            system_uuid=SYS.upper(),
            partition_uuid=LPAR.upper(),
            identity={"lpar_uuid": LPAR},
        )
    with pytest.raises(OperationFailed, match="multiple"):
        reconfigure_media.InstallerMedia.from_ledger(SYS, LPAR)


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("client", [LPAR + "\n", LPAR + ";bad", OTHER])
def test_optical_planning_requires_the_original_client(media, reverse, client):
    _provisioned()
    rows = [
        _vscsi(4, {"VirtualOpticalMedia": {"MediaName": MEDIA}}, client)["Resource"],
        _vscsi(5, {"VirtualOpticalMedia": {"MediaName": "other.iso"}})["Resource"],
    ]
    media.fake.list_optical_mappings = AsyncMock(
        return_value=rows[::-1] if reverse else rows
    )
    assert _run({"installer_media": "detach"}).outcome == "failed"
    assert not _writes(media)


@pytest.mark.parametrize("fault", ["duplicate", "client_link"])
def test_ambiguous_optical_evidence_keeps_detach_uncertain(media, monkeypatch, fault):
    _provisioned()

    async def interrupted(*args, **kwargs):
        media.fake.calls.append("unmount")
        if fault == "duplicate":
            media.mounted = [MEDIA, MEDIA]
        else:
            rows = await media.list_optical_mappings(VIOS, LPAR)
            rows[0]["AssociatedLogicalPartition"]["href"] += "\n"
            media.fake.list_optical_mappings = AsyncMock(return_value=rows)
        raise HMCError("lost reply")

    monkeypatch.setattr(reconfigure_media, "unmount_optical_media", interrupted)
    first = _run({"installer_media": "detach"})
    assert first.effects[-1].status == "uncertain"
    resumed = _run({"installer_media": "detach"}, continuation="resume")
    assert resumed.effects[-1].status == "uncertain"
    assert _writes(media) == ["unmount"]


@pytest.mark.parametrize("retry", [False, True])
def test_media_reconciliation_compares_validated_target_and_preserves_journal(
    media, retry
):
    _provisioned()
    first = _run({"installer_media": "detach"})
    binding = reconfigure_media.InstallerMedia(SYS, LPAR, VIOS, MEDIA)
    with store.session() as conn, store.write_transaction(conn):
        store.record_intent(
            conn,
            first.operation_id,
            "media_detach",
            "vios.optical_unmount",
            f"lpar:{LPAR.upper()}",
        )
        original = conn.execute(
            "SELECT digest, request_json FROM operations"
        ).fetchone()
        store.set_state(conn, first.operation_id, "paused", "needs_attention")
    if retry:
        media.mounted = [MEDIA]
    ctx = engine.OperationContext.load(
        first.operation_id, "resume", reconfigure.media_classifiers(binding)
    )
    assert not asyncio.run(ctx.reconcile())
    if retry:
        assert (
            _run({"installer_media": "detach"}, continuation="resume").outcome
            == "completed"
        )
        assert not media.mounted
    with store.read_session() as conn:
        assert (
            conn.execute("SELECT digest, request_json FROM operations").fetchone()
            == original
        )
        effects = store.load_effects(conn, first.operation_id)
    assert effects["plan"] == first.effects[0]
    assert effects["media_detach"].target == f"lpar:{LPAR.upper()}"
    assert effects["media_detach"].identity == {"vios_uuid": VIOS, "media_name": MEDIA}
