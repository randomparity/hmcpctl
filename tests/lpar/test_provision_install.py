"""Installer media in hmc_provision_lpar (ADR 0191, ADR 0319, ADR 0324)."""

from __future__ import annotations

import asyncio
import itertools
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import AsyncMock

import pytest

from hmcpctl.config import parse_iso_url_allowlist
from hmcpctl.documents.lpar import LparResources
from hmcpctl.errors import TLS_IDENTITY_FAILURE, HMCError, HMCTLSFingerprintError
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import OperationRequest
from hmcpctl.operations.logical.models import EffectRecord
from hmcpctl.operations.lpar.creation.core import LparCreationResult
from hmcpctl.operations.lpar.plan import (
    PlanAdapters,
    PlanRequest,
    PlanStorage,
    PlanSystem,
    PlanTargets,
    _intended_changes,
    check_request,
)
from hmcpctl.operations.lpar.profiles.core import PartitionProfileOutcome
from hmcpctl.operations.lpar.provisioning import operation as provision_operation
from hmcpctl.operations.lpar.provisioning.build import BuildFailed
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionAdapters,
    ProvisionRequest,
    ProvisionStorage,
    _provision_step_names,
    preflight_install,
    validate_provision_install,
)
from hmcpctl.operations.lpar.provisioning.media import (
    UNVERIFIED,
    InstallMedia,
    InstallNetwork,
    InstallRoute,
    LparInstall,
    MediaMismatch,
    media_name_for,
)
from hmcpctl.operations.lpar.provisioning.operation import (
    EFFECT_KINDS,
    provision_body,
    provision_classifiers,
    request_from_arguments,
    result_from_record,
)
from hmcpctl.operations.lpar.reconfiguration import media as reconfigure_media
from hmcpctl.operations.lpar.workflow_contract import (
    DISK_LEDGER,
    MEDIA_LEDGER,
    WorkflowStep,
)
from hmcpctl.operations.virtualization.pcie import (
    PcieAssignmentUnavailableError,
    SriovLogicalPortCapabilityError,
)
from hmcpctl.server_tools.lpar.provision import delegated_tools, provision_handler
from hmcpctl.tool_catalog import TOOL_SECURITY

SYSTEM = "00000000-0000-0000-0000-0000000000a1"
LPAR = "00000000-0000-0000-0000-0000000000b2"
VIOS = "00000000-0000-0000-0000-0000000000c3"
GROUP = "00000000-0000-0000-0000-0000000000d4"
REPO_GROUP = "00000000-0000-0000-0000-0000000000e5"
PROFILE = "00000000-0000-0000-0000-0000000000a6"
MAC = "02:00:00:00:00:01"
URL = "https://media.example.test/lpar-a.iso"
OPTICAL = "/vdevice/v-scsi@30000004/disk@8100000000000000"
DISK = "/vdevice/v-scsi@30000002/disk@8100000000000000"
NETWORK = InstallNetwork(
    address="10.0.0.5/24", routes=(InstallRoute("0.0.0.0/0", "10.0.0.1"),)
)


BUILD_COMMAND = ("/opt/build/iso-chain", "container-build", "--target", "{target}")
BUILT_URL = f"https://media.example.test/iso/{'c' * 64}.iso"


def producer_result(**changes: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "format": "iso-chain-media-v1",
        "iso_sha256": "a" * 64,
        "manifest_sha256": "b" * 64,
        "iso_size": 4096,
        "distribution": "ubuntu",
        "release": "26.04.1",
        "architecture": "ppc64le",
        "mac": MAC,
        "network": {
            "address": "10.0.0.5/24",
            "routes": [{"destination": "0.0.0.0/0", "gateway": "10.0.0.1"}],
            "dns": [],
        },
    }
    result.update(changes)
    return result


INSTALL = LparInstall(
    profile="ubuntu-26.04.1",
    network=NETWORK,
    media=InstallMedia(mode="prepared", url=URL, producer_result=producer_result()),
)
BUILT_INSTALL = LparInstall(
    profile="ubuntu-26.04.1",
    network=NETWORK,
    media=InstallMedia(mode="built"),
    ssh_authorized_keys=("ssh-ed25519 AAAAC3Nza lpar-a",),
    login_user="admin",
)
REQUEST = ProvisionRequest(
    name="lpar-a",
    adapters=ProvisionAdapters(100, MAC),
    storage=ProvisionStorage(VIOS, "lv-a", vg_uuid=GROUP, capacity_mib=1024),
    resources=LparResources(min_memory=256, desired_memory=512, max_memory=1024),
    power_on=False,
    install=INSTALL,
    boot="deferred",
)


def _scsi_mapping(slot: int, backing: dict[str, Any]) -> dict[str, Any]:
    return {
        "AssociatedLogicalPartition": {
            "href": f"https://hmc.test/rest/api/uom/LogicalPartition/{LPAR}"
        },
        "ClientAdapter": {"VirtualSlotNumber": str(slot)},
        "ServerAdapter": {"VirtualSlotNumber": str(slot + 10)},
        "Storage": backing,
        "TargetDevice": {"Device": {"LogicalUnitAddress": "0x8100000000000000"}},
    }


class FakeHMC:
    """The client reads the media legs and classifiers make."""

    def __init__(self, operation_id: str = "0" * 32) -> None:
        self.config = SimpleNamespace(
            agent_id=None,
            iso_url_allowlist_entries=parse_iso_url_allowlist("media.example.test"),
            iso_build_command=BUILD_COMMAND,
        )
        self.media_name = media_name_for(operation_id)
        self.optical: list[dict[str, Any]] = []
        self.media: list[dict[str, Any]] = []
        self.pending: str | None = None
        self.groups = [
            {"UUID": GROUP, "Resource": {}},
            {
                "UUID": REPO_GROUP.upper(),
                "Resource": {
                    "MediaRepositories": {"VirtualMediaRepository": {}},
                    "VirtualDisks": {"VirtualDisk": []},
                },
            },
        ]

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def mount(self, name: str | None = None) -> None:
        backing = {"VirtualOpticalMedia": {"MediaName": name or self.media_name}}
        self.optical.append(_scsi_mapping(4, backing))

    def move_root_disk(self) -> None:
        root, repo = self.groups
        repo["Resource"]["VirtualDisks"] = root["Resource"]["VirtualDisks"]
        root["Resource"]["VirtualDisks"] = {"VirtualDisk": []}

    async def list_volume_groups(self, _vios: str) -> list[dict[str, Any]]:
        return self.groups

    async def list_optical_media(self, _vios: str, _group: str) -> list[dict]:
        return self.media

    async def list_optical_mappings(self, _vios: str, _lpar: str) -> list[dict]:
        return self.optical

    async def list_adapters(self, _lpar: str, _kind: str) -> list[dict]:
        return [
            {
                "UUID": "A0000000-ABCD-0000-8000-000000000001",
                "Resource": {"PortVLANID": "100", "MACAddress": MAC},
            }
        ]

    async def list_storage_mappings(self, _vios: str) -> list[dict]:
        return [_scsi_mapping(2, {"VirtualDisk": {"DiskName": "lv-a"}})]


class Writes:
    """The HMC writes a provision body makes, answered as a healthy HMC would."""

    def __init__(
        self, hmc: FakeHMC, monkeypatch: pytest.MonkeyPatch, creation_mock
    ) -> None:
        self.hmc = hmc
        self._creation = creation_mock(
            LparCreationResult(True, {"UUID": LPAR}, True, ())
        )
        self.calls: list[str] = []
        self.adapter_mac: str | None = MAC
        self.network_mac: list[str | None] = []
        self.upload_kwargs: dict[str, Any] = {}
        self.mount_error: Exception | None = None
        self.upload_error: Exception | None = None
        self.readback: str | None = None
        self.profile_uuid = PROFILE
        self.optical_slot: list[int | None] = []
        self.boot: list[list[str]] = []
        po = provision_operation
        patch = monkeypatch.setattr
        patch(po, "resolve_system_uuid", AsyncMock(return_value=SYSTEM))
        patch(po, "_create_and_stamp_lpar", self.create)
        patch(po, "_stamp_state", AsyncMock(return_value="ours"))
        patch(po, "_add_network", self.network)
        patch(po, "_create_disk", self.record("disk"))
        patch(po, "_map_storage", self.record("storage"))
        patch(po, "_read_change_location", AsyncMock(return_value=(None, ())))
        patch(po, "upload_iso", self.upload)
        patch(po, "mount_optical_media", self.mount)
        patch(po, "set_lpar_boot_order", self.set_boot)
        patch(po, "save_current_partition_profile", self.save)
        patch(po, "set_default_partition_profile", self.default)
        patch(po.profile_write, "profile_by_name", self.profile)
        patch(po, "readback_problem", self.problem)
        patch(po, "run_build_entry", self.build)
        self.build_requests: list[dict[str, Any]] = []
        self.build_result: dict[str, Any] = {}
        self.build_output: bytes | None = None
        self.build_error: Exception | None = None

    def record(self, name: str):
        async def write(*_args: Any, **_kwargs: Any) -> None:
            self.calls.append(name)
            if name == "disk":
                self.hmc.groups[0]["Resource"]["VirtualDisks"] = {
                    "VirtualDisk": [{"DiskName": "lv-a"}]
                }

        return write

    async def create(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls.append("create")
        return await self._creation(*_args, **_kwargs)

    async def network(self, _hmc: Any, _lpar: str, _vlan: int, mac: str | None) -> dict:
        self.calls.append("network")
        self.network_mac.append(mac)
        hex_mac = (self.adapter_mac or "").replace(":", "").upper()
        return {
            "UUID": "a0000000-abcd-0000-8000-000000000001",
            "Resource": {"MACAddress": hex_mac},
        }

    async def build(self, command: tuple[str, ...], request: bytes) -> bytes:
        self.calls.append("build")
        assert command == BUILD_COMMAND
        sent = json.loads(request)
        self.build_requests.append(sent)
        if self.build_error is not None:
            raise self.build_error
        if self.build_output is not None:
            return self.build_output
        result = producer_result(
            iso_sha256="c" * 64,
            iso_size=8192,
            mac=sent["mac"],
            operation_binding=sent["operation_binding"],
            url=BUILT_URL,
        )
        return json.dumps({**result, **self.build_result}).encode() + b"\n"

    async def upload(self, _hmc: Any, vios: str, group: str, name: str, url: str, **kw):
        self.calls.append("upload")
        self.upload_kwargs = {
            "vios": vios,
            "group": group,
            "name": name,
            "url": url,
            **kw,
        }
        if self.upload_error is not None:
            raise self.upload_error
        self.hmc.media.append({"MediaName": name})

    async def mount(self, _hmc: Any, _vios: str, _lpar: str, **kw: Any) -> None:
        self.calls.append("mount")
        if self.mount_error is not None:
            raise self.mount_error
        self.hmc.mount(kw["media_name"])

    async def set_boot(self, _hmc: Any, _lpar: str, devices: list[str], **_kw: Any):
        self.calls.append("boot_order")
        self.boot.append(devices)

    async def save(
        self, hmc, lpar_name_or_uuid, name, *, system_name_or_uuid, **_kwargs
    ):
        self.calls.append("save")
        return PartitionProfileOutcome(
            "save", SYSTEM, LPAR, "LogicalPartition", name, None
        )

    async def default(
        self,
        hmc,
        lpar_name_or_uuid,
        profile_selector,
        *,
        system_name_or_uuid,
        **_kwargs,
    ) -> Any:
        self.calls.append("default_profile")
        return PartitionProfileOutcome(
            "default",
            SYSTEM,
            LPAR,
            "LogicalPartition",
            profile_selector,
            None,
            execution="completed",
            requested_change="verified",
        )

    async def profile(self, *_args: Any) -> Any:
        return SimpleNamespace(uuid=self.profile_uuid, element=None)

    def problem(
        self, _element: Any, _request: Any, _sriov: int, slot=None
    ) -> str | None:
        self.optical_slot.append(slot)
        return self.readback


_IDS = itertools.count()


def _submit(
    writes: Writes, request: ProvisionRequest = REQUEST, continuation="none", rid=None
):
    rid = rid or f"install-{next(_IDS)}"
    operation = OperationRequest(
        "hmc_provision_lpar", "agent", "<default>", "hmc.test", rid, {"r": rid}
    )
    hmc = writes.hmc
    record = engine.submit(
        operation,
        provision_body(SYSTEM, request, lambda _c, _host: hmc),
        classifiers=provision_classifiers(request, lambda _c, _host: hmc),
        continuation=continuation,
        wait_seconds=30,
    )
    hmc.media_name = media_name_for(record.operation_id)
    return record


@pytest.fixture
def writes(monkeypatch: pytest.MonkeyPatch, creation_mock) -> Writes:
    return Writes(FakeHMC(), monkeypatch, creation_mock)


def _ledger(record) -> list[tuple[str, dict]]:
    with store.read_session() as conn:
        assert conn is not None
        entries = store.ledger_entries(conn, MEDIA_LEDGER, SYSTEM)
    return [(op, identity) for op, _p, identity in entries if op == record.operation_id]


def test_a_clean_install_run_pauses_ready_to_boot_with_the_media_first(writes):
    record = _submit(writes)

    assert (record.state, record.outcome, record.phase) == (
        "paused",
        "ready_to_boot",
        "ready_to_boot",
    )
    assert writes.calls == [
        "create",
        "network",
        "disk",
        "storage",
        "upload",
        "mount",
        "save",
        "default_profile",
        "boot_order",
    ]
    keys = [(e.key, e.kind) for e in record.effects]
    assert keys[-5:] == [
        ("upload", "vios.optical_media_upload"),
        ("mount", "vios.optical_mapping"),
        ("profile", EFFECT_KINDS["profile"]),
        ("default_profile", "lpar.default_profile"),
        ("boot_order", "lpar.boot_order"),
    ]
    name = media_name_for(record.operation_id)
    assert (
        next(e for e in record.effects if e.key == "upload").identity["vg_uuid"]
        == REPO_GROUP
    )
    assert writes.network_mac == [MAC]
    assert writes.upload_kwargs == {
        "vios": VIOS,
        "group": REPO_GROUP.upper(),
        "name": name,
        "url": URL,
        "system_name_or_uuid": SYSTEM,
        "expected_sha256": "a" * 64,
        "expected_size": 4096,
    }
    assert writes.optical_slot == [4]
    assert writes.boot == [[OPTICAL, DISK]]
    assert _ledger(record) == [
        (record.operation_id, {"vios_uuid": VIOS, "media_name": name})
    ]
    result = result_from_record(record)
    assert result.workflow_completed is True
    assert result.unverified == UNVERIFIED
    assert [step.step for step in result.steps][-7:] == [
        "bind_media",
        "upload_media",
        "mount_media",
        "save_profile",
        "profile_readback",
        "default_profile",
        "set_boot_order",
    ]
    assert result.steps[-1].step == "set_boot_order"
    assert record.next_actions == ("boot", "abandon")


def test_reconfigure_finds_the_media_and_root_disk_this_provision_recorded(writes):
    """#1844 reads exactly the ledger entries an install run writes (ADR 0321 D1)."""
    record = _submit(writes)

    media = reconfigure_media.provision_owned(SYSTEM, LPAR, MEDIA_LEDGER)
    disk = reconfigure_media.provision_owned(SYSTEM, LPAR, DISK_LEDGER)

    assert media == {
        "vios_uuid": VIOS,
        "media_name": media_name_for(record.operation_id),
    }
    assert (
        disk["vios_uuid"] == VIOS and disk["disk_name"] == REQUEST.storage.storage_name
    )


def test_an_adapter_whose_mac_differs_from_the_pin_fails_before_any_upload(writes):
    writes.adapter_mac = "02:00:00:00:00:09"

    record = _submit(writes)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "upload" not in writes.calls
    assert "does not carry the MAC the media binds" in record.warnings[0]


def test_a_digest_mismatch_uploads_nothing_and_fails(writes):
    writes.upload_error = ValueError("the downloaded ISO's SHA-256 or size differs")

    record = _submit(writes)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "mount" not in writes.calls
    upload = next(e for e in record.effects if e.key == "upload")
    assert upload.status == "not_applied"


def test_an_allowlist_narrowed_before_the_upload_fails_without_the_url(writes):
    writes.hmc.config.iso_url_allowlist_entries = parse_iso_url_allowlist(
        "other.example.test"
    )

    record = _submit(writes)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "upload" not in writes.calls
    assert "media.example.test" not in record.warnings[0]


def test_a_mount_refused_for_rest0269_fails_and_names_the_server_adapter(writes):
    writes.mount_error = HMCError("REST0269 Perform Apply profile", 500, "")

    record = _submit(writes)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "server adapter" in record.warnings[0]
    assert "save" not in writes.calls


def test_a_mount_listing_with_no_device_path_pauses_uncertain(writes, monkeypatch):
    async def mount(_hmc, _vios, _lpar, **kw):
        writes.calls.append("mount")
        writes.hmc.optical.append(
            {"Storage": {"VirtualOpticalMedia": {"MediaName": kw["media_name"]}}}
        )

    monkeypatch.setattr(provision_operation, "mount_optical_media", mount)

    record = _submit(writes)

    assert (record.state, record.outcome) == ("paused", "needs_attention")
    mount_effect = next(e for e in record.effects if e.key == "mount")
    assert mount_effect.status == "uncertain"
    assert "save" not in writes.calls


def test_a_readback_without_the_optical_slot_never_writes_the_boot_order(writes):
    writes.readback = "the saved profile has no virtual SCSI client adapter"

    record = _submit(writes)

    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert "boot_order" not in writes.calls
    result = result_from_record(record)
    assert result.steps[-1].step == "set_boot_order"
    assert result.steps[-1].status == "skipped"


def test_a_resume_after_an_uncertain_mount_classifies_by_the_mapping_listing(writes):
    writes.mount_error = HMCError("socket closed", 502, "")
    rid = f"install-{next(_IDS)}"
    first = _submit(writes, rid=rid)
    assert first.outcome == "needs_attention"

    writes.mount_error = None
    writes.hmc.media_name = media_name_for(first.operation_id)
    writes.hmc.mount()
    resumed = _submit(writes, continuation="resume", rid=rid)

    assert resumed.outcome == "ready_to_boot"
    assert writes.calls.count("mount") == 1


def _classify(hmc: FakeHMC, key: str, target: str, request=REQUEST, recorded=None):
    effect = EffectRecord(key, EFFECT_KINDS[key], target, "uncertain", None)
    classifier = provision_classifiers(request, lambda _c, _host: hmc)[effect.kind]
    ctx = SimpleNamespace(
        host="hmc.test",
        connection="<default>",
        operation_id="0" * 32,
        partition=(SYSTEM, LPAR),
        recorded=lambda k: recorded if k == "mount" else None,
    )
    return asyncio.run(classifier(ctx, effect))


@pytest.mark.parametrize(
    ("key", "target"),
    [
        ("upload", f"vios:{LPAR}"),
        ("upload", f"lpar:{VIOS}"),
        ("upload", "vios:bad"),
        ("mount", f"lpar:{VIOS}"),
        ("mount", f"vios:{LPAR}"),
        ("mount", "lpar:bad"),
    ],
)
def test_media_classifiers_require_the_bound_target_before_lookup(key, target):
    hmc = FakeHMC()
    hmc.list_volume_groups = AsyncMock()
    hmc.list_optical_mappings = AsyncMock()
    assert _classify(hmc, key, target).status == "needs_attention"
    hmc.list_volume_groups.assert_not_awaited()
    hmc.list_optical_mappings.assert_not_awaited()


def test_the_upload_classifier_reads_the_repository_by_name():
    hmc = FakeHMC()
    assert _classify(hmc, "upload", f"vios:{VIOS}").status == "not_applied"
    hmc.media = [{"MediaName": hmc.media_name}]
    verdict = _classify(hmc, "upload", f"vios:{VIOS.upper()}")
    assert verdict.status == "applied"
    assert verdict.identity == {
        "vios_uuid": VIOS,
        "vg_uuid": REPO_GROUP,
        "media_name": hmc.media_name,
    }
    hmc.groups = []
    assert _classify(hmc, "upload", f"vios:{VIOS}").status == "needs_attention"


def _foreign_repository(hmc: FakeHMC) -> None:
    href = f"/rest/api/uom/ManagedSystem/{LPAR}"
    hmc.groups[1]["Resource"]["AssociatedManagedSystem"] = {"href": href}


def test_a_repository_that_links_to_another_system_is_refused_before_a_write():
    hmc = FakeHMC()
    _foreign_repository(hmc)
    with pytest.raises(HMCError, match="another parent"):
        asyncio.run(preflight_install(hmc, REQUEST, SYSTEM))  # type: ignore[arg-type]
    with pytest.raises(HMCError, match="another parent"):
        _classify(hmc, "upload", f"vios:{VIOS}")


@pytest.mark.parametrize("phase", ["upload", "mount", "boot"])
def test_a_repository_that_links_to_another_system_stops_an_install(writes, phase):
    rid = f"foreign-{next(_IDS)}"
    if phase == "upload":
        _foreign_repository(writes.hmc)
    elif phase == "mount":
        writes.mount_error = HMCError("lost")
    first = _submit(writes, rid=rid)
    if phase == "upload":
        effect = next(e for e in first.effects if e.key == "upload")
        assert (effect.status, first.outcome) == ("uncertain", "needs_attention")
        assert "upload" not in writes.calls
        return
    writes.mount_error = None
    writes.calls.clear()
    _foreign_repository(writes.hmc)
    continuation = "boot" if phase == "boot" else "resume"

    resumed = _submit(writes, continuation=continuation, rid=rid)

    assert resumed.outcome == "needs_attention"
    assert writes.calls == []


def test_the_mount_classifier_reads_the_optical_mapping_listing():
    hmc = FakeHMC()
    assert _classify(hmc, "mount", f"lpar:{LPAR}").status == "not_applied"
    hmc.mount("someone-else.iso")
    assert _classify(hmc, "mount", f"lpar:{LPAR}").status == "not_applied"
    hmc.mount()
    verdict = _classify(hmc, "mount", f"lpar:{LPAR.upper()}")
    assert verdict.status == "applied"
    assert verdict.identity == {
        "vios_uuid": VIOS,
        "media_name": hmc.media_name,
        "client_slot": 4,
        "device_path": OPTICAL,
    }
    hmc.mount()
    assert _classify(hmc, "mount", f"lpar:{LPAR}").status == "needs_attention"


@pytest.mark.parametrize(
    ("pending", "status"),
    [(f"{OPTICAL} {DISK}", "applied"), (DISK, "not_applied"), (None, "not_applied")],
)
def test_the_boot_order_classifier_compares_the_pending_boot_string(
    monkeypatch, pending, status
):
    async def read(_hmc, _lpar, *, system_name_or_uuid):
        assert system_name_or_uuid == SYSTEM
        return {"pending_boot_string": pending}

    monkeypatch.setattr(provision_operation, "read_lpar_boot_order", read)
    mount = EffectRecord(
        "mount", "vios.optical_mapping", "x", "applied", {"device_path": OPTICAL}
    )
    wrong = _classify(FakeHMC(), "boot_order", f"lpar:{VIOS}", recorded=mount)
    assert wrong.status == "needs_attention"
    verdict = _classify(FakeHMC(), "boot_order", f"lpar:{LPAR}", recorded=mount)
    assert verdict.status == status


def test_a_pinned_mac_adapter_that_differs_needs_attention():
    hmc = FakeHMC()

    async def adapters(_lpar, _kind):
        return [
            {
                "UUID": "a0000000-abcd-0000-8000-000000000001",
                "Resource": {"PortVLANID": "100", "MACAddress": "020000000009"},
            }
        ]

    hmc.list_adapters = adapters  # type: ignore[attr-defined]
    verdict = _classify(hmc, "network", f"lpar:{LPAR}")
    assert verdict.status == "needs_attention"
    hmc_ok = FakeHMC()

    async def pinned(_lpar, _kind):
        return [
            {
                "UUID": "a0000000-abcd-0000-8000-000000000001",
                "Resource": {"PortVLANID": "100", "MACAddress": "020000000001"},
            }
        ]

    hmc_ok.list_adapters = pinned  # type: ignore[attr-defined]
    assert _classify(hmc_ok, "network", f"lpar:{LPAR}").status == "applied"


def test_the_readback_requires_the_optical_adapter_slot():
    import xml.etree.ElementTree as ET

    from hmcpctl.operations.lpar.provisioning.operation import _vscsi_in_slot

    ns = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
    root = ET.Element(f"{ns}LogicalPartitionProfile")
    adapter = ET.SubElement(root, f"{ns}ProfileVirtualSCSIClientAdapter")
    ET.SubElement(adapter, f"{ns}VirtualSlotNumber").text = "2"
    assert not _vscsi_in_slot(root, 4)
    ET.SubElement(adapter, f"{ns}VirtualSlotNumber").text = "4"
    assert _vscsi_in_slot(root, 4)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"install": None}, "boot: deferred applies only with install"),
        ({"install": None, "boot": "immediate"}, "adapters.mac: accepted only"),
        ({"power_on": True}, "power_on: with install"),
        ({"storage": ProvisionStorage(VIOS, "lv-a", vg_uuid=GROUP)}, "capacity_mib"),
        (
            {"install": replace(INSTALL, media=InstallMedia(mode="built"))},
            "install.ssh_authorized_keys: built media needs",
        ),
        ({"install": BUILT_INSTALL}, "adapters.mac: accepted only"),
        (
            {
                "install": BUILT_INSTALL,
                "adapters": ProvisionAdapters(100),
                "name": "LPAR_A",
            },
            "name: built media",
        ),
        ({"adapters": ProvisionAdapters(100)}, "adapters.mac: prepared media requires"),
    ],
)
def test_install_inputs_this_provision_cannot_run_are_refused(changes, message):
    with pytest.raises(ValueError, match=message.replace("(", r"\(")):
        validate_provision_install(replace(REQUEST, **changes))


def test_a_result_that_does_not_bind_is_refused_before_recording():
    bad = replace(
        INSTALL,
        media=InstallMedia(
            mode="prepared", url=URL, producer_result=producer_result(release="9.8")
        ),
    )
    with pytest.raises(MediaMismatch, match="distribution"):
        validate_provision_install(replace(REQUEST, install=bad))


def test_preflight_refuses_an_unlisted_url_and_a_vios_without_one_repository():
    hmc = FakeHMC()
    asyncio.run(preflight_install(hmc, REQUEST, SYSTEM))  # type: ignore[arg-type]
    hmc.groups = []
    with pytest.raises(ValueError, match="exactly one media repository"):
        asyncio.run(preflight_install(hmc, REQUEST, SYSTEM))  # type: ignore[arg-type]
    hmc = FakeHMC()
    hmc.config.iso_url_allowlist_entries = parse_iso_url_allowlist("other.example.test")
    with pytest.raises(ValueError, match="HMC_ISO_URL_ALLOWLIST") as caught:
        asyncio.run(preflight_install(hmc, REQUEST, SYSTEM))  # type: ignore[arg-type]
    assert "media.example.test" not in str(caught.value)


def test_install_delegates_the_media_specialists_only_with_install():
    media = {
        "hmc_upload_iso",
        "hmc_mount_optical_media",
        "hmc_set_lpar_boot_order",
        "hmc_power_on_lpar",
        "hmc_read_lpar_refcodes",
    }
    assert media <= set(delegated_tools(REQUEST))
    plain = replace(
        REQUEST, install=None, boot="immediate", adapters=ProvisionAdapters(100)
    )
    assert not media & set(delegated_tools(plain))


def _arguments() -> dict[str, Any]:
    return {
        "system_name_or_uuid": SYSTEM,
        "name": "lpar-a",
        "adapters": ProvisionAdapters(100, MAC),
        "storage": ProvisionStorage(VIOS, "lv-a", vg_uuid=GROUP, capacity_mib=1024),
        "install": INSTALL,
        "boot": "deferred",
    }


@pytest.fixture
def handler(monkeypatch):
    monkeypatch.setenv("HMC_HOST", "hmc.test")
    monkeypatch.setenv("HMC_USER", "u")
    monkeypatch.setenv("HMC_PASSWORD", "p")

    def make(permits=lambda _name: True):
        return provision_handler(TOOL_SECURITY, permits, lambda *_args: None)

    return make


def test_a_withheld_media_specialist_refuses_before_anything_is_recorded(handler):
    call = handler(lambda name: name != "hmc_upload_iso")
    with pytest.raises(PermissionError, match="hmc_upload_iso"):
        call(request_id="withheld-1", exclusive_writer_window=True, **_arguments())
    assert (
        engine.recorded_arguments("hmcpctl", "withheld-1", "hmc_provision_lpar") is None
    )


def test_a_mismatched_result_refuses_through_the_handler(handler):
    arguments = _arguments()
    arguments["install"] = replace(
        INSTALL,
        media=InstallMedia(
            mode="prepared", url=URL, producer_result=producer_result(mac=None)
        ),
    )
    with pytest.raises(ValueError, match="producer_result.mac"):
        handler()(request_id="mismatch-1", exclusive_writer_window=True, **arguments)
    assert (
        engine.recorded_arguments("hmcpctl", "mismatch-1", "hmc_provision_lpar") is None
    )


def test_install_records_power_on_off_by_default():
    from hmcpctl.server_tools.lpar.provision import _effective, _given

    given = _given(**_arguments())
    effective, _ = _effective(given, "agent", "power-default", "none")
    assert effective["power_on"] is False
    _, request = request_from_arguments(effective)
    assert request.power_on is False and request.boot == "deferred"


def test_the_dry_run_order_matches_the_plan_order():
    plan = check_request(
        PlanRequest(
            name="lpar-a",
            adapters=PlanAdapters(100, MAC),
            storage=PlanStorage("lv-a", "VirtualDisk", VIOS, GROUP, 1024),
            resources=REQUEST.resources,
            system_name_or_uuid=SYSTEM,
            boot="deferred",
            install=INSTALL,
            exclusive_writer_window=True,
        )
    )
    targets = PlanTargets(PlanSystem(f"c/{SYSTEM}", SYSTEM, "sys-R1"), None, None)
    plan_kinds = [
        c.kind
        for c in _intended_changes(plan, targets)
        if c.kind
        in (
            "bind_media",
            "upload_media",
            "mount_media",
            "write_profile",
            "set_boot_order",
        )
    ]
    names = {"save_profile": "write_profile"}
    provision_steps = [
        names.get(n, n)
        for n in _provision_step_names(REQUEST)
        if names.get(n, n) in plan_kinds
    ]
    assert plan_kinds == provision_steps


# ── Built media (ADR 0324) ──────────────────────────────────────────────────

BUILT_REQUEST = replace(REQUEST, install=BUILT_INSTALL, adapters=ProvisionAdapters(100))


def test_a_built_install_runs_the_entry_once_and_uploads_its_result(writes):
    writes.adapter_mac = "02:00:00:00:00:07"

    record = _submit(writes, BUILT_REQUEST)

    assert (record.state, record.outcome) == ("paused", "ready_to_boot")
    assert writes.calls == [
        "create",
        "network",
        "disk",
        "storage",
        "build",
        "upload",
        "mount",
        "save",
        "default_profile",
        "boot_order",
    ]
    assert writes.network_mac == [None]
    (sent,) = writes.build_requests
    assert sent["mac"] == "02:00:00:00:00:07"
    assert sent["operation_binding"] == record.operation_id
    assert (sent["format"], sent["lpar"], sent["login_user"]) == (
        "iso-chain-target-v1",
        "lpar-a",
        "admin",
    )
    assert (writes.upload_kwargs["url"], writes.upload_kwargs["expected_sha256"]) == (
        BUILT_URL,
        "c" * 64,
    )
    assert writes.upload_kwargs["expected_size"] == 8192
    build = next(e for e in record.effects if e.key == "build")
    assert (build.kind, build.status) == ("media.iso_build", "applied")
    assert build.identity == {
        "url": BUILT_URL,
        "iso_sha256": "c" * 64,
        "iso_size": 8192,
        "manifest_sha256": "b" * 64,
        "mac": "02:00:00:00:00:07",
    }
    steps = [step.step for step in result_from_record(record).steps]
    assert steps[steps.index("storage") + 1 : steps.index("upload_media")] == [
        "build_media",
        "bind_media",
    ]


@pytest.mark.parametrize(
    "fault",
    [
        {"build_error": BuildFailed("the build entry exited with status 3")},
        {"build_error": OSError("disk full")},
        {"build_result": {"operation_binding": "f" * 32}},
        {"build_result": {"mac": "02:00:00:00:00:09"}},
        {"build_result": {"url": "https://elsewhere.example.test/x.iso"}},
        {"build_result": {"url": 7}},
        {"build_output": b"[" * 30000 + b"]" * 30000},
        {"build_output": b'{"format": 1, "format": 2}'},
    ],
    ids=[
        "exit",
        "os-error",
        "operation",
        "mac",
        "unlisted-url",
        "url-type",
        "nested",
        "duplicate",
    ],
)
def test_a_failed_or_unbound_build_fails_without_an_upload(writes, fault):
    for name, value in fault.items():
        setattr(writes, name, value)

    record = _submit(writes, BUILT_REQUEST)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "upload" not in writes.calls
    build = next(e for e in record.effects if e.key == "build")
    assert build.status == "not_applied"
    assert "elsewhere" not in record.warnings[0]


def test_a_build_entry_unset_by_the_time_the_leg_runs_fails(writes):
    writes.hmc.config.iso_build_command = None

    record = _submit(writes, BUILT_REQUEST)

    assert (record.state, record.outcome) == ("terminal", "failed")
    assert "build" not in writes.calls
    assert "HMC_ISO_BUILD_ENTRY" in record.warnings[0]


def test_a_resume_after_an_applied_build_never_runs_the_entry_again(writes):
    writes.upload_error = HMCError("socket closed", 502, "")
    rid = f"install-{next(_IDS)}"
    first = _submit(writes, BUILT_REQUEST, rid=rid)
    assert first.outcome == "needs_attention"

    writes.upload_error = None
    resumed = _submit(writes, BUILT_REQUEST, continuation="resume", rid=rid)

    assert resumed.outcome == "ready_to_boot"
    assert writes.calls.count("build") == 1


def test_an_interrupted_build_classifies_needs_attention():
    verdict = _classify(FakeHMC(), "build", f"lpar:{LPAR}", request=BUILT_REQUEST)
    assert verdict.status == "needs_attention"
    assert "decommission" in (verdict.reason or "")


def test_a_prepared_run_that_stops_early_lists_no_build_step(writes, monkeypatch):
    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        writes.calls.append("network")
        raise HMCError("refused", 500, "")

    monkeypatch.setattr(provision_operation, "_add_network", broken)

    record = _submit(writes)

    steps = [step.step for step in result_from_record(record).steps]
    assert "bind_media" in steps and "build_media" not in steps


def test_built_install_is_accepted_and_needs_a_usable_entry(tmp_path):
    validate_provision_install(BUILT_REQUEST)
    entry = tmp_path / "iso-chain"
    entry.write_text("#!/bin/sh\n")
    entry.chmod(0o700)
    hmc = FakeHMC()
    hmc.config.iso_build_command = (str(entry), "{target}")
    asyncio.run(preflight_install(hmc, BUILT_REQUEST, SYSTEM))  # type: ignore[arg-type]
    for command, allowlist, message in [
        (None, "media.example.test", "none is configured"),
        ((str(tmp_path / "absent"), "{target}"), "media.example.test", "executable"),
        ((str(entry), "{target}"), "", "HMC_ISO_URL_ALLOWLIST"),
    ]:
        hmc.config.iso_build_command = command
        hmc.config.iso_url_allowlist_entries = parse_iso_url_allowlist(allowlist)
        with pytest.raises(ValueError, match=message):
            asyncio.run(preflight_install(hmc, BUILT_REQUEST, SYSTEM))  # type: ignore[arg-type]
    entry.chmod(0o600)
    hmc.config.iso_build_command = (str(entry), "{target}")
    hmc.config.iso_url_allowlist_entries = parse_iso_url_allowlist("media.example.test")
    with pytest.raises(ValueError, match="executable"):
        asyncio.run(preflight_install(hmc, BUILT_REQUEST, SYSTEM))  # type: ignore[arg-type]


def test_the_built_dry_run_lists_the_build_before_the_binding():
    names = _provision_step_names(BUILT_REQUEST)
    assert names[names.index("build_media") + 1] == "bind_media"
    assert "build_media" not in _provision_step_names(REQUEST)


def test_a_built_run_that_stops_early_lists_its_build_step(writes, monkeypatch):
    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise HMCError("refused", 500, "")

    monkeypatch.setattr(provision_operation, "_add_network", broken)

    record = _submit(writes, BUILT_REQUEST)

    steps = [step.step for step in result_from_record(record).steps]
    assert steps[steps.index("build_media") + 1] == "bind_media"
    assert "build" not in writes.calls


def test_fatal_tls_from_create_does_not_reconcile_or_start_another_leg(
    writes, monkeypatch
):
    failure = HMCTLSFingerprintError("private-provider-detail")
    create = AsyncMock(side_effect=failure)
    inventory = AsyncMock(return_value=[])
    monkeypatch.setattr(provision_operation, "_create_and_stamp_lpar", create)
    monkeypatch.setattr(writes.hmc, "list_logical_partitions", inventory, raising=False)

    record = _submit(writes)
    result = result_from_record(record)

    create.assert_awaited_once()
    inventory.assert_not_awaited()
    provision_operation._stamp_state.assert_not_awaited()
    assert writes.calls == []
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert record.effects[0].status == "uncertain"
    assert result.workflow_completed is False
    assert "private-provider-detail" not in str(result)


def test_tls_aborted_creation_retains_evidence_before_another_leg(
    writes, monkeypatch, creation_mock
):
    creation = LparCreationResult(
        True,
        {"UUID": LPAR},
        None,
        ("TLS certificate identity verification failed after creation",),
        settings_step=WorkflowStep("settings", "error", "TLS aborted"),
    )
    create = creation_mock(creation)
    inventory = AsyncMock(return_value=[])
    monkeypatch.setattr(provision_operation, "_create_and_stamp_lpar", create)
    monkeypatch.setattr(writes.hmc, "list_logical_partitions", inventory, raising=False)

    record = _submit(writes)
    result = result_from_record(record)

    create.assert_awaited_once()
    inventory.assert_not_awaited()
    provision_operation._stamp_state.assert_not_awaited()
    assert writes.calls == []
    assert result.resource_created is True and result.lpar_uuid == LPAR
    assert result.workflow_completed is False
    assert result.ownership_stamped is None
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert [(step.step, step.status) for step in result.steps] == [
        ("create", "ok"),
        ("settings", "error"),
    ]
    assert any("TLS" in warning for warning in result.warnings)
    assert record.result["lpar_uuid"] == LPAR
    assert record.effects[0].identity["follow_ups"] == [
        ["settings", "error", "TLS aborted"]
    ]


@pytest.mark.parametrize(
    "action,raised,verified",
    [
        ("save", True, False),
        ("save", False, False),
        ("default", True, False),
        ("default", False, False),
        ("default", False, True),
    ],
)
def test_profile_tls_failure_stops_provisioning(
    writes, monkeypatch, action, raised, verified
):
    po = provision_operation
    failure = HMCTLSFingerprintError("private-provider-detail")
    profile_read = AsyncMock(side_effect=writes.profile)
    partition_read = AsyncMock(return_value={"DefaultProfileName": "saved"})
    monkeypatch.setattr(po.profile_write, "profile_by_name", profile_read)
    monkeypatch.setattr(po, "_partition_resource", partition_read)

    async def outcome(*_args, **_kwargs):
        writes.calls.append("save" if action == "save" else "default_profile")
        if raised:
            raise failure
        return PartitionProfileOutcome(
            action,
            SYSTEM,
            LPAR,
            "LogicalPartition",
            "saved",
            "profile-1",
            execution="completed" if verified else "unknown",
            requested_change="verified" if verified else "unverified",
            diagnostics=(TLS_IDENTITY_FAILURE,),
        )

    monkeypatch.setattr(
        po,
        "save_current_partition_profile"
        if action == "save"
        else "set_default_partition_profile",
        outcome,
    )
    record = _submit(writes)
    result = result_from_record(record)

    expected = ["create", "network", "disk", "storage", "upload", "mount", "save"]
    if action == "default":
        expected.append("default_profile")
    assert writes.calls == expected
    partition_read.assert_not_awaited()
    assert profile_read.await_count == (2 if action == "default" else 0)
    assert result.workflow_completed is False
    assert result.resource_created is True and result.lpar_uuid == LPAR
    assert "private-provider-detail" not in str(result)
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    key = "profile" if action == "save" else "default_profile"
    assert (
        next(effect for effect in record.effects if effect.key == key).status
        == "uncertain"
    )


def test_mount_tls_failure_is_not_classified_as_a_definite_refusal(writes, monkeypatch):
    writes.mount_error = HMCTLSFingerprintError("REST0269 private-provider-detail")
    profile_read = AsyncMock()
    mapping_read = AsyncMock(side_effect=writes.hmc.list_optical_mappings)
    monkeypatch.setattr(writes.hmc, "list_optical_mappings", mapping_read)
    monkeypatch.setattr(
        provision_operation.profile_write, "profile_by_name", profile_read
    )

    record = _submit(writes)
    result = result_from_record(record)

    assert writes.calls == ["create", "network", "disk", "storage", "upload", "mount"]
    profile_read.assert_not_awaited()
    mapping_read.assert_not_awaited()
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert (
        next(effect for effect in record.effects if effect.key == "mount").status
        == "uncertain"
    )
    assert result.resource_created is True and result.lpar_uuid == LPAR
    assert result.workflow_completed is False
    assert "private-provider-detail" not in str(result)


def test_provision_change_location_tls_stops_after_recorded_network(
    writes, monkeypatch
):
    from hmcpctl.operations.lpar.provisioning import core

    read = AsyncMock(side_effect=HMCTLSFingerprintError("private-provider-detail"))
    monkeypatch.setattr(writes.hmc, "get_logical_partition", read, raising=False)
    monkeypatch.setattr(
        provision_operation, "_read_change_location", core._read_change_location
    )
    record = _submit(writes)
    result = result_from_record(record)
    assert writes.calls == ["create", "network"]
    read.assert_awaited_once_with(LPAR)
    assert (record.state, record.outcome) == ("paused", "needs_attention")
    assert [(effect.key, effect.status) for effect in record.effects] == [
        ("create", "applied"),
        ("stamp", "applied"),
        ("network", "applied"),
    ]
    assert result.resource_created is True and result.ownership_stamped is True
    assert result.lpar_uuid == LPAR and result.workflow_completed is False
    assert "private-provider-detail" not in str(result)
    assert any("HMCTLSFingerprintError" in warning for warning in result.warnings)


def test_full_effect_journal_fails_before_provisioning_the_network(writes, monkeypatch):
    monkeypatch.setattr(store, "MAX_EFFECTS", 2)
    record = _submit(writes)
    assert (record.state, record.outcome) == ("terminal", "failed")
    assert record.warnings == (
        "OperationFailed: effect_limit: an operation records at most 2 effects",
    )
    assert writes.calls == ["create"]


@pytest.mark.parametrize(
    "capability_error",
    [PcieAssignmentUnavailableError, SriovLogicalPortCapabilityError],
)
def test_capability_refusal_during_continuation_stays_paused(
    writes, monkeypatch, capability_error
):
    provision_operation.resolve_system_uuid.side_effect = RuntimeError(
        "interrupted before creation"
    )
    before = _submit(writes, rid="capability-preflight")
    assert before.state == "paused" and not before.effects
    monkeypatch.setattr(
        provision_operation,
        "_preflight_provision_request",
        AsyncMock(side_effect=capability_error("unsupported environment")),
    )
    after = _submit(writes, continuation="resume", rid="capability-preflight")
    assert (after.state, after.outcome) == ("paused", "needs_attention")
    assert after.warnings == (f"{capability_error.__name__}: unsupported environment",)
    assert not after.effects
    assert writes.calls == []


def test_upload_duplicate_and_wire_spelling():
    hmc = FakeHMC()
    hmc.list_optical_media = AsyncMock(return_value=[{"MediaName": hmc.media_name}] * 2)
    request = replace(REQUEST, storage=replace(REQUEST.storage, vios_uuid=VIOS.upper()))
    result = _classify(hmc, "upload", f"vios:{VIOS}", request)
    assert result.status == "needs_attention"
    hmc.list_optical_media.assert_awaited_once_with(VIOS.upper(), REPO_GROUP.upper())


@pytest.mark.parametrize(
    "target", [f"vios:{VIOS.upper()}", f"vios:{LPAR}", f"lpar:{VIOS}"]
)
def test_applied_upload_preserves_target_and_request_digest_on_resume(writes, target):
    rid = f"install-{next(_IDS)}"
    writes.mount_error = HMCError("lost")
    first = _submit(writes, rid=rid)
    assert first.outcome == "needs_attention"
    query = "SELECT digest, request_json FROM operations WHERE operation_id = ?"
    with store.session() as conn, store.write_transaction(conn):
        before = tuple(conn.execute(query, (first.operation_id,)).fetchone())
        conn.execute(
            "UPDATE effects SET target=? WHERE operation_id=? AND key='upload'",
            (target, first.operation_id),
        )
    writes.mount_error = None
    resumed = _submit(writes, continuation="resume", rid=rid)
    valid = target == f"vios:{VIOS.upper()}"
    assert resumed.outcome == ("ready_to_boot" if valid else "needs_attention")
    assert writes.calls.count("mount") == 1 + int(valid)
    assert writes.calls.count("upload") == 1
    assert next(e for e in resumed.effects if e.key == "upload").target == target
    with store.read_session() as conn:
        assert tuple(conn.execute(query, (first.operation_id,)).fetchone()) == before


def test_mixed_case_creation_keeps_requests_and_stable_keys(
    writes, monkeypatch, creation_mock
):
    po = provision_operation
    monkeypatch.setattr(
        po, "resolve_system_uuid", AsyncMock(return_value=SYSTEM.upper())
    )
    creation = LparCreationResult(True, {"UUID": LPAR.upper()}, True, ())
    monkeypatch.setattr(po, "_create_and_stamp_lpar", creation_mock(creation))
    mount = AsyncMock(side_effect=writes.mount)
    monkeypatch.setattr(po, "mount_optical_media", mount)
    request = replace(REQUEST, storage=replace(REQUEST.storage, vios_uuid=VIOS.upper()))
    record = _submit(writes, request=request)
    assert record.outcome == "ready_to_boot"
    assert mount.await_args.args[1:] == (VIOS.upper(), LPAR.upper())
    assert record.system_uuid == SYSTEM and record.partition_uuid == LPAR
    for effect in record.effects:
        assert effect.target == effect.target.lower()
    with store.read_session() as conn:
        assert conn is not None
        rows = conn.execute(
            "SELECT system_uuid, partition_uuid FROM ledger WHERE operation_id=?",
            (record.operation_id,),
        )
        assert [tuple(row) for row in rows] == [(SYSTEM, LPAR)] * 3


@pytest.mark.parametrize("field", ["vios_uuid", "vg_uuid", "media_name"])
def test_conflicting_upload_receipt_stops_before_mount_retry(writes, field):
    writes.mount_error = HMCError("lost")
    rid = f"install-{next(_IDS)}"
    first = _submit(writes, rid=rid)
    saved = next(e for e in first.effects if e.key == "upload")
    with store.session() as conn, store.write_transaction(conn):
        store.record_outcome(
            conn,
            first.operation_id,
            "upload",
            "applied",
            {**saved.identity, field: LPAR},
        )
    writes.mount_error = None
    resumed = _submit(writes, continuation="resume", rid=rid)
    assert resumed.outcome == "needs_attention"
    assert writes.calls.count("mount") == 1


@pytest.mark.parametrize("change", ["lun", "duplicate", "missing", "slot"])
def test_resuming_with_changed_mount_stops_before_default_or_boot_order(writes, change):
    rid = f"install-{next(_IDS)}"
    writes.readback = "profile not ready"
    first = _submit(writes, rid=rid)
    assert first.outcome == "needs_attention"
    writes.readback = None
    if change == "lun":
        target = writes.hmc.optical[0]["TargetDevice"]["Device"]
        target["LogicalUnitAddress"] = "0x8200000000000000"
    elif change == "duplicate":
        writes.hmc.mount()
    elif change == "missing":
        writes.hmc.optical.clear()
    else:
        mount = next(e for e in first.effects if e.key == "mount")
        with store.session() as conn, store.write_transaction(conn):
            store.record_outcome(
                conn,
                first.operation_id,
                "mount",
                "applied",
                {**mount.identity, "client_slot": 7},
            )
    writes.calls.clear()

    resumed = _submit(writes, continuation="resume", rid=rid)

    assert writes.calls == []
    assert resumed.outcome == "needs_attention"


@pytest.mark.parametrize("copies", [0, 2])
def test_retrying_a_mount_requires_one_uploaded_image(writes, copies):
    rid = f"install-{next(_IDS)}"
    writes.mount_error = HMCError("lost")
    first = _submit(writes, rid=rid)
    assert first.outcome == "needs_attention"
    writes.mount_error = None
    writes.hmc.media *= copies
    writes.calls.clear()

    resumed = _submit(writes, continuation="resume", rid=rid)

    assert writes.calls == []
    assert resumed.outcome == "needs_attention"


@pytest.mark.parametrize(
    "changed", ["adapter", "mac", "kind", "client", "moved", "none"]
)
def test_resuming_without_installer_rechecks_the_adapter_and_root(
    writes, monkeypatch, changed
):
    request = replace(REQUEST, install=None, power_on=True, boot="immediate")
    rid = f"plain-{next(_IDS)}"
    writes.readback = "profile not ready"
    first = _submit(writes, request, rid=rid)
    assert first.outcome == "needs_attention"
    writes.readback = None
    writes.calls.clear()
    power = AsyncMock(return_value={})
    monkeypatch.setattr(provision_operation, "_power_on", power)
    adapters = asyncio.run(writes.hmc.list_adapters(LPAR, "ClientNetworkAdapter"))
    mappings = asyncio.run(writes.hmc.list_storage_mappings(VIOS))
    if changed == "adapter":
        adapters[0]["UUID"] = GROUP
    elif changed == "mac":
        adapters[0]["Resource"]["MACAddress"] = "020000000009"
    elif changed == "kind":
        mappings[0]["Storage"] = {"PhysicalVolume": {"VolumeName": "lv-a"}}
    elif changed == "client":
        mappings[0].pop("AssociatedLogicalPartition")
    elif changed == "moved":
        writes.hmc.move_root_disk()
    monkeypatch.setattr(writes.hmc, "list_adapters", AsyncMock(return_value=adapters))
    monkeypatch.setattr(
        writes.hmc, "list_storage_mappings", AsyncMock(return_value=mappings)
    )

    resumed = _submit(writes, request, continuation="resume", rid=rid)

    if changed == "none":
        assert resumed.outcome == "configured"
        power.assert_awaited_once()
    else:
        assert resumed.outcome == "needs_attention"
        power.assert_not_awaited()
        assert writes.calls == []


@pytest.mark.parametrize(
    "status", ["matching", "missing", "moved", "duplicate", "alias"]
)
def test_resume_checks_created_disk_before_mapping(writes, monkeypatch, status):
    rid = f"disk-{next(_IDS)}"
    with monkeypatch.context() as patch:
        patch.setattr(
            provision_operation, "_map_storage", AsyncMock(side_effect=HMCError("lost"))
        )
        first = _submit(writes, rid=rid)
    assert first.outcome == "needs_attention"
    assert next(e for e in first.effects if e.key == "disk").status == "applied"
    writes.calls.clear()
    mapped = asyncio.run(writes.hmc.list_storage_mappings(VIOS))

    async def mappings(_vios):
        return mapped if "storage" in writes.calls else []

    monkeypatch.setattr(writes.hmc, "list_storage_mappings", mappings)
    root, repo = writes.hmc.groups
    root["UUID"] = GROUP.upper()
    disk = {"DiskName": "lv-a"}
    root["Resource"]["VirtualDisks"] = {
        "VirtualDisk": [] if status in {"missing", "moved"} else [disk]
    }
    repo["Resource"]["VirtualDisks"] = {
        "VirtualDisk": [disk] if status in {"moved", "duplicate"} else []
    }
    if status == "alias":
        writes.hmc.groups.append({**root, "UUID": GROUP})

    resumed = _submit(writes, continuation="resume", rid=rid)

    if status == "matching":
        assert resumed.outcome == "ready_to_boot"
        assert writes.calls[0] == "storage"
        assert "disk" not in writes.calls
    else:
        assert resumed.outcome == "needs_attention"
        assert writes.calls == []


@pytest.mark.parametrize("client", ["missing", "matching", "absent"])
def test_retry_after_an_earlier_absence_requires_current_mapping_evidence(
    writes, monkeypatch, client
):
    rid = f"retry-{next(_IDS)}"
    with monkeypatch.context() as patch:
        patch.setattr(
            provision_operation, "_map_storage", AsyncMock(side_effect=HMCError("lost"))
        )
        first = _submit(writes, rid=rid)
    assert next(e for e in first.effects if e.key == "storage").status == "uncertain"
    writes.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(writes.hmc, "list_storage_mappings", AsyncMock(return_value=[]))
        patch.setattr(writes.hmc, "list_adapters", AsyncMock(return_value=[]))
        held = _submit(writes, continuation="resume", rid=rid)
    assert held.outcome == "needs_attention"
    assert next(e for e in held.effects if e.key == "storage").status == "not_applied"
    assert writes.calls == []

    mapped = asyncio.run(writes.hmc.list_storage_mappings(VIOS))
    if client == "missing":
        mapped[0].pop("AssociatedLogicalPartition")

    async def mappings(_vios):
        return [] if client == "absent" and "storage" not in writes.calls else mapped

    monkeypatch.setattr(writes.hmc, "list_storage_mappings", mappings)
    resumed = _submit(writes, continuation="resume", rid=rid)

    if client == "missing":
        assert writes.calls == []
        assert resumed.outcome == "needs_attention"
    else:
        assert writes.calls.count("storage") == (1 if client == "absent" else 0)
        assert resumed.outcome == "ready_to_boot"
