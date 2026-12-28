"""Static IPv4 network boot contracts, using synthetic partition and network data."""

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
from hmcpctl.xmlutil import ATOM_NS, WEB_NS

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
