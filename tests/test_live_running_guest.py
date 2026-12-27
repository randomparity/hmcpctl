"""ST39 release attempts against independent scripted transport boundaries."""

import json
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import lifecycle_fixtures as xml
import pytest
from live_connection import offline_hmc_config
from lpar.test_processor_move import SOURCE, SYSTEM, boundary, set_current  # noqa: F401 — offline REST fixture
from ssh_streams import bounded_connection
from test_live_lpar_config_arm import SCRATCH_UUID, DedicatedHMC

from hmcpctl.client.client_lpars import LparsMixin
from hmcpctl.client.client_systems import SystemsMixin
from hmcpctl.documents.lpar import LparResources, partition_updates
from hmcpctl.operations.lpar.profiles.sync import (
    change_location_of,
    resource_with_change_location,
)
from hmcpctl.ssh.processors import _FIELDS

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import live_test_preflight
import live_test_recovery
from live_test import config, evidence, private_files, runner
from live_test.arms import lpar_config, memory_move, processor_move

FEED_FAULTS = (
    "parent",
    "uuid",
    "atom",
    "duplicate-id",
    "name",
    "number",
    "alias-name",
    "alias-number",
    "partial",
    "state",
    "kind",
    "foreign",
    "missing-owner",
    "absent",
    "repeated",
)
SUMMARY_FAULTS = (
    "duplicate-name",
    "duplicate-id",
    "partial",
    "link",
    "absent-name",
    "list-name",
    "padded-name",
    "blank-name",
    "invalid-uuid",
    "duplicate-row",
    "duplicate-alias",
    "case-alias",
    "uuid-alias",
)

REQUIRED = (
    "small-change-read-back",
    "large-change-read-back",
    "no-op-accepted-unchanged",
    "empty-request-refused",
    "runtime-increase-read-back",
    "runtime-restoration-read-back",
    "independent-recovery-passed",
)


def fixture_data(sha="c" * 40):
    return {
        "commit": sha,
        "tree": "d" * 40,
        "host": "hmc.test",
        "system_uuid": SYSTEM,
        "system_name": "sys-R1",
        "name": "source-R1",
        "uuid": SOURCE,
        "partition_id": 7,
        "exclusive": True,
        "disposable": True,
        "max_writes": 4,
        "original_mib": 2048,
        "target_mib": 2304,
        "original_units": "2.00",
        "target_units": "2.10",
    }


def guest_file(tmp_path, sha="c" * 40):
    folder = tmp_path.resolve() / "guest"
    folder.mkdir(mode=0o700)
    path = folder / "fixture.json"
    private_files.write(path, fixture_data(sha), fresh=True)
    return path


def test_fixture_is_file_only_optional_for_retained_reports(monkeypatch, tmp_path):
    path = guest_file(tmp_path)
    monkeypatch.setenv("LIVE_TEST_DLPAR_FIXTURE", "other")
    env = tmp_path / "settings"
    template = Path(__file__).parents[1] / ".env.example"
    env.write_text(template.read_text())
    previous = asdict(config.LiveTestConfig.from_env_file(env))
    previous.pop("dlpar_fixture", None)
    assert (
        getattr(
            config.decode_saved_config(json.loads(json.dumps(previous))),
            "dlpar_fixture",
            "",
        )
        == ""
    )
    env.write_text(template.read_text() + f"\nLIVE_TEST_DLPAR_FIXTURE={path}\n")
    assert config.LiveTestConfig.from_env_file(env).dlpar_fixture == str(path)


def _elements(values):
    return "".join(
        f"<{key}>{_elements(value) if isinstance(value, dict) else value}</{key}>"
        for key, value in values.items()
    )


class Guest:
    def __init__(self, b, path):
        from live_test.arms import running_guest

        self.arm = running_guest
        self.hmc = b.hmc.config = offline_hmc_config(port=443)
        self.config = config.LiveTestConfig(
            system_name="sys-R1",
            dlpar_fixture=str(path),
            dedicated_pcie_system_name="sys-R1",
            dedicated_pcie_lpar_prefix="hmcpctl-dedicated-",
        )
        self.digest = ""
        self.real_call = runner.RunState.call
        self.real_client = runner.served_client
        self.real_schemas = runner.served_schemas
        self.use_mcp = False
        self.read = b.hmc.get_logical_partition
        self.query = ""
        self.links = {}
        self.capped = False
        self.unknown = False
        self.policy_reads = 0
        self.policy_fault = {}
        self.policy_fault_at = 1
        self.raw_fault = None
        self.native_fault = None
        self.feed_fault = None
        self.feed_on_write = False
        self.raw_calls = []
        self.summaries = b.hmc.list_system_summaries
        self.summary_fault = None
        self.summary_stage = "always"
        self.path = path
        self.results = path.with_name("results.json")
        self.receipt = path.with_name("recovery.json")
        self.scratch = DedicatedHMC()
        self.create_fault = None
        self.stamps = []
        self.puts = []
        self.writes = []
        self.fault = None
        self.fault_at = 1
        self.free = 100000
        self.units = Decimal("8.00")
        self.names = "source-R1\ntarget-R2"
        self.b = b
        self.entry = b.before[SOURCE]
        self.row = b.rows[SOURCE]
        resource = self.entry["Resource"]
        resource["PartitionCapabilities"]["DynamicLogicalPartitionMemoryCapable"] = (
            "true"
        )
        self.mem = resource["PartitionMemoryConfiguration"]
        self.proc = resource["PartitionProcessorConfiguration"][
            "SharedProcessorConfiguration"
        ]

    def partition(self, name, uuid):
        return (
            xml.PARTITION.replace(xml.SYSTEM, SYSTEM)
            .replace(xml.LPAR, uuid)
            .replace(">lpar<", f">{name}<")
        )

    def advanced(self, resource, fault):
        cpu = resource["PartitionProcessorConfiguration"]
        if fault == "sync":
            resource["CurrentProfileSync"] = "On"
        elif fault == "memory":
            resource["PartitionMemoryConfiguration"]["DesiredMemory"] = "2304"
        elif fault == "entitlement":
            cpu["SharedProcessorConfiguration"]["DesiredProcessingUnits"] = "2.10"
        elif fault == "current":
            cpu["CurrentHasDedicatedProcessors"] = "true"
        elif fault == "restore" and len(self.writes) == 4:
            cpu["HasDedicatedProcessors"] = "true"
            cpu["DedicatedProcessorConfiguration"] = {"DesiredProcessors": "3"}

    def _policy(self, cpu, current, stage):
        pending = cpu["SharedProcessorConfiguration"]
        mode, pool, weight = ("capped" if self.capped else "uncapped"), "0", "128"
        if self.raw_fault == f"{stage}-policy-mode":
            mode = "capped"
        elif self.raw_fault == f"{stage}-policy-pool":
            pool = "1"
        elif self.raw_fault == f"{stage}-policy-weight":
            weight = "64"
        for prefix in ("", "Current", "Runtime"):
            cpu[prefix + "SharingMode"] = mode
            branch = current if prefix else pending
            if not self.capped:
                branch[prefix + "UncappedWeight"] = weight
        pending["SharedProcessorPoolID"] = current["CurrentSharedProcessorPoolID"] = (
            pool
        )
        self._policy_faults(pending, current, stage)
        if self.unknown:
            self._unknown_policy(cpu, current)

    def _policy_faults(self, pending, current, stage):
        if self.raw_fault == "bad-pool":
            pending["SharedProcessorPoolID"] = "3"
        if self.raw_fault == "bad-weight":
            current["RuntimeUncappedWeight"] = "256"
        if self.raw_fault == "missing-weight":
            del current["RuntimeUncappedWeight"]
        if self.raw_fault == f"{stage}-malformed-weight":
            current["RuntimeUncappedWeight"] = "1_28"
        if self.raw_fault == f"{stage}-malformed-pool":
            pending["SharedProcessorPoolID"] = "0e1"

    def _unknown_policy(self, cpu, current):
        cpu["RuntimeSharingMode"] = "Unknown"
        if self.raw_fault == "missing":
            del cpu["RuntimeSharingMode"]
        if self.raw_fault == "lowercase":
            cpu["RuntimeSharingMode"] = "unknown"
        if self.raw_fault == "weighted":
            current["RuntimeUncappedWeight"] = "0"
        if self.raw_fault == "configured":
            cpu["SharingMode"] = "Unknown"

    def _runtime_cpu(self, resource, stage):
        cpu = resource["PartitionProcessorConfiguration"]
        shared = cpu["CurrentSharedProcessorConfiguration"]
        cpu["RuntimeHasDedicatedProcessors"] = "false"
        self._policy(cpu, shared, stage)
        shared["RuntimeProcessingUnits"] = shared["CurrentProcessingUnits"]
        fault = self.raw_fault
        if fault == f"{stage}-runtime":
            shared["RuntimeProcessingUnits"] = (
                "2.00" if self.row["run_proc_units"] == "2.10" else "2.10"
            )
        if fault == f"{stage}-runtime-mode":
            cpu["RuntimeHasDedicatedProcessors"] = "true"
        if fault == f"{stage}-runtime-sharing":
            cpu["RuntimeSharingMode"] = "capped"
        if fault == f"{stage}-runtime-invalid":
            shared["RuntimeProcessingUnits"] = "NaN"
        if fault == f"{stage}-runtime-missing":
            del shared["RuntimeProcessingUnits"]
        if fault == f"{stage}-malformed-units":
            shared["RuntimeProcessingUnits"] = "2e0"

    def _malformed(self, data, stage):
        fault = self.raw_fault
        if fault == f"{stage}-nested":
            data = data.replace(
                "<CurrentProfileSync>Disabled",
                "<CurrentProfileSync>On<text>Disabled</text>",
            )
        if fault == f"{stage}-attribute":
            data = data.replace(
                "<IsOperationInProgress>false</IsOperationInProgress>",
                '<IsOperationInProgress text="false"/>',
            )
        if fault == f"{stage}-malformed-memory":
            data = data.replace("<CurrentMemory>2048", "<CurrentMemory>2_048")
        if fault == f"{stage}-namespace":
            data = data.replace("<CurrentMemory>", '<CurrentMemory xmlns="urn:other">')
        if fault == f"{stage}-processor":
            data = data.replace(
                "<HasDedicatedProcessors>false",
                "<HasDedicatedProcessors>true<text>false</text>",
            )
        if fault == f"{stage}-capability":
            data = data.replace(
                "<DynamicLogicalPartitionMemoryCapable>true",
                "<DynamicLogicalPartitionMemoryCapable>false<text>true</text>",
            )
        return data

    def _echo_drift(self, resource):
        cpu = resource["PartitionProcessorConfiguration"]
        memory = resource["PartitionMemoryConfiguration"]
        if self.raw_fault == "POST-cpu":
            cpu["SharedProcessorConfiguration"]["DesiredProcessingUnits"] = "2.50"
            current = cpu["CurrentSharedProcessorConfiguration"]
            current["CurrentProcessingUnits"] = current["RuntimeProcessingUnits"] = (
                "2.50"
            )
        elif self.raw_fault == "POST-memory":
            memory["CurrentMemory"] = memory["RuntimeMemory"] = memory[
                "DesiredMemory"
            ] = "2560"
        elif self.raw_fault == "POST-third" and len(self.writes) == 3:
            memory["CurrentMemory"] = memory["RuntimeMemory"] = memory[
                "DesiredMemory"
            ] = "2304"
        elif self.raw_fault == "POST-rmc":
            resource["ResourceMonitoringControlState"] = "inactive"

    def _stamp(self, resource, stage):
        own = "[hmcpctl owner:hmcpctl created:2026-10-26]"
        foreign = "[hmcpctl owner:foreign created:2026-10-26]"
        if self.raw_fault == f"{stage}-missing-owner":
            resource.pop("Description", None)
            return
        resource["Description"] = {
            f"{stage}-foreign-owner": foreign,
            f"{stage}-extra-line": "another\n" + own,
            f"{stage}-duplicate-owner": f"{own} {foreign}",
            f"{stage}-malformed-owner": "[hmcpctl owner:hmcpctl]",
            "latin1": own + " café",
        }.get(self.raw_fault, own)

    async def _guest_response(self, method, path, kwargs):
        detail = "?" not in path
        stage = "detail" if detail else method
        self.raw_calls.append(stage)
        fault = self.raw_fault
        if method == "POST":
            body = kwargs["content"]
            assert kwargs["headers"]["If-Match"] == "etag-1"
            if fault == "latin1":
                assert " café</Description>" in body
            from xml.etree import ElementTree

            key = (
                "DesiredMemory"
                if "desired_memory" in self.values
                else "DesiredProcessingUnits"
            )
            actual = ElementTree.fromstring(body).findtext(".//{*}" + key)
            assert actual is not None
            assert Decimal(actual) == Decimal(str(next(iter(self.values.values()))))
            self.mutate(self.values, self.effect)
        entry = await self.read(SOURCE)
        self._runtime_cpu(entry["Resource"], stage)
        self._stamp(entry["Resource"], stage)
        if stage == "GET":
            self.advanced(entry["Resource"], fault)
        if stage == "POST":
            self._echo_drift(entry["Resource"])
        parent = SOURCE if fault == f"{stage}-parent" else SYSTEM
        inner = SYSTEM if fault == f"{stage}-uuid" else SOURCE
        data = xml.entry(
            "LogicalPartition",
            entry["UUID"],
            f'<AssociatedManagedSystem rel="related" href="/rest/api/uom/ManagedSystem/{parent}"/>'
            f"<PartitionUUID>{inner}</PartitionUUID>" + _elements(entry["Resource"]),
        )
        query = "" if detail else self.query
        link = (
            f'<link rel="SELF" href="/rest/api/uom/LogicalPartition/{SOURCE}{query}"/>'
        )
        if self.writes:
            link = self.links.get(stage, link)
        if fault == f"{stage}-duplicate":
            link += f"<id>{SYSTEM}</id>"
        data = data.replace("<id>", link + "<id>", 1)
        data = self._malformed(data, stage)
        if fault == "latin1":
            data = '<?xml version="1.0" encoding="ISO-8859-1"?>' + data
        return httpx.Response(
            200,
            content=data.encode("latin-1" if fault == "latin1" else "utf-8"),
            headers={"ETag": "etag-1"},
            request=httpx.Request(method, "https://hmc.test:443" + path),
        )

    async def quick(self, method, path, **kwargs):
        assert method == "GET" and path == "/rest/api/uom/ManagedSystem/quick/All"
        rows = await self.summaries()
        payload = json.dumps(rows)
        headers = {}
        active = {
            "always": True,
            "guest": bool(self.writes),
            "stamp": bool(self.puts and not self.stamps),
        }
        if active[self.summary_stage]:
            fault = self.summary_fault
            second = {"UUID": xml.OTHER, "SystemName": "second"}
            extra = {
                "absent-name": [{"UUID": xml.OTHER}],
                "list-name": [second | {"SystemName": ["sys-R1"]}],
                "padded-name": [second | {"SystemName": " sys-R1"}],
                "blank-name": [second | {"SystemName": " "}],
                "invalid-uuid": [second | {"UUID": "invalid"}],
                "duplicate-row": [second, second],
                "duplicate-alias": [second, second | {"UUID": SOURCE}],
                "case-alias": [second | {"SystemName": "SYS-R1"}],
                "uuid-alias": [second | {"SystemName": SYSTEM}],
                "valid": [second],
            }
            if fault in extra:
                payload = json.dumps(rows + extra[fault])
            elif fault == "duplicate-name":
                payload = payload.replace("{", '{"SystemName":"changed",', 1)
            elif fault == "duplicate-id":
                payload = payload.replace("{", '{"UUID":"' + xml.OTHER + '",', 1)
            elif fault == "partial":
                headers["Content-Range"] = "items 0-0/2"
            elif fault == "link":
                headers["Link"] = '</next>; rel="next"'
        return httpx.Response(
            200,
            content=payload,
            headers=headers,
            request=httpx.Request(method, "https://hmc.test:443" + path),
        )

    def guest_feed(self, fault):
        row = (
            self.partition("source-R1", SOURCE)
            .replace("<PartitionID>2", "<PartitionID>7")
            .replace("not activated", "running")
        )
        if fault != "missing-owner":
            owner = "foreign" if fault == "foreign" else "hmcpctl"
            row = row.replace(
                "<Metadata>",
                f"<Description>[hmcpctl owner:{owner} created:2026-10-26]</Description><Metadata>",
            )
        if fault == "state":
            row = row.replace(">running<", ">not activated<")
        if fault == "kind":
            row = row.replace(
                "<Metadata>",
                "<PartitionType>Virtual IO Server</PartitionType><Metadata>",
            )
        if fault == "absent":
            return [self.partition("alias", xml.OTHER)]
        if fault == "repeated":
            return [row, row]
        if fault == "parent":
            row = row.replace(f"ManagedSystem/{SYSTEM}", f"ManagedSystem/{xml.OTHER}")
        elif fault == "uuid":
            row = row.replace(
                "<Metadata>", f"<PartitionUUID>{xml.OTHER}</PartitionUUID><Metadata>"
            )
        elif fault == "atom":
            row = row.replace(f"<AtomID>{SOURCE}", f"<AtomID>{xml.OTHER}")
        elif fault == "duplicate-id":
            row = row.replace("<id>", f"<id>urn:uuid:{xml.OTHER}</id><id>")
        elif fault == "name":
            row = row.replace(">source-R1<", ">alias<")
        elif fault == "number":
            row = row.replace("<PartitionID>7", "<PartitionID>3")
        entries = [row]
        if fault == "alias-name":
            entries.append(self.partition("source-R1", xml.OTHER))
        if fault == "alias-number":
            entries.append(
                self.partition("alias", xml.OTHER).replace(
                    "<PartitionID>2", "<PartitionID>7"
                )
            )
        return entries

    async def get_xml(self, path, kind):
        return (await self.rest_inventory("GET", path)).text

    async def rest_inventory(self, method, path, **kwargs):
        if path.startswith(f"/rest/api/uom/LogicalPartition/{SOURCE}"):
            return await self._guest_response(method, path, kwargs)
        assert method == "GET"
        fault = self.feed_fault if self.writes or not self.feed_on_write else None
        entries = self.guest_feed(fault)
        if self.scratch.exists():
            entries.append(self.partition(self.scratch.name, SCRATCH_UUID))
        return httpx.Response(
            200,
            text=xml.feed(*entries),
            headers={"Content-Range": "items 0-0/2"} if fault == "partial" else {},
            request=httpx.Request(method, "https://hmc.test:443" + path),
        )

    async def create(self, method, path, document, *args):
        from xml.etree import ElementTree

        assert method == "PUT" and SYSTEM in path
        name = ElementTree.fromstring(document).findtext(".//{*}PartitionName")
        self.puts.append(name)
        self.scratch.name = name
        self.scratch.values = {
            key: float(value) for key, value in lpar_config.RESOURCES.items()
        }
        returned_name = "source-R1" if self.create_fault == "wrong-name" else name
        uuid = {
            "guest": SOURCE.upper(),
            "malformed": "source-R1",
            "wrong-id": xml.OTHER,
        }.get(self.create_fault, SCRATCH_UUID)
        return httpx.Response(
            201,
            text=self.partition(returned_name, uuid),
            request=httpx.Request(method, "https://hmc.test:443" + path),
        )

    async def stamp(self, config, system, name, *, agent_id, caller_token):
        assert system == "sys-R1" and name == self.scratch.name
        self.stamps.append(name)
        self.scratch.token = caller_token
        return "stamped"

    async def native_cpu(self, config, command, **kwargs):
        assert "-r proc" in command and "lpar_ids=7 " in command
        row = self.row.copy()
        if "curr_sharing_mode" in command:
            assert command.startswith(
                "lshwres -r proc -m sys-R1 --level lpar --filter lpar_ids=7 -F "
            )
            assert kwargs == {"include_stderr": True, "max_output_bytes": 65536}
            self.policy_reads += 1
            row.update(
                curr_sharing_mode="cap",
                pend_sharing_mode="cap",
                curr_shared_proc_pool_id="0",
                pend_shared_proc_pool_id="0",
                curr_uncap_weight="0",
                pend_uncap_weight="0",
                run_uncap_weight="0",
            )
            if self.policy_reads == self.policy_fault_at:
                row.update(self.policy_fault)
            fields = command.split(" -F ")[1].split(",")
            assert set(fields) == set(row)
            return ",".join(row[key] for key in fields)
        if self.native_fault == "primary":
            row["run_procs"] += "_"
        return ",".join(row[key] for key in _FIELDS)

    async def cli(self, config, command, **kwargs):
        assert kwargs == {
            "max_output_bytes": 1024**2 if "-r lpar" in command else 65536
        }
        if "--level lpar" in command:
            assert "lpar_ids=7 " in command
            if "-r proc" in command:
                row = self.row.copy()
                if self.native_fault == "oracle-count":
                    row["run_procs"] += ".0"
                if self.native_fault == "oracle-units":
                    row["run_proc_units"] += "e0"
                return ",".join(row[key] for key in _FIELDS)
            current = self.mem["CurrentMemory"]
            runtime = self.mem["RuntimeMemory"]
            if self.native_fault == "oracle-memory":
                runtime = runtime[0] + "_" + runtime[1:]
            return f"7,1024,{current},4096,{runtime},ded"
        if "-r lpar" in command:
            return self.names
        if "-r proc" in command:
            return str(self.units) + ("_" if self.native_fault == "free" else "")
        assert "-r mem" in command and "--level sys" in command
        return f"{self.free},256"

    def mutate(self, values, fault):
        if "desired_memory" in values:
            value = values["desired_memory"]
            self.mem["DesiredMemory"] = str(value)
            if fault != "pending":
                self.free += int(self.mem["CurrentMemory"]) - value
                self.mem.update(CurrentMemory=str(value), RuntimeMemory=str(value))
        else:
            units = f"{values['desired_procs']:.2f}"
            self.row["pend_proc_units"] = self.proc["DesiredProcessingUnits"] = units
            if fault != "pending":
                self.units += Decimal(self.row["curr_proc_units"]) - Decimal(units)
                set_current(self.entry, self.row, 3, units)

    async def dispatch(self, state, client, tool, kwargs):
        assert "power_" not in tool
        if kwargs.get("lpar_name_or_uuid") != SOURCE:
            status, data = self.scratch.answer(tool, kwargs)
            if tool == "hmc_run_command" and kwargs["cmd"].startswith(
                "lssyscfg -r lpar"
            ):
                data = data.replace("lpar-A", "source-R1\ntarget-R2")
            return status, data
        assert self.scratch.deleted
        assert set(kwargs) == {"system_name_or_uuid", "lpar_name_or_uuid", "resources"}
        assert kwargs["system_name_or_uuid"] == SYSTEM
        intent = json.loads(self.results.read_text())
        assert intent["run"]["partial"]
        assert intent["results"][-1]["tool"] == "guest intent"
        assert intent["results"][-1]["data"]["resources"] == kwargs["resources"]
        self.writes.append((tool, kwargs["resources"]))
        fault = self.fault if len(self.writes) == self.fault_at else None
        if fault == "refused":
            return "FAIL", {}
        self.values, self.effect = kwargs["resources"], fault
        if self.use_mcp:
            if self.raw_fault == "missing-detail":
                with patch.object(self.b.hmc, "get_logical_partition", self.read):
                    return await self.real_call(state, client, tool, **kwargs)
            return await self.real_call(state, client, tool, **kwargs)
        if fault == "unobserved":
            self.mutate(self.values, fault)
        else:
            from hmcpctl.operations.lpar.ownership import authorize_lpar_mutation

            for _ in range({"no-feed": 0, "two-feeds": 2}.get(fault, 1)):
                await self.b.hmc.list_logical_partitions(SYSTEM)
            await self.b.hmc.get_logical_partition(SOURCE)
            count = {"no-guard": 0, "two-guards": 2}.get(fault, 1)
            for _ in range(count):
                await authorize_lpar_mutation(self.b.hmc, "sys-R1", "source-R1")
            values = LparResources(**self.values)
            await self.b.hmc.update_logical_partition(
                SOURCE,
                lambda row: partition_updates(row, resources=values),
                "ST39 test",
            )
        if fault == "duplicate-observation":
            await self.b.hmc.read_logical_partition_document(SOURCE)
        if fault == "post-detail":
            self.raw_fault = "detail-parent"
        if fault == "stale-cpu":
            self.raw_fault = "detail-runtime"
        if fault == "malformed-native":
            self.native_fault = "oracle-memory"
        if fault == "stale-policy":
            self.raw_fault = "detail-policy-pool"
        if fault == "lost":
            raise TimeoutError
        if fault == "empty":
            return "PASS", {}
        if fault == "drift":
            self.names += "\nother"
        if fault == "unreadable":
            self.read.side_effect = OSError()
        location = change_location_of(self.entry)
        reply = resource_with_change_location(self.entry, location)
        reply["warnings"] = [location.summary()]
        reply["ResourceType"] = (
            "VirtualIOServer" if fault == "kind" else "LogicalPartition"
        )
        reply["link"] = (
            f"/rest/api/uom/LogicalPartition/{SYSTEM if fault == 'link' else SOURCE}"
        )
        # The POST echo can contradict the request even when the next read is accurate.
        reply["Resource"] = {
            **reply["Resource"],
            "PartitionUUID": SYSTEM if fault == "inner-id" else SOURCE,
            "Metadata": {"Atom": {"AtomID": SYSTEM if fault == "atom" else SOURCE}},
            "AssociatedManagedSystem": {
                "rel": "related",
                "href": f"/rest/api/uom/ManagedSystem/{SOURCE if fault == 'parent' else SYSTEM}",
            },
        }
        changes = {
            "name": ("PartitionName", "other"),
            "number": ("PartitionID", "42"),
            "malformed": ("PartitionID", ["7"]),
            "type": ("PartitionType", "Virtual IO Server"),
        }
        if fault in changes:
            key, value = changes[fault]
            reply["Resource"][key] = value
        reply["link"] += self.query
        if fault == "unexpected-warning":
            reply["warnings"] = ["failed"]
        if fault == "wrong-id":
            reply["UUID"] = SYSTEM
        return "PASS", reply

    async def preflight(self):
        await self.arm.preflight(self.config, self.hmc, self.digest)

    async def run(self):
        return await runner._execute_run(
            subtask_filter=None,
            results_path=str(self.results),
            group="lpar-config",
            config=self.config,
            hmc_config=self.hmc,
            environment=("V10R3M1060", "POWER10"),
            detach_probe=False,
            dlpar_sha256=self.digest,
        )

    async def recover(self):
        await self.arm.recover(
            self.digest, self.results, load_settings=lambda: (self.config, self.hmc)
        )


def attempt(monkeypatch, tmp_path, b, sha="c" * 40):
    g = Guest(b, guest_file(tmp_path, sha))
    b.hmc._rest_base_url = "https://hmc.test:443"
    b.hmc._request_with_uuid_path_arguments = g.rest_inventory
    b.hmc._request = g.quick
    b.hmc._get = g.get_xml
    for name in ("list_system_summaries", "_system_summaries"):
        setattr(b.hmc, name, MethodType(getattr(SystemsMixin, name), b.hmc))
    b.hmc._uom_headers = lambda *args, **kwargs: {}
    for name in (
        "get_logical_partition",
        "list_logical_partitions",
        "read_logical_partition_document",
        "update_logical_partition",
    ):
        setattr(b.hmc, name, MethodType(getattr(LparsMixin, name), b.hmc))
    b.hmc.get_uom = lambda kind, uuid: g.read(uuid)
    b.hmc._write_uom_response = g.create
    monkeypatch.setattr("hmcpctl.ssh.lpar.stamp_lpar_ownership", g.stamp)

    @asynccontextmanager
    async def connection(*args):
        yield b.hmc

    async def call(state, client, tool, **kwargs):
        return await g.dispatch(state, client, tool, kwargs)

    def git(repo, *args):
        output = (
            str(repo) if "--show-toplevel" in args else sha if "HEAD" in args else ""
        )
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(evidence, "_git", git)
    monkeypatch.setattr(evidence, "repository_root", lambda: Path(__file__).parents[1])
    monkeypatch.setattr(runner, "env_var_value", lambda _: "V1_0")
    monkeypatch.setattr(private_files, "validate_deployed_candidate", lambda _: None)
    monkeypatch.setattr(g.arm, "HMCClient", connection)
    monkeypatch.setattr("hmcpctl.ssh.processors.run_hmc_command", g.native_cpu)
    monkeypatch.setattr(processor_move, "get_lpar_description", b.owner)
    monkeypatch.setattr(processor_move, "run_hmc_command", g.cli)
    monkeypatch.setattr(memory_move, "run_hmc_command", g.cli)
    monkeypatch.setattr("hmcpctl._app.client_from_env", connection)
    monkeypatch.setattr(runner, "served_client", connection)
    monkeypatch.setattr(runner, "served_schemas", AsyncMock(return_value={}))
    monkeypatch.setattr(runner.RunState, "call", call)
    for key in (
        "_ABSENCE_REREAD_DELAY_S",
        "_STATE_POLL_DELAY_S",
        "_COMPARE_REREAD_DELAY_S",
    ):
        monkeypatch.setattr(lpar_config, key, 0)
    _, g.digest = g.arm.bind(g.config, g.hmc)
    return g


@pytest.fixture
def guest(monkeypatch, tmp_path, boundary):  # noqa: F811 — imported fixture
    return attempt(monkeypatch, tmp_path, boundary)


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", ["ok", "owned", "unconfigured"])
async def test_round_trip_and_independent_recovery(guest, slot):
    g = guest
    if slot == "unconfigured":
        g.config = replace(
            g.config, dedicated_pcie_system_name="", dedicated_pcie_lpar_prefix=""
        )
        _, g.digest = g.arm.bind(g.config, g.hmc)
    else:
        g.scratch.mode = slot
    await g.preflight()
    assert await g.run() == 0
    assert g.scratch.deleted
    assert (
        g.scratch.inventory_reads == g.scratch.profile_reads == g.scratch.renames == 0
    )
    for tool, kwargs in g.scratch.calls:
        assert tool != "hmc_unassign_dedicated_pcie_slot"
        assert "assignments" not in kwargs
    observations = json.loads(evidence.observations_path(str(g.results)).read_text())
    assert sorted(item["operation"] for item in observations) == [
        "boot_order.clear",
        "boot_order.set",
        "lpar.dlpar_mem",
        "lpar.dlpar_proc",
        "lpar.modify",
    ]
    assert g.writes == [
        ("hmc_dlpar_mem", {"desired_memory": 2304}),
        ("hmc_dlpar_mem", {"desired_memory": 2048}),
        ("hmc_dlpar_proc", {"desired_procs": 2.1}),
        ("hmc_dlpar_proc", {"desired_procs": 2.0}),
    ]
    before = len(g.b.reads)
    await g.recover()
    assert len(g.b.reads) > before and len(g.writes) == 4
    assert all(
        call.kwargs == {"max_output_bytes": 65536} for call in g.b.owner.await_args_list
    )
    assert g.receipt.is_file()


def test_named_preflight_requires_hardware_and_binding(guest, monkeypatch, capsys):
    g = guest
    monkeypatch.setattr(
        live_test_preflight, "_check_configuration", lambda _: (g.config, "")
    )
    monkeypatch.setattr(live_test_preflight, "_check_credentials", lambda: (True, {}))
    monkeypatch.setattr(live_test_preflight, "HMCConfig", lambda: g.hmc)
    args = ["--group", "lpar-config", "--dlpar-sha256", g.digest]
    with pytest.raises(SystemExit):
        live_test_preflight.main([*args, "--skip-hardware"])
    assert not g.b.reads
    assert live_test_preflight.main(args) == 0
    output = capsys.readouterr().out
    assert "dedicated" not in output and "rename" not in output
    assert "pending boot order" in output
    assert g.b.reads
    assert live_test_preflight.main(args) != 0


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("exclusive", 1),
        ("disposable", False),
        ("extra", 0),
        ("partition_id", True),
        ("max_writes", 5),
        ("commit", "c" * 39),
        ("tree", None),
        ("system_uuid", SOURCE),
        ("uuid", SOURCE.upper()),
        ("host", "other"),
        ("system_name", "other"),
        ("name", "hmcpctl-live-lpar-abcd1234"),
        ("name", " source-R1"),
        ("original_mib", 2048.0),
        ("target_mib", 0),
        ("target_mib", 2048),
        ("original_units", "NaN"),
        ("original_units", "2"),
        ("target_units", 2.1),
        ("target_units", "2.11"),
        ("target_units", "2.101"),
    ],
)
def test_invalid_fixture_never_reaches_transport(guest, field, value):
    g = guest
    private_files.write(g.path, fixture_data() | {field: value})
    with pytest.raises((ValueError, TypeError)):
        g.arm.bind(g.config, g.hmc)
    assert not g.b.reads


@pytest.mark.parametrize(
    "fault",
    ["symlink", "duplicate", "mode", "directory", "relative", "oversized", "linked"],
)
def test_strict_private_fixture(guest, fault):
    g = guest
    if fault == "symlink":
        original = g.path.rename(g.path.with_suffix(".backup"))
        g.path.symlink_to(original)
    elif fault == "duplicate":
        g.path.write_text('{"max_writes":4,' + g.path.read_text()[1:])
    elif fault == "mode":
        g.path.chmod(0o640)
    elif fault == "directory":
        g.path.parent.chmod(0o750)
    elif fault == "relative":
        g.config = replace(g.config, dlpar_fixture="fixture.json")
    elif fault == "linked":
        g.path.with_name("alias").hardlink_to(g.path)
    else:
        g.path.write_bytes(b" " * (private_files.LIMIT + 1))
    with pytest.raises(ValueError):
        g.arm.bind(g.config, g.hmc)


@pytest.mark.parametrize(
    "settings",
    [
        {"protected_lpar_names": ("source-R1",)},
        {"scratch_name": SOURCE.upper()},
        {"lp3_name": "source-r1"},
        {"partition_profile_target": "7"},
        {"dry_run_lpar_name": "source-R1"},
        {"dedicated_pcie_lpar_prefix": "source-"},
        {"dedicated_pcie_lpar_prefix": " source- "},
    ],
)
def test_cannot_share_other_targets(guest, settings):
    with pytest.raises(ValueError):
        guest.arm.bind(replace(guest.config, **settings), guest.hmc)


def test_explicit_port_and_destination_settings_bound(guest):
    g = guest
    with pytest.raises(ValueError):
        g.arm.bind(g.config, offline_hmc_config())
    for setting in (
        {"port": 12443},
        {"verify_ssl": not g.hmc.verify_ssl},
        {"ssh_verify_host_key": not g.hmc.ssh_verify_host_key},
        {"agent_id": "second"},
        {"user": "other"},
    ):
        hmc = offline_hmc_config(**({"port": 443} | setting))
        assert g.arm.bind(g.config, hmc)[1] != g.digest


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "rmc",
        "state",
        "type",
        "sync",
        "operation",
        "memory",
        "cpu",
        "owner",
        "duplicate-owner",
        "id",
        "uuid",
        "system",
        "pending",
        "oracle",
        "alignment",
        "capacity",
        "memory-capacity",
        "bound",
        "scratch",
        "duplicate",
        "vps",
    ],
)
async def test_preflight_rejects_unsafe_guest(guest, monkeypatch, fault):
    g = guest
    resource = g.entry["Resource"]
    changes = {
        "rmc": ("ResourceMonitoringControlState", "inactive"),
        "state": ("PartitionState", "not activated"),
        "type": ("PartitionType", "IBM i"),
        "sync": ("CurrentProfileSync", "On"),
        "operation": ("IsOperationInProgress", "true"),
        "id": ("PartitionID", "8"),
    }
    if fault in changes:
        key, value = changes[fault]
        resource[key] = value
    elif fault in ("memory", "cpu"):
        key = "Memory" if fault == "memory" else "Processor"
        resource["PartitionCapabilities"][f"DynamicLogicalPartition{key}Capable"] = (
            "false"
        )
    elif fault == "owner":
        g.b.fail_owner = "source-R1"
    elif fault == "duplicate-owner":
        g.b.owner.side_effect = None
        g.b.owner.return_value = (
            "[hmcpctl owner:hmcpctl created:2026-10-26] "
            "[hmcpctl owner:foreign created:2026-10-26]"
        )
    elif fault == "uuid":
        g.entry["UUID"] = SYSTEM
    elif fault == "system":
        g.summaries.return_value = []
    elif fault == "pending":
        g.mem["DesiredMemory"] = "2304"
    elif fault == "oracle":
        monkeypatch.setattr(
            processor_move, "run_hmc_command", AsyncMock(return_value="")
        )
    elif fault == "alignment":
        private_files.write(g.path, fixture_data() | {"target_mib": 2560})
        _, g.digest = g.arm.bind(g.config, g.hmc)
    elif fault == "capacity":
        g.units = Decimal("0.09")
    elif fault == "memory-capacity":
        g.free = 255
    elif fault == "bound":
        g.mem["MaximumMemory"] = g.mem["CurrentMaximumMemory"] = "2048"
    elif fault == "vps":
        g.row["pend_procs"] = g.proc["DesiredVirtualProcessors"] = "2"
        set_current(g.entry, g.row, 2, "2.00")
    else:
        g.names += "\n" + (
            "source-R1" if fault == "duplicate" else "hmcpctl-live-lpar-12345678"
        )
    with pytest.raises(g.arm.ERRORS):
        await g.preflight()
    assert not g.path.with_name("preflight.json").exists()


@pytest.mark.asyncio
async def test_authority_and_fresh_destination_before_scratch(guest, monkeypatch):
    g = guest
    assert await g.run() == 1
    await g.preflight()
    for path in (
        g.results.with_name("other.json"),
        g.results.parent.parent / "results.json",
    ):
        with pytest.raises(ValueError):
            g.arm.begin(g.config, g.hmc, g.digest, path)
    with pytest.raises(ValueError):
        g.arm.begin(g.config, g.hmc, "e" * 64, g.results)
    with pytest.raises(ValueError):
        g.arm.begin(replace(g.config, lp3_name="changed"), g.hmc, g.digest, g.results)

    def dirty(candidate):
        assert candidate == {"commit": "c" * 40, "tree": "d" * 40}
        raise ValueError("dirty")

    with monkeypatch.context() as patch:
        patch.setattr(private_files, "validate_deployed_candidate", dirty)
        assert await g.run() == 1
    stale = evidence.observations_path(str(g.results))
    stale.touch()
    assert await g.run() == 1
    assert not g.scratch.calls and not g.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "reply"),
    [
        ("proc", "8_"),
        ("proc", "8e0"),
        ("proc", "８.00"),
        ("mem", "100000,２５６"),
        ("mem", "100000,512"),
        ("mem", "1_00000,256"),
    ],
)
@pytest.mark.parametrize("cleanup", [False, True])
async def test_bound_scratch_capacity_requires_decimal_cells(
    guest, monkeypatch, kind, reply, cleanup
):
    answer = guest.scratch.answer

    def corrupt(tool, kwargs):
        status, data = answer(tool, kwargs)
        if (
            tool == "hmc_run_command"
            and kwargs["cmd"].startswith("lshwres -r " + kind)
            and (not cleanup or guest.scratch.deleted)
        ):
            return "PASS", reply
        return status, data

    monkeypatch.setattr(guest.scratch, "answer", corrupt)
    await guest.preflight()
    with pytest.raises(ValueError, match="ASCII|region differs"):
        await guest.run()
    assert len(guest.puts) == int(cleanup)
    assert not guest.writes


@pytest.mark.asyncio
async def test_stale_inventory_before_scratch(guest):
    await guest.preflight()
    guest.names += "\nnew"
    with pytest.raises(ValueError):
        await guest.run()
    assert all(tool == "hmc_run_command" for tool, _ in guest.scratch.calls)
    assert not guest.writes
    assert json.loads(guest.results.read_text())["run"]["partial"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "delete_refused",
        "set_refused",
        "ignore_memory_write",
        "pool_drift",
    ],
)
async def test_failed_scratch_blocks_all_guest_calls(guest, fault):
    setattr(guest.scratch, fault, True)
    await guest.preflight()
    assert await guest.run() == 1
    assert not guest.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "step"),
    [
        ("refused", 1),
        ("lost", 1),
        ("empty", 2),
        ("drift", 2),
        ("pending", 1),
        ("pending", 3),
        ("wrong-id", 3),
        ("unobserved", 1),
        ("no-feed", 1),
        ("two-feeds", 1),
        ("no-guard", 1),
        ("two-guards", 1),
        ("duplicate-observation", 1),
        ("post-detail", 1),
        ("stale-cpu", 3),
        ("stale-policy", 1),
        ("malformed-native", 1),
        ("inner-id", 1),
        ("atom", 1),
        ("name", 1),
        ("kind", 1),
        ("number", 1),
        ("malformed", 1),
        ("type", 1),
        ("parent", 1),
        ("link", 1),
        ("unreadable", 4),
        ("unexpected-warning", 4),
    ],
)
async def test_uncertainty_never_replays_or_compensates(guest, fault, step):
    g = guest
    await g.preflight()
    g.fault, g.fault_at = fault, step
    assert await g.run() == 1
    assert len(g.writes) == step
    if fault in ("no-guard", "two-guards", "no-feed", "two-feeds"):
        assert "POST" not in g.raw_calls
    rows = json.loads(g.results.read_text())["results"]
    assert len([r for r in rows if r["tool"] == "guest intent"]) == step
    assert len([r for r in rows if r["tool"] == "guest readback"]) == step - 1
    with pytest.raises(g.arm.ERRORS):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}
    assert await g.run() == 1
    assert len(g.writes) == step


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["guest intent", "guest readback"])
async def test_checkpoint_failure_stops_writes(guest, monkeypatch, tool):
    g = guest
    await g.preflight()
    original = evidence.write_results

    def fail(path, document, **kwargs):
        rows = json.loads(document)["results"] if path == g.results else []
        if rows and rows[-1]["tool"] == tool:
            raise OSError("simulated full disk")
        return original(path, document, **kwargs)

    monkeypatch.setattr(evidence, "write_results", fail)
    assert await g.run() == 1
    assert len(g.writes) == (0 if tool == "guest intent" else 1)
    with pytest.raises(ValueError):
        await g.recover()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "duplicate",
        "reordered",
        "bad-target",
        "partial",
        "sidecar",
        "config",
        "candidate",
        "scratch",
    ],
)
async def test_recovery_refuses_tampering_and_residue(guest, fault):
    g = guest
    await g.preflight()
    assert await g.run() == 0
    doc = json.loads(g.results.read_text())
    rows = doc["results"]
    first = next(i for i, row in enumerate(rows) if row["tool"] == "guest intent")
    if fault == "missing":
        rows.pop(first)
    elif fault == "duplicate":
        rows.append(rows[first])
    elif fault == "reordered":
        rows[first], rows[first + 1] = rows[first + 1], rows[first]
    elif fault == "bad-target":
        rows[first]["data"]["resources"]["desired_memory"] += 256
    elif fault == "partial":
        doc["run"]["partial"] = True
    elif fault == "config":
        doc["config"]["lp3_name"] = "changed"
    elif fault == "candidate":
        doc["run"]["tested_commit"] = "d" * 40
    elif fault == "sidecar":
        evidence.observations_path(str(g.results)).write_text("[]")
    else:
        g.names += "\nhmcpctl-live-lpar-11111111"
    g.results.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
async def test_failed_first_recovery_cannot_be_replaced(guest):
    g = guest
    await g.preflight()
    assert await g.run() == 0
    g.mem["RuntimeMemory"] = "2304"
    with pytest.raises(ValueError):
        await g.recover()
    reads = len(g.b.reads)
    g.mem["RuntimeMemory"] = "2048"
    with pytest.raises(ValueError, match="diagnostic"):
        await g.recover()
    assert len(g.b.reads) > reads
    assert json.loads(g.receipt.read_text()) == {"held": True}
    assert len(g.writes) == 4


@pytest.mark.asyncio
async def test_success_consumes_preflight_and_binds_every_file(guest):
    g = guest
    await g.preflight()
    assert await g.run() == 0
    await g.recover()
    with pytest.raises(ValueError):
        g.arm.begin(g.config, g.hmc, g.digest, g.results.with_name("other.json"))
    assert await g.run() == 1
    doc = json.loads(g.results.read_text())
    observations = json.loads(evidence.observations_path(str(g.results)).read_text())
    g.arm.verify_receipt(g.results, doc, observations)
    with pytest.raises(ValueError):
        g.arm.verify_receipt(g.results, doc | {"other": True}, observations)
    with pytest.raises(ValueError):
        g.arm.verify_receipt(g.results, doc, observations[:-1])
    private_files.write(g.path, fixture_data() | {"host": "different"})
    with pytest.raises(ValueError):
        g.arm.verify_receipt(g.results, doc, observations)


def test_recovery_entry_requires_explicit_digest(guest, monkeypatch):
    import asyncio

    g = guest
    asyncio.run(g.preflight())
    assert asyncio.run(g.run()) == 0
    args = ["--results", str(g.results)]
    with pytest.raises(SystemExit):
        live_test_recovery.main(args)
    monkeypatch.setattr(config.LiveTestConfig, "from_env_file", lambda: g.config)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda: g.hmc)
    assert live_test_recovery.main([*args, "--dlpar-sha256", "f" * 64]) == 2
    assert not g.receipt.exists()
    assert live_test_recovery.main([*args, "--dlpar-sha256", g.digest]) == 0


@pytest.mark.parametrize("fault", ["unreadable", "not an object"])
def test_a_failed_second_read_is_reported(guest, monkeypatch, capsys, fault):
    import asyncio

    from live_test import st42_history

    g = guest
    asyncio.run(g.preflight())
    assert asyncio.run(g.run()) == 0
    monkeypatch.setattr(config.LiveTestConfig, "from_env_file", lambda: g.config)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda: g.hmc)

    def read(_path):
        if fault == "unreadable":
            raise OSError("gone")
        return []

    monkeypatch.setattr(st42_history, "read_result", read)
    args = ["--results", str(g.results), "--dlpar-sha256", g.digest]

    assert live_test_recovery.main(args) == 2

    printed = capsys.readouterr()
    assert "NOT READ  the results file" in printed.err
    assert "recovery passed" not in printed.out
    assert g.receipt.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["guest", "malformed", "wrong-name", "wrong-id"])
async def test_scratch_reply_cannot_alias_guest(guest, fault):
    g = guest
    g.config = replace(g.config, dedicated_pcie_system_name="")
    _, g.digest = g.arm.bind(g.config, g.hmc)
    await g.preflight()
    g.create_fault = fault
    assert await g.run() == 1
    assert len(g.puts) == 1
    assert not g.writes and not g.stamps
    assert not any(
        tool.startswith(("hmc_modify", "hmc_delete", "hmc_dlpar"))
        for tool, _ in g.scratch.calls
    )
    assert not g.scratch.deleted


@pytest.mark.asyncio
async def test_scratch_disagreement_never_creates(guest):
    guest.names += "\nother"
    await guest.preflight()
    with pytest.raises(ValueError, match="scratch reads"):
        await guest.run()
    assert not guest.writes
    assert all(tool == "hmc_run_command" for tool, _ in guest.scratch.calls)


@pytest.mark.parametrize(
    "failure", ["credentials", "settings", "fixture", "preflight", "results", "row"]
)
def test_recovery_startup_failure_is_permanent(guest, monkeypatch, capsys, failure):
    import asyncio

    g = guest
    asyncio.run(g.preflight())
    assert asyncio.run(g.run()) == 0
    args = ["--results", str(g.results), "--dlpar-sha256", g.digest]

    def settings():
        if failure == "settings":
            raise ValueError("unreadable settings")
        return g.config

    monkeypatch.setattr(config.LiveTestConfig, "from_env_file", settings)
    monkeypatch.setattr(
        runner, "_bootstrap_config", lambda: None if failure == "credentials" else g.hmc
    )
    if failure in ("fixture", "preflight", "results"):
        g.path.with_name(f"{failure}.json").chmod(0o400)
    whole = g.results.read_text()
    if failure == "row":
        damaged = json.loads(whole)
        damaged["results"][0]["subtask"] = "39"
        g.results.write_text(json.dumps(damaged))
    assert live_test_recovery.main(args) == 2
    assert ("results row 1: " in capsys.readouterr().err) == (failure == "row")
    if failure == "row":
        g.results.write_text(whole)
    assert json.loads(g.receipt.read_text()) == {"held": True}
    if failure in ("fixture", "preflight", "results"):
        g.path.with_name(f"{failure}.json").chmod(0o600)
    reads = len(g.b.reads)
    monkeypatch.setattr(config.LiveTestConfig, "from_env_file", lambda: g.config)
    monkeypatch.setattr(runner, "_bootstrap_config", lambda: g.hmc)
    assert live_test_recovery.main(args) == 2
    assert len(g.b.reads) > reads
    doc = json.loads(g.results.read_text())
    observations = json.loads(evidence.observations_path(str(g.results)).read_text())
    with pytest.raises(ValueError, match="receipt"):
        g.arm.verify_receipt(g.results, doc, observations)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["guest intent", "guest readback"])
@pytest.mark.parametrize("result", [None, "failed", "skipped", "passed"])
async def test_recovery_refuses_inconsistent_guest_result(guest, tool, result):
    g = guest
    await g.preflight()
    assert await g.run() == 0
    doc = json.loads(g.results.read_text())
    step = next(row for row in reversed(doc["results"]) if row["tool"] == tool)
    if result is None:
        del step["result"]
    else:
        step["result"] = result
    g.results.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "detail-foreign-owner",
        "detail-extra-line",
        "detail-malformed-owner",
        "detail-duplicate-owner",
        "detail-missing-owner",
        "detail-uuid",
        "detail-parent",
        "detail-duplicate",
        "detail-nested",
        "detail-attribute",
        "detail-namespace",
        "detail-processor",
        "detail-capability",
        "detail-runtime",
        "detail-runtime-mode",
        "detail-runtime-sharing",
        "detail-runtime-invalid",
        "detail-runtime-missing",
        "bad-pool",
        "bad-weight",
        "missing-weight",
        "detail-malformed-weight",
        "detail-malformed-pool",
        "detail-malformed-units",
        "detail-malformed-memory",
    ],
)
async def test_original_detail_identity(guest, fault):
    g = guest
    g.raw_fault = fault
    with pytest.raises(g.arm.ERRORS):
        await g.preflight()
    g.raw_fault = None
    await g.preflight()
    assert await g.run() == 0
    g.raw_fault = fault
    with pytest.raises(g.arm.ERRORS):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "query"),
    [
        (None, ""),
        (None, "?group=Advanced"),
        (None, "?group=Other"),
        ("latin1", ""),
        ("native-blank", ""),
        ("native-duplicate", ""),
        ("native-extra-line", ""),
        ("native-terminator", ""),
        ("GET-extra-line", ""),
        ("GET-foreign-owner", ""),
        ("GET-malformed-owner", ""),
        ("GET-duplicate-owner", ""),
        ("GET-missing-owner", ""),
        ("POST-foreign-owner", ""),
        ("GET-duplicate", ""),
        ("GET-malformed-weight", ""),
        ("GET-malformed-pool", ""),
        ("GET-malformed-units", ""),
        ("GET-malformed-memory", ""),
        ("POST-malformed-weight", ""),
        ("GET-runtime", ""),
        ("GET-policy-mode", ""),
        ("GET-policy-pool", ""),
        ("GET-policy-weight", ""),
        ("POST-policy-mode", ""),
        ("POST-policy-pool", ""),
        ("POST-policy-weight", ""),
        ("GET-runtime-mode", ""),
        ("GET-runtime-sharing", ""),
        ("GET-runtime-invalid", ""),
        ("POST-runtime", ""),
        ("POST-cpu", ""),
        ("POST-memory", ""),
        ("POST-third", ""),
        ("POST-rmc", ""),
        ("GET-nested", ""),
        ("GET-attribute", ""),
        ("GET-namespace", ""),
        ("GET-processor", ""),
        ("GET-capability", ""),
        ("POST-nested", ""),
        ("POST-attribute", ""),
        ("POST-namespace", ""),
        ("missing-detail", ""),
        ("sync", ""),
        ("memory", ""),
        ("current", ""),
        ("entitlement", ""),
        ("restore", ""),
        ("POST-duplicate", ""),
        ("POST-parent", ""),
    ],
)
async def test_original_identity_through_fastmcp(guest, monkeypatch, fault, query):
    g = guest
    await g.preflight()
    g.use_mcp = True
    if fault and fault.startswith("native-"):
        own = "[hmcpctl owner:hmcpctl created:2026-10-26]"
        description = {
            "native-blank": "",
            "native-duplicate": own + " [hmcpctl owner:foreign created:2026-10-26]",
            "native-extra-line": "another\n" + own + "\n",
            "native-terminator": own + "\r\n",
        }[fault]
        monkeypatch.setattr(
            "hmcpctl.operations.lpar.ownership.get_lpar_description",
            AsyncMock(return_value=description),
        )
    monkeypatch.setattr(runner, "served_client", g.real_client)
    monkeypatch.setattr(runner, "served_schemas", g.real_schemas)
    g.raw_fault, g.query = fault, query
    succeeds = (
        fault in (None, "latin1", "native-terminator") and query != "?group=Other"
    )
    assert await g.run() == (0 if succeeds else 1)
    writes = g.raw_calls.count("POST")
    if succeeds:
        assert writes == 4
        await g.recover()
    else:
        expected = (
            3
            if fault in ("restore", "POST-third")
            else int(bool(fault and fault.startswith("POST")))
        )
        assert writes == expected
        with pytest.raises(g.arm.ERRORS):
            await g.recover()


_ROOT = "/rest/api/uom/LogicalPartition/"
_DIRECT = f"{_ROOT}{SOURCE.upper()}?group=Advanced"
_DOUBLE = f"https://hmc.test:443{_ROOT}{SOURCE}/{SOURCE.upper()}?group=Advanced"
_PAIR = (_DIRECT, _DOUBLE)
_MANAGED = f"/rest/api/uom/ManagedSystem/{SYSTEM}/LogicalPartition/{SOURCE}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "links", "fault", "writes"),
    [
        ("both", (_MANAGED,), None, 4),
        ("both", (f"/rest/api/uom/ManagedSystem/{SYSTEM}",), "related", 4),
        ("both", _PAIR, None, 4),
        ("both", _PAIR[::-1], None, 4),
        ("GET", (_DOUBLE,), None, 0),
        ("GET", (_DOUBLE,), "related", 0),
        ("POST", (_DOUBLE,), "related", 1),
        ("GET", (_MANAGED + "?group=Advanced", _DOUBLE), None, 0),
        ("GET", _PAIR, "GET-runtime", 0),
        ("GET", _PAIR, "related", 0),
        ("POST", _PAIR, "related", 1),
        ("GET", _PAIR, "implicit", 0),
        ("GET", _PAIR, "long-s", 0),
        ("GET", (_DIRECT, _DOUBLE.replace("443", "marker")), None, 0),
        ("detail", _PAIR, None, 0),
        ("GET", (*_PAIR, _DIRECT), None, 0),
        ("GET", (_DIRECT, _DIRECT), None, 0),
        ("GET", (_DOUBLE, _DOUBLE), None, 0),
        ("GET", (_DIRECT.replace(SOURCE.upper(), SYSTEM), _DOUBLE), None, 0),
        ("GET", (_DIRECT, _DOUBLE.replace(SOURCE, SYSTEM)), None, 0),
        ("GET", (_DIRECT, _DOUBLE.replace(SOURCE.upper(), SYSTEM)), None, 0),
        ("GET", (_DIRECT, _DOUBLE.replace("?", "/extra?")), None, 0),
        ("GET", (_DIRECT.replace(_ROOT, _ROOT + "x/../"), _DOUBLE), None, 0),
        ("GET", (_DIRECT, _DOUBLE.replace("hmc.test", "other.test")), None, 0),
        ("GET", (_DIRECT.split("?")[0], _DOUBLE), None, 0),
        ("GET", (_DIRECT, _DOUBLE.replace("Advanced", "Other")), None, 0),
        ("POST", (_DOUBLE,), None, 1),
        ("POST", _PAIR, "swap", 1),
        ("POST", _PAIR, "omit", 1),
    ],
)
async def test_advanced_links(guest, monkeypatch, stage, links, fault, writes):
    await guest.preflight()
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    real_call = guest.real_call

    async def echo(*args, **kwargs):
        status, data = await real_call(*args, **kwargs)
        if fault == "swap":
            data["link"] = _DIRECT
        if fault == "omit":
            data.pop("link")
        return status, data

    guest.real_call = echo
    guest.raw_fault = fault
    raw = "".join(f'<link rel="SELF" href="{href}"/>' for href in links)
    relations = {
        "related": 'rel="related" ',
        "implicit": "",
        "long-s": 'rel="&#x17F;elf" ',
    }
    if fault in relations:
        rel = relations[fault]
        raw = raw.replace(f'rel="SELF" href="{links[-1]}"', f'{rel}href="{links[-1]}"')
    guest.links = (
        dict.fromkeys(("GET", "POST"), raw) if stage == "both" else {stage: raw}
    )
    assert await guest.run() == (0 if writes == 4 else 1)
    assert guest.raw_calls.count("POST") == writes
    if writes == 4:
        await guest.recover()


def test_advanced_links_port_diagnostic(guest):
    link = {"rel": "SELF", "href": _DOUBLE.replace("443", "marker")}
    with pytest.raises(ValueError, match="^ST39 invalid partition reference$"):
        guest.arm._pair_path(link, "https://hmc.test:443", "group=Advanced")


_CONSOLE_URL = f"https://hmc.test:443/rest/api/uom/ManagementConsole/{SYSTEM}"
_CONSOLE = f'<link rel="MANAGEMENT_CONSOLE" href="{_CONSOLE_URL}"/>'
_PLAIN = tuple(href.split("?")[0] for href in _PAIR)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "links", "console", "writes"),
    [
        ("detail", _PLAIN, "", 4),
        ("detail", _PLAIN[::-1], _CONSOLE, 4),
        ("detail", _PLAIN[:1], _CONSOLE, 4),
        ("both", _PAIR, _CONSOLE, 4),
        ("both", _PAIR[:1], _CONSOLE, 4),
        ("detail", _PAIR, _CONSOLE, 0),
        ("GET", _PLAIN, _CONSOLE, 0),
        ("GET", _PAIR[1:], _CONSOLE, 0),
        ("GET", (), _CONSOLE, 0),
        ("GET", _PAIR, _CONSOLE * 2, 0),
        ("GET", _PAIR, _CONSOLE.replace("/>", "><nested/></link>"), 0),
        ("GET", _PAIR, _CONSOLE.replace("MANAGEMENT_CONSOLE", "related"), 0),
        ("GET", _PAIR, _CONSOLE.replace("hmc.test", "other.test"), 0),
        ("GET", _PAIR, _CONSOLE.replace("https://hmc.test:443", ""), 0),
        ("GET", _PAIR, _CONSOLE.replace(SYSTEM, "not-uuid"), 0),
        ("GET", _PAIR, _CONSOLE.replace(SYSTEM, SYSTEM + "/extra"), 0),
        ("GET", _PAIR, _CONSOLE.replace(SYSTEM, SYSTEM + "?group=Advanced"), 0),
        ("GET", _PAIR, _CONSOLE.replace(SYSTEM, SYSTEM + "#"), 0),
        ("GET", _PAIR, _CONSOLE.replace("/>", ' type="extra"/>'), 0),
        ("POST", _PAIR, _CONSOLE.replace(":443", ":444"), 1),
    ],
)
async def test_partition_companion(guest, monkeypatch, stage, links, console, writes):
    await guest.preflight()
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    raw = console + "".join(f'<link rel="SELF" href="{href}"/>' for href in links)
    guest.links = (
        dict.fromkeys(("GET", "POST"), raw) if stage == "both" else {stage: raw}
    )
    assert await guest.run() == (0 if writes == 4 else 1)
    assert guest.raw_calls.count("POST") == writes
    if writes == 4:
        await guest.recover()


def test_partition_request_case(guest):
    from xml.etree import ElementTree

    entry = ElementTree.Element("entry")
    for href in _PLAIN:
        ElementTree.SubElement(
            entry, "{http://www.w3.org/2005/Atom}link", rel="SELF", href=href
        )

    def read(path):
        return guest.arm._checked_links(entry, path, fixture_data(), guest.hmc.base_url)

    assert read(_ROOT + SOURCE.upper()) == _PLAIN
    with pytest.raises(ValueError):
        read(_ROOT.lower() + SOURCE)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["mode", "pool", "weight"])
async def test_recovery_refuses_consistent_cpu_policy_drift(guest, field):
    g = guest
    await g.preflight()
    assert await g.run() == 0
    g.raw_fault = "detail-policy-" + field
    with pytest.raises(g.arm.ERRORS):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["primary", "oracle-count", "oracle-units", "oracle-memory", "free"]
)
async def test_strict_native_quantities(guest, fault):
    guest.native_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.preflight()
    assert not guest.path.with_name("preflight.json").exists()
    guest.native_fault = None
    await guest.preflight()
    assert await guest.run() == 0
    guest.native_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad", ["another\n{}", "\n{}", "{}\n\n", "{}\rother", "{}\x00"]
)
async def test_native_owner_requires_one_row(guest, bad):
    owner = guest.b.owner
    owner.side_effect = None
    stamp = "[hmcpctl owner:hmcpctl created:2026-10-26]"
    owner.return_value = bad.format(stamp)
    with pytest.raises(ValueError):
        await guest.preflight()
    owner.return_value = stamp + "\n"
    await guest.preflight()
    assert await guest.run() == 0
    owner.return_value = bad.format(stamp)
    with pytest.raises(ValueError):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
async def test_owner_witness_is_limited_to_one_guest_and_attempt(guest):
    from hmcpctl.operations.lpar.ownership import authorize_lpar_mutation

    hmc = guest.b.hmc
    guest.b.owner.side_effect = None
    guest.b.owner.return_value = ""
    with guest.arm.observe(fixture_data(), guest.hmc, {"membership": {}, "detail": {}}):
        await authorize_lpar_mutation(hmc, "elsewhere", "source-R1")
        await authorize_lpar_mutation(hmc, "sys-R1", "another")
        with pytest.raises(ValueError, match="matching guest ownership"):
            await authorize_lpar_mutation(hmc, "sys-R1", "source-R1")
    await authorize_lpar_mutation(hmc, "sys-R1", "source-R1")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("source", ["name", "proc", "mem", "admission", "guard"])
async def test_guest_ssh_overflow_holds_the_first_intent(
    guest, monkeypatch, source, stream
):
    from hmcpctl.ssh import profiles, transport

    await guest.preflight()
    limit = 1024**2 if source == "name" else 65536
    payload = b"x" * (limit + 1)
    conn, _ = bounded_connection(
        monkeypatch,
        stdout=payload if stream == "stdout" else b"",
        stderr=payload if stream == "stderr" else b"",
    )

    async def system(config, command, **kwargs):
        if guest.writes and source in command.split():
            return await transport.run_hmc_command(config, command, **kwargs)
        return await guest.cli(config, command, **kwargs)

    async def admission(config, system, name, **kwargs):
        if guest.writes:
            return await profiles.get_lpar_description(config, system, name, **kwargs)
        return await guest.b.owner(config, system, name, **kwargs)

    if source == "guard":
        guest.use_mcp = True
        monkeypatch.setattr(runner, "served_client", guest.real_client)
        monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
        monkeypatch.setattr(
            "hmcpctl.operations.lpar.ownership.get_lpar_description",
            profiles.get_lpar_description,
        )
    elif source == "admission":
        monkeypatch.setattr(processor_move, "get_lpar_description", admission)
    else:
        monkeypatch.setattr(memory_move, "run_hmc_command", system)
    assert await guest.run() == 1
    conn.abort.assert_called_once()
    assert guest.raw_calls.count("POST") == int(source != "guard")
    assert len(guest.writes) == 1
    rows = json.loads(guest.results.read_text())["results"]
    assert [r["tool"] for r in rows if r["tool"].startswith("guest ")] == [
        "guest intent",
        "guest sequence",
    ]
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [128, 65536, 1024**2])
async def test_observed_guard_keeps_tighter_budgets(guest, requested):
    from hmcpctl.operations.lpar.ownership import authorize_lpar_mutation

    with guest.arm.observe(fixture_data(), guest.hmc, {"membership": {}, "detail": {}}):
        await authorize_lpar_mutation(
            guest.b.hmc, "sys-R1", "source-R1", max_output_bytes=requested
        )
        assert guest.b.owner.await_args.kwargs == {
            "max_output_bytes": min(requested, 65536)
        }
        await authorize_lpar_mutation(guest.b.hmc, "sys-R1", "different")
        assert not guest.b.owner.await_args.kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["changed", "missing", "duplicate", "alias", "error", "invalid"]
)
async def test_guard_rejects_system_drift_before_ssh(guest, monkeypatch, fault):
    from hmcpctl.errors import HMCError

    baseline = {"UUID": SYSTEM, "SystemName": "sys-R1"}

    async def summaries():
        if not guest.writes:
            return [baseline]
        if fault == "error":
            raise HMCError("missing")
        changed = baseline | {"SystemName": "changed"}
        return {
            "changed": [changed],
            "invalid": [{"SystemName": "sys-R1"}],
            "missing": [{"UUID": SYSTEM}],
            "duplicate": [baseline, changed],
            "alias": [baseline, baseline | {"UUID": xml.OTHER}],
        }[fault]

    fallback = AsyncMock(return_value="sys-R1")
    description = AsyncMock(return_value="[hmcpctl owner:hmcpctl created:2026-10-26]")
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.resolve_system_cli_name", fallback
    )
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.get_lpar_description", description
    )
    guest.summaries.side_effect = summaries
    await guest.preflight()
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    assert await guest.run() == 1
    fallback.assert_not_called()
    description.assert_not_called()
    assert len(guest.writes) == 1 and "POST" not in guest.raw_calls
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
async def test_observed_owner_requires_both_ids_and_names(guest):
    from hmcpctl.operations.lpar.ownership import resolve_lpar_ownership_names

    hmc = guest.b.hmc
    with guest.arm.observe(fixture_data(), guest.hmc, {}):
        with pytest.raises(ValueError, match="different system"):
            await resolve_lpar_ownership_names(hmc, xml.OTHER, xml.OTHER, SOURCE)
        with patch.object(hmc, "get_logical_partition", guest.read):
            guest.entry["Resource"]["PartitionName"] = "changed"
            with pytest.raises(ValueError, match="different partition name"):
                await resolve_lpar_ownership_names(hmc, SYSTEM, SYSTEM, SOURCE.upper())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", SUMMARY_FAULTS)
async def test_snapshot_requires_complete_system_response(guest, fault):
    guest.summary_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.preflight()
    guest.b.owner.assert_not_called()
    guest.summary_fault = None
    await guest.preflight()
    assert await guest.run() == 0
    guest.summary_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", SUMMARY_FAULTS)
@pytest.mark.parametrize("stage", ["guest", "stamp"])
async def test_mutation_requires_complete_system_response(
    guest, monkeypatch, fault, stage
):
    await guest.preflight()
    guest.summary_fault, guest.summary_stage = fault, stage
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    guard = AsyncMock(return_value="[hmcpctl owner:hmcpctl created:2026-10-26]")
    monkeypatch.setattr("hmcpctl.operations.lpar.ownership.get_lpar_description", guard)
    assert await guest.run() == 1
    assert len(guest.writes) == int(stage == "guest")
    assert len(guest.stamps) == int(stage == "guest")
    assert "POST" not in guest.raw_calls
    guard.assert_not_called()
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
async def test_complete_distinct_systems_admitted(guest, monkeypatch):
    guest.summary_fault = "valid"
    await guest.preflight()
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    assert await guest.run() == 0
    assert guest.raw_calls.count("POST") == 4
    await guest.recover()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", FEED_FAULTS)
async def test_scoped_guest_feed_in_admission_and_recovery(guest, fault):
    guest.feed_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.preflight()
    guest.b.owner.assert_not_called()
    guest.feed_fault = None
    await guest.preflight()
    assert await guest.run() == 0
    guest.feed_fault = fault
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", FEED_FAULTS)
async def test_scoped_guest_feed_prevents_mcp_edit(guest, monkeypatch, fault):
    await guest.preflight()
    guest.feed_fault = fault
    guest.feed_on_write = True
    guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    assert await guest.run() == 1
    assert len(guest.writes) == 1 and "POST" not in guest.raw_calls
    with pytest.raises(guest.arm.ERRORS):
        await guest.recover()
    assert json.loads(guest.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
async def test_capped_guest_needs_no_uncapped_weight(guest):
    guest.capped = True
    await guest.preflight()
    assert await guest.run() == 0
    await guest.recover()
    attempt = json.loads(guest.results.read_text())["dlpar_attempt"]
    assert attempt["baseline"]["cpu_policy"] == {
        "mode": "capped",
        "pool": 0,
        "weight": None,
    }


@pytest.fixture
def unknown_guest(guest, monkeypatch):
    guest.capped = guest.unknown = guest.use_mcp = True
    monkeypatch.setattr(runner, "served_client", guest.real_client)
    monkeypatch.setattr(runner, "served_schemas", guest.real_schemas)
    return guest


@pytest.mark.asyncio
async def test_unknown_capped_round_trip(unknown_guest):
    g = unknown_guest
    await g.preflight()
    assert await g.run() == 0
    assert g.raw_calls.count("POST") == 4
    await g.recover()
    attempt = json.loads(g.results.read_text())["dlpar_attempt"]
    assert attempt["baseline"]["cpu_policy"] == {
        "mode": "capped",
        "runtime_mode": "Unknown",
        "pool": 0,
        "weight": None,
    }
    assert g.policy_reads == 15


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("lpar_id", "8"),
        ("lpar_name", "wrong"),
        ("curr_proc_mode", "ded"),
        ("pend_proc_mode", "ded"),
        ("curr_sharing_mode", "uncap"),
        ("pend_sharing_mode", "uncap"),
        ("curr_shared_proc_pool_id", "1"),
        ("pend_shared_proc_pool_id", ""),
        ("curr_uncap_weight", "1"),
        ("pend_uncap_weight", "0.0"),
        ("run_uncap_weight", "1"),
        ("run_proc_units", "2e0"),
        ("pend_proc_units", "2.10"),
        ("curr_procs", "2"),
        ("run_procs", "3\nextra"),
        ("run_procs", '"malformed'),
        ("run_procs", "3,extra"),
    ],
)
async def test_unknown_cli_refusal(unknown_guest, field, value):
    g = unknown_guest
    g.policy_fault = {field: value}
    with pytest.raises(ValueError, match="ST39 (capped|requires|malformed)"):
        await g.preflight()
    assert g.policy_reads == 1 and not g.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["uncapped", "missing", "lowercase", "weighted", "configured"]
)
async def test_unknown_rest_refusal(unknown_guest, fault):
    g = unknown_guest
    g.capped = fault != "uncapped"
    g.raw_fault = fault
    with pytest.raises(ValueError, match="sharing modes"):
        await g.preflight()
    assert not g.writes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "read,posts", [(2, 0), (3, 0), (4, 0), (5, 1), (14, 4), (15, 4)]
)
async def test_unknown_cli_drift(unknown_guest, read, posts):
    g = unknown_guest
    await g.preflight()
    g.policy_fault_at = read
    g.policy_fault = {"run_uncap_weight": "1"}
    if read == 2:
        with pytest.raises(ValueError, match="ST39 capped"):
            await g.run()
        assert all(tool == "hmc_run_command" for tool, _ in g.scratch.calls)
        assert json.loads(g.results.read_text())["run"]["partial"]
        assert not g.writes
    else:
        assert await g.run() == (0 if read == 15 else 1)
    assert g.raw_calls.count("POST") == posts
    with pytest.raises(g.arm.ERRORS):
        await g.recover()
    assert json.loads(g.receipt.read_text()) == {"held": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("stage,posts", [("GET", 0), ("POST", 1)])
async def test_unknown_rest_drift(unknown_guest, stage, posts):
    g = unknown_guest
    await g.preflight()
    g.raw_fault = stage + "-runtime-sharing"
    assert await g.run() == 1
    assert g.raw_calls.count("POST") == posts


def test_fixture_requires_canonical_uuids(guest):
    for key in ("uuid", "system_uuid"):
        lettered = fixture_data() | {key: "cccccccc" + SOURCE[8:]}
        guest.arm._validate_fixture(lettered)
        lettered[key] = lettered[key].upper()
        with pytest.raises(ValueError, match="lowercase canonical UUIDs"):
            guest.arm._validate_fixture(lettered)


@pytest.mark.asyncio
async def test_round_trip_with_uuids_in_another_letter_case(guest):
    """The partition feed and the guest's own entry spell the UUIDs differently."""
    g = guest
    g.entry["UUID"] = SOURCE.upper()
    original = g.rest_inventory

    async def respelled(method, path, **kwargs):
        response = await original(
            method, path.replace(SOURCE.upper(), SOURCE), **kwargs
        )
        if path.endswith("/LogicalPartition"):
            text = response.text.replace(SOURCE, SOURCE.upper())
            text = text.replace(SCRATCH_UUID, SCRATCH_UUID.lower())
            response = httpx.Response(200, text=text, request=response.request)
        return response

    g.rest_inventory = g.b.hmc._request_with_uuid_path_arguments = respelled
    await g.preflight()
    saved = json.loads(g.path.with_name("preflight.json").read_text())
    assert saved["baseline"]["peer"]["uuid"] == SOURCE.upper()
    assert await g.run() == 0
    await g.recover()
    assert g.scratch.deleted and len(g.writes) == 4


@pytest.mark.asyncio
async def test_other_partitions_in_the_feed_are_not_the_guest(guest):
    feed = guest.guest_feed
    other = guest.partition("other", xml.OTHER)
    guest.guest_feed = lambda fault: [*feed(fault), other]
    await guest.preflight()


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [SYSTEM, "malformed", None])
async def test_another_contained_partition_is_not_the_guest(guest, monkeypatch, found):
    contained = AsyncMock(return_value=("LogicalPartition", found))
    monkeypatch.setattr(guest.arm, "contained_partition", contained)
    with pytest.raises(ValueError, match="requires the contained guest"):
        await guest.arm._guest_peer(guest.b.hmc, fixture_data())


@pytest.mark.asyncio
@pytest.mark.parametrize("found", [SYSTEM, "malformed", None])
async def test_snapshot_of_another_guest_is_refused(guest, monkeypatch, found):
    read = guest.arm._guest_peer

    async def substituted(hmc, f):
        return {**await read(hmc, f), "uuid": found}

    monkeypatch.setattr(guest.arm, "_guest_peer", substituted)
    monkeypatch.setattr(guest.arm, "_corroborate", AsyncMock())
    with pytest.raises(ValueError, match="guest identity or scratch inventory"):
        await guest.preflight()


@pytest.mark.asyncio
async def test_scratch_reply_naming_the_guest_in_another_case(guest, monkeypatch):
    lookup = AsyncMock(return_value=None)
    submit = AsyncMock(return_value={"UUID": SOURCE.upper()})
    monkeypatch.setattr(guest.arm._api_lifecycle, "_creation_lookup", lookup)
    monkeypatch.setattr(guest.arm._api_lifecycle, "_submit", submit)
    state = SimpleNamespace(
        dlpar_attempt={"fixture": fixture_data()}, hmc_config=guest.hmc
    )
    run = SimpleNamespace(name=guest.scratch.name or "scratch")
    with pytest.raises(ValueError, match="creation identity ambiguous"):
        await guest.arm.create_scratch(state, run, lpar_config.RESOURCES)
    lookup.assert_awaited_once()
