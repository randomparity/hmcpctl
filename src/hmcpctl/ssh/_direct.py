"""Private direct-SSH connection binding for the offline-verifiable ST42 arm."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import string
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

import asyncssh
from asyncssh.misc import ip_address
from asyncssh.packet import MPInt, SSHPacket, String
from asyncssh.pattern import HostPatternList
from asyncssh.public_key import CERT_TYPE_USER, SSHOpenSSHCertificate
from asyncssh.saslprep import saslprep

from hmcpctl._operator_file import (
    MissingOperatorFile,
    open_checked_parent,
    read_checked_link_target,
    read_operator_bytes,
)

from .._operator_acl import access_checks
from ..config import HMCConfig

_LITERAL = re.compile(r"[A-Za-z0-9_.:-]+")
_DIRECTIVE = re.compile(r"([A-Za-z][A-Za-z0-9]*)(?:[ \t]*=[ \t]*|[ \t]+|$)(.*)")
_HOST_ARGUMENT = re.compile(r"[A-Za-z0-9_.:*?!,-]+")
_SECONDS = (re.compile(r"[0-9]{1,9}"), "requires whole seconds of 1 to 9 digits")
# ADR 0408: admitted and ignored; each value form reads alike in OpenSSH and AsyncSSH.
_IGNORED = {
    "serveraliveinterval": _SECONDS,
    "connecttimeout": _SECONDS,
    "serveralivecountmax": (
        re.compile(r"[1-9][0-9]{0,8}"),
        "requires a positive count of 1 to 9 digits",
    ),
    "tcpkeepalive": (
        re.compile(r"yes|no|true|false", re.IGNORECASE | re.ASCII),
        "requires yes or no",
    ),
}
# ADR 0409: OpenSSH keeps ``none`` as a literal alias; AsyncSSH reads it as no alias.
_NONE_ALIAS = (
    "is none, which OpenSSH reads as an alias and AsyncSSH as no alias; "
    "remove it or name a real alias"
)
# ADR 0410: OpenSSH lowercases the alias; AsyncSSH matches known hosts as written.
_MIXED_CASE_ALIAS = (
    "has uppercase letters, which OpenSSH lowercases and AsyncSSH matches as "
    "written; write the alias in lowercase"
)
# ADR 0411: the same split for the configured host and known-hosts patterns.
_MIXED_CASE_HOST = (
    "Direct SSH requires the configured HMC host in lowercase, which OpenSSH "
    "lowercases and AsyncSSH matches as written; configure the host in lowercase"
)
_MIXED_CASE_PATTERN = (
    "host pattern has uppercase letters, which OpenSSH lowercases and AsyncSSH "
    "matches as written; write the pattern in lowercase"
)
# ADR 0412: the line forms and entries OpenSSH and AsyncSSH read differently.
_SPACING = (
    "has a line break, NUL or space other than space and tab, which OpenSSH and "
    "AsyncSSH read differently; remove it"
)
_NOT_UTF8 = "is not UTF-8 text; write the file in UTF-8"
_EMPTY_NAME = (
    "has an empty or empty-hashed host pattern, which AsyncSSH can match once it "
    "ignores the peer address; remove the pattern"
)
# ADR 0413: the one entry form OpenSSH and AsyncSSH read alike; any other line refuses.
_ENTRY = re.compile(
    r"(?:@(?:cert-authority|revoked) [ \t]*)?([^@ \t][^ \t]*)[ \t]+(([^ \t]+)[ \t]+([^ \t]+).*)"
)
_HASHED = re.compile(r"\|1\|([^|]*)\|([^|]*)")
_ALGORITHMS = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
    }
)
_RSA_BITS = range(1024, 16385)  # OpenSSH skips RSA keys outside these sizes
_SUBPATTERN_BYTES = 1023  # OpenSSH matches no name against a list with a longer one
_NOT_ADMITTED = (
    "is not in the form ssh-keygen writes, which OpenSSH and AsyncSSH read alike; "
    "rewrite or remove the line"
)
_ADDRESS_PATTERN = (
    "has an address pattern AsyncSSH matches as a network and OpenSSH as text for "
    "the lookup name; remove the pattern"
)
_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_TRUST_REMEDY = "ST42 requires an accessible active trust source of the configured type"
_HOME_REMEDY = (
    "Direct SSH cannot resolve the operator home directory; "
    "set HOME to the account's home directory"
)
_KEY_PATH_REMEDY = (
    "Direct SSH cannot expand the configured SSH key path; "
    "configure an absolute SSH key path"
)
_BOUND: ContextVar[tuple[HMCConfig, DirectSSH] | None] = ContextVar(
    "direct_ssh_connection", default=None
)


def _pattern_matches(pattern: str, host: str) -> bool:
    # Both clients read brackets literally; escape them so fnmatch applies only * and ?.
    return fnmatchcase(host, re.sub(r"([][])", r"[\1]", pattern))


def _list_matches(patterns: list[str], host: str) -> bool:
    matched = False
    for pattern in patterns:
        if pattern.startswith("!"):
            if _pattern_matches(pattern[1:], host):
                return False
        elif _pattern_matches(pattern, host):
            matched = True
    return matched


def _host_applies(arguments: list[str], host: str) -> bool | None:
    """Return whether a Host line applies under every relevant parser, else None."""
    results = set()
    for target, patterns in (
        (host, arguments),
        (host.lower(), [argument.lower() for argument in arguments]),
    ):
        results.add(_list_matches(patterns, target))  # OpenSSH: one per argument
        results.add(_list_matches(",".join(patterns).split(","), target))  # AsyncSSH
    return results.pop() if len(results) == 1 else None


def _refuse(number: int, keyword: str, reason: str) -> ValueError:
    return ValueError(f"Direct SSH config line {number}: {keyword} {reason}")


def _settings(path: Path, host: str) -> str | None:
    """Admit the configured host and port 22 and return the applicable HostKeyAlias."""
    try:
        data, _ = read_operator_bytes(path, limit=128 * 1024)
        text = data.decode("utf-8")
    except MissingOperatorFile:
        return None
    except (OSError, ValueError):
        raise ValueError(
            "Check the integrity and encoding of the direct SSH configuration"
        ) from None
    seen: dict[str, str] = {}
    active = True
    for number, line in enumerate(text.split("\n"), 1):
        declaration = _declaration(number, line)
        if declaration is None:
            continue
        keyword, value = declaration
        if keyword.lower() == "host":
            active = _host_line(number, keyword, value, host)
        elif active:
            _admit(number, keyword, value, host, seen)
    return seen.get("hostkeyalias")


def _declaration(number: int, line: str) -> tuple[str, str] | None:
    """Split one physical line into its keyword and value, or None for a comment."""
    line = line.removesuffix("\r")
    if "\r" in line:
        raise _refuse(number, "line", "contains a carriage return inside the line")
    line = line.strip(" \t")
    if not line or line.startswith("#"):
        return None
    parsed = _DIRECTIVE.fullmatch(line)
    if parsed is None:
        raise _refuse(number, "line", "is not a keyword and value declaration")
    keyword, value = parsed.groups()
    if keyword.lower() in ("match", "include"):
        raise _refuse(number, keyword, "is not supported by direct SSH")
    return keyword, value


def _host_line(number: int, keyword: str, value: str, host: str) -> bool:
    arguments = re.split(r"[ \t]+", value) if value else []
    if not arguments or not all(map(_HOST_ARGUMENT.fullmatch, arguments)):
        raise _refuse(number, keyword, "requires literal or wildcard patterns")
    applies = _host_applies(arguments, host)
    if applies is None:
        raise _refuse(
            number, keyword, "patterns cannot be decided for the configured host"
        )
    return applies


def _admit(
    number: int, keyword: str, value: str, host: str, seen: dict[str, str]
) -> None:
    if not value:
        raise _refuse(number, "line", "declares a directive without a value")
    name = keyword.lower()
    if name in _IGNORED:
        pattern, reason = _IGNORED[name]
        if not pattern.fullmatch(value):
            raise _refuse(number, keyword, reason)
        return
    if name not in ("hostname", "port", "hostkeyalias"):
        raise _refuse(
            number,
            keyword,
            "applies to the configured host; direct SSH supports only "
            "HostName, Port, HostKeyAlias, ServerAliveInterval, "
            "ServerAliveCountMax, ConnectTimeout and TCPKeepAlive there",
        )
    _literal(number, keyword, value, host, seen)


def _literal(
    number: int, keyword: str, value: str, host: str, seen: dict[str, str]
) -> None:
    """Check one HostName, Port or HostKeyAlias value; keep the first of each."""
    name = keyword.lower()
    if not _LITERAL.fullmatch(value):
        raise _refuse(number, keyword, "requires one literal value")
    if name == "port" and not value.isdecimal():
        raise _refuse(number, keyword, "requires a decimal value")
    if name in seen:
        return
    seen[name] = value
    if name == "hostkeyalias" and value.lower() == "none":
        raise _refuse(number, keyword, _NONE_ALIAS)
    if name == "hostkeyalias" and value != value.lower():
        raise _refuse(number, keyword, _MIXED_CASE_ALIAS)
    if (name == "hostname" and value != host) or (
        name == "port" and value.lstrip("0") != "22"
    ):
        raise _refuse(
            number, keyword, "must select the configured HMC host and port 22"
        )


@dataclass(frozen=True)
class DirectSSH:
    host: str
    port: int
    user: str
    alias: str | None
    known_hosts: str | None
    x509_bundle: str | None
    x509_directory: str | None
    key_target: str | None
    companion: str | None
    public_identity: str | None


def _trust_target(path: Path, *, directory: bool = False) -> str:
    try:
        target = path.resolve(strict=True)
        if directory:
            if target.is_dir() and os.access(target, os.R_OK | os.X_OK):
                return str(target)
        elif target.is_file() and os.access(target, os.R_OK):
            return str(target)
    except (OSError, RuntimeError):
        pass
    raise ValueError(_TRUST_REMEDY)


def _home_path(path: Path, remedy: str) -> Path:
    try:
        return path.expanduser()
    except RuntimeError:
        raise ValueError(remedy) from None


def _host_key_alias(config: HMCConfig, directory: Path) -> str | None:
    alias = _settings(directory / "config", config.host)
    return None if alias == config.host else alias


def _uppercase_applies(field: str, name: str) -> bool:
    """Return whether a host-pattern field has uppercase and applies to either reading."""
    lowered = field.translate(_ASCII_LOWER)
    # A hashed ``|1|`` field never matches a name as a pattern, so it never refuses;
    # both clients hash the same lowercase name.
    if field == lowered:
        return False
    return _list_matches(field.split(","), name) or _list_matches(
        lowered.split(","), name
    )


def _canonical_base64(text: str) -> bytes | None:
    """Return the bytes of padded base64 that re-encodes exactly, as OpenSSH requires."""
    try:
        data = base64.b64decode(text, validate=True)
    except ValueError:  # binascii.Error, or non-ASCII text
        return None
    return data if base64.b64encode(data).decode("ascii") == text else None


def _field_admitted(field: str) -> bool:
    """Return whether both clients read a host field alike as plain or hashed."""
    if not field.startswith("|"):
        return all(
            len(pattern.removeprefix("!").encode()) < _SUBPATTERN_BYTES
            for pattern in field.split(",")
        )
    hashed = _HASHED.fullmatch(field)
    return hashed is not None and all(
        len(_canonical_base64(part) or b"") == 20 for part in hashed.groups()
    )


def _key_admitted(data: str, algorithm: str, blob: str) -> bool:
    """Return whether both clients load the key data as the same public key."""
    public = _canonical_base64(blob)
    if algorithm not in _ALGORITHMS or public is None:
        return False
    # AsyncSSH reads the whole data, comment included, as ASCII; OpenSSH stops at the blob.
    asyncssh.import_public_key(data)
    return _canonical_key(algorithm, public)


def _canonical_key(algorithm: str, public: bytes) -> bool:
    """Return whether a loaded key blob is the one encoding OpenSSH also reads."""
    # AsyncSSH compares keys by value, so a padded integer, a compressed point or a
    # foreign curve would trust a key OpenSSH skips; admit only the minimal encoding.
    packet = SSHPacket(public)
    packet.get_string()  # the algorithm, which AsyncSSH checked on import
    if algorithm == "ssh-rsa":
        exponent, modulus = packet.get_mpint(), packet.get_mpint()
        if modulus.bit_length() not in _RSA_BITS:
            return False
        fields = MPInt(exponent) + MPInt(modulus)
    elif algorithm == "ssh-ed25519":
        fields = String(packet.get_string())
    else:
        curve, point = packet.get_string(), packet.get_string()
        if curve != algorithm.rpartition("-")[2].encode() or point[:1] != b"\x04":
            return False
        fields = String(curve) + String(point)
    return String(algorithm) + fields == public


def _address_split(field: str, name: str) -> bool:
    """Return whether AsyncSSH matches a plain field as an address network differently."""
    # AsyncSSH matches other fields exactly, as OpenSSH reads a pattern without wildcards.
    if field.startswith("|") or not any(c in field for c in "*?|/!"):
        return False
    try:
        address = ip_address(name)  # as AsyncSSH derives it from the lookup name
    except ValueError:
        address = None
    asyncssh_reading = HostPatternList(field).matches(name, "", address)
    return asyncssh_reading != _list_matches(field.split(","), name)


def _matches_empty_name(field: str) -> bool:
    """Return whether AsyncSSH matches an admitted host field for an empty address."""
    hashed = _HASHED.fullmatch(field)
    if hashed is not None:
        salt, digest = map(binascii.a2b_base64, hashed.groups())
        return hmac.new(salt, b"", hashlib.sha1).digest() == digest
    return "" in field.split(",")


class _NameOnlyKnownHosts(asyncssh.SSHKnownHosts):
    """Known hosts matched on the lookup name only, as OpenSSH's default lookup does."""

    def match(self, host: str, addr: str, port: int | None):
        return super().match(host, "", port)


def _known_hosts_refusal(number: int, reason: str) -> ValueError:
    return ValueError(f"Direct SSH known_hosts line {number}: {reason}")


def _undecodable_line(data: bytes) -> int | None:
    """Return the number of the first line that is not UTF-8 text, if any."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as error:
        return data.count(b"\n", 0, error.start) + 1
    return None


def _line_refusal(trusted: _NameOnlyKnownHosts, line: str, name: str) -> str | None:
    """Load one line into the known hosts, or return why it refuses."""
    if any(c == "\0" or (c.isspace() and c not in " \t") for c in line):
        return _SPACING
    stripped = line.strip(" \t")
    if not stripped or stripped.startswith("#"):
        return None
    entry = _ENTRY.fullmatch(stripped)
    if entry is None or not _field_admitted(entry[1]):
        return _NOT_ADMITTED
    field = entry[1]
    if _uppercase_applies(field, name):
        return _MIXED_CASE_PATTERN
    if _address_split(field, name):
        return _ADDRESS_PATTERN
    # Loading parses wildcard and address patterns with numeric-only getaddrinfo
    # (no DNS). The empty-name check reads the field directly: SSHKnownHosts.match
    # would call getaddrinfo for every line, exact entries included.
    try:
        if not _key_admitted(*entry.group(2, 3, 4)):
            return _NOT_ADMITTED
        trusted.load(line)
    except (ValueError, OverflowError):  # OverflowError: e.g. a negative RSA exponent
        return _NOT_ADMITTED
    return _EMPTY_NAME if _matches_empty_name(field) else None


def _known_hosts(target: str, name: str) -> _NameOnlyKnownHosts:
    """Return the known hosts loaded from the checked text, refusing ADR 0411-0413 lines."""
    try:
        data = Path(target).read_bytes()
    except OSError:
        raise ValueError(_TRUST_REMEDY) from None
    # Refusals are raised outside any handler: AsyncSSH and codec errors quote the line.
    number = _undecodable_line(data)
    if number is not None:
        raise _known_hosts_refusal(number, _NOT_UTF8)
    trusted = _NameOnlyKnownHosts()
    # OpenSSH ends lines at LF and NUL; AsyncSSH also wherever str.splitlines does.
    for number, line in enumerate(data.decode("utf-8").split("\n"), 1):
        reason = _line_refusal(trusted, line.removesuffix("\r"), name)
        if reason is not None:
            raise _known_hosts_refusal(number, reason)
    return trusted


def _trust_sources(
    config: HMCConfig, directory: Path, name: str
) -> tuple[tuple[str | None, str | None, str | None], _NameOnlyKnownHosts | None]:
    """Return the known-hosts file, X.509 bundle and directory, and the checked hosts."""
    if not config.ssh_verify_host_key:
        return (None, None, None), None
    known_hosts = _trust_target(directory / "known_hosts")
    trusted = _known_hosts(known_hosts, name)
    bundle, certs = directory / "ca-bundle.crt", directory / "crt"
    return (
        known_hosts,
        _trust_target(bundle) if os.access(bundle, os.R_OK) else None,
        _trust_target(certs, directory=True) if certs.is_dir() else None,
    ), trusted


def _selection(config: HMCConfig):
    config.validate_credentials(require_password=not config.ssh_key_file)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", config.host):
        raise ValueError("Direct SSH requires a literal hostname or IPv4 address")
    if config.host != config.host.lower():
        raise ValueError(_MIXED_CASE_HOST)
    try:
        prepared_user = saslprep(config.user)
    except ValueError:
        prepared_user = None
    if prepared_user != config.user:
        raise ValueError("ST42 requires the same prepared SSH and native account")
    directory = _home_path(Path("~/.ssh"), _HOME_REMEDY)
    alias = _host_key_alias(config, directory)
    key = companion = identity = pair = None
    if config.ssh_key_file:
        key_path = _home_path(Path(config.ssh_key_file), _KEY_PATH_REMEDY)
        key, companion, pair = _load_key(key_path)
        identity = hashlib.sha256(pair.public_data).hexdigest()
    sources, trusted = _trust_sources(config, directory, alias or config.host)
    return (
        DirectSSH(
            config.host, 22, config.user, alias, *sources, key, companion, identity
        ),
        pair,
        trusted,
    )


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
    current, pair, trusted = _selection(config)
    if current != scoped[1]:
        raise ValueError("The served SSH destination, account or trust source changed")
    overrides = {
        "host": current.host,
        "port": current.port,
        "config": None,
        "host_key_alias": current.alias,
        "known_hosts": trusted,
        "x509_trusted_certs": current.x509_bundle or [],
        "x509_trusted_cert_paths": [current.x509_directory]
        if current.x509_directory
        else [],
        "disable_trivial_auth": True,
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
        "gss_host": None,
    }
    return overrides


def _key_file(path: Path):
    # Follow a conventional final key symlink only beneath a checked parent.
    path = path.absolute()
    followed_link = False
    for _ in range(40):
        try:
            if not path.is_symlink():
                data, private = read_operator_bytes(path, limit=1024 * 1024)
                return str(path.resolve(strict=True)), data, private
            followed_link = True
            with ExitStack() as stack:
                check = access_checks()
                parent = open_checked_parent(stack, path, check)
                if os.fstat(parent).st_mode & 0o022:
                    raise ValueError(
                        "SSH key link requires an operator-controlled directory"
                    )
                path = path.parent / read_checked_link_target(parent, path.name, check)
        except FileNotFoundError:
            if followed_link:
                raise ValueError("Unresolved SSH key link") from None
            raise
    raise ValueError("Too many SSH key links")


def _companion_record(data: bytes) -> bytes:
    """Remove surrounding OpenSSH comments and blank lines from one text record."""
    lines = data.strip().splitlines()
    start, end = 0, len(lines)
    while start < end and (
        not lines[start].strip() or lines[start].lstrip().startswith(b"#")
    ):
        start += 1
    while end > start and (
        not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(b"#")
    ):
        end -= 1
    return b"\n".join(lines[start:end])


def _public_envelope(data: bytes, algorithm: bytes) -> bool:
    lines = data.splitlines()
    if not lines:
        return False
    if len(lines) == 1:
        return lines[0].split(maxsplit=1)[0] == algorithm
    first, last = lines[0], lines[-1]
    if any(line.startswith((b"-----", b"---- ")) for line in lines[1:-1]):
        return False
    if first == b"---- BEGIN SSH2 PUBLIC KEY ----":
        return last == b"---- END SSH2 PUBLIC KEY ----"
    return bool(
        re.fullmatch(rb"-----BEGIN (?:[A-Z0-9]+ )?PUBLIC KEY-----", first)
    ) and last == first.replace(b"BEGIN", b"END", 1)


def _public_companion(data: bytes, key: asyncssh.SSHKey) -> None:
    # AsyncSSH's public-key loader also accepts private-key containers.
    if data.startswith(b"\x30"):
        for encoding in ("pkcs8-der", "pkcs1-der"):
            try:
                expected = key.export_public_key(encoding)
            except asyncssh.KeyExportError:
                continue
            if data == expected:
                return
    else:
        record = _companion_record(data)
        if (
            _public_envelope(record, key.algorithm)
            and asyncssh.import_public_key(record).public_data == key.public_data
        ):
            return
    raise ValueError("Expected a matching public key encoding")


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
                record = _companion_record(public)
                cert = asyncssh.import_certificate(record)
                if not isinstance(cert, SSHOpenSSHCertificate) or not _public_envelope(
                    record, cert.algorithm
                ):
                    raise ValueError("Expected an OpenSSH user certificate")
                # A server may map certificate principals to local accounts.
                cert.validate(CERT_TYPE_USER, None)
                pair.set_certificate(cert)
            else:
                _public_companion(public, key)
            break
        return target, companion, pair
    except (OSError, ValueError, RuntimeError):
        raise ValueError(
            "ST42 requires a readable operator-private SSH key with a matching valid companion when configured"
        ) from None
