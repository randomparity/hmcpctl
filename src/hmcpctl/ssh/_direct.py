"""Private direct-SSH connection binding for the offline-verifiable ST42 arm."""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import asyncssh

from .._operator_acl import access_checks
from .._operator_file import (
    MissingOperatorFile,
    _link_target,
    _parents,
    read_operator_bytes,
)
from ..config import HMCConfig

_LITERAL = re.compile(r"[A-Za-z0-9_.:-]+")
_BOUND: ContextVar[tuple[HMCConfig, DirectSSH] | None] = ContextVar(
    "direct_ssh_connection", default=None
)


def _settings(path: Path, host: str) -> dict[str, str]:
    try:
        data, _ = read_operator_bytes(path, limit=128 * 1024)
        text = data.decode("utf-8")
    except MissingOperatorFile:
        return {}
    except (OSError, ValueError):
        raise ValueError(
            "Check the integrity and encoding of the direct SSH configuration"
        ) from None
    result = {}
    active = True
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = line.strip(" \t")
        if not line or line.startswith("#"):
            continue
        fields = re.split(r"[ \t]+", line)
        if len(fields) != 2:
            raise ValueError(
                "Direct SSH requires a literal two-field SSH config declaration"
            )
        name, value = fields
        name = name.lower()
        if name == "host" and value == "*":
            active = True
        elif not _LITERAL.fullmatch(value):
            raise ValueError("Direct SSH requires a literal SSH config value")
        elif name == "host":
            active = value == host
        elif name in ("hostname", "port", "hostkeyalias"):
            if active:
                if name == "port" and not value.isdecimal():
                    raise ValueError("Direct SSH requires a decimal Port")
                result.setdefault(name, value)
        else:
            raise ValueError(
                "Direct SSH config supports only Host, HostName, Port and HostKeyAlias"
            )
    return result


@dataclass(frozen=True)
class DirectSSH:
    host: str
    port: int
    user: str
    alias: str | None
    known_hosts: str | None
    key_target: str | None
    companion: str | None
    public_identity: str | None


def _selection(config: HMCConfig):
    config.validate_credentials(require_password=not config.ssh_key_file)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", config.host):
        raise ValueError("Direct SSH requires a literal hostname or IPv4 address")
    directory = Path.home() / ".ssh"
    settings = _settings(directory / "config", config.host)
    if (
        settings.get("hostname", config.host) != config.host
        or settings.get("port", "22") != "22"
    ):
        raise ValueError("Direct SSH requires the configured HMC host and port 22")
    alias = settings.get("hostkeyalias")
    if alias and (alias.lower() == "none" or alias == config.host):
        alias = None
    key = companion = identity = pair = None
    if config.ssh_key_file:
        key, companion, pair = _load_key(Path(config.ssh_key_file).expanduser())
        identity = hashlib.sha256(pair.public_data).hexdigest()
    return DirectSSH(
        config.host,
        22,
        config.user,
        alias,
        str((directory / "known_hosts").resolve())
        if config.ssh_verify_host_key
        else None,
        key,
        companion,
        identity,
    ), pair


def resolve(config: HMCConfig) -> DirectSSH:
    return _selection(config)[0]


@contextmanager
def bound(config: HMCConfig):
    scoped = config.model_copy(deep=True)
    approved = resolve(scoped)
    token = _BOUND.set((scoped, approved))
    try:
        yield approved
    finally:
        _BOUND.reset(token)


def admitted_config(profile: str | None) -> HMCConfig | None:
    scoped = _BOUND.get()
    if scoped is None:
        return None
    if profile is not None:
        raise ValueError("ST42 requires the admitted default connection")
    return scoped[0]


def connection_overrides(config: HMCConfig) -> dict:
    scoped = _BOUND.get()
    if scoped is None:
        return {}
    current, pair = _selection(config)
    if current != scoped[1]:
        raise ValueError("The served SSH destination, account or trust source changed")
    overrides = {
        "host": current.host,
        "port": current.port,
        "config": None,
        "host_key_alias": current.alias,
        "known_hosts": current.known_hosts,
        "agent_path": None,
        "agent_forwarding": False,
        "pkcs11_provider": None,
        "client_keys": [pair] if pair else None,
        "preferred_auth": "publickey" if pair else "password",
        "password": None if pair else scoped[0].password,
        "host_based_auth": False,
        "kbdint_auth": False,
        "password_auth": pair is None,
        "public_key_auth": pair is not None,
        "gss_kex": False,
        "gss_auth": False,
    }
    return overrides


def _key_file(path: Path):
    # Follow a conventional final key symlink only beneath a checked parent.
    path = path.absolute()
    for _ in range(40):
        if not path.is_symlink():
            data, private = read_operator_bytes(path, limit=1024 * 1024)
            return str(path.resolve()), data, private
        with ExitStack() as stack:
            check = access_checks()
            parent = _parents(stack, path, check)
            if os.fstat(parent).st_mode & 0o022:
                raise ValueError(
                    "SSH key link requires an operator-controlled directory"
                )
            path = path.parent / _link_target(parent, path.name, check)
        if not path.exists():
            raise ValueError("Unresolved SSH key link")
    raise ValueError("Too many SSH key links")


def _load_key(path: Path):
    try:
        target, material, private = _key_file(path)
        if not private or b"-----BEGIN CERTIFICATE-----" in material:
            raise ValueError("Unsupported private key source")
        key = asyncssh.import_private_key(material)
        pair = asyncssh.load_keypairs([key])[0]
        companion = None
        for suffix in ("-cert.pub", ".pub"):
            try:
                companion, public, _ = _key_file(Path(str(path) + suffix))
            except MissingOperatorFile:
                continue
            if suffix == "-cert.pub":
                pair.set_certificate(asyncssh.import_certificate(public))
            elif asyncssh.import_public_key(public).public_data != key.public_data:
                raise ValueError("SSH public companion does not match the private key")
            break
        return target, companion, pair
    except (OSError, ValueError, RuntimeError):
        raise ValueError(
            "ST42 requires a readable operator-private SSH key with a matching valid companion when configured"
        ) from None
