"""HTTP boundary for strict HMC identity reads. Discovery variants are synthetic."""

from copy import deepcopy
from unittest.mock import AsyncMock
from xml.etree.ElementTree import Element, SubElement, tostring  # nosec B405: fixture construction

import httpx
import pytest
from conftest import live_fixture, make_config
from defusedxml import ElementTree as DET

from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import DiscoveryJobIdentity
from hmcpctl.documents.common import UOM_NS
from hmcpctl.errors import HMCError
from hmcpctl.jobs import build_job_request
from hmcpctl.xmlutil import ATOM_NS, WEB_NS

LPAR = "0000000C-ABCD-4EF0-8ABC-00000000000C"
TARGET = "00000001-ABCD-4EF0-8ABC-000000000001"
PROFILE = "0000000a-abcd-4ef0-8abc-00000000000a"
JOB = "1787837921266"
OP = "GetNetworkBootDevices"
PARTITION_PATH = f"/rest/api/uom/LogicalPartition/{LPAR}"
DISCOVERY_PATH = f"/rest/api/uom/LogicalPartition/{TARGET}/do/{OP}"
JOB_PATH = f"/rest/api/uom/jobs/{JOB}"
ATOM = f"{{{ATOM_NS}}}"
WEB = f"{{{WEB_NS}}}"


def firmware(name):
    return DET.fromstring(live_fixture(name)["body"])


def response(node):
    return httpx.Response(200, content=tostring(node, encoding="utf-8"))


def synthetic_job(name):
    """Adapt captured PowerOn echoes; only the envelope is firmware evidence."""
    raw = (
        live_fixture(name)["body"].replace("PowerOn", OP).replace("1787837921267", JOB)
    )
    entry = DET.fromstring(raw)
    parameter = entry.find(f".//{WEB}JobParameter")
    parameter.find(WEB + "ParameterName").text = "LogicalPartitionProfileUUID"
    parameter.find(WEB + "ParameterValue").text = PROFILE
    return entry


IDENTITY = DiscoveryJobIdentity(TARGET, PROFILE)
REQUEST = build_job_request(
    OP, "LogicalPartition", {"LogicalPartitionProfileUUID": PROFILE}
)


@pytest.mark.asyncio
async def test_verified_partition_firmware(mock_hmc):
    mock_hmc.get(PARTITION_PATH.replace(LPAR, LPAR.lower())).mock(
        return_value=response(firmware("rest-lpar-entry"))
    )
    async with HMCClient(make_config()) as client:
        entry = await client.get_verified_logical_partition(LPAR.lower())
    assert entry["UUID"].casefold() == LPAR.casefold()


@pytest.mark.asyncio
async def test_discovery_job_bound_across_valid_polls(mock_hmc, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    submission = synthetic_job("rest-poweron-submit")
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=response(submission))
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[
            response(synthetic_job("rest-job-running")),
            response(synthetic_job("rest-job-completed-ok")),
        ]
    )
    async with HMCClient(make_config()) as client:
        job = await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)
        result = await client.wait_for_job_entry(
            job["Resource"]["JobID"], discovery=IDENTITY
        )
    assert result["Resource"]["Status"] == "COMPLETED_OK"
    assert polls.call_count == 2


def atom_entry(inner):
    return f'<entry xmlns="{ATOM_NS}">{inner}</entry>'


def envelope_cases(resource, other):
    content = f"<content>{resource}</content>"
    entry = atom_entry(content)
    return {
        "bare": resource,
        "empty": "",
        "foreign-envelope": entry.replace(ATOM_NS, "urn:other"),
        "extra-entry": f'<feed xmlns="{ATOM_NS}">{entry}{entry}</feed>',
        "nested-entry": f'<feed xmlns="{ATOM_NS}"><wrap>{entry}</wrap></feed>',
        "nested-content": atom_entry(f"<wrap>{content}</wrap>"),
        "foreign-content": atom_entry(
            f'<content xmlns="urn:other">{resource}</content>'
        ),
        "duplicate-content": atom_entry(content + content),
        "foreign-entry-alias": f'<feed xmlns="{ATOM_NS}">{entry}<entry xmlns="urn:foreign"/></feed>',
        "foreign-content-alias": atom_entry(content + '<content xmlns="urn:foreign"/>'),
        "non-xml-space": atom_entry(f"<content>&#160;{resource}</content>"),
        "content-text": atom_entry(f"<content>extra{resource}</content>"),
        "resource-tail": atom_entry(f"<content>{resource}extra</content>"),
        "entry-text": atom_entry(f"extra{content}"),
        "content-tail": atom_entry(f"{content}extra"),
        "feed-text": f'<feed xmlns="{ATOM_NS}">extra{entry}</feed>',
        "entry-tail": f'<feed xmlns="{ATOM_NS}">{entry}extra</feed>',
        "empty-content": atom_entry("<content/>"),
        "wrong-type": atom_entry(f"<content>{other}</content>"),
        "mixed-first": atom_entry(f"<content>{other}{resource}</content>"),
        "mixed-last": atom_entry(f"<content>{resource}{other}</content>"),
        "outside-content": atom_entry(content + resource),
        "duplicate-resource": atom_entry(f"<content>{resource}{resource}</content>"),
    }


def lpar_resource(inner, namespace=UOM_NS):
    return f'<LogicalPartition xmlns="{namespace}">{inner}</LogicalPartition>'


LPAR_RESOURCE = lpar_resource(f"<PartitionUUID>{LPAR}</PartitionUUID>")
JOB_RESOURCE = f'<JobResponse xmlns="{WEB_NS}"><JobID>{JOB}</JobID></JobResponse>'


@pytest.mark.asyncio
@pytest.mark.parametrize("case", envelope_cases(LPAR_RESOURCE, JOB_RESOURCE))
async def test_partition_rejects_synthetic_envelope(mock_hmc, case):
    body = envelope_cases(LPAR_RESOURCE, JOB_RESOURCE)[case]
    mock_hmc.get(PARTITION_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="Failed to parse"):
            await client.get_verified_logical_partition(LPAR)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", envelope_cases(JOB_RESOURCE, LPAR_RESOURCE))
async def test_discovery_submit_rejects_synthetic_envelope(mock_hmc, case):
    body = envelope_cases(JOB_RESOURCE, LPAR_RESOURCE)[case]
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="Failed to parse"):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,value",
    [
        ("{*}id", TARGET),
        (".//{*}PartitionUUID", TARGET),
        (".//{*}PartitionUUID", f" {LPAR}"),
        ("{*}id", f"urn:uuid:{LPAR} "),
        (".//{*}Metadata/{*}Atom/{*}AtomID", f"urn:uuid:{LPAR}"),
        (".//{*}Metadata/{*}Atom/{*}AtomID", TARGET),
        ("{*}link", PARTITION_PATH.replace(LPAR, TARGET)),
    ],
)
async def test_partition_requires_all_returned_identities_to_agree(
    mock_hmc, path, value
):
    entry = firmware("rest-lpar-entry")
    node = entry.find(path)
    if path == "{*}link":
        node.set("href", value)
    else:
        node.text = value
    mock_hmc.get(PARTITION_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.get_verified_logical_partition(LPAR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inner",
    [
        f'<LogicalPartition xmlns="{UOM_NS}"/>',
        lpar_resource(f"<PartitionUUID>{LPAR}</PartitionUUID>", "urn:other"),
        f'<LogicalPartition xmlns="{UOM_NS}">{LPAR_RESOURCE}</LogicalPartition>',
        lpar_resource(f"<PartitionUUID><value>{LPAR}</value></PartitionUUID>"),
    ],
)
async def test_partition_requires_single_typed_identified_resource(mock_hmc, inner):
    entry = atom_entry(f"<content>{inner}</content>")
    mock_hmc.get(PARTITION_PATH).mock(return_value=httpx.Response(200, text=entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.get_verified_logical_partition(LPAR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("JobID", "other-job"),
        ("TargetUuid", LPAR),
        ("RequestURL", f"LogicalPartition/{LPAR}/do/{OP}"),
        ("OperationName", "PowerOn"),
        ("GroupName", "ManagedSystem"),
        ("ParameterValue", LPAR),
        ("relative-self", "nulljobs/other-job"),
        ("rooted-self", "/rest/api/uom/jobs/other-job"),
    ],
)
async def test_discovery_rejects_wrong_intermediate_before_matching_terminal(
    mock_hmc, field, value
):
    running = synthetic_job("rest-job-running")
    if field.endswith("-self"):
        links = running.findall(ATOM + "link")
        links[int(field == "rooted-self")].set("href", value)
    elif field == "RequestURL":
        running.find(f".//{WEB}RequestURL").set("href", value)
    else:
        running.find(f".//{WEB}{field}").text = value
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[
            response(running),
            response(synthetic_job("rest-job-completed-ok")),
        ]
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert polls.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["rest-job-running", "rest-job-completed-ok", "rest-job-completed-with-error"],
)
async def test_timeout_and_terminal_reads_require_bound_job(mock_hmc, name):
    entry = synthetic_job(name)
    entry.find(f".//{WEB}JobID").text = "different-job"
    mock_hmc.get(JOB_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="JobID"):
            await client.wait_for_job_entry(JOB, timeout_seconds=0, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inner",
    [
        "<Status>RUNNING</Status>",
        "<JobID/>",
        "<JobID>bad/id</JobID>",
        f"<JobID>{JOB}</JobID><JobID>{JOB}</JobID>",
        f'<JobID xmlns="urn:other">{JOB}</JobID>',
        f"<JobID><value>{JOB}</value></JobID>",
    ],
)
async def test_discovery_submit_requires_one_scalar_job_id(mock_hmc, inner):
    body = atom_entry(
        f'<content><JobResponse xmlns="{WEB_NS}">{inner}</JobResponse></content>'
    )
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
async def test_discovery_allows_missing_optional_echoes(mock_hmc):
    entry = atom_entry(f"<content>{JOB_RESOURCE}</content>")
    feed = f'<feed xmlns="{ATOM_NS}">{entry}</feed>'
    mock_hmc.get(JOB_PATH).mock(return_value=httpx.Response(200, text=feed))
    async with HMCClient(make_config()) as client:
        result = await client.wait_for_job_entry(
            JOB, timeout_seconds=0, discovery=IDENTITY
        )
    assert result["Resource"]["JobID"] == JOB


@pytest.mark.asyncio
async def test_ordinary_calls_keep_first_entry_and_unbound_poll(mock_hmc):
    entry = atom_entry(f"<content>{LPAR_RESOURCE}{JOB_RESOURCE}</content>")
    feed = f'<feed xmlns="{ATOM_NS}">{entry}{entry}</feed>'
    mock_hmc.get(PARTITION_PATH).mock(return_value=httpx.Response(200, text=feed))
    mock_hmc.put(DISCOVERY_PATH).mock(
        return_value=response(firmware("rest-poweron-submit"))
    )
    mock_hmc.get(JOB_PATH).mock(return_value=response(firmware("rest-job-running")))
    async with HMCClient(make_config()) as client:
        assert (await client.get_uom("LogicalPartition", LPAR))[
            "ResourceType"
        ] == "LogicalPartition"
        assert (await client.submit_job(DISCOVERY_PATH, REQUEST))["Resource"][
            "JobID"
        ] == JOB
        ordinary = await client.wait_for_job_entry(JOB, timeout_seconds=0)
    assert ordinary["Resource"]["JobID"] != JOB


@pytest.mark.asyncio
async def test_discovery_annotated_job_id_and_status_remain_scalars(mock_hmc):
    entry = synthetic_job("rest-job-completed-ok")
    entry.find(f".//{WEB}Status").set("ksv", "V1_0")
    entry.find(f".//{WEB}JobID").set("ksv", "V1_0")
    mock_hmc.get(JOB_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        result = await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert result["Resource"]["Status"] == "COMPLETED_OK"
    assert result["Resource"]["JobID"] == JOB


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "echo",
    [
        "<JobRequestInstance>unexpected</JobRequestInstance>",
        (
            "<JobRequestInstance><RequestedOperation>unexpected</RequestedOperation>"
            "</JobRequestInstance>"
        ),
        "<JobRequestInstance><JobParameters>unexpected</JobParameters></JobRequestInstance>",
        "<JobRequestInstance><JobParameters><JobParameter/></JobParameters></JobRequestInstance>",
        (
            "<JobRequestInstance><JobParameters><JobParameter>"
            "<ParameterName>LogicalPartitionProfileUUID</ParameterName>"
            "</JobParameter></JobParameters></JobRequestInstance>"
        ),
        "<TargetUuid/><TargetUuid/>",
        '<TargetUuid xmlns="urn:other">untyped</TargetUuid>',
        '<RequestURL href=""/>',
        '<RequestURL href="/rest/api/uom/jobs/123"/>',
    ],
)
async def test_malformed_discovery_echoes_are_rejected(mock_hmc, echo):
    body = atom_entry(
        f'<content><JobResponse xmlns="{WEB_NS}"><JobID>{JOB}</JobID>{echo}</JobResponse></content>'
    )
    mock_hmc.get(JOB_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.wait_for_job_entry(JOB, timeout_seconds=0, discovery=IDENTITY)


@pytest.mark.asyncio
async def test_discovery_refuses_different_request_path_and_poll_href(mock_hmc):
    async with HMCClient(make_config()) as client:
        with pytest.raises(ValueError, match="Discovery job path"):
            await client.submit_job(
                DISCOVERY_PATH.replace(TARGET, LPAR), REQUEST, discovery=IDENTITY
            )
        with pytest.raises(ValueError, match="submitted JobID"):
            await client.wait_for_job_entry(JOB, discovery=IDENTITY, job_href=JOB_PATH)
    assert not mock_hmc.get(JOB_PATH).called


@pytest.mark.asyncio
async def test_partition_refuses_identity_from_attribute(mock_hmc):
    resource = f'<LogicalPartition xmlns="{UOM_NS}" PartitionUUID="{TARGET}"/>'
    entry = atom_entry(f"<id>{LPAR}</id><content>{resource}</content>")
    mock_hmc.get(PARTITION_PATH).mock(return_value=httpx.Response(200, text=entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="PartitionUUID"):
            await client.get_verified_logical_partition(LPAR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata",
    [
        f"<id>{PROFILE}</id><id>{PROFILE}</id>",
        "<id>invalid-job-entry-uuid</id>",
        JOB_RESOURCE,
    ],
)
async def test_discovery_refuses_ambiguous_entry_metadata(mock_hmc, metadata):
    entry = atom_entry(f"{metadata}<content>{JOB_RESOURCE}</content>")
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=httpx.Response(200, text=entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
async def test_identity_change_after_a_valid_running_poll_stops_wait(
    mock_hmc, monkeypatch
):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    mock_hmc.put(DISCOVERY_PATH).mock(
        return_value=response(synthetic_job("rest-poweron-submit"))
    )
    valid = synthetic_job("rest-job-running")
    wrong = synthetic_job("rest-job-running")
    wrong.find(f".//{WEB}ParameterValue").text = LPAR
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[
            response(valid),
            response(wrong),
            response(synthetic_job("rest-job-completed-ok")),
        ]
    )
    async with HMCClient(make_config()) as client:
        job = await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)
        with pytest.raises(HMCError, match="LogicalPartitionProfileUUID"):
            await client.wait_for_job_entry(
                job["Resource"]["JobID"], discovery=IDENTITY
            )
    assert polls.call_count == 2


@pytest.mark.asyncio
async def test_conflicting_request_url_href_attributes_are_refused(mock_hmc):
    entry = synthetic_job("rest-poweron-submit")
    entry.find(f".//{WEB}RequestURL").set(
        "{urn:other}href", DISCOVERY_PATH.replace(TARGET, LPAR)
    )
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="href"):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["none", "partition", "system", "second-system", "mixed"]
)
async def test_dual_partition_self_links_from_creation_firmware(mock_hmc, change):
    entry = firmware("rest-lpar-create-ok")
    partition_uuid = entry.find(ATOM + "id").text
    scoped = next(
        link
        for link in entry.findall(ATOM + "link")
        if "/ManagedSystem/" in link.get("href", "")
    )
    href = scoped.get("href")
    if change == "partition":
        scoped.set("href", href.replace(partition_uuid, TARGET))
    elif change == "system":
        scoped.set("href", href.replace(href.split("/")[-3], "invalid-system"))
    elif change in {"second-system", "mixed"}:
        other = deepcopy(scoped)
        system = href.split("/")[-3]
        other.set(
            "href",
            href.replace(
                system, TARGET if change == "second-system" else system.swapcase()
            ),
        )
        entry.append(other)
    path = f"/rest/api/uom/LogicalPartition/{partition_uuid}"
    mock_hmc.get(path).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        if change in {"none", "mixed"}:
            result = await client.get_verified_logical_partition(partition_uuid)
            assert result["Resource"]["PartitionUUID"] == partition_uuid
        else:
            with pytest.raises(HMCError, match="SELF link"):
                await client.get_verified_logical_partition(partition_uuid)


@pytest.mark.asyncio
async def test_populated_resources_refuse_identity_attributes(mock_hmc):
    partition = firmware("rest-lpar-entry")
    partition.find(ATOM + "content")[0].set("{urn:alternate}PartitionUUID", TARGET)
    running = synthetic_job("rest-job-running")
    running.find(ATOM + "content")[0].set("TargetUuid", LPAR)
    mock_hmc.get(PARTITION_PATH).mock(return_value=response(partition))
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[
            response(running),
            response(synthetic_job("rest-job-completed-ok")),
        ]
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="PartitionUUID"):
            await client.get_verified_logical_partition(LPAR)
        with pytest.raises(HMCError, match="TargetUuid"):
            await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert polls.call_count == 1


@pytest.mark.asyncio
async def test_partition_uuid_requires_ascii_hex_before_caseless_comparison(mock_hmc):
    requested = "ffffffff-abcd-4ef0-8abc-000000000010"
    reported = requested.replace("ff", "\N{LATIN SMALL LIGATURE FF}", 1)
    entry = atom_entry(
        f"<content>{lpar_resource(f'<PartitionUUID>{reported}</PartitionUUID>')}</content>"
    )
    mock_hmc.get(f"/rest/api/uom/LogicalPartition/{requested}").mock(
        return_value=httpx.Response(200, text=entry)
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="PartitionUUID"):
            await client.get_verified_logical_partition(requested)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authority",
    ["hmc.test:no-port", ":443", "hmc.test:65536", "hmc.test:", "[::1]extra:443"],
)
async def test_absolute_identity_url_requires_valid_authority(mock_hmc, authority):
    job = synthetic_job("rest-poweron-submit")
    job.find(f".//{WEB}RequestURL").set("href", f"https://{authority}{DISCOVERY_PATH}")
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=response(job))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="href"):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [256, 257])
async def test_submission_job_id_fits_the_poll_path_segment(mock_hmc, length):
    identifier = "j" * length
    resource = (
        f'<JobResponse xmlns="{WEB_NS}"><JobID>{identifier}</JobID></JobResponse>'
    )
    body = atom_entry(f"<content>{resource}</content>")
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        if length == 256:
            result = await client.submit_job(
                DISCOVERY_PATH, REQUEST, discovery=IDENTITY
            )
            assert result["Resource"]["JobID"] == identifier
        else:
            with pytest.raises(HMCError, match="JobID"):
                await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement", ["tail", "parameters", "request", "outer", "nested"]
)
async def test_malformed_request_echo_stops_polling(mock_hmc, placement):
    running = synthetic_job("rest-job-running")
    resource = running.find(ATOM + "content")[0]
    request = resource.find(WEB + "JobRequestInstance")
    parameters = request.find(WEB + "JobParameters")
    if placement == "tail":
        operation = request.find(WEB + "RequestedOperation")
        for field in ("OperationName", "GroupName"):
            operation.remove(operation.find(WEB + field))
        operation.find(WEB + "Metadata").tail = "PowerOn"
    else:
        parameter = parameters.find(WEB + "JobParameter")
        parameters.remove(parameter)
        if placement == "parameters":
            parameters.extend(list(parameter))
        elif placement == "request":
            request.append(parameter)
        elif placement == "outer":
            request.remove(parameters)
            resource.append(parameters)
        else:
            request.find(WEB + "Metadata").append(parameter)
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[
            response(running),
            response(synthetic_job("rest-job-completed-ok")),
        ]
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert polls.call_count == 1


@pytest.mark.asyncio
async def test_unknown_declared_encoding_reports_strict_request_path(mock_hmc):
    body = '<?xml version="1.0" encoding="unavailable-encoding"?>' + atom_entry(
        f"<content>{JOB_RESOURCE}</content>"
    )
    mock_hmc.get(JOB_PATH).mock(return_value=httpx.Response(200, text=body))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match=JOB_PATH):
            await client.wait_for_job_entry(JOB, timeout_seconds=0, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["SELF", "RequestURL"])
async def test_identity_hrefs_are_bounded_before_url_parsing(
    mock_hmc, monkeypatch, field
):
    from hmcpctl.client import discovery as discovery_module

    entry = synthetic_job("rest-poweron-submit")
    node = (
        entry.find(ATOM + "link")
        if field == "SELF"
        else entry.find(f".//{WEB}RequestURL")
    )
    oversized = "https://hmc.test/" + "a" * 2048
    node.set("href", oversized)
    mock_hmc.put(DISCOVERY_PATH).mock(return_value=response(entry))
    parse_url = discovery_module.urlsplit

    def checked_parse(href):
        assert href != oversized, "Oversized href reached the shared URL parser"
        return parse_url(href)

    monkeypatch.setattr(discovery_module, "urlsplit", checked_parse)
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match="href"):
            await client.submit_job(DISCOVERY_PATH, REQUEST, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize("placement", ["attribute", "operation"])
async def test_misplaced_identity_forms_do_not_disappear(mock_hmc, placement):
    running = synthetic_job("rest-job-running")
    request = running.find(f".//{WEB}JobRequestInstance")
    if placement == "attribute":
        request.find(WEB + "Metadata").set(
            "ParameterName", "LogicalPartitionProfileUUID"
        )
    else:
        operation = request.find(WEB + "RequestedOperation")
        name = operation.find(WEB + "OperationName")
        operation.remove(name)
        name.text = "PowerOn"
        request.append(name)
    mock_hmc.get(JOB_PATH).mock(return_value=response(running))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.wait_for_job_entry(JOB, timeout_seconds=0, discovery=IDENTITY)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["PartitionType", "PartitionState"])
@pytest.mark.parametrize(
    "shape", ["foreign", "duplicate", "structured", "absent", "annotated"]
)
async def test_partition_field_representation(mock_hmc, field, shape):
    entry = firmware("rest-lpar-entry")
    resource = entry.find(ATOM + "content")[0]
    node = resource.find(f"{{{UOM_NS}}}{field}")
    if shape == "foreign":
        node.tag = "{urn:foreign}" + field
    elif shape == "duplicate":
        resource.append(deepcopy(node))
    elif shape == "structured":
        SubElement(node, "value").text = node.text
    elif shape == "absent":
        resource.remove(node)
    else:
        node.set("ksv", "V1_0")
    mock_hmc.get(PARTITION_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        if shape in {"absent", "annotated"}:
            result = await client.get_verified_logical_partition(LPAR)
            if shape == "absent":
                assert field not in result["Resource"]
            else:
                assert result["Resource"][field]["text"] == node.text
        else:
            with pytest.raises(HMCError, match=field):
                await client.get_verified_logical_partition(LPAR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "placement", ["entry", "feed", "profile-element", "profile-attribute"]
)
async def test_misplaced_request_identity_stops_running_poll(mock_hmc, placement):
    entry = synthetic_job("rest-job-running")
    root = entry
    resource = entry.find(ATOM + "content")[0]
    request = resource.find(WEB + "JobRequestInstance")
    profile = request.find(f"{WEB}JobParameters/{WEB}JobParameter")
    if placement in {"entry", "feed"}:
        resource.remove(request)
        profile.find(WEB + "ParameterValue").text = LPAR
        if placement == "feed":
            root = Element(ATOM + "feed")
            root.append(entry)
        root.append(request)
    else:
        parameters = request.find(WEB + "JobParameters")
        parameters.remove(profile)
        if placement == "profile-element":
            SubElement(parameters, WEB + "LogicalPartitionProfileUUID").text = LPAR
        else:
            parameters.set("LogicalPartitionProfileUUID", LPAR)
    polls = mock_hmc.get(JOB_PATH).mock(
        side_effect=[response(root), response(synthetic_job("rest-job-completed-ok"))]
    )
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError):
            await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert polls.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_field", ["details", "LogicalPartitionProfileUUID"])
async def test_unrelated_metadata_extensions_and_results_keep_their_owners(
    mock_hmc, foreign_field
):
    entry = synthetic_job("rest-job-completed-ok")
    resource = entry.find(ATOM + "content")[0]
    metadata = resource.find(WEB + "Metadata")
    extension = SubElement(metadata, "{urn:extension}details")
    extension_entry = SubElement(extension, "{urn:extension}entry")
    extension_content = SubElement(extension_entry, "{urn:extension}content")
    SubElement(
        extension_content, "{urn:extension}JobRequestInstance"
    ).text = "extension data"
    parameters = resource.find(f"{WEB}JobRequestInstance/{WEB}JobParameters")
    unrelated_value = parameters.findall(WEB + "JobParameter")[1].find(
        WEB + "ParameterValue"
    )
    unrelated_value.text = None
    SubElement(unrelated_value, WEB + "Status").text = "independent value"
    SubElement(unrelated_value, "{urn:extension}" + foreign_field).text = LPAR
    unrelated_value.set("{urn:extension}" + foreign_field, LPAR)
    for branch in ("Progress", "Results"):
        item = SubElement(resource.find(WEB + branch), WEB + "JobParameter")
        SubElement(item, WEB + "ParameterName").text = "LogicalPartitionProfileUUID"
        SubElement(item, WEB + "ParameterValue").text = LPAR
    mock_hmc.get(JOB_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        job = await client.wait_for_job_entry(JOB, discovery=IDENTITY)
    assert job["Resource"]["Status"] == "COMPLETED_OK"


@pytest.mark.asyncio
async def test_partition_metadata_belongs_to_each_subobject(mock_hmc):
    entry = firmware("rest-lpar-entry")
    capabilities = entry.find(f".//{{{UOM_NS}}}PartitionCapabilities")
    atom = capabilities.find(f"{{{UOM_NS}}}Metadata/{{{UOM_NS}}}Atom")
    SubElement(atom, f"{{{UOM_NS}}}AtomID").text = TARGET
    mock_hmc.get(PARTITION_PATH).mock(return_value=response(entry))
    async with HMCClient(make_config()) as client:
        result = await client.get_verified_logical_partition(LPAR)
    assert result["UUID"].lower() == LPAR.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["partition", "submit", "poll"])
@pytest.mark.parametrize("encoding", ["iso-8859-1", "utf-16", "malformed-utf-8"])
async def test_strict_xml_consumes_original_response_bytes(
    mock_hmc, operation, encoding
):
    node = (
        firmware("rest-lpar-entry")
        if operation == "partition"
        else synthetic_job("rest-job-completed-ok")
    )
    node.find(ATOM + "title").text = "Café"
    charset = "utf-8" if encoding == "malformed-utf-8" else encoding
    body = tostring(node, encoding=charset, xml_declaration=True)
    if encoding == "malformed-utf-8":
        body = body.replace("Café".encode(), b"Caf\xff")
    reply = httpx.Response(
        200,
        content=body,
        headers={"Content-Type": f"application/atom+xml; charset={charset}"},
    )
    async with HMCClient(make_config()) as client:
        if operation == "partition":
            path = PARTITION_PATH
            mock_hmc.get(path).mock(return_value=reply)
            read = client.get_verified_logical_partition(LPAR)
        elif operation == "submit":
            path = DISCOVERY_PATH
            mock_hmc.put(path).mock(return_value=reply)
            read = client.submit_job(path, REQUEST, discovery=IDENTITY)
        else:
            path = JOB_PATH
            mock_hmc.get(path).mock(return_value=reply)
            read = client.wait_for_job_entry(JOB, timeout_seconds=0, discovery=IDENTITY)
        if encoding == "malformed-utf-8":
            with pytest.raises(HMCError, match=path):
                await read
        else:
            assert (await read)["title"] == "Café"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [204, 403])
@pytest.mark.parametrize("operation", ["partition", "poll"])
async def test_strict_reads_report_http_status(mock_hmc, operation, status):
    path = PARTITION_PATH if operation == "partition" else JOB_PATH
    mock_hmc.get(path).mock(return_value=httpx.Response(status))
    async with HMCClient(make_config()) as client:
        with pytest.raises(HMCError, match=path) as error:
            if operation == "partition":
                await client.get_verified_logical_partition(LPAR)
            else:
                await client.wait_for_job_entry(
                    JOB, timeout_seconds=0, discovery=IDENTITY
                )
    assert error.value.status_code == status
