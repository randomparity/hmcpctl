"""Serialize publication of the two private ST42 outputs with their owners."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import evidence, private_files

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


def _receipt(path):
    if _marker_directory(path.parent) is None:
        return None
    try:
        return private_files.read(_owner(path))
    except FileNotFoundError:
        return None


@contextmanager
def publish(path, token=None):
    """Yield the admitted path while holding its parent lock through publication."""
    path = Path(path)
    parent = evidence._physical_destination(path.parent)
    leaf = parent / path.name
    with _directory_lock(parent):
        _outside_marker_directory(leaf)
        if leaf.is_symlink():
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
    row = _receipt(path)
    return (
        isinstance(row, dict)
        and row.get("disabled") is True
        and row.get("result") == str(path)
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
