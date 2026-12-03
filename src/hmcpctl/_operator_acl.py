"""Effective access metadata on open files used by the live credential loader."""

from __future__ import annotations

import ctypes
import errno
import struct
import sys
from collections import Counter
from functools import cache
from pathlib import Path

# Darwin sys/acl.h uses the same bit for file data and directory entries.
_READ_DATA = 1 << 1
_SEARCH = 1 << 3
_READ_METADATA = sum(1 << bit for bit in (7, 9, 11, 20))
_LOCAL_POSIX = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "tmpfs", "overlay"}


@cache
def _darwin():
    lib = ctypes.CDLL(None, use_errno=True)
    pointer = ctypes.c_void_p
    integer = ctypes.c_int
    output = ctypes.POINTER
    signatures = {
        "fgetattrlist": (
            integer,
            [integer, pointer, pointer, ctypes.c_size_t, ctypes.c_ulong],
        ),
        "acl_get_fd_np": (pointer, [integer, integer]),
        "acl_free": (integer, [pointer]),
        "acl_get_entry": (integer, [pointer, integer, output(pointer)]),
        "acl_get_tag_type": (integer, [pointer, output(integer)]),
        "acl_get_flagset_np": (integer, [pointer, output(pointer)]),
        "acl_get_flag_np": (integer, [pointer, integer]),
        "acl_get_permset_mask_np": (integer, [pointer, output(ctypes.c_uint64)]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(lib, name)
        function.restype = result
        function.argtypes = arguments
    return lib


def _checked(result: int) -> int:
    if result < 0:
        raise OSError(ctypes.get_errno(), "cannot inspect live file access")
    return result


def _allow_rights(lib, entry) -> int:
    tag = ctypes.c_int()
    _checked(lib.acl_get_tag_type(entry, ctypes.byref(tag)))
    if tag.value == 2:  # ACL_EXTENDED_DENY
        return 0
    if tag.value != 1:
        raise ValueError("unknown access control entry")
    flags = ctypes.c_void_p()
    _checked(lib.acl_get_flagset_np(entry, ctypes.byref(flags)))
    if _checked(lib.acl_get_flag_np(flags, 1 << 8)):  # ACL_ENTRY_ONLY_INHERIT
        return 0
    rights = ctypes.c_uint64()
    _checked(lib.acl_get_permset_mask_np(entry, ctypes.byref(rights)))
    return rights.value


def _darwin_rights(fd: int) -> int:
    lib = _darwin()
    # ATTR_VOL_INFO | ATTR_VOL_MOUNTFLAGS over this same open object.
    request = struct.pack("=HH5I", 5, 0, 0, 0x80004000, 0, 0, 0)
    reply = (ctypes.c_uint32 * 2)()
    _checked(lib.fgetattrlist(fd, request, reply, ctypes.sizeof(reply), 0))
    if reply[0] != 8 or not reply[1] & 0x1000 or reply[1] & 0x00200000:
        raise ValueError("live file requires local ownership enforcement")
    acl = lib.acl_get_fd_np(fd, 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        if ctypes.get_errno() == errno.ENOENT:
            return 0
        raise OSError(ctypes.get_errno(), "cannot inspect live file ACL")
    try:
        entry = ctypes.c_void_p()
        rights = 0
        for index in range(129):  # Darwin ACL_MAX_ENTRIES = 128.
            if lib.acl_get_entry(acl, index, ctypes.byref(entry)) < 0:
                if ctypes.get_errno() == errno.EINVAL:
                    return rights
                raise OSError(ctypes.get_errno(), "cannot inspect live file ACL entry")
            rights |= _allow_rights(lib, entry)
        raise ValueError("unbounded live file ACL")
    finally:
        lib.acl_free(acl)


def _linux_mounts() -> dict[bytes, tuple[bytes, bytes, bytes]]:
    with Path("/proc/self/mountinfo").open("rb") as stream:
        data = stream.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise ValueError("unbounded Linux mount table")
    mounts = {}
    for line in data.splitlines():
        before, separator, after = line.partition(b" - ")
        fields = before.split()
        kinds = after.split()
        if not separator or len(fields) < 6 or not kinds:
            raise ValueError("cannot interpret Linux mount metadata")
        mounts[fields[0]] = (kinds[0], fields[2], fields[3])
    return mounts


def _linux_mount(fd: int) -> bytes:
    try:
        with Path(f"/proc/self/fdinfo/{fd}").open("rb") as stream:
            lines = stream.read(4096).splitlines()
    except OSError:
        raise ValueError("cannot establish Linux mount identity") from None
    return next(
        (line.split()[-1] for line in lines if line.startswith(b"mnt_id:")), b""
    )


def parent_can_protect(fd: int) -> bool:
    """A visible subtree or peer mount can expose the inode beyond the chosen directory."""
    if sys.platform == "linux":
        mounts = _linux_mounts()
        mount = mounts.get(_linux_mount(fd))
        if mount is None:
            return False
        _, device, root = mount
        aliases = Counter(item[1] for item in mounts.values())
        return root == b"/" and aliases[device] == 1
    return True


def access_checks():
    """Return a per-read checker for supported local access-control semantics."""
    if sys.platform == "darwin":

        def check(fd: int, directory: bool) -> bool:
            rights = _darwin_rights(fd)
            if rights & ~(_READ_DATA | _SEARCH | _READ_METADATA):
                raise ValueError("live file has an unsafe ACL grant")
            return bool(rights & (_SEARCH if directory else _READ_DATA))

        return check
    if sys.platform == "linux":
        mounts = _linux_mounts()

        def check(fd: int, directory: bool) -> bool:
            mount = mounts.get(_linux_mount(fd))
            if mount is None or mount[0].decode("ascii") not in _LOCAL_POSIX:
                raise ValueError("live file requires local POSIX access controls")
            # The POSIX ACL mask is reflected in the group bits from fstat().
            return False

        return check
    raise ValueError("cannot establish live file access on this platform")
