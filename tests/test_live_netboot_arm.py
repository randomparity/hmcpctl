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
@pytest.mark.parametrize(
    "drift",
    ["", "ethernet", "disk", "power", "missing_witness", "missing-scsi", "missing-nic"],
)
async def test_recovery_reads_scoped_adapters_and_attached_disk(fixture, drift):
    reads = []
    rows = {
        "ClientNetworkAdapter": [
            {
                "UUID": "abcdef01-2222-4333-8444-555555555555",
                "Resource": {
                    "MACAddress": fixture.netboot.adapter_mac,
                    "VirtualSlotNumber": "2",
                    "PortVLANID": "1",
                },
            }
        ],
        "VirtualSCSIClientAdapter": [
            {
                "UUID": "abcdef02-2222-4333-8444-555555555555",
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

    if drift.startswith("missing-"):
        kind = (
            "VirtualSCSIClientAdapter"
            if drift == "missing-scsi"
            else "ClientNetworkAdapter"
        )
        rows[kind][0]["UUID"] = None
        with pytest.raises(ValueError, match="valid adapter UUID"):
            await arm._inventory(call, fixture)
        return
    before = await arm._inventory(call, fixture)
    rows["hmc_get_lpar_state"] = "Not Activated" if drift == "power" else "Running"
    if drift == "ethernet":
        rows["ClientNetworkAdapter"][0]["Resource"]["VirtualSlotNumber"] = "1"
    if drift == "disk":
        rows["hmc_list_storage_mappings"][0]["backing_name"] = "other"
    if drift in {"ethernet", "disk", "missing_witness"}:
        with pytest.raises(arm.StateUnreadable):
            await arm.recover(
                call, (fixture, before, drift != "missing_witness", {}, None)
            )
    else:
        findings = await arm.recover(call, (fixture, before, True, {}, None))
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
    monkeypatch.setattr(arm.netboot_jobs, "ObservedClient", MagicMock())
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
async def test_console_loss_at_submission_cancels_before_release(monkeypatch, fixture):
    import asyncio
    from unittest.mock import AsyncMock

    from hmcpctl.ssh import console

    ready_to_send = asyncio.Event()
    releasing = asyncio.Event()
    calls = []

    class Session:
        _state = "open"
        released = True

        async def __aenter__(self):
            return self

        async def read(self):
            if not ready_to_send.is_set():
                return b"Open Completed."
            return b""

        async def __aexit__(self, *exc):
            releasing.set()
            await asyncio.sleep(0)

    observer = arm._BootObserver(None, fixture)
    monkeypatch.setattr(console, "ConsoleSession", lambda *args: Session())
    monkeypatch.setattr(arm, "_console_names", AsyncMock(return_value=("sys", "lp")))

    async def operate():
        await observer.open()
        observer.start_evidence()
        ready_to_send.set()
        await releasing.wait()
        calls.append("PowerOn")

    observer.activation = asyncio.create_task(operate())
    with pytest.raises(asyncio.CancelledError):
        async with asyncio.timeout(2):
            await observer.activation
    assert (await observer.close()).released
    assert not calls


@pytest.mark.parametrize(
    "fault",
    ["", "alias", "missing", "binding", "release", "release-unproven", "partial"],
)
def test_recovery_binds_each_receipt_and_witness_to_one_attempt(fixture, fault, capsys):
    from live_test.arms import netboot_jobs as jobs

    baseline = {
        "fixture": fixture.model_dump(),
        "observed": {},
        "firmware": [10, 3, 1060],
        "connection": {"host": fixture.host},
        "attempt": "44444444-5555-4666-8777-888888888888",
    }
    token = jobs.binding(baseline)

    def row(tool, data):
        return {"tool": tool, "subtask": 77, "status": "PASS", "data": data}

    rows = [row(arm.BASELINE, baseline)]
    for phase in jobs.PHASES:
        if fault == "partial" and phase == "directed receipt":
            break
        data = {"binding": token}
        if phase.endswith(("receipt", "terminal")):
            data["job_id"] = (
                "d" if phase.startswith("discovery") or fault == "alias" else "p"
            )
        if phase.endswith("terminal"):
            data["status"] = "COMPLETED_OK"
        if fault == "missing" and phase == "directed receipt":
            del data["job_id"]
        if fault == "binding" and phase == "directed terminal":
            data["binding"] = "another"
        rows.append(row(phase, data))
    rows.extend(
        [
            row(
                "guest network kernel and image",
                {"network_kernel_and_image": True, "binding": token},
            ),
            row(
                "sealed console release",
                {
                    "released": fault != "release-unproven",
                    "binding": "unrelated" if fault == "release" else token,
                },
            ),
            row(arm.WITNESS, {"network_kernel_and_image": True, "binding": token}),
        ]
    )
    doc = {
        "results": rows,
        "hmc": baseline["connection"],
        "run": {"tested_commit": fixture.commit},
    }
    if fault in {"alias", "missing", "binding"}:
        with pytest.raises(ValueError):
            arm.recovery_input(doc)
        return
    _, _, witnessed, receipts, _ = arm.recovery_input(doc)
    assert witnessed == (fault == "")
    assert receipts["discovery"] == ("d", "COMPLETED_OK")
    if fault == "partial":
        assert "uncertain" in capsys.readouterr().out and "directed" not in receipts
    else:
        assert receipts["directed"] == ("p", "COMPLETED_OK")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["reaped", "changed", "unreadable"])
async def test_recovery_checks_recorded_job_on_original_connection(
    fixture, monkeypatch, capsys, status
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    connection = SimpleNamespace(
        host=fixture.host, port=443, user="user", verify_ssl=True
    )
    monkeypatch.setattr(arm, "HMCConfig", lambda: connection)
    monkeypatch.setattr(arm, "_inventory", AsyncMock(return_value={"state": "running"}))
    reads = []

    async def call(tool, *, job_id):
        assert tool == "hmc_get_job"
        reads.append(job_id)
        if status == "unreadable":
            return "FAIL", None
        if status == "changed":
            return "PASS", {"found": True, "job": {"Resource": {"JobID": "incorrect"}}}
        return "PASS", {"found": False, "job": None}

    args = (
        fixture,
        {"state": "not activated"},
        True,
        {
            "discovery": ("discovery-private", "COMPLETED_OK"),
            "directed": ("directed-private", "COMPLETED_OK"),
        },
        arm.hmc_identity(connection),
    )
    if status == "reaped":
        assert await arm.recover(call, args) == []
        assert reads == ["discovery-private", "directed-private"]
        output = capsys.readouterr().out
        assert "current job unavailable" in output and "directed-private" not in output
    else:
        with pytest.raises(arm.StateUnreadable):
            await arm.recover(call, args)


@pytest.mark.parametrize(
    "href",
    [
        "https://other.test:443/rest/api/uom/jobs/job",
        "/rest/api/uom/jobs/else",
        "//example.test/rest/api/uom/jobs/job",
        "/rest/api/uom/jobs/job?",
        "https://example.test:0/rest/api/uom/jobs/job",
        "https://user@example.test/rest/api/uom/jobs/job",
        "/rest/api/uom/jobs/job%00",
        "/rest/api/uom/jobs/job\n",
    ],
)
def test_job_link_never_retargets(href):
    from types import SimpleNamespace

    with pytest.raises(ValueError):
        arm.netboot_jobs.check_href(
            href, "job", SimpleNamespace(host="example.test", port=443)
        )


@pytest.mark.asyncio
async def test_recovery_reads_directed_job_despite_inventory_and_discovery_failures(
    fixture, monkeypatch, capsys
):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(
        arm, "_inventory", AsyncMock(side_effect=ValueError("private host error"))
    )
    reads = []

    async def call(tool, *, job_id):
        reads.append(job_id)
        if job_id == "d":
            raise OSError("private connection error")
        return "PASS", {
            "found": True,
            "job": {"Resource": {"JobID": "p", "Status": "COMPLETED_OK"}},
        }

    with pytest.raises(
        arm.StateUnreadable, match="partition and disk.*discovery"
    ) as failure:
        await arm.recover(
            call,
            (
                fixture,
                {},
                False,
                {"discovery": ("d", "COMPLETED_OK"), "directed": ("p", None)},
                None,
            ),
        )
    assert reads == ["d", "p"]
    assert "directed prior unknown; current job COMPLETED_OK" in capsys.readouterr().out
    assert (
        "discovery prior COMPLETED_OK; current job unreadable or contradictory"
        in str(failure.value)
    )
    assert "private" not in str(failure.value)


def test_durable_results_sync_file_before_replace_and_directory_after(
    tmp_path, monkeypatch
):
    import os
    import stat

    from live_test import evidence

    sync = os.fsync
    replace = os.replace
    events = []

    def traced_sync(fd):
        events.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        return sync(fd)

    def traced_replace(*args):
        events.append("replace")
        return replace(*args)

    monkeypatch.setattr(os, "fsync", traced_sync)
    monkeypatch.setattr(os, "replace", traced_replace)
    path = tmp_path / "report.json"
    evidence.write_results(path, "{}", durable=True)
    assert path.read_text() == "{}"
    assert events == ["file", "replace", "directory"]
