"""Check one approved system. Read docs/live-testing.md before use."""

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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import _api_inventory as inventory  # noqa: E402 - filter import warnings first
from hmcpctl import api, config  # noqa: E402
from hmcpctl._api_xml import observed_feed  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.client.client_resolution import system_operating  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.xmlutil import leaf_text  # noqa: E402

TYPES = {"aixlinux": "AIX/Linux", "os400": "OS400", "vioserver": "Virtual IO Server"}
OPERATIONS = (
    "system.get",
    "lpar.list",
    "lpar.get",
    "lpar.get_state",
    "lpar.list_ownership",
    "vios.list",
    "network.list_switches",
)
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
            "Stop and review the approved system and observations privately"
        )


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError(message)


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = SafeParser(allow_abbrev=False, add_help=False)
    for flag in ("profile", "hmc-host", "system", "system-uuid"):
        parser.add_argument("--" + flag, required=True, action="append")
    parser.add_argument("--approve-discovery", required=True, action="count")
    args = parser.parse_args(argv)
    for name in ("profile", "hmc_host", "system", "system_uuid"):
        [value] = getattr(args, name)
        require(value and value.isprintable() and value == value.strip())
        setattr(args, name, value)
    require(args.approve_discovery == 1)
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", args.hmc_host))
    require(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*", args.system))
    require(not is_uuid(args.system) and is_uuid(args.system_uuid))
    return args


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


async def native(cfg: api.HMCConfig, command: str) -> list[list[str]]:
    text = await run_hmc_command(
        cfg, command, include_stderr=True, max_output_bytes=1 << 20
    )
    require("[stderr]" not in text)
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    require(all(line and line.isprintable() for line in lines))
    return [next(csv.reader([line], strict=True)) for line in lines]


@dataclass(frozen=True)
class Member:
    uuid: str
    name: str
    number: str
    role: str
    state: str
    description: str

    def compare(self, row: api.ResourceSnapshot, parent: str) -> None:
        require(resource_uuid_key(row.system_uuid) == resource_uuid_key(parent))
        require(resource_uuid_key(row.uuid) == resource_uuid_key(self.uuid))
        require(row.name == self.name and row.state == self.state.lower())
        data = row.raw["Resource"]
        if not isinstance(data, dict):
            raise TypeError("Missing partition data")
        require(leaf_text(data.get("PartitionID")) == self.number)
        require(leaf_text(data.get("PartitionType")) == TYPES[self.role])


async def partitions(cfg: api.HMCConfig, frame: str):
    rows = await native(
        cfg,
        f"lssyscfg -r lpar -m {frame} -F uuid,name,lpar_id,lpar_env,state,description",
    )
    guests, servers = {}, {}
    seen = set()
    numbers = set()
    for fields in rows:
        member = Member(*fields)
        key = resource_uuid_key(member.uuid)
        require(key not in seen and member.number not in numbers)
        seen.add(key)
        numbers.add(member.number)
        require(member.name and member.name.strip() == member.name)
        require(re.fullmatch("[1-9][0-9]*", member.number))
        require(member.role in TYPES and member.state in {"Running", "Not Activated"})
        target = servers if member.role == "vioserver" else guests
        target[key] = member
    require(guests and servers)
    return guests, servers


class SystemClient(api.HMCClient):
    """Compare target evidence before the facade projects it away."""

    selected: Member | None = None

    def __init__(self, cfg: api.HMCConfig, args: argparse.Namespace):
        super().__init__(cfg)
        self.system = args.system
        self.uuid = args.system_uuid

    def match(self, rows) -> None:
        key = resource_uuid_key(self.uuid)
        [target] = [
            row
            for row in rows
            if row[1] == self.system or resource_uuid_key(row[0]) == key
        ]
        uuid, name, state = target
        require(name == self.system and resource_uuid_key(uuid) == key)
        require(system_operating(state))

    async def _system_summaries(self, *, require_complete: bool) -> list[Any]:
        rows = await super()._system_summaries(require_complete=require_complete)
        self.match((r["UUID"], r["SystemName"], r["State"]) for r in rows)
        return rows

    async def _request_with_uuid_path_arguments(self, method, path, **kwargs):
        response = await super()._request_with_uuid_path_arguments(
            method, path, **kwargs
        )
        if self.selected and path.endswith("/LogicalPartition"):
            kind = "LogicalPartition"
            entries = observed_feed(response, path, "{" + UOM_NS + "}" + kind)
            rows = inventory._partition_rows(self, entries, self.uuid, None, kind)
            key = resource_uuid_key(self.selected.uuid)
            [row] = [r for r, _ in rows if r.uuid and resource_uuid_key(r.uuid) == key]
            self.selected.compare(row, self.uuid)
        return response


def compare(
    listing: api.ResourceListing, members: dict[str, Member], parent: str
) -> None:
    require(not listing.unreadable_systems)
    require({resource_uuid_key(r.uuid) for r in listing.entries} == members.keys())
    for row in listing.entries:
        members[resource_uuid_key(row.uuid)].compare(row, parent)


def check_owner(row: api.OwnershipEntry, guest: Member) -> None:
    text = guest.description
    require(row.lpar_name == guest.name and (row.description or "") == text)
    owner = ownership.parse_lpar_ownership_owner(text)
    caller = ownership.parse_lpar_ownership_caller_token(text)
    require(text.count("[hmcpctl") == int(owner is not None))
    require(text.count("[caller ") == int(caller is not None))
    require((row.owner, row.caller_token) == (owner, caller))
    require(row.owned == (owner is not None))
    require(row.unparsed == (row.description is not None and owner is None))


async def switches(client: SystemClient, frame: str) -> None:
    rows = await native(
        client.config,
        f"lshwres -r virtualio --rsubtype vswitch -m {frame} -F vswitch,switch_mode",
    )
    expected = {
        name: mode.lower()
        for name, mode in rows
        if name and mode.lower() in {"veb", "vepa"}
    }
    require(len(expected) == len(rows))
    observed = await api.list_virtual_switches(client, client.uuid)
    require(len(observed) == len(expected))
    require({s.name: (s.mode or "").lower() for s in observed} == expected)


async def check(client: SystemClient, results: list[str]) -> None:
    frame = shlex.quote(client.system)
    parent = client.uuid
    async with client:
        client.match(await native(client.config, "lssyscfg -r sys -F uuid,name,state"))
        system = await api.get_system(client, parent)
        if system is None:
            raise ValueError("Missing system")
        client.match([(system.uuid, system.name, system.state)])
        data = system.raw["Resource"]
        require(isinstance(data, dict) and "Metadata" in data)
        results[0] = "PASS"
        guests, servers = await partitions(client.config, frame)
        compare(await api.list_lpars(client, parent), guests, parent)
        results[1] = "PASS"
        for guest in guests.values():
            row = await api.get_lpar(client, guest.uuid, system_name_or_uuid=parent)
            if row is None:
                raise ValueError("Missing partition")
            guest.compare(row, parent)
        results[2] = "PASS"
        for guest in guests.values():
            client.selected = guest
            state = await api.get_lpar_state(
                client, guest.uuid, system_name_or_uuid=parent
            )
            require(state.value == guest.state.lower())
        client.selected = None
        results[3] = "PASS"
        listing = await api.list_lpar_ownership(client, parent)
        require(not listing.unreadable_systems)
        require(
            {resource_uuid_key(r.lpar_uuid) for r in listing.entries} == guests.keys()
        )
        for record in listing.entries:
            require(resource_uuid_key(record.system_uuid) == resource_uuid_key(parent))
            check_owner(record, guests[resource_uuid_key(record.lpar_uuid)])
        results[4] = "PASS"
        compare(await api.list_vios(client, parent), servers, parent)
        results[5] = "PASS"
        await switches(client, frame)


def main(argv: list[str] | None = None) -> int:
    results = ["SKIP"] * len(OPERATIONS)
    commit, code = "unavailable", 2
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stderr(quiet),
            redirect_stdout(quiet),
        ):
            args = arguments(argv)
            commit = tested_commit()
            cfg = configuration(args.profile, args.hmc_host)
            code = 1
            asyncio.run(check(SystemClient(cfg, args), results))
        results[-1], code = "PASS", 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        results[results.index("SKIP")], code = "INTERRUPTED", 130
    except Exception:  # noqa: BLE001 - keep diagnostics and equipment identities private
        results[results.index("SKIP")] = "FAIL"
    finally:
        logging.disable(previous)
    for operation, outcome in zip(OPERATIONS, results, strict=True):
        print(f"system {operation} commit={commit} {outcome} cleanup=not-needed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
