# REST client TLS ownership

## Outcome

Issue #2218 extracts context selection, certificate trust and pinning, and pin error
classification from the REST client. The split follows #2189. The warning owner documented
by #2185 and the stable facade governed by ADR 0118 retain their existing contracts.

## Design

Move the trust-source selection, CA context, pin context, and exception-chain walk from
`client/core.py` to `client/_tls.py`. This creates a single owner for the ordinary client and
the existing ST42 source and bound-context consumers. Preserve the selected trust tuple and
the distinction between ordinary httpx delegation and a context built from ST42's captured
inputs. Disabled verification returns false. With verification enabled, precedence is the
explicit CA bundle, fingerprint, SSL_CERT_FILE, SSL_CERT_DIR, OS store when enabled, then
the httpx default. Migrate the two script imports directly.

Retain both warning definitions, emission, source attribution, and disabled-verification
audit in `client/core.py`. This preserves warning identity and caller location. The existing
REST client methods continue to create, use, and close HTTP clients. Their exception handlers
retain the domain error, request context, and fallback decisions. Pin audit stays with the
handshake check. See [ADR 0451](../../adr/0451-rest-client-tls-ownership.md).

## Global constraints

Python >=3.11. Preserve the six-name ADR 0118 facade and HMCClient method signatures.
Verification uses synthetic fixtures and loopback TLS only. No HMC contact.

## Failure model

- Actors and deployments include library consumers, app operators, and the ST42 live runner
  and recovery paths that consume the same trust helpers.
- Invariants include trust precedence, exact selected ST42 trust inputs, disabled verification
  warning and audit behavior, and refusal before HTTP request delivery on a pin mismatch.
  Trust acceptance on a matching pin emits the same host and fingerprint audit fields.
- Accepted failure classes include configured CA load failure and ordinary HTTP transport
  failure. The existing caller-visible exceptions, causes, and remedies remain observable.
- TLS defaults and policy changes belong to #2180, warning documentation to #2185, and storage
  decomposition to the separate #2189 slice.

## Threat model

- Boundaries are operator-supplied TLS settings and CA paths, a peer certificate crossing the
  TLS handshake, and TLS failure evidence reaching HTTP callers and operators. The extraction
  adds a module boundary inside the process and preserves the existing trust boundaries.
- Actors include the local configuration owner and an untrusted TLS peer on the HMC connection.
- Explicit CA and pin retain their precedence. Pinning compares the leaf digest during the
  handshake before HTTP writes. A match audits the digest and host. A mismatch maps to
  `HMCTLSFingerprintError` and retains the existing no-fallback behavior.
- The configured behavior for disabled verification and the 1.0 default transition remain
  governed by [ADR 0224](../../adr/0224-cert-fingerprint-and-verify-ssl-default-migration.md) and #2180.

## Verification

Reuse the client and offline ST42 tests for trust selection, CA and environment paths,
transport errors, and refusal without legacy port fallback. Add a bound-default ST42 case
with a changed environment after trust capture. Exercise the real client against a loopback
TLS peer and assert request delivery and audit on a matching pin. On mismatch, await the
peer's conclusion and require typed refusal, zero decrypted application bytes, and no
success audit. Compare `HMCClient` signatures against the base and verify facade identity,
warning category, owner and caller location.
