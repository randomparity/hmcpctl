"""Operator-authorized owned-description pilot; see docs/live-testing.md."""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import os
import re
import shlex
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import api  # noqa: E402 - this executable owns dependency warnings.
from hmcpctl._resource_uuid import resource_uuid_key  # noqa: E402
from hmcpctl.config import load_profile  # noqa: E402
from hmcpctl.ssh.description_validation import validate_lpar_description  # noqa: E402
from hmcpctl.ssh.lpar import validate_caller_token  # noqa: E402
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
MARKER = "hmcpctl description pilot "
STAMP = re.compile(
    r"(\[hmcpctl owner:([^\s\[\]:]+) created:\d{4}-\d{2}-\d{2}\]"
    r"(?: \[caller ([^\s\[\]]+)\])?)(?: .*)?"
)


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


@dataclass
class Status:
    cleanup: str = "not-needed"
    interrupted: bool = False


def tested_commit() -> str:
    """Require a clean checkout and its installed facade before attribution."""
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
    if not args.approve_write or not all(
        value and value.isprintable()
        for value in vars(args).values()
        if isinstance(value, str)
    ):
        raise Precondition("Require prior approval and explicit resources")
    try:
        resource_uuid_key(args.system_uuid)
        resource_uuid_key(args.lpar_uuid)
        config = load_profile(args.profile)
    except Exception as error:
        raise Precondition(
            "Review approved UUIDs and the existing profile privately"
        ) from error
    if (
        config.host != args.hmc_host
        or not config.verify_ssl
        or not config.ssh_verify_host_key
    ):
        raise Precondition("Confirm the endpoint and enable TLS/SSH verification")
    return config


async def native(config: api.HMCConfig, command: str) -> str:
    result = await run_hmc_command(
        config, command, include_stderr=True, max_output_bytes=1 << 20
    )
    if "[stderr]" in result.splitlines():
        raise ValueError("Native read returned diagnostics")
    return result


def selected(text: str, name: str, width: int) -> list[str]:
    rows = [next(csv.reader([line], strict=True)) for line in text.splitlines()]
    if not rows or any(len(row) != width for row in rows):
        raise ValueError("Unreadable native identities")
    keys = [resource_uuid_key(row[0]) for row in rows]
    matches = [row for row in rows if row[1] == name]
    if len(set(keys)) != len(keys) or len(matches) != 1:
        raise ValueError("Missing or duplicate native target")
    return matches[0]


def prefix(description: str, owner: str) -> str:
    validate_lpar_description(description)
    stamp = STAMP.fullmatch(description)
    if (
        stamp is None
        or stamp[2] != owner
        or description.count("[hmcpctl") != 1
        or description.count("[caller ") != bool(stamp[3])
    ):
        raise ValueError("Require the exact owned description and caller prefix")
    if stamp[3] is not None:
        validate_caller_token(stamp[3])
    return stamp[1]


async def observe(
    hmc: api.HMCClient, args: argparse.Namespace, config: api.HMCConfig
) -> str:
    system = await api.get_system(hmc, args.system)
    system_key = resource_uuid_key(args.system_uuid)
    if (
        system is None
        or system.name != args.system
        or resource_uuid_key(system.uuid) != system_key
    ):
        raise ValueError("Approved system identity differs")
    lpar = await api.get_lpar(hmc, args.lpar, system_name_or_uuid=args.system_uuid)
    lpar_key = resource_uuid_key(args.lpar_uuid)
    if (
        lpar is None
        or lpar.name != args.lpar
        or resource_uuid_key(lpar.uuid) != lpar_key
        or resource_uuid_key(lpar.system_uuid) != system_key
    ):
        raise ValueError("Approved partition or parent differs")
    row = selected(await native(config, "lssyscfg -r sys -F uuid,name"), args.system, 2)
    if resource_uuid_key(row[0]) != system_key:
        raise ValueError("Independent system identity differs")
    command = f"lssyscfg -r lpar -m {shlex.quote(args.system)} -F uuid,name,lpar_env,description"
    row = selected(await native(config, command), args.lpar, 4)
    if resource_uuid_key(row[0]) != lpar_key or row[2] not in {"aixlinux", "os400"}:
        raise ValueError("Independent partition identity or role differs")
    value = (
        await api.get_lpar_description(
            hmc, args.lpar_uuid, system_name_or_uuid=args.system_uuid
        )
    ).value.removesuffix("\n")
    if value != row[3]:
        raise ValueError("Independent description differs")
    prefix(value, config.agent_id or "hmcpctl")
    return value


async def restore(
    hmc: api.HMCClient,
    args: argparse.Namespace,
    config: api.HMCConfig,
    original: str,
    status: Status,
    *,
    temporary: str,
) -> None:
    current = await observe(hmc, args, config)
    if current != temporary:
        raise ValueError("Cleanup requires this run's verified temporary field")
    try:
        written = await api.set_lpar_ownership_description(
            hmc,
            args.lpar_uuid,
            original,
            system_name_or_uuid=args.system_uuid,
            ownership_override=False,
        )
        if written.value != original:
            raise ValueError("Restoration acknowledgement differs")
    except (asyncio.CancelledError, KeyboardInterrupt):
        status.interrupted = True
        raise
    finally:
        if await observe(hmc, args, config) != original:
            raise ValueError("Original field restoration is unverified")
        status.cleanup = "restored"


async def check(
    args: argparse.Namespace, config: api.HMCConfig, commit: str, status: Status
) -> None:
    try:
        async with api.HMCClient(config) as hmc:
            original = await observe(hmc, args, config)
            if MARKER in original:
                raise ValueError("Resolve the earlier pilot before another attempt")
            temporary_text = MARKER + commit[:12]
            temporary = (
                prefix(original, config.agent_id or "hmcpctl") + " " + temporary_text
            )
            if len(original) > 128 or len(temporary) > 128:
                raise ValueError(
                    "Original or temporary description exceeds 128 characters"
                )
            if await observe(hmc, args, config) != original:
                raise ValueError("Original description drifted before dispatch")
            status.cleanup = "unresolved"
            try:
                written = await api.set_lpar_ownership_description(
                    hmc,
                    args.lpar_uuid,
                    temporary_text,
                    system_name_or_uuid=args.system_uuid,
                    ownership_override=False,
                )
            except (Exception, asyncio.CancelledError, KeyboardInterrupt) as error:
                status.interrupted = isinstance(
                    error, (asyncio.CancelledError, KeyboardInterrupt)
                )
                await restore(hmc, args, config, original, status, temporary=temporary)
                raise
            if (
                written.value != temporary
                or await observe(hmc, args, config) != temporary
            ):
                raise ValueError(
                    "Temporary field verification failed; stop without another write"
                )
            await restore(hmc, args, config, original, status, temporary=temporary)
    finally:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            status.interrupted = True


def main(argv: list[str] | None = None) -> int:
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    for name in ("profile", "system", "system-uuid", "lpar", "lpar-uuid", "hmc-host"):
        parser.add_argument("--" + name, required=True, action=StoreOnce)
    parser.add_argument("--approve-write", action="store_true")
    commit, outcome, code = "unavailable", "FAIL", 2
    status = Status()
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
            asyncio.run(check(args, config, commit, status))
        outcome, code = "PASS", 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        status.interrupted = True
    except Exception:  # noqa: BLE001 - private errors become a failing safe result.
        outcome = "FAIL"
    finally:
        logging.disable(previous)
    if status.interrupted:
        outcome, code = "INTERRUPTED", 130
    for operation in ("lpar.get_description", "lpar.set_description"):
        print(f"{operation} commit={commit} {outcome} cleanup={status.cleanup}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
