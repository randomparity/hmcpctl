"""Check an approved system and unused LPAR name. Read docs/live-testing.md first."""

from __future__ import annotations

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

from hmcpctl import api  # noqa: E402 - install the executable's warning filter first
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.config import HMCConfig, _resolved_profile_fields, load_config_document  # noqa: E402
from hmcpctl.ssh.install import validate_hmc_name  # noqa: E402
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


class Precondition(ValueError):
    """Local approval, configuration or attribution is insufficient."""


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Precondition("Check the documented required arguments")


class StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise Precondition("Supply each resource argument exactly once")
        setattr(namespace, self.dest, values)


def tested_commit() -> str:
    if any(name.upper().startswith("GIT_") for name in os.environ):
        raise Precondition("Remove Git environment overrides before attribution")
    if Path(api.__file__).resolve() != ROOT / "src/hmcpctl/api.py":
        raise Precondition("Install this checkout with just setup")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout

    if git("status", "--porcelain", "--untracked-files=all"):
        raise Precondition("Use a clean committed checkout")
    commit = git("rev-parse", "--verify", "HEAD").strip()
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise Precondition("Cannot attribute the tested commit")
    return commit


def require(condition: object) -> None:
    if not condition:
        raise ValueError("Reconcile the approved targets and observations privately")


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    for flag in ("profile", "hmc-host", "system", "system-uuid", "lpar"):
        parser.add_argument("--" + flag, required=True, action=StoreOnce)
    parser.add_argument("--approve-read", action="store_true", required=True)
    args = parser.parse_args(argv)
    for key, value in vars(args).items():
        if isinstance(value, str):
            validate_hmc_name(value, key)
            require(value.isprintable() and value.strip() == value)
    resource_uuid_key(args.system_uuid)
    require(not is_uuid(args.system) and not is_uuid(args.lpar))
    return args


def configuration(args: argparse.Namespace) -> HMCConfig:
    require(
        not any(
            key.upper().startswith("HMC_") or key.upper() in OVERRIDES
            for key in os.environ
        )
    )
    document = load_config_document()
    fields = _resolved_profile_fields(document.data, document.path, args.profile)
    # Boolean true would otherwise become port 1 or a one-second timeout.
    for key in ("port", "timeout", "ssh_timeout"):
        require(not isinstance(fields.get(key), bool))
    config = HMCConfig.from_mapping(fields)
    for timeout in (config.timeout, config.ssh_timeout):
        require(math.isfinite(timeout) and timeout > 0)
    require(
        config.host == args.hmc_host
        and "port" in config.model_fields_set
        and config.verify_ssl
        and config.ssh_verify_host_key
    )
    require(1 <= config.port <= 65535)
    config.validate_credentials()
    return config


async def rows(config: HMCConfig, command: str, fields: str) -> list[list[str]]:
    text = await run_hmc_command(
        config, f"{command} -F {fields}", include_stderr=True, max_output_bytes=1 << 20
    )
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    # Strict CSV decoding still allows bare quotes inside unquoted fields.
    field = r'(?:[^",]*|"(?:[^"]|"")*")'
    record = re.compile(",".join([field] * len(fields.split(","))))
    data = []
    for line in lines:
        require(line.isprintable() and record.fullmatch(line))
        row = next(csv.reader([line], strict=True))
        require(all(item and item == item.strip() for item in row))
        data.append(row)
    return data


def compare(
    items: api.ResourceListing, system: str, expected: set[tuple[str, str]]
) -> None:
    require(not items.unreadable_systems)
    require(all(resource_uuid_key(row.system_uuid) == system for row in items.entries))
    observed = {(resource_uuid_key(row.uuid), row.name) for row in items.entries}
    require(len(observed) == len(items.entries) and observed == expected)


def check_parents(
    rows_by_parent: list[list[str]], parents: set[tuple[str, str]]
) -> None:
    seen: set[tuple[str, str]] = set()
    for name, number, key, *_ in rows_by_parent:
        require((name, number) in parents and (number, key) not in seen)
        seen.add((number, key))


async def check_controls(
    config: HMCConfig, frame: str, parents: set[tuple[str, str]]
) -> None:
    profiles = await rows(
        config, f"lssyscfg -r prof -m {frame}", "lpar_name,lpar_id,name"
    )
    check_parents(profiles, parents)
    adapters = await rows(
        config,
        f"lshwres -r virtualio --rsubtype eth --level lpar -m {frame}",
        "lpar_name,lpar_id,slot_num,mac_addr,port_vlan_id,vswitch",
    )
    check_parents(adapters, parents)
    for _, _, slot, mac, vlan, _ in adapters:
        require(re.fullmatch("[1-9][0-9]*", slot) and int(slot) <= 65535)
        require(re.fullmatch("[1-9][0-9]*", vlan) and int(vlan) <= 4094)
        require(re.fullmatch("[0-9A-Fa-f]{12}", mac))
        require(int(mac, 16) != 0 and int(mac[:2], 16) & 1 == 0)


async def check(args: argparse.Namespace, config: HMCConfig) -> None:
    system = resource_uuid_key(args.system_uuid)
    async with api.HMCClient(config) as hmc:
        target = await api.get_system(hmc, args.system)
        require(
            target
            and target.name == args.system
            and resource_uuid_key(target.uuid) == system
        )
        systems = await rows(config, "lssyscfg -r sys", "uuid,name")
        require(len({resource_uuid_key(row[0]) for row in systems}) == len(systems))
        [selected] = [uid for uid, name in systems if name == args.system]
        require(resource_uuid_key(selected) == system)

        frame = shlex.quote(args.system)
        guests = await rows(
            config, f"lssyscfg -r lpar -m {frame}", "uuid,name,lpar_id,lpar_env"
        )
        require(len({resource_uuid_key(row[0]) for row in guests}) == len(guests))
        for column in (1, 2):
            require(len({row[column] for row in guests}) == len(guests))
        logical: set[tuple[str, str]] = set()
        vios: set[tuple[str, str]] = set()
        for uid, name, number, role in guests:
            require(name != args.lpar and re.fullmatch("[1-9][0-9]*", number))
            require(role in {"aixlinux", "os400", "vioserver"})
            population = vios if role == "vioserver" else logical
            population.add((resource_uuid_key(uid), name))
        compare(await api.list_lpars(hmc, args.system_uuid), system, logical)
        compare(await api.list_vios(hmc, args.system_uuid), system, vios)
        await check_controls(config, frame, {(row[1], row[2]) for row in guests})


def main(argv: list[str] | None = None) -> int:
    commit, outcome, code = "unavailable", "FAIL", 2
    previous = logging.root.manager.disable
    try:
        args = arguments(argv)
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stdout(quiet),
            redirect_stderr(quiet),
        ):
            commit = tested_commit()
            config = configuration(args)
            code = 1
            asyncio.run(check(args, config))
        outcome, code = "PASS", 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        outcome, code = "INTERRUPTED", 130
    except Exception:  # noqa: BLE001 - private errors become a failing safe result.
        outcome = "FAIL"
    finally:
        logging.disable(previous)
    print(f"lpar-lifecycle baseline commit={commit} {outcome} cleanup=not-needed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
