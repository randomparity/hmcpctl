"""ST77 observes one directed network boot on an operator-prepared inactive LPAR."""

from __future__ import annotations

import asyncio
import base64
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hmcpctl._resource_uuid import ResourceUUID
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError
from hmcpctl.jobs import (
    SUCCESSFUL_JOB_STATUSES,
    Netboot,
    PowerOnActivation,
    job_outcome,
)
from hmcpctl.operations.lpar.activation import power_on_lpar
from hmcpctl.operations.lpar.console import _console_names
from hmcpctl.operations.lpar.profiles.sync import profile_adapter_warnings
from hmcpctl.resource_identity import (
    is_uuid,
    resolve_lpar_uuid,
    resolve_system_uuid,
    resolve_vios_uuid,
)
from hmcpctl.ssh.console import _capture_with_observer
from hmcpctl.xmlutil import console_version, leaf_text
from live_test import netboot_handoff, private_files
from live_test.arms import netboot_guest, netboot_jobs
from live_test.config import hmc_identity
from live_test.observation import Assertion
from live_test.recovery.common import Finding, StateUnreadable
from live_test.results import comparable_record, same_resource

GROUP = "lpar-netboot"
SUBTASK = 77
BASELINE = "directed boot fixture"
WITNESS = "hmc_power_on_lpar (directed boot job and guest witness)"
ADAPTERS = {"nic", "scsi"}
WITNESSED = ("verified", "initramfs-only", "installer-only")
_BOOTING_STATES = frozenset({"starting", "open firmware"})
_READINESS_POLL_SECONDS = 2
Text = Annotated[str, Field(min_length=1, max_length=1024)]
Sha = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]


class Fixture(BaseModel):
    """Values recorded privately for this single physical test."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    commit: Sha
    tree: Sha
    host: Text
    system: ResourceUUID
    partition: ResourceUUID
    vios: ResourceUUID
    vios_name: Text
    profile_uuid: ResourceUUID
    profile_name: Text
    disk: Text
    mapping_id: Text
    nic_slot: int = Field(gt=0)
    scsi_slot: int = Field(gt=0)
    vlan: int = Field(ge=1, le=4094)
    netboot: Netboot
    initial_assignment: Literal["fedora"]
    release_selection: Literal["centos_9le_stream"]
    first_use_attested: Literal[True]
    exclusive_custody_attested: Literal[True]
    interface: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,15}$")
    interactive_install: Literal[True]

    @field_validator(
        "first_use_attested",
        "exclusive_custody_attested",
        "interactive_install",
        mode="before",
    )
    @classmethod
    def _affirmative(cls, value):
        if value is not True:
            raise ValueError("An explicit true operator attestation is required")
        return value


class ConsoleConflict(ValueError):
    """The directed job could not open the partition terminal (REST0293)."""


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
    netboot_handoff.require_fresh_directory(Path(path).parent)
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
    if leaf_text(vs["VirtualSlotNumber"]) != str(f.scsi_slot) or not same_resource(
        peer["remote_vios_uuid"], f.vios
    ):
        raise ValueError("SCSI slot or serving VIOS differs from fixture")
    if not same_resource(mapping["lpar_uuid"], f.partition) or (
        mapping["id"],
        mapping["backing_kind"],
        mapping["backing_name"],
    ) != (f.mapping_id, "VirtualDisk", f.disk):
        raise ValueError("Scoped backing disk or mapping identity differs from fixture")
    return {
        "nic": network["UUID"],
        "scsi": scsi["UUID"],
        "remote_id": peer["remote_partition_id"],
        "remote_slot": peer["remote_slot"],
        "state": str(await read("hmc_get_lpar_state")).casefold(),
    }


def _same(found, expected):
    """Compare inventories or baselines, ignoring letter case in adapter UUIDs."""
    return comparable_record(found, ADAPTERS) == comparable_record(expected, ADAPTERS)


async def _power_state(call, f):
    status, data = await call(
        "hmc_get_lpar_state",
        lpar_name_or_uuid=str(f.partition),
        system_name_or_uuid=str(f.system),
    )
    if status != "PASS":
        raise ValueError("Cannot read hmc_get_lpar_state for directed boot")
    return str(data).casefold()


def _check_profile(rows, f, inventory):
    profile = _one(
        [row for row in rows if same_resource(row.get("UUID"), f.profile_uuid)],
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
    saved = leaf_text(nic.get("MaCAddressValue"))
    if not isinstance(saved, str) or saved.lower() != _mac(f.netboot.adapter_mac):
        raise ValueError("Profile saved MAC missing or different from the fixture")
    if tuple(
        leaf_text(disk[k])
        for k in ("VirtualSlotNumber", "RemoteSlotNumber", "RemotePartitionID")
    ) != (str(f.scsi_slot), str(inventory["remote_slot"]), str(inventory["remote_id"])):
        raise ValueError("Saved profile would change the retained disk connection")
    return profile


async def _baseline(hmc, state, call, f, *, required_state="not activated"):
    system = await resolve_system_uuid(hmc, state.config.system_name)
    lpar = await resolve_lpar_uuid(
        hmc, state.config.lp3_name, system_name_or_uuid=system
    )
    vios = await resolve_vios_uuid(hmc, f.vios_name, system_name_or_uuid=system)
    if hmc.config.host != f.host or not (
        same_resource(system, f.system)
        and same_resource(lpar, f.partition)
        and same_resource(vios, f.vios)
    ):
        raise ValueError(
            "Fixture HMC, managed system, partition or serving VIOS differs"
        )
    observed = await _inventory(call, f)
    if observed["state"] != required_state:
        raise ValueError(
            "Partition power state differs from the required fixture state"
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


class _BootObserver:
    """Capture one bounded passive session after a verified directed activation."""

    ACK = re.compile(rb"(?:^|\n)[ \t]*Open Completed\.[ \t]*\r?\n")

    def __init__(self):
        self.opened = asyncio.Event()
        self.stream = bytearray()
        self.offset = None
        self.ack_time = None
        self.accept_until = None
        self.capture = None

    def collect(self, chunk):
        self.stream.extend(chunk[: 262144 - len(self.stream)])
        now = asyncio.get_running_loop().time()
        if (
            self.offset is None
            and self.accept_until is not None
            and now < self.accept_until
            and (match := self.ACK.search(self.stream))
        ):
            self.offset = match.end()
            self.ack_time = now
            self.opened.set()

    async def open(self, hmc, names):
        deadline = asyncio.get_running_loop().time() + 45
        self.accept_until = deadline
        self.capture = asyncio.create_task(
            _capture_with_observer(
                hmc,
                *names,
                on_chunk=self.collect,
                on_end=None,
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
            if (
                self.offset is None
                or self.ack_time is None
                or self.ack_time >= deadline
            ):
                raise ValueError("Passive console acknowledgement missing")
        finally:
            self.accept_until = None
            ready.cancel()

    async def finish(self):
        if self.capture is None:
            raise ValueError("Passive capture was never started")
        if not self.capture.done():
            self.capture.cancel()
        cancelled = False
        while not self.capture.done():
            try:
                await asyncio.shield(self.capture)
            except asyncio.CancelledError:
                cancelled = True
        return self.capture.result(), cancelled


async def _after_discovery(hmc, state, call, f, baseline):
    async with asyncio.timeout(60):
        while True:
            observed = await _inventory(call, f)
            if not _same(
                {**observed, "state": baseline["observed"]["state"]},
                baseline["observed"],
            ):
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
        if not _same(fresh, {key: baseline[key] for key in fresh}):
            raise ValueError("Directed boot fixture changed during discovery")


def _guest_expectations(f, assignment):
    return netboot_guest.Expected(
        f.netboot.adapter_mac.lower(),
        f.interface,
        f.netboot.ip_address,
        f.netboot.gateway,
        f.netboot.subnet_mask,
        assignment.stage2_url,
        assignment.repo_url,
    )


async def _release_observation(observer, released):
    outcome = None
    interrupted = False
    try:
        if observer.capture is not None:
            outcome, interrupted = await observer.finish()
    finally:
        released(
            bool(outcome and outcome.released),
            bytes(observer.stream),
            observer.offset,
            outcome.stop_reason if outcome else "unproven",
        )
    if interrupted:
        raise asyncio.CancelledError
    if not outcome or not outcome.released:
        raise ValueError("Console release was not proven")


async def _observe_boot(hmc, f, prepare_directed, running, released):
    hmc.prepare_directed = prepare_directed
    async with asyncio.timeout(None) as readiness:
        hmc.readiness = readiness
        result = await power_on_lpar(
            hmc,
            f.partition,
            system_name_or_uuid=f.system,
            activation=PowerOnActivation(
                partition_profile_uuid=f.profile_uuid,
                operation_type="netboot",
                netboot=f.netboot,
            ),
            wait=True,
        )
        job = result.job or {}
        outcome = job_outcome(hmc.directed_id or "", job)
        if (
            outcome.status not in SUCCESSFUL_JOB_STATUSES
            and netboot_jobs.console_conflict(job)
        ):
            raise ConsoleConflict(netboot_jobs.CONSOLE_CONFLICT)
        if (
            hmc.terminal_time is None
            or result.already_activated
            or netboot_jobs.raw_id(job) != hmc.directed_id
            or job_outcome(hmc.directed_id, job).status not in SUCCESSFUL_JOB_STATUSES
            or result.warnings
        ):
            raise ValueError("Directed terminal and product result did not agree")
        deadline = hmc.terminal_time + 60
        await running()
        names = await _console_names(hmc, f.partition, f.system)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Readiness exceeded the directed terminal budget")
    hmc.advance("running fixture")
    observer = _BootObserver()
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError("Readiness expired before passive console open")
    hmc.advance("console open intent")
    task = asyncio.current_task()
    cancellations = task.cancelling() if task else 0
    was_cancelled = False
    try:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Readiness expired during open checkpoint")
        await observer.open(hmc, names)
        hmc.advance(
            "passive console ready",
            offset=observer.offset,
            terminal_to_ack_seconds=observer.ack_time - hmc.terminal_time,
        )
        if observer.capture is None or observer.ack_time - hmc.terminal_time >= 105:
            raise ValueError("Passive capture missing or late after acknowledgement")
        outcome = await asyncio.shield(observer.capture)
        if outcome.error or outcome.stop_reason not in {
            "remote-close",
            "max_bytes",
            "duration",
            "idle",
        }:
            raise ValueError("Passive capture ended without a usable collection")
        assignment = hmc.assignment
        expected = _guest_expectations(f, assignment)
        result = netboot_guest.guest_result(
            bytes(observer.stream[observer.offset :]), expected
        )
        hmc.checkpoint(
            "guest network kernel and image",
            {
                "guest_result": result,
                "package_source_verified": result == "verified"
                and assignment.repo_url is not None,
            },
        )
        if result not in WITNESSED:
            raise ValueError("CentOS guest witness incomplete or contradictory")
    except asyncio.CancelledError:
        was_cancelled = True
        raise
    finally:
        try:
            await _release_observation(observer, released)
        except Exception:
            if was_cancelled or (task and task.cancelling() > cancellations):
                raise asyncio.CancelledError from None
            raise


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
            if hmc.assignment is not None:
                values = {**values, "handoff_sha256": hmc.assignment.handoff_sha256}
            state.record(SUBTASK, phase, "PASS", {"binding": digest, **values})
            state.checkpoint()

        async with netboot_jobs.ObservedClient(state.hmc_config, f, checkpoint) as hmc:
            baseline = await _baseline(hmc, state, partial(state.call, client), f)
            baseline.update(attempt=attempt, connection=hmc_identity(state.hmc_config))
            digest = netboot_jobs.binding(baseline)
            state.record(SUBTASK, BASELINE, "PASS", baseline)
            state.checkpoint()

            console_path = str(Path(path).parent / "passive-console.json")
            private_files.write(console_path, {"pending": True}, fresh=True)

            private_files.write(
                path + ".attempt", {"attempt": attempt, "binding": digest}, fresh=True
            )

            directory = Path(path).parent
            call = partial(state.call, client)

            async def prepare_directed():
                await _after_discovery(hmc, state, call, f, baseline)
                hmc.advance("post-discovery fixture")
                if not isinstance(hmc.discovery_id, str) or hmc.location is None:
                    raise ValueError("Discovery identity or selected location missing")
                invitation = netboot_handoff.DiscoveryBinding(
                    attempt,
                    digest,
                    hmc.discovery_id,
                    hmc.location,
                )
                hmc.advance(
                    "switch invitation intent",
                    discovery_job_id=hmc.discovery_id,
                    slot_location=hmc.location,
                )
                hmc.assignment = await netboot_handoff.await_assignment(
                    directory, invitation
                )
                hmc.advance("switch accepted")
                async with asyncio.timeout(60):
                    after = await _baseline(hmc, state, call, f)
                if not _same(after, {key: baseline[key] for key in after}):
                    raise ValueError("Fixture changed during assignment handoff")
                hmc.advance("post-switch fixture")

            async def running():
                while await _power_state(call, f) in _BOOTING_STATES:
                    await asyncio.sleep(_READINESS_POLL_SECONDS)
                after = await _baseline(hmc, state, call, f, required_state="running")
                expected = {
                    **baseline,
                    "observed": {**baseline["observed"], "state": "running"},
                }
                if not _same(after, {key: expected[key] for key in after}):
                    raise ValueError("Running partition and attached disk not verified")

            def released(value, console_bytes, offset, reason):
                if hmc.assignment is None:
                    raise ValueError("Missing accepted handoff for console release")
                capture = {
                    "binding": digest,
                    "handoff_sha256": hmc.assignment.handoff_sha256,
                    "raw_base64": base64.b64encode(console_bytes).decode("ascii"),
                    "ack_offset": offset,
                    "termination": reason,
                }
                private_files.write(
                    console_path, capture, maximum=4 * private_files.LIMIT
                )
                state.record(
                    SUBTASK,
                    "sealed console release",
                    "PASS" if value else "FAIL",
                    {
                        "binding": digest,
                        "handoff_sha256": hmc.assignment.handoff_sha256,
                        "released": value,
                        "capture_sha256": netboot_jobs.binding(capture),
                    },
                )
                state.checkpoint()

            await _observe_boot(hmc, f, prepare_directed, running, released)
            if hmc.assignment is None:
                raise ValueError("missing accepted handoff for completed directed boot")
            state.record_verified(
                SUBTASK,
                WITNESS,
                operation="lpar.power_on",
                scenario="st77-product-netboot",
                assertions=[Assertion("network-boot-started", True)],
                cleanup="passed",
                data={
                    "binding": digest,
                    "handoff_sha256": hmc.assignment.handoff_sha256,
                },
            )
    except (ValueError, OSError, HMCError, KeyError, TypeError, TimeoutError) as error:
        state.record(
            SUBTASK,
            WITNESS,
            "FAIL",
            str(error)
            if isinstance(error, ConsoleConflict)
            else f"Netboot incomplete ({type(error).__name__}); inspect stage receipts and recovery",
        )
    state.checkpoint()


@dataclass
class RecoveryFacts:
    fixture: Fixture
    before: dict
    connection: dict
    receipts: dict = field(default_factory=dict)
    witnessed: bool = False
    directed_intent: bool = False
    error: str = ""
    restoration: str = "not invited"
    guest_result: str = "unobserved"
    console_release: str = "not opened"
    slot_location: str | None = None
    unanswered: bool = False


def _job_record(phase, data, facts):
    kind, _, action = phase.partition(" ")
    if action == "receipt":
        job = data.get("job_id")
        if not netboot_jobs.valid_id(job) or job in {
            r[0] for r in facts.receipts.values()
        }:
            raise ValueError("Invalid or duplicate ST77 job receipt")
        facts.receipts[kind] = (job, None)
    if action == "terminal":
        job, _ = facts.receipts[kind]
        status = data.get("status")
        if (
            data.get("job_id") != job
            or status not in netboot_jobs.TERMINAL_JOB_STATUSES
        ):
            raise ValueError("Invalid ST77 terminal status")
        facts.receipts[kind] = (job, status)
        if status not in SUCCESSFUL_JOB_STATUSES:
            raise ValueError("ST77 HMC job ended unsuccessfully")


def _read_capture(directory, data, fixture, assignment, offset):
    capture = private_files.read(
        str(directory / "passive-console.json"), maximum=4 * private_files.LIMIT
    )
    if (
        not isinstance(capture, dict)
        or netboot_jobs.binding(capture) != data.get("capture_sha256")
        or capture.get("binding") != data["binding"]
        or capture.get("handoff_sha256") != assignment.handoff_sha256
        or capture.get("ack_offset") != offset
    ):
        raise ValueError("ST77 passive console artifact differs")
    raw = base64.b64decode(capture["raw_base64"], validate=True)
    if len(raw) > 262144:
        raise ValueError("ST77 console capture exceeds its bound")
    ack = _BootObserver.ACK.search(raw)
    if offset is not None and (ack.end() if ack else None) != offset:
        raise ValueError("ST77 console acknowledgement boundary differs")
    if offset is None or capture.get("termination") not in {
        "duration",
        "idle",
        "max_bytes",
        "remote-close",
    }:
        return "unobserved"
    return netboot_guest.guest_result(
        raw[offset:], _guest_expectations(fixture, assignment)
    )


def _read_stages(rows, baseline, facts, directory):
    digest = netboot_jobs.binding(baseline)
    invitation = assignment = offset = None
    guest_claim = None
    ordered = (
        *netboot_jobs.PHASES,
        "guest network kernel and image",
        "sealed console release",
        WITNESS,
    )
    index = 0
    for row in rows:
        phase, data = row.get("tool"), row.get("data")
        if phase == WITNESS and row.get("status") == "FAIL":
            if (
                row is rows[-1]
                and invitation
                and index == ordered.index("switch accepted")
            ):
                return invitation
            raise ValueError("ST77 operation incomplete")
        if (
            phase == "sealed console release"
            and facts.console_release == "unproven"
            and ordered[index]
            in {"passive console ready", "guest network kernel and image"}
        ):
            index = ordered.index(phase)
        if (
            index >= len(ordered)
            or phase != ordered[index]
            or not isinstance(data, dict)
            or data.get("binding") != digest
        ):
            raise ValueError("ST77 phase or baseline binding differs")
        index += 1
        if phase != "sealed console release" and row.get("status") != "PASS":
            raise ValueError("ST77 operation incomplete")
        if phase == "switch invitation intent":
            facts.restoration = "outstanding"
            if data.get("discovery_job_id") != facts.receipts["discovery"][0]:
                raise ValueError("Switch uses a different discovery job")
            invitation = netboot_handoff.DiscoveryBinding(
                baseline["attempt"],
                digest,
                data["discovery_job_id"],
                data["slot_location"],
            )
            facts.slot_location = invitation.slot_location
        if phase == "switch accepted":
            assignment = netboot_handoff.verify_acceptance(
                directory, invitation, data.get("handoff_sha256")
            )
        if (
            assignment is not None
            and data.get("handoff_sha256") != assignment.handoff_sha256
        ):
            raise ValueError("ST77 stage differs from accepted handoff")
        if assignment is None and "handoff_sha256" in data:
            raise ValueError("ST77 handoff boundary out of order")
        _job_record(phase, data, facts)
        if phase == "directed submission intent":
            facts.directed_intent = True
        if phase == "console open intent":
            facts.console_release = "unproven"
        if phase == "passive console ready":
            offset = data["offset"]
            latency = data["terminal_to_ack_seconds"]
            if (
                type(offset) is not int
                or not 0 < offset <= 262144
                or type(latency) not in (float, int)
                or not 0 <= latency < 105
            ):
                raise ValueError("ST77 passive console timing or offset invalid")
        if phase == "guest network kernel and image":
            guest_claim = data["guest_result"]
            if (
                assignment is None
                or guest_claim not in (*WITNESSED, "missing", "mismatch")
                or data.get("package_source_verified")
                is not (guest_claim == "verified" and assignment.repo_url is not None)
            ):
                raise ValueError("ST77 guest record invalid")
        if phase == "sealed console release":
            if data.get("released") is True and row.get("status") == "PASS":
                facts.console_release = "verified"
            elif data.get("released") != "False" or row.get("status") != "FAIL":
                # RunState redacts failed-row leaves into text before persisting them.
                raise ValueError("ST77 console release record contradictory")
            actual = _read_capture(directory, data, facts.fixture, assignment, offset)
            if guest_claim is not None and actual != guest_claim:
                raise ValueError("ST77 console differs from recorded guest evidence")
            if guest_claim is not None:
                facts.guest_result = actual
        if phase == WITNESS:
            if (
                facts.guest_result not in WITNESSED
                or facts.console_release != "verified"
            ):
                raise ValueError("ST77 guest or release unverified")
            facts.witnessed = True


def _unanswered_invitation(document, directory, rows, facts, binding):
    """Check the original failed run and reject extra or contradictory receipts."""
    run = document["run"]
    failure = rows[-1]
    if (
        run.get("group") != GROUP
        or run.get("subtasks") != [SUBTASK]
        or run.get("tree_clean") is not True
        or run.get("partial") is not False
        or document["results"] != rows
        or failure.get("result") != "failed"
        or not isinstance(failure.get("data"), str)
        or not re.fullmatch(
            r"Netboot incomplete \([a-zA-Z]+\); inspect stage receipts and recovery",
            failure["data"],
        )
        or any(row.get("result") != "observed" for row in rows[:-1])
        or any(row.get("note") != "" for row in rows)
        or not isinstance(facts.before, dict)
        or facts.before.get("state") != "not activated"
    ):
        raise ValueError("Incomplete or contradictory ST77 failure report")
    fields = (
        {"binding"},
        {"binding", "job_id"},
        {"binding", "job_id", "status"},
        {"binding"},
        {"binding", "discovery_job_id", "slot_location"},
    )
    for row, expected in zip(rows[1:-1], fields, strict=True):
        if set(row["data"]) != expected:
            raise ValueError("Unexpected ST77 checkpoint fields")
    path = Path(document["config"]["netboot_fixture"])
    fixture_data = netboot_handoff._verify_unanswered(
        directory, binding, path, document
    )
    if _validated_fixture(fixture_data) != facts.fixture:
        raise ValueError("Original ST77 fixture differs from baseline")


def recovery_input(document, directory):
    rows = [
        row
        for row in document.get("results", [])
        if isinstance(row, dict) and row.get("subtask") == SUBTASK
    ]
    if (
        not rows
        or rows[0].get("tool") != BASELINE
        or rows[0].get("status") != "PASS"
        or sum(row.get("tool") == BASELINE for row in rows) != 1
    ):
        raise ValueError("Cannot witness ST77 without one original baseline")
    baseline = rows[0]["data"]
    f = _validated_fixture(baseline["fixture"])
    firmware = baseline.get("firmware")
    if (
        f.commit != document.get("run", {}).get("tested_commit")
        or not isinstance(firmware, list)
        or len(firmware) != 3
        or any(type(n) is not int for n in firmware)
    ):
        raise ValueError("Cannot witness ST77 tested commit and firmware")
    connection = baseline.get("connection")
    if (
        not isinstance(connection, dict)
        or connection != document.get("hmc")
        or connection.get("host") != f.host
    ):
        raise ValueError("Recovery connection differs from the bound attempt")
    attempt = baseline["attempt"]
    if not isinstance(attempt, str) or str(UUID(attempt)) != attempt:
        raise ValueError("Invalid ST77 attempt identity")
    facts = RecoveryFacts(f, baseline["observed"], connection)
    if any(
        row.get("tool") == WITNESS and row.get("data") == netboot_jobs.CONSOLE_CONFLICT
        for row in rows
    ):
        print(netboot_jobs.CONSOLE_CONFLICT)
    try:
        unanswered = _read_stages(rows[1:], baseline, facts, directory)
        if unanswered:
            _unanswered_invitation(document, directory, rows, facts, unanswered)
            facts.unanswered = True
    except (ValueError, OSError, TypeError, KeyError):
        # Later intent rows can warn of side effects even when their evidence is unusable.
        if any(
            row.get("tool") in ("switch invitation intent", "switch accepted")
            for row in rows
        ):
            facts.restoration = "outstanding"
        if any(row.get("tool") == "directed submission intent" for row in rows):
            facts.directed_intent = True
        if facts.console_release == "not opened" and any(
            row.get("tool") == "console open intent" for row in rows
        ):
            facts.console_release = "unproven"
        facts.witnessed = False
        facts.error = "ST77 stage failed, incomplete or contradictory; retaining verified job prefix"
    if facts.restoration == "outstanding":
        try:
            facts.restoration = netboot_handoff.restoration_status(
                directory,
                attempt,
                netboot_jobs.binding(baseline),
                acceptance_reported=any(
                    row.get("tool") == "switch accepted" for row in rows
                ),
            )
        except (ValueError, OSError, TypeError):
            facts.restoration = "outstanding"
            facts.unanswered = False
        print(f"ST77 operator assignment restoration: {facts.restoration}")
    if facts.directed_intent and "directed" not in facts.receipts:
        print("ST77 directed submission uncertain: intent without verified receipt")
    print(
        f"ST77 guest evidence: {facts.guest_result}; console release: {facts.console_release}"
    )
    return facts


async def _recheck_jobs(call, facts, unread, config):
    for kind, (identifier, previous) in facts.receipts.items():
        try:
            status, data = await call("hmc_get_job", job_id=identifier)
            if status != "PASS" or not isinstance(data, dict):
                raise ValueError("job unavailable")
            if data.get("found") is False and data.get("job") is None:
                if facts.unanswered:
                    raise ValueError("Missing ST77 discovery readback")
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
                if facts.unanswered:
                    netboot_jobs._check_discovery(
                        data,
                        facts.fixture,
                        facts.slot_location,
                        config,
                    )
                if kind == "directed":
                    netboot_jobs.check_directed_echo(
                        entry,
                        facts.fixture,
                        facts.slot_location,
                        (facts.connection or {}).get("port"),
                    )
                    if netboot_jobs.console_conflict(entry):
                        print(netboot_jobs.CONSOLE_CONFLICT)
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


async def recover(call, facts):
    f, before, witnessed, receipts = (
        facts.fixture,
        facts.before,
        facts.witnessed,
        facts.receipts,
    )
    config = HMCConfig() if facts.connection is not None else None
    if config is not None and hmc_identity(config) != facts.connection:
        raise StateUnreadable("ST77 recovery requires the original HMC connection")
    unread = []
    findings = []
    try:
        actual = await _inventory(call, f)
        current = actual["state"]
        states = {
            "running",
            "not activated",
            "starting",
            "shutting down",
            "open firmware",
        }
        print(
            f"ST77 observed partition state: {current if current in states else 'other'}"
        )
        expected_state = "not activated" if not facts.directed_intent else current
        if receipts.get("directed", (None, None))[1] in SUCCESSFUL_JOB_STATUSES:
            expected_state = "running"
        if not _same(actual, {**before, "state": expected_state}):
            findings.append(
                Finding(
                    "ST77 target differs",
                    "Power state, adapter or disk changed",
                    "Inspect the designated partition without another boot.",
                )
            )
    except (ValueError, KeyError, TypeError, HMCError, OSError, StateUnreadable):
        unread.append("Cannot independently verify netboot partition and disk")

    await _recheck_jobs(call, facts, unread, config)
    if facts.error:
        unread.append(facts.error)
    if facts.restoration == "outstanding":
        guidance = "stop and reconcile possible effects before any retry"
        if facts.unanswered and not unread and not findings:
            guidance = (
                "pre-acceptance interruption, operator review only. "
                "Stop if the original service can still answer for this MAC. "
                "If the old service is unavailable, stop unless records prove "
                "continuous custody, first use, unchanged saved MAC, profile and disk, "
                "isolation from the original service, verified starting assignment, "
                "directed boot capability and restore path. Require a fresh baseline "
                "and fresh authorization for a separate attempt. "
                "Keep the original failure and hold."
            )
        unread.append(
            "ST77 operator assignment restoration outstanding; retain custody, "
            + guidance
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
