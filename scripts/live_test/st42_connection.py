"""Connection evidence for one ST42 execution or offline recovery admission."""

from __future__ import annotations

import hashlib
import json
import os
import re
import ssl
import sys
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from hmcpctl.client.core import _tls_source
from hmcpctl.config import HMCConfig
from hmcpctl.ssh import _direct

from .config import hmc_identity


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


_LINUX_CA_REMEDY = "ST42 cannot bind Linux system CA inputs. Configure HMC_CA_BUNDLE."


@dataclass(frozen=True)
class LinuxSystemTrust:
    cafile: str | None
    capath: str | None

    def context(self) -> ssl.SSLContext:
        # OpenSSL's default path loader consults the environment. Supply both
        # observed inputs explicitly, including the directory used for lazy lookups.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            ctx.load_verify_locations(cafile=self.cafile, capath=self.capath)
        except (OSError, ValueError):
            raise ValueError(_LINUX_CA_REMEDY) from None
        return ctx


def _linux_system_trust() -> LinuxSystemTrust:
    paths = ssl.get_default_verify_paths()
    # truststore uses OpenSSL's default file or hashed directory before OS fallback
    # bundles. Only the former layout has public, inspectable source locations.
    if any(
        name in os.environ
        for name in (paths.openssl_cafile_env, paths.openssl_capath_env)
    ):
        raise ValueError(_LINUX_CA_REMEDY)
    file = Path(paths.openssl_cafile) if paths.openssl_cafile else None
    directory = Path(paths.openssl_capath) if paths.openssl_capath else None
    if any(path is not None and not path.is_absolute() for path in (file, directory)):
        raise ValueError(_LINUX_CA_REMEDY)
    if directory is not None and os.pathsep in str(directory):
        raise ValueError(_LINUX_CA_REMEDY)
    try:
        cafile = _direct._trust_target(file) if file and file.is_file() else None
        capath = (
            _direct._trust_target(directory, directory=True)
            if directory and directory.is_dir()
            else None
        )
        if capath and os.pathsep in capath:
            raise ValueError(_LINUX_CA_REMEDY)
        if cafile:
            return LinuxSystemTrust(cafile, capath)
        if capath:
            with os.scandir(capath) as entries:
                if any(
                    re.fullmatch(r"[a-fA-F0-9]{8}\.[0-9]", entry.name)
                    and entry.is_file()
                    and os.access(entry.path, os.R_OK)
                    for entry in entries
                ):
                    return LinuxSystemTrust(None, capath)
    except (OSError, ValueError):
        pass
    raise ValueError(_LINUX_CA_REMEDY)


def resolved_tls(config: HMCConfig) -> tuple[str, str] | LinuxSystemTrust:
    kind, value = _tls_source(config)
    if kind == "system" and sys.platform == "linux":
        return _linux_system_trust()
    if kind in ("bundle", "file"):
        value = _direct._trust_target(Path(value))
    elif kind == "directories":
        paths = value.split(os.pathsep)
        if any(not path for path in paths):
            raise ValueError("ST42 TLS trust requires explicit CA directory paths")
        resolved = [_direct._trust_target(Path(path), directory=True) for path in paths]
        if any(os.pathsep in path for path in resolved):
            raise ValueError("ST42 cannot represent the resolved CA directory list")
        value = os.pathsep.join(resolved)
    return kind, value


def native_source(
    config: HMCConfig, *, tls: tuple[str, str] | LinuxSystemTrust | None = None
) -> dict:
    config.validate_credentials()
    if tls is None:
        tls = resolved_tls(config)
    return hmc_identity(config) | {
        "explicit_port": "port" in config.model_fields_set,
        "tls_source": _digest(
            asdict(tls) if isinstance(tls, LinuxSystemTrust) else tls
        ),
    }


def ssh_source(config: HMCConfig) -> dict:
    return {"ssh_source": _digest(asdict(_direct.resolve(config)))}


# The connection sources one ST42 run binds, in check order, with refusal labels.
SOURCES = (("REST/native", native_source), ("direct SSH", ssh_source))


def source(config: HMCConfig) -> dict:
    composed: dict = {}
    for _label, establish in SOURCES:
        composed |= establish(config)
    return composed


def _permits_port(config: HMCConfig, port: object) -> bool:
    return (
        type(port) is int
        and 0 < port <= 65535
        and (
            port == config.port
            or (
                port == 12443
                and config.port == 443
                and "port" not in config.model_fields_set
            )
        )
    )


@asynccontextmanager
async def served_inventory(config: HMCConfig, witness: dict):
    from .runner import served_client

    with _direct.bound(config) as approved:
        if _digest(asdict(approved)) != witness["ssh_source"]:
            raise ValueError(
                "ST42 served SSH source changed before opening the inventory"
            )
        async with served_client() as client:
            yield client


@dataclass(frozen=True)
class RecoveryConnection:
    config: HMCConfig
    approved_native_source: dict
    configured: HMCConfig
    original_source: dict

    def agrees(self, native: dict) -> bool:
        return (
            native == self.approved_native_source
            and source(self.configured) == self.original_source
        )


def pin_for_recovery(config: HMCConfig, witness: dict) -> RecoveryConnection:
    """Check the original source while offline, including for an all-zero report."""
    current = source(config)
    port = witness.get("negotiated_port") if isinstance(witness, dict) else None
    expected = current | {"negotiated_port": port}
    if (
        not _permits_port(config, port)
        or witness.keys() != expected.keys()
        or any(
            type(witness[key]) is not type(value) or witness[key] != value
            for key, value in expected.items()
        )
    ):
        raise ValueError(
            "ST42 recorded connection disagrees with the effective connection before authentication"
        )
    pinned = config.model_copy(update={"port": port})
    approved = hmc_identity(pinned) | {
        "explicit_port": True,
        "tls_source": witness["tls_source"],
    }
    return RecoveryConnection(pinned, approved, config, current)


def negotiated_witness(
    native, config: HMCConfig, *, retained: dict | None = None
) -> dict:
    """Verify the actual native session, including its construction-time TLS source."""
    if retained is None:
        current = source(config)
        expected = config
        admitted_native = {k: v for k, v in current.items() if k != "ssh_source"}
    else:
        recovery = pin_for_recovery(config, retained)
        current = recovery.original_source
        expected = recovery.config
        admitted_native = recovery.approved_native_source
    endpoint = native._http.base_url
    port = endpoint.port if endpoint.port is not None else 443
    configured = httpx.URL(config.base_url)
    allowed = configured.copy_with(port=port, path="/")
    if (
        not native.is_logged_on
        or native.authenticated_user != expected.user
        or native.authenticated_origin != allowed
        or configured.scheme != "https"
        or configured.userinfo
        or configured.query
        or configured.fragment
        or configured.path not in ("", "/")
        or configured.port not in (None, config.port)
        or native.connection_source != admitted_native
        or native_source(native.config) != native.connection_source
        or not _permits_port(expected, port)
        or endpoint.copy_with(path="/") != allowed
        or endpoint.path not in ("", "/")
        or httpx.URL(native._rest_base_url).copy_with(path="/") != allowed
        or httpx.URL(native._rest_base_url).path not in ("", "/")
    ):
        raise ValueError(
            "ST42 negotiated endpoint or native connection trust disagrees"
        )
    return current | {"negotiated_port": port}
