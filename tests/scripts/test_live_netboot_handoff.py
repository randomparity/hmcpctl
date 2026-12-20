"""Offline tests of the operator's real files and confirmation entry point."""

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from live_test import netboot_handoff as handoff

SCRIPTS = Path(__file__).parents[2] / "scripts"

BINDING = handoff.DiscoveryBinding(
    "44444444-5555-4666-8777-888888888888", "a" * 64, "discovery-01", "U78-V3-C2"
)
STAGE2 = "http://example.test:81/install/tree"
PACKAGE = "https://packages.test/independent"


def document(path):
    return json.loads(path.read_bytes())


def confirmation(directory, **updates):
    request = document(directory / handoff.REQUEST)
    return {
        "challenge": request["challenge"],
        "effective_assignment": True,
        "stage2_url": STAGE2,
    } | updates


def helper(directory, payload):
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "live_netboot_handoff.py"), str(directory)],
        input=payload,
        capture_output=True,
        timeout=10,
        check=False,
    )


def encoded(value):
    return json.dumps(value).encode()


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@pytest.fixture
def private(tmp_path):
    return tmp_path.resolve()


@pytest.mark.parametrize("package", [None, PACKAGE])
@pytest.mark.asyncio
async def test_real_confirmation_and_accepted_binding(private, package):
    pending = asyncio.create_task(handoff.await_assignment(private, BINDING))
    await asyncio.sleep(0)
    reply = confirmation(private)
    if package is not None:
        reply["repo_url"] = package
    result = await asyncio.to_thread(helper, private, encoded(reply))
    assert result.returncode == 0
    assert STAGE2.encode() not in result.stdout + result.stderr
    assignment = await asyncio.wait_for(pending, 5)
    accepted = document(private / handoff.ACCEPTED)
    assert assignment == handoff.Assignment(STAGE2, package, digest(accepted))
    request = document(private / handoff.REQUEST)
    assert accepted["request"] == request
    assert request["attempt"] == BINDING.attempt
    assert request["baseline_sha256"] == BINDING.baseline_sha256
    assert request["discovery_job_id"] == BINDING.discovery_job_id
    assert request["slot_location"] == BINDING.slot_location
    assert accepted["confirmation"] == reply | {"request_sha256": digest(request)}
    assert (
        0
        <= accepted["validated_monotonic_ns"] - request["issued_monotonic_ns"]
        < 300_000_000_000
    )
    assert len(list(private.iterdir())) == 3
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in private.iterdir())
    assert helper(private, encoded(reply | {"stage2_url": PACKAGE})).returncode == 1
    with pytest.raises((ValueError, FileExistsError)):
        await handoff.await_assignment(private, BINDING)
    assert document(private / handoff.ACCEPTED) == accepted


@pytest.mark.asyncio
async def test_concurrent_confirmations_never_replace_winner(private):
    pending = asyncio.create_task(handoff.await_assignment(private, BINDING))
    await asyncio.sleep(0)
    urls = (STAGE2, PACKAGE)
    responses = await asyncio.gather(
        *(
            asyncio.to_thread(
                helper, private, encoded(confirmation(private, stage2_url=url))
            )
            for url in urls
        )
    )
    assert sorted(res.returncode for res in responses) == [0, 1]
    winner = next(
        url for url, res in zip(urls, responses, strict=True) if res.returncode == 0
    )
    assert (await asyncio.wait_for(pending, 5)).stage2_url == winner


@pytest.mark.parametrize("delay", [0, 299_999_999_999, 300_000_000_000])
@pytest.mark.asyncio
async def test_monotonic_deadline(private, monkeypatch, delay):
    now = 1_000
    monkeypatch.setattr(handoff.time, "monotonic_ns", lambda: now)

    async def act(_):
        nonlocal now
        handoff.publish_confirmation(private, encoded(confirmation(private)))
        now += delay

    monkeypatch.setattr(handoff, "sleep", act)
    if delay < 300_000_000_000:
        assert (await handoff.await_assignment(private, BINDING)).stage2_url == STAGE2
    else:
        with pytest.raises(ValueError, match="five-minute"):
            await handoff.await_assignment(private, BINDING)
        assert not (private / handoff.ACCEPTED).exists()


@pytest.mark.parametrize(
    "change",
    [
        "cancel",
        "stale-digest",
        "stale-challenge",
        "no-ack",
        "malformed",
        "symlink",
        "permissive",
        "oversized",
        "fifo",
    ],
)
@pytest.mark.asyncio
async def test_invalid_or_interrupted_handoff_never_releases_values(
    private, monkeypatch, change
):
    async def act(_):
        if change == "cancel":
            raise asyncio.CancelledError
        req = document(private / handoff.REQUEST)
        dest = private / f"switch-response-{req['challenge']}.json"
        packet = confirmation(private) | {"request_sha256": digest(req)}
        if change == "symlink":
            dest.symlink_to(private / handoff.REQUEST)
            return
        if change == "fifo":
            os.mkfifo(dest, 0o600)
            return
        if change == "stale-digest":
            packet["request_sha256"] = "b" * 64
        if change == "no-ack":
            packet["effective_assignment"] = 1
        if change == "stale-challenge":
            packet["challenge"] = "0" * 32
        dest.write_bytes(b"{" if change == "malformed" else encoded(packet))
        if change == "oversized":
            dest.write_bytes(b" " * 8193)
        dest.chmod(0o644 if change == "permissive" else 0o600)

    monkeypatch.setattr(handoff, "sleep", act)
    with pytest.raises((asyncio.CancelledError, ValueError, OSError)):
        await handoff.await_assignment(private, BINDING)
    assert not (private / handoff.ACCEPTED).exists()
    with pytest.raises(FileExistsError):
        await handoff.await_assignment(private, BINDING)


@pytest.mark.parametrize(
    "change",
    [
        {"stage2_url": "file:///etc/hosts"},
        {"stage2_url": "https://host:65536/path"},
        {"stage2_url": "http://host:/x"},
        {"stage2_url": "http://host:0/x"},
        {"stage2_url": "http://u:p@example.test/x"},
        {"stage2_url": "https://host/path#x"},
        {"stage2_url": "http:///path"},
        {"stage2_url": "http://host/path inst.ks=y"},
        {"stage2_url": None},
        {"repo_url": None},
        {"effective_assignment": False},
        {"effective_assignment": 1},
        {"challenge": "../private"},
        {"challenge": "e" * 32},
        {"extra": "unknown"},
    ],
)
@pytest.mark.asyncio
async def test_operator_refuses_bad_confirmation(private, monkeypatch, change):
    async def act(_):
        with pytest.raises((TypeError, ValueError)):
            handoff.publish_confirmation(
                private, encoded(confirmation(private, **change))
            )
        raise asyncio.CancelledError

    monkeypatch.setattr(handoff, "sleep", act)
    with pytest.raises(asyncio.CancelledError):
        await handoff.await_assignment(private, BINDING)
    assert list(private.iterdir()) == [private / handoff.REQUEST]


@pytest.mark.parametrize(
    "raw",
    [
        b"[]",
        b"{",
        b"null",
        b'{"effective_assignment":true,"effective_assignment":false}',
        b"x" * 8193,
    ],
)
def test_cli_bounds_and_redacts_errors(private, raw):
    result = helper(private, raw)
    assert result.returncode == 1
    assert (
        result.stderr
        == b"Confirmation refused; check the invitation, private files and response.\n"
    )
    assert not list(private.iterdir())


@pytest.mark.asyncio
async def test_retargeted_sibling_request_cannot_be_accepted(private, monkeypatch):
    async def act(_):
        path = private / handoff.REQUEST
        req = document(path)
        req["discovery_job_id"] = "another-job"
        path.write_bytes(encoded(req))
        handoff.publish_confirmation(private, encoded(confirmation(private)))

    monkeypatch.setattr(handoff, "sleep", act)
    with pytest.raises(ValueError, match="original discovery"):
        await handoff.await_assignment(private, BINDING)
    assert not (private / handoff.ACCEPTED).exists()


@pytest.mark.asyncio
async def test_second_issuer_cannot_replace_the_invitation(private):
    first = asyncio.create_task(handoff.await_assignment(private, BINDING))
    await asyncio.sleep(0)
    with pytest.raises(FileExistsError):
        await handoff.await_assignment(private, BINDING)
    handoff.publish_confirmation(private, encoded(confirmation(private)))
    assert (await first).stage2_url == STAGE2


@pytest.mark.asyncio
async def test_unsafe_directory_refused_before_invitation(private):
    private.chmod(0o755)
    with pytest.raises(ValueError, match="0700"):
        await handoff.await_assignment(private, BINDING)
    assert not list(private.iterdir())


@pytest.mark.asyncio
async def test_expired_invitation_rejects_absent_and_late_reply(private, monkeypatch):
    now = 1000
    monkeypatch.setattr(handoff.time, "monotonic_ns", lambda: now)

    async def expire(_):
        nonlocal now
        now += 300_000_000_000

    monkeypatch.setattr(handoff, "sleep", expire)
    with pytest.raises(ValueError, match="five-minute"):
        await handoff.await_assignment(private, BINDING)
    with pytest.raises(ValueError, match="five-minute"):
        handoff.publish_confirmation(private, encoded(confirmation(private)))
    assert list(private.iterdir()) == [private / handoff.REQUEST]


@pytest.mark.asyncio
async def test_failed_acceptance_write_withholds_returned_assignment(
    private, monkeypatch
):
    publish = handoff._publish

    def fail_acceptance(fd, name, document):
        if name == handoff.ACCEPTED:
            raise OSError("simulated write error")
        publish(fd, name, document)

    monkeypatch.setattr(handoff, "_publish", fail_acceptance)

    async def act(_):
        handoff.publish_confirmation(private, encoded(confirmation(private)))

    monkeypatch.setattr(handoff, "sleep", act)
    with pytest.raises(OSError, match="write error"):
        await handoff.await_assignment(private, BINDING)
    assert not (private / handoff.ACCEPTED).exists()


@pytest.mark.parametrize(
    "change",
    [
        {"attempt": BINDING.attempt.replace("-", "")},
        {"baseline_sha256": "A" * 64},
        {"discovery_job_id": ""},
        {"slot_location": "slot 2"},
    ],
)
def test_invalid_discovery_binding(change):
    with pytest.raises(ValueError):
        replace(BINDING, **change)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["repository", "symlink"])
async def test_unsafe_paths_refuse_issuer_and_helper(private, kind):
    directory = private / "custody"
    directory.mkdir(mode=0o700)
    path = directory
    if kind == "repository":
        (private / ".git").mkdir()
    else:
        path = private / "alias"
        path.symlink_to(directory)
    with pytest.raises(ValueError, match="canonical"):
        await handoff.await_assignment(path, BINDING)
    payload = {
        "challenge": "c" * 32,
        "stage2_url": STAGE2,
        "effective_assignment": True,
    }
    assert helper(path, encoded(payload)).returncode == 1
    assert not list(directory.iterdir())


@pytest.mark.asyncio
async def test_permission_change_during_wait_withholds_assignment(private, monkeypatch):
    async def act(_):
        handoff.publish_confirmation(private, encoded(confirmation(private)))
        private.chmod(0o750)

    monkeypatch.setattr(handoff, "sleep", act)
    with pytest.raises(ValueError, match="directory changed"):
        await handoff.await_assignment(private, BINDING)
    assert (private / handoff.ACCEPTED).exists()


def test_helper_refuses_valid_input_without_invitation(private):
    payload = {
        "challenge": "a" * 32,
        "stage2_url": STAGE2,
        "effective_assignment": True,
    }
    result = helper(private, encoded(payload))
    assert result.returncode == 1
    assert STAGE2.encode() not in result.stderr + result.stdout
    assert not list(private.iterdir())


def test_rehearsal_directory_cannot_be_reused_for_actual_discovery(private):
    handoff.require_fresh_directory(private)
    (private / "switch-restoration.json").touch()
    with pytest.raises(ValueError, match="unused"):
        handoff.require_fresh_directory(private)


@pytest.mark.parametrize(
    "change",
    [
        {"assignment": "outstanding"},
        {"assignment": "unchanged"},
        {"assignment": "restored"},
        {"assignment": "unknown"},
        {"attempt": "other"},
        {"baseline_sha256": "b" * 64},
    ],
)
def test_restoration_is_bound_to_exact_operator_attempt(private, change):
    token = "a" * 64
    value = {
        "attempt": BINDING.attempt,
        "baseline_sha256": token,
        "assignment": "restored",
    } | change
    dest = private / "switch-restoration.json"
    dest.write_bytes(encoded(value))
    dest.chmod(0o600)
    if set(change) == {"assignment"} and change["assignment"] in {
        "outstanding",
        "unchanged",
        "restored",
    }:
        assert (
            handoff.restoration_status(private, BINDING.attempt, token)
            == change["assignment"]
        )
    else:
        with pytest.raises(ValueError, match="Restoration"):
            handoff.restoration_status(private, BINDING.attempt, token)


@pytest.mark.parametrize("acceptance", ["recorded", "unreadable-file", "absent"])
def test_unchanged_note_requires_no_evidence_of_acceptance(private, acceptance):
    token = "c" * 64
    note = private / "switch-restoration.json"
    note.write_bytes(
        encoded(
            {
                "attempt": BINDING.attempt,
                "baseline_sha256": token,
                "assignment": "unchanged",
            }
        )
    )
    note.chmod(0o600)
    if acceptance == "unreadable-file":
        (private / handoff.ACCEPTED).symlink_to(private / "missing")
    assert handoff.restoration_status(
        private, BINDING.attempt, token, acceptance_reported=acceptance == "recorded"
    ) == ("unchanged" if acceptance == "absent" else "outstanding")


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", ["unchanged", "restored"])
async def test_effective_reply_requires_restore_even_before_acceptance(
    private, monkeypatch, reported
):
    async def respond(_):
        handoff.publish_confirmation(private, encoded(confirmation(private)))
        raise TimeoutError

    monkeypatch.setattr(handoff, "sleep", respond)
    with pytest.raises(TimeoutError):
        await handoff.await_assignment(private, BINDING)
    assert not (private / handoff.ACCEPTED).exists()
    note = private / "switch-restoration.json"
    note.write_bytes(
        encoded(
            {
                "attempt": BINDING.attempt,
                "baseline_sha256": BINDING.baseline_sha256,
                "assignment": reported,
            }
        )
    )
    note.chmod(0o600)
    status = handoff.restoration_status(
        private, BINDING.attempt, BINDING.baseline_sha256
    )
    assert status == ("restored" if reported == "restored" else "outstanding")
