"""Installation and power contracts over mocked HMC responses."""

import asyncio
from unittest.mock import Mock
from xml.sax.saxutils import escape

import httpx
import pytest
from conftest import assert_no_mutating_requests, live_fixture, mock_system_summaries
from defusedxml import ElementTree as DET
from lifecycle_fixtures import (
    JOB,
    JOB_URL,
    LPAR,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    PROFILE,
    STAMP,
    SYSTEM,
    VIOS,
    client,
    feed,
    fleet,
    frame_summaries,
)
from resource_uuid_cases import MIXED, NIL

from hmcpctl import _api_submission, api
from hmcpctl.xmlutil import ATOM_NS, WEB_NS

pytestmark = pytest.mark.asyncio
PROFILE_ADAPTERS = (
    "VirtualSCSIClientAdapter",
    "VirtualFibreChannelClientAdapter",
    "ClientNetworkAdapter",
)
MAC = "02:00:00:00:00:10"
SERVER = "192.0.2.10"
NETWORK = {
    "adapter_mac": MAC,
    "ip_address": "192.0.2.20",
    "server_ip_address": SERVER,
    "gateway": "192.0.2.1",
    "subnet_mask": "255.255.255.0",
}
NETBOOT_TARGET = PARTITION.replace(
    "</LogicalPartition>",
    f"<PartitionType>AIX/Linux</PartitionType><PartitionUUID>{LPAR}</PartitionUUID>"
    "</LogicalPartition>",
)
DEVICE = (
    "<NetworkBootDevice><MACAddressValue>020000000010</MACAddressValue>"
    "<LocationCode>TEST-C4</LocationCode></NetworkBootDevice>"
)


@pytest.mark.parametrize("field", ["TargetUuid", "PartitionUUID", "SystemUUID"])
@pytest.mark.parametrize("value", [MIXED, NIL, "invalid"])
async def test_job_binding_requires_valid_identities(mock_hmc, field, value):
    resource = DET.fromstring(
        f'<JobResponse xmlns="{WEB_NS}"><{field}>{value.upper()}</{field}></JobResponse>'
    )
    check = _api_submission.job_binding(
        client(), httpx.URL(PART.replace(LPAR, value) + "/do/PowerOn"), system=value
    )
    if value == "invalid":
        with pytest.raises(ValueError):
            check(None, resource)
    else:
        check(None, resource)
    assert not mock_hmc.calls


@pytest.mark.parametrize(
    "field", ["LogicalPartitionProfile", "LogicalPartitionProfileUUID"]
)
async def test_profile_job_parameters_require_valid_uuid(field):
    def submitted(value):
        return _api_submission.submitted_parameters(
            f'<JobRequest xmlns="{WEB_NS}"><JobParameters><JobParameter>'
            f"<ParameterName>{field}</ParameterName><ParameterValue>{value}</ParameterValue>"
            "</JobParameter></JobParameters></JobRequest>"
        )

    assert submitted(MIXED) == {field: MIXED.lower()}
    with pytest.raises(ValueError):
        submitted("malformed")


def discovery_entry(location="TEST-C4"):
    result = escape(DEVICE.replace("TEST-C4", location))
    return (
        f'<entry xmlns="{ATOM_NS}">'
        f'<content><JobResponse xmlns="{WEB_NS}"><JobID>discovery-1</JobID>'
        "<Status>COMPLETED_OK</Status><Results><JobParameter><ParameterName>result</ParameterName>"
        f"<ParameterValue>{result}</ParameterValue></JobParameter></Results>"
        "</JobResponse></content></entry>"
    )


@pytest.mark.parametrize("conflict", [True, False])
async def test_boot_frame_identity(mock_hmc, monkeypatch, conflict):
    reader = fleet(mock_hmc, monkeypatch)
    summaries = frame_summaries(mock_hmc, conflict)
    post = mock_hmc.post(PART + "?group=Advanced").respond(200)
    xml = PARTITION.replace(
        "</LogicalPartition>",
        "<BootListInformation><PendingBootString>/disk</PendingBootString>"
        "</BootListInformation></LogicalPartition>",
    )
    mock_hmc.get(PART).respond(200, headers={"ETag": "fresh"}, text=xml)
    async with client() as hmc:
        call = api.set_lpar_boot_order(
            hmc, LPAR, ["/disk"], system_name_or_uuid=" frame "
        )
        if conflict:
            with pytest.raises(api.HMCError):
                await call
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            await call
            assert reader.await_args.args[1:] == ("frame", "lpar")
            assert post.call_count == 1
    assert summaries.call_count == 2


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("case", ["ok", "stale", "conflict", "owner", "os"])
async def test_boot(mock_hmc, monkeypatch, raw, case):
    fleet(
        mock_hmc,
        monkeypatch,
        STAMP.replace("agent", "other") if case == "owner" else STAMP,
    )
    path = PART + "?group=Advanced"
    platform = "OS400" if case == "os" else "AIX/Linux"
    before = PARTITION.replace(
        "</LogicalPartition>",
        f"<PartitionType>{platform}</PartitionType><BootListInformation>"
        "<PendingBootString>old</PendingBootString></BootListInformation></LogicalPartition>",
    )
    post = mock_hmc.post(path).respond(412 if case == "conflict" else 200)

    def read(request):
        return httpx.Response(
            200,
            headers={"ETag": "fresh"},
            text=before.replace(">old<", ">/disk /net<")
            if post.called and case != "stale"
            else before,
        )

    mock_hmc.get(PART).mock(side_effect=read)
    async with client() as hmc:

        async def set_order():
            return await api.set_lpar_boot_order(
                hmc,
                LPAR,
                None if raw else ["/disk", "/net"],
                system_name_or_uuid=SYSTEM,
                boot_string="/disk /net" if raw else None,
            )

        if case == "owner" or (raw and case == "os"):
            with pytest.raises(PermissionError if case == "owner" else ValueError):
                await set_order()
            assert not post.called
            return
        if case in ("stale", "conflict"):
            with pytest.raises(
                api.LparUpdateError if case == "conflict" else api.HMCError
            ):
                await set_order()
        else:
            result = await set_order()
            assert result.change_location.current_profile_sync == "Disabled"
    assert post.call_count == 1
    assert post.calls.last.request.headers["If-Match"] == "fresh"
    assert b">/disk /net<" in post.calls.last.request.content


@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff"])
@pytest.mark.parametrize(
    "guard,override", [(False, False), (True, False), (True, True)]
)
async def test_power(mock_hmc, monkeypatch, operation, guard, override):
    reader = fleet(mock_hmc, monkeypatch, STAMP.replace("agent", "other"))
    mock_hmc.get(PART + "/quick/PartitionState").respond(200, text="not activated")
    put = mock_hmc.put(PART + "/do/" + operation).respond(202, text=JOB)
    poll = mock_hmc.get(JOB_URL).respond(
        200, text=JOB.replace("RUNNING", "COMPLETED_OK")
    )
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", guard)
        submit = api.power_on_lpar if operation == "PowerOn" else api.power_off_lpar
        if guard and not override:
            with pytest.raises(PermissionError):
                await submit(hmc, LPAR, system_name_or_uuid=SYSTEM)
            assert not put.called
            return
        result = await submit(
            hmc, LPAR, system_name_or_uuid=SYSTEM, ownership_override=override
        )
        assert (
            result.job == api.JobHandle("J1", JOB_URL) and not result.already_in_state
        )
        assert put.call_count == 1 and not poll.called and not reader.called
        if operation == "PowerOn":
            assert b"LogicalPartitionProfile" not in put.calls.last.request.content
        job = await api.wait_for_job(
            hmc, result.job.job_id, job_href=result.job.job_href
        )
        assert job.status == "COMPLETED_OK" and put.call_count == poll.call_count == 1


@pytest.mark.parametrize("force", [True, False])
async def test_active(mock_hmc, monkeypatch, force):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART + "/quick/PartitionState").respond(200, text="running")
    put = mock_hmc.put(PART + "/do/PowerOn").respond(200, text=JOB)
    async with client() as hmc:
        result = await api.power_on_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, force=force
        )
        assert result.already_in_state is not force
        assert (result.job is None) is not force and put.call_count == int(force)


@pytest.mark.parametrize("body", ["", JOB.replace(">J1<", ">J2<")])
async def test_missing_identity(mock_hmc, monkeypatch, body):
    fleet(mock_hmc, monkeypatch)
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=body)
    async with client() as hmc:
        with pytest.raises(api.HMCOperationError):
            await api.power_off_lpar(hmc, LPAR, system_name_or_uuid=SYSTEM)
    assert put.call_count == 1


async def test_options():
    hmc = client()
    with pytest.raises(ValueError):
        await api.power_off_lpar(hmc, LPAR, operation="dumprestart")
    with pytest.raises(ValueError):
        await api.set_lpar_boot_order(
            hmc, LPAR, ["/disk"], boot_string="other", system_name_or_uuid=SYSTEM
        )


@pytest.mark.parametrize(
    "outcome", ["ok", "denied", "failed", "missing", "cancel", "timeout", "active"]
)
async def test_netboot(mock_hmc, monkeypatch, outcome):
    fleet(mock_hmc, monkeypatch)
    xml = NETBOOT_TARGET
    mock_hmc.get(PART).respond(
        200,
        text=xml.replace("not activated", "running") if outcome == "active" else xml,
    )
    for kind in PROFILE_ADAPTERS:
        mock_hmc.get(f"{PART}/{kind}").respond(204)
    discover = mock_hmc.put(PART + "/do/GetNetworkBootDevices").respond(
        200, text=discovery_entry()
    )
    poll = mock_hmc.get("/rest/api/uom/jobs/discovery-1")
    job = (
        discovery_entry().replace("COMPLETED_OK", "COMPLETED_WITH_ERROR")
        if outcome == "failed"
        else discovery_entry()
    )
    if outcome == "cancel":

        def cancelled(request):
            raise asyncio.CancelledError()

        poll.mock(side_effect=cancelled)
    else:
        poll.respond(
            200,
            text=job.replace("020000000010", "020000000011")
            if outcome == "missing"
            else job,
        )
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(
            hmc.config,
            "netboot_server_allowlist",
            "" if outcome == "denied" else SERVER,
        )
        if outcome == "timeout":
            from hmcpctl.operations.lpar import activation

            monkeypatch.setattr(activation, "DEFAULT_POLLING", api.PollSchedule(0, 5))
            poll.respond(200, text=discovery_entry().replace("COMPLETED_OK", "RUNNING"))
        call = api.power_on_lpar(
            hmc,
            LPAR,
            system_name_or_uuid=SYSTEM,
            force=True,
            activation=api.PowerOnActivation(
                operation_type="netboot",
                partition_profile_uuid=PROFILE,
                netboot=api.Netboot(**NETWORK),
            ),
        )
        if outcome == "ok":
            result = await call
            assert result.job == api.JobHandle("J1", JOB_URL)
            assert put.call_count == poll.call_count == discover.call_count == 1
            assert b"TEST-C4" in put.calls.last.request.content
        else:
            error = (
                asyncio.CancelledError
                if outcome == "cancel"
                else (ValueError if outcome == "denied" else api.HMCError)
            )
            with pytest.raises(error):
                await call
            assert not put.called
            assert discover.called == (outcome not in {"denied", "active"})


@pytest.mark.parametrize(
    "flag, value",
    [
        ("force", "false"),
        ("immediate", "false"),
        ("restart", "false"),
        ("allow_dump_restart", "false"),
    ],
)
async def test_power_intent(flag, value):
    operation = api.power_on_lpar if flag == "force" else api.power_off_lpar
    with pytest.raises(ValueError, match="bool"):
        await operation(client(), LPAR, **{flag: value})


@pytest.mark.parametrize(
    "failure", ["/rest/api/uom/ManagedSystem/quick/All", PARTITIONS]
)
@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff", "mount", "unmount"])
async def test_discovery_expiry_stops_unscoped_mutation(
    mock_hmc, monkeypatch, failure, operation
):
    reader = fleet(mock_hmc, monkeypatch)
    expired = mock_hmc.get(failure).respond(401)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        with pytest.raises(api.HMCError) as caught:
            if operation == "PowerOn":
                await api.power_on_lpar(hmc, LPAR, force=True)
            elif operation == "PowerOff":
                await api.power_off_lpar(hmc, LPAR)
            elif operation == "mount":
                await api.mount_optical_media(hmc, VIOS, LPAR, media_name="seed.iso")
            else:
                await api.unmount_optical_media(hmc, VIOS, LPAR, media_name="seed.iso")
        assert mock_hmc.calls.last.request.url.path == failure
    assert expired.call_count == 1 and caught.value.status_code == 401
    reader.assert_not_awaited()
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("status", [401, 503])
async def test_unscoped_power_with_later_readable_owner(mock_hmc, monkeypatch, status):
    reader = fleet(mock_hmc, monkeypatch)
    mock_system_summaries(
        mock_hmc, (OTHER, "first", "operating"), (SYSTEM, "frame", "operating")
    )
    first = mock_hmc.get(
        f"/rest/api/uom/ManagedSystem/{OTHER}/LogicalPartition"
    ).respond(status)
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        call = api.power_on_lpar(hmc, LPAR, force=True)
        if status == 401:
            with pytest.raises(api.HMCError) as caught:
                await call
            assert caught.value.status_code == 401
            assert mock_hmc.calls.last.request == first.calls.last.request
            reader.assert_not_awaited()
            assert_no_mutating_requests(mock_hmc)
        else:
            result = await call
            assert result.job == api.JobHandle("J1", JOB_URL)
            reader.assert_awaited_once()
            assert put.call_count == 1
    assert first.call_count == 1


@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff"])
@pytest.mark.parametrize(
    "case", ["search", "name", "uuid", "parent", "missing", "unscoped", "scoped"]
)
async def test_power_override_verifies_target_before_audit(
    mock_hmc, monkeypatch, operation, case
):
    reader = fleet(mock_hmc, monkeypatch)
    audit = Mock()
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.audit.record_ownership_override", audit
    )
    scope = SYSTEM if case in {"parent", "scoped"} else None
    renamed = PARTITION.replace(">lpar<", ">other<")
    mock_hmc.get(path__startswith="/rest/api/uom/LogicalPartition/search/").respond(
        200, text=feed(renamed if case == "search" else PARTITION)
    )
    detail = {
        "name": renamed,
        "uuid": PARTITION.replace(LPAR, OTHER),
        "parent": PARTITION.replace(SYSTEM, OTHER),
        "missing": "",
    }.get(case, PARTITION)
    read = mock_hmc.get(PART).respond(200, text=detail)
    mock_hmc.get(PART + "/quick/PartitionState").respond(200, text="not activated")
    put = mock_hmc.put(PART + "/do/" + operation).respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        submit = api.power_on_lpar if operation == "PowerOn" else api.power_off_lpar
        call = submit(hmc, "lpar", system_name_or_uuid=scope, ownership_override=True)
        if case in {"unscoped", "scoped"}:
            result = await call
            assert result.job == api.JobHandle("J1", JOB_URL)
            audit.assert_called_once_with(
                system=scope or "", lpar="lpar", host="hmc.test", agent_id="agent"
            )
            assert put.call_count == read.call_count == 1
        else:
            with pytest.raises(api.HMCError):
                await call
            audit.assert_not_called()
            assert_no_mutating_requests(mock_hmc)
    reader.assert_not_awaited()


@pytest.mark.parametrize("operation", ["PowerOn", "PowerOff"])
async def test_power_override_does_not_walk_fleet(mock_hmc, monkeypatch, operation):
    reader = fleet(mock_hmc, monkeypatch)
    fleet_lookup = mock_hmc.get("/rest/api/uom/ManagedSystem/quick/All").respond(503)
    audit = Mock()
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.audit.record_ownership_override", audit
    )
    mock_hmc.get(PART + "/quick/PartitionState").respond(200, text="not activated")
    put = mock_hmc.put(PART + "/do/" + operation).respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        submit = api.power_on_lpar if operation == "PowerOn" else api.power_off_lpar
        result = await submit(hmc, LPAR, ownership_override=True)
        assert result.job == api.JobHandle("J1", JOB_URL)
    audit.assert_called_once_with(
        system="", lpar="lpar", host="hmc.test", agent_id="agent"
    )
    assert put.call_count == 1 and not reader.called and not fleet_lookup.called


@pytest.mark.parametrize("operation", ["shutdown", "osshutdown", "dumprestart"])
async def test_explicit_restart(mock_hmc, monkeypatch, operation):
    fleet(mock_hmc, monkeypatch)
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    async with client() as hmc:
        if operation == "shutdown":
            with pytest.raises(ValueError, match="dump restart"):
                await api.power_off_lpar(hmc, LPAR, restart=True)
        await api.power_off_lpar(
            hmc,
            LPAR,
            operation=operation,
            immediate=operation == "shutdown",
            restart=operation != "dumprestart",
            allow_dump_restart=operation == "dumprestart",
        )
    assert put.call_count == 1
    assert operation.encode() in put.calls.last.request.content


async def test_power_profile_scope(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:
        with pytest.raises(ValueError, match="Profile"):
            await api.power_on_lpar(
                hmc,
                LPAR,
                force=True,
                system_name_or_uuid=SYSTEM,
                activation=api.PowerOnActivation(partition_profile_uuid=SYSTEM),
            )
    assert not put.called


@pytest.mark.parametrize("expired", PROFILE_ADAPTERS)
@pytest.mark.parametrize("netboot", [False, True])
async def test_profile_adapter_expiry_stops_activation(
    mock_hmc, monkeypatch, expired, netboot
):
    fleet(mock_hmc, monkeypatch)
    if netboot:
        mock_hmc.get(PART).respond(200, text=NETBOOT_TARGET)
    for kind in PROFILE_ADAPTERS:
        mock_hmc.get(f"{PART}/{kind}").respond(401 if kind == expired else 204)
    discover = mock_hmc.put(PART + "/do/GetNetworkBootDevices").respond(503)
    power = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    activation = (
        api.PowerOnActivation(
            operation_type="netboot",
            partition_profile_uuid=PROFILE,
            netboot=api.Netboot(**NETWORK),
        )
        if netboot
        else api.PowerOnActivation(partition_profile_uuid=PROFILE)
    )
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "netboot_server_allowlist", SERVER)
        with pytest.raises(api.HMCError) as caught:
            await api.power_on_lpar(hmc, LPAR, force=True, activation=activation)
    assert caught.value.status_code == 401
    assert not discover.called and not power.called
    assert sum(call.request.method == "PUT" for call in mock_hmc.calls) == 1


async def test_profile_warning_and_unscoped_parent(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART + "/VirtualSCSIClientAdapter").respond(503)
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:
        result = await api.power_on_lpar(
            hmc,
            LPAR,
            force=True,
            activation=api.PowerOnActivation(partition_profile_uuid=PROFILE),
        )
    assert result.job == api.JobHandle("J1", JOB_URL)
    assert "adapter check not run" in result.warnings[0]
    assert PROFILE.encode() in put.calls.last.request.content


@pytest.mark.parametrize(
    "wrong, value",
    [("activation", {}), ("stop_on_cancel", "false"), ("max_bytes", float("nan"))],
)
async def test_refuse_invalid_control_before_io(mock_hmc, wrong, value):
    async with client() as hmc:
        with pytest.raises(ValueError, match=wrong):
            if wrong == "activation":
                await api.power_on_lpar(hmc, LPAR, activation=value)
            else:
                await api.capture_lpar_console_by_selector(
                    hmc,
                    LPAR,
                    system_name_or_uuid=SYSTEM,
                    duration_seconds=10,
                    max_bytes=value if wrong == "max_bytes" else 512,
                    idle_timeout_seconds=1,
                    stop_on_cancel=value if wrong == "stop_on_cancel" else False,
                )
    assert not any(
        c.request.url.path.startswith("/rest/api/uom/") for c in mock_hmc.calls
    )


@pytest.mark.parametrize(
    "case", ["ok", "target", "url", "origin", "operation", "group", "duplicate", "boot"]
)
async def test_power_receipt_matches_request(mock_hmc, monkeypatch, case):
    fleet(mock_hmc, monkeypatch)
    body = live_fixture("rest-poweron-submit")["body"].replace(
        "00000001-ABCD-4EF0-8ABC-000000000001", LPAR
    )
    if case == "target":
        body = body.replace(f">{LPAR}<", f">{SYSTEM}<")
    elif case == "url":
        body = body.replace("/do/PowerOn", "/do/PowerOff")
    elif case == "origin":
        body = body.replace(
            'href="LogicalPartition/',
            'href="https://other.test/rest/api/uom/LogicalPartition/',
        )
    elif case == "operation":
        body = body.replace(">PowerOn<", ">PowerOff<")
    elif case == "group":
        body = body.replace(">LogicalPartition<", ">VirtualIOServer<")
    elif case == "duplicate":
        body = body.replace(
            "</TargetUuid>", "</TargetUuid><TargetUuid>unknown</TargetUuid>"
        )
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=body)
    async with client() as hmc:
        activation = api.PowerOnActivation(boot_mode="sms") if case != "boot" else None
        call = api.power_on_lpar(hmc, LPAR, force=True, activation=activation)
        if case == "ok":
            result = await call
            assert result.job is not None
            assert result.job.job_id == "1787837921266"
        else:
            with pytest.raises(api.HMCOperationError):
                await call
    assert put.call_count == 1


@pytest.mark.parametrize(
    "case", ["match", "restart", "duplicate", "profile", "extra-profile"]
)
async def test_contradictory_power_parameters(mock_hmc, monkeypatch, case):
    fleet(mock_hmc, monkeypatch)
    boot = case in {"profile", "extra-profile"}
    parameter = "LogicalPartitionProfile" if boot else "restart"
    value = SYSTEM if boot else ("false" if case == "restart" else "true")
    row = (
        f"<JobParameter><ParameterName>{parameter}</ParameterName>"
        f"<ParameterValue>{value}</ParameterValue></JobParameter>"
    )
    if case == "duplicate":
        row += row
    body = JOB.replace(
        "<JobID>",
        f"<JobRequestInstance><JobParameters>{row}</JobParameters>"
        "</JobRequestInstance><JobID>",
    )
    put = mock_hmc.put(PART + ("/do/PowerOn" if boot else "/do/PowerOff")).respond(
        202, text=body
    )
    async with client() as hmc:
        if boot:
            mock_hmc.get(PART + "/VirtualSCSIClientAdapter").respond(503)
            activation = (
                api.PowerOnActivation(partition_profile_uuid=PROFILE)
                if case == "profile"
                else None
            )
            call = api.power_on_lpar(hmc, LPAR, force=True, activation=activation)
        else:
            call = api.power_off_lpar(hmc, LPAR, immediate=True, restart=True)
        if case == "match":
            result = await call
            assert result.job == api.JobHandle("J1", JOB_URL)
        else:
            with pytest.raises(api.HMCOperationError):
                await call
    assert put.call_count == 1
