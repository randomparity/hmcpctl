"""ST77 observes one directed network boot on an operator-prepared inactive LPAR."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.jobs import SUCCESSFUL_JOB_STATUSES, Netboot, job_identifier, job_outcome
from hmcpctl.operations.lpar.activation import power_on_lpar
from hmcpctl.operations.lpar.console import _console_names
from hmcpctl.operations.lpar.profiles.sync import profile_adapter_warnings
from hmcpctl.resource_identity import (
    resolve_lpar_uuid,
    resolve_system_uuid,
    resolve_vios_uuid,
)
from hmcpctl.ssh.console import _capture_with_observer
from hmcpctl.xmlutil import console_version, leaf_text
from live_test import private_files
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


async def _observe_boot(hmc, f, reserve, record_release):
    opened = asyncio.Event()
    stream = bytearray()
    ended = False
    activation = None

    def stop_activation():
        nonlocal ended
        ended = True
        if activation is not None and not activation.done():
            activation.cancel()

    def collect(chunk):
        stream.extend(chunk)
        if not opened.is_set() and b"Open Completed." in stream:
            opened.set()

    names = await _console_names(hmc, str(f.partition), str(f.system))
    capture = asyncio.create_task(
        _capture_with_observer(
            hmc,
            *names,
            on_end=stop_activation,
            duration_seconds=900,
            idle_timeout_seconds=660,
            max_bytes=262144,
            on_chunk=collect,
            stop_on_cancel=True,
        )
    )
    ready = asyncio.create_task(opened.wait())
    try:
        await asyncio.wait(
            (capture, ready), timeout=45, return_when=asyncio.FIRST_COMPLETED
        )
        if ended or capture.done() or not opened.is_set():
            raise ValueError("No sealed console before activation")
        stream.clear()
        reserve()
        activation = asyncio.create_task(
            power_on_lpar(
                hmc,
                str(f.partition),
                system_name_or_uuid=str(f.system),
                partition_profile_uuid=str(f.profile_uuid),
                operation_type="netboot",
                netboot=f.netboot,
                wait=True,
            )
        )
        try:
            result = await activation
        except asyncio.CancelledError:
            if not ended:
                raise
            raise ValueError(
                "Console ended during directed boot; inspect the target before any further action"
            ) from None
        job = result.job or {}
        identifier = job_identifier(job)
        if (
            not identifier
            or job_outcome(identifier, job).status not in SUCCESSFUL_JOB_STATUSES
            or result.warnings
        ):
            raise ValueError(
                "Directed netboot did not return a successful job without profile warnings"
            )
        completed = await capture
        if completed.error or not guest_witness(
            bytes(stream),
            f.netboot.adapter_mac,
            f.repository,
            f.image_marker,
            f.netboot.ip_address,
        ):
            raise ValueError(
                "Expected network kernel, static source, stage2 and guest image were not observed"
            )
    finally:
        ready.cancel()
        if not ended and not capture.done():
            capture.cancel()
        outcome = await capture
        record_release(outcome.released, bytes(stream))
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
        async with HMCClient(state.hmc_config) as hmc:
            baseline = await _baseline(hmc, state, partial(state.call, client), f)
            state.record(SUBTASK, BASELINE, "PASS", baseline)
            state.checkpoint()

            console_path = path + ".console.json"
            private_files.write(console_path, {"pending": True}, fresh=True)

            def reserve():
                private_files.write(path + ".attempt", {"commit": f.commit}, fresh=True)
                state.record(
                    SUBTASK, "single PowerOn intent", "PASS", {"reserved": True}
                )
                state.checkpoint()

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
                    {"released": value},
                )
                state.checkpoint()

            await _observe_boot(hmc, f, reserve, released)
            state.record(SUBTASK, WITNESS, "PASS", {"network_kernel_and_image": True})
    except (ValueError, OSError, HMCError, KeyError, TypeError, TimeoutError) as error:
        state.record(
            SUBTASK, WITNESS, "FAIL", f"Netboot held: {type(error).__name__}: {error}"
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
    try:
        witnessed = (
            unique("single PowerOn intent") == {"reserved": True}
            and unique("sealed console release") == {"released": True}
            and unique(WITNESS) == {"network_kernel_and_image": True}
        )
    except ValueError:
        witnessed = False
    return f, baseline["observed"], witnessed


async def recover(call, baseline):
    f, before, witnessed = baseline
    try:
        actual = await _inventory(call, f)
    except (ValueError, KeyError, TypeError) as error:
        raise StateUnreadable(
            "Cannot independently verify netboot partition and disk"
        ) from error
    if actual != {**before, "state": "running"}:
        return [
            Finding(
                "ST77 target differs",
                "Power state, adapter or disk changed",
                "Inspect the designated partition without another boot.",
            )
        ]
    if not witnessed:
        raise StateUnreadable(
            "ST77 adapter and disk were observed, but the live job, guest or console release was not witnessed"
        )
    return []
