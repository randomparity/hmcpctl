"""Private five-minute operator handoff for one verified netboot discovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import time
from asyncio import sleep
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

LIMIT = 8192
WINDOW_NS = 300_000_000_000
REQUEST = "switch-request.json"
ACCEPTED = "switch-accepted.json"


@dataclass(frozen=True)
class DiscoveryBinding:
    """The baseline digest binds fixture, HMC, partition, MAC and attempt."""

    attempt: str
    baseline_sha256: str
    discovery_job_id: str
    slot_location: str

    def __post_init__(self):
        if (
            not isinstance(self.attempt, str)
            or str(UUID(self.attempt)) != self.attempt
            or not re.fullmatch("[0-9a-f]{64}", self.baseline_sha256)
            or not re.fullmatch("[A-Za-z0-9_-]{1,256}", self.discovery_job_id)
            or not re.fullmatch(r"[!-~]{1,256}", self.slot_location)
        ):
            raise ValueError("Invalid netboot discovery binding")


@dataclass(frozen=True)
class Assignment:
    stage2_url: str
    repo_url: str | None
    handoff_sha256: str


def _json_bytes(document):
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")


def _digest(document):
    return hashlib.sha256(_json_bytes(document)).hexdigest()


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate netboot handoff field")
        result[key] = value
    return result


def _decode(raw):
    if len(raw) > LIMIT:
        raise ValueError("Netboot handoff exceeds 8 KiB")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid netboot handoff JSON") from exc
    if not isinstance(value, dict):
        raise TypeError("Netboot handoff must be an object")
    return value


def _url(value):
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,2048}", value):
        raise ValueError("Expected a bounded install-source URL")
    try:
        parts = urlsplit(value)
        valid = (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and parts.port != 0
            and not parts.netloc.endswith(":")
            and parts.username is None
            and not any(char in value for char in "#\\\"'")
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Expected an absolute HTTP(S) install-source URL")
    return value


@contextmanager
def _private_directory(directory):
    path = Path(directory)
    if path.resolve() != path or any(
        (parent / ".git").exists() for parent in (path, *path.parents)
    ):
        raise ValueError("Use a canonical private directory outside repositories")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Netboot handoff directory must be owner-only (0700)")
        yield fd
        current = path.stat(follow_symlinks=False)
        if (
            not os.path.samestat(info, current)
            or stat.S_IMODE(current.st_mode) != 0o700
        ):
            raise ValueError("Netboot handoff directory changed")
    finally:
        os.close(fd)


def _read(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > LIMIT
        ):
            raise ValueError("Expected a private regular handoff file (0600, <=8 KiB)")
        raw = os.read(fd, LIMIT + 1)
        try:
            current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            raise ValueError("Netboot handoff disappeared during read") from None
        if (
            len(raw) != info.st_size
            or not os.path.samestat(info, current)
            or (
                info.st_mode,
                info.st_uid,
                info.st_mtime_ns,
                info.st_size,
            )
            != (current.st_mode, current.st_uid, current.st_mtime_ns, current.st_size)
        ):
            raise ValueError("Netboot handoff changed while being read")
    finally:
        os.close(fd)
    return _decode(raw)


def _publish(directory, name, document):
    """Publish complete bytes without replacing an existing invitation or decision."""
    data = _json_bytes(document)
    if len(data) > LIMIT:
        raise ValueError("Netboot handoff exceeds 8 KiB")
    temp = ".handoff-" + secrets.token_hex(16)
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        os.unlink(temp, dir_fd=directory)
    os.fsync(directory)


def _response_name(challenge):
    if not isinstance(challenge, str) or not re.fullmatch("[0-9a-f]{32}", challenge):
        raise ValueError("Invalid netboot invitation reference")
    return f"switch-response-{challenge}.json"


def _check_time(issued):
    now = time.monotonic_ns()
    if type(issued) is not int or not 0 <= now - issued < WINDOW_NS:
        raise ValueError("Netboot handoff is outside its five-minute window")
    return now


def _validate_confirmation(response):
    required = {"challenge", "effective_assignment", "stage2_url"}
    if set(response) not in (required, required | {"repo_url"}) or (
        response["effective_assignment"] is not True
    ):
        raise ValueError(
            "Confirm the effective assignment and its exact install source"
        )
    _response_name(response["challenge"])
    _url(response["stage2_url"])
    if "repo_url" in response:
        _url(response["repo_url"])


def publish_confirmation(directory: Path, raw: bytes) -> None:
    """Publish the coordinator's single effective-assignment acknowledgement."""
    response = _decode(raw)
    _validate_confirmation(response)
    with _private_directory(directory) as fd:
        request = _read(fd, REQUEST)
        fields = {"attempt", "baseline_sha256", "discovery_job_id", "slot_location"}
        if set(request) != fields | {"challenge", "issued_monotonic_ns"}:
            raise ValueError("Invalid netboot switch invitation")
        DiscoveryBinding(**{key: request[key] for key in fields})
        if request.get("challenge") != response["challenge"]:
            raise ValueError("Confirmation does not match this invitation")
        _check_time(request.get("issued_monotonic_ns"))
        packet = {**response, "request_sha256": _digest(request)}
        _publish(fd, _response_name(response["challenge"]), packet)


async def await_assignment(directory: Path, binding: DiscoveryBinding) -> Assignment:
    """Invite a switch after verified discovery; return only durably accepted values."""
    challenge = secrets.token_hex(16)
    name = _response_name(challenge)
    with _private_directory(directory) as fd:
        for dest in (name, ACCEPTED):
            try:
                os.stat(dest, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise ValueError("Netboot handoff requires fresh destinations")
        issued = time.monotonic_ns()
        request = {
            **asdict(binding),
            "challenge": challenge,
            "issued_monotonic_ns": issued,
        }
        _publish(fd, REQUEST, request)
        while True:
            _check_time(issued)
            try:
                packet = _read(fd, name)
            except FileNotFoundError:
                await sleep(0.2)
                continue
            if packet.get("request_sha256") != _digest(request):
                raise ValueError("Confirmation does not bind to the original discovery")
            response = {k: v for k, v in packet.items() if k != "request_sha256"}
            _validate_confirmation(response)
            if response["challenge"] != challenge:
                raise ValueError("Confirmation differs from the invited attempt")
            accepted = {
                "request": request,
                "confirmation": packet,
                "validated_monotonic_ns": _check_time(issued),
            }
            _publish(fd, ACCEPTED, accepted)
            return Assignment(
                response["stage2_url"], response.get("repo_url"), _digest(accepted)
            )
