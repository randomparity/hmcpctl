"""The one directed boot requires independent guest and recovery evidence."""

import sys
from pathlib import Path

import pytest
from conftest import make_config
from resource_uuid_cases import INVALID_UUIDS, NON_STRING_UUIDS

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from live_test.arms import product_netboot as arm

FOREIGN = "abcdef99-9999-4999-8999-999999999999"


def test_recovery_refuses_run_without_completed_observer():
    with pytest.raises(ValueError, match="witness"):
        arm.recovery_input({"results": []}, Path("/unused"))


@pytest.fixture
def fixture():
    return arm.Fixture.model_validate(
        {
            "commit": "a" * 40,
            "tree": "b" * 40,
            "host": "example.test",
            "system": "abcdef11-1111-4111-8111-111111111111",
            "partition": "abcdef22-2222-4222-8222-222222222222",
            "vios": "abcdef33-3333-4333-8333-333333333333",
            "vios_name": "vios",
            "profile_uuid": "abcdef44-4444-4444-8444-444444444444",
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
            "initial_assignment": "fedora",
            "release_selection": "centos_9le_stream",
            "first_use_attested": True,
            "exclusive_custody_attested": True,
            "interface": "net0",
            "interactive_install": True,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        "",
        "ethernet",
        "disk",
        "power",
        "missing_witness",
        "missing-scsi",
        "missing-nic",
        "respelled",
        "other-nic",
        "other-vios",
        "other-partition",
    ],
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
        if tool == "hmc_get_job":
            return "PASS", {"found": False, "job": None}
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
    nic = rows["ClientNetworkAdapter"][0]
    scsi = rows["VirtualSCSIClientAdapter"][0]
    mapping = rows["hmc_list_storage_mappings"][0]
    if drift == "respelled":
        # One adapter changes case in the saved file, the other on the HMC.
        before["nic"] = before["nic"].upper()
        scsi["UUID"] = scsi["UUID"].upper()
        scsi["paired_identity"]["remote_vios_uuid"] = fixture.vios.upper()
        mapping["lpar_uuid"] = fixture.partition.upper()
    if drift == "other-nic":
        nic["UUID"] = FOREIGN
    if drift == "other-vios":
        scsi["paired_identity"]["remote_vios_uuid"] = FOREIGN
    if drift == "other-partition":
        mapping["lpar_uuid"] = FOREIGN
    if drift in {
        "ethernet",
        "disk",
        "missing_witness",
        "other-vios",
        "other-partition",
    }:
        with pytest.raises(arm.StateUnreadable):
            await arm.recover(
                call,
                arm.RecoveryFacts(
                    fixture,
                    before,
                    None,
                    {"directed": ("p", "COMPLETED_OK")},
                    drift != "missing_witness",
                    True,
                ),
            )
    else:
        findings = await arm.recover(
            call,
            arm.RecoveryFacts(
                fixture, before, None, {"directed": ("p", "COMPLETED_OK")}, True, True
            ),
        )
        assert bool(findings) == (drift in {"power", "other-nic"})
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
@pytest.mark.parametrize(
    ("saved", "named", "other"),
    [
        *((mac, "", None) for mac in ("020000000001", None, "020000000002")),
        *(
            ("020000000001", named, value)
            for named in ("system", "partition", "vios", "profile_uuid")
            for value in (FOREIGN, None, INVALID_UUIDS[1])
        ),
        ("020000000001", "duplicate", None),
    ],
)
async def test_interruption_profile_prevents_unsafe_activation(
    fixture, monkeypatch, saved, named, other
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    hmc = AsyncMock()
    hmc.config = SimpleNamespace(host=fixture.host)
    # The HMC answers in another letter case than the fixture file.
    found = {
        name: getattr(fixture, name).upper()
        for name in ("system", "partition", "vios", "profile_uuid")
    }
    if named in found:
        found[named] = other
    current = {
        "LogicalPartitionProfile": [
            {
                "UUID": found["profile_uuid"],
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

    if saved:
        resource = current["LogicalPartitionProfile"][0]["Resource"]
        adapters = resource["IOConfigurationInstance"]["ProfileVirtualIOAdapters"]
        adapter = adapters["ProfileVirtualIOAdapterSubclass"][0][
            "ProfileClientNetworkAdapter"
        ]
        adapter["MaCAddressValue"] = saved

    async def read(kind, resource_id, child):
        return current.get(child, [])

    hmc.list_child.side_effect = read
    for method, value in (
        ("resolve_system_uuid", found["system"]),
        ("resolve_lpar_uuid", found["partition"]),
        ("resolve_vios_uuid", found["vios"]),
        ("_inventory", {"state": "not activated", "remote_slot": 4, "remote_id": 5}),
    ):
        monkeypatch.setattr(arm, method, AsyncMock(return_value=value))
    config = SimpleNamespace(system_name="system", lp3_name="partition")
    expected = "omit a current adapter" if saved == "020000000001" else "saved MAC"
    if named == "duplicate":
        profiles = current["LogicalPartitionProfile"]
        profiles.append({**profiles[0], "UUID": fixture.profile_uuid})
    if named:
        expected = "exactly one contained profile|serving VIOS differs"
    with pytest.raises(ValueError, match=expected):
        await arm._baseline(hmc, SimpleNamespace(config=config), AsyncMock(), fixture)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_console_capture_holds_new_attempt(
    fixture, tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    path = str(tmp_path / "fixture")
    arm.private_files.write(
        str(tmp_path / "passive-console.json"), {"first": True}, fresh=True
    )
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
    assert arm.private_files.read(str(tmp_path / "passive-console.json")) == {
        "first": True
    }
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
        arm.recovery_input(doc, Path("/unused"))
    assert "private-network-value" not in str(error.value)


@pytest.mark.parametrize("field", ["system", "partition", "vios", "profile_uuid"])
def test_recovery_refuses_a_saved_fixture_with_a_damaged_uuid(fixture, field):
    for value in (*INVALID_UUIDS, *NON_STRING_UUIDS):
        baseline = {"fixture": {**fixture.model_dump(), field: value}}
        row = {
            "subtask": 77,
            "tool": arm.BASELINE,
            "status": "PASS",
            "data": baseline,
        }
        with pytest.raises(ValueError, match="Invalid private ST77 fixture"):
            arm.recovery_input({"results": [row]}, Path("/unused"))


def _directed_echo(fixture, partition, profile, url_partition):
    parameters = {
        "OperationType": "netboot",
        "LogicalPartitionProfileUUID": profile,
        "SlotPhysicalLocationCode": "TEST-C4",
    }
    href = (
        f"https://example.test/rest/api/uom/LogicalPartition/{url_partition}/do/PowerOn"
    )
    return {
        "Resource": {
            "TargetUuid": partition,
            "RequestURL": {"href": href},
            "JobRequestInstance": {
                "JobParameters": {
                    "JobParameter": [
                        {"ParameterName": k, "ParameterValue": v}
                        for k, v in parameters.items()
                    ]
                }
            },
        }
    }


def test_job_echo_must_name_the_fixture_in_any_letter_case(fixture):
    names = (fixture.partition, fixture.profile_uuid, fixture.partition)

    def check(*values):
        echo = _directed_echo(fixture, *values)
        arm.netboot_jobs.check_directed_echo(echo, fixture, "TEST-C4", 443)

    check(*names)
    check(*(name.upper() for name in names))
    for i in range(3):
        for value in (FOREIGN, *INVALID_UUIDS[1:4]):
            with pytest.raises(ValueError, match="ST77 job"):
                check(*names[:i], value, *names[i + 1 :])


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["identity", "request", "both"])
async def test_discovery_for_another_profile_is_refused_before_any_write(fixture, sent):
    from hmcpctl.client.discovery import DiscoveryJobIdentity
    from hmcpctl.jobs import build_job_request

    phases = []
    hmc = arm.netboot_jobs.ObservedClient(
        make_config(host=fixture.host),
        fixture,
        lambda name, _values: phases.append(name),
    )
    identity = fixture.profile_uuid if sent == "request" else FOREIGN
    request = fixture.profile_uuid if sent == "identity" else FOREIGN
    with pytest.raises(ValueError, match="differs from the reserved fixture"):
        await hmc.submit_job(
            hmc.discovery.path,
            build_job_request(
                "GetNetworkBootDevices",
                "LogicalPartition",
                {"LogicalPartitionProfileUUID": request},
                root_version="V1_1_0",
            ),
            accept="*/*",
            discovery=DiscoveryJobIdentity(fixture.partition, identity),
        )
    assert phases == []


def test_only_guest_bytes_after_complete_console_acknowledgement():
    import asyncio

    async def collect():
        observer = arm._BootObserver()
        observer.accept_until = asyncio.get_running_loop().time() + 45
        observer.collect(b"old guest line containing Open Completed.\r\n")
        observer.collect(b" Open Com")
        assert observer.offset is None
        observer.collect(b"pleted. \r\ncurrent guest data")
        assert observer.stream[observer.offset :] == b"current guest data"

    asyncio.run(collect())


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

    args = arm.RecoveryFacts(
        fixture,
        {"state": "not activated"},
        arm.hmc_identity(connection),
        {
            "discovery": ("discovery-private", "COMPLETED_OK"),
            "directed": ("directed-private", "COMPLETED_OK"),
        },
        witnessed=True,
        directed_intent=True,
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
            arm.RecoveryFacts(
                fixture,
                {"state": "not activated"},
                None,
                {"discovery": ("d", "COMPLETED_OK"), "directed": ("p", None)},
                witnessed=True,
                directed_intent=True,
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


@pytest.mark.parametrize(
    "field", ["first_use_attested", "exclusive_custody_attested", "interactive_install"]
)
def test_fixture_requires_explicit_operator_attestations(fixture, field):
    raw = fixture.model_dump(mode="json")
    raw[field] = 1
    with pytest.raises(ValueError, match="Invalid private"):
        arm._validated_fixture(raw)


@pytest.mark.asyncio
async def test_repeated_cancellation_waits_for_capture_release(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    started = asyncio.Event()
    releasing = asyncio.Event()
    allow_release = asyncio.Event()

    async def capture(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            releasing.set()
            await allow_release.wait()
            return SimpleNamespace(released=True)

    observer = arm._BootObserver()
    monkeypatch.setattr(arm, "_capture_with_observer", capture)
    open_task = asyncio.create_task(observer.open(None, ("sys", "partition")))
    await started.wait()
    open_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await open_task
    cleanup = asyncio.create_task(observer.finish())
    await releasing.wait()
    for _ in range(2):
        cleanup.cancel()
        await asyncio.sleep(0)
        assert not cleanup.done()
    allow_release.set()
    report, interrupted = await cleanup
    assert report.released and interrupted


@pytest.mark.asyncio
async def test_late_acknowledgement_is_preserved_as_raw_bytes_only():
    import asyncio

    observer = arm._BootObserver()
    observer.accept_until = asyncio.get_running_loop().time()
    observer.collect(b" Open Completed. \r\nboot output\r\n")
    assert observer.offset is None and not observer.opened.is_set()
    assert observer.stream.endswith(b"boot output\r\n")


@pytest.mark.parametrize(
    ("entry", "held"),
    [
        (
            {"Resource": {"Results": {"ErrorData": "REST0293: cannot connect to x"}}},
            True,
        ),
        (
            {
                "Resource": {
                    "Results": {
                        "JobParameter": [
                            {"ParameterValue": "REST0293 adapter retrieval failed"},
                            {"ParameterValue": "lpar_netboot: cannot connect to x"},
                        ]
                    }
                }
            },
            True,
        ),
        ({"Resource": {"Results": {"ErrorData": "REST0293 other failure"}}}, False),
        ({"Resource": {"Results": {"ErrorData": "cannot connect to x"}}}, False),
        ({}, False),
    ],
)
def test_console_conflict_needs_both_markers(entry, held):
    assert arm.netboot_jobs.console_conflict(entry) is held


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "value"), [("PASS", "Open Firmware"), ("FAIL", None)]
)
async def test_power_state_reads_one_target(fixture, status, value):
    from unittest.mock import AsyncMock

    call = AsyncMock(return_value=(status, value))
    if status == "FAIL":
        with pytest.raises(ValueError, match="hmc_get_lpar_state"):
            await arm._power_state(call, fixture)
    else:
        assert await arm._power_state(call, fixture) == "open firmware"
    call.assert_awaited_once_with(
        "hmc_get_lpar_state",
        lpar_name_or_uuid=str(fixture.partition),
        system_name_or_uuid=str(fixture.system),
    )
