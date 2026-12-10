"""TLS trust selection and certificate pinning for REST clients."""

from __future__ import annotations

import hashlib
import os
import ssl

import httpx
import truststore

from hmcpctl.audit import records as audit
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError


def _colon_hex(digest: str) -> str:
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2)).upper()


class _FingerprintMismatch(ssl.SSLCertVerificationError):
    """Raised inside the TLS handshake; carries the digest the peer presented."""

    def __init__(self, presented: str) -> None:
        super().__init__(
            f"certificate fingerprint {presented} is not the configured one"
        )
        self.presented = presented


def _ca_bundle_ssl_context(ca_bundle: str) -> ssl.SSLContext:
    """A verifying context that trusts only the PEM file at *ca_bundle* (ADR 0223)."""
    try:
        return ssl.create_default_context(cafile=ca_bundle)
    except (
        OSError,
        ValueError,
    ) as exc:  # missing/unreadable/directory/bad PEM; NUL in path
        raise HMCError(
            f"HMC_CA_BUNDLE could not be loaded from {ca_bundle!r} "
            f"({type(exc).__name__}: {exc}). Set HMC_CA_BUNDLE (or --ca-bundle) to "
            "a readable PEM file holding the CA certificate(s) for the HMC."
        ) from exc


def _fingerprint_ssl_context(expected: str, host: str) -> ssl.SSLContext:
    """A context that trusts exactly the leaf certificate whose SHA-256 is *expected*.

    The comparison runs in ``do_handshake``, before httpx can write a request byte,
    so a mismatch never sends the logon credentials. It holds only for TLS objects
    created through ``wrap_bio``, which is how anyio (httpx's async backend) wraps
    every connection. The context must be a plain ``ssl.SSLContext``: anyio wraps
    synchronously only for that exact type.
    """
    wanted = expected.replace(":", "").lower()

    class _PinnedSSLObject(ssl.SSLObject):
        def do_handshake(self) -> None:
            super().do_handshake()
            der = self.getpeercert(binary_form=True) or b""
            presented = hashlib.sha256(der).hexdigest()
            if presented != wanted:
                raise _FingerprintMismatch(_colon_hex(presented))
            audit.record_tls_fingerprint_verified(
                host=host, fingerprint=_colon_hex(presented)
            )

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    # The digest replaces chain, hostname and validity checks (ADR 0224).
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.sslobject_class = _PinnedSSLObject
    return context


def fingerprint_mismatch(exc: BaseException) -> _FingerprintMismatch | None:
    """The pin failure behind an httpx transport error, through its cause chain."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, _FingerprintMismatch):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def trust_source(config: HMCConfig) -> tuple[str, str]:
    """Select the source actually controlling this client's TLS verification."""
    if not config.verify_ssl:
        return "disabled", ""
    if config.ca_bundle:
        return "bundle", config.ca_bundle
    if config.cert_fingerprint:
        return "pin", config.cert_fingerprint
    if value := os.environ.get("SSL_CERT_FILE"):
        return "file", value
    if value := os.environ.get("SSL_CERT_DIR"):
        return "directories", value
    return ("system" if config.trust_system_store else "default"), ""


def verification(
    host: str, source: tuple[str, str], *, bind_environment: bool = False
) -> bool | ssl.SSLContext:
    kind, value = source
    if kind == "bundle":
        return _ca_bundle_ssl_context(value)
    if kind == "pin":
        return _fingerprint_ssl_context(value, host)
    if kind == "system":
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if not bind_environment or kind == "disabled":
        return kind != "disabled"
    if kind == "file":
        return ssl.create_default_context(cafile=value)
    if kind == "directories":
        return ssl.create_default_context(capath=value)
    return httpx.create_ssl_context(trust_env=False)
