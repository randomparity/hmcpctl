"""Read live configuration beneath checked directory descriptors."""

from __future__ import annotations

import errno
import os
import stat
import sys
from collections import deque
from contextlib import ExitStack
from pathlib import Path

from ._operator_acl import access_checks


class MissingOperatorFile(FileNotFoundError):
    """The file or its ordinary parent was absent under a checked directory."""


def _controlled(info: os.stat_result, *, directory: bool) -> None:
    sticky = directory and info.st_mode & stat.S_ISVTX
    if info.st_uid not in (0, os.geteuid()) or (info.st_mode & 0o022 and not sticky):
        raise ValueError("live input is writable by another account")


def _directory(stack, path, parent, check):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    _controlled(info, directory=True)
    check(fd, True)
    return fd


def read_checked_link_target(parent, name, check):
    """Read a trusted symlink relative to an open, checked directory."""
    original = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISLNK(original.st_mode) or original.st_uid not in (0, os.geteuid()):
        raise ValueError("untrusted live directory link")
    # Both flags open the link object itself, including its mount identity.
    flags = (
        os.O_SYMLINK | os.O_NONBLOCK
        if sys.platform == "darwin"
        else os.O_PATH | os.O_NOFOLLOW
    )
    fd = os.open(name, flags, dir_fd=parent)
    try:
        if not os.path.samestat(original, os.fstat(fd)):
            raise ValueError("live directory link changed")
        check(fd, False)
    finally:
        os.close(fd)
    target = Path(os.readlink(name, dir_fd=parent))
    after = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (
        not os.path.samestat(original, after)
        or original.st_ctime_ns != after.st_ctime_ns
    ):
        raise ValueError("live directory link changed")
    return target


def open_checked_parent(stack, path: Path, check):
    """Open the checked parent of an absolute file path, owned by the exit stack."""
    root = _directory(stack, "/", None, check)
    chain = [root]
    pending = deque((part, False) for part in path.parent.parts[1:])
    links = 0
    for _ in range(256):
        if not pending:
            return chain[-1]
        name, required = pending.popleft()
        if name == "..":
            if len(chain) > 1:
                chain.pop()
            continue
        parent = chain[-1]
        try:
            child = _directory(stack, name, parent, check)
        except FileNotFoundError:
            if required:
                raise ValueError("unresolved live directory link") from None
            raise MissingOperatorFile from None
        except OSError as error:
            if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            links += 1
            if links > 40:
                raise ValueError("too many live directory links") from None
            target = read_checked_link_target(parent, name, check)
            if target.is_absolute():
                chain = [root]
            parts = target.parts[1:] if target.is_absolute() else target.parts
            pending.extendleft((part, True) for part in reversed(parts))
        else:
            chain.append(child)
    raise ValueError("live file directory chain exceeds the traversal limit")


def read_operator_bytes(path: Path, *, limit: int) -> tuple[bytes, bool]:
    """Return checked bytes and whether the opened file itself restricts readership."""
    check = access_checks()
    path = path.absolute()
    with ExitStack() as stack:
        parent = open_checked_parent(stack, path, check)
        if os.fstat(parent).st_mode & 0o022:
            raise ValueError(
                "live file requires an operator-controlled immediate directory"
            )
        try:
            leaf = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            raise MissingOperatorFile from None
        if not stat.S_ISREG(leaf.st_mode):
            raise ValueError("live input must be a regular file")
        _controlled(leaf, directory=False)
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(leaf, info):
            raise ValueError("live input changed during lookup")
        _controlled(info, directory=False)
        read_grant = check(fd, False)
        if info.st_size > limit:
            raise ValueError("live input exceeds the size limit")
        raw = stream.read(limit + 1)
        if len(raw) > limit or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
            raise ValueError("live input exceeds the limit or changed during the read")
        return raw, not info.st_mode & 0o044 and not read_grant
