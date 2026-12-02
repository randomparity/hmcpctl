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

    async def capture(hmc, lpar, *, on_chunk, **kwargs):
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

    monkeypatch.setattr(arm, "capture_lpar_console_by_selector", capture)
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
