"""Decode observed HMC responses without letting error text hide HTTP status."""

from __future__ import annotations

import codecs
import re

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


def _transport_codec(value: str) -> str:
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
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
    if len(headers) != 1 or "," in headers[0]:
        raise ValueError("Ambiguous response Content-Type")
    charset = None
    for parameter in headers[0].split(";")[1:]:
        name, _, value = parameter.partition("=")
        name = name.strip().casefold()
        if not re.fullmatch(r"[a-z0-9_.-]+", name):
            raise ValueError("Invalid Content-Type parameter")
        if name != "charset":
            continue
        if charset is not None:
            raise ValueError("Ambiguous response charset")
        charset = _transport_codec(value.strip())
    return charset


def _encoding(response: httpx.Response) -> str | None:
    if response.content.startswith(_BOMS):
        return _acknowledgement_encoding(response)
    return _http_charset(response)


def observed_payload(response: httpx.Response, path: str) -> bytes | str:
    """Leave the XML or JSON parser in charge when the transport is silent."""
    try:
        encoding = _encoding(response)
        if encoding is None:
            return response.content
        return response.content.decode(encoding)
    except (LookupError, ValueError) as error:
        raise HMCError(
            f"Invalid encoding for GET {path}", response.status_code
        ) from error


def observed_text(response: httpx.Response, path: str) -> str:
    try:
        return response.content.decode(_encoding(response) or "utf-8")
    except (LookupError, ValueError) as error:
        raise HMCError(
            f"Invalid encoding for GET {path}", response.status_code
        ) from error


def diagnostic(response: httpx.Response) -> str | None:
    """Never truncate a credential-bearing body before HMCError sanitizes it."""
    if len(response.content) > _MAX_SANITIZED_CHARS:
        return None
    try:
        return response.content.decode(_encoding(response) or "utf-8")
    except (LookupError, ValueError):
        return None
