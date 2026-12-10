"""Account-bound local custody for the released ST42 disk or disk pair (ADR 0398, 0401)."""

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
from hmcpctl._operator_file import open_checked_parent
from hmcpctl.resource_identity import is_uuid

from . import private_files
from .st42_identity import Release, Second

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


def second_from(config, release):
    """Return the opt-in second released disk, or None when neither input is set."""
    if config.scratch_second_pv_name == "" and config.scratch_second_pvid == "":
        return None
    return Second(
        config.scratch_second_pv_name, config.scratch_second_pvid
    ).check_distinct(release)


def release_pair(config):
    release = release_from(config)
    return release, second_from(config, release)


NO_RELEASE = "no scratch VIOS, disk, PVID or group was configured"


def release_absent(config):
    return all(
        value == ""
        for value in (
            config.scratch_vios_name,
            config.scratch_pv_name,
            config.scratch_pvid,
            config.scratch_vg_name,
            config.scratch_second_pv_name,
            config.scratch_second_pvid,
        )
    )


def pvids(release, second):
    return [release.pvid] + ([] if second is None else [second.pvid])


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
        open_checked_parent(stack, home / _JOURNAL_DIRECTORY, access_checks())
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


def slot(pvid, journal):
    return journal.checked(journal.path / f"{_key(pvid)}.json")


def current(release, journal):
    return slot(release.pvid, journal)


def slots(row, journal):
    """The primary slot, then the mirror slot of a two-disk attempt row."""
    second = row.get("second")
    keys = [row["release"]["pvid"]] + ([] if second is None else [second["pvid"]])
    return [slot(pvid, journal) for pvid in keys]


def _archive(pvid, attempt, journal):
    if str(uuid.UUID(attempt)) != attempt:
        raise ValueError("ST42 attempt identifier is invalid")
    return journal.checked(journal.path / f"{_key(pvid)}-{attempt}.json")


@contextmanager
def _open_journal(*, create=False):
    root = directory()
    check = access_checks()
    with ExitStack() as stack:
        parent = open_checked_parent(stack, root, check)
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
def locked(*pvids):
    """Hold every named disk's lock, taken in sorted PVID order."""
    with _open_journal(create=True) as journal, ExitStack() as stack:
        for pvid in sorted({pvid.lower() for pvid in pvids}):
            stack.enter_context(_disk_lock(journal, pvid))
        yield journal


@contextmanager
def _disk_lock(journal, pvid):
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
        yield
    finally:
        os.close(descriptor)


def storage_submitted(row):
    counts = row["counts"]
    posts = 0 if row.get("second") is None else 2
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
        or counts != {"PUT": 1, "POST": posts, "DELETE": 1}
        or not isinstance(group, dict)
        or group.get("second") is not None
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
    # A two-disk attempt's mirror slot holds a copy of the primary row it matches.
    held_here = previous_slot == active or active in slots(previous, journal)[1:]
    if not held_here or previous != old or disposition != old["disposition"]:
        raise ValueError("ST42 active receipt and completed result disagree")
    return old


def reserve(release, path, binding, owner, journal, second=None, *, started):
    """Write a new outstanding row; `started` sees it before the durable writes."""
    fresh = {}
    for pvid in pvids(release, second):
        active = slot(pvid, journal)
        old = prior_terminal(active, journal)
        fresh[active] = old is None
        if old is not None:
            receipt = _archive(pvid, old["attempt"], journal)
            if not receipt.exists():
                private_files.write(receipt, old, fresh=True)
            elif old != private_files.read(receipt):
                raise ValueError("ST42 archived and active receipts conflict")
    row = {
        "attempt": str(uuid.uuid4()),
        "release": asdict(release),
        "second": None if second is None else asdict(second),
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
    for active, is_fresh in fresh.items():
        private_files.write(journal.checked(active), row, fresh=is_fresh)
    return row


def lagging_mirror(row, outstanding, journal):
    """Return the two-disk mirror slot that should copy *row*, or None (ADR 0401).

    A missing mirror or one holding the same attempt lags the primary. A mirror
    holding another attempt is a conflict while this attempt is outstanding, and
    a later attempt's reservation once this one is terminal.
    """
    if row.get("second") is None:
        return None
    mirror = slots(row, journal)[1]
    try:
        held = private_files.read(mirror)
    except FileNotFoundError:
        return mirror
    if isinstance(held, dict) and held.get("attempt") == row["attempt"]:
        return mirror
    if outstanding:
        raise ValueError(
            "ST42 second-disk reservation holds another attempt; preserve both reservations"
        )
    return None


def lookup(release, attempt, journal=None):
    if journal is None:
        with _open_journal() as opened:
            return lookup(release, attempt, opened)
    path = current(release, journal)
    row = private_files.read(path)
    if not isinstance(row, dict) or row.get("attempt") != attempt:
        path = _archive(release.pvid, attempt, journal)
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
            n is not None
            and (type(n) is not int or n not in ((0, 1, 2) if m == "POST" else (0, 1)))
            for m, n in counts.items()
        )
    ):
        raise ValueError("ST42 native storage dispatch evidence is incomplete")
    return counts, dispatch["status"] == "PASS"
