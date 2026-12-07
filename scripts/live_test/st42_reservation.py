"""Account-bound local custody for one released ST42 disk."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import pwd
import stat
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from hmcpctl._operator_acl import access_checks
from hmcpctl._operator_file import _parents
from hmcpctl.resource_identity import is_uuid

from . import private_files
from .st42_identity import Release

GROUP = "vg-lifecycle"
METHODS = {"PUT", "POST", "DELETE"}
_JOURNAL_DIRECTORY = ".hmcpctl-st42"


def release_from(config):
    return Release(
        config.system_name,
        config.scratch_vios_name,
        config.scratch_pv_name,
        config.scratch_pvid,
        config.scratch_vg_name,
    )


NO_RELEASE = "no scratch VIOS, disk, PVID or group was configured"


def release_absent(config):
    return all(
        value == ""
        for value in (
            config.scratch_vios_name,
            config.scratch_pv_name,
            config.scratch_pvid,
            config.scratch_vg_name,
        )
    )


def account_journal_path():
    return Path(pwd.getpwuid(os.geteuid()).pw_dir) / _JOURNAL_DIRECTORY


def directory():
    home = account_journal_path().parent
    if (
        not home.is_absolute()
        or any(part.is_symlink() for part in (home, *home.parents))
        or not home.is_dir()
        or home.stat().st_uid != os.geteuid()
        or home.stat().st_mode & 0o022
    ):
        raise ValueError("ST42 could not resolve its operator account directory")
    home = home.resolve()
    with ExitStack() as stack:
        _parents(stack, home / _JOURNAL_DIRECTORY, access_checks())
    return home / _JOURNAL_DIRECTORY


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _key(pvid):
    return hashlib.sha256(pvid.lower().encode()).hexdigest()


@dataclass(frozen=True)
class Journal:
    path: Path
    descriptor: int

    def checked(self, path):
        if path.parent != self.path or not os.path.samestat(
            self.path.lstat(), os.fstat(self.descriptor)
        ):
            raise ValueError("ST42 reservation directory identity changed")
        return path


def current(release, journal):
    return journal.checked(journal.path / f"{_key(release.pvid)}.json")


def _archive(release, attempt, journal):
    if str(uuid.UUID(attempt)) != attempt:
        raise ValueError("ST42 attempt identifier is invalid")
    return journal.checked(journal.path / f"{_key(release.pvid)}-{attempt}.json")


@contextmanager
def _open_journal(*, create=False):
    root = directory()
    check = access_checks()
    with ExitStack() as stack:
        parent = _parents(stack, root, check)
        if create:
            try:
                os.mkdir(root.name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            os.fsync(parent)
        descriptor = os.open(
            root.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        stack.callback(os.close, descriptor)
        info = os.fstat(descriptor)
        if (
            info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or check(descriptor, True)
            or check(descriptor, False)
        ):
            raise ValueError(
                "ST42 reservation needs a private operator-owned directory"
            )
        yield Journal(root, descriptor)


@contextmanager
def locked(pvid):
    with _open_journal(create=True) as journal:
        lock = journal.checked(journal.path / f"{_key(pvid)}.lock")
        descriptor = os.open(
            lock.name,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
            dir_fd=journal.descriptor,
        )
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("ST42 disk lock is not a private regular file")
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("ST42 disk is held by another operation") from exc
            journal.checked(lock)
            yield journal
        finally:
            os.close(descriptor)


def storage_submitted(row):
    counts = row["counts"]
    if (
        row["phase"] in ("reserved", "create-intent")
        and row["completed"] is True
        and counts == {"PUT": 0, "POST": 0, "DELETE": 0}
        and row["group"] is None
        and (
            (
                row["phase"] == "reserved"
                and row["baseline"] is None
                and row["target"] is None
                and row["native_ids"] is None
            )
            or (
                row["phase"] == "create-intent"
                and isinstance(row["target"], dict)
                and isinstance(row["baseline"], str)
                and isinstance(row["native_ids"], list)
            )
        )
    ):
        return False
    group = row["group"]
    if (
        row["phase"] != "delete-intent"
        or counts != {"PUT": 1, "POST": 0, "DELETE": 1}
        or not isinstance(group, dict)
        or not (isinstance(group.get("uuid"), str) and is_uuid(group["uuid"]))
        or group.get("disk") != row["release"]["disk"]
        or group.get("name") != row["release"]["group"]
    ):
        raise ValueError(
            "ST42 created group or storage dispatch remains unresolved; preserve the reservation"
        )
    return True


def prior_terminal(active, journal):
    """Refuse any earlier attempt lacking its linked terminal evidence."""
    try:
        journal.checked(active).lstat()
    except FileNotFoundError:
        return None
    old = private_files.read(journal.checked(active))
    if not isinstance(old, dict) or old.get("disposition") not in (
        "restored",
        "pre-write",
    ):
        raise ValueError(
            f"ST42 outstanding disk reservation requires recovery: {active}"
        )
    from . import st42_history

    original = Path(old["result"])
    document = st42_history.read_result(original)
    if st42_history.kind(original, document) != "named":
        raise ValueError("ST42 completed reservation lacks its original report")
    previous_slot, previous, _ = st42_history.matching(
        original, document, journal=journal
    )
    disposition = "restored" if storage_submitted(previous) else "pre-write"
    if previous_slot != active or previous != old or disposition != old["disposition"]:
        raise ValueError("ST42 active receipt and completed result disagree")
    return old


def reserve(release, path, binding, owner, journal, *, started):
    """Write a new outstanding row; `started` sees it before the durable write."""
    active = current(release, journal)
    old = prior_terminal(active, journal)
    fresh = old is None
    if old is not None:
        receipt = _archive(release, old["attempt"], journal)
        if not receipt.exists():
            private_files.write(receipt, old, fresh=True)
        elif old != private_files.read(receipt):
            raise ValueError("ST42 archived and active receipts conflict")
    row = {
        "attempt": str(uuid.uuid4()),
        "release": asdict(release),
        "result": str(path),
        "owner": owner,
        "connection": binding,
        "phase": "reserved",
        "target": None,
        "native_ids": None,
        "baseline": None,
        "group": None,
        "counts": None,
        "completed": None,
        "disposition": "outstanding",
    }
    started(row)
    private_files.write(journal.checked(active), row, fresh=fresh)
    return row


def lookup(release, attempt, journal=None):
    if journal is None:
        with _open_journal() as opened:
            return lookup(release, attempt, opened)
    path = current(release, journal)
    row = private_files.read(path)
    if not isinstance(row, dict) or row.get("attempt") != attempt:
        path = _archive(release, attempt, journal)
        row = private_files.read(path)
    if (
        not isinstance(row, dict)
        or row.get("attempt") != attempt
        or row.get("release") != asdict(release)
    ):
        raise ValueError("ST42 disk reservation does not match the recorded attempt")
    return path, row


def terminal_dispatch(rows):
    arm_rows = [row for row in rows if row.get("subtask") == 42]
    names = ("ST42 native storage dispatches", "ST42 native lifecycle assertions")
    if (
        len(arm_rows) < 2
        or tuple(r.get("tool") for r in arm_rows[-2:]) != names
        or any(r.get("tool") in names for r in arm_rows[:-2])
        or any(r.get("status") not in ("PASS", "FAIL") for r in arm_rows[-2:])
    ):
        raise ValueError(
            "ST42 terminal dispatch and assertions rows are missing or ambiguous"
        )
    dispatch = arm_rows[-2]
    counts = dispatch.get("native_storage_dispatches")
    if (
        not isinstance(counts, dict)
        or set(counts) != METHODS
        or any(
            n is not None and (type(n) is not int or n not in (0, 1))
            for n in counts.values()
        )
    ):
        raise ValueError("ST42 native storage dispatch evidence is incomplete")
    return counts, dispatch["status"] == "PASS"
