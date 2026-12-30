"""Check an approved disposable guest. See docs/live-testing.md before use."""

import argparse
import asyncio
import csv
import logging
import math
import os
import re
import shlex
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()
from hmcpctl import _api_inventory as inventory  # noqa: E402 - filter imports first
from hmcpctl import api, config  # noqa: E402 - filter imports first
from hmcpctl._api_xml import observed_feed  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.operations.lpar.observation import integer  # noqa: E402
from hmcpctl.operations.lpar.processors import current  # noqa: E402
from hmcpctl.ssh import processors  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.xmlutil import leaf_text  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "SSLKEYLOGFILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
}
INTERRUPTS = (KeyboardInterrupt, asyncio.CancelledError)


def require(condition: object) -> None:
    if not condition:
        raise ValueError(
            "Stop and compare approved identities and resource evidence privately"
        )


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError(message)


def arguments(argv):
    parser = SafeParser(add_help=False, allow_abbrev=False)
    flags = (
        "profile",
        "hmc-host",
        "system",
        "system-uuid",
        "lpar",
        "lpar-uuid",
        "current-profile",
    )
    for flag in flags:
        parser.add_argument("--" + flag, required=True, action="append")
    parser.add_argument("--approve-write", required=True, action="count")
    args = parser.parse_args(argv)
    require(args.approve_write == 1)
    for flag in flags:
        key = flag.replace("-", "_")
        [value] = getattr(args, key)
        require(value and value.isprintable() and value.strip() == value)
        setattr(args, key, value)
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9.-]*", args.hmc_host))
    for name in (args.system, args.lpar):
        require(
            re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_. -]*", name) and not is_uuid(name)
        )
    require(is_uuid(args.system_uuid) and is_uuid(args.lpar_uuid))
    return args


def tested_commit():
    require(not any(k.upper().startswith("GIT_") for k in os.environ))
    require(Path(api.__file__).resolve() == ROOT / "src/hmcpctl/api.py")

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout

    require(not git("status", "--porcelain", "--untracked-files=all"))
    sha = git("rev-parse", "--verify", "HEAD").strip()
    require(re.fullmatch("[0-9a-f]{40}", sha))
    return sha


def configuration(args):
    require(
        not any(
            k.upper().startswith("HMC_") or k.upper() in OVERRIDES for k in os.environ
        )
    )
    doc = config.load_config_document()
    fields = config._resolved_profile_fields(doc.data, doc.path, args.profile)
    require(type(fields.get("port")) is int)
    cfg = api.HMCConfig.from_mapping(fields)
    require(cfg.host == args.hmc_host and 1 <= cfg.port <= 65535)
    require(cfg.verify_ssl and cfg.ssh_verify_host_key)
    for key in ("timeout", "ssh_timeout"):
        timeout = getattr(cfg, key)
        require(
            not isinstance(fields.get(key), bool)
            and math.isfinite(timeout)
            and timeout > 0
        )
    cfg.validate_credentials()
    return cfg


async def native(cfg, command):
    text = await run_hmc_command(
        cfg, command, include_stderr=True, max_output_bytes=1 << 20
    )
    require("[stderr]" not in text)
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    require(all(line and line.isprintable() for line in lines))
    return [next(csv.reader([line], strict=True)) for line in lines]


def selected(rows, name, uuid):
    key = resource_uuid_key(uuid)
    [row] = [r for r in rows if resource_uuid_key(r[0]) == key or r[1] == name]
    require(resource_uuid_key(row[0]) == key and row[1] == name)
    return row[2:]


@dataclass(frozen=True)
class State:
    number: int
    description: str
    saved: tuple[int, int]
    cpu: int
    memory: int
    region: int
    bounds: tuple[int, ...]


@dataclass
class Result:
    outcome: str = "SKIP"
    cleanup: str = "not-needed"


def checked_snapshot(resource, uuid, processor_row):
    snap = current._snapshot(resource, uuid, processor_row)
    require(snap["state"] == "running" and snap["partition_type"] == "AIX/Linux")
    require(not snap["operation_in_progress"] and snap["rmc"] == "active")
    require(snap["processor_mode"] == "ded" and not snap["shared"])
    require(snap["dynamic_processor"] == "true" and snap["dynamic_memory"] == "true")
    require(snap["change_location"].current_profile_sync == "Disabled")
    return snap


def quantities(resource, uuid, processor_row, mem):
    snap = checked_snapshot(resource, uuid, processor_row)
    require(
        snap["current_processors"]
        == snap["runtime_processors"]
        == snap["pending_processors"]
        > 0
    )
    require(
        snap["current_memory_mib"]
        == snap["desired_memory_mib"]
        == snap["runtime_memory_mib"]
        == mem
        > 0
    )
    return snap


def capacity(system, snap, growing):
    cpu = current._capacity(system, snap)
    mem = system["Resource"]["AssociatedSystemMemoryConfiguration"]
    region = integer(mem["MemoryRegionSize"], "MemoryRegionSize")
    total = integer(mem["ConfigurableSystemMemory"], "ConfigurableSystemMemory")
    available = integer(
        mem["CurrentAvailableSystemMemory"], "CurrentAvailableSystemMemory"
    )
    require(
        region > 0 and available <= total and snap["current_memory_mib"] % region == 0
    )
    delta = int(growing)
    require(delta <= cpu["available"] and delta * region <= available)
    cpu_limit = min(cpu["count_limit"], cpu["os_limit"], cpu["total"])
    require(
        snap["current_processors"] + delta
        <= min(
            cpu_limit,
            snap["current_maximum_processors"],
            snap["pending_maximum_processors"],
        )
    )
    require(
        snap["current_memory_mib"] + delta * region
        <= min(total, snap["current_maximum_mib"], snap["maximum_memory_mib"])
    )
    return region


def uncertain_submission(error: BaseException) -> bool:
    if isinstance(error, api.LparUpdateError):
        return (
            error.submission == "unknown"
            and error.status_code is None
            and isinstance(error.__cause__, api.HMCTransportError)
        )
    return isinstance(error, INTERRUPTS)


class Check(api.HMCClient):
    """Keep observations aligned with the facade's own fresh write inputs."""

    def __init__(self, args):
        super().__init__(configuration(args))
        self.args = args
        self.result = Result()
        self.sent = False
        self.replied = False
        self.guard = False
        self.state: State
        self.system: dict[str, Any]
        self.processor_row: dict[str, str]
        self.snapshot: current._ProcessorSnapshot
        self._http.event_hooks["response"].append(self.observe_reply)

    async def observe_reply(self, response):
        # A broken response stream can hide a refusal from the facade.
        if self.guard and response.request.method == "POST":
            self.replied = True

    async def _system_summaries(self, *, require_complete: bool):
        rows = await super()._system_summaries(
            require_complete=require_complete or self.guard
        )
        triples = [(r["UUID"], r["SystemName"], r["State"]) for r in rows]
        require(
            selected(triples, self.args.system, self.args.system_uuid) == ("operating",)
        )
        return rows

    async def get_managed_system(self, uuid):
        require(resource_uuid_key(uuid) == resource_uuid_key(self.args.system_uuid))
        return await self.frame()

    async def frame(self):
        system = await api.get_system(self, self.args.system_uuid)
        if system is None:
            raise ValueError("Missing frame")
        require(system.name == self.args.system and system.state == "operating")
        require(
            resource_uuid_key(system.uuid) == resource_uuid_key(self.args.system_uuid)
        )
        raw: dict[str, Any] = dict(system.raw)
        if self.guard:
            require(
                current._capacity(raw, self.snapshot)
                == current._capacity(self.system, self.snapshot)
            )
            key = "AssociatedSystemMemoryConfiguration"
            for field in (
                "MemoryRegionSize",
                "ConfigurableSystemMemory",
                "CurrentAvailableSystemMemory",
            ):
                require(
                    raw["Resource"][key][field] == self.system["Resource"][key][field]
                )
        return raw

    def identity(self, data):
        require("AssociatedManagedSystem" in data)
        require(leaf_text(data["Description"]) == self.state.description)
        require(leaf_text(data["LastActivatedProfile"]) == self.args.current_profile)
        require(integer(data["PartitionID"], "PartitionID") == self.state.number)
        require(data["PartitionType"] == "AIX/Linux")

    def confirm(self, row):
        require(row.name == self.args.lpar and row.state == "running")
        require(resource_uuid_key(row.uuid) == resource_uuid_key(self.args.lpar_uuid))
        self.identity(row.raw["Resource"])
        snap = quantities(
            dict(row.raw), self.args.lpar_uuid, self.processor_row, self.state.memory
        )
        require(snap["current_processors"] == self.state.cpu)
        require(bounds(snap) == self.state.bounds)

    async def _request_with_uuid_path_arguments(self, method, path, **kwargs):
        args = self.args
        if method == "POST":
            require(self.guard and not self.sent)
            prefix = "/rest/api/uom/LogicalPartition/"
            require(path.startswith(prefix) and path.endswith("?group=Advanced"))
            uid = path.removeprefix(prefix).removesuffix("?group=Advanced")
            require(resource_uuid_key(uid) == resource_uuid_key(args.lpar_uuid))
            self.sent = True
            self.replied = False
            self.result.cleanup = "unresolved"
        response = await super()._request_with_uuid_path_arguments(
            method, path, **kwargs
        )
        if self.guard and method == "GET" and "/LogicalPartition" in path:
            if path.endswith("/LogicalPartition"):
                entries = observed_feed(
                    response, path, "{" + UOM_NS + "}LogicalPartition"
                )
                rows = inventory._partition_rows(
                    self, entries, args.system_uuid, None, "LogicalPartition"
                )
                [row] = [r for r, _ in rows if r.name == args.lpar]
            else:
                selected_pair = (args.lpar_uuid, args.lpar)
                found = inventory._partition_detail(
                    self, selected_pair, args.system_uuid, response, path
                )
                if not found:
                    raise ValueError("Missing guest")
                row = found[0]
            self.confirm(row)
        return response

    async def sample(self, *, growing=False):
        args = self.args
        self.system = await self.frame()
        cfg = self.config
        frame = shlex.quote(args.system)
        systems = await native(cfg, "lssyscfg -r sys -F uuid,name,state")
        require(selected(systems, args.system, args.system_uuid) == ["Operating"])
        guests = await native(
            cfg,
            f"lssyscfg -r lpar -m {frame} -F "
            "uuid,name,lpar_id,lpar_env,state,rmc_state,curr_profile,sync_curr_profile,description",
        )
        number, role, state, rmc, profile, sync, owner = selected(
            guests, args.lpar, args.lpar_uuid
        )
        require(
            [role, state, rmc, profile, sync]
            == ["aixlinux", "Running", "active", args.current_profile, "0"]
        )
        require(re.fullmatch("[1-9][0-9]*", number))
        require(sum(row[2] == number for row in guests) == 1)
        require(owner.count("[hmcpctl") == 1)
        require(
            ownership.parse_lpar_ownership_owner(owner) == (cfg.agent_id or "hmcpctl")
        )
        self.processor_row = await processors.read_lpar_processor_quantities(
            cfg, args.system, int(number)
        )
        target = f"-m {frame} --level lpar --filter lpar_ids={number}"
        [memory] = await native(
            cfg,
            f"lshwres -r mem {target} -F "
            "lpar_id,lpar_name,mem_mode,curr_mem,pend_mem,run_mem",
        )
        require(memory[:3] == [number, args.lpar, "ded"])
        live, pending, runtime = (integer(v, "memory") for v in memory[3:])
        require(live == pending == runtime)
        profiles = await native(
            cfg,
            f"lssyscfg -r prof -m {frame} --filter lpar_ids={number} "
            "-F lpar_id,lpar_name,name,desired_procs,desired_mem",
        )
        [saved] = [r for r in profiles if r[2] == profile]
        require(saved[:2] == [number, args.lpar])
        cpu, mem = (integer(v, "saved") for v in saved[3:])
        require(cpu > 0 and mem > 0)
        detail = await inventory._detail(
            self, (args.lpar_uuid, args.lpar), args.system_uuid, advanced=True
        )
        if detail is None:
            raise ValueError("No guest observation")
        row = detail[0]
        snap = quantities(dict(row.raw), args.lpar_uuid, self.processor_row, live)
        self.snapshot = snap
        region = capacity(self.system, snap, growing)
        self.state = State(
            int(number),
            owner,
            (cpu, mem),
            snap["current_processors"],
            live,
            region,
            bounds(snap),
        )
        self.identity(row.raw["Resource"])
        return self.state

    async def change(self, op, wanted):
        args = self.args

        def compare(value):
            require(value.removesuffix("\n") == self.state.description)

        owner = ownership._OwnerWitness(
            args.system_uuid, args.system, args.lpar_uuid, args.lpar, compare
        )
        self.guard = True
        self.sent = False
        try:
            if op == "proc":
                setter = api.set_lpar_processors
                resources = api.LparResources(desired_procs=wanted.cpu)
            else:
                setter = api.set_lpar_memory
                resources = api.LparResources(desired_memory=wanted.memory)
            with ownership._observe_mutation_owner(owner):
                ack = await setter(
                    self,
                    args.lpar_uuid,
                    resources,
                    system_name_or_uuid=args.system_uuid,
                    ownership_override=False,
                )
            if not self.sent or not ack.resource:
                raise ValueError("Missing acknowledgment")
            self.check_reply(ack.resource, wanted)
        except INTERRUPTS:
            self.result.outcome = "INTERRUPTED"
            raise
        finally:
            self.guard = False

    def check_reply(self, reply, wanted):
        # A POST may still echo the old allocation. Compare its control fields
        # to the requested edit. Only a new native sample can prove the effect.
        self.identity(reply)
        cpu = reply["PartitionProcessorConfiguration"]
        active = cpu["CurrentDedicatedProcessorConfiguration"]
        count = integer(active["CurrentProcessors"], "CurrentProcessors")
        require(count in (self.state.cpu, wanted.cpu))
        expected = self.processor_row | {
            "curr_procs": str(count),
            "pend_procs": str(wanted.cpu),
        }
        entry = {"UUID": self.args.lpar_uuid, "Resource": reply}
        snap = checked_snapshot(entry, self.args.lpar_uuid, expected)
        require(bounds(snap) == wanted.bounds)
        require(snap["desired_memory_mib"] == wanted.memory)
        for key in ("current_memory_mib", "runtime_memory_mib"):
            require(snap[key] in (self.state.memory, wanted.memory))

    async def restore(self, op, baseline, temporary):
        require(await self.sample() == temporary)
        try:
            await self.change(op, baseline)
        finally:
            if self.sent and await self.sample() == baseline:
                self.result.cleanup = "restored"
        require(self.result.cleanup == "restored")

    async def run(self, results):
        baseline = await self.sample(growing=True)
        for op, result in results.items():
            self.result = result
            result.outcome = "FAIL"
            if op == "proc":
                target = replace(baseline, cpu=baseline.cpu + 1)
            else:
                require(await self.sample(growing=True) == baseline)
                target = replace(baseline, memory=baseline.memory + baseline.region)
            try:
                await self.change(op, target)
            except (api.LparUpdateError, *INTERRUPTS) as error:
                if self.sent and not self.replied and uncertain_submission(error):
                    await self.restore(op, baseline, target)
                raise
            await self.restore(op, baseline, target)
            result.outcome = "PASS"


def bounds(snap):
    return tuple(
        snap[key]
        for key in (
            "current_minimum_processors",
            "current_maximum_processors",
            "pending_minimum_processors",
            "pending_maximum_processors",
            "current_minimum_mib",
            "current_maximum_mib",
            "minimum_memory_mib",
            "maximum_memory_mib",
        )
    )


async def exercise(check, results):
    async with check:
        await check.run(results)


def main(argv: list[str] | None = None) -> int:
    results = {"proc": Result("FAIL"), "mem": Result()}
    commit = "unavailable"
    code = 2
    previous = logging.root.manager.disable
    check = None
    try:
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stdout(quiet),
            redirect_stderr(quiet),
        ):
            commit = tested_commit()
            check = Check(arguments(argv))
            check.result = results["proc"]
            code = 1
            asyncio.run(exercise(check, results))
        code = 0
    except INTERRUPTS:
        (check.result if check else results["proc"]).outcome = "INTERRUPTED"
    except Exception:  # noqa: BLE001 - only report the safe operation result
        if check and check.result.outcome == "PASS":
            check.result.outcome = "FAIL"
    finally:
        logging.disable(previous)
    for op, result in results.items():
        if result.outcome == "INTERRUPTED":
            code = 130
        print(
            f"dlpar lpar.dlpar_{op} commit={commit} {result.outcome} cleanup={result.cleanup}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
