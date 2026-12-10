# 0451: Isolate REST client TLS trust handling

## Status

Accepted

## Context

The REST client and the ST42 runner share certificate trust selection. Selection, context
construction, pin acceptance, and pin classification evolve together under issue #2218.

## Decision

Keep those responsibilities in `hmcpctl.client._tls`. The ST42 caller can build verification
from the source it captured. The ordinary client keeps its existing httpx delegation.
`hmcpctl.client.core` owns warning classes and emission, the HTTP session, and request errors.

## Consequences

The shared trust logic has one owner. The existing consumer entry points and documented
warning import retain their behavior. TLS policy continues to follow ADRs 0222–0224.

## Considered & rejected

- **Keep trust helpers in core.** judgment: The policy remains mixed with session management
  and the ST42 caller still imports the larger owner.
- **Extract pinning alone.** judgment: Context choice and pin failure classification remain
  split across the client and trust owner.
