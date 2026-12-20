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


def _decode(raw, *, limit=LIMIT):
    if len(raw) > limit:
        raise ValueError(f"Netboot handoff exceeds {limit // 1024} KiB")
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


def require_fresh_directory(directory):
    """Check custody and the single-use handoff before any firmware job."""
    with _private_directory(directory) as fd:
        if any(name.startswith("switch-") for name in os.listdir(fd)):
            raise ValueError("Netboot handoff requires an unused attempt directory")


def _read(directory, name, *, limit=LIMIT):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > limit
        ):
            raise ValueError(
                "Expected a private regular handoff file (0600, bounded size)"
            )
        raw = os.read(fd, limit + 1)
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
    return _decode(raw, limit=limit)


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


def verify_acceptance(directory, binding, expected_digest):
    """Verify the retained acceptance against independent discovery and report records."""
    with _private_directory(directory) as fd:
        accepted = _read(fd, ACCEPTED)
        if set(accepted) != {"request", "confirmation", "validated_monotonic_ns"} or (
            _digest(accepted) != expected_digest
        ):
            raise ValueError("Retained handoff acceptance differs")
        request = accepted["request"]
        if (
            request != _read(fd, REQUEST)
            or set(request)
            != set(asdict(binding)) | {"challenge", "issued_monotonic_ns"}
            or any(request[key] != value for key, value in asdict(binding).items())
        ):
            raise ValueError("Handoff acceptance has a different discovery")
        packet = accepted["confirmation"]
        if packet != _read(fd, _response_name(request["challenge"])) or (
            packet.get("request_sha256") != _digest(request)
            or packet.get("challenge") != request["challenge"]
        ):
            raise ValueError("Handoff acceptance has a different response")
        _validate_confirmation(
            {key: value for key, value in packet.items() if key != "request_sha256"}
        )
        issued, accepted_at = (
            request["issued_monotonic_ns"],
            accepted["validated_monotonic_ns"],
        )
        if (
            type(issued) is not int
            or type(accepted_at) is not int
            or not 0 <= accepted_at - issued < WINDOW_NS
        ):
            raise ValueError("Retained handoff time is invalid")
        return Assignment(packet["stage2_url"], packet.get("repo_url"), expected_digest)


def restoration_status(
    directory, attempt, baseline_sha256, *, acceptance_reported=False
):
    """Read independent end-of-run operator testimony without changing the assignment."""
    with _private_directory(directory) as fd:
        try:
            note = _read(fd, "switch-restoration.json")
        except FileNotFoundError:
            return "outstanding"
        if (
            set(note) != {"attempt", "baseline_sha256", "assignment"}
            or note["attempt"] != attempt
            or note["baseline_sha256"] != baseline_sha256
            or note["assignment"] not in ("restored", "unchanged", "outstanding")
        ):
            raise ValueError("Restoration note differs from the original attempt")
        if note["assignment"] != "unchanged":
            return note["assignment"]
        if acceptance_reported or any(
            name.casefold() == ACCEPTED
            or name.casefold().startswith("switch-response-")
            for name in os.listdir(fd)
        ):
            return "outstanding"
        return "unchanged"


def _verify_unanswered(directory, binding, fixture_path, document):
    """Check the retained pre-acceptance files after the child and responder stop."""
    from live_test import private_files

    if fixture_path.parent != directory:
        raise ValueError("Original ST77 fixture directory differs")
    with _private_directory(directory) as fd:
        # Generic recovery can probe a parsed report even when duplicate fields
        # made it ambiguous. Only an exact, unambiguous original supports review.
        retained = _read(fd, "results.json", limit=private_files.LIMIT)
        if _json_bytes(retained) != _json_bytes(document):
            raise ValueError("ST77 report differs from original")
        request = _read(fd, REQUEST)
        challenge = request.get("challenge")
        _response_name(challenge)
        issued = request.get("issued_monotonic_ns")
        if (
            type(issued) is not int
            or issued < 0
            or request
            != {
                **asdict(binding),
                "challenge": challenge,
                "issued_monotonic_ns": issued,
            }
        ):
            raise ValueError("ST77 invitation differs from the verified discovery")
        if _read(fd, fixture_path.name + ".attempt") != {
            "attempt": binding.attempt,
            "binding": binding.baseline_sha256,
        }:
            raise ValueError("ST77 attempt receipt differs")
        pending = _read(fd, "passive-console.json")
        if set(pending) != {"pending"} or pending["pending"] is not True:
            raise ValueError("Unexpected ST77 console evidence")
        # A reply alone claims an effective change. Acceptance can also outlive
        # a failed checkpoint, so refuse even unreadable or dangling entries.
        files = {
            name
            for name in os.listdir(fd)
            if name.casefold().startswith(("switch-", ".handoff-"))
            or name.casefold() == "results-observations.json"
        }
        if files != {REQUEST, "switch-restoration.json"}:
            raise ValueError("ST77 switch records missing or possible switch activity")
        if _read(fd, "switch-restoration.json") != {
            "attempt": binding.attempt,
            "baseline_sha256": binding.baseline_sha256,
            "assignment": "outstanding",
        }:
            raise ValueError(
                "Expected explicit outstanding testimony for this invitation"
            )
        return _read(fd, fixture_path.name, limit=private_files.LIMIT)
