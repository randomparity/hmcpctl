"""Check one approved fleet. Read docs/live-testing.md before use."""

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
from decimal import Decimal
from pathlib import Path
from typing import Any, Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import api, config  # noqa: E402 - install executable warning filter first
from hmcpctl._resource_uuid import resource_uuid_key  # noqa: E402
from hmcpctl.client.client_resolution import system_operating  # noqa: E402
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


def require(condition: object) -> None:
    if not condition:
        raise ValueError(
            "Stop and review the approved fleet and observations privately"
        )


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError(message)


def arguments(argv: list[str] | None) -> tuple[str, str]:
    parser = SafeParser(allow_abbrev=False, add_help=False)
    parser.add_argument("--profile", required=True, action="append")
    parser.add_argument("--hmc-host", required=True, action="append")
    parser.add_argument("--approve-fleet", required=True, action="count")
    args = parser.parse_args(argv)
    [profile], [host] = args.profile, args.hmc_host
    require(args.approve_fleet == 1)
    require(profile and profile.isprintable() and profile == profile.strip())
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host))
    return profile, host


def tested_commit() -> str:
    require(not any(key.upper().startswith("GIT_") for key in os.environ))
    require(Path(api.__file__).resolve() == ROOT / "src/hmcpctl/api.py")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout

    require(not git("status", "--porcelain", "--untracked-files=all"))
    commit = git("rev-parse", "--verify", "HEAD").strip()
    require(re.fullmatch("[0-9a-f]{40}", commit))
    return commit


def configuration(profile: str, host: str) -> api.HMCConfig:
    require(
        not any(
            key.upper().startswith("HMC_") or key.upper() in OVERRIDES
            for key in os.environ
        )
    )
    doc = config.load_config_document()
    fields = config._resolved_profile_fields(doc.data, doc.path, profile)
    require(type(fields.get("port")) is int)
    require(
        not any(isinstance(fields.get(k), bool) for k in ("timeout", "ssh_timeout"))
    )
    cfg = api.HMCConfig.from_mapping(fields)
    require(1 <= cfg.port <= 65535 and cfg.host == host)
    require(cfg.verify_ssl and cfg.ssh_verify_host_key)
    for timeout in (cfg.timeout, cfg.ssh_timeout):
        require(math.isfinite(timeout) and timeout > 0)
    cfg.validate_credentials()
    return cfg


async def native(cfg: api.HMCConfig, command: str) -> str:
    text = await run_hmc_command(
        cfg, command, include_stderr=True, max_output_bytes=1 << 20
    )
    require("[stderr]" not in text)
    return text


async def inventory(cfg: api.HMCConfig) -> dict[str, str]:
    text = await native(cfg, "lssyscfg -r sys -F uuid,name,state")
    fleet: dict[str, str] = {}
    for line in text.removesuffix("\n").split("\n"):
        uuid, name, state = next(csv.reader([line], strict=True))
        key = resource_uuid_key(uuid)
        require(key not in fleet and name not in fleet.values())
        require(system_operating(state))
        require(
            re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*", name) and name == name.strip()
        )
        fleet[key] = name
    return fleet


class FleetClient(api.HMCClient):
    """Check decoded summaries before the facade omits unreadable members."""

    def __init__(self, cfg: api.HMCConfig, fleet: dict[str, str]) -> None:
        super().__init__(cfg)
        self.fleet = fleet

    async def _system_summaries(self, *, require_complete: bool) -> list[Any]:
        rows = await super()._system_summaries(require_complete=require_complete)
        require(all(system_operating(row["State"]) for row in rows))
        self.compare([(row["UUID"], row["SystemName"]) for row in rows])
        return rows

    def compare(self, pairs: list[tuple[str | None, str | None]]) -> None:
        require(len(pairs) == len(self.fleet))
        require({resource_uuid_key(uid): name for uid, name in pairs} == self.fleet)


async def check_capacity(cfg: api.HMCConfig, row: api.CapacitySummary) -> None:
    selector = shlex.quote(row.system_name)
    suffix = f"-m {selector} --level sys -F "
    memory = await native(
        cfg, f"lshwres -r mem {suffix}configurable_sys_mem,curr_avail_sys_mem"
    )
    cpu_fields = "configurable_sys_proc_units,curr_avail_sys_proc_units"
    cpu = await native(cfg, f"lshwres -r proc {suffix}{cpu_fields}")
    require(re.fullmatch(r"[0-9]+,[0-9]+\r?\n?", memory))
    number = r"[0-9]+(?:\.[0-9]+)?"
    require(re.fullmatch(rf"{number},{number}\r?\n?", cpu))
    require(
        tuple(map(int, memory.split(",")))
        == (row.total_memory_mib, row.free_memory_mib)
    )
    require(
        tuple(map(Decimal, cpu.split(",")))
        == (Decimal(str(row.total_proc_units)), Decimal(str(row.free_proc_units)))
    )


async def check(cfg: api.HMCConfig, results: list[str]) -> None:
    async with FleetClient(cfg, await inventory(cfg)) as client:
        systems = await api.list_systems(client)
        client.compare([(system.uuid, system.name) for system in systems])
        for system in systems:
            require(system_operating(system.state))
            # The facade substitutes a sparse summary on an empty detail reply.
            resource = system.raw["Resource"]
            require(isinstance(resource, dict) and "Metadata" in resource)
        results[0] = "PASS"
        report = await api.fetch_capacity_report(client)
        client.compare([(row.system_uuid, row.system_name) for row in report])
        for row in report:
            await check_capacity(cfg, row)


def main(argv: list[str] | None = None) -> int:
    results = ["SKIP", "SKIP"]
    commit, code = "unavailable", 2
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stderr(quiet),
            redirect_stdout(quiet),
        ):
            profile, host = arguments(argv)
            commit = tested_commit()
            cfg = configuration(profile, host)
            code = 1
            asyncio.run(check(cfg, results))
        results[1], code = "PASS", 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        results[results.index("SKIP")], code = "INTERRUPTED", 130
    except Exception:  # noqa: BLE001 - keep diagnostics and equipment identities private
        results[results.index("SKIP")] = "FAIL"
    finally:
        logging.disable(previous)
    for operation, outcome in zip(
        ("system.list", "capacity.report"), results, strict=True
    ):
        print(f"fleet {operation} commit={commit} {outcome} cleanup=not-needed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
