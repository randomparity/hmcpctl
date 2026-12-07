"""Serialize publication of the two private ST42 outputs with their owners."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import evidence, private_files, st42_reservation

_MARKERS = ".hmcpctl-st42-owners"


@contextmanager
def _directory_lock(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield descriptor
    finally:
        os.close(descriptor)


def _owner(path):
    # The filesystem resolves the leaf spelling using its own case/normalization
    # rules, including after an observations file is omitted or replaced.
    return path.parent / _MARKERS / path.name


def _marker_directory(parent, *, create=False):
    directory = parent / _MARKERS
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise ValueError("ST42 output marker directory must be private and owned")
    return directory


def _outside_marker_directory(path):
    for ancestor in (path, *path.parents):
        if ancestor.name == _MARKERS:
            raise ValueError("ST42 output ownership metadata cannot be a destination")
        reserved = ancestor.parent / _MARKERS
        try:
            if ancestor.samefile(reserved):
                raise ValueError(
                    "ST42 output ownership metadata cannot be a destination"
                )
        except FileNotFoundError:
            continue


def outside_journal(path):
    journal = st42_reservation.account_journal_path()
    root = evidence._physical_destination(journal.parent) / journal.name
    physical = evidence._physical_destination(path)
    if physical.is_relative_to(root):
        raise ValueError("ST42 output cannot occupy the disk reservation directory")
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    for candidate in (physical, *physical.parents):
        try:
            if os.path.samestat(candidate.stat(), info):
                raise ValueError(
                    "ST42 output cannot occupy the disk reservation directory"
                )
        except FileNotFoundError:
            continue


def _receipt(path):
    if _marker_directory(path.parent) is None:
        return None
    try:
        row = private_files.read(_owner(path))
    except FileNotFoundError:
        return None
    if (
        not isinstance(row, dict)
        or set(row) != {"owner", "result", "observations", "disabled"}
        or not isinstance(row["owner"], str)
        or not isinstance(row["result"], str)
        or not isinstance(row["observations"], str)
        or type(row["disabled"]) is not bool
    ):
        raise ValueError(f"Malformed ST42 ownership marker for {path}")
    if str(uuid.UUID(row["owner"])) != row["owner"]:
        raise ValueError(f"Invalid ST42 ownership token for {path}")
    return row


@contextmanager
def publish(path, token=None):
    """Yield the admitted path while holding its parent lock through publication."""
    path = Path(path)
    parent = evidence._physical_destination(path.parent)
    leaf = parent / path.name
    with _directory_lock(parent):
        outside_journal(leaf)
        _outside_marker_directory(leaf)
        if token is not None and leaf.is_symlink():
            raise ValueError("ST42 output safety requires a non-symlink destination")
        owner = _receipt(leaf)
        if owner is not None:
            if (
                not isinstance(owner, dict)
                or token is None
                or owner.get("owner") != token
            ):
                raise ValueError(f"Preserve ST42-owned output {leaf}")
        elif token is not None:
            raise ValueError(f"Missing ST42 output ownership receipt for {leaf}")
        yield leaf


def disabled_claim(path):
    sidecar = evidence.observations_path(str(path))
    row = _receipt(path)
    return bool(
        row
        and row["disabled"]
        and row["result"] == str(path)
        and row["observations"] == str(sidecar)
        and _receipt(sidecar) == row
    )


def claim(paths, *, disabled=False):
    result, observations = (Path(path) for path, _ in paths)
    if result.parent != observations.parent or result == observations:
        raise ValueError("ST42 requires two distinct outputs in one private directory")
    token = str(uuid.uuid4())
    receipt = {
        "owner": token,
        "result": str(result),
        "observations": str(observations),
        "disabled": disabled,
    }
    with _directory_lock(result.parent) as parent_fd:
        for path in (result, observations):
            outside_journal(path)
            _outside_marker_directory(path)
            private_files.private_path(path, fresh=True)
        marker_dir = _marker_directory(result.parent, create=True)
        entries = [
            (path, value)
            for output, content in paths
            for path, value in ((_owner(output), receipt), (output, content))
        ]
        written = []
        try:
            for path, value in entries:
                with os.fdopen(
                    os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
                ) as stream:
                    written.append((path, os.fstat(stream.fileno())))
                    stream.write(json.dumps(value).encode())
                    stream.flush()
                    os.fsync(stream.fileno())
            # Once the fresh file exists, samefile can identify conventional
            # names on the actual volume, even for an alternate case spelling.
            from . import st42_history

            if st42_history.conventional(result) in st42_history.LEGACY:
                raise ValueError(
                    "ST42 results cannot use a different arm's conventional name"
                )
            with _directory_lock(marker_dir) as marker_fd:
                os.fsync(marker_fd)
            os.fsync(parent_fd)
        except BaseException:
            for path, original in reversed(written):
                if os.path.lexists(path) and os.path.samestat(original, path.lstat()):
                    path.unlink()
            os.fsync(parent_fd)
            raise
    return token
