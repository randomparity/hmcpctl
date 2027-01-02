"""Fresh-name SaveCurrentConfig admission, job correlation and independent comparison."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import assert_no_mutating_requests
from lifecycle_fixtures import (
    FRAME,
    GROUP,
    JOB,
    JOB_URL,
    LINK_ONLY_JOB,
    LPAR,
    MAPPING,
    MAPS,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    PROFILE,
    PROFILES,
    SAVED,
    STAMP,
    SYSTEM,
    UOM,
    VIOS,
    client,
    entry,
    feed,
    fleet,
    vios,
)
from resource_uuid_cases import MIXED

from hmcpctl import _api_profile_evidence as evidence
from hmcpctl import _api_profiles as profiles
from hmcpctl import api
from hmcpctl.errors import TLS_IDENTITY_FAILURE, HMCTLSFingerprintError

pytestmark = pytest.mark.asyncio
CONSOLE = "/rest/api/uom/ManagementConsole"
SAVE = PART + "/do/SaveCurrentConfig"
VERSION = entry(
    "ManagementConsole",
    OTHER,
    """<VersionInfo><Version>10</Version><Release>3</Release>
<ServicePackName>1060</ServicePackName></VersionInfo>""",
)
ETH = PART + "/ClientNetworkAdapter"
SCSI = PART + "/VirtualSCSIClientAdapter"
NIC = "<VirtualSlotNumber>4</VirtualSlotNumber><MACAddress>001122334455</MACAddress><PortVLANID>42</PortVLANID><VirtualSwitchID>0</VirtualSwitchID>"
ADAPTER = entry("ClientNetworkAdapter", OTHER, NIC)
SLOTS = """<LocalPartitionID>2</LocalPartitionID><VirtualSlotNumber>7</VirtualSlotNumber>
<RemoteSlotNumber>11</RemoteSlotNumber>"""
SCSI_CLIENT = entry(
    "VirtualSCSIClientAdapter",
    PROFILE,
    SLOTS + "<RemoteLogicalPartitionID>1</RemoteLogicalPartitionID>",
)
IO = f"""<IOConfigurationInstance><ProfileVirtualIOAdapters>
<ProfileVirtualIOAdapterSubclass><ProfileClientNetworkAdapter>
{NIC.replace("MACAddress", "MaCAddressValue")}</ProfileClientNetworkAdapter></ProfileVirtualIOAdapterSubclass>
<ProfileVirtualIOAdapterSubclass><ProfileVirtualSCSIClientAdapter>{SLOTS}
<RemotePartitionID>1</RemotePartitionID></ProfileVirtualSCSIClientAdapter>
</ProfileVirtualIOAdapterSubclass></ProfileVirtualIOAdapters></IOConfigurationInstance>"""
PROCESSORS = """<ProcessorAttributes><HasDedicatedProcessors>false</HasDedicatedProcessors>
<SharingMode>uncapped</SharingMode><SharedProcessorConfiguration>
<MinimumProcessingUnits>0.25</MinimumProcessingUnits><DesiredProcessingUnits>0.5</DesiredProcessingUnits>
<MaximumProcessingUnits>2.0</MaximumProcessingUnits><MinimumVirtualProcessors>1</MinimumVirtualProcessors>
<DesiredVirtualProcessors>1</DesiredVirtualProcessors><MaximumVirtualProcessors>3</MaximumVirtualProcessors>
<UncappedWeight>64</UncappedWeight><SharedProcessorPoolID>0</SharedProcessorPoolID>
</SharedProcessorConfiguration></ProcessorAttributes>"""
DEDICATED = """<ProcessorAttributes><HasDedicatedProcessors>true</HasDedicatedProcessors>
<SharingMode>keep idle procs</SharingMode><DedicatedProcessorConfiguration>
<MinimumProcessors>1</MinimumProcessors><DesiredProcessors>2</DesiredProcessors>
<MaximumProcessors>4</MaximumProcessors></DedicatedProcessorConfiguration></ProcessorAttributes>"""
MEMORY = """<ProfileMemory><MinimumMemory>1024</MinimumMemory><DesiredMemory>4096</DesiredMemory>
<MaximumMemory>16384</MaximumMemory></ProfileMemory>"""
BIND = f"""<RequestURL href="LogicalPartition/{LPAR}/do/SaveCurrentConfig"/>
<TargetUuid>{LPAR}</TargetUuid>
<JobRequestInstance><RequestedOperation><OperationName>SaveCurrentConfig</OperationName>
<GroupName>LogicalPartition</GroupName></RequestedOperation><JobParameters><JobParameter>
<ParameterName>PartitionProfileName</ParameterName><ParameterValue>saved</ParameterValue>
</JobParameter></JobParameters></JobRequestInstance>"""
RESULTS = (
    "<Results>"
    + "".join(
        f"<JobParameter><ParameterName>{k}</ParameterName><ParameterValue>{v}</ParameterValue></JobParameter>"
        for k, v in (("returnCode", "0"), ("result", ""), ("detailedStatus", ""))
    )
    + "</Results>"
)
DONE = JOB.replace("RUNNING", "COMPLETED_OK").replace(
    "</JobResponse>", BIND + RESULTS + "</JobResponse>"
)
HANDLE = profiles.JobHandle("J1", JOB_URL)


def prepare(router, monkeypatch, description=STAMP):
    reader = fleet(router, monkeypatch, description)
    router.get(CONSOLE).respond(200, text=feed(VERSION))
    router.get(PROFILES).respond(200, text=feed())
    return reader


def inactive(processor):
    return (
        PARTITION.partition("<PartitionProcessorConfiguration>")[0]
        + processor.replace("ProcessorAttributes", "PartitionProcessorConfiguration")
        + "</LogicalPartition></content></entry>"
    )


def saved(router, processor=PROCESSORS, io=IO):
    router.get(PART).respond(200, text=inactive(processor))
    profile = SAVED.replace(
        "</LogicalPartitionProfile>",
        processor + MEMORY + io + "</LogicalPartitionProfile>",
    )
    router.get(PROFILES).respond(200, text=feed(profile))
    router.get(PROFILES + "/" + PROFILE).respond(200, text=profile)
    router.get(ETH).respond(200, text=feed(ADAPTER))
    router.get(SCSI).respond(200, text=feed(SCSI_CLIENT))
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    router.get(MAPS).respond(200, text=vios(MAPPING))
    router.get(JOB_URL).respond(200, text=DONE)
    return profile


async def save(hmc, phase="submit", job=None, window=True):
    return await api.save_current_partition_profile(
        hmc,
        LPAR,
        "saved",
        system_name_or_uuid=SYSTEM,
        exclusive_writer_window=window,
        phase=phase,
        job=job,
    )


@pytest.mark.parametrize(
    "row",
    [
        PARTITION.replace(
            "</LogicalPartition>",
            f"<PartitionUUID> {LPAR} </PartitionUUID></LogicalPartition>",
        ),
        PARTITION.replace("</AtomID>", " </AtomID>"),
        PARTITION.replace("</id>", " </id>"),
    ],
)
async def test_padded_identity_prevents_profile_save(mock_hmc, monkeypatch, row):
    prepare(mock_hmc, monkeypatch)
    mock_hmc.get(PARTITIONS).respond(200, text=feed(row))
    mock_hmc.put(SAVE).respond(202, text=JOB)
    async with client() as hmc:
        with pytest.raises(profiles.HMCError):
            await save(hmc)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("change", ["case", "number", "identity"])
async def test_profile_refresh_requires_same_target(mock_hmc, monkeypatch, change):
    prepare(mock_hmc, monkeypatch)
    fresh = MIXED.upper() if change != "identity" else OTHER
    first = PARTITION.replace(LPAR, MIXED)
    second = PARTITION.replace(LPAR, fresh)
    if change == "number":
        second = second.replace(">2</PartitionID>", ">3</PartitionID>")
    mock_hmc.get(PARTITIONS).mock(
        side_effect=[httpx.Response(200, text=feed(row)) for row in (first, second)]
    )
    mock_hmc.get(PART.replace(LPAR, MIXED)).respond(200, text=first)
    mock_hmc.get(PART.replace(LPAR, fresh)).respond(200, text=second)
    mock_hmc.get(PROFILES.replace(LPAR, MIXED)).respond(200, text=feed())
    put = mock_hmc.put(SAVE.replace(LPAR, MIXED)).respond(202, text=JOB)
    async with client() as hmc:
        call = profiles.save_current_partition_profile(
            hmc,
            MIXED,
            "saved",
            system_name_or_uuid=SYSTEM,
            exclusive_writer_window=True,
        )
        if change == "case":
            result = await call
            assert result.job == HANDLE and result.lpar_uuid == MIXED
            assert put.call_count == 1
        else:
            with pytest.raises(ValueError, match="identity changed|does not belong"):
                await call
            assert_no_mutating_requests(mock_hmc)


async def test_no_overwrite_or_wait(mock_hmc, monkeypatch):
    read = prepare(mock_hmc, monkeypatch)
    put = mock_hmc.put(SAVE).respond(202, text=JOB)
    async with client() as hmc:
        result = await save(hmc)
    assert (
        result.execution == "submitted"
        and result.verification == "not_checked"
        and result.job == HANDLE
    )
    assert read.await_count == 2 and put.call_count == 1
    assert mock_hmc.get(PROFILES).call_count == 2
    body = put.calls.last.request.content
    assert (
        b"PartitionProfileName" in body and b">saved<" in body and b"force" not in body
    )


@pytest.mark.parametrize(
    "case", ["window", "job", "phase", "version", "collision", "race", "owner"]
)
async def test_submit_revalidates_no_write(mock_hmc, monkeypatch, case):
    read = prepare(mock_hmc, monkeypatch)
    if case == "version":
        mock_hmc.get(CONSOLE).respond(200, text=feed(VERSION.replace("1060", "1050")))
    if case == "collision":
        saved(mock_hmc)
    if case == "race":
        mock_hmc.get(PROFILES).mock(
            side_effect=[
                httpx.Response(200, text=feed()),
                httpx.Response(200, text=feed(SAVED)),
            ]
        )
    if case == "owner":
        read.side_effect = [STAMP, STAMP.replace("agent", "tenant")]
    async with client() as hmc:
        with pytest.raises((ValueError, TypeError, PermissionError)):
            await save(
                hmc,
                "other" if case == "phase" else "submit",
                HANDLE if case == "job" else None,
                case != "window",
            )
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "<bad>",
        feed(JOB, JOB),
        JOB.replace(
            "<content>", '<link rel="SELF" href="/rest/api/uom/jobs/J2"/><content>'
        ),
        JOB.replace("JobID", "Missing").replace(JOB_URL, "nulljobs/J1"),
        DONE.replace("SaveCurrentConfig", "PowerOn"),
        DONE.replace(
            'href="LogicalPartition/', 'href="/REST/api/uom/LogicalPartition/'
        ),
    ],
)
async def test_unknown_submit_never_waits_or_retries(mock_hmc, monkeypatch, body):
    prepare(mock_hmc, monkeypatch)
    put = mock_hmc.put(SAVE).respond(202, text=body)
    async with client() as hmc:
        result = await save(hmc)
    assert result.execution == "unknown" and result.job is None and result.diagnostics
    assert put.call_count == 1


@pytest.mark.parametrize(
    "error",
    [
        asyncio.CancelledError(),
        RuntimeError("defect"),
        HMCTLSFingerprintError("secret detail"),
    ],
)
async def test_submit_defects_and_identity_cutoff(mock_hmc, monkeypatch, error):
    prepare(mock_hmc, monkeypatch)
    put = AsyncMock(side_effect=error)
    async with client() as hmc:
        monkeypatch.setattr(hmc, "_submit_job_response", put)
        if isinstance(error, HMCTLSFingerprintError):
            result = await save(hmc)
            assert result.execution == "unknown" and result.diagnostics == (
                TLS_IDENTITY_FAILURE,
            )
            assert "secret detail" not in repr(result)
        else:
            with pytest.raises(type(error)):
                await save(hmc)
    assert put.call_count == 1


@pytest.mark.parametrize("processor", [PROCESSORS, DEDICATED])
@pytest.mark.parametrize("optical", [True, False])
async def test_independent_matching_profile(mock_hmc, monkeypatch, processor, optical):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc, processor)
    if optical:
        media = (
            MAPPING.replace("VirtualDisk", "VirtualOpticalMedia")
            .replace("DiskName", "MediaName")
            .replace("LogicalVolumeVirtualTargetDevice", "VirtualOpticalTargetDevice")
        )
        mock_hmc.get(MAPS).respond(200, text=vios(media))
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert (
        result.job == HANDLE
        and result.profile.uuid == PROFILE
        and result.return_code == "0"
    )
    assert result.execution == "completed" and result.verification == "verified"
    assert (
        result.checked_fields
        and not result.unavailable_fields
        and not result.mismatched_fields
    )
    assert mock_hmc.get(JOB_URL).call_count == 1 and mock_hmc.get(ETH).call_count == 2
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "host,origin",
    [
        ("Hmc.TEST", "https://hMC.test:443"),
        ("HMC.TEST", "https://hmc.test"),
        ("hmc.test", "https://hmc.test:443"),
        ("Hmc.TEST", ""),
    ],
)
async def test_profile_job_host_preserves_handle(mock_hmc, monkeypatch, host, origin):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    href = origin + JOB_URL + "/" + OTHER
    mock_hmc.get(JOB_URL).respond(200, text=DONE.replace(JOB_URL, href))
    config = api.HMCConfig.from_mapping(
        {
            "host": host,
            "agent_id": "agent",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- mocked HMC
            "verify_ssl": True,
        }
    )
    async with api.HMCClient(config) as hmc:
        result = await save(hmc, "verify", api.JobHandle("J1", href))
    assert result.execution == "completed" and result.verification == "verified"
    assert result.job == api.JobHandle("J1", href)
    assert config.host == host
    assert mock_hmc.get(JOB_URL).call_count == 1
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body,execution",
    [
        (JOB, "submitted"),
        ("", "unknown"),
        (DONE.replace("J1", "J2"), "unknown"),
        (DONE.replace(JOB_URL, "https://foreign.test" + JOB_URL), "unknown"),
        (DONE.replace(LPAR, OTHER), "unknown"),
        (DONE.replace("saved", "wrong"), "unknown"),
        (DONE.replace("SaveCurrentConfig", "PowerOn"), "unknown"),
        (DONE.replace("PartitionProfileName", "force"), "unknown"),
        (DONE.replace("returnCode", "other"), "unknown"),
        (DONE.replace(">0<", ">1<"), "unknown"),
        (
            DONE.replace("</Results>", "</Results><ErrorData>failure</ErrorData>"),
            "unknown",
        ),
        (
            DONE.replace("COMPLETED_OK", "COMPLETED_WITH_ERROR").replace(">0<", ">1<"),
            "rejected",
        ),
    ],
)
async def test_verify_requires_strict_bound_job(mock_hmc, monkeypatch, body, execution):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    mock_hmc.get(JOB_URL).respond(200, text=body)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == execution and result.verification != "verified"
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "body",
    [
        feed("<ErrorData>failed</ErrorData>", DONE),
        feed(f'<HttpErrorResponse xmlns="{UOM}"/>', DONE),
        feed(DONE.replace("</content>", "</content><ErrorData>failed</ErrorData>")),
        DONE.replace("</content>", "</content><ErrorData>failed</ErrorData>"),
        DONE.replace("<content>", '<content ErrorData="failed">'),
        feed("<Status>COMPLETED_WITH_ERROR</Status>", DONE),
        DONE.replace(
            "result</ParameterName><ParameterValue>",
            "result</ParameterName><ParameterValue>HSCL0000 failed",
        ),
        DONE.replace("<Results>", "<Results><ErrorData>failed</ErrorData>"),
        DONE.replace("<Results>", '<Results errorData="failed">'),
        DONE.replace(
            "<Results>",
            "<Results><JobParameter><ParameterName>ErrorData</ParameterName>"
            "<ParameterValue>failed</ParameterValue></JobParameter>",
        ),
    ],
    ids=[
        "feed-error",
        "feed-http-error",
        "feed-entry-error",
        "entry-error",
        "envelope-attribute",
        "feed-status",
        "result-text",
        "nested-error",
        "nested-attribute",
        "error-parameter",
    ],
)
async def test_contradicted_job_reply_never_verifies(mock_hmc, monkeypatch, body):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    mock_hmc.get(JOB_URL).respond(200, text=body)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == "unknown" and result.verification == "unavailable"
    assert result.unavailable_fields == ("job",) and result.profile.uuid == PROFILE
    assert_no_mutating_requests(mock_hmc)


async def test_clean_job_feed_verifies(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    metadata = f"""<id>jobs</id><title>JobResponse</title><published>now</published>
    <updated>now</updated><author><name>HMC</name></author><generator>HMC</generator>
    <link rel="SELF" href="https://hmc.test:443{JOB_URL}"/>"""
    job = DONE.replace(
        "<content>",
        f'<etag xmlns="{UOM}">1</etag>'
        '<content type="application/vnd.ibm.powervm.uom+xml; type=JobResponse">',
    )
    mock_hmc.get(JOB_URL).respond(200, text=feed(metadata, job))
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == "completed" and result.verification == "verified"
    assert_no_mutating_requests(mock_hmc)


async def test_no_job_candidate_is_not_completion(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    async with client() as hmc:
        result = await save(hmc, "verify")
        assert result.profile.uuid == PROFILE and result.execution == "unknown"
        for link in ("https://foreign.test" + JOB_URL, JOB_URL + "-different"):
            with pytest.raises(ValueError):
                await save(hmc, "verify", profiles.JobHandle("J1", link))
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "old,new",
    [
        ("4096", "2048"),
        ("0.25", "0.125"),
        ("64", "32"),
        ("001122334455", "991122334455"),
        (">42<", ">41<"),
        ("SwitchID>0", "SwitchID>1"),
        ("SlotNumber>11", "SlotNumber>12"),
        ("RemotePartitionID>1", "RemotePartitionID>2"),
    ],
)
async def test_profile_mismatch(mock_hmc, monkeypatch, old, new):
    prepare(mock_hmc, monkeypatch)
    profile = saved(mock_hmc)
    mock_hmc.get(PROFILES + "/" + PROFILE).respond(200, text=profile.replace(old, new))
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == "mismatched" and result.mismatched_fields
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "case", ["foreign", "memory", "adapter", "backing", "drift", "missing", "partial"]
)
async def test_verify_incomplete_or_drifting_proof(mock_hmc, monkeypatch, case):
    prepare(mock_hmc, monkeypatch)
    profile = saved(mock_hmc)
    if case == "foreign":
        mock_hmc.get(PROFILES + "/" + PROFILE).respond(
            200, text=profile.replace(LPAR, OTHER)
        )
    if case == "memory":
        mock_hmc.get(PROFILES + "/" + PROFILE).respond(
            200, text=profile.replace("MinimumMemory", "MissingMemory")
        )
    if case == "adapter":
        mock_hmc.get(ETH).respond(
            200, text=feed(ADAPTER.replace("MACAddress", "Missing"))
        )
    if case == "backing":
        mock_hmc.get(MAPS).respond(200, text=vios())
    if case == "drift":
        mock_hmc.get(MAPS).mock(
            side_effect=[
                httpx.Response(200, text=vios(row))
                for row in (MAPPING, MAPPING.replace("disk-one", "disk-new"))
            ]
        )
    if case == "missing":
        mock_hmc.get(PROFILES).respond(200, text=feed())
    if case == "partial":
        mock_hmc.get(SCSI).respond(
            200, text=feed(SCSI_CLIENT), headers={"Content-Range": "1/2"}
        )
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification in ("unavailable", "mismatched")
    assert result.unavailable_fields or result.mismatched_fields
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "xml",
    [
        DONE.replace(
            "<ParameterName>detailedStatus</ParameterName><ParameterValue></ParameterValue>",
            "<ParameterName>detailedStatus</ParameterName>",
        ),
        DONE.replace(
            "<ParameterValue></ParameterValue>",
            '<ParameterValue ksv="V1_0" nil="true"/>',
        ),
        DONE.replace("<JobID>", "<OperationName>PowerOn</OperationName><JobID>"),
        DONE.replace(
            "<JobID>", "<ManagedSystemUUID>" + OTHER + "</ManagedSystemUUID><JobID>"
        ),
        DONE.replace("<JobID>", "<TargetUuid/><JobID>").replace(
            f"<TargetUuid>{LPAR}</TargetUuid>", ""
        ),
    ],
)
async def test_incomplete_or_conflicting_echo_never_verifies(
    mock_hmc, monkeypatch, xml
):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    mock_hmc.get(JOB_URL).respond(200, text=xml)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == "unknown" and result.verification == "unavailable"
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "path,xml,identifier,read,error",
    [
        (ETH, ADAPTER, OTHER, evidence.network_identities, profiles.HMCError),
        (SCSI, SCSI_CLIENT, PROFILE, evidence._scsi, ValueError),
    ],
    ids=["ethernet", "vscsi"],
)
@pytest.mark.parametrize(
    "variant", ["upper", "mixed", "parent", "adapter", "origin", "kind", "query"]
)
async def test_scoped_adapter_self_links(
    mock_hmc, monkeypatch, *, path, xml, identifier, read, error, variant
):
    prepare(mock_hmc, monkeypatch)
    parent = "ABCDEF12-2222-4222-8222-222222222222"
    adapter = "ABCDEF34-3333-4333-8333-333333333333"
    request = path.replace(LPAR, parent)
    scoped = request.replace(parent, parent.lower()) + "/" + adapter.lower()
    href = {
        "upper": request + "/" + adapter,
        "mixed": scoped,
        "parent": scoped.replace(parent.lower(), OTHER),
        "adapter": scoped.replace(adapter.lower(), OTHER),
        "origin": "https://other.test" + scoped,
        "kind": scoped.replace("Adapter", "adapter"),
        "query": scoped + "?group=Other",
    }[variant]
    row = xml.replace(identifier, adapter).replace(
        "<content>", f'<link rel="SELF" href="{href}"/><content>'
    )
    mock_hmc.get(request).respond(200, text=feed(row))
    async with client() as hmc:
        target = replace(await profiles._authorize(hmc, LPAR, SYSTEM), uuid=parent)
        if variant in {"upper", "mixed"}:
            result = await read(hmc, target)
            if path == ETH:
                assert result[0].uuid == adapter.lower()
            else:
                assert result == {7: (adapter.lower(), 1, 11)}
        else:
            with pytest.raises(error, match="inventory|storage .*link"):
                await read(hmc, target)
    assert_no_mutating_requests(mock_hmc)


async def test_stable_backing_ignores_only_uuid_case(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    observations = []
    metadata = "<Metadata>" + "<Vendor>" * 510 + "</Vendor>" * 510 + "</Metadata>"
    mapping = MAPPING.replace("<ServerAdapter>", metadata + "<ServerAdapter>")
    for spelling in (MIXED, MIXED.upper()):
        observations.append(
            httpx.Response(200, text=feed(vios().replace(VIOS, spelling)))
        )
        body = vios(mapping).replace(VIOS, spelling).replace(GROUP, spelling)
        mock_hmc.get(MAPS.replace(VIOS, spelling)).respond(200, text=body)
    mock_hmc.get(FRAME + "/VirtualIOServer").mock(side_effect=observations)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == "verified"
    assert_no_mutating_requests(mock_hmc)


async def test_replaced_scsi_identity_stops_verification(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    mock_hmc.get(SCSI).mock(
        side_effect=[
            httpx.Response(200, text=feed(row))
            for row in (SCSI_CLIENT, SCSI_CLIENT.replace(PROFILE, OTHER))
        ]
    )
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == "mismatched"
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("empty", [ETH, SCSI, None])
async def test_missing_feed_and_blank_cli_cannot_prove_empty_inventory(
    mock_hmc, monkeypatch, empty
):
    monkeypatch.setattr(
        "hmcpctl.ssh.transport.run_hmc_command", AsyncMock(return_value="")
    )
    prepare(mock_hmc, monkeypatch)
    saved(
        mock_hmc,
        io="<IOConfigurationInstance><ProfileVirtualIOAdapters/></IOConfigurationInstance>",
    )
    for path in (ETH, SCSI):
        if path == empty:
            mock_hmc.get(path).respond(204)
        else:
            mock_hmc.get(path).respond(200, text=feed())
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == ("unavailable" if empty else "verified")


async def test_fresh_name_needs_complete_inventory(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    mock_hmc.get(PROFILES).respond(204)
    mock_hmc.put(SAVE).respond(202, text=JOB)
    async with client() as hmc:
        with pytest.raises(profiles.HMCError):
            await save(hmc)
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize(
    "xml",
    [
        DONE.replace("<JobParameters>", "")
        .replace("</JobParameters>", "")
        .replace("saved", "other"),
        DONE.replace(
            "</JobRequestInstance>",
            "<ParameterName>force</ParameterName></JobRequestInstance>",
        ),
        DONE.replace(
            "</JobRequestInstance>",
            "<ParameterValue>other</ParameterValue></JobRequestInstance>",
        ),
    ],
)
async def test_misplaced_profile_parameters_do_not_bind(mock_hmc, monkeypatch, xml):
    prepare(mock_hmc, monkeypatch)
    put = mock_hmc.put(SAVE).respond(202, text=xml)
    async with client() as hmc:
        submitted = await save(hmc)
        saved(mock_hmc)
        mock_hmc.get(JOB_URL).respond(200, text=xml)
        verified = await save(hmc, "verify", HANDLE)
    assert submitted.execution == verified.execution == "unknown"
    assert verified.verification == "unavailable" and put.call_count == 1


@pytest.mark.parametrize("owner", ["2", "3"])
async def test_live_ethernet_requires_same_owner(mock_hmc, monkeypatch, owner):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    nic = ADAPTER.replace(
        "<MACAddress>", f"<LocalPartitionID>{owner}</LocalPartitionID><MACAddress>"
    )
    mock_hmc.get(ETH).respond(200, text=feed(nic))
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == ("verified" if owner == "2" else "unavailable")


async def test_link_only_submit_retains_checked_handle(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    put = mock_hmc.put(SAVE).respond(202, text=LINK_ONLY_JOB)
    async with client() as hmc:
        result = await save(hmc)
    assert result.job == HANDLE and result.execution == "submitted"
    assert put.call_count == 1


@pytest.mark.parametrize("field", ["result", "detailedStatus"])
@pytest.mark.parametrize("value", ["", "   "])
async def test_empty_cli_value_with_metadata_is_present(
    mock_hmc, monkeypatch, field, value
):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    body = DONE.replace(
        f"{field}</ParameterName><ParameterValue></ParameterValue>",
        f'{field}</ParameterName><ParameterValue ksv="V1_0">{value}</ParameterValue>',
    )
    mock_hmc.get(JOB_URL).respond(200, text=body)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == "completed" and result.verification == "verified"
    assert_no_mutating_requests(mock_hmc)


ACTIVE_SHARED = """<CurrentHasDedicatedProcessors>false</CurrentHasDedicatedProcessors>
<CurrentSharingMode>uncapped</CurrentSharingMode><CurrentSharedProcessorConfiguration>
<CurrentMinimumProcessingUnits>0.25</CurrentMinimumProcessingUnits>
<CurrentProcessingUnits>0.5</CurrentProcessingUnits>
<CurrentMaximumProcessingUnits>2.0</CurrentMaximumProcessingUnits>
<CurrentMinimumVirtualProcessors>1</CurrentMinimumVirtualProcessors>
<AllocatedVirtualProcessors>1</AllocatedVirtualProcessors>
<CurrentMaximumVirtualProcessors>3</CurrentMaximumVirtualProcessors>
<CurrentUncappedWeight>64</CurrentUncappedWeight>
<CurrentSharedProcessorPoolID>0</CurrentSharedProcessorPoolID>
</CurrentSharedProcessorConfiguration>"""
ACTIVE_DEDICATED = """<CurrentHasDedicatedProcessors>true</CurrentHasDedicatedProcessors>
<CurrentSharingMode>keep idle procs</CurrentSharingMode><CurrentDedicatedProcessorConfiguration>
<CurrentMinimumProcessors>1</CurrentMinimumProcessors>
<CurrentProcessors>2</CurrentProcessors>
<CurrentMaximumProcessors>4</CurrentMaximumProcessors>
</CurrentDedicatedProcessorConfiguration>"""
ACTIVE_MEMORY = """<CurrentMinimumMemory>1024</CurrentMinimumMemory>
<CurrentMemory>4096</CurrentMemory><CurrentMaximumMemory>16384</CurrentMaximumMemory>"""


def running(processor):
    current = ACTIVE_SHARED if processor == PROCESSORS else ACTIVE_DEDICATED
    return (
        inactive(processor)
        .replace("not activated", "running")
        .replace(
            "</PartitionMemoryConfiguration>",
            ACTIVE_MEMORY + "</PartitionMemoryConfiguration>",
        )
        .replace(
            "</PartitionProcessorConfiguration>",
            current + "</PartitionProcessorConfiguration>",
        )
    )


async def verify_resources(
    router, monkeypatch, processor, first, second, *, authorization=None
):
    prepare(router, monkeypatch)
    saved(router, processor)
    router.get(PART).mock(
        side_effect=[
            httpx.Response(200, text=body)
            for body in (authorization or first, first, second)
        ]
    )
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == "completed"
    assert_no_mutating_requests(router)
    return result


@pytest.mark.parametrize("processor", [PROCESSORS, DEDICATED])
async def test_running_uses_active_resources_despite_pending_changes(
    mock_hmc, monkeypatch, processor
):
    body = (
        running(processor)
        .replace("<DesiredMemory>4096", "<DesiredMemory>8192")
        .replace("<HasDedicatedProcessors>", "<Pending>")
        .replace("</HasDedicatedProcessors>", "</Pending>")
    )
    result = await verify_resources(mock_hmc, monkeypatch, processor, body, body)
    assert result.verification == "verified"
    assert "stable.PartitionState" in result.checked_fields


@pytest.mark.parametrize(
    "processor,field,value,expected",
    [
        (PROCESSORS, "CurrentMemory", "8192", "DesiredMemory"),
        (PROCESSORS, "CurrentMinimumMemory", "2048", "MinimumMemory"),
        (PROCESSORS, "CurrentMaximumMemory", "32768", "MaximumMemory"),
        (PROCESSORS, "CurrentProcessingUnits", "0.75", "DesiredProcessingUnits"),
        (PROCESSORS, "CurrentMinimumProcessingUnits", "0.1", "MinimumProcessingUnits"),
        (PROCESSORS, "CurrentMaximumProcessingUnits", "3", "MaximumProcessingUnits"),
        (PROCESSORS, "AllocatedVirtualProcessors", "2", "DesiredVirtualProcessors"),
        (
            PROCESSORS,
            "CurrentMaximumVirtualProcessors",
            "4",
            "MaximumVirtualProcessors",
        ),
        (PROCESSORS, "CurrentSharedProcessorPoolID", "1", "SharedProcessorPoolID"),
        (PROCESSORS, "CurrentUncappedWeight", "32", "UncappedWeight"),
        (PROCESSORS, "CurrentSharingMode", "capped", "SharingMode"),
        (DEDICATED, "CurrentProcessors", "3", "DesiredProcessors"),
        (DEDICATED, "CurrentMinimumProcessors", "2", "MinimumProcessors"),
        (DEDICATED, "CurrentMaximumProcessors", "5", "MaximumProcessors"),
    ],
)
@pytest.mark.parametrize("drift", [True, False])
async def test_profile_detects_active_mismatch_or_drift(
    mock_hmc, monkeypatch, processor, field, value, expected, drift
):
    body = running(processor)
    prefix, rest = body.split(f"<{field}>")
    changed = prefix + f"<{field}>{value}</{field}>" + rest.split(f"</{field}>")[1]
    result = await verify_resources(
        mock_hmc, monkeypatch, processor, body if drift else changed, changed
    )
    assert result.verification == "mismatched"
    assert ("stable." if drift else "") + expected in result.mismatched_fields


@pytest.mark.parametrize(
    "field",
    [
        "CurrentMemory",
        "CurrentHasDedicatedProcessors",
        "CurrentSharedProcessorConfiguration",
        "AllocatedVirtualProcessors",
        "CurrentSharingMode",
        "PartitionState",
        "running",
    ],
)
@pytest.mark.parametrize("first_read", [True, False])
async def test_profile_requires_known_state_and_complete_active_values(
    mock_hmc, monkeypatch, field, first_read
):
    body = running(PROCESSORS)
    changed = body.replace(field, "Unknown")
    result = await verify_resources(
        mock_hmc,
        monkeypatch,
        PROCESSORS,
        changed if first_read else body,
        body if first_read else changed,
    )
    assert result.verification == "unavailable" and result.unavailable_fields


@pytest.mark.parametrize("first_active", [True, False])
async def test_profile_refuses_state_drift_even_with_equal_values(
    mock_hmc, monkeypatch, first_active
):
    first, second = running(PROCESSORS), inactive(PROCESSORS)
    if not first_active:
        first, second = second, first
    result = await verify_resources(mock_hmc, monkeypatch, PROCESSORS, first, second)
    assert result.verification == "mismatched"
    assert "stable.PartitionState" in result.mismatched_fields


@pytest.mark.parametrize(
    "initial,comparison",
    [
        (
            running(PROCESSORS).replace("<CurrentMemory>4096", "<CurrentMemory>8192"),
            inactive(PROCESSORS),
        ),
        (inactive(PROCESSORS), running(PROCESSORS)),
        (
            inactive(PROCESSORS).replace("PartitionState", "MissingState"),
            inactive(PROCESSORS),
        ),
    ],
)
async def test_profile_authorization_state_must_match_the_comparison(
    mock_hmc, monkeypatch, initial, comparison
):
    result = await verify_resources(
        mock_hmc, monkeypatch, PROCESSORS, comparison, comparison, authorization=initial
    )
    assert result.verification in {"mismatched", "unavailable"}
    assert (
        "authorization.PartitionState"
        in result.mismatched_fields + result.unavailable_fields
    )
    assert mock_hmc.get(PART).call_count == 3


@pytest.mark.parametrize(
    "status",
    [
        "<Status>COMPLETED_OK</Status><Status>RUNNING</Status>",
        "<Status><Nested/></Status>",
        "<Status/>",
        "<Status> RUNNING </Status>",
        "<Unexpected><Status>RUNNING</Status></Unexpected>",
        "<Status>NOT_A_JOB_STATUS</Status>",  # live-vocabulary: allow invalid status test
    ],
)
@pytest.mark.parametrize("link_only", [True, False])
async def test_submit_preserves_bound_handle_despite_bad_status(
    mock_hmc, monkeypatch, status, link_only
):
    prepare(mock_hmc, monkeypatch)
    body = DONE.replace("<Status>COMPLETED_OK</Status>", status)
    if link_only:
        body = body.replace("<JobID>J1</JobID>", "")
    put = mock_hmc.put(SAVE).respond(202, text=body)
    async with client() as hmc:
        result = await save(hmc)
    assert result.execution == "unknown" and result.diagnostics
    assert result.job == HANDLE and put.call_count == 1
    assert not mock_hmc.get(JOB_URL).called


@pytest.mark.parametrize(
    "body",
    [
        DONE.replace(JOB_URL, JOB_URL + "2"),
        DONE.replace("SaveCurrentConfig", "PowerOn"),
        DONE.replace(
            'href="LogicalPartition/', 'href="/REST/api/uom/LogicalPartition/'
        ),
        DONE.replace("<JobID>", "<JobID>J2</JobID><JobID>"),
        DONE.replace(">saved<", ">other<"),
    ],
)
async def test_malformed_status_does_not_override_conflicting_binding(
    mock_hmc, monkeypatch, body
):
    prepare(mock_hmc, monkeypatch)
    put = mock_hmc.put(SAVE).respond(
        202, text=body.replace("<Status>", "<Status>RUNNING</Status><Status>")
    )
    async with client() as hmc:
        result = await save(hmc)
    assert result.execution == "unknown" and result.job is None
    assert put.call_count == 1


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "missing",
        "error",
        "wrong",
        "configuration",
        "duplicate",
        "feed",
        "sibling",
    ],
)
async def test_captured_save_proof(mock_hmc, monkeypatch, fault):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    body = (
        Path(__file__).parents[1] / "fixtures/live/save-current-fresh.xml"
    ).read_text()
    if fault == "error":
        body = body.replace("</Results>", "<ErrorData/></Results>")
    elif fault == "wrong":
        body = body.replace("SaveCurrentConfig", "ChangeDefaultProfileName")
    elif fault == "missing":
        mock_hmc.get(PROFILES).respond(200, text=feed())
    elif fault == "configuration":
        mock_hmc.get(ETH).respond(200, text=feed())
    elif fault == "duplicate":
        body = feed(body, body)
    elif fault == "feed":
        body = feed(body)
    elif fault == "sibling":
        body = body.replace("</content>", "</content><ErrorData/>")
    mock_hmc.get(JOB_URL).respond(200, text=body)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.execution == (
        "completed" if fault in {"none", "configuration"} else "unknown"
    )
    assert (result.verification == "verified") == (fault == "none")
    assert result.job == HANDLE and mock_hmc.get(JOB_URL).call_count == 1
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("missing", [(ETH,), (SCSI,), (ETH, SCSI)])
@pytest.mark.parametrize("drift", [False, True])
async def test_current_inventory_repeats_empty_proof(
    mock_hmc, monkeypatch, missing, drift
):
    prepare(mock_hmc, monkeypatch)
    io = IO
    kinds = []
    for path, tag, kind in (
        (ETH, "ProfileClientNetworkAdapter", "eth"),
        (SCSI, "ProfileVirtualSCSIClientAdapter", "scsi"),
    ):
        if path in missing:
            kinds.append(kind)
            start = io.index(f"<ProfileVirtualIOAdapterSubclass><{tag}>")
            end = io.index("</ProfileVirtualIOAdapterSubclass>", start)
            io = io[:start] + io[end + len("</ProfileVirtualIOAdapterSubclass>") :]
    saved(mock_hmc, io=io)
    for path in missing:
        mock_hmc.get(path).respond(204)
    identity = f"lpar,2,{LPAR},Not Activated,1"
    answers = [identity, "No results were found.", identity] * (2 * len(kinds))
    if drift:
        answers[-1] = identity.replace("Not Activated", "Running")
    cli = AsyncMock(side_effect=answers)
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == ("unavailable" if drift else "verified")
    assert cli.await_count == len(answers)
    commands = [call.args[1] for call in cli.await_args_list[1::3]]
    expected = {
        "eth": "lshwres -r virtualio -m '8375-42A*SERIAL0' --rsubtype eth "
        "--level lpar --filter lpar_ids=2 -F lpar_id,slot_num",
        "scsi": "lshwres -r virtualio -m '8375-42A*SERIAL0' --rsubtype scsi "
        "--filter lpar_ids=2 -F lpar_id,slot_num,adapter_type",
    }
    assert commands == [expected[kind] for kind in kinds * 2]
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("path", [ETH, SCSI])
@pytest.mark.parametrize("conflict", ["active", "system"])
async def test_current_rejects_unbound_empty_inventory(
    mock_hmc, monkeypatch, path, conflict
):
    prepare(mock_hmc, monkeypatch)
    saved(mock_hmc)
    if conflict == "active":
        mock_hmc.get(PART).mock(
            side_effect=[
                httpx.Response(200, text=inactive(PROCESSORS)),
                httpx.Response(200, text=running(PROCESSORS)),
            ]
        )
    else:
        mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(
            200,
            json=[
                {
                    "UUID": SYSTEM,
                    "SystemName": "frame",
                    "State": "operating",
                    "MTMS": "8375-42A*SERIAL1",
                }
            ],
        )
    mock_hmc.get(path).respond(204)
    cli = AsyncMock(return_value="")
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == "unavailable"
    cli.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


async def test_disconnect_before_second_empty_proof(mock_hmc, monkeypatch):
    prepare(mock_hmc, monkeypatch)
    saved(
        mock_hmc,
        io="<IOConfigurationInstance><ProfileVirtualIOAdapters/></IOConfigurationInstance>",
    )
    mock_hmc.get(ETH).respond(200, text=feed())
    mock_hmc.get(SCSI).respond(204)
    mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").mock(
        side_effect=[
            httpx.Response(
                200, json=[{"UUID": SYSTEM, "SystemName": "frame", "State": state}]
            )
            for state in ("operating", "operating", "no connection")
        ]
    )
    identity = f"lpar,2,{LPAR},Not Activated,1"
    cli = AsyncMock(side_effect=[identity, "No results were found.", identity] * 2)
    monkeypatch.setattr("hmcpctl.ssh.transport.run_hmc_command", cli)
    async with client() as hmc:
        result = await save(hmc, "verify", HANDLE)
    assert result.verification == "unavailable"
    assert cli.await_count == 3
    assert_no_mutating_requests(mock_hmc)
