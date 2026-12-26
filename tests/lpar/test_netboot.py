"""Static IPv4 network boot contracts, using synthetic partition and network data."""

import asyncio
import re
import sys
from html import escape
from unittest.mock import AsyncMock

import httpx
import pytest
from conftest import JOB_ENTRY, live_fixture, make_config
from defusedxml import ElementTree as ET
from pydantic import ValidationError
from resource_uuid_cases import INVALID_UUIDS, NON_STRING_UUIDS, VALID_UUIDS

from hmcpctl.client.core import HMCClient
from hmcpctl.client.discovery import DiscoveryJobIdentity
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError
from hmcpctl.jobs.core import PollSchedule
from hmcpctl.jobs.requests import Netboot, PowerOnActivation, power_on_lpar_job
from hmcpctl.operations.lpar.activation import power_on_lpar
from hmcpctl.operations.lpar.netboot import _matching_location, _submit_netboot
from hmcpctl.xmlutil import ATOM_NS, WEB_NS, parse_atom_entry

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
        PowerOnActivation(
            partition_profile_uuid=PROFILE,
            operation_type="netboot",
            netboot=Netboot(**NETWORK),
        ),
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
    hmc.get_verified_logical_partition.return_value = {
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
        activation=PowerOnActivation(
            operation_type="netboot",
            partition_profile_uuid=PROFILE,
            netboot=Netboot(**NETWORK),
        ),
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
    assert discovery.kwargs == {
        "accept": "*/*",
        "discovery": DiscoveryJobIdentity(LPAR, PROFILE),
    }
    assert ET.fromstring(discovery.args[1]).get("schemaVersion") == "V1_1_0"
    assert PROFILE in discovery.args[1]
    assert activation.args[0] == f"/rest/api/uom/LogicalPartition/{LPAR}/do/PowerOn"
    assert activation.kwargs == {"accept": "*/*", "schema_version": "V1_2_0"}
    assert "TEST-C4" in activation.args[1]
    hmc.wait_for_job_entry.assert_awaited_once_with(
        "discovery-1", 300, 5, discovery=DiscoveryJobIdentity(LPAR, PROFILE)
    )
    assert outcome.job == power_on


@pytest.mark.asyncio
async def test_discovery_polls_with_the_given_schedule():
    hmc = client()
    await _submit_netboot(
        hmc, LPAR, PROFILE, Netboot(**NETWORK), polling=PollSchedule(30, 2)
    )
    hmc.wait_for_job_entry.assert_awaited_once_with(
        "discovery-1", 30, 2, discovery=DiscoveryJobIdentity(LPAR, PROFILE)
    )


@pytest.mark.asyncio
async def test_submit_only_power_on_still_polls_discovery_with_defaults():
    hmc = client()
    await run_boot(hmc, polling=None)
    hmc.wait_for_job_entry.assert_awaited_once()
    assert hmc.wait_for_job_entry.await_args.args[1:] == (300, 5)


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
            {"operation_type": "netboot", "partition_profile_uuid": "invalid"},
            "partition_profile_uuid",
        ),
        (
            {"operation_type": "netboot", "partition_profile_uuid": PROFILE},
            "adapter_mac",
        ),
        (
            {
                "operation_type": "netboot",
                "partition_profile_uuid": PROFILE,
                "netboot": Netboot(**NETWORK),
            },
            "slot_physical_location_code",
        ),
        (
            {
                "operation_type": "netboot",
                "partition_profile_uuid": PROFILE,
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
    slot = options.get("slot_physical_location_code")
    fields = {k: v for k, v in options.items() if k != "slot_physical_location_code"}
    with pytest.raises(ValueError, match=message):
        power_on_lpar_job(PowerOnActivation(**fields), slot_physical_location_code=slot)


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
    hmc.get_verified_logical_partition.return_value["Resource"][key] = value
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
            PowerOnActivation(
                partition_profile_uuid=PROFILE,
                operation_type="netboot",
                netboot=Netboot(**NETWORK),
            ),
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


def test_cli_power_on_checks_wait_timing_before_the_activation():
    from typer.testing import CliRunner

    from hmcpctl import cli

    flags = [
        arg
        for key, value in NETWORK.items()
        for arg in ("--" + key.replace("_", "-"), value)
    ]
    result = CliRunner().invoke(
        cli.app,
        ["lpars", "power-on", LPAR, "--yes", "--operation-type", "netboot"]
        + flags
        + ["--timeout", "-1"],
    )
    assert result.exit_code == 2
    assert "--timeout" in result.stderr
    assert "--partition-profile" not in result.stderr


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
    for flag, value in (("--interval", "0"), ("--timeout", "-1")):
        invalid_timing = runner.invoke(
            cli.app, [arg for arg in options if arg != "--yes"] + flags + [flag, value]
        )
        assert invalid_timing.exit_code == 2
        assert flag in invalid_timing.stderr
        assert "Confirm" not in invalid_timing.output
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
            with pytest.raises(ToolError, match="poll_interval"):
                await mcp.call_tool(
                    "hmc_power_on_lpar", {**request, "poll_interval": 0}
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
            activation=PowerOnActivation(
                operation_type="netboot",
                partition_profile_uuid=PROFILE,
                netboot=updated,
            ),
        )
    assert not hmc.mock_calls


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
            activation=PowerOnActivation(
                operation_type="netboot",
                partition_profile_uuid=PROFILE,
                netboot=updated,
            ),
        )
    assert not hmc.mock_calls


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
        f'<entry xmlns="{ATOM_NS}">'
        f'<content><JobResponse xmlns="{WEB_NS}"><JobID>discovery-1</JobID>'
        "<Status>COMPLETED_OK</Status><Results><JobParameter><ParameterName>result</ParameterName>"
        f"<ParameterValue>{result}</ParameterValue></JobParameter></Results></JobResponse></content></entry>"
    )


def route_netboot_target(router, *, extra_target=False):
    partition = live_fixture("rest-lpar-entry")
    target_xml = (
        partition["body"]
        .replace(partition["path"].split("/")[-1], LPAR.upper())
        .strip()
    )
    if extra_target:
        target_xml = f'<feed xmlns="{ATOM_NS}">{target_xml}{target_xml}</feed>'
    target = f"/rest/api/uom/LogicalPartition/{LPAR}"
    router.get(target).mock(return_value=httpx.Response(200, text=target_xml))
    profile = f'<entry xmlns="{ATOM_NS}"><id>{PROFILE}</id><content><LogicalPartitionProfile/></content></entry>'
    router.get(f"{target}/LogicalPartitionProfile").mock(
        return_value=httpx.Response(200, text=profile)
    )
    for kind in (
        "VirtualSCSIClientAdapter",
        "VirtualFibreChannelClientAdapter",
        "ClientNetworkAdapter",
    ):
        router.get(f"{target}/{kind}").mock(return_value=httpx.Response(204))
    return target


@pytest.mark.asyncio
async def test_netboot_from_profile_discovery_through_poweron_http(mock_hmc):
    target = route_netboot_target(mock_hmc)
    discovery = mock_hmc.put(target + "/do/GetNetworkBootDevices").mock(
        return_value=httpx.Response(200, text=discovery_entry())
    )
    poll = mock_hmc.get("/rest/api/uom/jobs/discovery-1").mock(
        return_value=httpx.Response(200, text=discovery_entry())
    )
    power_on = mock_hmc.put(target + "/do/PowerOn").mock(
        return_value=httpx.Response(200, text=JOB_ENTRY)
    )
    async with HMCClient(make_config(netboot_server_allowlist=SERVER)) as hmc:
        result = await run_boot(hmc)
    assert discovery.call_count == poll.call_count == power_on.call_count == 1
    request = discovery.calls.last.request
    assert request.headers["Accept"] == "*/*"
    assert "X-HMC-Schema-Version" not in request.headers
    assert PROFILE in request.content.decode()
    request = power_on.calls.last.request
    assert request.headers["X-HMC-Schema-Version"] == "V1_2_0"
    assert request.content.decode() == power_on_lpar_job(
        PowerOnActivation(
            partition_profile_uuid=PROFILE,
            operation_type="netboot",
            netboot=Netboot(**NETWORK),
        ),
        slot_physical_location_code="TEST-C4",
    )
    assert result.job["Resource"]["JobID"] == "1787837921266"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "message"),
    [
        ("partition", "entry"),
        ("submission", "JobResponse"),
        ("poll", "entry"),
        ("intermediate", "JobID differs"),
        ("echo", "TargetUuid"),
    ],
)
async def test_refused_transport_identity_never_powers_on(mock_hmc, stage, message):
    target = route_netboot_target(mock_hmc, extra_target=stage == "partition")
    entry = discovery_entry()
    submitted = (
        entry.replace("</JobResponse>", "</JobResponse><JobResponse/>")
        if stage == "submission"
        else entry
    )
    discovery = mock_hmc.put(target + "/do/GetNetworkBootDevices").mock(
        return_value=httpx.Response(200, text=submitted)
    )
    bad = {
        "poll": f'<feed xmlns="{ATOM_NS}">{entry}{entry}</feed>',
        "intermediate": entry.replace("discovery-1", "other").replace(
            "COMPLETED_OK", "RUNNING"
        ),
        "echo": entry.replace(
            "<Status>", f"<TargetUuid>{PROFILE}</TargetUuid><Status>"
        ),
    }.get(stage, entry)
    poll = mock_hmc.get("/rest/api/uom/jobs/discovery-1").mock(
        side_effect=[httpx.Response(200, text=bad), httpx.Response(200, text=entry)]
    )
    power_on = mock_hmc.put(target + "/do/PowerOn").mock(
        return_value=httpx.Response(200, text=JOB_ENTRY)
    )
    async with HMCClient(make_config(netboot_server_allowlist=SERVER)) as hmc:
        with pytest.raises(HMCError, match=message):
            await run_boot(hmc)
    assert discovery.call_count == int(stage != "partition")
    assert poll.call_count == int(stage in {"poll", "intermediate", "echo"})
    assert power_on.call_count == 0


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


def _st77_power_response():
    request = ET.fromstring(
        power_on_lpar_job(
            PowerOnActivation(
                partition_profile_uuid=PROFILE,
                operation_type="netboot",
                netboot=Netboot(**NETWORK),
            ),
            slot_physical_location_code="TEST-C4",
        )
    )
    entry = ET.fromstring(
        JOB_ENTRY.replace("00000001-ABCD-4EF0-8ABC-000000000001", LPAR.upper())
    )
    instance = entry.find(".//{*}JobRequestInstance")
    instance[:] = list(request)
    # A live netboot PowerOn echoes OperationName "PowerOn2", not the submitted name.
    operation = instance.find(".//{*}OperationName")
    assert operation.text == "PowerOn"
    operation.text = "PowerOn2"
    return ET.tostring(entry, encoding="unicode")


def _st77_failed_terminal(entry):
    failed = entry.replace("NOT_STARTED", "FAILED_BEFORE_COMPLETION")
    tag = re.search(r"</([\w-]+:)?Results>", failed)
    assert tag, "fixture lacks a Results element"
    ns = tag[1] or ""
    error = (
        f"<{ns}JobParameter><{ns}ParameterName>ErrorData</{ns}ParameterName>"
        f"<{ns}ParameterValue>REST0293 Error while trying to retrieve Network "
        "Adapters: \nlpar_netboot: cannot connect to lpar-R1"
        f"</{ns}ParameterValue></{ns}JobParameter>"
    )
    return failed[: tag.start()] + error + failed[tag.start() :]


def _st77_http(arm, mock_hmc, directory, events, fault):
    target = route_netboot_target(mock_hmc)
    completed = discovery_entry()
    if fault == "bad-mac":
        completed = completed.replace("020000000010", "020000000011")
    discover = mock_hmc.put(target + "/do/GetNetworkBootDevices").mock(
        return_value=httpx.Response(200, text=discovery_entry())
    )
    poll = mock_hmc.get("/rest/api/uom/jobs/discovery-1").mock(
        return_value=httpx.Response(200, text=completed)
    )
    directed_id = "1787837921266"
    matching = _st77_power_response()
    response = JOB_ENTRY if fault == "captured-receipt" else matching
    if fault == "alias":
        response = response.replace("/jobs/" + directed_id, "/jobs/another")
    if fault == "same-id":
        response = response.replace(directed_id, "discovery-1")
    if fault == "missing-id":
        response = response.replace(f">{directed_id}<", "><")

    def power(request):
        events.append("PUT")
        assert (directory / arm.netboot_handoff.ACCEPTED).exists()
        assert events[-2] == "directed submission intent"
        if fault == "cancel-after":
            raise asyncio.CancelledError
        if fault == "uncertain":
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, text=response)

    put = mock_hmc.put(target + "/do/PowerOn").mock(side_effect=power)
    final = matching.replace("NOT_STARTED", "COMPLETED_OK")
    if fault == "console-conflict":
        final = _st77_failed_terminal(matching)
    if fault == "sibling-poll":
        final = final.replace(f">{directed_id}<", ">different<")
    if fault == "url-poll":
        final = final.replace(
            f"LogicalPartition/{LPAR.upper()}/do", f"LogicalPartition/{PROFILE}/do"
        )
    if fault == "operation-poll":
        final = final.replace(">PowerOn2<", ">PowerOff<")
    if fault == "submitted-operation-poll":
        final = final.replace(">PowerOn2<", ">PowerOn<")
    if fault == "type-poll":
        final = final.replace(">netboot<", ">activate<")
    if fault == "sms-poll":
        final = final.replace(">OperationType<", ">bootmode<").replace(
            ">netboot<", ">sms<"
        )
    terminal = mock_hmc.get("/rest/api/uom/jobs/" + directed_id).mock(
        return_value=httpx.Response(200, text=final)
    )
    return discover, poll, put, terminal, directed_id


def _st77_fixture(arm, cfg, fixture_path, *, server=SERVER, profile=None):
    fixture = arm.Fixture.model_validate(
        {
            "commit": "a" * 40,
            "tree": "b" * 40,
            "host": cfg.host,
            "partition": LPAR,
            "profile_uuid": profile or PROFILE,
            "system": "00000000-1111-4111-8111-000000000001",
            "vios": "33333333-3333-4333-8333-333333333333",
            "vios_name": "vios",
            "profile_name": "test",
            "disk": "disk",
            "mapping_id": "mapping",
            "nic_slot": 2,
            "scsi_slot": 3,
            "vlan": 1,
            "netboot": Netboot(**(NETWORK | {"server_ip_address": server})),
            "initial_assignment": "fedora",
            "release_selection": "centos_9le_stream",
            "interactive_install": True,
            "first_use_attested": True,
            "exclusive_custody_attested": True,
            "interface": "net0",
        }
    )
    arm.private_files.write(
        str(fixture_path), fixture.model_dump(mode="json"), fresh=True
    )
    return fixture


def _st77_inventory_and_operator(
    arm, monkeypatch, fixture, directory, events, routes, fault
):
    import json

    discover, poll, put, _, _ = routes
    monkeypatch.setattr(
        arm.private_files, "validate_deployed_candidate", lambda _: None
    )
    count = 0
    clients = []
    booting = {"starting-readiness": ["starting", "open firmware"]}.get(fault, [])

    async def power_state(call, f):
        if fault == "stuck-firmware":
            clients[-1].readiness.reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
            return "open firmware"
        return booting.pop(0) if booting else "running"

    monkeypatch.setattr(arm, "_power_state", power_state)
    monkeypatch.setattr(arm, "_READINESS_POLL_SECONDS", 0)
    if fault == "slow-post-switch":
        real_timeout = asyncio.timeout
        calls = 0

        def shorten_post_switch(delay):
            nonlocal calls
            if delay == 60:
                calls += 1
                if calls == 2:
                    delay = 0
            return real_timeout(delay)

        monkeypatch.setattr(asyncio, "timeout", shorten_post_switch)

    async def baseline(*args, required_state="not activated"):
        nonlocal count
        count += 1
        clients.append(args[0])
        if required_state == "running":
            assert not booting
        if fault == "slow-readiness" and count == 4:
            client = args[0]
            assert client.readiness.when() == client.terminal_time + 60
            client.readiness.reschedule(asyncio.get_running_loop().time())
            await asyncio.sleep(0)
        if fault == "slow-post-switch" and count == 3:
            await asyncio.sleep(0)
        if fault == "session-expired" and count == 3:
            raise OSError("expired session")
        observed = {"state": required_state, "nic": "fixture"}
        if (fault, count) in {
            ("drift", 2),
            ("post-switch-drift", 3),
            ("running-drift", 4),
        }:
            observed["nic"] = "changed"
        if fault == "respelled":
            observed["nic"] = PROFILE if count == 1 else PROFILE.upper()
        return {
            "fixture": fixture.model_dump(mode="json"),
            "firmware": [10, 3, 1],
            "observed": observed,
        }

    async def operator(_):
        assert (
            not put.called
            and poll.call_count == discover.call_count == 1
            and "console open" not in events
        )
        request = arm.private_files.read(str(directory / arm.netboot_handoff.REQUEST))
        assert request["slot_location"] == "TEST-C4"
        if fault == "cancel-before":
            raise asyncio.CancelledError
        if fault == "unconfirmed":
            raise TimeoutError("operator did not reply")
        arm.netboot_handoff.publish_confirmation(
            directory,
            json.dumps(
                {
                    "challenge": request["challenge"],
                    "effective_assignment": True,
                    "stage2_url": "http://source.example/tree",
                }
            ).encode(),
        )

    nics = {"respelled": PROFILE.upper(), "discovery-drift": "changed"}
    observed = {"state": "not activated", "nic": nics.get(fault, "fixture")}
    monkeypatch.setattr(arm, "_baseline", baseline)
    monkeypatch.setattr(arm, "_inventory", AsyncMock(return_value=observed))
    monkeypatch.setattr(arm.netboot_handoff, "sleep", operator)
    monkeypatch.setattr(arm, "_console_names", AsyncMock(return_value=("sys", "lpar")))
    monkeypatch.setattr(
        arm.netboot_jobs.ObservedClient,
        "list_logical_partitions",
        AsyncMock(return_value=[{"UUID": LPAR}]),
    )
    monkeypatch.setattr(
        arm.netboot_jobs.ObservedClient,
        "get_quick_property",
        AsyncMock(return_value="running"),
    )
    if fault == "wrong-location":
        monkeypatch.setattr(
            "hmcpctl.operations.lpar.netboot._matching_location", lambda *_: "OTHER-C4"
        )


def _st77_passive_console(monkeypatch, events, routes, fault):
    from hmcpctl.ssh import console

    _, _, put, terminal, _ = routes
    if fault == "ack-timeout":
        real_wait = asyncio.wait

        async def short_wait(tasks, *, timeout, return_when):
            assert timeout == 45
            return await real_wait(tasks, timeout=0.005, return_when=return_when)

        monkeypatch.setattr(asyncio, "wait", short_wait)

    class Session:
        _state = "open"
        released = fault not in {"release-unproven", "cancel-capture"}
        reads = 0

        async def __aenter__(self):
            events.append("console open")
            assert (
                terminal.call_count == put.call_count == 1
                and "running fixture" in events
            )
            if fault == "held-console":
                raise console.ConsoleHeldError("held")
            return self

        async def __aexit__(self, *exc):
            if fault == "cancel-capture-close":
                raise OSError("simulated failed release")

        async def read(self):
            self.reads += 1
            if fault == "ack-timeout":
                await asyncio.Future()
            if fault == "no-ack":
                return b""
            if (
                fault
                in {"cancel-capture", "cancel-capture-write", "cancel-capture-close"}
                and self.reads == 2
            ):
                await asyncio.Future()
            if self.reads > 1:
                return b""
            cmd = b"[    0.001000] Kernel command line: BOOT_IMAGE=020000000010/ppc/ppc64/vmlinuz ifname=net0:02:00:00:00:00:10 ip=192.0.2.20::192.0.2.1:255.255.255.0:node.example:net0:none inst.stage2=http://source.example/tree\n"
            marker = b"Welcome to CentOS Stream 9 dracut-099.el9 (Initramfs)!\n"
            if fault == "wrong-image":
                marker = marker.replace(b"CentOS Stream 9", b"Fedora 42")
            if fault == "late-console":
                return b" Open Completed. \r\n" + marker
            if fault == "installed-boot":
                return b" Open Completed. \r\nWelcome to \x1b[0;31mCentOS Stream 9\x1b[0m!\r\r\n"
            if fault in {"late-installer", "tampered-guest-grade"}:
                return (
                    b" Open Completed. \r\n"
                    b"Welcome to \x1b[0;31mCentOS Stream 9\x1b[0m!\r\r\n"
                    b"\x1b[?7727hanaconda 34.99.1-1.el9 for CentOS Stream 9 started.\r\n"
                )
            return (
                b"stale output\n Open Completed. \r\n[    0.000000] Linux version 5.14.el9.ppc64le (builder)\n"
                + cmd
                + marker
            )

    monkeypatch.setattr(console, "ConsoleSession", lambda *_: Session())


def _st77_state(arm, cfg, fixture_path, events, fault):
    rows = []
    from live_test.config import LiveTestConfig
    from live_test.runner import RunState

    state = RunState(
        config=LiveTestConfig(netboot_fixture=str(fixture_path)),
        group=arm.GROUP,
        hmc_config=cfg,
        results=rows,
    )
    actual_record = state.record

    def record(subtask, tool, status, data, *args, **kwargs):
        events.append(tool)
        actual_record(subtask, tool, status, data, *args, **kwargs)
        if (
            fault in {"cancel-capture", "cancel-capture-write", "cancel-capture-close"}
            and tool == "passive console ready"
        ):
            asyncio.current_task().cancel()

    def checkpoint():
        if rows and fault == "checkpoint:" + rows[-1]["tool"]:
            rows.pop()
            raise OSError("injected private checkpoint failure")

    state.record = record
    state.checkpoint = checkpoint
    state.call = AsyncMock()
    return state


def _assert_st77_delegations(arm, fixture, events, routes, fault):
    discover, _, put, _, _ = routes
    assert discover.call_count <= 1 and put.call_count <= 1
    idx = arm.netboot_jobs.PHASES.index("directed submission intent")
    early = (
        fault
        in {
            "bad-mac",
            "wrong-location",
            "drift",
            "discovery-drift",
            "unconfirmed",
            "cancel-before",
            "session-expired",
            "post-switch-drift",
            "slow-post-switch",
        }
        or fault.removeprefix("checkpoint:") in arm.netboot_jobs.PHASES[: idx + 1]
    )
    assert events.count("PUT") == (0 if early else 1)
    if fault != "cancel-after":
        assert put.call_count == events.count("PUT")
    if put.called:
        assert put.calls.last.request.content.decode() == power_on_lpar_job(
            PowerOnActivation(
                partition_profile_uuid=PROFILE,
                operation_type="netboot",
                netboot=fixture.netboot,
            ),
            slot_physical_location_code="TEST-C4",
        )
    if early or fault in {
        "uncertain",
        "cancel-after",
        "captured-receipt",
        "url-poll",
        "operation-poll",
        "submitted-operation-poll",
        "type-poll",
        "sms-poll",
        "sibling-poll",
        "alias",
        "same-id",
        "missing-id",
        "running-drift",
        "slow-readiness",
        "stuck-firmware",
        "console-conflict",
        "checkpoint:directed receipt",
        "checkpoint:directed terminal",
        "checkpoint:running fixture",
        "checkpoint:console open intent",
    }:
        assert "console open" not in events


def _assert_st77_recovery(arm, cfg, fixture, directory, rows, directed_id, fault):
    passed = fault in {
        "",
        "respelled",
        "late-console",
        "late-installer",
        "starting-readiness",
        "restoration-outstanding",
        "unchanged-after-acceptance",
        "tampered-handoff",
        "tampered-terminal",
        "tampered-witness",
        "tampered-capture",
        "tampered-guest-grade",
        "recovery-target",
    }
    if not fault.startswith("cancel-"):
        witness_row = rows[-1]
        assert (witness_row["tool"], witness_row["status"]) == (
            arm.WITNESS,
            "PASS" if passed else "FAIL",
        )
    if fault == "release-unproven":
        assert (
            next(r for r in rows if r["tool"] == "guest network kernel and image")[
                "data"
            ]["guest_result"]
            == "verified"
        )
    baseline_doc = rows[0]["data"]
    if fault != "restoration-outstanding":
        arm.private_files.write(
            str(directory / "switch-restoration.json"),
            {
                "attempt": baseline_doc["attempt"],
                "baseline_sha256": arm.netboot_jobs.binding(baseline_doc),
                "assignment": "unchanged"
                if fault
                in {
                    "unchanged-after-acceptance",
                    "tampered-handoff",
                    "checkpoint:switch accepted",
                }
                else "restored",
            },
            fresh=True,
        )
    if fault == "tampered-handoff":
        (directory / arm.netboot_handoff.ACCEPTED).write_bytes(b"{}")
    if fault == "tampered-terminal":
        next(r for r in rows if r["tool"] == "directed terminal")["data"][
            "handoff_sha256"
        ] = "f" * 64
    if fault == "tampered-capture":
        (directory / "passive-console.json").write_text("{}")
    if fault == "tampered-guest-grade":
        # A run recorded before the installer-only grade held this capture as `missing`.
        guest = next(r for r in rows if r["tool"] == "guest network kernel and image")
        guest["data"]["guest_result"] = "missing"
    if fault == "tampered-witness":
        rows[-3], rows[-2] = rows[-2], rows[-3]
    facts = arm.recovery_input(
        {
            "results": rows,
            "hmc": arm.hmc_identity(cfg),
            "run": {"tested_commit": fixture.commit},
        },
        directory,
    )
    assert facts.witnessed == (passed and not fault.startswith("tampered"))
    if fault == "tampered-guest-grade":
        assert facts.guest_result == "unobserved" and "directed" in facts.receipts
        assert "contradictory" in facts.error
    if fault == "tampered-handoff":
        assert facts.receipts == {"discovery": ("discovery-1", "COMPLETED_OK")}
        assert facts.restoration == "outstanding"
    if fault == "captured-receipt":
        assert "directed" not in facts.receipts
    if fault in {
        "url-poll",
        "operation-poll",
        "submitted-operation-poll",
        "type-poll",
        "sms-poll",
    }:
        assert facts.receipts["directed"] == (directed_id, None)
    if fault == "checkpoint:switch accepted":
        assert facts.restoration == "outstanding"
    if fault == "tampered-terminal":
        assert facts.receipts["directed"] == (directed_id, None)
    if fault in {"uncertain", "cancel-after"}:
        assert facts.directed_intent and "directed" not in facts.receipts
    if fault == "release-unproven":
        assert facts.guest_result == "verified" and facts.console_release == "unproven"
    if fault in {"ack-timeout", "no-ack", "checkpoint:passive console ready"}:
        assert (
            facts.console_release == "verified" and facts.guest_result == "unobserved"
        )
    late_grades = {
        "wrong-image": "mismatch",
        "late-console": "initramfs-only",
        "late-installer": "installer-only",
        "installed-boot": "missing",
    }
    if fault in late_grades:
        assert facts.guest_result == late_grades[fault]
        assert facts.console_release == "verified"
    if fault in {"late-console", "late-installer"}:
        guest = next(r for r in rows if r["tool"] == "guest network kernel and image")
        assert guest["data"]["package_source_verified"] is False
    if fault == "console-conflict":
        assert rows[-1]["data"] == arm.netboot_jobs.CONSOLE_CONFLICT
        assert "lpar-R1" not in str(rows)
    if passed:
        assert facts.restoration == (
            "outstanding"
            if fault
            in {
                "restoration-outstanding",
                "unchanged-after-acceptance",
                "tampered-handoff",
            }
            else "restored"
        )

    return facts


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "respelled",
        "alias",
        "same-id",
        "missing-id",
        "post-switch-drift",
        "drift",
        "discovery-drift",
        "bad-mac",
        "captured-receipt",
        "url-poll",
        "operation-poll",
        "submitted-operation-poll",
        "type-poll",
        "sms-poll",
        "sibling-poll",
        "wrong-location",
        "held-console",
        "release-unproven",
        "wrong-image",
        "late-console",
        "late-installer",
        "installed-boot",
        "starting-readiness",
        "stuck-firmware",
        "console-conflict",
        "uncertain",
        "cancel-before",
        "cancel-after",
        "unconfirmed",
        "no-ack",
        "ack-timeout",
        "slow-post-switch",
        "cancel-capture",
        "cancel-capture-write",
        "cancel-capture-close",
        "session-expired",
        "running-drift",
        "slow-readiness",
        "restoration-outstanding",
        "unchanged-after-acceptance",
        "tampered-handoff",
        "tampered-terminal",
        "tampered-witness",
        "tampered-capture",
        "tampered-guest-grade",
        "recovery-target",
        *(
            "checkpoint:" + stage
            for stage in (
                "discovery intent",
                "discovery receipt",
                "discovery terminal",
                "post-discovery fixture",
                "switch invitation intent",
                "switch accepted",
                "post-switch fixture",
                "directed submission intent",
                "directed receipt",
                "directed terminal",
                "running fixture",
                "console open intent",
                "passive console ready",
                "guest network kernel and image",
            )
        ),
    ],
)
async def test_st77_real_product_sequence(
    mock_hmc, monkeypatch, tmp_path, fault, capsys
):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    from live_test.arms import product_netboot as arm

    directory = tmp_path.resolve()
    fixture_path = directory / "fixture.json"
    events = []
    cfg = make_config(netboot_server_allowlist=SERVER)
    saved_profile = PROFILE
    if fault == "respelled":
        # The HMC's spelling; the fixture file holds the other letter case.
        spelled = PROFILE.replace("00000000", "abcdef00", 1)
        monkeypatch.setattr(sys.modules[__name__], "PROFILE", spelled)
        saved_profile = spelled.upper()
    fixture = _st77_fixture(arm, cfg, fixture_path, profile=saved_profile)
    routes = _st77_http(arm, mock_hmc, directory, events, fault)
    _st77_inventory_and_operator(
        arm, monkeypatch, fixture, directory, events, routes, fault
    )
    _st77_passive_console(monkeypatch, events, routes, fault)
    state = _st77_state(arm, cfg, fixture_path, events, fault)
    if fault == "cancel-capture-write":
        real_write = arm.private_files.write

        def refuse_evidence(path, value, **options):
            if str(path).endswith("passive-console.json") and not options.get("fresh"):
                raise OSError("private capture checkpoint unavailable")
            return real_write(path, value, **options)

        monkeypatch.setattr(arm.private_files, "write", refuse_evidence)
    if fault.startswith("cancel-"):
        with pytest.raises(asyncio.CancelledError):
            await arm.exercise_product_netboot(None, state)
    else:
        await arm.exercise_product_netboot(None, state)
    _assert_st77_delegations(arm, fixture, events, routes, fault)
    if (
        state.results[-1]["tool"] == arm.WITNESS
        and state.results[-1]["status"] == "PASS"
    ):
        assert len(state.observations) == 1
        (proof,) = state.observations
        assert proof["operation"] == "lpar.power_on"
        assert proof["observation"]["assertions"] == ["network-boot-started"]
    else:
        assert not state.observations
    facts = _assert_st77_recovery(
        arm, cfg, fixture, directory, state.results, routes[-1], fault
    )
    if fault == "console-conflict":
        assert arm.netboot_jobs.CONSOLE_CONFLICT in capsys.readouterr().out.splitlines()
    if fault == "tampered-handoff":
        output = capsys.readouterr().out
        assert "directed submission uncertain" in output
        assert "console release: unproven" in output
        assert facts.directed_intent and facts.guest_result == "unobserved"
    monkeypatch.setattr(arm, "HMCConfig", lambda: cfg)
    expected_power = (
        "running"
        if facts.directed_intent and fault != "tampered-handoff"
        else "not activated"
    )
    monkeypatch.setattr(
        arm,
        "_inventory",
        AsyncMock(return_value={**facts.before, "state": expected_power}),
    )

    async def read_job(tool, *, job_id):
        assert tool == "hmc_get_job"
        if fault == "tampered-handoff":
            assert job_id == "discovery-1"
        if job_id == routes[-1]:
            response = _st77_power_response().replace("NOT_STARTED", "COMPLETED_OK")
            if fault == "console-conflict":
                response = _st77_failed_terminal(_st77_power_response())
            if fault == "recovery-target":
                response = response.replace(f">{LPAR.upper()}<", f">{PROFILE}<")
            return "PASS", {
                "found": True,
                "job": parse_atom_entry(ET.fromstring(response)),
            }
        return "PASS", {
            "found": True,
            "job": {"Resource": {"JobID": job_id, "Status": "COMPLETED_OK"}},
        }

    if fault == "respelled":
        assert PROFILE in routes[0].calls.last.request.content.decode()
        assert facts.fixture.profile_uuid == saved_profile
    if fault and fault not in {
        "respelled",
        "late-console",
        "late-installer",
        "starting-readiness",
    }:
        message = (
            "current job unreadable or contradictory"
            if fault == "recovery-target"
            else None
        )
        with pytest.raises(arm.StateUnreadable, match=message):
            await arm.recover(read_job, facts)
    else:
        assert await arm.recover(read_job, facts) == []
    if fault == "console-conflict":
        output = capsys.readouterr().out
        assert arm.netboot_jobs.CONSOLE_CONFLICT in output.splitlines()
        assert "lpar-R1" not in output


def test_st77_guest_expectations_accept_the_boot_servers_mac_case(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    from live_test.arms import netboot_guest
    from live_test.arms import product_netboot as arm

    fixture = SimpleNamespace(
        netboot=SimpleNamespace(**{**NETWORK, "adapter_mac": "0A:BC:DE:F0:00:10"}),
        interface="net0",
    )
    assignment = SimpleNamespace(stage2_url="http://source.example/tree", repo_url=None)
    console = (
        b"[    0.000000] Linux version 5.14.el9.ppc64le (builder)\n"
        b"[    0.001000] Kernel command line: BOOT_IMAGE=0ABCDEF00010/ppc/ppc64/vmlinuz"
        b" ifname=net0:0A:BC:DE:F0:00:10"
        b" ip=192.0.2.20::192.0.2.1:255.255.255.0:node.example:net0:none"
        b" inst.stage2=http://source.example/tree\n"
        b"Welcome to CentOS Stream 9 dracut-099.el9 (Initramfs)!\n"
    )
    expected = arm._guest_expectations(fixture, assignment)
    assert netboot_guest.guest_result(console, expected) == "verified"


def _disrupt_interruption(arm, directory, rows, fault):
    request_path = directory / arm.netboot_handoff.REQUEST
    request = arm.private_files.read(str(request_path))
    if fault != "timeout-only":
        note = {
            "attempt": request["attempt"],
            "baseline_sha256": request["baseline_sha256"],
            "assignment": "outstanding",
        }
        if fault == "wrong-attempt":
            note["attempt"] = "other"
        arm.private_files.write(
            str(directory / "switch-restoration.json"), note, fresh=True
        )
    if fault == "hidden-receipt":
        rows[1]["data"]["job_id"] = "unaccounted"
    if fault == "corrupt-pending":
        arm.private_files.write(str(directory / "passive-console.json"), {"pending": 1})
    if fault == "bad-confirmation":
        rows[-1]["data"] = "Netboot incomplete (possibly submitted)"
    if fault == "contradiction":
        rows[3]["data"]["job_id"] = "other"
    if fault == "after-failure":
        rows.append({**rows[1], "tool": "directed submission intent"})
    if fault == "missing-challenge":
        del request["challenge"]
        arm.private_files.write(str(request_path), request)
    if fault == "different-receipt":
        arm.private_files.write(
            str(directory / "fixture.json.attempt"), {"attempt": "other"}
        )
    if fault == "contradictory-note":
        rows[-1]["note"] = "switch accepted"
    if fault == "missing-invitation":
        request_path.unlink()
    if fault == "different-location":
        arm.private_files.write(
            str(request_path), {**request, "slot_location": "other"}
        )
    if fault == "unreadable":
        request_path.chmod(0o644)
    if fault == "response":
        (directory / f"switch-response-{request['challenge']}.json").touch()
    if fault == "acceptance":
        (directory / arm.netboot_handoff.ACCEPTED).symlink_to(directory / "lost")
    if fault == "capture":
        arm.private_files.write(
            str(directory / "passive-console.json"), {"raw_base64": ""}
        )
    if fault == "lost-binding":
        (directory / "fixture.json.attempt").unlink()
    if fault == "wrong-fixture":
        fixture_path = directory / "fixture.json"
        raw = arm.private_files.read(str(fixture_path))
        arm.private_files.write(str(fixture_path), {**raw, "disk": "different"})
    if fault == "custody":
        directory.chmod(0o755)


def _interrupted_report(arm, directory, document, fault):
    import json

    from live_test import st42_history

    report = directory / "results.json"
    if fault == "custody":
        return document
    arm.private_files.write(str(report), document, fresh=True)
    if fault == "duplicate-report":
        intent = {"tool": "directed submission intent", "subtask": 77}
        report.write_text(
            '{"results":' + json.dumps([intent]) + "," + report.read_text()[1:]
        )
    if fault == "observations":
        arm.private_files.write(
            str(directory / "results-observations.json"),
            {"scenario": "st77-product-netboot", "result": "passed"},
            fresh=True,
        )
    if fault == "unreadable-observations":
        (directory / "results-observations.json").symlink_to(directory / "missing")
    return st42_history.read_result(report)


def _interruption_reader(arm, fault):
    from dataclasses import asdict

    async def read(tool, *, job_id):
        assert tool == "hmc_get_job" and job_id == "discovery-1"
        if fault == "reaped":
            return "PASS", {"found": False, "job": None}
        if fault == "unreadable-job":
            raise OSError("private")
        job = result_job(DEVICE)
        if fault == "changed-slot":
            job = result_job(DEVICE.replace("TEST-C4", "other"))
        if fault == "missing-device":
            del job["Resource"]["Results"]
        if fault == "mismatched-mac":
            job = result_job(DEVICE.replace("020000000010", "020000000011"))
        if fault == "wrong-target":
            job["Resource"]["TargetUuid"] = PROFILE
        if fault == "wrong-profile":
            job["Resource"]["JobRequestInstance"] = {
                "JobParameters": {
                    "JobParameter": {
                        "ParameterName": "LogicalPartitionProfileUUID",
                        "ParameterValue": LPAR,
                    }
                }
            }

        result = asdict(arm.job_outcome(job_id, job))
        if fault == "wrong-link":
            result["job_href"] = "/rest/api/uom/jobs/other"
        if fault == "missing-job":
            del result["job_id"]
        if fault == "disagreeing-status":
            result["status"] = "RUNNING"
        return "PASS", result

    return read


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "overlapping-service",
        "timeout-only",
        "wrong-attempt",
        "hidden-receipt",
        "duplicate-report",
        "observations",
        "unreadable-observations",
        "corrupt-pending",
        "bad-confirmation",
        "disagreeing-status",
        "wrong-profile",
        "wrong-link",
        "wrong-fixture",
        "missing-job",
        "contradictory-note",
        "missing-challenge",
        "partial",
        "different-receipt",
        "mismatched-mac",
        "missing-mac",
        "first-use",
        "custody-attestation",
        "contradiction",
        "after-failure",
        "missing-invitation",
        "different-location",
        "unreadable",
        "response",
        "acceptance",
        "capture",
        "lost-binding",
        "custody",
        "checkpoint:switch accepted",
        "post-switch-drift",
        "uncertain",
        "reaped",
        "drifted",
        "missing-device",
        "changed-slot",
        "wrong-target",
        "unreadable-job",
    ],
)
async def test_st77_interruption(mock_hmc, monkeypatch, tmp_path, fault):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).parents[2] / "scripts"))
    from live_test.arms import product_netboot as arm

    directory = tmp_path.resolve() / "original"
    directory.mkdir(mode=0o700)
    path = directory / "fixture.json"
    review = fault in {"", "overlapping-service"}
    server = "192.0.2.11" if review else SERVER
    cfg = make_config(netboot_server_allowlist=server)
    fixture = _st77_fixture(arm, cfg, path, server=server)
    if review:
        path.write_bytes(path.read_bytes().ljust(8193, b" "))
    failure = (
        fault
        if fault in {"checkpoint:switch accepted", "post-switch-drift", "uncertain"}
        else "unconfirmed"
    )
    events = []
    routes = _st77_http(arm, mock_hmc, directory, events, failure)
    _st77_inventory_and_operator(
        arm, monkeypatch, fixture, directory, events, routes, failure
    )
    state = _st77_state(arm, cfg, path, events, failure)
    await arm.exercise_product_netboot(None, state)
    rows = state.results
    assert rows[-1]["status"] == "FAIL" and not state.observations
    _disrupt_interruption(arm, directory, rows, fault)
    document = {
        "results": rows,
        "config": {"netboot_fixture": str(path)},
        "hmc": arm.hmc_identity(cfg),
        "run": {
            "tested_commit": fixture.commit,
            "group": arm.GROUP,
            "subtasks": [77],
            "tree_clean": True,
            "partial": fault == "partial",
        },
    }
    if fault in {"missing-mac", "first-use", "custody-attestation"}:
        original = rows[0]["data"]["fixture"]
        if fault == "missing-mac":
            del original["netboot"]["adapter_mac"]
        else:
            original[
                "first_use_attested"
                if fault == "first-use"
                else "exclusive_custody_attested"
            ] = False
        with pytest.raises(ValueError, match="Invalid private ST77 fixture"):
            arm.recovery_input(document, directory)
        return
    document = _interrupted_report(arm, directory, document, fault)
    facts = arm.recovery_input(document, directory)
    assert "discovery" in facts.receipts
    monkeypatch.setattr(arm, "HMCConfig", lambda: cfg)
    if fault == "drifted":
        monkeypatch.setattr(
            arm,
            "_inventory",
            AsyncMock(return_value={**facts.before, "nic": "changed"}),
        )

    with pytest.raises(arm.StateUnreadable) as error:
        await arm.recover(_interruption_reader(arm, fault), facts)
    assert not facts.witnessed and facts.restoration == "outstanding"
    message = str(error.value)
    assert "assignment restoration outstanding" in message
    assert "private" not in message and MAC not in message
    if not review:
        assert "stop and reconcile" in message and "operator review" not in message
        return
    _assert_review_gates(message)
    assert not routes[2].called

    # The lab operator verifies who can answer for the reserved MAC, including
    # the old service after it returns. Only the operator can release a new arm.
    responders = {MAC: {SERVER}}
    if fault == "overlapping-service":
        responders[MAC].add(server)
    if server in responders[fixture.netboot.adapter_mac]:
        assert "Stop if the original service can still answer for this MAC" in message
        assert not routes[2].called and not (directory.parent / "replacement").exists()
        return
    assert responders[fixture.netboot.adapter_mac] == {SERVER}
    await _replay_isolated_replacement(arm, mock_hmc, monkeypatch, directory, fixture)
    assert rows[-1]["status"] == "FAIL" and not state.observations
    assert (
        arm.netboot_handoff.restoration_status(
            directory,
            rows[0]["data"]["attempt"],
            arm.netboot_jobs.binding(rows[0]["data"]),
        )
        == "outstanding"
    )


def _assert_review_gates(message):
    assert "operator review" in message and "stop unless" in message
    for gate in (
        "custody",
        "first use",
        "isolation",
        "starting assignment",
        "directed boot",
        "restore path",
        "fresh baseline",
        "authorization",
    ):
        assert gate in message


async def _replay_isolated_replacement(arm, mock_hmc, monkeypatch, original, prior):
    """Rehearse a separately approved, isolated service with its own handoff and restore."""
    directory = original.parent / "replacement"
    directory.mkdir(mode=0o700)
    path = directory / "fixture.json"
    cfg = make_config(netboot_server_allowlist=SERVER)
    fixture = _st77_fixture(arm, cfg, path)
    assert fixture.netboot.server_ip_address != prior.netboot.server_ip_address
    assert fixture.initial_assignment == "fedora"
    assert fixture.exclusive_custody_attested and fixture.first_use_attested
    assert (
        fixture.disk == prior.disk
        and fixture.netboot.adapter_mac == prior.netboot.adapter_mac
    )
    events = []
    mock_hmc.reset()
    routes = _st77_http(arm, mock_hmc, directory, events, "")
    _st77_inventory_and_operator(
        arm, monkeypatch, fixture, directory, events, routes, ""
    )
    _st77_passive_console(monkeypatch, events, routes, "")
    state = _st77_state(arm, cfg, path, events, "")
    await arm.exercise_product_netboot(None, state)
    _assert_st77_delegations(arm, fixture, events, routes, "")
    facts = _assert_st77_recovery(
        arm, cfg, fixture, directory, state.results, routes[-1], ""
    )
    assert facts.witnessed and facts.restoration == "restored"


@pytest.mark.parametrize("value", INVALID_UUIDS + NON_STRING_UUIDS)
def test_uuid_input_invalid_profile(value):
    with pytest.raises(ValueError, match="partition_profile_uuid"):
        PowerOnActivation(
            operation_type="netboot",
            partition_profile_uuid=value,
            netboot=Netboot(**NETWORK),
        )
    with pytest.raises(ValueError, match="profile_uuid must be a UUID"):
        DiscoveryJobIdentity(LPAR, value)


@pytest.mark.parametrize("value", VALID_UUIDS)
def test_uuid_input_profile(value):
    profile = DiscoveryJobIdentity(LPAR, value).profile_uuid
    activation = PowerOnActivation(
        operation_type="netboot",
        partition_profile_uuid=profile,
        netboot=Netboot(**NETWORK),
    )
    xml = power_on_lpar_job(activation, slot_physical_location_code="TEST")
    assert value in [
        node.text for node in ET.fromstring(xml).findall(".//{*}ParameterValue")
    ]
