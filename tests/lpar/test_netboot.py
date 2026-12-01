"""Static IPv4 network boot contracts, using synthetic partition and network data."""

from html import escape
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import JOB_ENTRY, live_fixture, make_config
from defusedxml import ElementTree as ET
from pydantic import ValidationError

from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError
from hmcpctl.jobs.requests import Netboot, power_on_lpar_job
from hmcpctl.operations.lpar.activation import power_on_lpar
from hmcpctl.operations.lpar.netboot import _matching_location
from hmcpctl.xmlutil import element_to_dict

PROFILE = "00000000-0000-0000-0000-000000000123"
MAC = "02:00:00:00:00:10"
SERVER = "192.0.2.10"
NETWORK = {
    "adapter_mac": MAC,
    "ip_address": "192.0.2.20",
    "server_ip_address": SERVER,
    "gateway": "192.0.2.1",
    "subnet_mask": "255.255.255.0",
}
LPAR = "00000000-0000-0000-0000-0000000000ab"
DEVICE = (
    "<NetworkBootDevice><MACAddressValue>020000000010</MACAddressValue>"
    "<LocationCode>TEST-C4</LocationCode></NetworkBootDevice>"
)


def test_netboot_wire_envelope():
    location = 'PROFILE-&<>"'
    document = power_on_lpar_job(
        profile_uuid=PROFILE,
        operation_type="netboot",
        netboot=Netboot(**NETWORK),
        slot_physical_location_code=location,
    )
    root = ET.fromstring(document)
    assert root.get("schemaVersion") == "V1_2_0"
    assert {
        node.findtext("{*}ParameterName"): node.findtext("{*}ParameterValue")
        for node in root.findall(".//{*}JobParameter")
    } == {
        "OperationType": "netboot",
        "LogicalPartitionProfileUUID": PROFILE,
        "SlotPhysicalLocationCode": location,
        "ConnectionSpeed": "auto",
        "DuplexMode": "auto",
        "IPAddress": NETWORK["ip_address"],
        "ServerIPAddress": SERVER,
        "Gateway": NETWORK["gateway"],
        "SubnetMask": NETWORK["subnet_mask"],
    }


def result_job(value):
    return {
        "Resource": {
            "Status": "COMPLETED_OK",
            "JobID": "discovery-1",
            "Results": {
                "JobParameter": {
                    "ParameterName": "result",
                    "ParameterValue": value,
                }
            },
        }
    }


def client():
    hmc = AsyncMock()
    hmc.config = make_config(netboot_server_allowlist=SERVER)
    hmc.get_uom.return_value = {
        "UUID": LPAR.upper(),
        "ResourceType": "LogicalPartition",
        "Resource": {
            "PartitionType": "AIX/Linux",
            "PartitionState": "not activated",
            "PartitionUUID": LPAR,
        },
    }
    hmc.list_child.side_effect = lambda _kind, _uid, child: (
        [{"UUID": PROFILE}] if child == "LogicalPartitionProfile" else []
    )
    hmc.submit_job.return_value = {
        "UUID": "test-job",
        "Resource": {"JobID": "discovery-1"},
    }
    hmc.wait_for_job_entry.return_value = result_job(
        escape(f"<![CDATA[<Devices>{DEVICE}</Devices>]]>")
    )
    return hmc


async def run_boot(hmc, **kwargs):
    return await power_on_lpar(
        hmc,
        LPAR,
        operation_type="netboot",
        partition_profile_uuid=PROFILE,
        netboot=Netboot(**NETWORK),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_profile_discovery_and_activation():
    hmc = client()
    power_on = {"Resource": {"JobID": "power-on-2", "Status": "RUNNING"}}
    hmc.submit_job.side_effect = [hmc.submit_job.return_value, power_on]
    outcome = await run_boot(hmc)
    discovery, activation = hmc.submit_job.await_args_list
    assert (
        discovery.args[0]
        == f"/rest/api/uom/LogicalPartition/{LPAR}/do/GetNetworkBootDevices"
    )
    assert discovery.kwargs == {"accept": "*/*", "require_single_entry": True}
    assert ET.fromstring(discovery.args[1]).get("schemaVersion") == "V1_1_0"
    assert PROFILE in discovery.args[1]
    assert activation.args[0] == f"/rest/api/uom/LogicalPartition/{LPAR}/do/PowerOn"
    assert activation.kwargs == {"accept": "*/*", "schema_version": "V1_2_0"}
    assert "TEST-C4" in activation.args[1]
    hmc.wait_for_job_entry.assert_awaited_once_with(
        "discovery-1", 300, 5, require_single_entry=True
    )
    assert outcome.job == power_on


@pytest.mark.parametrize("field", NETWORK)
def test_missing_and_injected_inputs(field):
    with pytest.raises(ValidationError, match=field):
        Netboot.model_validate({k: v for k, v in NETWORK.items() if k != field})
    with pytest.raises(ValidationError, match=field):
        Netboot.model_validate({**NETWORK, field: '</ParameterValue><x a="1"/>'})


@pytest.mark.parametrize("mask", ["255.0.255.0", "0.0.0.255"])
def test_discontiguous_or_host_mask(mask):
    with pytest.raises(ValidationError, match="subnet_mask"):
        Netboot.model_validate({**NETWORK, "subnet_mask": mask})


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"operation_type": "netboot"}, "partition_profile_uuid"),
        (
            {"operation_type": "netboot", "profile_uuid": "invalid"},
            "partition_profile_uuid",
        ),
        ({"operation_type": "netboot", "profile_uuid": PROFILE}, "adapter_mac"),
        (
            {
                "operation_type": "netboot",
                "profile_uuid": PROFILE,
                "netboot": Netboot(**NETWORK),
            },
            "slot_physical_location_code",
        ),
        (
            {
                "operation_type": "netboot",
                "profile_uuid": PROFILE,
                "netboot": Netboot(**NETWORK),
                "keylock": "manual",
            },
            "keylock",
        ),
        ({"netboot": Netboot(**NETWORK)}, "operation_type=netboot"),
        ({"slot_physical_location_code": "TEST-C4"}, "operation_type=netboot"),
    ],
)
def test_refused_envelope(options, message):
    with pytest.raises(ValueError, match=message):
        power_on_lpar_job(**options)


@pytest.mark.parametrize("allowlist", ["", "192.0.2.199"])
@pytest.mark.asyncio
async def test_unlisted_servers_fail_before_reads(allowlist):
    hmc = client()
    hmc.config = make_config(netboot_server_allowlist=allowlist)
    with pytest.raises(ValueError, match="HMC_NETBOOT_SERVER_ALLOWLIST"):
        await run_boot(hmc, force=True, ownership_override=True)
    assert not hmc.mock_calls


@pytest.mark.parametrize(
    "value", ["*.example.test", "192.0.2.10,", "::1", "192.0.2.0/24"]
)
def test_invalid_allowlist(value):
    with pytest.raises(ValidationError, match="HMC_NETBOOT_SERVER_ALLOWLIST"):
        HMCConfig.from_mapping({"netboot_server_allowlist": value})


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("PartitionType", "OS400", "AIX/Linux"),
        ("PartitionState", "running", "not activated"),
    ],
)
@pytest.mark.asyncio
async def test_force_preserves_netboot_eligibility(key, value, message):
    hmc = client()
    hmc.get_uom.return_value["Resource"][key] = value
    with pytest.raises((HMCError, ValueError), match=message):
        await run_boot(hmc, force=True)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_profile_never_submits_discovery():
    hmc = client()
    hmc.list_child.side_effect = None
    hmc.list_child.return_value = [{"UUID": LPAR}]
    with pytest.raises(ValueError, match="not a profile"):
        await run_boot(hmc)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.parametrize("status", ["RUNNING", "FAILED_TO_START"])
@pytest.mark.asyncio
async def test_failed_or_incomplete_discovery_never_powers_on(status):
    hmc = client()
    hmc.wait_for_job_entry.return_value = {
        "Resource": {"Status": status, "JobID": "discovery-1"}
    }
    with pytest.raises(HMCError, match="GetNetworkBootDevices.*discovery-1") as exc:
        await run_boot(hmc)
    assert status in str(exc.value)
    assert "hmc_get_job" in str(exc.value)
    assert ("timed out" in str(exc.value)) == (status == "RUNNING")
    assert len(hmc.submit_job.await_args_list) == 1


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "one XML result"),
        ("bad XML", "invalid device XML"),
        ("<!DOCTYPE x [<!ENTITY bad 'bad'>]><x>&bad;</x>", "invalid device XML"),
        ("<Devices/>", "one device"),
        (f"<Devices>{DEVICE}{DEVICE}</Devices>", "one device"),
        (DEVICE.replace("TEST-C4", ""), "LocationCode"),
        (
            DEVICE.replace(
                "</LocationCode>", "</LocationCode><LocationCode>C</LocationCode>"
            ),
            "LocationCode",
        ),
    ],
)
def test_ambiguous_or_invalid_device_evidence(payload, message):
    with pytest.raises(HMCError, match=message):
        _matching_location(result_job(payload), MAC)


def test_job_result_requires_one_named_result():
    job = result_job(DEVICE)
    entry = job["Resource"]["Results"]["JobParameter"]
    job["Resource"]["Results"]["JobParameter"] = [entry, entry]
    with pytest.raises(HMCError, match="one XML result"):
        _matching_location(job, MAC)


@pytest.mark.asyncio
async def test_netboot_header_is_local_to_one_request(mock_hmc):
    path = f"/rest/api/uom/LogicalPartition/{LPAR}/do/PowerOn"
    route = mock_hmc.put(path).mock(return_value=httpx.Response(200, text=JOB_ENTRY))
    async with HMCClient(make_config()) as hmc:
        document = power_on_lpar_job(
            profile_uuid=PROFILE,
            operation_type="netboot",
            netboot=Netboot(**NETWORK),
            slot_physical_location_code="TEST-C4",
        )
        await hmc.submit_job(path, document, schema_version="V1_2_0", accept="*/*")
        await hmc.submit_job(path, power_on_lpar_job())
    first, second = (call.request for call in route.calls)
    assert first.headers["X-HMC-Schema-Version"] == "V1_2_0"
    assert first.headers["Accept"] == "*/*"
    assert first.content.decode() == document
    assert "X-HMC-Schema-Version" not in second.headers
    assert second.headers["Accept"] == "application/atom+xml"
    assert second.content.decode() == power_on_lpar_job()


def test_cli_power_on_selects_profile_and_verifies_adapter(monkeypatch):
    from typer.testing import CliRunner

    from hmcpctl import cli
    from hmcpctl.cli_commands import runtime

    hmc = client()
    hmc.__aenter__.return_value = hmc
    monkeypatch.setattr(runtime, "client", lambda: hmc)
    options = [
        "lpars",
        "power-on",
        LPAR,
        "--yes",
        "--partition-profile",
        PROFILE,
        "--operation-type",
        "netboot",
    ]
    flags = [
        arg
        for key, value in NETWORK.items()
        for arg in ("--" + key.replace("_", "-"), value)
    ]
    runner = CliRunner()
    invalid = runner.invoke(cli.app, options + flags[:-2])
    assert invalid.exit_code == 2
    assert "--subnet-mask" in invalid.stderr
    assert "Traceback" not in invalid.stderr
    hmc.submit_job.assert_not_awaited()
    bad_profile = runner.invoke(
        cli.app,
        [arg for arg in options if arg not in ("--partition-profile", PROFILE, "--yes")]
        + flags,
    )
    assert bad_profile.exit_code == 2
    assert "--partition-profile" in bad_profile.stderr
    assert "Confirm" not in bad_profile.output
    assert not hmc.mock_calls
    result = runner.invoke(cli.app, options + flags)
    assert result.exit_code == 0, (result.output, result.exception)
    assert "TEST-C4" in hmc.submit_job.await_args.args[1]


@pytest.mark.asyncio
async def test_registered_mcp_grant_and_server_allowlist(monkeypatch, tmp_path):
    import asyncio

    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from hmcpctl.authorization.access_policy import compile_access_policy
    from hmcpctl.server import TOOL_SECURITY, create_mcp
    from hmcpctl.server_tools.lpar import lifecycle

    grant = {
        "tools": ["hmc_power_on_lpar"],
        "connections": ["<default>"],
        "targets": "all-targets",
        "allow_netboot": True,
    }
    policy = compile_access_policy(
        {"policies": {"boot": {"grants": [grant]}}}, "boot", TOOL_SECURITY, "test.toml"
    )
    hmc = client()
    monkeypatch.setattr(
        lifecycle, "with_client", lambda fn, **kwargs: asyncio.run(fn(hmc))
    )
    monkeypatch.delenv("HMC_PROFILE", raising=False)
    monkeypatch.delenv("HMC_HOST", raising=False)
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    request = {
        "lpar_name_or_uuid": LPAR,
        "operation_type": "netboot",
        "partition_profile_uuid": PROFILE,
        "netboot": NETWORK,
    }
    ordinary_grant = {
        key: value for key, value in grant.items() if key != "allow_netboot"
    }
    ordinary_policy = compile_access_policy(
        {"policies": {"power": {"grants": [ordinary_grant]}}},
        "power",
        TOOL_SECURITY,
        "test.toml",
    )
    hmc.config = make_config()
    hmc.get_quick_property.return_value = "not activated"
    async with Client(create_mcp(ordinary_policy)) as ordinary_mcp:
        await ordinary_mcp.call_tool("hmc_power_on_lpar", {"lpar_name_or_uuid": LPAR})
        hmc.submit_job.assert_awaited_once_with(
            f"/rest/api/uom/LogicalPartition/{LPAR}/do/PowerOn", power_on_lpar_job()
        )
        hmc.submit_job.reset_mock()
        with pytest.raises(ToolError, match="allow_netboot"):
            await ordinary_mcp.call_tool("hmc_power_on_lpar", request)
        hmc.submit_job.assert_not_awaited()
    async with Client(create_mcp(policy)) as mcp:
        with monkeypatch.context() as patch:
            patch.setattr(
                lifecycle,
                "with_client",
                lambda *a, **kw: pytest.fail("unexpected client"),
            )
            with pytest.raises(ToolError, match="partition_profile_uuid"):
                await mcp.call_tool(
                    "hmc_power_on_lpar",
                    {k: v for k, v in request.items() if k != "partition_profile_uuid"},
                )
        hmc.config = make_config()
        with pytest.raises(ToolError, match="HMC_NETBOOT_SERVER_ALLOWLIST"):
            await mcp.call_tool("hmc_power_on_lpar", request)
        hmc.submit_job.assert_not_awaited()
        hmc.config = make_config(netboot_server_allowlist=SERVER)
        result = await mcp.call_tool("hmc_power_on_lpar", request)
        assert not result.is_error
        assert "TEST-C4" in hmc.submit_job.await_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry",
    [
        DEVICE.replace(
            "</MACAddressValue>",
            "</MACAddressValue><MACAddressValue>020000000020</MACAddressValue>",
        ),
        DEVICE.replace("020000000010", "020000000020"),
    ],
)
async def test_conflicting_adapter_identity_prevents_power_on(entry):
    hmc = client()
    hmc.wait_for_job_entry.return_value = result_job(
        f"<Devices>{DEVICE}{entry}</Devices>"
    )
    with pytest.raises(HMCError, match="GetNetworkBootDevices requires one"):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["no-id", "wrong-link", "wrong-result"])
async def test_conflicting_discovery_identity_prevents_power_on(bad):
    hmc = client()
    if bad == "no-id":
        hmc.submit_job.return_value = {"UUID": "atom-id"}
    elif bad == "wrong-link":
        hmc.submit_job.return_value["link"] = "/rest/api/uom/jobs/other"
    else:
        hmc.wait_for_job_entry.return_value["Resource"]["JobID"] = "other"
    with pytest.raises(HMCError, match="JobID"):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


def test_wrapped_escaped_device_collection():
    nested = f"<![CDATA[{escape(DEVICE)}]]>"
    assert _matching_location(result_job(nested), MAC) == "TEST-C4"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["server_ip_address", "gateway"])
async def test_updated_coordinates_revalidated_before_reads(field):
    hmc = client()
    updated = Netboot(**NETWORK).model_copy(update={field: ""})
    if field == "server_ip_address":
        hmc.config = make_config()
    with pytest.raises(ValueError, match=field):
        await power_on_lpar(
            hmc,
            LPAR,
            operation_type="netboot",
            partition_profile_uuid=PROFILE,
            netboot=updated,
        )
    assert not hmc.mock_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["submitted", "polled"])
@pytest.mark.parametrize(
    "key",
    [
        "TargetUuid",
        "RequestURL",
        "OperationName",
        "GroupName",
        "LogicalPartitionProfileUUID",
    ],
)
async def test_contradictory_discovery_echo_refuses_boot(stage, key):
    hmc = client()
    job = (
        hmc.submit_job.return_value
        if stage == "submitted"
        else hmc.wait_for_job_entry.return_value
    )
    resource = job["Resource"]
    if key == "TargetUuid":
        resource[key] = PROFILE
    elif key == "RequestURL":
        resource[key] = {"href": f"LogicalPartition/{PROFILE}/do/GetNetworkBootDevices"}
    elif key == "LogicalPartitionProfileUUID":
        resource["JobRequestInstance"] = {
            "JobParameters": {
                "JobParameter": {"ParameterName": key, "ParameterValue": LPAR}
            }
        }
    else:
        resource["JobRequestInstance"] = {"RequestedOperation": {key: "other"}}
    with pytest.raises(HMCError, match=key):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


@pytest.mark.asyncio
async def test_matching_discovery_echo_accepts_hmc_uuid_casing():
    hmc = client()
    resource = hmc.wait_for_job_entry.return_value["Resource"]
    resource.update(
        {
            "TargetUuid": LPAR.upper(),
            "RequestURL": {
                "href": f"LogicalPartition/{LPAR.upper()}/do/GetNetworkBootDevices"
            },
            "JobRequestInstance": {
                "RequestedOperation": {
                    "OperationName": "GetNetworkBootDevices",
                    "GroupName": "LogicalPartition",
                },
                "JobParameters": {
                    "JobParameter": {
                        "ParameterName": "LogicalPartitionProfileUUID",
                        "ParameterValue": PROFILE.upper(),
                    }
                },
            },
        }
    )
    await run_boot(hmc)
    assert hmc.submit_job.await_count == 2


@pytest.mark.asyncio
async def test_malformed_discovery_echo_refuses_boot():
    hmc = client()
    hmc.wait_for_job_entry.return_value["Resource"]["JobRequestInstance"] = []
    with pytest.raises(HMCError, match="malformed JobRequestInstance"):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


@pytest.mark.asyncio
async def test_copied_coordinates_require_strings_before_reads():
    hmc = client()
    updated = Netboot(**NETWORK).model_copy(
        update={"gateway": NETWORK["gateway"].encode()}
    )
    with pytest.raises(ValueError, match="gateway"):
        await power_on_lpar(
            hmc,
            LPAR,
            operation_type="netboot",
            partition_profile_uuid=PROFILE,
            netboot=updated,
        )
    assert not hmc.mock_calls


@pytest.mark.asyncio
async def test_repeated_parameter_name_in_parsed_echo_refuses_boot():
    hmc = client()
    parameters = ET.fromstring(
        "<JobParameters><JobParameter>"
        "<ParameterName>LogicalPartitionProfileUUID</ParameterName>"
        "<ParameterName>Other</ParameterName>"
        f"<ParameterValue>{LPAR}</ParameterValue>"
        "</JobParameter></JobParameters>"
    )
    hmc.wait_for_job_entry.return_value["Resource"]["JobRequestInstance"] = {
        "JobParameters": element_to_dict(parameters)
    }
    with pytest.raises(HMCError, match="ParameterName"):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


@pytest.mark.asyncio
async def test_discovery_read_without_entry_identifies_submitted_job():
    hmc = client()
    hmc.wait_for_job_entry.return_value = None
    with pytest.raises(HMCError, match="discovery-1 was not found.*hmc_get_job"):
        await run_boot(hmc)
    assert hmc.submit_job.await_count == 1


def test_malformed_result_parameter_is_refused():
    job = result_job(DEVICE)
    job["Resource"]["Results"]["JobParameter"] = None
    with pytest.raises(HMCError, match="malformed JobParameter"):
        _matching_location(job, MAC)


def discovery_entry(location="TEST-C4"):
    result = escape(DEVICE.replace("TEST-C4", location))
    return (
        '<entry xmlns="http://www.w3.org/2005/Atom"><id>discovery-1</id>'
        '<content><JobResponse xmlns="urn:test:hmc"><JobID>discovery-1</JobID>'
        "<Status>COMPLETED_OK</Status><Results><JobParameter><ParameterName>result</ParameterName>"
        f"<ParameterValue>{result}</ParameterValue></JobParameter></Results></JobResponse></content></entry>"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["submit", "poll", "later-poll"])
async def test_ambiguous_transport_entry_never_powers_on(mock_hmc, monkeypatch, stage):
    partition = live_fixture("rest-lpar-entry")
    target_xml = partition["body"].replace(
        partition["path"].split("/")[-1], LPAR.upper()
    )
    target = f"/rest/api/uom/LogicalPartition/{LPAR}"
    mock_hmc.get(target).mock(return_value=httpx.Response(200, text=target_xml))
    entry = discovery_entry()
    two = f'<feed xmlns="http://www.w3.org/2005/Atom">{entry}{discovery_entry("TEST-C5")}</feed>'
    mock_hmc.put(f"{target}/do/GetNetworkBootDevices").mock(
        return_value=httpx.Response(200, text=two if stage == "submit" else entry)
    )
    polls = [httpx.Response(200, text=two)]
    if stage == "later-poll":
        monkeypatch.setattr("asyncio.sleep", AsyncMock())
        polls.insert(
            0, httpx.Response(200, text=entry.replace("COMPLETED_OK", "RUNNING"))
        )
    discovery_read = mock_hmc.get("/rest/api/uom/jobs/discovery-1").mock(
        side_effect=polls
    )
    power_on = mock_hmc.put(f"{target}/do/PowerOn").mock(
        return_value=httpx.Response(200, text=JOB_ENTRY)
    )
    async with HMCClient(make_config(netboot_server_allowlist=SERVER)) as hmc:
        monkeypatch.setattr(hmc, "list_child", client().list_child)
        with pytest.raises(HMCError, match="exactly one job entry"):
            await run_boot(hmc)
    assert discovery_read.call_count == {"submit": 0, "poll": 1, "later-poll": 2}[stage]
    assert power_on.call_count == 0


@pytest.mark.asyncio
async def test_foreign_transport_partition_never_submits_discovery(mock_hmc):
    target = f"/rest/api/uom/LogicalPartition/{LPAR}"
    mock_hmc.get(target).mock(
        return_value=httpx.Response(200, text=live_fixture("rest-lpar-entry")["body"])
    )
    discovery = mock_hmc.put(f"{target}/do/GetNetworkBootDevices").mock(
        return_value=httpx.Response(200, text=discovery_entry())
    )
    async with HMCClient(make_config(netboot_server_allowlist=SERVER)) as hmc:
        with pytest.raises(HMCError, match="partition identity"):
            await run_boot(hmc)
    assert discovery.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["atom", "resource", "missing", "type"])
async def test_unbound_partition_identity_refuses_discovery(bad):
    hmc = client()
    target = hmc.get_uom.return_value
    if bad == "type":
        target["ResourceType"] = "VirtualIOServer"
    elif bad == "missing":
        del target["UUID"], target["Resource"]["PartitionUUID"]
    elif bad == "atom":
        target["UUID"] = PROFILE
    else:
        target["Resource"]["PartitionUUID"] = PROFILE
    with pytest.raises(HMCError, match="identity"):
        await run_boot(hmc)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_ordinary_job_retains_first_entry_response(mock_hmc):
    path = f"/rest/api/uom/LogicalPartition/{LPAR}/do/PowerOn"
    first = discovery_entry()
    second = first.replace("discovery-1", "second-job")
    feed = f'<feed xmlns="http://www.w3.org/2005/Atom">{first}{second}</feed>'
    mock_hmc.put(path).mock(return_value=httpx.Response(200, text=feed))
    mock_hmc.get("/rest/api/uom/jobs/discovery-1").mock(
        return_value=httpx.Response(200, text=feed)
    )
    async with HMCClient(make_config()) as hmc:
        submitted = await hmc.submit_job(path, power_on_lpar_job())
        polled = await hmc.wait_for_job_entry("discovery-1", 0, 1)
    assert (
        submitted["Resource"]["JobID"] == polled["Resource"]["JobID"] == "discovery-1"
    )
