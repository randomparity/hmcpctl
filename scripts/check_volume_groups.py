"""Read-only, operator-authorized volume-group pilot; see docs/live-testing.md."""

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
from collections.abc import Mapping
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Never

from hmcpctl import api
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.config import load_profile
from hmcpctl.ssh.transport import run_hmc_command

ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "SSLKEYLOGFILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
}
VG_NAME = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}"


class Precondition(ValueError):
    """Local authorization, configuration or attribution is insufficient."""


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Precondition("Check the documented required arguments")


def tested_commit() -> str:
    """Require a clean checkout and its installed facade before attributing reads."""
    if any(name.upper().startswith("GIT_") for name in os.environ):
        raise Precondition("Remove Git environment overrides before attribution")
    if Path(api.__file__).resolve() != ROOT / "src/hmcpctl/api.py":
        raise Precondition("Install this checkout with just setup")
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout
    if status:
        raise Precondition("Use a clean committed checkout")
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise Precondition("Cannot attribute the tested commit")
    return commit


def configuration(args: argparse.Namespace) -> api.HMCConfig:
    if any(
        name.upper().startswith("HMC_") or name.upper() in OVERRIDES
        for name in os.environ
    ):
        raise Precondition("Remove connection and trust environment overrides")
    if not args.approve_read or not all(
        value and value.isprintable()
        for value in (args.profile, args.system, args.vios, args.hmc_host)
    ):
        raise Precondition("Require prior approval and explicit resources")
    try:
        config = load_profile(args.profile)
    except Exception as error:
        raise Precondition("Review the existing named profile privately") from error
    if (
        config.host != args.hmc_host
        or not config.verify_ssl
        or not config.ssh_verify_host_key
    ):
        raise Precondition(
            "Confirm the profile endpoint and enable TLS/SSH verification"
        )
    return config


async def native(config: api.HMCConfig, command: str) -> str:
    result = await run_hmc_command(
        config, command, include_stderr=True, max_output_bytes=1 << 20
    )
    if "[stderr]" in result:
        raise ValueError("Native read returned diagnostics")
    return result


def selected(text: str, name: str, width: int) -> list[str]:
    rows = [next(csv.reader([line], strict=True)) for line in text.splitlines()]
    if not rows or any(len(row) != width for row in rows):
        raise ValueError("Unreadable native identities")
    matches = [row for row in rows if row[1] == name]
    if len(matches) != 1:
        raise ValueError("Missing or duplicate native target")
    keys = [resource_uuid_key(row[0]) for row in rows]
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate native UUID")
    if width == 4:
        identifiers = [row[2] for row in rows]
        if any(not re.fullmatch(r"[1-9][0-9]*", value) for value in identifiers):
            raise ValueError("Unreadable native partition ID")
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("Duplicate native partition ID")
    return matches[0]


def field(text: str, label: str, pattern: str) -> str:
    prefixes = {
        "VOLUME GROUP:": "^",
        "PP SIZE:": r"^VG STATE:[ 	]+\S+[ 	]+",
        "TOTAL PPs:": r"^VG PERMISSION:[ 	]+\S+[ 	]+",
        "FREE PPs:": r"^MAX LVs:[ 	]+[0-9]+[ 	]+",
    }
    suffix = r"[ 	]*$"
    if label == "VOLUME GROUP:":
        suffix = r"[ 	]+VG IDENTIFIER:[ 	]+\S+[ 	]*$"
    matches = re.findall(
        prefixes[label] + re.escape(label) + r"[ 	]+" + pattern + suffix,
        text,
        re.MULTILINE,
    )
    if text.count(label) != 1 or len(matches) != 1:
        raise ValueError("Unreadable native volume group")
    return matches[0]


def partition_capacity(text: str, label: str, size: int) -> int:
    value = field(text, label, r"([0-9]+[ \t]+\([0-9]+ megabytes\))")
    count, displayed = (int(number) for number in re.findall(r"[0-9]+", value))
    if count * size != displayed:
        raise ValueError("Inconsistent native capacity")
    return displayed


def native_capacity(text: str, name: str) -> tuple[int, int]:
    if field(text, "VOLUME GROUP:", rf"({VG_NAME})") != name:
        raise ValueError("Native volume-group identity changed")
    size = int(field(text, "PP SIZE:", r"([0-9]+) megabyte\(s\)"))
    total = partition_capacity(text, "TOTAL PPs:", size)
    free = partition_capacity(text, "FREE PPs:", size)
    if size <= 0 or free > total:
        raise ValueError("Invalid native capacity")
    return total, free


def capacity(value: float | None) -> float:
    if (
        isinstance(value, bool)
        or value is None
        or not math.isfinite(value)
        or value < 0
    ):
        raise ValueError("Unreadable facade capacity")
    return value * 1024


def rest_partition_id(resource: object) -> str:
    if not isinstance(resource, Mapping):
        raise TypeError("Unreadable VIOS resource")
    value = resource.get("PartitionID")
    if isinstance(value, Mapping):
        if set(value) != {"@attrs", "text"}:
            raise ValueError("PartitionID is not an attributed scalar")
        attributes = value["@attrs"]
        if (
            not isinstance(attributes, Mapping)
            or not attributes
            or any(
                not isinstance(key, str) or not isinstance(item, str)
                for key, item in attributes.items()
            )
        ):
            raise ValueError("Unreadable PartitionID attributes")
        value = value["text"]
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        raise ValueError("Unreadable REST partition ID")
    return value


async def target(
    hmc: api.HMCClient, args: argparse.Namespace, config: api.HMCConfig
) -> tuple[str, str, str]:
    system = await api.get_system(hmc, args.system)
    if system is None or system.name != args.system or system.uuid is None:
        raise ValueError("System not found")
    system_key = resource_uuid_key(system.uuid)
    listing = await api.list_vios(hmc, system.uuid)
    matches = [row for row in listing.entries if row.name == args.vios]
    if listing.unreadable_systems or len(matches) != 1:
        raise ValueError("VIOS inventory incomplete or ambiguous")
    vios = matches[0]
    if vios.uuid is None or resource_uuid_key(vios.system_uuid) != system_key:
        raise ValueError("VIOS parent differs")
    partition_id = rest_partition_id(vios.raw.get("Resource"))
    system_row = selected(
        await native(config, "lssyscfg -r sys -F uuid,name"), args.system, 2
    )
    if resource_uuid_key(system_row[0]) != system_key:
        raise ValueError("Independent system identity differs")
    command = (
        f"lssyscfg -r lpar -m {shlex.quote(args.system)} -F uuid,name,lpar_id,lpar_env"
    )
    row = selected(await native(config, command), args.vios, 4)
    if resource_uuid_key(row[0]) != resource_uuid_key(vios.uuid):
        raise ValueError("Independent identities differ")
    if (
        not re.fullmatch(r"[1-9][0-9]*", row[2])
        or row[2] != partition_id
        or row[3] != "vioserver"
    ):
        raise ValueError("Independent VIOS role or partition ID differs")
    prefix = f"viosvrcmd -m {shlex.quote(args.system)} --id {row[2]} -c "
    return system.uuid, vios.uuid, prefix


async def check(args: argparse.Namespace, config: api.HMCConfig) -> None:
    async with api.HMCClient(config) as hmc:
        system, vios, prefix = await target(hmc, args, config)
        names = (await native(config, prefix + "lsvg")).split()
        if (
            not names
            or len(set(names)) != len(names)
            or any(not re.fullmatch(VG_NAME, name) for name in names)
        ):
            raise ValueError("Native group inventory incomplete or ambiguous")
        groups = await api.list_volume_groups(hmc, vios, system_name_or_uuid=system)
        if len(groups) != len(names) or {group.name for group in groups} != set(names):
            raise ValueError("Group inventories differ")
        if len({resource_uuid_key(group.uuid) for group in groups}) != len(groups):
            raise ValueError("Duplicate group UUID")
        for group in groups:
            total, free = capacity(group.capacity_gib), capacity(group.free_space_gib)
            observed = native_capacity(
                await native(config, prefix + shlex.quote("lsvg " + group.name)),
                group.name,
            )
            if group.free_space_diagnostic or free > total or (total, free) != observed:
                raise ValueError("Group capacities differ")


def main(argv: list[str] | None = None) -> int:
    parser = SafeParser(description=__doc__)
    for name in ("profile", "system", "vios", "hmc-host"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--approve-read", action="store_true")
    commit, outcome, code = "unavailable", "FAIL", 2
    previous = logging.root.manager.disable
    try:
        args = parser.parse_args(argv)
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
    print(f"storage.list_volume_groups commit={commit} {outcome} cleanup=not-needed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
