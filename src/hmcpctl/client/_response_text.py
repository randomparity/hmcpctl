"""Decode observed HMC responses without letting error text hide HTTP status."""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterator

import httpx

from hmcpctl.client.client_storage import _acknowledgement_encoding
from hmcpctl.errors import _MAX_SANITIZED_CHARS, HMCError

_BOMS = (
    codecs.BOM_UTF8,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
)


_TOKEN = r"[!#$%&'*+.^_\x60|~A-Za-z0-9-]+"
_MEDIA_TYPE = re.compile(rf"[ \t]*{_TOKEN}/{_TOKEN}[ \t]*")
# Only the quoted-pair arm can consume a backslash. A literal quote closes the value.
_QUOTED = r'"(?:[^"\\\x00-\x08\x0a-\x1f\x7f]|\\[\t\x20-\x7e\x80-\xff])*+"'
_PARAMETER = re.compile(rf";[ \t]*({_TOKEN})[ \t]*=[ \t]*({_TOKEN}|{_QUOTED})[ \t]*")


def _parameters(header: str) -> Iterator[tuple[str, str]]:
    media = _MEDIA_TYPE.match(header)
    if media is None:
        raise ValueError("Invalid response media type")
    position = media.end()
    while position < len(header):
        parameter = _PARAMETER.match(header, position)
        if parameter is None:
            raise ValueError("Invalid Content-Type parameter")
        name, value = parameter.groups()
        if value.startswith('"'):
            value = re.sub(r"\\(.)", r"\1", value[1:-1])
        yield name.lower(), value
        position = parameter.end()


def _transport_codec(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        raise ValueError("Invalid response charset")
    charset = codecs.lookup(value).name
    if charset in {"unicode-escape", "raw-unicode-escape", "idna", "punycode"}:
        raise ValueError("Not a transport charset")
    return charset


def _http_charset(response: httpx.Response) -> str | None:
    """Inspect original parameters before a header parser can discard duplicates."""
    headers = response.headers.get_list("content-type")
    if not headers:
        return None
    if len(headers) != 1:
        raise ValueError("Ambiguous response Content-Type")
    charset = None
    for name, value in _parameters(headers[0]):
        if name.startswith("charset*"):
            raise ValueError("Unsupported extended charset parameter")
        if name == "charset":
            if charset is not None:
                raise ValueError("Ambiguous response charset")
            charset = _transport_codec(value)
    return charset


def _encoding(response: httpx.Response) -> str | None:
    if response.content.startswith(_BOMS):
        return _acknowledgement_encoding(response)
    return _http_charset(response)


def checked_text(value: str) -> str:
    """Reject non-scalar code points left by a codec or JSON unescaping."""
    if re.search(r"[\ud800-\udfff]", value):
        raise ValueError("Unpaired Unicode surrogate in HMC response")
    return value


def observed_payload(response: httpx.Response, path: str) -> bytes | str:
    """Leave the XML or JSON parser in charge when the transport is silent."""
    try:
        encoding = _encoding(response)
        if encoding is None:
            return response.content
        return checked_text(response.content.decode(encoding))
    except (LookupError, ValueError) as error:
        raise HMCError(
            f"Invalid encoding for GET {path}", response.status_code
        ) from error


def observed_text(response: httpx.Response, path: str) -> str:
    try:
        return checked_text(response.content.decode(_encoding(response) or "utf-8"))
    except (LookupError, ValueError) as error:
        raise HMCError(
            f"Invalid encoding for GET {path}", response.status_code
        ) from error


def observed_property(response: httpx.Response, path: str) -> str | None:
    """A quick property can be plain text or a JSON string."""
    value = observed_text(response, path).strip()
    if value.startswith('"'):
        try:
            value = checked_text(json.loads(value))
        except ValueError as error:
            raise HMCError(
                f"Invalid string for GET {path}", response.status_code
            ) from error
    return value or None


def diagnostic(response: httpx.Response) -> str | None:
    """Never truncate a credential-bearing body before HMCError sanitizes it."""
    if len(response.content) > _MAX_SANITIZED_CHARS:
        return None
    try:
        return checked_text(response.content.decode(_encoding(response) or "utf-8"))
    except (LookupError, ValueError):
        return None
