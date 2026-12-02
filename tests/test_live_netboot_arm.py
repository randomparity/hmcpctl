"""The one directed boot requires independent guest and recovery evidence."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from live_test.arms import product_netboot as arm


def test_guest_evidence_needs_network_kernel_and_matching_installer():
    marker = b"Booting initrd of Test Linux"
    mac = "02:00:00:00:00:01"
    repository = "http://example.test/install"
    command = (
        b"command line: BOOT_IMAGE=020000000001/ppc/ppc64/vmlinuz "
        b"ifname=net0:02:00:00:00:00:01 ip=192.0.2.4::192.0.2.1:255.255.255.0 "
        b"inst.stage2=http://example.test/install\n"
    )
    assert arm.guest_witness(
        command + marker, mac, repository, marker.decode(), "192.0.2.4"
    )
    for invalid in (
        marker + command,
        *(
            command.rstrip() + b" " + extra + b"\n" + marker
            for extra in (
                b"inst.stage2=http://other.test/install",
                b"BOOT_IMAGE=/dev/disk",
                b"ip=dhcp",
                b"ifname=other:02:00:00:00:00:02",
            )
        ),
        command + b"command line: BOOT_IMAGE=/dev/disk\n" + marker,
        command.rstrip() + b" inst.ks=http://example.test/automatic\n" + marker,
        command.replace(b"020000000001/", b"disk/") + marker,
        command.replace(b"example.test", b"unrelated.test") + marker,
        command + b"some other operating system",
    ):
        assert not arm.guest_witness(
            invalid, mac, repository, marker.decode(), "192.0.2.4"
        )


def test_recovery_refuses_run_without_completed_observer():
    with pytest.raises(ValueError, match="witness"):
        arm.recovery_input({"results": []})


@pytest.fixture
def fixture():
    return arm.Fixture.model_validate(
        {
            "commit": "a" * 40,
            "tree": "b" * 40,
            "host": "example.test",
            "system": "11111111-1111-4111-8111-111111111111",
            "partition": "22222222-2222-4222-8222-222222222222",
            "vios": "33333333-3333-4333-8333-333333333333",
            "vios_name": "vios",
            "profile_uuid": "44444444-4444-4444-8444-444444444444",
            "profile_name": "boot",
            "disk": "disk",
            "mapping_id": "vhost0/vtscsi0",
            "nic_slot": 2,
            "scsi_slot": 3,
            "vlan": 1,
            "netboot": {
                "adapter_mac": "02:00:00:00:00:01",
                "ip_address": "192.0.2.4",
                "server_ip_address": "192.0.2.10",
                "gateway": "192.0.2.1",
                "subnet_mask": "255.255.255.0",
            },
            "repository": "http://example.test/install",
            "image_marker": "Booting initrd of Test Linux",
            "interactive_install": True,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["", "disk", "job", "console", "reserved"])
async def test_one_activation_after_open_and_release_on_failure(
    monkeypatch, fixture, failure
):
    import asyncio
    from types import SimpleNamespace

    booted = asyncio.Event()
    calls = []

    async def capture(hmc, *names, on_chunk, **kwargs):
        on_chunk(b"Open Completed.")
        try:
            await booted.wait()
        except asyncio.CancelledError:
            return SimpleNamespace(released=True, error=None)
        kernel = "disk" if failure == "disk" else "020000000001"
        on_chunk(
            (
                f"command line: BOOT_IMAGE={kernel}/ppc/ppc64/vmlinuz "
                "ifname=net0:02:00:00:00:00:01 ip=192.0.2.4::192.0.2.1 "
                "inst.stage2=http://example.test/install\nBooting initrd of Test Linux"
            ).encode()
        )
        return SimpleNamespace(released=failure != "console", error=None)

    async def activate(hmc, lpar, **kwargs):
        calls.append("boot")
        assert lpar == str(fixture.partition)
        assert (
            kwargs["netboot"] is fixture.netboot
            and kwargs["operation_type"] == "netboot"
        )
        assert kwargs["partition_profile_uuid"] == str(fixture.profile_uuid)
        booted.set()
        return SimpleNamespace(
            warnings=(),
            job={
                "Resource": {
                    "JobID": "job1",
                    "Status": "FAILED" if failure == "job" else "COMPLETED_OK",
                }
            },
        )

    def reserve():
        calls.append("reserve")
        if failure == "reserved":
            raise FileExistsError("previous attempt")

    from unittest.mock import AsyncMock

    monkeypatch.setattr(arm, "_console_names", AsyncMock(return_value=("sys", "lp")))
    monkeypatch.setattr(arm, "_capture_with_observer", capture)
    monkeypatch.setattr(arm, "power_on_lpar", activate)
    run = arm._observe_boot(
        None,
        fixture,
        reserve,
        lambda released, data: calls.append(("release", released)),
    )
    if failure:
        with pytest.raises((ValueError, FileExistsError)):
            await run
    else:
        await run
    assert calls == [
        "reserve",
        *(["boot"] if failure != "reserved" else []),
        ("release", failure != "console"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["", "ethernet", "disk", "power", "missing_witness"])
async def test_recovery_reads_scoped_adapters_and_attached_disk(fixture, drift):
    reads = []
    rows = {
        "ClientNetworkAdapter": [
            {
                "UUID": "n",
                "Resource": {
                    "MACAddress": fixture.netboot.adapter_mac,
                    "VirtualSlotNumber": "2",
                    "PortVLANID": "1",
                },
            }
        ],
        "VirtualSCSIClientAdapter": [
            {
                "UUID": "s",
                "Resource": {"VirtualSlotNumber": "3"},
                "paired_identity": {
                    "remote_vios_uuid": str(fixture.vios),
                    "remote_partition_id": 5,
                    "remote_slot": 8,
                },
            }
        ],
        "hmc_list_storage_mappings": [
            {
                "id": fixture.mapping_id,
                "backing_kind": "VirtualDisk",
                "backing_name": fixture.disk,
                "lpar_uuid": str(fixture.partition),
            }
        ],
        "hmc_get_lpar_state": "Not Activated",
    }

    async def call(tool, **arguments):
        reads.append(tool)
        assert arguments["lpar_name_or_uuid"] == str(fixture.partition)
        return "PASS", rows[arguments.get("adapter_type", tool)]

    before = await arm._inventory(call, fixture)
    rows["hmc_get_lpar_state"] = "Not Activated" if drift == "power" else "Running"
    if drift == "ethernet":
        rows["ClientNetworkAdapter"][0]["Resource"]["VirtualSlotNumber"] = "1"
    if drift == "disk":
        rows["hmc_list_storage_mappings"][0]["backing_name"] = "other"
    if drift in {"ethernet", "disk", "missing_witness"}:
        with pytest.raises(arm.StateUnreadable):
            await arm.recover(call, (fixture, before, drift != "missing_witness"))
    else:
        findings = await arm.recover(call, (fixture, before, True))
        assert bool(findings) == (drift == "power")
    assert reads.count("hmc_list_storage_mappings") == 2


def test_fixture_preserves_hmc_uuid_spelling_and_masks_invalid_input(fixture):
    from pydantic import ValidationError

    raw = fixture.model_dump()
    raw["partition"] = "ABCDEF01-2222-4333-8444-555555555555"
    assert arm.Fixture.model_validate(raw).partition == raw["partition"]
    raw["partition"] = "private-value-sentinel"
    with pytest.raises(ValidationError) as error:
        arm.Fixture.model_validate(raw)
    assert raw["partition"] not in str(error.value)


@pytest.mark.asyncio
async def test_profile_warning_prevents_console_and_activation(fixture, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    hmc = AsyncMock()
    hmc.config = SimpleNamespace(host=fixture.host)
    current = {
        "LogicalPartitionProfile": [
            {
                "UUID": fixture.profile_uuid,
                "Resource": {
                    "ProfileName": fixture.profile_name,
                    "IOConfigurationInstance": {
                        "ProfileVirtualIOAdapters": {
                            "ProfileVirtualIOAdapterSubclass": [
                                {
                                    "ProfileClientNetworkAdapter": {
                                        "VirtualSlotNumber": "2",
                                        "PortVLANID": "1",
                                    }
                                },
                                {
                                    "ProfileVirtualSCSIClientAdapter": {
                                        "VirtualSlotNumber": "3",
                                        "RemoteSlotNumber": "4",
                                        "RemotePartitionID": "5",
                                    }
                                },
                            ]
                        }
                    },
                },
            }
        ],
        "VirtualFibreChannelClientAdapter": [{"Resource": {"VirtualSlotNumber": "9"}}],
    }

    async def read(kind, resource_id, child):
        return current.get(child, [])

    hmc.list_child.side_effect = read
    for method, value in (
        ("resolve_system_uuid", fixture.system),
        ("resolve_lpar_uuid", fixture.partition),
        ("resolve_vios_uuid", fixture.vios),
        ("_inventory", {"state": "not activated", "remote_slot": 4, "remote_id": 5}),
    ):
        monkeypatch.setattr(arm, method, AsyncMock(return_value=value))
    config = SimpleNamespace(system_name="system", lp3_name="partition")
    with pytest.raises(ValueError, match="omit a current adapter"):
        await arm._baseline(hmc, SimpleNamespace(config=config), AsyncMock(), fixture)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_console_capture_holds_new_attempt(
    fixture, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    path = str(tmp_path / "fixture")
    arm.private_files.write(path + ".console.json", {"first": True}, fresh=True)
    monkeypatch.setattr(arm, "fixture", lambda _: fixture)
    monkeypatch.setattr(arm, "_baseline", AsyncMock(return_value={}))
    monkeypatch.setattr(arm, "HMCClient", MagicMock())
    observe = AsyncMock()
    monkeypatch.setattr(arm, "_observe_boot", observe)
    state = MagicMock()
    state.group = arm.GROUP
    state.config = SimpleNamespace(netboot_fixture=path)
    await arm.exercise_product_netboot(MagicMock(), state)
    observe.assert_not_awaited()
    assert state.record.call_args.args[2] == "FAIL"
    assert arm.private_files.read(path + ".console.json") == {"first": True}
    assert not Path(path + ".attempt").exists()


def test_validation_masks_nested_network_errors_on_recovery(fixture):
    raw = fixture.model_dump()
    raw["netboot"]["ip_address"] = "private-network-value"
    doc = {
        "results": [
            {
                "subtask": 77,
                "tool": arm.BASELINE,
                "status": "PASS",
                "data": {"fixture": raw},
            }
        ]
    }
    with pytest.raises(ValueError, match="Invalid private ST77 fixture") as error:
        arm.recovery_input(doc)
    assert "private-network-value" not in str(error.value)


@pytest.mark.asyncio
async def test_console_loss_during_discovery_holds_power_on_and_reservation(
    monkeypatch, fixture, tmp_path
):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hmcpctl.ssh import console

    discovery = asyncio.Event()
    releasing = asyncio.Event()
    calls = []
    path = tmp_path / "intent"

    class Session:
        _state = "open"
        released = True

        async def __aenter__(self):
            return self

        async def read(self):
            if not discovery.is_set():
                return b"Open Completed."
            return b""

        async def __aexit__(self, *exc):
            releasing.set()
            await asyncio.sleep(0)

    async def activate(*args, **kwargs):
        discovery.set()
        await releasing.wait()
        calls.append("PowerOn")
        return SimpleNamespace(job=None, warnings=())

    monkeypatch.setattr(console, "ConsoleSession", lambda *args: Session())
    monkeypatch.setattr(arm, "_console_names", AsyncMock(return_value=("sys", "lp")))
    monkeypatch.setattr(arm, "power_on_lpar", activate)
    released = []
    with pytest.raises(ValueError, match="Console ended"):
        async with asyncio.timeout(2):
            await arm._observe_boot(
                None,
                fixture,
                lambda: arm.private_files.write(path, {"reserved": True}, fresh=True),
                lambda success, _: released.append(success),
            )
    assert not calls
    assert released == [True]
    assert arm.private_files.read(path) == {"reserved": True}
