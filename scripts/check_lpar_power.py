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
from pathlib import Path
from typing import Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()
from hmcpctl import _api_inventory as inventory  # noqa: E402 - filter imports first
from hmcpctl import api, config  # noqa: E402 - filter imports first
from hmcpctl._api_submission import acknowledgement, job_binding, submitted_parameters  # noqa: E402
from hmcpctl._api_xml import observed_feed, scalar  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.client.core import _job_request_path, _requested_job_key  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.documents.native_records import build_filter  # noqa: E402
from hmcpctl.jobs import SUCCESSFUL_JOB_STATUSES  # noqa: E402
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.operations.lpar.decommission.core import _partition_number  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402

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
            "Stop and reconcile approved power and target evidence privately"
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
    require(cfg.authorize_power_operations)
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


ON = "Running"
OFF = "Not Activated"
START = "lpar.power_on"
STOP = "lpar.power_off"
CODES = "lpar.list_refcodes"
CONSOLE = "lpar.capture_console"
GET = "job.get"
WAIT = "job.wait"


class Results:
    def __init__(self):
        self.active = START
        self.outcomes = dict.fromkeys((START, GET, WAIT, CODES, CONSOLE, STOP), "SKIP")
        self.cleanup = "not-needed"


class Check(api.HMCClient):
    """Compare existing facade observations with the approved native guest."""

    def __init__(self, args, results):
        super().__init__(configuration(args))
        self.args = args
        self.results = results
        self.state = OFF
        self.baseline: tuple[str, str] | None = None
        self.job_id: str | None = None
        self.status: str | None = None
        self.binding = None
        self.route: bytes | None = None

    async def sample(self):
        a = self.args
        systems = await native(self.config, "lssyscfg -r sys -F uuid,name,state")
        require(selected(systems, a.system, a.system_uuid) == ["Operating"])
        guests = await native(
            self.config,
            f"lssyscfg -r lpar -m {shlex.quote(a.system)} -F "
            "uuid,name,lpar_id,lpar_env,state,description",
        )
        number, role, state, owner = selected(guests, a.lpar, a.lpar_uuid)
        require(role == "aixlinux" and re.fullmatch("[1-9][0-9]*", number))
        require(sum(row[2] == number for row in guests) == 1)
        if self.baseline is None:
            require(owner.count("[hmcpctl") == 1)
            require(
                ownership.parse_lpar_ownership_owner(owner)
                == (self.config.agent_id or "hmcpctl")
            )
            self.baseline = number, owner
        require(self.baseline == (number, owner))
        return state

    async def _system_summaries(self, *, require_complete: bool):
        rows = await super()._system_summaries(require_complete=require_complete)
        triples = [(r["UUID"], r["SystemName"], r["State"]) for r in rows]
        require(
            selected(triples, self.args.system, self.args.system_uuid) == ("operating",)
        )
        return rows

    def guest(self, response, path):
        a = self.args
        if path.endswith("/LogicalPartition"):
            entries = observed_feed(response, path, "{" + UOM_NS + "}LogicalPartition")
            rows = inventory._partition_rows(
                self, entries, a.system_uuid, None, "LogicalPartition"
            )
            [(row, node)] = [item for item in rows if item[0].name == a.lpar]
            numbers = [_partition_number(peer) for _, peer in rows]
            require(numbers.count(_partition_number(node)) == 1)
        else:
            detail = inventory._partition_detail(
                self, (a.lpar_uuid, a.lpar), a.system_uuid, response, path
            )
            if not detail:
                raise ValueError("Missing approved guest")
            row, node = detail
        require(
            row.uuid and resource_uuid_key(row.uuid) == resource_uuid_key(a.lpar_uuid)
        )
        require(node.find("{" + UOM_NS + "}AssociatedManagedSystem") is not None)
        require(row.state == self.state.lower())
        require(scalar(node, "PartitionType") == "AIX/Linux")
        require(
            (scalar(node, "PartitionID"), scalar(node, "Description")) == self.baseline
        )

    def observe_job(self, response, *, submitted):
        if submitted:
            request = response.request
            self.binding = job_binding(
                self,
                request.url,
                system=self.args.system_uuid,
                parameters=submitted_parameters(request.content.decode()),
            )
        receipt = acknowledgement(self, response, check=self.binding)
        job = receipt.job
        if receipt.unverified_status or not job:
            raise ValueError("Unverified power job")
        if submitted:
            require(self.job_id != job.job_id)
            self.job_id = job.job_id
            self.route = _requested_job_key(_job_request_path(job.job_id, job.job_href))
            self.status = None
        require(job.job_id == self.job_id)
        if job.job_href:
            require(_requested_job_key(job.job_href) == self.route)
        self.advance(job.status, submitted=submitted)

    def advance(self, status, *, submitted):
        if self.status in SUCCESSFUL_JOB_STATUSES:
            require(status == self.status)
        if self.status == "RUNNING":
            require(status != "NOT_STARTED")
        if status is None:
            require(submitted)
        else:
            require(status in SUCCESSFUL_JOB_STATUSES | {"NOT_STARTED", "RUNNING"})
        self.status = status

    async def _request(self, method, path, **kwargs):
        submitting = method == "PUT" and "/do/" in path
        if submitting:
            action = "PowerOn" if self.state == OFF else "PowerOff"
            prefix = "/rest/api/uom/LogicalPartition/"
            require(path.startswith(prefix) and path.endswith("/do/" + action))
            uid = path.removeprefix(prefix).split("/do/")[0]
            require(resource_uuid_key(uid) == resource_uuid_key(self.args.lpar_uuid))
            self.results.cleanup = "unresolved"
        response = await super()._request(method, path, **kwargs)
        if submitting or "/jobs/" in path:
            self.observe_job(response, submitted=submitting)
        elif "/LogicalPartition" in path and "/quick/" not in path:
            self.guest(response, path)
        return response

    def owner(self, value):
        require(self.baseline and value.removesuffix("\n") == self.baseline[1])

    async def power(self, operation):
        a = self.args
        result = self.results
        result.active = operation
        result.outcomes[operation] = "FAIL"
        require(await self.sample() == self.state)
        witness = ownership._OwnerWitness(
            a.system_uuid, a.system, a.lpar_uuid, a.lpar, self.owner
        )
        submit = api.power_on_lpar if operation == START else api.power_off_lpar
        with ownership._observe_mutation_owner(witness):
            reply = await submit(self, a.lpar_uuid, system_name_or_uuid=a.system_uuid)
        require(resource_uuid_key(reply.lpar_uuid) == resource_uuid_key(a.lpar_uuid))
        job = reply.job
        if not job or reply.already_in_state or job.job_id != self.job_id:
            raise ValueError("Missing original power job")
        for name, read in ((GET, api.get_job), (WAIT, api.wait_for_job)):
            result.active = name
            observed = await read(self, job.job_id, job_href=job.job_href)
            require(observed.found and observed.job_id == job.job_id)
            require(observed.status == self.status)
            if name == WAIT:
                require(observed.status in SUCCESSFUL_JOB_STATUSES)
            result.outcomes[name] = "PASS"
        result.active = operation
        self.state = ON if operation == START else OFF
        require(await self.sample() == self.state)
        result.outcomes[operation] = "PASS"

    async def codes(self):
        a = self.args
        self.results.active = CODES
        [row] = await api.list_lpar_refcodes(
            self, a.lpar_uuid, system_name_or_uuid=a.system_uuid
        )
        selector = build_filter([("lpar_names", a.lpar)])
        [observed] = await native(
            self.config,
            f"lsrefcode -r lpar -m {shlex.quote(a.system)} "
            f"--filter {shlex.quote(selector)} -n 1 -F lpar_name,time_stamp,refcode",
        )
        require(
            row.lpar_name == a.lpar and row.time_stamp.strip() and row.refcode.strip()
        )
        require(observed == [a.lpar, row.time_stamp, row.refcode])
        self.results.outcomes[CODES] = "PASS"

    async def capture(self):
        a = self.args
        self.results.active = CONSOLE
        capture = await api.capture_lpar_console_by_selector(
            self,
            a.lpar_uuid,
            system_name_or_uuid=a.system_uuid,
            duration_seconds=5,
            idle_timeout_seconds=1,
            max_bytes=4096,
        )
        require((capture.system, capture.lpar) == (a.system, a.lpar))
        require(capture.released and capture.error is None)
        require(capture.stop_reason in {"duration", "idle", "max_bytes"})
        self.results.outcomes[CONSOLE] = "PASS"


async def exercise(check):
    result = check.results
    async with check:
        try:
            await check.power(START)
            await check.codes()
            await check.capture()
            await check.power(STOP)
            result.cleanup = "restored"
        except INTERRUPTS:
            result.outcomes[result.active] = "INTERRUPTED"
            raise
        finally:
            if result.cleanup == "unresolved":
                # Even observed off cannot settle a missing job or console release.
                require(await check.sample() == OFF)


def main(argv: list[str] | None = None) -> int:
    result = Results()
    commit = "unavailable"
    code = 2
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stdout(quiet),
            redirect_stderr(quiet),
        ):
            commit = tested_commit()
            check = Check(arguments(argv), result)
            code = 1
            asyncio.run(exercise(check))
        code = 0
    except INTERRUPTS:
        result.outcomes[result.active] = "INTERRUPTED"
        code = 130
    except Exception:  # noqa: BLE001 - only disclose the operation and cleanup state
        if result.outcomes[result.active] == "INTERRUPTED":
            code = 130
        else:
            result.outcomes[result.active] = "FAIL"
    finally:
        logging.disable(previous)
    for operation, outcome in result.outcomes.items():
        print(f"power {operation} commit={commit} {outcome} cleanup={result.cleanup}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
