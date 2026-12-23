"""Check network reply references before resolving them (RFC 3986 §§3–5)."""

from __future__ import annotations

import re
from ipaddress import IPv6Address
from typing import NamedTuple

import httpx

_NAME = r"a-zA-Z0-9._~!$&'()*+,;=\-"
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_PATH = re.compile(rf"[{_NAME}:@/%]*")
_SUFFIX = re.compile(rf"[{_NAME}:@/?%]*")
_AUTHORITY = re.compile(
    rf"(?:(?P<user>[{_NAME}:%]*)@)?"
    rf"(?P<host>[{_NAME}%]*|\[(?P<ip>[^\]]+)\])"
    r"(?::(?P<port>[0-9]*))?"
)


class Parts(NamedTuple):
    scheme: str
    authority: str | None
    path: str
    query: str | None
    fragment: str | None


class Reference(NamedTuple):
    raw: str
    supplied: Parts
    resolved: Parts
    inherited: int


def _valid_literal(text: str) -> bool:
    if re.fullmatch(rf"[vV][0-9a-fA-F]+\.[{_NAME}:]+", text):
        return True
    if "%" in text:
        return False
    try:
        IPv6Address(text)
    except ValueError:
        return False
    return True


def _authority(scheme: str, value: str | None) -> None:
    web = scheme.lower() in {"http", "https"}
    if value is None:
        if web:
            raise ValueError("Missing network host")
        return
    match = _AUTHORITY.fullmatch(value)
    if not match:
        raise ValueError("Invalid network authority")
    if (web or not scheme) and (not match["host"] or match["user"] is not None):
        raise ValueError("Invalid network authority")
    if match["ip"] and not _valid_literal(match["ip"]):
        raise ValueError("Invalid network host")
    if match["port"] and (web or not scheme):
        port = match["port"].lstrip("0")
        if not port or len(port) > 5 or int(port) > 65535:
            raise ValueError("Invalid network port")


def _parts(raw: str) -> Parts:
    before, hash_mark, fragment = raw.partition("#")
    path, question, query = before.partition("?")
    if not raw or _BAD_ESCAPE.search(raw):
        raise ValueError("Invalid network reference")
    if not _SUFFIX.fullmatch(query) or not _SUFFIX.fullmatch(fragment):
        raise ValueError("Invalid network reference")
    first, colon, rest = path.partition(":")
    scheme = ""
    if colon and "/" not in first:
        if not re.fullmatch("[a-zA-Z][a-zA-Z0-9.+-]*", first):
            raise ValueError("Invalid network scheme")
        scheme, path = first, rest
    authority = None
    if path.startswith("//"):
        authority, slash, rest = path[2:].partition("/")
        path = slash + rest
    _authority(scheme, authority)
    if not _PATH.fullmatch(path):
        raise ValueError("Invalid network path")
    return Parts(
        scheme,
        authority,
        path,
        query if question else None,
        fragment if hash_mark else None,
    )


def _resolve_path(path: str, directory: str) -> tuple[str, int]:
    rooted = path.startswith("/") or bool(directory)
    prefix = directory.split("/")[1:-1]
    inherited = len(prefix)
    for segment in path.removeprefix("/").split("/"):
        if segment == "..":
            if prefix:
                prefix.pop()
                inherited = min(inherited, len(prefix))
                rooted = rooted or not prefix
        elif segment != ".":
            prefix.append(segment)
    if path.endswith(("/.", "/..")) or (directory and path in {".", ".."}):
        prefix.append("")
    return ("/" if rooted else "") + "/".join(prefix), inherited


def reference(raw: str, base: httpx.URL) -> Reference:
    """Keep empty positions and count inherited segments after the leading slash."""
    supplied = _parts(raw)
    scheme = supplied.scheme or base.scheme
    authority = supplied.authority
    path, query = supplied.path, supplied.query
    directory = ""
    if not supplied.scheme and authority is None:
        authority = base.netloc.decode("ascii")
        if not path:
            path = base.path
            if query is None and base.query:
                query = base.query.decode("ascii")
            inherited = len(path.removeprefix("/").split("/"))
            resolved = Parts(scheme, authority, path, query, supplied.fragment)
            return Reference(raw, supplied, resolved, inherited)
        if not path.startswith("/"):
            directory = base.path or "/"
    path, inherited = _resolve_path(path, directory)
    resolved = Parts(scheme, authority, path, query, supplied.fragment)
    return Reference(raw, supplied, resolved, inherited)
