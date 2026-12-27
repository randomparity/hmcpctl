"""Synthetic transport proofs for the one-create, guarded-cleanup vNIC arm."""

from __future__ import annotations

import csv
import io
import json
import shlex
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.documents.partition_profile import N
from hmcpctl.ssh import transport

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import live_test_evidence as public_evidence
from live_test.arms import vnic_creation_policy as arm
from respelled_uuids import Respelled
from test_live_vios_ame_source_arm import entry, feed, field

SYS = "00000000-0000-4000-8000-000000000001"
LPAR = "00000000-0000-4000-8000-000000000003"
OWNER = "[hmcpctl owner:test-agent created:2026-10-30] [caller test-owner]"


@pytest.fixture
def packet():
    return {
        "version": 1,
        "configured_profile": "test",
        "hmc_identity": {"host": "hmc.test", "port": 443},
        "expected_commit": "a" * 40,
        "system_uuid": SYS,
        "lpar_uuid": LPAR,
        "expected_lpar_id": 3,
        "owner_token": "test-owner",
        "selector": {
            "vios_name": "vios-a",
            "vios_lpar_id": "100",
            "adapter_id": "1",
            "physical_port_id": "1",
            "capacity_percent": "2",
        },
        "port_vlan_id": 0,
        "policy": {
            "pvid_priority": 0,
            "auto_priority_failover": False,
            "allowed_vlan_ids": [2, 3],
            "allowed_os_mac_addrs": ["001122334455", "aabbccddeeff"],
            "mac_addr": "aabbccddee01",
        },
        "baseline_sha256": None,
        "expires_at": int(time.time()) + 600,
        "exclusive_writer_window": True,
        "allow_one_create": True,
        "allow_captured_slot_cleanup": True,
    }


class Wire:
    def __init__(self, packet):
        self.packet = packet
        self.created = False
        self.commands = []
        self.requests = []
        self.fault = None
        self.description = OWNER
        self.slot = "2"
        self.vnic_reads = 0
        self.created_reads = 0

    def http(self, request):
        self.requests.append((request.method, request.url.path))
        if request.url.path.endswith("/Logon"):
            return httpx.Response(
                200,
                text="<LogonResponse><X-API-Session>test-session</X-API-Session></LogonResponse>",
            )
        if self.fault == "large_response":
            return httpx.Response(200, content=b"x" * (arm.MIB + 1))
        if request.url.path.endswith("/ManagedSystem/quick/All"):
            return httpx.Response(
                200,
                json=[{"UUID": SYS, "SystemName": "system-a", "State": "operating"}],
            )
        system = entry("ManagedSystem", SYS, field("SystemName", "system-a"))
        lpar = entry(
            "LogicalPartition",
            LPAR,
            field("PartitionName", "client-a")
            + field("PartitionID", 3)
            + field("Description", self.description),
        )
        path = request.url.path
        if path.endswith(f"/ManagedSystem/{SYS}"):
            body = system
        elif path.endswith(f"/LogicalPartition/{LPAR}"):
            body = lpar
        elif path.endswith(f"/ManagedSystem/{SYS}/LogicalPartition"):
            body = feed([lpar], path)
        else:
            raise AssertionError(path)
        return httpx.Response(200, text=body)

    async def ssh(
        self, config, command, include_stderr, *, shown, max_output_bytes=None
    ):
        assert max_output_bytes == arm.MIB
        self.commands.append(command)
        tokens = shlex.split(command)
        if tokens[0] == "chhwres":
            operation = tokens[tokens.index("-o") + 1]
            self.created = operation == "a"
            if self.fault == "unknown_create" and operation == "a":
                raise TimeoutError("synthetic ambiguous completion")
            return ""
        if tokens[0] == "lshmc":
            return (
                "Version: 10\nRelease: 3\nService Pack: 1060"
                if self.fault != "ineligible"
                else "V11R2 M1110"
            )
        if tokens[-1] == "type_model":
            return "8375-42A"
        if tokens[-1] == "description":
            return self.description
        fields = tokens[tokens.index("-F") + 1].split(",")
        rows = []
        if tokens[0] == "lssyscfg":
            rows = [{"name": "vios-a", "lpar_id": "100", "lpar_env": "vioserver"}]
        else:
            subtype = tokens[tokens.index("--rsubtype") + 1]
            if subtype == "adapter":
                rows = [
                    {
                        "adapter_id": "1",
                        "config_state": "sriov",
                        "functional_state": "1",
                    }
                ]
            elif subtype == "physport" and tokens[tokens.index("--level") + 1] == "eth":
                rows = [
                    {
                        "adapter_id": "1",
                        "phys_port_id": "1",
                        "state": "1",
                        "min_eth_capacity_granularity": "1",
                    }
                ]
            elif subtype == "vnic":
                self.vnic_reads += 1
                if self.created:
                    self.created_reads += 1
                    policy = {
                        "pvid_priority": "0",
                        "auto_priority_failover": "0",
                        "allowed_vlan_ids": "2,3",
                        "allowed_os_mac_addrs": "001122334455,aabbccddeeff",
                        "mac_addr": "aabbccddee01",
                    }
                    if self.fault == "policy_mismatch":
                        policy["pvid_priority"] = "7"
                    if self.fault == "slot_replaced" and self.created_reads >= 2:
                        self.slot = "9"
                    rows = [
                        {
                            "lpar_name": "client-a",
                            "lpar_id": "3",
                            "slot_num": self.slot,
                            "port_vlan_id": "0",
                            "desired_mode": "ded",
                            "curr_mode": "ded",
                            **policy,
                            "backing_devices": "sriov/vios-a/100/1/1/3/2/2/50/100/100",
                            "backing_device_states": "sriov/3/1/Operational",
                        }
                    ]
            elif subtype == "vnicbkdev" and self.created:
                rows = [
                    {
                        "lpar_name": "vios-a",
                        "lpar_id": "100",
                        "type": "sriov",
                        "adapter_id": "1",
                        "physical_port_id": "1",
                        "logical_port_id": "3",
                        "capacity": "2",
                        "desired_capacity": "2",
                        "max_capacity": "100",
                        "desired_max_capacity": "100",
                        "failover_priority": "50",
                        "is_active": "1",
                        "status": "Operational",
                    }
                ]
            elif subtype == "logport" and self.created:
                rows = [
                    {
                        "adapter_id": "1",
                        "phys_port_id": "1",
                        "logical_port_id": "3",
                        "capacity": "2",
                    }
                ]
        if not rows:
            return "No results were found."
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(fields)
        writer.writerows([row.get(name, "") for name in fields] for row in rows)
        return output.getvalue()

    def config(self):
        return HMCConfig.from_mapping(
            {
                "host": "hmc.test",
                "port": 443,
                "user": "tester",
                "password": "p",
                "agent_id": "test-agent",
                "verify_ssl": True,
                "max_response_bytes": arm.MIB,
            }
        )

    def client(self):
        return HMCClient(self.config())

    @property
    def writes(self):
        return [command for command in self.commands if command.startswith("chhwres ")]


@pytest.fixture
def wire(monkeypatch, packet):
    wire = Wire(packet)
    monkeypatch.setattr(transport, "_run_hmc_command", wire.ssh)
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(wire.http)
        ),
    )
    monkeypatch.setattr(arm, "_revision", lambda: ("a" * 40, True))
    return wire


async def prepare(wire, packet, tmp_path):
    result = await arm.preflight(wire.client(), packet, tmp_path / "preflight")
    assert result["status"] == "READY", result
    packet["baseline_sha256"] = result["baseline_sha256"]
    wire.commands.clear()
    wire.requests.clear()


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("expected_lpar_id", True),
        ("port_vlan_id", False),
        ("expires_at", 0),
        ("allow_one_create", False),
        ("expected_commit", "main"),
        ("owner_token", ""),
        ("baseline_sha256", "wrong"),
        ("surprise", True),
    ],
)
def test_packet_rejection(packet, field, value):
    packet[field] = value
    with pytest.raises(ValueError):
        arm.validate_packet(packet)


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [True, False])
async def test_one_create_guarded_remove_and_independent_recovery(
    wire, packet, tmp_path, selection
):
    if not selection:
        packet["policy"] = {}
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "CLEAN", result
    assert len(wire.writes) == 2
    assert " -o a " in wire.writes[0] and " -o r " in wire.writes[1]
    assert result["optional_policy_verified"] is selection
    assert result["counts"]["rest"] == len(wire.requests) <= 48
    assert result["counts"]["ssh"] == len(wire.commands) <= 48
    recovery = await arm.recover(wire.client(), packet, result)
    assert recovery["status"] == "CLEAN", recovery
    assert len(wire.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["unknown_create", "policy_mismatch", "slot_replaced"]
)
async def test_uncertainty_never_arms_cleanup(wire, packet, tmp_path, fault):
    await prepare(wire, packet, tmp_path)
    wire.fault = fault
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "MANUAL_RECOVERY", result
    assert len(wire.writes) == 1
    recovery = await arm.recover(wire.client(), packet, result)
    assert recovery["status"] == "MANUAL_RECOVERY"
    assert len(wire.writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["identity", "destination", "baseline", "revision", "journal"]
)
async def test_prewrite_failures_have_no_mutation(
    wire, packet, tmp_path, monkeypatch, failure
):
    await prepare(wire, packet, tmp_path)
    if failure == "identity":
        wire.description = "malformed [hmcpctl owner:test-agent]"
    elif failure == "destination":
        packet["hmc_identity"]["port"] = 12443
    elif failure == "baseline":
        packet["baseline_sha256"] = "b" * 64
    elif failure == "revision":
        monkeypatch.setattr(arm, "_revision", lambda: ("b" * 40, True))
    else:
        monkeypatch.setattr(
            arm, "save", lambda *args: (_ for _ in ()).throw(OSError("full"))
        )
    try:
        result = await arm.capture(wire.client(), packet, tmp_path / "capture")
        assert result["status"] != "CLEAN"
    except (ValueError, OSError):
        pass
    assert not wire.writes


@pytest.mark.asyncio
async def test_ineligible_preflight_skip(wire, packet, tmp_path):
    wire.fault = "ineligible"
    result = await arm.preflight(wire.client(), packet, tmp_path / "preflight")
    assert result["status"] == "SKIP"
    assert not wire.writes


@pytest.mark.asyncio
async def test_incomplete_or_changed_recovery_cannot_be_clean(wire, packet, tmp_path):
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    for key in ("complete", "create", "remove"):
        incomplete = deepcopy(result)
        incomplete.pop(key)
        assert (await arm.recover(wire.client(), packet, incomplete))[
            "status"
        ] == "MANUAL_RECOVERY"
    wire.created = True
    assert (await arm.recover(wire.client(), packet, result))[
        "status"
    ] == "MANUAL_RECOVERY"


@pytest.mark.asyncio
async def test_response_bound_rejects_inventory(wire, packet, tmp_path):
    wire.fault = "large_response"
    result = await arm.preflight(wire.client(), packet, tmp_path / "preflight")
    assert result["status"] != "READY"
    assert not wire.writes


def test_duplicate_packet_keys_and_nonfinite_are_rejected(tmp_path):
    path = tmp_path / "packet.json"
    for data in ('{"version":1,"version":1}', '{"expires_at":NaN}'):
        path.write_text(data)
        path.chmod(0o600)
        with pytest.raises(ValueError):
            arm._read_private(path, arm.MIB)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["rest", "ssh"])
async def test_physical_request_budget_refuses_next_call(wire, packet, kind):
    client = wire.client()
    budget = arm._Budget(client, packet, "preflight", {"intents": []}, None)
    with arm._bounded(budget):
        if kind == "rest":
            for _ in range(23):
                await client._request("GET", f"/rest/api/uom/ManagedSystem/{SYS}")
            with pytest.raises(ValueError, match="count or deadline"):
                await client._request("GET", f"/rest/api/uom/ManagedSystem/{SYS}")
            assert len(wire.requests) == 23
            await client._request("DELETE", "/rest/api/web/Logon")
            assert len(wire.requests) == 24
        else:
            for _ in range(24):
                await transport.run_hmc_command(client.config, "lshmc -V")
            with pytest.raises(ValueError, match="count or deadline"):
                await transport.run_hmc_command(client.config, "lshmc -V")
            assert len(wire.commands) == 24
    await client._http.aclose()


@pytest.mark.asyncio
async def test_deadline_expiry_prevents_transport(wire, packet):
    client = wire.client()
    budget = arm._Budget(client, packet, "preflight", {"intents": []}, None)
    budget.deadline = time.monotonic() - 1
    with arm._bounded(budget), pytest.raises(ValueError, match="count or deadline"):
        await transport.run_hmc_command(client.config, "lshmc -V")
    assert not wire.commands
    await client._http.aclose()


@pytest.mark.asyncio
async def test_journal_intent_failure_prevents_create(
    wire, packet, tmp_path, monkeypatch
):
    await prepare(wire, packet, tmp_path)
    save = arm.save

    def fail_on_intent(path, document):
        if document["intents"]:
            raise OSError("synthetic journal disk full")
        save(path, document)

    monkeypatch.setattr(arm, "save", fail_on_intent)
    with pytest.raises(OSError):
        await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert not wire.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("alteration", ["outcome", "policy", "after", "destination"])
async def test_recovery_refuses_contradictory_complete_journal(
    wire, packet, tmp_path, alteration
):
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "CLEAN"
    if alteration == "outcome":
        result["remove"]["changed"] = None
    elif alteration == "policy":
        result["create"]["policy_verification"]["status"] = "unavailable"
    elif alteration == "after":
        result["after"]["identity"]["id"] = 99
    else:
        result["packet_sha256"] = "b" * 64
    recovery = await arm.recover(wire.client(), packet, result)
    assert recovery["status"] == "MANUAL_RECOVERY"


def test_packet_digest_and_private_file_bound_are_checked_before_client(
    packet, tmp_path, monkeypatch
):
    from unittest.mock import Mock

    path = tmp_path / "packet.json"
    path.write_text(json.dumps(packet))
    path.chmod(0o600)
    load = Mock(side_effect=AssertionError("profile load entered"))
    monkeypatch.setattr(arm, "load_profile", load)
    assert (
        arm.main(
            [
                "preflight",
                "--packet",
                str(path),
                "--packet-sha256",
                "b" * 64,
                "--output",
                str(tmp_path / "out"),
            ]
        )
        == 2
    )
    load.assert_not_called()


@pytest.mark.asyncio
async def test_wrong_system_response_identity_prevents_effect(
    wire, packet, tmp_path, monkeypatch
):
    original = wire.http

    def wrong_identity(request):
        response = original(request)
        if request.url.path.endswith(f"/ManagedSystem/{SYS}"):
            return httpx.Response(200, text=response.text.replace(SYS, LPAR))
        return response

    monkeypatch.setattr(wire, "http", wrong_identity)
    result = await arm.preflight(wire.client(), packet, tmp_path / "preflight")
    assert result["status"] != "READY"
    assert not wire.writes


@pytest.mark.asyncio
async def test_unknown_remove_does_not_become_clean_from_absence(
    wire, packet, tmp_path, monkeypatch
):
    await prepare(wire, packet, tmp_path)
    original = wire.ssh

    async def unknown_remove(config, cmd, include_stderr, **kwargs):
        result = await original(config, cmd, include_stderr, **kwargs)
        if cmd.startswith("chhwres ") and " -o r " in cmd:
            raise TimeoutError("synthetic remove completion uncertainty")
        return result

    monkeypatch.setattr(transport, "_run_hmc_command", unknown_remove)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "MANUAL_RECOVERY"
    assert result["partial"]["changed"] is True
    assert len(wire.writes) == 2 and not wire.created
    assert (await arm.recover(wire.client(), packet, result))[
        "status"
    ] == "MANUAL_RECOVERY"


@pytest.mark.asyncio
async def test_foreign_baseline_drift_prevents_cleanup(
    wire, packet, tmp_path, monkeypatch
):
    await prepare(wire, packet, tmp_path)
    original = wire.ssh

    async def drift(config, cmd, include_stderr, **kwargs):
        raw = await original(config, cmd, include_stderr, **kwargs)
        if "--rsubtype logport" in cmd and wire.created_reads >= 2:
            rows = list(csv.reader(io.StringIO(raw)))
            foreign = dict(zip(rows[0], rows[1], strict=True))
            foreign["logical_port_id"] = "9"
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerows(rows)
            writer.writerow(foreign[name] for name in rows[0])
            return output.getvalue()
        return raw

    monkeypatch.setattr(transport, "_run_hmc_command", drift)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "MANUAL_RECOVERY"
    assert len(wire.writes) == 1


def test_real_parser_preflight_uses_profile_and_private_output(
    wire, packet, tmp_path, monkeypatch
):
    import hashlib
    from unittest.mock import Mock

    path = tmp_path / "packet.json"
    raw = json.dumps(packet).encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    profile = Mock(return_value=wire.config())
    monkeypatch.setattr(arm, "load_profile", profile)
    output = tmp_path / "preflight"
    assert (
        arm.main(
            [
                "preflight",
                "--packet",
                str(path),
                "--packet-sha256",
                hashlib.sha256(raw).hexdigest(),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    profile.assert_called_once_with("test")
    document = json.loads((output / "results.json").read_text())
    assert document["status"] == "READY" and document["complete"] is True
    assert (output.stat().st_mode & 0o777) == 0o700
    assert ((output / "results.json").stat().st_mode & 0o777) == 0o600
    assert not wire.writes


@pytest.mark.asyncio
async def test_exact_mutation_allowance_is_spent_once(wire, packet, tmp_path):
    client = wire.client()
    budget = arm._Budget(client, packet, "capture", {"intents": []}, tmp_path)
    command = "chhwres -r virtualio --rsubtype vnic -o a -m system-a -p client-a -a port_vlan_id=0"
    with arm._bounded(budget):
        with pytest.raises(ValueError, match="exact allowance"):
            await transport.run_hmc_command(client.config, command)
        budget.arm("create", command)
        with pytest.raises(ValueError, match="exact allowance"):
            await transport.run_hmc_command(client.config, command + "x")
        await transport.run_hmc_command(client.config, command)
        with pytest.raises(ValueError, match="already used"):
            budget.arm("create", command)
        with pytest.raises(ValueError, match="exact allowance"):
            await transport.run_hmc_command(client.config, command)
    assert len(wire.writes) == 1
    assert json.loads((tmp_path / "results.json").read_text())["intents"] == ["create"]
    await client._http.aclose()


@pytest.mark.asyncio
async def test_expired_window_prevents_armed_mutation(wire, packet, tmp_path):
    client = wire.client()
    budget = arm._Budget(client, packet, "capture", {"intents": []}, tmp_path)
    packet["expires_at"] = int(time.time()) - 1
    command = "chhwres -r virtualio --rsubtype vnic -o a -m system-a -p client-a -a port_vlan_id=0"
    budget.arm("create", command)
    with arm._bounded(budget), pytest.raises(ValueError, match="exact allowance"):
        await transport.run_hmc_command(client.config, command)
    assert not wire.writes
    await client._http.aclose()


@pytest.mark.parametrize("excess", [0, 1])
def test_packet_byte_boundary(wire, packet, tmp_path, monkeypatch, excess):
    import hashlib
    from unittest.mock import Mock

    raw = json.dumps(packet).encode()
    raw += b" " * (arm.MIB + excess - len(raw))
    path = tmp_path / "packet.json"
    path.write_bytes(raw)
    path.chmod(0o600)
    profile = Mock(return_value=wire.config())
    monkeypatch.setattr(arm, "load_profile", profile)
    code = arm.main(
        [
            "preflight",
            "--packet",
            str(path),
            "--packet-sha256",
            hashlib.sha256(raw).hexdigest(),
            "--output",
            str(tmp_path / "out"),
        ]
    )
    assert code == (2 if excess else 0)
    assert profile.call_count == (0 if excess else 1)
    assert not wire.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["create", "remove"])
@pytest.mark.parametrize("clock", ["wall", "monotonic"])
async def test_intent_save_crossing_time_boundary_refuses_physical_write(
    wire, packet, tmp_path, monkeypatch, intent, clock
):
    await prepare(wire, packet, tmp_path)
    now = {"wall": time.time(), "monotonic": time.monotonic()}
    monkeypatch.setattr(
        arm,
        "time",
        SimpleNamespace(time=lambda: now["wall"], monotonic=lambda: now["monotonic"]),
    )
    original = arm.save

    def delayed_save(directory, document):
        original(directory, document)
        if document["intents"] and document["intents"][-1] == intent:
            if clock == "wall":
                now["wall"] = packet["expires_at"]
            else:
                now["monotonic"] += arm.LIMITS["capture"][2] + 1

    monkeypatch.setattr(arm, "save", delayed_save)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "MANUAL_RECOVERY"
    assert result["complete"] is False
    assert len(wire.writes) == (0 if intent == "create" else 1)
    assert wire.created is (intent == "remove")
    journal = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert journal["intents"][-1] == intent


@pytest.mark.asyncio
async def test_dispatch_timeout_uses_time_remaining_after_intent_save(
    wire, packet, tmp_path, monkeypatch
):
    await prepare(wire, packet, tmp_path)
    now = [1000.0]
    monkeypatch.setattr(
        arm, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0])
    )
    original_save, original_ssh, timeout = arm.save, wire.ssh, arm.asyncio.timeout
    allowances, write_allowances = [], []
    saved_intents = set()

    def delayed_save(directory, document):
        original_save(directory, document)
        for intent in set(document["intents"]) - saved_intents:
            now[0] += 10
            saved_intents.add(intent)

    def observed_timeout(seconds):
        allowances.append(seconds)
        return timeout(seconds)

    async def observed_ssh(config, cmd, include_stderr, **kwargs):
        if cmd.startswith("chhwres "):
            write_allowances.append(allowances[-1])
        return await original_ssh(config, cmd, include_stderr, **kwargs)

    monkeypatch.setattr(arm, "save", delayed_save)
    monkeypatch.setattr(arm, "asyncio", SimpleNamespace(timeout=observed_timeout))
    monkeypatch.setattr(transport, "_run_hmc_command", observed_ssh)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "CLEAN"
    assert write_allowances == [290, 280]
    assert result["counts"] == {"rest": 20, "ssh": 45}


@pytest.fixture
def source_packet(packet):
    result = deepcopy(packet)
    result.update(
        version=2,
        purpose="update-mode-source",
        case="vlan-replace-none",
        expected_lpar_state="not activated",
        allow_one_update=True,
    )
    result["policy"].update(allowed_vlan_ids=[2], allowed_os_mac_addrs=["001122334455"])
    result["policy"].pop("mac_addr")
    return result


class SourceWire(Wire):
    def __init__(self, packet):
        super().__init__(packet)
        self.state = "not activated"
        self.updated = False
        self.source_fault = None
        self.effect_counts = []
        self.source_values = {
            "allowed_vlan_ids": "2",
            "allowed_os_mac_addrs": "001122334455",
        }

    def http(self, request):
        if (
            self.updated
            and self.source_fault == "late_state"
            and self.created_reads >= 3
        ):
            self.state = "running"
        response = super().http(request)
        text = response.text
        if "</LogicalPartition>" in text:
            text = text.replace(
                "</LogicalPartition>",
                field("PartitionState", self.state) + "</LogicalPartition>",
            )
            return httpx.Response(response.status_code, text=text)
        return response

    async def ssh(
        self, config, command, include_stderr, *, shown, max_output_bytes=None
    ):
        tokens = shlex.split(command)
        if tokens[0] == "chhwres":
            self.effect_counts.append(
                (
                    tokens[tokens.index("-o") + 1],
                    len(self.requests),
                    len(self.commands) + 1,
                )
            )
        if (
            self.updated
            and self.source_fault == "late_owner"
            and self.created_reads >= 3
            and tokens[-1] == "description"
        ):
            self.commands.append(command)
            return self.description.replace("test-owner", "other-owner")
        if tokens[0] == "chhwres" and tokens[tokens.index("-o") + 1] == "s":
            assert max_output_bytes == arm.MIB
            self.commands.append(command)
            self.updated = True
            pairs = next(csv.reader([tokens[tokens.index("-a") + 1]]))
            if self.source_fault == "refused":
                raise transport.HMCCLIError(
                    "synthetic refusal",
                    remote_nonzero_completed=True,
                    remote_refusal_code="HSCL1234",
                )
            if self.source_fault == "unknown":
                raise TimeoutError("synthetic uncertain update")
            if self.source_fault == "generic":
                raise transport.HMCCLIError("synthetic unstructured nonzero")
            for pair in pairs:
                name, value = pair.split("=", 1)
                key = name.rstrip("+-")
                cell = self.source_values.get(key, "")
                if name.endswith("-") and self.packet.get("case") != "finite-update":
                    cell = "none"
                elif name.endswith("-"):
                    removed = value.split(",")
                    cell = ",".join(m for m in cell.split(",") if m not in removed)
                elif name.endswith("+"):
                    cell = f"{cell},{value}"
                else:
                    cell = value
                self.source_values[key] = cell
            if self.source_fault == "wrong":
                self.source_values[key] = {
                    "port_vlan_id": "9",
                    "pvid_priority": "4",
                    "auto_priority_failover": "0",
                    "allowed_vlan_ids": "99",
                    "allowed_os_mac_addrs": "aabbccddee09",
                }[key]
            if self.source_fault in ("blank", "malformed", "mismatch"):
                self.source_values[key] = {
                    "blank": "",
                    "malformed": "bad=value",
                    "mismatch": "all",
                }[self.source_fault]
            return ""
        if (
            self.updated
            and self.source_fault == "preservation_timeout"
            and "vnicbkdev" in tokens
        ):
            self.commands.append(command)
            raise TimeoutError("synthetic backing observation failure")
        output = await super().ssh(
            config,
            command,
            include_stderr,
            shown=shown,
            max_output_bytes=max_output_bytes,
        )
        if not output or output == "No results were found." or "-F" not in tokens:
            return output
        reader = csv.DictReader(io.StringIO(output))
        rows = list(reader)
        names = reader.fieldnames
        if names is None or "slot_num" not in names:
            if (
                self.updated
                and self.source_fault == "backing"
                and names
                and "desired_capacity" in names
            ):
                rows[0]["desired_capacity"] = "3"
            else:
                return output
        else:
            for row in rows:
                row.update(self.source_values)
                if self.updated and self.source_fault == "unselected":
                    row["pvid_priority"] = "7"
                if self.updated and self.source_fault == "mac":
                    row["mac_addr"] = "aabbccddee02"
                if self.updated and self.source_fault == "slot":
                    row["slot_num"] = "9"
                if (
                    self.updated
                    and self.source_fault == "late_mac"
                    and self.created_reads >= 4
                ):
                    row["mac_addr"] = "aabbccddee02"
        stream = io.StringIO()
        writer = csv.DictWriter(stream, fieldnames=names)
        writer.writeheader()
        writer.writerows(rows)
        return stream.getvalue()


@pytest.fixture
def source_wire(monkeypatch, source_packet):
    wire = SourceWire(source_packet)
    monkeypatch.setattr(transport, "_run_hmc_command", wire.ssh)
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(wire.http)
        ),
    )
    monkeypatch.setattr(arm, "_revision", lambda: ("a" * 40, True))
    return wire


@pytest.mark.parametrize(
    "case,record",
    [
        ("vlan-replace-all", "allowed_vlan_ids=all"),
        ("vlan-replace-none", "allowed_vlan_ids=none"),
        ("vlan-remove-last", "allowed_vlan_ids-=2"),
        ("mac-replace-all", "allowed_os_mac_addrs=all"),
        ("mac-replace-none", "allowed_os_mac_addrs=none"),
        ("mac-remove-last", "allowed_os_mac_addrs-=001122334455"),
    ],
)
def test_source_packet_and_case(source_packet, case, record):
    source_packet["case"] = case
    arm.validate_packet(source_packet)
    command = arm._source_command(
        source_packet, {"system": "system-a", "lpar": "client-a"}, "2"
    )
    tokens = shlex.split(command)
    assert tokens[tokens.index("-a") + 1] == record
    assert tokens[tokens.index("-s") + 1] == "2"
    assert "--force" not in tokens and "--allownetdisrupt" not in tokens


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", True),
        ("case", []),
        ("case", "other"),
        ("purpose", "creation"),
        ("allow_one_update", 1),
        ("expected_lpar_state", ""),
        ("command", "chhwres"),
        ("target_slot", "2"),
        ("policy", {}),
        ("expires_at", False),
    ],
)
def test_source_invalid_packet(source_packet, key, value):
    source_packet[key] = value
    with pytest.raises((ValueError, TypeError)):
        arm.validate_packet(source_packet)


@pytest.mark.parametrize(
    "name,value",
    [
        ("allowed_vlan_ids", []),
        ("allowed_vlan_ids", [True]),
        ("allowed_vlan_ids", [1, 2]),
        ("allowed_vlan_ids", "none"),
        ("allowed_os_mac_addrs", None),
        ("pvid_priority", None),
        ("auto_priority_failover", 0),
        ("mac_addr", "001122334455"),
    ],
)
def test_source_invalid_policy(source_packet, name, value):
    source_packet["policy"][name] = value
    with pytest.raises((ValueError, TypeError)):
        arm.validate_packet(source_packet)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["", "running"])
async def test_source_state_binding(source_wire, source_packet, tmp_path, state):
    source_wire.state = state
    result = await arm.preflight(
        source_wire.client(), source_packet, tmp_path / "preflight"
    )
    assert result["status"] == "MANUAL_RECOVERY" and not source_wire.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "vlan-replace-all",
        "vlan-replace-none",
        "vlan-remove-last",
        "mac-replace-all",
        "mac-replace-none",
        "mac-remove-last",
    ],
)
async def test_source_case_lifecycle(source_wire, source_packet, tmp_path, case):
    source_packet["case"] = case
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN", result
    assert [
        shlex.split(c)[shlex.split(c).index("-o") + 1] for c in source_wire.writes
    ] == ["a", "s", "r"]
    assert result["source"]["submission"] == "completed"
    assert result["source"]["submission_error"] is None
    assert result["source"]["qualification"] == "qualified"
    assert (
        result["evidence_class"] == "source-only"
        and "optional_policy_verified" not in result
    )
    assert result["counts"] == {"rest": 23, "ssh": 50}
    assert source_wire.effect_counts == [("a", 10, 27), ("s", 13, 34), ("r", 19, 44)]
    assert len(source_wire.requests) == 23 and len(source_wire.commands) == 50
    recovered = await arm.recover(source_wire.client(), source_packet, result)
    assert recovered["status"] == "CLEAN"
    assert recovered["counts"] == {"rest": 5, "ssh": 4}
    assert json.loads((tmp_path / "preflight" / "results.json").read_text())[
        "counts"
    ] == {"rest": 8, "ssh": 15}
    assert len(source_wire.writes) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault,submission,qualification",
    [
        ("refused", "rejected", "refused"),
        ("unknown", "unknown", "unresolved"),
        ("generic", "unknown", "unresolved"),
        ("blank", "completed", "unresolved"),
        ("malformed", "completed", "unresolved"),
        ("mismatch", "completed", "unresolved"),
        ("unselected", "completed", "unresolved"),
        ("mac", "completed", "unresolved"),
        ("slot", "completed", "unresolved"),
        ("backing", "completed", "unresolved"),
    ],
)
async def test_source_holds_cleanup(
    source_wire, source_packet, tmp_path, fault, submission, qualification
):
    await prepare(source_wire, source_packet, tmp_path)
    source_wire.source_fault = fault
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "MANUAL_RECOVERY"
    assert result["source"]["submission"] == submission
    assert result["source"]["qualification"] == qualification
    assert len(source_wire.writes) == 2
    source_wire.created = False
    recovered = await arm.recover(source_wire.client(), source_packet, result)
    assert recovered["status"] == "MANUAL_RECOVERY" and len(source_wire.writes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["late_mac", "late_state", "late_owner"])
async def test_source_holds_late_removal_drift(
    source_wire, source_packet, tmp_path, fault
):
    await prepare(source_wire, source_packet, tmp_path)
    source_wire.source_fault = fault
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["source"]["qualification"] == "qualified"
    assert result["status"] == "MANUAL_RECOVERY" and len(source_wire.writes) == 2
    assert "remove" not in result["intents"]


@pytest.mark.asyncio
async def test_source_holds_partial_preservation(source_wire, source_packet, tmp_path):
    await prepare(source_wire, source_packet, tmp_path)
    source_wire.source_fault = "preservation_timeout"
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    source = result["source"]
    assert source["policy_verification"] == "verified"
    assert source["selected_after"]["allowed_vlan_ids"] == "none"
    assert source["preservation"] == "unavailable" and source["after_update"] is None
    assert source["qualification"] == "unresolved" and len(source_wire.writes) == 2


@pytest.mark.asyncio
async def test_source_history_recomputed(source_wire, source_packet, tmp_path):
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN"
    for key in (
        "source",
        "create",
        "remove",
        "complete",
        "session",
        "case",
        "intents",
        "effect_commands",
        "removal_observations",
        "packet_sha256",
    ):
        changed = deepcopy(result)
        changed.pop(key)
        assert (await arm.recover(source_wire.client(), source_packet, changed))[
            "status"
        ] == "MANUAL_RECOVERY"
    for key in (
        "captured_slot",
        "native_record",
        "expected",
        "submission",
        "qualification",
        "before_update",
        "after_update",
    ):
        changed = deepcopy(result)
        changed["source"][key] = None
        assert (await arm.recover(source_wire.client(), source_packet, changed))[
            "status"
        ] == "MANUAL_RECOVERY"
    changed = deepcopy(result)
    changed["remove"]["vnic_before"][0]["policy"]["pvid_priority"] = 7
    assert (await arm.recover(source_wire.client(), source_packet, changed))[
        "status"
    ] == "MANUAL_RECOVERY"
    changed = deepcopy(result)
    changed["remove"]["selector"]["capacity_percent"] = "3"
    assert (await arm.recover(source_wire.client(), source_packet, changed))[
        "status"
    ] == "MANUAL_RECOVERY"
    assert len(source_wire.writes) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create", "update", "remove"])
@pytest.mark.parametrize("fault", ["expiry", "deadline", "journal", "overflow"])
async def test_source_intent_latency(
    source_wire, source_packet, tmp_path, monkeypatch, kind, fault
):
    client = source_wire.client()
    document = {"intents": []}
    output = tmp_path / "journal"
    output.mkdir(mode=0o700)
    now = {"wall": 1000.0, "monotonic": 1000.0}
    monkeypatch.setattr(
        arm,
        "time",
        SimpleNamespace(time=lambda: now["wall"], monotonic=lambda: now["monotonic"]),
    )
    source_packet["expires_at"] = 1300
    budget = arm._SourceBudget(client, source_packet, "capture", document, output)
    original = arm.save
    original(output, document)
    preceding = (output / "results.json").read_bytes()

    def delayed(path, value):
        if fault == "journal":
            raise OSError("synthetic full journal")
        if fault == "overflow":
            value["padding"] = "x" * (5 * arm.MIB)
        original(path, value)
        if fault == "expiry":
            now["wall"] = 1301
        else:
            now["monotonic"] = 1280

    monkeypatch.setattr(arm, "save", delayed)
    command = "chhwres -r virtualio --rsubtype vnic -o s -m system-a -p client-a -s 2 -a allowed_vlan_ids=none"
    budget.arm(kind, command)
    budget.remove_reads = {"vnics", "backings", "target", "members", "description"}
    with arm._bounded(budget), pytest.raises((ValueError, OSError)):
        await transport.run_hmc_command(client.config, command)
    assert not source_wire.writes and not budget.dispatched
    assert budget.spent == {kind}
    if fault in ("journal", "overflow"):
        assert (output / "results.json").read_bytes() == preceding
    with pytest.raises(ValueError):
        budget.arm(kind, command)
    await client._http.aclose()


@pytest.mark.asyncio
async def test_source_logout_reserve(source_wire, source_packet, monkeypatch):
    client = source_wire.client()
    now = [1000.0]
    monkeypatch.setattr(arm.time, "monotonic", lambda: now[0])
    budget = arm._SourceBudget(client, source_packet, "capture", {"intents": []}, None)
    now[0] = 1286.0
    with arm._bounded(budget):
        with pytest.raises(ValueError):
            await client._request("GET", f"/rest/api/uom/ManagedSystem/{SYS}")
        await client._request("DELETE", "/rest/api/web/Logon")
    assert budget.logged_off and len(source_wire.requests) == 1
    await client._http.aclose()


@pytest.mark.asyncio
async def test_source_physical_bounds(source_wire, source_packet):
    client = source_wire.client()
    budget = arm._SourceBudget(client, source_packet, "capture", {"intents": []}, None)
    with arm._bounded(budget):
        for _ in range(47):
            await client._request("GET", f"/rest/api/uom/ManagedSystem/{SYS}")
        with pytest.raises(ValueError):
            await client._request("GET", f"/rest/api/uom/ManagedSystem/{SYS}")
        await client._request("DELETE", "/rest/api/web/Logon")
        for _ in range(56):
            await transport.run_hmc_command(client.config, "lshmc -V")
        with pytest.raises(ValueError):
            await transport.run_hmc_command(client.config, "lshmc -V")
    assert len(source_wire.requests) == 48 and len(source_wire.commands) == 56
    await client._http.aclose()


@pytest.mark.asyncio
async def test_source_physical_null_fallback(
    source_wire, source_packet, tmp_path, monkeypatch
):
    original = source_wire.http

    def expanded(request):
        path = request.url.path
        if path.endswith(f"/ManagedSystem/{SYS}"):
            source_wire.requests.append((request.method, path))
            return httpx.Response(500, text="Nested path contains null property")
        if "/ManagedSystem/search/" in path:
            source_wire.requests.append((request.method, path))
            return httpx.Response(
                200,
                text=feed(
                    [entry("ManagedSystem", SYS, field("SystemName", "system-a"))], path
                ),
            )
        return original(request)

    monkeypatch.setattr(source_wire, "http", expanded)
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN", result
    assert result["counts"] == {"rest": 31, "ssh": 50}
    assert source_wire.effect_counts == [("a", 12, 27), ("s", 17, 34), ("r", 25, 44)]
    assert len(source_wire.requests) == 31


@pytest.mark.asyncio
@pytest.mark.parametrize("null_fallback", [False, True])
async def test_source_physical_ownership_fallback(
    source_wire, source_packet, tmp_path, monkeypatch, null_fallback
):
    original_http, original_ssh = source_wire.http, source_wire.ssh

    def failed_summary(request):
        path = request.url.path
        if null_fallback and path.endswith(f"/ManagedSystem/{SYS}"):
            source_wire.requests.append((request.method, path))
            return httpx.Response(500, text="Nested path contains null property")
        if null_fallback and "/ManagedSystem/search/" in path:
            source_wire.requests.append((request.method, path))
            return httpx.Response(
                200,
                text=feed(
                    [entry("ManagedSystem", SYS, field("SystemName", "system-a"))], path
                ),
            )
        if path.endswith("/ManagedSystem/quick/All"):
            resolving_null = null_fallback and source_wire.requests[-1][1].endswith(
                f"/ManagedSystem/{SYS}"
            )
            if not resolving_null:
                source_wire.requests.append((request.method, path))
                return httpx.Response(500, text="synthetic summary unavailable")
        return original_http(request)

    async def native_name(
        config, command, include_stderr, *, shown, max_output_bytes=None
    ):
        if command == "lssyscfg -r sys -F uuid,name":
            assert max_output_bytes == arm.MIB
            source_wire.commands.append(command)
            return f"{SYS},system-a"
        return await original_ssh(
            config,
            command,
            include_stderr,
            shown=shown,
            max_output_bytes=max_output_bytes,
        )

    monkeypatch.setattr(source_wire, "http", failed_summary)
    monkeypatch.setattr(transport, "_run_hmc_command", native_name)
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN", result
    assert result["counts"] == {"rest": 31 if null_fallback else 23, "ssh": 53}
    assert source_wire.effect_counts == (
        [("a", 12, 29), ("s", 17, 36), ("r", 25, 47)]
        if null_fallback
        else [("a", 10, 29), ("s", 13, 36), ("r", 19, 47)]
    )
    assert source_wire.commands.count("lssyscfg -r sys -F uuid,name") == 3
    assert len(source_wire.writes) == 3 and result["session"]["logged_off"]


@pytest.mark.asyncio
async def test_source_physical_empty_feed(
    source_wire, source_packet, tmp_path, monkeypatch
):
    original = source_wire.http

    def empty(request):
        path = request.url.path
        if path.endswith(f"/ManagedSystem/{SYS}/LogicalPartition"):
            source_wire.requests.append((request.method, path))
            return httpx.Response(200, text=feed([], path))
        return original(request)

    monkeypatch.setattr(source_wire, "http", empty)
    result = await arm.preflight(
        source_wire.client(), source_packet, tmp_path / "preflight"
    )
    assert result["status"] == "MANUAL_RECOVERY" and not source_wire.writes
    assert result["counts"] == {"rest": 6, "ssh": 0}
    assert source_wire.requests[-1][0] == "DELETE"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["create", "update", "remove"])
@pytest.mark.parametrize("counter", ["rest", "ssh"])
async def test_source_physical_suffix(
    source_wire, source_packet, tmp_path, kind, counter
):
    client = source_wire.client()
    output = tmp_path / "journal"
    output.mkdir(mode=0o700)
    budget = arm._SourceBudget(
        client, source_packet, "capture", {"intents": []}, output
    )
    required = dict(zip(("rest", "ssh"), arm.SOURCE_SUFFIX[kind], strict=True))
    limit = budget.rest_limit if counter == "rest" else budget.ssh_limit
    budget.counts[counter] = limit - required[counter] + (0 if counter == "ssh" else 1)
    command = "chhwres -r virtualio --rsubtype vnic -o s -m system-a -p client-a -s 2 -a allowed_vlan_ids=none"
    budget.arm(kind, command)
    with arm._bounded(budget), pytest.raises(ValueError, match="reserves"):
        await transport.run_hmc_command(client.config, command)
    assert not source_wire.writes
    await client._http.aclose()


@pytest.mark.asyncio
async def test_source_logout_failure(source_wire, source_packet, tmp_path, monkeypatch):
    await prepare(source_wire, source_packet, tmp_path)
    original = source_wire.http

    def broken_logout(request):
        if request.method == "DELETE":
            source_wire.requests.append((request.method, request.url.path))
            return httpx.Response(500, text="synthetic logout failure")
        return original(request)

    monkeypatch.setattr(source_wire, "http", broken_logout)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "MANUAL_RECOVERY"
    assert result["source"]["qualification"] == "qualified"
    assert result["session"]["logged_off"] is False
    monkeypatch.setattr(source_wire, "http", original)
    assert (await arm.recover(source_wire.client(), source_packet, result))[
        "status"
    ] == "MANUAL_RECOVERY"


@pytest.mark.asyncio
async def test_source_intent_dispatch_timeout(
    source_wire, source_packet, tmp_path, monkeypatch
):
    await prepare(source_wire, source_packet, tmp_path)
    now = [1000.0]
    monkeypatch.setattr(
        arm, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0])
    )
    original_save, original_ssh, timeout = (
        arm.save,
        source_wire.ssh,
        arm.asyncio.timeout,
    )
    allowances, write_allowances, saved = [], [], set()

    def delayed_save(directory, document):
        original_save(directory, document)
        for intent in set(document["intents"]) - saved:
            now[0] += 10
            saved.add(intent)

    def observed_timeout(seconds):
        allowances.append(seconds)
        return timeout(seconds)

    async def observed_ssh(config, cmd, include_stderr, **kwargs):
        if cmd.startswith("chhwres "):
            write_allowances.append(allowances[-1])
        return await original_ssh(config, cmd, include_stderr, **kwargs)

    monkeypatch.setattr(arm, "save", delayed_save)
    monkeypatch.setattr(arm, "asyncio", SimpleNamespace(timeout=observed_timeout))
    monkeypatch.setattr(transport, "_run_hmc_command", observed_ssh)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN"
    assert write_allowances == [275, 265, 255]
    assert result["session"]["logged_off"]


FINITE_MACS = ["001122334455", "aabbccddee02"]
FINITE_SHAPES = {
    "pvid-priority": ({}, [("pvid_priority", "set", 5)], "pvid_priority=5"),
    "failover": (
        {},
        [("auto_priority_failover", "set", True)],
        "auto_priority_failover=1",
    ),
    "port-vlan-none": (
        {"allowed_vlan_ids": "none"},
        [("port_vlan_id", "set", 7)],
        "port_vlan_id=7",
    ),
    "vlan-set": (
        {},
        [("allowed_vlan_ids", "set", [40, 30])],
        '"allowed_vlan_ids=30,40"',
    ),
    "vlan-add": ({}, [("allowed_vlan_ids", "add", [30])], "allowed_vlan_ids+=30"),
    "vlan-remove": (
        {"allowed_vlan_ids": [2, 3]},
        [("allowed_vlan_ids", "remove", [3])],
        "allowed_vlan_ids-=3",
    ),
    "mac-set": (
        {},
        [("allowed_os_mac_addrs", "set", ["AABBCCDDEE03", "aabbccddee02"])],
        '"allowed_os_mac_addrs=aabbccddee02,aabbccddee03"',
    ),
    "mac-add": (
        {},
        [("allowed_os_mac_addrs", "add", ["AABBCCDDEE02"])],
        "allowed_os_mac_addrs+=aabbccddee02",
    ),
    "mac-remove": (
        {"allowed_os_mac_addrs": FINITE_MACS},
        [("allowed_os_mac_addrs", "remove", ["aabbccddee02"])],
        "allowed_os_mac_addrs-=aabbccddee02",
    ),
    "two-list": (
        {"allowed_os_mac_addrs": FINITE_MACS},
        [
            ("allowed_vlan_ids", "add", [30, 40]),
            ("allowed_os_mac_addrs", "remove", ["aabbccddee02"]),
        ],
        'allowed_os_mac_addrs-=aabbccddee02,"allowed_vlan_ids+=30,40"',
    ),
    "port-vlan-finite": ({}, [("port_vlan_id", "set", 7)], "port_vlan_id=7"),
}


def finite(source_packet, shape):
    baseline, actions, _ = FINITE_SHAPES[shape]
    result = deepcopy(source_packet)
    result["case"] = "finite-update"
    result["policy"].update(deepcopy(baseline))
    result["update"] = [
        {"field": name, "operation": operation, "value": value}
        for name, operation, value in actions
    ]
    return result


def raw_cell(value):
    return value if isinstance(value, str) else ",".join(map(str, value))


@pytest.fixture
def finite_wire(monkeypatch, source_packet):
    def build(shape):
        packet = finite(source_packet, shape)
        wire = SourceWire(packet)
        for name in ("allowed_vlan_ids", "allowed_os_mac_addrs"):
            wire.source_values[name] = raw_cell(packet["policy"][name])
        monkeypatch.setattr(transport, "_run_hmc_command", wire.ssh)
        monkeypatch.setattr(
            HMCClient,
            "_new_http_client",
            lambda self, port: httpx.AsyncClient(
                base_url="https://hmc.test:443",
                transport=httpx.MockTransport(wire.http),
            ),
        )
        monkeypatch.setattr(arm, "_revision", lambda: ("a" * 40, True))
        return wire, packet

    return build


@pytest.mark.parametrize("shape", FINITE_SHAPES)
def test_finite_record(source_packet, shape):
    packet = finite(source_packet, shape)
    arm.validate_packet(packet)
    command = arm._source_command(
        packet, {"system": "system-a", "lpar": "client-a"}, "2"
    )
    tokens = shlex.split(command)
    assert tokens[tokens.index("-a") + 1] == FINITE_SHAPES[shape][2]
    assert tokens[:6] == ["chhwres", "-r", "virtualio", "--rsubtype", "vnic", "-o"]
    assert tokens[6] == "s" and tokens[tokens.index("-s") + 1] == "2"


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", FINITE_SHAPES)
async def test_finite_lifecycle(finite_wire, tmp_path, shape):
    wire, packet = finite_wire(shape)
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "CLEAN", result
    source = result["source"]
    assert (source["submission"], source["qualification"]) == ("completed", "qualified")
    assert source["native_record"] == FINITE_SHAPES[shape][2]
    assert result["counts"] == {"rest": 23, "ssh": 50}
    recovered = await arm.recover(wire.client(), packet, result)
    assert recovered["status"] == "CLEAN" and len(wire.writes) == 3


@pytest.mark.asyncio
async def test_finite_reordered_readback(finite_wire, tmp_path):
    wire, packet = finite_wire("vlan-add")
    packet["policy"]["allowed_vlan_ids"] = [30]
    packet["update"][0]["value"] = [2]
    wire.source_values["allowed_vlan_ids"] = "30"
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["source"]["selected_after"]["allowed_vlan_ids"] == "30,2"
    assert result["source"]["expected"] == {"allowed_vlan_ids": [2, 30]}
    assert result["status"] == "CLEAN"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "shape,fault,submission,policy,preservation,qualification",
    [
        (
            "pvid-priority",
            "wrong",
            "completed",
            "mismatched",
            "unchanged",
            "unresolved",
        ),
        ("failover", "wrong", "completed", "mismatched", "unchanged", "unresolved"),
        ("mac-add", "wrong", "completed", "mismatched", "unchanged", "unresolved"),
        (
            "port-vlan-none",
            "wrong",
            "completed",
            "mismatched",
            "unchanged",
            "unresolved",
        ),
        ("vlan-add", "unknown", "unknown", "mismatched", "unchanged", "unresolved"),
        ("vlan-add", "unselected", "completed", "verified", "drifted", "unresolved"),
        ("vlan-add", "mismatch", "completed", "mismatched", "unchanged", "unresolved"),
        ("two-list", "blank", "completed", "unavailable", "unchanged", "unresolved"),
        (
            "port-vlan-finite",
            "refused",
            "rejected",
            "mismatched",
            "unchanged",
            "refused",
        ),
    ],
)
async def test_finite_holds(
    finite_wire, tmp_path, shape, fault, submission, policy, preservation, qualification
):
    wire, packet = finite_wire(shape)
    await prepare(wire, packet, tmp_path)
    wire.source_fault = fault
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    source = result["source"]
    assert result["status"] == "MANUAL_RECOVERY" and len(wire.writes) == 2
    assert (
        source["submission"],
        source["policy_verification"],
        source["preservation"],
        source["qualification"],
    ) == (submission, policy, preservation, qualification)
    assert (await arm.recover(wire.client(), packet, result))[
        "status"
    ] == "MANUAL_RECOVERY"


@pytest.mark.asyncio
async def test_finite_history_forged(finite_wire, tmp_path):
    wire, packet = finite_wire("two-list")
    await prepare(wire, packet, tmp_path)
    result = await arm.capture(wire.client(), packet, tmp_path / "capture")
    assert result["status"] == "CLEAN"
    forged = []
    for key, value in (
        ("expected", {"allowed_vlan_ids": [2, 30]}),
        ("native_record", "allowed_vlan_ids+=30"),
    ):
        changed = deepcopy(result)
        changed["source"][key] = value
        forged.append((packet, changed))
    changed = deepcopy(result)
    changed["effect_commands"][1]["command"] = changed["effect_commands"][1][
        "command"
    ].replace("30,40", "30")
    forged.append((packet, changed))
    other = deepcopy(packet)
    other["update"][0]["value"] = [30]
    forged.append((other, deepcopy(result)))
    for forged_packet, journal in forged:
        assert (await arm.recover(wire.client(), forged_packet, journal))[
            "status"
        ] == "MANUAL_RECOVERY"


def _finite_action(field, operation, value):
    return [{"field": field, "operation": operation, "value": value}]


@pytest.mark.parametrize(
    "policy,update",
    [
        ({}, _finite_action("pvid_priority", "set", 0)),
        ({}, _finite_action("auto_priority_failover", "set", False)),
        ({}, _finite_action("port_vlan_id", "set", 0)),
        ({}, _finite_action("allowed_vlan_ids", "set", [2])),
        ({}, _finite_action("allowed_vlan_ids", "set", "all")),
        ({}, _finite_action("allowed_os_mac_addrs", "set", "none")),
        (
            {"allowed_vlan_ids": "all"},
            _finite_action("allowed_vlan_ids", "remove", [2]),
        ),
        ({"allowed_vlan_ids": "none"}, _finite_action("allowed_vlan_ids", "add", [2])),
        ({"allowed_vlan_ids": "all"}, _finite_action("allowed_vlan_ids", "set", [2])),
        ({}, _finite_action("allowed_vlan_ids", "add", [2])),
        ({}, _finite_action("allowed_vlan_ids", "add", [2, 30])),
        ({}, _finite_action("allowed_vlan_ids", "remove", [3])),
        ({}, _finite_action("allowed_vlan_ids", "remove", [2])),
        ({}, _finite_action("pvid_priority", "add", [5])),
        ({}, _finite_action("mac_addr", "set", "aabbccddee09")),
        ({}, _finite_action("pvid_priority", "set", True)),
        ({}, _finite_action("pvid_priority", "set", 8)),
        ({}, _finite_action("pvid_priority", "set", None)),
        ({"allowed_vlan_ids": None}, _finite_action("pvid_priority", "set", 5)),
        (
            {"allowed_os_mac_addrs": None},
            _finite_action("allowed_vlan_ids", "add", [3]),
        ),
        ({}, _finite_action("auto_priority_failover", "set", None)),
        ({}, _finite_action("port_vlan_id", "set", 4095)),
        ({}, _finite_action("auto_priority_failover", "set", 1)),
        ({}, _finite_action("allowed_vlan_ids", "add", [])),
        ({}, _finite_action("allowed_vlan_ids", "add", [30, 30])),
        ({}, []),
        ({}, _finite_action("pvid_priority", "set", 5) * 2),
        ({}, [{"field": "pvid_priority", "operation": "set"}]),
        ({}, {"field": "pvid_priority"}),
        (
            {},
            _finite_action("allowed_vlan_ids", "set", [30, 40])
            + _finite_action("allowed_os_mac_addrs", "set", FINITE_MACS),
        ),
        ({"allowed_vlan_ids": []}, _finite_action("pvid_priority", "set", 5)),
        ({"pvid_priority": None}, _finite_action("port_vlan_id", "set", 5)),
    ],
)
def test_finite_packet_refused(source_packet, policy, update):
    packet = deepcopy(source_packet)
    packet["case"] = "finite-update"
    packet["policy"].update(policy)
    packet["update"] = update
    with pytest.raises((ValueError, TypeError)):
        arm.validate_packet(packet)


def test_finite_update_key_only_for_finite_case(source_packet):
    source_packet["update"] = _finite_action("pvid_priority", "set", 5)
    with pytest.raises(ValueError):
        arm.validate_packet(source_packet)
    source_packet.pop("update")
    source_packet["case"] = "finite-update"
    with pytest.raises(ValueError):
        arm.validate_packet(source_packet)


@pytest.fixture
def fixture_packet():
    return {
        "version": 3,
        "purpose": "vnic-source-fixture",
        "action": "prepare",
        "configured_profile": "test",
        "hmc_identity": {"host": "hmc.test", "port": 443},
        "expected_commit": "a" * 40,
        "system_uuid": SYS,
        "fixture_name": "hmcpctl-vnic-fixture-0123456789abcdef",  # pragma: allowlist secret -- synthetic fixture identity
        "caller_token": "q1828-fixture-0123456789abcdef",
        "baseline_sha256": None,
        "expires_at": int(time.time()) + 600,
        "exclusive_writer_window": True,
        "allow_fixture_effect": True,
        "prepare_journal": None,
        "source_declaration": "none-invoked",
        "source_evidence": [],
    }


FIXTURE_OBSERVED_DELTAS = (
    ("AssociatedSystemMemoryConfiguration", "CurrentAvailableSystemMemory", "-560"),
    ("AssociatedSystemMemoryConfiguration", "PendingAvailableSystemMemory", "-560"),
    ("AssociatedSystemMemoryConfiguration", "CurrentAssignedMemoryToPartitions", "512"),
    ("AssociatedSystemMemoryConfiguration", "MemoryUsedByHypervisor", "48"),
    (
        "AssociatedSystemProcessorConfiguration",
        "CurrentAvailableSystemProcessorUnits",
        "-0.05",
    ),
    (
        "AssociatedSystemProcessorConfiguration",
        "PendingAvailableSystemProcessorUnits",
        "-0.05",
    ),
)


class FixtureWire(SourceWire):
    def __init__(self, packet):
        super().__init__(packet)
        self.description = ""
        self.entries, self.profiles = {}, {}
        self.fixture_fault = None
        self.fallback = False
        self.null_property = False
        self.name_fallback = False
        self.null_pending = False
        self.name_failure_pending = False
        self.name_failures = 0
        self.deltas = {}
        self.sequence = []
        self.trace = []
        self.system = {
            "SystemName": "system-a",
            "State": "operating",
            "AssociatedSystemMemoryConfiguration": {
                "CurrentLogicalMemoryBlockSize": "16",
                "CurrentAvailableSystemMemory": "8192",
                "PendingAvailableSystemMemory": "8192",
                "CurrentAssignedMemoryToPartitions": "4096",
                "MemoryUsedByHypervisor": "1000",
            },
            "AssociatedSystemProcessorConfiguration": {
                "MinimumProcessorUnitsPerVirtualProcessor": "0.05",
                "CurrentAvailableSystemProcessorUnits": "1.0",
                "PendingAvailableSystemProcessorUnits": "1.0",
            },
        }

    def xml(self, tag, value):
        node = ET.Element(N + tag)
        if isinstance(value, dict) and set(value) == {"@attrs", "text"}:
            node.attrib.update(value["@attrs"])
            node.text = value["text"]
        elif isinstance(value, dict):
            for key, item in value.items():
                if key == "@attrs":
                    node.attrib.update(item)
                else:
                    node.append(ET.fromstring(self.xml(key, item)))
        else:
            node.text = str(value)
        return ET.tostring(node, encoding="unicode")

    def body(self, kind, uid, resource):
        return entry(kind, uid, "".join(self.xml(k, v) for k, v in resource.items()))

    def add(self, uid=LPAR, name=None, profiles=1):
        r = {
            "PartitionName": name or self.packet["fixture_name"],
            "PartitionID": "3" if uid == LPAR else str(int(uuid.UUID(uid)) % 1000 + 10),
            "PartitionType": "AIX/Linux",
            "PartitionState": "not activated",
            "DefaultProfileName": "default_profile",
            "Description": "",
            "PartitionMemoryConfiguration": {"CurrentMemory": "0"},
            "PartitionProcessorConfiguration": {"CurrentProcessingUnits": "0.0"},
            "PartitionIOConfiguration": {"UnknownFutureIO": "preserve"},
        }
        self.entries[uid] = r
        self.profiles[uid] = {}
        for index in range(profiles):
            pid = str(uuid.uuid5(uuid.UUID(uid), f"profile-{index}"))
            self.profiles[uid][pid] = {
                "ProfileName": "default_profile" if index == 0 else f"extra-{index}",
                "SettingID": str(index + 1),
                "Metadata": {"Atom": {"AtomID": pid, "AtomCreated": "before"}},
                "AssociatedPartition": {
                    "@attrs": {
                        "href": f"https://hmc.test:443/rest/api/uom/LogicalPartition/{uid}"
                    }
                },
                "ProfileMemory": {
                    "MinimumMemory": "512",
                    "DesiredMemory": "512",
                    "MaximumMemory": "1024",
                },
                "ProcessorAttributes": {
                    "HasDedicatedProcessors": "false",
                    "SharingMode": "capped",
                    "SharedProcessorConfiguration": {
                        "MinimumProcessingUnits": "0.05",
                        "DesiredProcessingUnits": "0.05",
                        "MaximumProcessingUnits": "0.05",
                        "MinimumVirtualProcessors": "1",
                        "DesiredVirtualProcessors": "1",
                        "MaximumVirtualProcessors": "1",
                    },
                },
                "IOConfigurationInstance": {"MaximumVirtualIOSlots": "8"},
            }
        return r

    def create(self):
        self.before_create = deepcopy(self.system)
        self.add().pop("Description")
        for group, key, delta in FIXTURE_OBSERVED_DELTAS:
            delta = self.deltas.get(key, delta)
            prior = self.system[group][key]
            text = prior["text"] if isinstance(prior, dict) else prior
            value = str(Decimal(text) + Decimal(delta))
            self.system[group][key] = (
                {**prior, "text": value} if isinstance(prior, dict) else value
            )

    def http(self, request):
        method, path = request.method, request.url.path
        self.requests.append((method, path))
        self.trace.append(("rest", method, path))
        if path.endswith("/Logon"):
            if method == "DELETE" and self.fixture_fault == "logout":
                return httpx.Response(500, text="synthetic logout refusal")
            return httpx.Response(
                200,
                text="<LogonResponse><X-API-Session>test-session</X-API-Session></LogonResponse>",
            )
        if self.fixture_fault == "response":
            return httpx.Response(200, content=b"x" * (arm.MIB + 1))
        if method == "PUT":
            if self.fallback:
                return httpx.Response(
                    self.fallback,
                    text="<HttpErrorResponse><Message>REST0001</Message></HttpErrorResponse>",
                )
            self.create()
            if self.fixture_fault == "create":
                raise httpx.ReadTimeout("synthetic ambiguous creation")
            return httpx.Response(
                200, text=self.body("LogicalPartition", LPAR, self.entries[LPAR])
            )
        if method == "DELETE":
            assert path.endswith(LPAR)
            del self.entries[LPAR], self.profiles[LPAR]
            self.system = deepcopy(self.before_create)
            if self.fixture_fault == "delete":
                raise httpx.ReadTimeout("synthetic ambiguous deletion")
            return httpx.Response(204)
        if path.endswith("/ManagedSystem/quick/All"):
            if (
                self.name_fallback
                and self.name_failure_pending
                and not self.null_pending
            ):
                self.name_failure_pending = False
                self.name_failures += 1
                return httpx.Response(500, text="synthetic ownership name fallback")
            self.null_pending = False
            return httpx.Response(
                200,
                json=[{"UUID": SYS, "SystemName": "system-a", "State": "operating"}],
            )
        if path.endswith("/quick/PartitionState"):
            if self.fixture_fault == "late-delete":
                self.entries[LPAR]["PartitionIOConfiguration"]["UnknownFutureIO"] = (
                    "drift"
                )
            return httpx.Response(200, text="not activated")
        if path.endswith("/quick/SystemName"):
            return httpx.Response(
                500 if self.name_fallback else 200, json={"SystemName": "system-a"}
            )
        if path.endswith(f"/ManagedSystem/{SYS}") and self.sequence:
            self.system = self.sequence.pop(0)
        if path.endswith(f"/ManagedSystem/{SYS}"):
            if self.null_property:
                self.null_pending = True
                return httpx.Response(500, text="Nested path contains null property")
            body = self.body("ManagedSystem", SYS, self.system)
        elif "/ManagedSystem/search/" in path or path.endswith("/ManagedSystem"):
            body = feed([self.body("ManagedSystem", SYS, self.system)], path)
        elif path.endswith("LogicalPartitionProfile"):
            uid = path.split("/")[-2]
            body = feed(
                [
                    self.body("LogicalPartitionProfile", p, r)
                    for p, r in self.profiles[uid].items()
                ],
                path,
            )
        elif "LogicalPartitionProfile" in path:
            uid, pid = path.split("/")[5], path.split("/")[-1]
            body = self.body("LogicalPartitionProfile", pid, self.profiles[uid][pid])
        elif path.endswith("/VirtualIOServer"):
            body = feed([], path)
        elif path.endswith("/LogicalPartition"):
            body = feed(
                [
                    self.body("LogicalPartition", uid, r)
                    for uid, r in self.entries.items()
                ],
                path,
            )
        elif path.split("/")[-1] in self.entries:
            uid = path.split("/")[-1]
            body = self.body("LogicalPartition", uid, self.entries[uid])
        else:
            raise AssertionError((method, path))
        return httpx.Response(200, text=body, headers={"ETag": "stable"})

    async def ssh(
        self, config, command, include_stderr, *, shown, max_output_bytes=None
    ):
        words = shlex.split(command)
        self.trace.append(("ssh", command))
        assert max_output_bytes == arm.MIB
        if words[0] in ("mksyscfg", "chsyscfg"):
            self.commands.append(command)
            values = dict(
                v.split("=", 1)
                for v in next(csv.reader([words[words.index("-i") + 1]]))
            )
            assert values["name"] == self.packet["fixture_name"]
            if words[0] == "mksyscfg":
                self.create()
            else:
                assert set(values) == {"name", "description"}
                self.description = values["description"]
                self.entries[LPAR]["Description"] = self.description
            if self.fixture_fault in ("native", "stamp"):
                raise TimeoutError("synthetic unknown native outcome")
            return ""
        if words[:3] == ["lssyscfg", "-r", "sys"] and words[-1] != "type_model":
            self.commands.append(command)
            return SYS + ",system-a\n"
        if (
            LPAR in self.entries
            and not self.description
            and "--rsubtype" in words
            and words[words.index("--rsubtype") + 1] == "vnic"
        ):
            self.name_failure_pending = True
        output = await super().ssh(
            config,
            command,
            include_stderr,
            shown=shown,
            max_output_bytes=max_output_bytes,
        )
        return output.replace("client-a", self.packet["fixture_name"])

    @property
    def fixture_writes(self):
        return [
            r
            for r in self.trace
            if (
                r[0] == "rest"
                and r[1] in ("PUT", "DELETE")
                and not r[2].endswith("/Logon")
            )
            or (r[0] == "ssh" and shlex.split(r[1])[0] in ("mksyscfg", "chsyscfg"))
        ]


@pytest.fixture
def fixture_wire(monkeypatch, fixture_packet, tmp_path):
    w = FixtureWire(fixture_packet)
    tmp_path.chmod(0o700)
    monkeypatch.setattr(transport, "_run_hmc_command", w.ssh)
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(w.http)
        ),
    )
    monkeypatch.setattr(arm, "_revision", lambda: ("a" * 40, True))
    monkeypatch.setattr(arm, "_SETTLE_INTERVAL", 0)
    return w


async def fixture_prepare(w, p, tmp_path):
    ready = await arm.preflight(w.client(), p, tmp_path / "preflight")
    assert ready["status"] == "READY", ready
    assert (await arm.recover(w.client(), p, ready))["status"] == "UNCHANGED"
    p["baseline_sha256"] = ready["baseline_sha256"]
    result = await arm.capture(w.client(), p, tmp_path / "prepare")
    return result


def fixture_cleanup_packet(p, tmp_path):
    return p | {
        "action": "cleanup",
        "baseline_sha256": None,
        "prepare_journal": str(tmp_path / "prepare" / "results.json"),
    }


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", True),
        ("purpose", "update-mode-source"),
        ("action", "delete"),
        ("fixture_name", "existing"),
        ("caller_token", "different"),
        ("expires_at", True),
        ("allow_fixture_effect", False),
        ("exclusive_writer_window", 1),
        ("baseline_sha256", "bad"),
        ("source_declaration", ""),
        ("source_evidence", [{}]),
        ("prepare_journal", "/other"),
        ("extra", True),
    ],
)
def test_fixture_packet_rejects(fixture_packet, key, value):
    fixture_packet[key] = value
    with pytest.raises((ValueError, TypeError, KeyError)):
        arm.validate_packet(fixture_packet)


@pytest.mark.parametrize(
    "key,value",
    [
        ("MinimumProcessorUnitsPerVirtualProcessor", "0.1"),
        ("MinimumProcessorUnitsPerVirtualProcessor", "NaN"),
        ("CurrentAvailableSystemProcessorUnits", "0.01"),
        ("CurrentLogicalMemoryBlockSize", "0"),
        ("CurrentLogicalMemoryBlockSize", "48"),
        ("CurrentAvailableSystemMemory", "511"),
    ],
)
@pytest.mark.asyncio
async def test_fixture_observation_refuses_capacity(
    fixture_wire, fixture_packet, tmp_path, key, value
):
    container = (
        "AssociatedSystemMemoryConfiguration"
        if "Memory" in key
        else "AssociatedSystemProcessorConfiguration"
    )
    fixture_wire.system[container][key] = value
    result = await arm.preflight(
        fixture_wire.client(), fixture_packet, tmp_path / "read"
    )
    assert result["status"] == "MANUAL_RECOVERY"
    assert not fixture_wire.fixture_writes


@pytest.mark.parametrize(
    "fallback,null_property,name_fallback",
    [
        (False, False, False),
        (400, False, False),
        (406, False, False),
        (406, True, True),
    ],
)
@pytest.mark.asyncio
async def test_fixture_physical_lifecycle(
    fixture_wire, fixture_packet, tmp_path, fallback, null_property, name_fallback
):
    w, p = fixture_wire, fixture_packet
    w.fallback, w.null_property, w.name_fallback = (
        fallback,
        null_property,
        name_fallback,
    )
    for number in range(10, 14):
        w.add(str(uuid.UUID(int=number)), f"foreign-{number}", profiles=2)
    result = await fixture_prepare(w, p, tmp_path)
    assert result["status"] == "PREPARED", result
    assert (
        result["retained"]["target"]["resource"]["PartitionMemoryConfiguration"][
            "CurrentMemory"
        ]
        == "0"
    )
    assert (await arm.recover(w.client(), p, result))["status"] == "RETAINED"
    cleanup = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    assert ready["status"] == "READY", ready
    assert (await arm.recover(w.client(), cleanup, ready))["status"] == "UNCHANGED"
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    completed = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert completed["status"] == "CLEAN", completed
    assert (await arm.recover(w.client(), cleanup, completed))["status"] == "CLEAN"
    assert len(w.entries) == 4 and LPAR not in w.entries
    assert len(w.fixture_writes) == (4 if fallback else 3)
    assert w.name_failures == int(name_fallback)
    assert w.commands.count("lssyscfg -r sys -F uuid,name") == (
        2 if name_fallback else 1 if fallback else 0
    )
    for record in (ready, result, completed):
        assert record["complete"] and record["session"] == {
            "logged_on": True,
            "logged_off": True,
        }
        limits = arm.FIXTURE_LIMITS[record["stage"]]
        assert 0 < record["counts"]["rest"] <= limits[0]
        assert 0 < record["counts"]["ssh"] <= limits[1]
    sessions = []
    for item in w.trace:
        if item == ("rest", "PUT", "/rest/api/web/Logon"):
            sessions.append([])
        sessions[-1].append(item)
    stages = (
        "preflight",
        "recover",
        "prepare",
        "recover",
        "preflight",
        "recover",
        "cleanup",
        "recover",
    )
    assert len(sessions) == len(stages)
    physical = []
    for stage, trace in zip(stages, sessions, strict=True):
        counts = {
            kind: sum(item[0] == kind for item in trace) for kind in ("rest", "ssh")
        }
        assert trace[-1] == ("rest", "DELETE", "/rest/api/web/Logon")
        assert counts["rest"] <= arm.FIXTURE_LIMITS[stage][0]
        assert counts["ssh"] <= arm.FIXTURE_LIMITS[stage][1]
        physical.append({"stage": stage, **counts})
    print(
        json.dumps(
            {
                "fallback": fallback,
                "null_property": null_property,
                "name_fallback": name_fallback,
                "physical": physical,
            }
        )
    )


@pytest.mark.parametrize("fault", ["create", "native", "stamp", "logout", "response"])
@pytest.mark.asyncio
async def test_fixture_lifecycle_uncertainty_never_cleans(
    fixture_wire, fixture_packet, tmp_path, fault
):
    w, p = fixture_wire, fixture_packet
    ready = await arm.preflight(w.client(), p, tmp_path / "preflight")
    p["baseline_sha256"] = ready["baseline_sha256"]
    w.fixture_fault = fault
    w.fallback = 406 if fault == "native" else False
    result = await arm.capture(w.client(), p, tmp_path / "prepare")
    assert result["status"] == "MANUAL_RECOVERY" and not result["complete"]
    w.fixture_fault = None
    trace_start, effects = len(w.trace), len(w.fixture_writes)
    recovery = await arm._stage(w.client(), p, "recover", tmp_path / "recovery", result)
    assert recovery["status"] == "MANUAL_RECOVERY" and not recovery["complete"]
    assert recovery["recovery_observation_attempted"] and "observation" in recovery
    fresh = w.trace[trace_start:]
    assert any(row[:2] == ("rest", "GET") for row in fresh)
    assert any(row[0] == "ssh" and row[1].startswith("lshwres ") for row in fresh)
    assert len(w.fixture_writes) == effects
    saved = json.loads((tmp_path / "recovery" / "results.json").read_text())
    assert saved["observation"] == recovery["observation"] and not saved["complete"]
    assert not any(r[0:2] == ("rest", "DELETE") for r in w.fixture_writes)


@pytest.mark.parametrize(
    "drift", ["caller", "profile", "default", "io", "foreign", "vnics", "late-delete"]
)
@pytest.mark.asyncio
async def test_fixture_history_drift_disarms_delete(
    fixture_wire, fixture_packet, tmp_path, drift
):
    w, p = fixture_wire, fixture_packet
    foreign = w.add(str(uuid.UUID(int=10)), "foreign", profiles=2)
    prepared = await fixture_prepare(w, p, tmp_path)
    assert prepared["status"] == "PREPARED", prepared
    cleanup = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    if drift == "caller":
        w.description = w.entries[LPAR]["Description"] = OWNER
    elif drift == "profile":
        next(iter(w.profiles[LPAR].values()))["ProfileMemory"]["DesiredMemory"] = "1024"
    elif drift == "default":
        w.entries[LPAR]["DefaultProfileName"] = "other"
    elif drift == "io":
        w.entries[LPAR]["PartitionIOConfiguration"]["UnknownFutureIO"] = "changed"
    elif drift == "foreign":
        foreign["PartitionMemoryConfiguration"]["Unknown"] = "changed"
    elif drift == "vnics":
        w.created = True
    else:
        w.fixture_fault = drift
    result = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert result["status"] == "MANUAL_RECOVERY"
    assert LPAR in w.entries
    assert not any(r[0:2] == ("rest", "DELETE") for r in w.fixture_writes)


@pytest.mark.parametrize(
    "fault", ["incomplete", "unknown", "identity", "session", "signature"]
)
@pytest.mark.asyncio
async def test_fixture_history_original_required(
    fixture_wire, fixture_packet, tmp_path, fault
):
    w, p = fixture_wire, fixture_packet
    prepared = await fixture_prepare(w, p, tmp_path)
    assert prepared["status"] == "PREPARED", prepared
    if fault == "incomplete":
        prepared["complete"] = False
    elif fault == "unknown":
        prepared["effects"][-1]["settlement"] = "unknown"
    elif fault == "identity":
        prepared["returned"]["uuid"] = SYS
    elif fault == "session":
        prepared["session"]["logged_off"] = False
    else:
        prepared["effects"][-1]["signature"] = "different"
    arm.save(tmp_path / "prepare", prepared)
    cleanup = fixture_cleanup_packet(p, tmp_path)
    result = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    assert result["status"] == "MANUAL_RECOVERY" and LPAR in w.entries


@pytest.mark.parametrize("kind", ["create-rest", "create-native", "stamp", "delete"])
@pytest.mark.parametrize("exhaust", ["rest", "ssh", "time", "expiry", "save"])
def test_fixture_budget_post_save(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, kind, exhaust
):
    p = fixture_packet
    output = tmp_path / "journal"
    output.mkdir(mode=0o700)
    effects = (
        []
        if kind in ("create-rest", "delete")
        else [
            {
                "kind": "create-rest",
                "settlement": "refused" if kind == "create-native" else "acknowledged",
            }
        ]
    )
    document = {"baseline": {"system": {"name": "system-a"}}, "effects": effects}
    b = arm._FixtureBudget(
        fixture_wire.client(),
        p,
        "cleanup" if kind == "delete" else "prepare",
        document,
        output,
    )
    b.captured = {"uuid": LPAR}
    b.qualified = {}
    original = arm.save

    def delayed(path, value):
        original(path, value)
        if exhaust in ("rest", "ssh"):
            b.counts[exhaust] = b.rest_limit if exhaust == "rest" else b.ssh_limit
        elif exhaust == "time":
            b.deadline = time.monotonic() + 29
        elif exhaust == "expiry":
            p["expires_at"] = int(time.time()) - 1
        else:
            raise OSError("synthetic intent save failure")

    monkeypatch.setattr(arm, "save", delayed)
    with pytest.raises((ValueError, OSError)):
        b.intent(kind, b.signature(kind))
    assert not fixture_wire.fixture_writes
    assert document["effects"][-1]["settlement"] == "unknown"


@pytest.mark.asyncio
async def test_fixture_history_delete_uncertain_remains_uncertain(
    fixture_wire, fixture_packet, tmp_path
):
    w, p = fixture_wire, fixture_packet
    assert (await fixture_prepare(w, p, tmp_path))["status"] == "PREPARED"
    cleanup = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    w.fixture_fault = "delete"
    result = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert LPAR not in w.entries and result["status"] == "MANUAL_RECOVERY"
    w.fixture_fault = None
    trace_start, effects = len(w.trace), len(w.fixture_writes)
    recovery = await arm._stage(
        w.client(), cleanup, "recover", tmp_path / "recovery", result
    )
    assert recovery["status"] == "MANUAL_RECOVERY" and not recovery["complete"]
    assert recovery["recovery_observation_attempted"] and "observation" in recovery
    fresh = w.trace[trace_start:]
    assert any(row[:2] == ("rest", "GET") for row in fresh)
    assert any(row[0] == "ssh" and row[1].startswith("lshwres ") for row in fresh)
    assert len(w.fixture_writes) == effects
    saved = json.loads((tmp_path / "recovery" / "results.json").read_text())
    assert saved["observation"] == recovery["observation"] and not saved["complete"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["minimum", "memory", "state", "type", "default", "mode"]
)
@pytest.mark.parametrize("attributed", [False, True])
async def test_fixture_observation_scalar_shape(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, field, attributed
):
    w, p = fixture_wire, fixture_packet

    def shape(text):
        return (
            {"@attrs": {"ksv": "V1_0"}, "text": text}
            if attributed
            else {"text": text, "unexpected": "not-a-scalar"}
        )

    if field == "minimum":
        w.system["AssociatedSystemProcessorConfiguration"][
            "MinimumProcessorUnitsPerVirtualProcessor"
        ] = shape("0.05")
    else:
        add = w.add

        def shaped(*args, **kwargs):
            resource = add(*args, **kwargs)
            if field == "memory":
                next(iter(w.profiles[LPAR].values()))["ProfileMemory"][
                    "DesiredMemory"
                ] = shape("512")
            elif field == "mode":
                next(iter(w.profiles[LPAR].values()))["ProcessorAttributes"][
                    "SharingMode"
                ] = shape("capped")
            else:
                key = {
                    "state": "PartitionState",
                    "type": "PartitionType",
                    "default": "DefaultProfileName",
                }[field]
                resource[key] = shape(resource[key])
            return resource

        monkeypatch.setattr(w, "add", shaped)
    ready = await arm.preflight(w.client(), p, tmp_path / "scalar-preflight")
    if field == "minimum" and not attributed:
        assert ready["status"] == "MANUAL_RECOVERY" and not w.fixture_writes
        return
    assert ready["status"] == "READY", ready
    p["baseline_sha256"] = ready["baseline_sha256"]
    result = await arm.capture(w.client(), p, tmp_path / "scalar-capture")
    assert result["status"] == ("PREPARED" if attributed else "MANUAL_RECOVERY"), result
    assert len(w.fixture_writes) == (2 if attributed else 1)
    if not attributed:
        assert [e["kind"] for e in result["effects"]] == ["create-rest"]


def fixture_input(path, value):
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return str(path)


async def fixture_sources(w, p, source_packet, tmp_path, count):
    records = []
    cases = (
        "vlan-replace-all",
        "vlan-replace-none",
        "vlan-remove-last",
        "mac-replace-all",
        "mac-replace-none",
        "mac-remove-last",
    )
    for index, case in enumerate(cases[:count]):
        source = deepcopy(source_packet)
        source.update(owner_token=p["caller_token"], case=case, baseline_sha256=None)
        w.updated = False
        w.source_values = {
            "allowed_vlan_ids": "2",
            "allowed_os_mac_addrs": "001122334455",
        }
        ready = await arm.preflight(
            w.client(), source, tmp_path / f"source-{index}-preflight"
        )
        assert ready["status"] == "READY", ready
        source["baseline_sha256"] = ready["baseline_sha256"]
        capture = await arm.capture(w.client(), source, tmp_path / f"source-{index}")
        assert capture["status"] == "CLEAN", capture
        recovery = await arm.recover(w.client(), source, capture)
        assert recovery["status"] == "CLEAN", recovery
        records.append(
            {
                "packet": fixture_input(tmp_path / f"source-{index}.json", source),
                "capture": str(tmp_path / f"source-{index}" / "results.json"),
                "recovery": fixture_input(
                    tmp_path / f"source-{index}-recovery.json", recovery
                ),
            }
        )
    return records


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "combined",
        "missing",
        "partial",
        "unknown",
        "binding",
        "recovery",
        "no-source",
        "bytes",
    ],
)
@pytest.mark.asyncio
async def test_fixture_history_source_records(
    fixture_wire, fixture_packet, source_packet, tmp_path, fault
):
    w, p = fixture_wire, fixture_packet
    if fault == "combined":
        w.fallback, w.null_property, w.name_fallback = 406, True, True
        fault = None
    for number in range(10, 14):
        w.add(str(uuid.UUID(int=number)), f"foreign-{number}", profiles=2)
    assert (await fixture_prepare(w, p, tmp_path))["status"] == "PREPARED"
    records = await fixture_sources(
        w, p, source_packet, tmp_path, 6 if fault is None else 1
    )
    cleanup = fixture_cleanup_packet(p, tmp_path) | {
        "source_declaration": "complete-set",
        "source_evidence": records,
    }
    if fault == "missing":
        cleanup["source_evidence"] = []
    elif fault == "no-source":
        cleanup["source_declaration"] = "none-invoked"
    elif fault:
        key = (
            "recovery"
            if fault == "recovery"
            else "packet"
            if fault == "binding"
            else "capture"
        )
        path = Path(records[0][key])
        record = json.loads(path.read_text())
        if fault == "partial":
            record["complete"] = False
        elif fault == "unknown":
            record["source"]["submission"] = "unknown"
        elif fault == "binding":
            record["owner_token"] = "other-caller"
        elif fault == "recovery":
            record["session"]["logged_off"] = False
        if fault == "bytes":
            path.write_bytes(b" " * (5 * arm.MIB + 1))
        else:
            fixture_input(path, record)
    if fault in ("missing", "no-source"):
        with pytest.raises(ValueError):
            arm.validate_packet(cleanup)
        return
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    if fault:
        assert ready["status"] == "MANUAL_RECOVERY", ready
        assert LPAR in w.entries
        return
    assert ready["status"] == "READY", ready
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    result = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert result["status"] == "CLEAN", result
    assert len(result["source_baselines"]) == 6
    assert (await arm.recover(w.client(), cleanup, result))["status"] == "CLEAN"


@pytest.mark.parametrize("kind", ["create-rest", "create-native", "stamp", "delete"])
@pytest.mark.asyncio
async def test_fixture_budget_physical_intent_delay(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, kind
):
    w, p = fixture_wire, fixture_packet
    w.fallback = 406 if kind == "create-native" else False
    if kind == "delete":
        assert (await fixture_prepare(w, p, tmp_path))["status"] == "PREPARED"
        p = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), p, tmp_path / "delay-preflight")
    p["baseline_sha256"] = ready["baseline_sha256"]
    original, clock = arm.save, time.monotonic
    dispatched = len(w.fixture_writes)

    def delayed(path, document):
        original(path, document)
        if document.get("effects") and document["effects"][-1] == {
            "kind": kind,
            "signature": document["effects"][-1]["signature"],
            "settlement": "unknown",
        }:
            monkeypatch.setattr(arm.time, "monotonic", lambda: clock() + 271)

    monkeypatch.setattr(arm, "save", delayed)
    result = await arm.capture(w.client(), p, tmp_path / "delay-capture")
    assert result["status"] == "MANUAL_RECOVERY"
    permitted_prefix = {"create-rest": 0, "create-native": 1, "stamp": 1, "delete": 0}[
        kind
    ]
    assert len(w.fixture_writes) - dispatched == permitted_prefix
    assert result["session"]["logged_off"]


@pytest.mark.asyncio
async def test_fixture_budget_oversized_intent_preserves_journal(
    fixture_wire, fixture_packet, tmp_path, monkeypatch
):
    w, p = fixture_wire, fixture_packet
    ready = await arm.preflight(w.client(), p, tmp_path / "preflight")
    p["baseline_sha256"] = ready["baseline_sha256"]
    original = arm.save

    def enlarged(path, document):
        if document.get("effects"):
            oversized = document | {"padding": "x" * (5 * arm.MIB)}
            original(path, oversized)
        else:
            original(path, document)

    monkeypatch.setattr(arm, "save", enlarged)
    with pytest.raises(ValueError, match="five MiB"):
        await arm.capture(w.client(), p, tmp_path / "capture")
    previous = json.loads((tmp_path / "capture" / "results.json").read_text())
    assert not previous["complete"] and previous["effects"] == []
    assert not w.fixture_writes


@pytest.mark.parametrize("kind", ["rest", "ssh"])
def test_fixture_budget_exact_count_and_logout(fixture_wire, fixture_packet, kind):
    b = arm._FixtureBudget(fixture_wire.client(), fixture_packet, "prepare", {}, None)
    limit = b.rest_limit - 1 if kind == "rest" else b.ssh_limit
    for _ in range(limit):
        assert b.take(kind) > 0
    with pytest.raises(ValueError):
        b.take(kind)
    if kind == "rest":
        assert b.take("rest", logout=True) > 0
        with pytest.raises(ValueError):
            b.take("rest", logout=True)


def description_boundaries(
    wire, monkeypatch, ending, attributed, *, suffix="", late=False
):
    request, native = wire.http, wire.ssh

    def http(request_value):
        response = request(request_value)
        if (
            attributed and (not late or (wire.updated and len(wire.requests) >= 17))
        ) and ("Description" in response.text):
            root = ET.fromstring(response.text)
            for node in root.iter():
                if node.tag == N + "Description" and node.text:
                    node.set("ksv", "V1_6_0")
            return httpx.Response(
                response.status_code,
                content=ET.tostring(root),
                headers={
                    k: v
                    for k, v in response.headers.items()
                    if k.lower() != "content-length"
                },
            )
        return response

    async def ssh(config, command, *args, **kwargs):
        result = await native(config, command, *args, **kwargs)
        if (shlex.split(command)[-1] == "description") and (
            not late or (wire.updated and len(wire.requests) >= 17)
        ):
            return result + suffix + ending
        return result

    monkeypatch.setattr(wire, "http", http)
    monkeypatch.setattr(transport, "_run_hmc_command", ssh)


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize(
    "ending,attributed", [("", False), ("\n", False), ("\r\n", True), ("", True)]
)
@pytest.mark.asyncio
async def test_description_real_lifecycle(
    version,
    ending,
    attributed,
    wire,
    source_wire,
    fixture_wire,
    packet,
    source_packet,
    fixture_packet,
    monkeypatch,
    tmp_path,
):
    w, p = {
        1: (wire, packet),
        2: (source_wire, source_packet),
        3: (fixture_wire, fixture_packet),
    }[version]
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(w.http)
        ),
    )
    description_boundaries(w, monkeypatch, ending, attributed)
    if version == 3:
        result = await fixture_prepare(w, p, tmp_path)
        assert result["status"] == "PREPARED", result
        assert result["retained"]["native_description_raw"].endswith(ending)
        assert (await arm.recover(w.client(), p, result))["status"] == "RETAINED"
        p = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), p, tmp_path / "description-preflight")
    assert ready["status"] == "READY", ready
    p["baseline_sha256"] = ready["baseline_sha256"]
    result = await arm.capture(w.client(), p, tmp_path / "description-capture")
    assert result["status"] == "CLEAN", result
    assert (await arm.recover(w.client(), p, result))["status"] == "CLEAN"


@pytest.mark.parametrize("suffix", [" ", "\n\n", "\nother", "\r", "\t", "changed"])
@pytest.mark.asyncio
async def test_description_bad_native_refuses(
    source_wire, source_packet, tmp_path, monkeypatch, suffix
):
    description_boundaries(source_wire, monkeypatch, "", False, suffix=suffix)
    result = await arm.preflight(
        source_wire.client(), source_packet, tmp_path / "description-preflight"
    )
    assert result["status"] == "MANUAL_RECOVERY" and not source_wire.writes


@pytest.mark.parametrize(
    "value",
    [
        None,
        1,
        [],
        {"text": "owner"},
        {"@attrs": {}, "text": []},
        {"@attrs": {"ksv": []}, "text": "owner"},
        {"@attrs": {}, "text": "owner", "child": "data"},
    ],
)
def test_description_bad_rest_leaf_refuses(value):
    with pytest.raises((ValueError, TypeError)):
        arm._description_text(value)


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.asyncio
async def test_description_fresh_removal(
    source_wire, source_packet, tmp_path, monkeypatch, changed
):
    description_boundaries(
        source_wire,
        monkeypatch,
        "\n",
        True,
        suffix="changed" if changed else "",
        late=True,
    )
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == ("MANUAL_RECOVERY" if changed else "CLEAN"), result
    assert len(source_wire.writes) == (2 if changed else 3)


def test_fixture_packet_accepts_explicit_prepare(fixture_packet):
    arm.validate_packet(fixture_packet)


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.asyncio
async def test_logout_transport_warning_stays_private(
    version,
    wire,
    source_wire,
    fixture_wire,
    packet,
    source_packet,
    fixture_packet,
    monkeypatch,
    tmp_path,
    caplog,
):
    w, p = {
        1: (wire, packet),
        2: (source_wire, source_packet),
        3: (fixture_wire, fixture_packet),
    }[version]
    native_http = w.http

    def http(request):
        if request.method == "DELETE" and request.url.path.endswith("/Logon"):
            raise httpx.ReadTimeout("synthetic transport failure")
        return native_http(request)

    monkeypatch.setattr(transport, "_run_hmc_command", w.ssh)
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(http)
        ),
    )
    client = w.client()
    output = tmp_path / "logout-preflight"
    result = await arm.preflight(client, p, output)
    assert result["status"] == "MANUAL_RECOVERY" and not result["complete"]
    if version != 1:
        assert result["session"] == {"logged_on": True, "logged_off": False}
    assert client._http.is_closed
    assert "hmc.test" not in caplog.text
    assert any("HMC logoff to hmc.test failed" in item for item in result["warnings"])
    saved = json.loads((output / "results.json").read_text())
    assert saved["warnings"] == result["warnings"] and not saved["complete"]
    arm.client_core._logger.warning("outside bounded procedure")
    assert "outside bounded procedure" in caplog.text


@pytest.mark.parametrize("group,key,delta", FIXTURE_OBSERVED_DELTAS)
@pytest.mark.parametrize("bad", [None, "NaN", "-1", {"text": "3", "Child": "bad"}])
@pytest.mark.parametrize("stage", ["preflight", "capture"])
@pytest.mark.asyncio
async def test_fixture_accounting_unavailable_before_create(
    fixture_wire, fixture_packet, tmp_path, group, key, delta, bad, stage
):
    w, p = fixture_wire, fixture_packet
    if stage == "capture":
        ready = await arm.preflight(w.client(), p, tmp_path / "ready")
        assert ready["status"] == "READY"
        p["baseline_sha256"] = ready["baseline_sha256"]
    if bad is None:
        w.system[group].pop(key)
    else:
        w.system[group][key] = bad
    result = await getattr(arm, stage)(w.client(), p, tmp_path / "refused")
    assert result["status"] == "MANUAL_RECOVERY" and not result["complete"]
    assert not w.fixture_writes


@pytest.mark.parametrize("group,key,delta", FIXTURE_OBSERVED_DELTAS)
@pytest.mark.asyncio
async def test_fixture_accounting_wrong_delta_disarms_stamp(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, group, key, delta
):
    w = fixture_wire
    create = w.create

    def changed_create():
        create()
        w.system[group][key] = str(Decimal(w.system[group][key]) + 1)

    monkeypatch.setattr(w, "create", changed_create)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "MANUAL_RECOVERY"
    assert [e["kind"] for e in result["effects"]] == ["create-rest"]
    assert len(w.fixture_writes) == 1 and LPAR in w.entries


def hypervisor_deltas(hypervisor, current=None, pending=None):
    available = -(512 + hypervisor)
    return {
        "MemoryUsedByHypervisor": str(hypervisor),
        "CurrentAvailableSystemMemory": str(available if current is None else current),
        "PendingAvailableSystemMemory": str(available if pending is None else pending),
    }


@pytest.mark.parametrize(
    "block,hypervisor",
    [("16", 0), ("16", 32), ("16", 48), ("16", 64), ("32", 32), ("32", 64)],
)
@pytest.mark.asyncio
async def test_fixture_accounting_accepts_bounded_hypervisor(
    fixture_wire, fixture_packet, tmp_path, block, hypervisor
):
    w = fixture_wire
    w.system["AssociatedSystemMemoryConfiguration"]["CurrentLogicalMemoryBlockSize"] = (
        block
    )
    w.deltas = hypervisor_deltas(hypervisor)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "PREPARED", result.get("reason")
    assert (await arm.recover(w.client(), fixture_packet, result))[
        "status"
    ] == "RETAINED"


@pytest.mark.parametrize(
    "block,deltas",
    [
        ("16", hypervisor_deltas(80)),
        ("16", hypervisor_deltas(24)),
        ("16", hypervisor_deltas(-16)),
        ("32", hypervisor_deltas(48)),
        ("16", hypervisor_deltas(32, current=-560)),
        ("16", hypervisor_deltas(32, pending=-560)),
        ("16", hypervisor_deltas(32, current=-528, pending=-528)),
    ],
)
@pytest.mark.asyncio
async def test_fixture_accounting_refuses_unbounded_hypervisor(
    fixture_wire, fixture_packet, tmp_path, block, deltas
):
    w = fixture_wire
    w.system["AssociatedSystemMemoryConfiguration"]["CurrentLogicalMemoryBlockSize"] = (
        block
    )
    w.deltas = deltas
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "MANUAL_RECOVERY"
    assert [e["kind"] for e in result["effects"]] == ["create-rest"]
    assert len(w.fixture_writes) == 1 and LPAR in w.entries


@pytest.mark.asyncio
async def test_fixture_accounting_refuses_worst_case_pending_memory(
    fixture_wire, fixture_packet, tmp_path
):
    w = fixture_wire
    w.system["AssociatedSystemMemoryConfiguration"]["PendingAvailableSystemMemory"] = (
        "570"
    )
    result = await arm.preflight(w.client(), fixture_packet, tmp_path / "read")
    assert result["status"] == "MANUAL_RECOVERY"
    assert not w.fixture_writes


@pytest.mark.asyncio
async def test_fixture_accounting_refuses_hypervisor_change_during_stamp(
    fixture_wire, fixture_packet, tmp_path, monkeypatch
):
    w = fixture_wire
    stamp = arm.lpar_core.stamp_created_lpar_ownership

    async def shifted_stamp(*args, **kwargs):
        result = await stamp(*args, **kwargs)
        memory = w.system["AssociatedSystemMemoryConfiguration"]
        memory["MemoryUsedByHypervisor"] = str(
            Decimal(memory["MemoryUsedByHypervisor"]) + 16
        )
        for key in ("CurrentAvailableSystemMemory", "PendingAvailableSystemMemory"):
            memory[key] = str(Decimal(memory[key]) - 16)
        return result

    monkeypatch.setattr(arm.lpar_core, "stamp_created_lpar_ownership", shifted_stamp)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "MANUAL_RECOVERY"
    assert result["reason"] == "fixture allocation changed during ownership stamping"
    assert (await arm.recover(w.client(), fixture_packet, result))[
        "status"
    ] == "MANUAL_RECOVERY"


@pytest.mark.asyncio
async def test_fixture_recovery_refuses_journal_with_stamp_allocation_change(
    fixture_wire, fixture_packet, tmp_path
):
    w = fixture_wire
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "PREPARED"
    for memory in (
        w.system["AssociatedSystemMemoryConfiguration"],
        result["retained"]["snapshot"]["system"]["memory"],
    ):
        memory["MemoryUsedByHypervisor"] = str(
            Decimal(memory["MemoryUsedByHypervisor"]) + 16
        )
        for key in ("CurrentAvailableSystemMemory", "PendingAvailableSystemMemory"):
            memory[key] = str(Decimal(memory[key]) - 16)
    recovered = await arm.recover(w.client(), fixture_packet, result)
    assert recovered["status"] == "MANUAL_RECOVERY"
    assert recovered["reason"] == "fixture allocation changed during ownership stamping"


@pytest.mark.parametrize("drift", ["none", "attributes", "shape", "unknown"])
@pytest.mark.asyncio
async def test_fixture_accounting_attributed_preservation(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, drift
):
    w = fixture_wire
    for group, key, _delta in FIXTURE_OBSERVED_DELTAS:
        w.system[group][key] = {"@attrs": {"ksv": "V1_0"}, "text": w.system[group][key]}
    create = w.create

    def changed_create():
        create()
        memory = w.system["AssociatedSystemMemoryConfiguration"]
        if drift == "attributes":
            memory["MemoryUsedByHypervisor"]["@attrs"] = {"ksv": "V1_1"}
        elif drift == "shape":
            memory["MemoryUsedByHypervisor"] = memory["MemoryUsedByHypervisor"]["text"]
        elif drift == "unknown":
            memory["UnknownAllocationField"] = "changed"

    monkeypatch.setattr(w, "create", changed_create)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == ("PREPARED" if drift == "none" else "MANUAL_RECOVERY")
    assert len(w.fixture_writes) == (2 if drift == "none" else 1)
    if drift == "none":
        assert (await arm.recover(w.client(), fixture_packet, result))[
            "status"
        ] == "RETAINED"
        assert "Description" not in result["before_stamp"]["target"]["resource"]


@pytest.mark.parametrize(
    "rest,native",
    [
        (None, ""),
        ("foreign", ""),
        ("foreign", "foreign"),
        ({"@attrs": {"ksv": "V1_0"}, "Child": "bad"}, ""),
        ("", "\n\n"),
    ],
)
@pytest.mark.asyncio
async def test_fixture_fresh_description_refuses(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, rest, native
):
    w = fixture_wire
    create = w.create

    def changed_create():
        create()
        w.entries[LPAR]["Description"] = rest
        w.description = native

    monkeypatch.setattr(w, "create", changed_create)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "MANUAL_RECOVERY"
    assert [e["kind"] for e in result["effects"]] == ["create-rest"]
    assert len(w.fixture_writes) == 1


@pytest.mark.parametrize("fault", ["native", "reported", "rest", "owned-absence"])
@pytest.mark.asyncio
async def test_fixture_fresh_description_history_stays_strict(
    fixture_wire, fixture_packet, tmp_path, fault
):
    w, p = fixture_wire, fixture_packet
    result = await fixture_prepare(w, p, tmp_path)
    assert result["status"] == "PREPARED"
    if fault == "owned-absence":
        w.entries[LPAR].pop("Description")
        with pytest.raises(TypeError):
            arm._fixture_description(w.entries[LPAR], w.description)
        cleanup = fixture_cleanup_packet(p, tmp_path)
        refused = await arm.preflight(
            w.client(), cleanup, tmp_path / "cleanup-preflight"
        )
        assert refused["status"] == "MANUAL_RECOVERY"
    else:
        forged = json.loads(json.dumps(result))
        before = forged["before_stamp"]
        if fault == "native":
            before["native_description_raw"] = "foreign"
        elif fault == "reported":
            before["description"] = "foreign"
        else:
            before["target"]["resource"]["Description"] = "foreign"
            before["snapshot"]["partitions"][LPAR]["resource"]["Description"] = (
                "foreign"
            )
        with pytest.raises((ValueError, TypeError)):
            arm._fixture_prepared(w.client(), p, forged)
    assert len(w.fixture_writes) == 2


@pytest.mark.asyncio
async def test_fixture_accounting_cleanup_lag_remains_manual(
    fixture_wire, fixture_packet, tmp_path, monkeypatch
):
    w, p = fixture_wire, fixture_packet
    prepared = await fixture_prepare(w, p, tmp_path)
    cleanup = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    held_system = deepcopy(w.system)
    http = w.http

    def lagged_delete(request):
        response = http(request)
        if request.method == "DELETE" and request.url.path.endswith(LPAR):
            for group, key, _delta in FIXTURE_OBSERVED_DELTAS:
                if key != "CurrentAssignedMemoryToPartitions":
                    w.system[group][key] = held_system[group][key]
        return response

    monkeypatch.setattr(w, "http", lagged_delete)
    completed = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert completed["status"] == "MANUAL_RECOVERY" and not completed["complete"]
    assert LPAR not in w.entries and len(w.fixture_writes) == 3
    w.system = deepcopy(w.before_create)
    recovered = await arm.recover(w.client(), cleanup, completed)
    assert recovered["status"] == "MANUAL_RECOVERY" and not recovered["complete"]
    assert recovered["observation"] == prepared["baseline"]
    assert len(w.fixture_writes) == 3


@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
@pytest.mark.asyncio
async def test_fixture_fresh_description_explicit_empty_still_valid(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, ending
):
    w = fixture_wire
    create = w.create

    def empty_create():
        create()
        w.entries[LPAR]["Description"] = ""
        w.description = ending

    monkeypatch.setattr(w, "create", empty_create)
    result = await fixture_prepare(w, fixture_packet, tmp_path)
    assert result["status"] == "PREPARED", result


@pytest.mark.parametrize("before_stamp", [False, True])
def test_fixture_description_present_null_refused(before_stamp):
    with pytest.raises(TypeError):
        arm._fixture_description({"Description": None}, "", before_stamp=before_stamp)


class UnprintableSubmissionError(Exception):
    def __str__(self):
        raise ValueError("broken diagnostic renderer")


class MetadataSubmissionError(RuntimeError):
    remote_nonzero_completed = True
    remote_refusal_code = "HSCL1234"


def _inject_submission_error(monkeypatch, wire, error):
    original = wire.ssh

    async def ssh(config, command, include_stderr, *, shown, max_output_bytes=None):
        tokens = shlex.split(command)
        if tokens[0] == "chhwres" and tokens[tokens.index("-o") + 1] == "s":
            wire.commands.append(command)
            wire.updated = True
            raise error
        return await original(
            config,
            command,
            include_stderr,
            shown=shown,
            max_output_bytes=max_output_bytes,
        )

    monkeypatch.setattr(transport, "_run_hmc_command", ssh)


@pytest.mark.parametrize(
    "text,expected,truncated",
    [
        ("", "", False),
        ("x" * 65536, "x" * 65536, False),
        ("x" * 65537, "x" * 65536, True),
        ("é" * 32768, "é" * 32768, False),
        ("é" * 32768 + "x", "é" * 32768, True),
        ("x" * 65535 + "é", "x" * 65535, True),
        ("😀" * 16384, "😀" * 16384, False),
        ("😀" * 16385, "😀" * 16384, True),
        ("bad\ud800text", "bad?text", False),
        ("x" * 65535 + "\ud800" + "z", "x" * 65535 + "?", True),
    ],
    ids=[
        "empty",
        "ascii-limit",
        "ascii-over",
        "two-byte-limit",
        "two-byte-over",
        "split-codepoint",
        "four-byte-limit",
        "four-byte-over",
        "surrogate",
        "surrogate-over",
    ],
)
def test_submission_error_utf8_bound(text, expected, truncated):
    detail = arm._source_submission_error(ValueError(text))
    assert detail == {
        "type": "ValueError",
        "message": expected,
        "truncated": truncated,
        "remote_nonzero_completed": False,
        "remote_refusal_code": None,
    }
    assert len(detail["message"].encode("utf-8")) <= 65536


@pytest.mark.parametrize(
    "kind", ["coded", "opaque", "signal", "timeout", "generic", "unprintable"]
)
@pytest.mark.asyncio
async def test_submission_error_native_provenance(
    source_wire, source_packet, tmp_path, monkeypatch, kind
):
    w, p = source_wire, source_packet
    await prepare(w, p, tmp_path)
    if kind in ("coded", "opaque", "signal"):
        process = transport.asyncssh.ProcessError(
            env={},
            command="synthetic command",
            subsystem=None,
            exit_status=None if kind == "signal" else 1,
            exit_signal=("TERM", False, "", "") if kind == "signal" else None,
            returncode=-15 if kind == "signal" else 1,
            stdout="HSCL1234 PRIVATE-DIAGNOSTIC"
            if kind != "opaque"
            else "PRIVATE-DIAGNOSTIC",
            stderr="",
        )
        error = transport._process_error("synthetic command", process)
    elif kind == "timeout":
        error = transport._command_timeout_error(w.config(), "PRIVATE-DIAGNOSTIC")
    elif kind == "generic":
        error = MetadataSubmissionError("HSCL1234 PRIVATE-DIAGNOSTIC")
    else:
        error = UnprintableSubmissionError()
    _inject_submission_error(monkeypatch, w, error)
    output = tmp_path / "capture"
    result = await arm.capture(w.client(), p, output)
    source = result["source"]
    detail = source["submission_error"]
    assert detail["type"] == type(error).__name__ and not detail["truncated"]
    assert detail["message"] == (
        "<unprintable exception message>" if kind == "unprintable" else str(error)
    )
    assert detail["remote_nonzero_completed"] is (kind in ("coded", "opaque"))
    assert detail["remote_refusal_code"] == ("HSCL1234" if kind == "coded" else None)
    assert source["submission"] == ("rejected" if kind == "coded" else "unknown")
    assert source["qualification"] == ("refused" if kind == "coded" else "unresolved")
    assert source["remote_refusal_code"] == ("HSCL1234" if kind == "coded" else None)
    assert result["status"] == "MANUAL_RECOVERY" and len(w.writes) == 2
    path = output / "results.json"
    assert json.loads(path.read_text())["source"]["submission_error"] == detail
    assert path.stat().st_mode & 0o777 == 0o600 and path.stat().st_size <= 5 * arm.MIB
    assert (await arm.recover(w.client(), p, result))["status"] == "MANUAL_RECOVERY"
    assert len(w.writes) == 2


@pytest.mark.parametrize("failure", ["disk", "overflow"])
@pytest.mark.asyncio
async def test_submission_error_journal_failure_preserves_intents(
    source_wire, source_packet, tmp_path, monkeypatch, failure
):
    w, p = source_wire, source_packet
    await prepare(w, p, tmp_path)
    _inject_submission_error(monkeypatch, w, RuntimeError("private detail"))
    original = arm.save
    preceding = []

    def fail_details(directory, document):
        if document.get("source", {}).get("submission_error") is not None:
            preceding.append((directory / "results.json").read_bytes())
            if failure == "disk":
                raise OSError("synthetic journal full")
            oversized = deepcopy(document)
            oversized["padding"] = "x" * (5 * arm.MIB)
            original(directory, oversized)
        else:
            original(directory, document)

    monkeypatch.setattr(arm, "save", fail_details)
    output = tmp_path / "capture"
    with pytest.raises((OSError, ValueError)):
        await arm.capture(w.client(), p, output)
    assert preceding and all(raw == preceding[0] for raw in preceding)
    assert (output / "results.json").read_bytes() == preceding[0]
    saved = json.loads(preceding[0])
    assert len(saved["intents"]) == 2 and saved["source"]["submission_error"] is None
    assert not saved["complete"] and len(w.writes) == 2


def test_submission_error_cli_stays_private(
    source_wire, source_packet, tmp_path, monkeypatch, capsys
):
    w, p = source_wire, source_packet
    arm.asyncio.run(prepare(w, p, tmp_path))
    _inject_submission_error(monkeypatch, w, RuntimeError("PRIVATE-DIAGNOSTIC-é"))
    monkeypatch.setattr(arm, "load_profile", lambda name: w.config())
    packet_path = tmp_path / "packet.json"
    raw = json.dumps(p).encode()
    packet_path.write_bytes(raw)
    packet_path.chmod(0o600)
    output = tmp_path / "capture"
    assert (
        arm.main(
            [
                "capture",
                "--packet",
                str(packet_path),
                "--packet-sha256",
                arm.hashlib.sha256(raw).hexdigest(),
                "--output",
                str(output),
            ]
        )
        == 2
    )
    console = capsys.readouterr()
    assert "SOURCE ONLY: MANUAL_RECOVERY" in console.out
    assert "PRIVATE-DIAGNOSTIC" not in console.out + console.err
    document = json.loads((output / "results.json").read_text())
    assert document["source"]["submission_error"]["message"] == "PRIVATE-DIAGNOSTIC-é"
    assert public_evidence.render(document) is None
    assert len(w.writes) == 2


def test_mode_policy_is_owned_at_entry_boundaries():
    import ast
    import inspect
    import textwrap

    owners = [arm._Budget, arm._bounded, arm.snapshot, arm._validate_execution_context]
    owners.extend(arm._Budget.__subclasses__())
    owners.extend(
        getattr(arm, name)
        for name in ("_creation_run", "_source_run", "_fixture_run")
        if hasattr(arm, name)
    )
    violations = []
    for owner in owners:
        tree = ast.parse(textwrap.dedent(inspect.getsource(owner)))
        inferred = {
            node.func.id
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"_source", "_fixture", "validate_packet"}
        }
        if inferred:
            violations.append((owner.__name__, sorted(inferred)))
    assert not violations, f"mode selection leaked into execution owners: {violations}"


@pytest.mark.parametrize(
    "mode,version",
    [
        ("source", None),
        ("source", True),
        ("source", 1),
        ("source", 3),
        ("fixture", None),
        ("fixture", True),
        ("fixture", 1),
        ("fixture", 2),
    ],
)
def test_concrete_validator_requires_its_packet_version(
    source_packet, fixture_packet, mode, version
):
    packet = deepcopy(source_packet if mode == "source" else fixture_packet)
    packet["version"] = version
    validate = (
        arm._validate_source_packet if mode == "source" else arm._validate_fixture
    )
    with pytest.raises(ValueError, match="version"):
        validate(packet)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_cli_runs_the_selected_lifecycle_through_recovery(
    version,
    wire,
    source_wire,
    fixture_wire,
    packet,
    source_packet,
    fixture_packet,
    monkeypatch,
    tmp_path,
    capsys,
):
    w, p, label, captured, recovered = {
        1: (wire, packet, arm.GROUP, "CLEAN", "CLEAN"),
        2: (
            source_wire,
            source_packet,
            "vnic-update-source SOURCE ONLY",
            "CLEAN",
            "CLEAN",
        ),
        3: (
            fixture_wire,
            fixture_packet,
            "vnic-fixture PREREQUISITE ONLY",
            "PREPARED",
            "RETAINED",
        ),
    }[version]
    monkeypatch.setattr(transport, "_run_hmc_command", w.ssh)
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url="https://hmc.test:443", transport=httpx.MockTransport(w.http)
        ),
    )
    monkeypatch.setattr(arm, "load_profile", lambda name: w.config())
    packet_path = tmp_path / "packet.json"

    def invoke(stage, output, journal=None):
        raw = json.dumps(p).encode()
        packet_path.write_bytes(raw)
        packet_path.chmod(0o600)
        arguments = [
            stage,
            "--packet",
            str(packet_path),
            "--packet-sha256",
            arm.hashlib.sha256(raw).hexdigest(),
            "--output",
            str(output),
        ]
        if journal is not None:
            arguments.extend(["--results", str(journal)])
        assert arm.main(arguments) == 0
        console = capsys.readouterr()
        assert console.err == ""
        record = json.loads((output / "results.json").read_text())
        assert console.out == f"{label}: {record['status']}\n"
        assert record["complete"] is True
        assert output.stat().st_mode & 0o777 == 0o700
        assert (output / "results.json").stat().st_mode & 0o777 == 0o600
        return record

    ready = invoke("preflight", tmp_path / "ready")
    assert ready["status"] == "READY"
    p["baseline_sha256"] = ready["baseline_sha256"]
    captured_result = invoke("capture", tmp_path / "capture")
    assert captured_result["status"] == captured
    effects = len(w.fixture_writes) if version == 3 else len(w.writes)
    final = invoke(
        "recover", tmp_path / "recovery", tmp_path / "capture" / "results.json"
    )
    assert final["status"] == recovered
    assert (len(w.fixture_writes) if version == 3 else len(w.writes)) == effects
    assert effects == (3 if version == 2 else 2)


@pytest.mark.asyncio
async def test_fixture_preflight_refuses_wrong_version_preparation(
    fixture_wire, fixture_packet, tmp_path
):
    w, p = fixture_wire, fixture_packet
    prepared = await fixture_prepare(w, p, tmp_path)
    assert prepared["status"] == "PREPARED"
    forged = deepcopy(prepared)
    forged["packet"]["version"] = 2
    forged["packet_sha256"] = arm.digest(forged["packet"])
    arm.save(tmp_path / "prepare", forged)
    effects = len(w.fixture_writes)
    cleanup = fixture_cleanup_packet(p, tmp_path)
    held = await arm.preflight(w.client(), cleanup, tmp_path / "held")
    assert held["status"] == "MANUAL_RECOVERY"
    assert held["reason"] == "fixture packet requires version 3"
    assert len(w.fixture_writes) == effects
    assert LPAR in w.entries


def released(w, memory, cpu, hypervisor):
    """The wire's system still holding part of a deleted fixture's allocation."""
    state = deepcopy(w.system)
    mem = state["AssociatedSystemMemoryConfiguration"]
    proc = state["AssociatedSystemProcessorConfiguration"]
    for key, delta in (
        ("CurrentAvailableSystemMemory", -memory),
        ("PendingAvailableSystemMemory", -memory),
        ("CurrentAssignedMemoryToPartitions", memory - hypervisor),
        ("MemoryUsedByHypervisor", hypervisor),
    ):
        mem[key] = str(Decimal(mem[key]) + delta)
    for key in (
        "CurrentAvailableSystemProcessorUnits",
        "PendingAvailableSystemProcessorUnits",
    ):
        proc[key] = str(Decimal(proc[key]) - Decimal(cpu))
    return state


def test_fixture_settling_bound_is_fixed():
    assert (arm._SETTLE_READS, arm.FIXTURE_LIMITS["preflight"]) == (12, (64, 40, 240))


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.asyncio
async def test_fixture_witness_settles(fixture_wire, fixture_packet, tmp_path, bound):
    w, p = fixture_wire, fixture_packet
    if bound:
        before = await arm.preflight(w.client(), p, tmp_path / "pre-fixture")
        p["baseline_sha256"] = before["baseline_sha256"]
    w.sequence = [released(w, 544, "0.05", 32), released(w, 256, "0", 16), w.system]
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "READY", ready
    assert len(ready["settling"]["reads"]) == 4
    assert ready["settling"]["interval_seconds"] == arm._SETTLE_INTERVAL
    assert ready["counts"]["rest"] <= arm.FIXTURE_LIMITS["preflight"][0]
    assert (await arm.recover(w.client(), p, ready))["status"] == "UNCHANGED"
    assert not w.fixture_writes


@pytest.mark.asyncio
async def test_fixture_witness_plateau_refuses_bound_baseline(
    fixture_wire, fixture_packet, tmp_path
):
    w, p = fixture_wire, fixture_packet
    before = await arm.preflight(w.client(), p, tmp_path / "pre-fixture")
    p["baseline_sha256"] = before["baseline_sha256"]
    w.system = released(w, 256, "0", 16)
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "MANUAL_RECOVERY"
    assert ready["reason"] == "fixture settled counters never reproduced the baseline"
    assert len(ready["settling"]["reads"]) == arm._SETTLE_READS
    assert len(ready["settling"]["snapshots"]) == 1
    assert not w.fixture_writes


@pytest.mark.asyncio
async def test_fixture_witness_held_then_released(
    fixture_wire, fixture_packet, tmp_path
):
    w, p = fixture_wire, fixture_packet
    before = await arm.preflight(w.client(), p, tmp_path / "pre-fixture")
    p["baseline_sha256"] = before["baseline_sha256"]
    held = released(w, 544, "0.05", 32)
    w.sequence = [held, held, held, released(w, 256, "0", 16), w.system]
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "READY", ready
    assert len(ready["settling"]["reads"]) == 5
    assert [s["after_read"] for s in ready["settling"]["snapshots"]] == [2, 5]
    assert ready["counts"]["rest"] <= arm.FIXTURE_LIMITS["preflight"][0]
    assert (await arm.recover(w.client(), p, ready))["status"] == "UNCHANGED"
    assert not w.fixture_writes


@pytest.mark.parametrize("null_property", [False, True])
@pytest.mark.asyncio
async def test_fixture_witness_never_settles(
    fixture_wire, fixture_packet, tmp_path, null_property
):
    w, p = fixture_wire, fixture_packet
    w.null_property = null_property
    w.sequence = [released(w, 552 - 16 * n, "0", 0) for n in range(arm._SETTLE_READS)]
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "MANUAL_RECOVERY"
    assert (
        ready["reason"] == "fixture allocation counters did not settle within the bound"
    )
    assert len(ready["settling"]["reads"]) == arm._SETTLE_READS
    assert ready["counts"]["rest"] <= arm.FIXTURE_LIMITS["preflight"][0]
    assert ready["session"] == {"logged_on": True, "logged_off": True}
    assert not w.fixture_writes


def _away(w, key, value):
    state = released(w, 256, "0", 16)
    group = (
        "AssociatedSystemProcessorConfiguration"
        if "Processor" in key
        else "AssociatedSystemMemoryConfiguration"
    )
    state[group][key] = value
    return state


@pytest.mark.parametrize(
    "key,value,reason",
    [
        (
            "CurrentAvailableSystemMemory",
            "7000",
            "fixture allocation counter moved away from release",
        ),
        (
            "MemoryUsedByHypervisor",
            "1100",
            "fixture allocation counter moved away from release",
        ),
        (
            "CurrentLogicalMemoryBlockSize",
            "32",
            "fixture settling changed more than allocation counters",
        ),
        (
            "PendingAvailableSystemProcessorUnits",
            "1.5",
            "fixture allocation release exceeds one fixture",
        ),
    ],
)
@pytest.mark.asyncio
async def test_fixture_witness_moves_away(
    fixture_wire, fixture_packet, tmp_path, key, value, reason
):
    w, p = fixture_wire, fixture_packet
    w.sequence = [released(w, 256, "0", 16), _away(w, key, value), w.system]
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "MANUAL_RECOVERY"
    assert ready["reason"] == reason
    assert not w.fixture_writes


@pytest.mark.parametrize("forgery", ["removed", "read", "limits", "continued"])
@pytest.mark.asyncio
async def test_fixture_witness_recovery_refuses_settling(
    fixture_wire, fixture_packet, tmp_path, forgery
):
    w, p = fixture_wire, fixture_packet
    ready = await arm.preflight(w.client(), p, tmp_path / "witness")
    assert ready["status"] == "READY"
    forged = deepcopy(ready)
    settling = forged["settling"]
    if forgery == "removed":
        del forged["settling"]
    elif forgery == "read":
        settling["reads"][-1]["memory"]["MemoryUsedByHypervisor"] = "999"
    elif forgery == "limits":
        settling["max_reads"] = 99
    else:
        settling["reads"].insert(0, settling["reads"][0])
    recovered = await arm.recover(w.client(), p, forged)
    assert recovered["status"] == "MANUAL_RECOVERY"
    assert recovered["reason"] == "fixture preflight settling history is unconfirmed"
    assert not w.fixture_writes


@pytest.mark.asyncio
async def test_fixture_digest_of_uppercase_uuids_is_unchanged(
    fixture_wire, fixture_packet, tmp_path, monkeypatch
):
    """Approved digests hold the lowercase keys that earlier versions stored."""
    w, p = fixture_wire, fixture_packet
    p["system_uuid"] = "ABCDEF00-0000-4000-8000-000000000001"
    monkeypatch.setitem(globals(), "SYS", p["system_uuid"])
    other = "ABCDEF00-0000-4000-8000-00000000000A"
    w.add(other, "foreign", profiles=2)
    w.profiles[other] = {
        pid.upper(): profile for pid, profile in w.profiles[other].items()
    }
    ready = await arm.preflight(w.client(), p, tmp_path / "preflight")
    assert ready["status"] == "READY", ready
    assert (
        ready["baseline_sha256"]
        == "aff24726b152aaea7098cc61575767796ce405018d35893b0d9ac4a7888246d1"  # pragma: allowlist secret -- digest of synthetic data
    )


#: One partition and its system in two spellings, and another resource.
LOWER, UPPER = (
    "abcdef00-0000-4000-8000-000000000003",
    "ABCDEF00-0000-4000-8000-000000000003",
)
SYS_LOWER, SYS_UPPER = LOWER[:-1] + "1", UPPER[:-1] + "1"
OTHER = "abcdef00-0000-4000-8000-000000000009"
NOT_THE_TARGET = [OTHER, "abcdef00", "", None]


def respell(monkeypatch, w, packet, cases):
    """The fake HMC spells UUIDs in *cases*, one per request; the packet in lowercase."""
    spelling, http, ssh = Respelled(cases), w.http, w.ssh
    packet.update(Respelled(("abcdef",)).reply(packet))

    def respelled_http(request):
        path = spelling.request(request.url.path)
        spelling.turn += 1
        response = http(httpx.Request(request.method, request.url.copy_with(path=path)))
        text = spelling.reply(response.text)
        return httpx.Response(response.status_code, text=text, headers={"ETag": "x"})

    async def respelled_ssh(config, command, *args, **kwargs):
        return spelling.reply(await ssh(config, command, *args, **kwargs))

    monkeypatch.setattr(w, "http", respelled_http)
    monkeypatch.setattr(transport, "_run_hmc_command", respelled_ssh)


@pytest.mark.asyncio
async def test_source_lifecycle_accepts_uuids_that_change_letter_case(
    source_wire, source_packet, tmp_path, monkeypatch
):
    respell(monkeypatch, source_wire, source_packet, ("abcdef", "ABCDEF", "aBcDeF"))
    await prepare(source_wire, source_packet, tmp_path)
    result = await arm.capture(
        source_wire.client(), source_packet, tmp_path / "capture"
    )
    assert result["status"] == "CLEAN", result
    assert len(source_wire.writes) == 3


@pytest.mark.asyncio
async def test_fixture_lifecycle_accepts_an_hmc_that_spells_uppercase(
    fixture_wire, fixture_packet, tmp_path, monkeypatch
):
    w, p = fixture_wire, fixture_packet
    respell(monkeypatch, w, p, ("ABCDEF",))
    prepared = await fixture_prepare(w, p, tmp_path)
    assert prepared["status"] == "PREPARED", prepared
    assert prepared["returned"]["uuid"] == LOWER
    assert (await arm.recover(w.client(), p, prepared))["status"] == "RETAINED"
    cleanup = fixture_cleanup_packet(p, tmp_path)
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    completed = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert completed["status"] == "CLEAN", completed
    assert LPAR not in w.entries


def observed(uid, **resource):
    return {"UUID": uid, "Resource": {"SystemName": "system-a", **resource}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "system,target,members",
    [
        *((bad, UPPER, [UPPER]) for bad in NOT_THE_TARGET),
        *((SYS_UPPER, bad, [UPPER]) for bad in NOT_THE_TARGET),
        *((SYS_UPPER, UPPER, [bad]) for bad in NOT_THE_TARGET),
        (SYS_UPPER, UPPER, [LOWER, UPPER]),
    ],
)
async def test_snapshot_refuses_another_or_ambiguous_target(
    packet, system, target, members
):
    async def answer(value):
        return value

    hmc = SimpleNamespace(
        get_managed_system=lambda _uuid: answer(observed(system)),
        get_logical_partition=lambda _uuid: answer(observed(target)),
        list_logical_partitions=lambda _uuid: answer([observed(u) for u in members]),
    )
    packet.update(system_uuid=SYS_LOWER, lpar_uuid=LOWER)
    with pytest.raises(ValueError, match="not uniquely and consistently contained"):
        await arm.snapshot(hmc, packet)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read,selector,found,refusal",
    [
        ("get_logical_partition", UPPER, [UPPER], None),
        ("get_logical_partition", OTHER, [UPPER], "target selector differs"),
        *(
            ("get_logical_partition", UPPER, [bad], "fixture identity drifted")
            for bad in NOT_THE_TARGET
        ),
        ("list_logical_partitions", SYS_UPPER, [OTHER, UPPER], None),
        ("list_logical_partitions", OTHER, [UPPER], "containment selector differs"),
        ("list_logical_partitions", SYS_UPPER, [LOWER, UPPER], "is ambiguous"),
        *(
            ("list_logical_partitions", SYS_UPPER, [bad], "is ambiguous")
            for bad in NOT_THE_TARGET
        ),
    ],
)
async def test_source_removal_reads_match_only_the_owned_partition(
    packet, read, selector, found, refusal
):
    identity = {"lpar": "client-a", "id": 3, "state": "not activated"}
    entries = [
        observed(
            uid,
            PartitionID=3,
            PartitionName="client-a",
            PartitionState="not activated",
            Description=OWNER,
        )
        for uid in found
    ]

    async def answer(_uuid):
        return entries[0] if read == "get_logical_partition" else entries

    hmc = SimpleNamespace(get_logical_partition=answer, list_logical_partitions=answer)
    packet.update(system_uuid=SYS_LOWER, lpar_uuid=LOWER)
    budget = SimpleNamespace(
        hmc=hmc, packet=packet, document={}, dispatched=set(), remove_reads=set()
    )
    qualified = {"identity": identity | {"description": OWNER}}
    with arm._source_remove_guard(qualified, budget):
        if refusal is None:
            await getattr(hmc, read)(selector)
            assert len(budget.remove_reads) == 1
        else:
            with pytest.raises(ValueError, match=refusal):
                await getattr(hmc, read)(selector)
            assert not budget.remove_reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "system,created,refusal",
    [
        (SYS_UPPER, {"UUID": UPPER}, None),
        (OTHER, {"UUID": UPPER}, "stamp owner context differs"),
        *((SYS_LOWER, {"UUID": bad}, "UUID differ") for bad in NOT_THE_TARGET),
        (SYS_LOWER, {}, "UUID differ"),
    ],
)
async def test_fixture_stamp_matches_only_the_created_partition(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, system, created, refusal
):
    stamped = []

    async def held(*_args, **_kwargs):
        return {"target": {"uuid": LOWER}}

    async def stamp(_hmc, system_uuid, _fallback, entry, caller_token=None):
        stamped.append((system_uuid, entry["UUID"]))

    monkeypatch.setattr(arm, "_fixture_held", held)
    monkeypatch.setattr(arm.lpar_core, "stamp_created_lpar_ownership", stamp)
    fixture_packet["system_uuid"] = SYS_LOWER
    hmc, token = fixture_wire.client(), fixture_packet["caller_token"]
    document = {"baseline": {}, "effects": []}
    budget = arm._FixtureBudget(hmc, fixture_packet, "prepare", document, tmp_path)
    with arm._fixture_bounded(budget):
        guarded = arm.lpar_core.stamp_created_lpar_ownership(
            hmc, system, "system-a", created, caller_token=token
        )
        if refusal is None:
            await guarded
        else:
            with pytest.raises(ValueError, match=refusal):
                await guarded
    # The stamp gets the spellings it was called with.
    assert stamped == ([(SYS_UPPER, UPPER)] if refusal is None else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault,refusal",
    [
        ("system", "operating system identity unavailable"),
        ("detail", "feed/detail or full resource observation differs"),
        ("detail-in-another-case", None),
        ("partitions", "contained identities are ambiguous"),
        ("profiles", "saved profile identity/ETag unavailable"),
    ],
)
async def test_fixture_observation_refuses_another_or_ambiguous_uuid(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, fault, refusal
):
    w = fixture_wire
    w.add(LOWER, "foreign")
    if fault == "partitions":
        w.add(UPPER, "twin")["PartitionID"] = "99"
    elif fault == "profiles":
        pid, profile = next(iter(w.profiles[LOWER].items()))
        w.profiles[LOWER][pid.upper()] = profile | {"ProfileName": "twin"}
    else:
        path, uid = (
            (f"/ManagedSystem/{SYS}", SYS)
            if fault == "system"
            else (f"/LogicalPartition/{LOWER}", LOWER)
        )
        http = w.http

        def another(request):
            response = http(request)
            if not request.url.path.endswith(path):
                return response
            found = UPPER if refusal is None else OTHER
            return httpx.Response(200, text=response.text.replace(uid, found, 1))

        monkeypatch.setattr(w, "http", another)
    result = await arm.preflight(w.client(), fixture_packet, tmp_path / "preflight")
    if refusal is None:
        assert result["status"] == "READY", result
    else:
        assert result["status"] == "MANUAL_RECOVERY"
        assert refusal in result["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior,refusal",
    [
        # The later comparison of the whole record keeps the spelling.
        (UPPER, "changed beyond ownership"),
        (OTHER, "original pre-stamp identity differs"),
    ],
)
async def test_fixture_history_matches_the_partition_before_its_stamp(
    fixture_wire, fixture_packet, tmp_path, monkeypatch, prior, refusal
):
    w, p = fixture_wire, fixture_packet
    respell(monkeypatch, w, p, ("abcdef",))
    history = await fixture_prepare(w, p, tmp_path)
    assert history["status"] == "PREPARED", history
    before = history["before_stamp"]
    before["target"]["uuid"] = prior
    partitions = before["snapshot"]["partitions"]
    partitions[prior] = partitions.pop(LOWER)
    with pytest.raises(ValueError, match=refusal):
        arm._fixture_prepared(w.client(), p, history)


@pytest.mark.asyncio
async def test_fixture_cleanup_accepts_packets_in_another_letter_case(
    fixture_wire, fixture_packet, source_packet, tmp_path, monkeypatch
):
    """Three packets, three spellings; the stored packet and its digest keep the text."""
    w, p = fixture_wire, fixture_packet
    respell(monkeypatch, w, p, ("ABCDEF",))
    source_packet.update(system_uuid=SYS_UPPER, lpar_uuid=UPPER)
    assert (await fixture_prepare(w, p, tmp_path))["status"] == "PREPARED"
    records = await fixture_sources(w, p, source_packet, tmp_path, 1)
    cleanup = fixture_cleanup_packet(p, tmp_path) | {
        "system_uuid": "aBcDeF" + SYS_LOWER[6:],
        "source_declaration": "complete-set",
        "source_evidence": records,
    }
    ready = await arm.preflight(w.client(), cleanup, tmp_path / "cleanup-preflight")
    assert ready["status"] == "READY", ready
    assert ready["packet"] == cleanup
    assert ready["packet_sha256"] == arm.digest(cleanup)
    cleanup["baseline_sha256"] = ready["baseline_sha256"]
    result = await arm.capture(w.client(), cleanup, tmp_path / "cleanup")
    assert result["status"] == "CLEAN", result
    assert (await arm.recover(w.client(), cleanup, result))["status"] == "CLEAN"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,value,refusal",
    [
        *(
            (key, bad, "different context" if bad == OTHER else "exact system")
            for key in ("system_uuid", "lpar_uuid")
            for bad in NOT_THE_TARGET
        ),
        ("owner_token", "Test-owner", "different context"),
        ("configured_profile", "TEST", "different context"),
    ],
)
async def test_fixture_cleanup_refuses_a_source_packet_of_another_target(
    fixture_wire, fixture_packet, source_packet, tmp_path, key, value, refusal
):
    w, p = fixture_wire, fixture_packet
    assert (await fixture_prepare(w, p, tmp_path))["status"] == "PREPARED"
    records = await fixture_sources(w, p, source_packet, tmp_path, 1)
    path = Path(records[0]["packet"])
    fixture_input(path, json.loads(path.read_text()) | {key: value})
    cleanup = fixture_cleanup_packet(p, tmp_path) | {
        "source_declaration": "complete-set",
        "source_evidence": records,
    }
    with pytest.raises(ValueError, match=refusal):
        await arm._fixture_inputs(w.client(), cleanup)


@pytest.mark.asyncio
@pytest.mark.parametrize("both", [False, True])
@pytest.mark.parametrize("value", ["abcdef00", "", None, OTHER])
async def test_fixture_history_refuses_a_packet_of_another_system(
    fixture_wire, fixture_packet, tmp_path, value, both
):
    """An equal value on both sides must still be a UUID, and the prepared one."""
    w, p = fixture_wire, fixture_packet
    history = await fixture_prepare(w, p, tmp_path)
    assert history["status"] == "PREPARED", history
    changed = p | {"system_uuid": value}
    if both:
        history.update(packet=changed, packet_sha256=arm.digest(changed))
    with pytest.raises(ValueError, match="binding differs|exact system|signature"):
        arm._fixture_prepared(w.client(), changed, history)


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [UPPER, OTHER, "", None])
async def test_fixture_delete_result_names_the_captured_partition(
    fixture_packet, monkeypatch, removed
):
    baseline = {"partitions": {}, "profiles": 0}

    async def delete(*_args, **_kwargs):
        return removed

    async def absent(*_args):
        return baseline

    monkeypatch.setattr(arm.lifecycle_core, "delete_lpar", delete)
    monkeypatch.setattr(arm, "_fixture_snapshot", absent)
    original = {"baseline": baseline, "retained": {"target": {"uuid": LOWER}}}
    document, budget = {}, SimpleNamespace()
    remove = arm._fixture_remove(None, fixture_packet, document, {}, original, budget)
    if removed == UPPER:
        await remove
        assert document["status"] == "CLEAN"
    else:
        with pytest.raises(ValueError, match="returned a different UUID"):
            await remove
