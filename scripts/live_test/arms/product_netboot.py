"""ST77 observes one directed network boot on an operator-prepared inactive LPAR."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError
from hmcpctl.jobs import SUCCESSFUL_JOB_STATUSES, Netboot, job_outcome
from hmcpctl.operations.lpar.activation import power_on_lpar
from hmcpctl.operations.lpar.console import _console_names
from hmcpctl.operations.lpar.profiles.sync import profile_adapter_warnings
from hmcpctl.resource_identity import (
    is_uuid,
    resolve_lpar_uuid,
    resolve_system_uuid,
    resolve_vios_uuid,
)
from hmcpctl.ssh.console import LOST_HOLD_SENTINEL, _capture_with_observer
from hmcpctl.xmlutil import console_version, leaf_text
from live_test import private_files
from live_test.arms import netboot_jobs
from live_test.config import hmc_identity
from live_test.recovery.common import Finding, StateUnreadable

GROUP = "lpar-netboot"
SUBTASK = 77
BASELINE = "directed boot fixture"
WITNESS = "directed boot job and guest witness"
Text = Annotated[str, Field(min_length=1, max_length=1024)]
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]


WireUUID = Annotated[
    str, Field(pattern=r"^[a-fA-F0-9]{8}(-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}$")
]


class Fixture(BaseModel):
    """Values recorded privately for this single physical test."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    commit: Sha
    tree: Sha
    host: Text
    system: WireUUID
    partition: WireUUID
    vios: WireUUID
    vios_name: Text
    profile_uuid: WireUUID
    profile_name: Text
    disk: Text
    mapping_id: Text
    nic_slot: int = Field(gt=0)
    scsi_slot: int = Field(gt=0)
    vlan: int = Field(ge=1, le=4094)
    netboot: Netboot
    repository: Text
    image_marker: Text
    interactive_install: Literal[True]


def _validated_fixture(raw):
    try:
        return Fixture.model_validate(raw)
    except ValueError:
        raise ValueError(
            "Invalid private ST77 fixture; check its fields and network values"
        ) from None


def fixture(path: str) -> Fixture:
    if not path or not Path(path).is_absolute():
        raise ValueError(
            "set LIVE_TEST_NETBOOT_FIXTURE to the private absolute fixture path"
        )
    result = _validated_fixture(private_files.read(path))
    private_files.validate_deployed_candidate(
        {"commit": result.commit, "tree": result.tree}
    )
    return result


def _one(rows, label):
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError(f"Expected exactly one {label}")
    return rows[0]


def _mac(value):
    return str(leaf_text(value)).replace(":", "").replace("-", "").casefold()


async def _inventory(call, f: Fixture):
    target = {
        "lpar_name_or_uuid": str(f.partition),
        "system_name_or_uuid": str(f.system),
    }

    async def read(tool, **args):
        status, data = await call(tool, **target, **args)
        if status != "PASS":
            raise ValueError(f"Cannot read {tool} for directed boot")
        return data

    network = _one(
        await read("hmc_list_adapters", adapter_type="ClientNetworkAdapter"), "NIC"
    )
    scsi = _one(
        await read("hmc_list_adapters", adapter_type="VirtualSCSIClientAdapter"),
        "SCSI client",
    )
    mapping = _one(
        await read("hmc_list_storage_mappings", vios_name_or_uuid=str(f.vios)),
        "disk mapping",
    )
    for adapter in (network, scsi):
        identifier = adapter.get("UUID")
        if not isinstance(identifier, str) or not is_uuid(identifier):
            raise ValueError("ST77 inventory lacks a valid adapter UUID")
    eth = network["Resource"]
    vs = scsi["Resource"]
    peer = scsi["paired_identity"]
    if (
        _mac(eth["MACAddress"]),
        leaf_text(eth["VirtualSlotNumber"]),
        leaf_text(eth["PortVLANID"]),
    ) != (_mac(f.netboot.adapter_mac), str(f.nic_slot), str(f.vlan)):
        raise ValueError("Ethernet slot, VLAN or MAC differs from fixture")
    if leaf_text(vs["VirtualSlotNumber"]) != str(f.scsi_slot) or peer[
        "remote_vios_uuid"
    ] != str(f.vios):
        raise ValueError("SCSI slot or serving VIOS differs from fixture")
    if (
        mapping["id"],
        mapping["lpar_uuid"],
        mapping["backing_kind"],
        mapping["backing_name"],
    ) != (f.mapping_id, str(f.partition), "VirtualDisk", f.disk):
        raise ValueError("Scoped backing disk or mapping identity differs from fixture")
    return {
        "nic": network["UUID"],
        "scsi": scsi["UUID"],
        "remote_id": peer["remote_partition_id"],
        "remote_slot": peer["remote_slot"],
        "state": str(await read("hmc_get_lpar_state")).casefold(),
    }


def _check_profile(rows, f, inventory):
    profile = _one(
        [row for row in rows if row.get("UUID") == str(f.profile_uuid)],
        "contained profile",
    )
    resource = profile["Resource"]
    if leaf_text(resource["ProfileName"]) != f.profile_name:
        raise ValueError("Saved profile name differs")
    adapters = resource["IOConfigurationInstance"]["ProfileVirtualIOAdapters"][
        "ProfileVirtualIOAdapterSubclass"
    ]
    if not isinstance(adapters, list) or len(adapters) != 2:
        raise ValueError("Expected exactly the Ethernet and SCSI profile adapters")
    nic = _one(
        [
            a["ProfileClientNetworkAdapter"]
            for a in adapters
            if "ProfileClientNetworkAdapter" in a
        ],
        "saved NIC",
    )
    disk = _one(
        [
            a["ProfileVirtualSCSIClientAdapter"]
            for a in adapters
            if "ProfileVirtualSCSIClientAdapter" in a
        ],
        "saved SCSI client",
    )
    if (leaf_text(nic["VirtualSlotNumber"]), leaf_text(nic["PortVLANID"])) != (
        str(f.nic_slot),
        str(f.vlan),
    ):
        raise ValueError("Saved profile Ethernet slot or VLAN differs")
    if tuple(
        leaf_text(disk[k])
        for k in ("VirtualSlotNumber", "RemoteSlotNumber", "RemotePartitionID")
    ) != (str(f.scsi_slot), str(inventory["remote_slot"]), str(inventory["remote_id"])):
        raise ValueError("Saved profile would change the retained disk connection")
    return profile


async def _baseline(hmc, state, call, f):
    system = await resolve_system_uuid(hmc, state.config.system_name)
    lpar = await resolve_lpar_uuid(
        hmc, state.config.lp3_name, system_name_or_uuid=system
    )
    vios = await resolve_vios_uuid(hmc, f.vios_name, system_name_or_uuid=system)
    if (hmc.config.host, system, lpar, vios) != (
        f.host,
        str(f.system),
        str(f.partition),
        str(f.vios),
    ):
        raise ValueError(
            "Fixture HMC, managed system, partition or serving VIOS differs"
        )
    observed = await _inventory(call, f)
    if observed["state"] != "not activated":
        raise ValueError(
            "An orderly operator stop and an inactive partition are required"
        )
    profile = _check_profile(
        await hmc.list_child("LogicalPartition", lpar, "LogicalPartitionProfile"),
        f,
        observed,
    )
    if await profile_adapter_warnings(hmc, lpar, profile):
        raise ValueError(
            "Selected profile would omit a current adapter or its inventory is unreadable"
        )
    if f.netboot.server_ip_address not in hmc.config.netboot_server_allowlist.split(
        ","
    ):
        raise ValueError(
            "Configure the approved server in HMC_NETBOOT_SERVER_ALLOWLIST"
        )
    console = await hmc.get_console_info()
    firmware = console_version((console or {}).get("Resource", {}))
    if not firmware:
        raise ValueError("No HMC firmware version available")
    return {
        "fixture": f.model_dump(mode="json"),
        "observed": observed,
        "firmware": list(firmware),
    }


def guest_witness(
    data: bytes, mac: str, repository: str, image_marker: str, client_ip: str
) -> bool:
    """Match the MAC-selected network kernel and stage2 before the intended initramfs."""
    text = data.decode(errors="replace")
    before, separator, _ = text.partition(image_marker)
    if not separator:
        return False
    for line in reversed(before.splitlines()):
        if "command line:" not in line.casefold():
            continue
        args = line.split()
        expected = {"BOOT_IMAGE", "ifname", "ip", "inst.stage2"}
        keys = [arg.partition("=")[0] for arg in args]
        return (
            all(keys.count(key) == 1 for key in expected)
            and not any(
                arg.partition("=")[0]
                in {"inst.ks", "ks", "inst.cmdline", "inst.noninteractive"}
                for arg in args
            )
            and f"BOOT_IMAGE={_mac(mac).upper()}/ppc/ppc64/vmlinuz" in args
            and any(
                a.lower().endswith(":" + mac.lower()) and a.startswith("ifname=")
                for a in args
            )
            and any(a.startswith(f"ip={client_ip}:") for a in args)
            and f"inst.stage2={repository}" in args
        )
    return False


class _BootObserver:
    def __init__(self, hmc, fixture):
        self.hmc = hmc
        self.fixture = fixture
        self.opened = asyncio.Event()
        self.stream = bytearray()
        self.tail = b""
        self.ended = False
        self.capture = None
        self.activation = None

    def stop(self):
        self.ended = True
        if self.activation is not None and not self.activation.done():
            self.activation.cancel()

    def collect(self, chunk):
        self.stream.extend(chunk)
        if LOST_HOLD_SENTINEL in self.tail + chunk:
            self.stop()
        self.tail = (self.tail + chunk)[-(len(LOST_HOLD_SENTINEL) - 1) :]
        if not self.opened.is_set() and b"Open Completed." in self.stream:
            self.opened.set()

    async def open(self):
        names = await _console_names(
            self.hmc, self.fixture.partition, self.fixture.system
        )
        self.capture = asyncio.create_task(
            _capture_with_observer(
                self.hmc,
                *names,
                on_chunk=self.collect,
                on_end=self.stop,
                duration_seconds=900,
                idle_timeout_seconds=660,
                max_bytes=262144,
                stop_on_cancel=True,
            )
        )
        ready = asyncio.create_task(self.opened.wait())
        try:
            await asyncio.wait(
                (self.capture, ready), timeout=45, return_when=asyncio.FIRST_COMPLETED
            )
            if self.ended or self.capture.done() or not self.opened.is_set():
                raise ValueError("No sealed console before directed submission")
        finally:
            ready.cancel()

    def start_evidence(self):
        if self.ended or self.capture is None or self.capture.done():
            raise ValueError("Console ended before directed submission")
        self.stream.clear()

    async def close(self):
        if self.capture is None:
            raise ValueError("ST77 console was never opened")
        if not self.ended and not self.capture.done():
            self.capture.cancel()
        return await self.capture


async def _after_discovery(hmc, state, call, f, baseline):
    async with asyncio.timeout(60):
        while True:
            observed = await _inventory(call, f)
            if {**observed, "state": baseline["observed"]["state"]} != baseline[
                "observed"
            ]:
                raise ValueError("Attachment changed during device discovery")
            if observed["state"] == "not activated":
                break
            if observed["state"] not in {
                "starting",
                "open firmware",
                "shutting down",
                "running",
            }:
                raise ValueError("Unexpected partition state after discovery")
            await asyncio.sleep(2)
        fresh = await _baseline(hmc, state, call, f)
        if any(fresh[key] != baseline[key] for key in fresh):
            raise ValueError("Directed boot fixture changed during discovery")


async def _observe_boot(hmc, f, recheck, released, primary_failure):
    observer = _BootObserver(hmc, f)

    async def open_observer():
        await recheck()
        hmc.advance("post-discovery fixture")
        await observer.open()
        hmc.advance("sealed console ready")

    hmc.open_observer = open_observer
    hmc.start_evidence = observer.start_evidence
    try:
        observer.activation = asyncio.create_task(
            power_on_lpar(
                hmc,
                f.partition,
                system_name_or_uuid=f.system,
                partition_profile_uuid=f.profile_uuid,
                operation_type="netboot",
                netboot=f.netboot,
                wait=True,
            )
        )
        try:
            result = await observer.activation
        except asyncio.CancelledError:
            if not observer.ended:
                raise
            raise ValueError(
                "Console ended during directed boot; submission may be uncertain"
            ) from None
        job = result.job or {}
        if (
            hmc.next_phase != len(netboot_jobs.PHASES)
            or netboot_jobs.raw_id(job) != hmc.directed_id
            or job_outcome(hmc.directed_id, job).status not in SUCCESSFUL_JOB_STATUSES
            or result.warnings
        ):
            raise ValueError(
                "Directed boot did not complete against the retained receipt without profile warnings"
            )
        if observer.capture is None:
            raise ValueError("ST77 console was never opened")
        completed = await observer.capture
        if completed.error or not guest_witness(
            bytes(observer.stream),
            f.netboot.adapter_mac,
            f.repository,
            f.image_marker,
            f.netboot.ip_address,
        ):
            raise ValueError(
                "Expected directed guest image and source were not witnessed"
            )
        hmc.checkpoint(
            "guest network kernel and image", {"network_kernel_and_image": True}
        )
    except BaseException:
        primary_failure()
        raise
    finally:
        if observer.capture is not None:
            outcome = None
            try:
                outcome = await observer.close()
            finally:
                released(bool(outcome and outcome.released), bytes(observer.stream))
            if not outcome.released:
                raise ValueError("Console release was not proven")


async def exercise_product_netboot(client, state):
    if state.group != GROUP or not state.checkpoint or state.hmc_config is None:
        state.skip(
            SUBTASK, GROUP, "requires the explicit named group and private results"
        )
        return
    try:
        path = state.config.netboot_fixture
        f = fixture(path)
        attempt = str(uuid4())

        def checkpoint(phase, values):
            state.record(SUBTASK, phase, "PASS", {"binding": digest, **values})
            state.checkpoint()

        async with netboot_jobs.ObservedClient(state.hmc_config, f, checkpoint) as hmc:
            baseline = await _baseline(hmc, state, partial(state.call, client), f)
            baseline.update(attempt=attempt, connection=hmc_identity(state.hmc_config))
            digest = netboot_jobs.binding(baseline)
            state.record(SUBTASK, BASELINE, "PASS", baseline)
            state.checkpoint()

            console_path = path + ".console.json"
            private_files.write(console_path, {"pending": True}, fresh=True)

            private_files.write(
                path + ".attempt", {"attempt": attempt, "binding": digest}, fresh=True
            )

            def released(value, console_bytes):
                private_files.write(
                    console_path,
                    {"text": console_bytes.decode(errors="replace")},
                    maximum=4 * private_files.LIMIT,
                )
                state.record(
                    SUBTASK,
                    "sealed console release",
                    "PASS" if value else "FAIL",
                    {"binding": digest, "released": value},
                )
                state.checkpoint()

            def primary_failure():
                state.record(
                    SUBTASK,
                    "product or guest observation",
                    "FAIL",
                    "Review private stage receipts",
                )
                state.checkpoint()

            await _observe_boot(
                hmc,
                f,
                partial(
                    _after_discovery,
                    hmc,
                    state,
                    partial(state.call, client),
                    f,
                    baseline,
                ),
                released,
                primary_failure,
            )
            state.record(
                SUBTASK,
                WITNESS,
                "PASS",
                {"binding": digest, "network_kernel_and_image": True},
            )
    except (ValueError, OSError, HMCError, KeyError, TypeError, TimeoutError) as error:
        state.record(
            SUBTASK,
            WITNESS,
            "FAIL",
            f"Netboot incomplete ({type(error).__name__}); inspect stage receipts and recovery",
        )
    state.checkpoint()


def recovery_input(document):
    def unique(label):
        rows = [
            r
            for r in document.get("results", [])
            if isinstance(r, dict)
            and r.get("subtask") == SUBTASK
            and r.get("tool") == label
        ]
        if len(rows) != 1 or rows[0].get("status") != "PASS":
            raise ValueError(f"Cannot witness ST77: expected one successful {label}")
        return rows[0].get("data")

    baseline = unique(BASELINE)
    f = _validated_fixture(baseline["fixture"])
    firmware = baseline.get("firmware")
    if f.commit != document.get("run", {}).get("tested_commit") or not (
        isinstance(firmware, list)
        and len(firmware) == 3
        and all(type(n) is int for n in firmware)
    ):
        raise ValueError("Cannot witness ST77 tested commit and firmware")
    receipts = {}
    stages = []
    digest = netboot_jobs.binding(baseline)
    for row in document.get("results", []):
        if (
            not isinstance(row, dict)
            or row.get("subtask") != SUBTASK
            or row.get("tool") not in netboot_jobs.PHASES
        ):
            continue
        phase = row["tool"]
        data = row.get("data")
        if (
            row.get("status") != "PASS"
            or not isinstance(data, dict)
            or data.get("binding") != digest
            or len(stages) >= len(netboot_jobs.PHASES)
            or phase != netboot_jobs.PHASES[len(stages)]
        ):
            raise ValueError("Invalid ST77 receipt sequence or attempt binding")
        stages.append(phase)
        kind = phase.split()[0]
        if phase.endswith(" receipt"):
            identifier = data.get("job_id")
            if not netboot_jobs.valid_id(identifier) or any(
                item[0] == identifier for item in receipts.values()
            ):
                raise ValueError("Invalid or reused ST77 JobID")
            receipts[kind] = (identifier, None)
        if phase.endswith(" terminal"):
            identifier, _ = receipts[kind]
            status = data.get("status")
            if (
                identifier != data.get("job_id")
                or status not in netboot_jobs.TERMINAL_JOB_STATUSES
            ):
                raise ValueError("Invalid ST77 terminal receipt")
            receipts[kind] = (identifier, status)
    try:
        witnessed = (
            len(stages) == len(netboot_jobs.PHASES)
            and all(
                status in SUCCESSFUL_JOB_STATUSES for _, status in receipts.values()
            )
            and unique("sealed console release")
            == {"binding": digest, "released": True}
            and unique(WITNESS) == {"binding": digest, "network_kernel_and_image": True}
        )
    except ValueError:
        witnessed = False
    if stages and "attempt" not in baseline:
        raise ValueError("ST77 job evidence has no attempt identity")
    if "attempt" in baseline:
        if (
            not isinstance(baseline["attempt"], str)
            or str(UUID(baseline["attempt"])) != baseline["attempt"]
        ):
            raise ValueError("Invalid ST77 attempt identity")
        if (
            not isinstance(baseline.get("connection"), dict)
            or baseline.get("connection") != document.get("hmc")
            or baseline["connection"]["host"] != f.host
        ):
            raise ValueError("Recovery connection differs from the bound attempt")
    if "directed submission intent" in stages and "directed" not in receipts:
        print(
            "ST77 directed submission uncertain: intent recorded without a matching receipt"
        )
    elif "attempt" in baseline and "directed submission intent" not in stages:
        print("ST77 directed submission boundary was not checkpointed")
    return f, baseline["observed"], witnessed, receipts, baseline.get("connection")


async def recover(call, baseline):
    f, before, witnessed, receipts, connection = baseline
    if connection is not None and hmc_identity(HMCConfig()) != connection:
        raise StateUnreadable("ST77 recovery requires the original HMC connection")
    unread = []
    findings = []
    try:
        actual = await _inventory(call, f)
        if actual != {**before, "state": "running"}:
            findings.append(
                Finding(
                    "ST77 target differs",
                    "Power state, adapter or disk changed",
                    "Inspect the designated partition without another boot.",
                )
            )
    except (ValueError, KeyError, TypeError, HMCError, OSError, StateUnreadable):
        unread.append("Cannot independently verify netboot partition and disk")

    for kind, (identifier, previous) in receipts.items():
        try:
            status, data = await call("hmc_get_job", job_id=identifier)
            if status != "PASS" or not isinstance(data, dict):
                raise ValueError("job unavailable")
            if data.get("found") is False and data.get("job") is None:
                current = "unavailable"
            else:
                entry = data["job"]
                current = entry["Resource"]["Status"]
                if (
                    data.get("found") is not True
                    or netboot_jobs.raw_id(entry) != identifier
                    or (previous is not None and current != previous)
                ):
                    raise ValueError("job readback differs")
                current = (
                    current
                    if current in netboot_jobs.TERMINAL_JOB_STATUSES
                    else "pending"
                )
            print(f"ST77 {kind} prior {previous or 'unknown'}; current job {current}")
        except (ValueError, TypeError, KeyError, HMCError, OSError, StateUnreadable):
            unread.append(
                f"ST77 {kind} prior {previous or 'unknown'}; current job unreadable or contradictory"
            )

    if unread:
        raise StateUnreadable(". ".join(unread), findings)
    if findings:
        return findings
    if not witnessed:
        raise StateUnreadable(
            "ST77 adapter and disk were observed, but the live job, guest or console release was not witnessed"
        )
    return []
