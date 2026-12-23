# ADR 0540 — Return network creation evidence with its PUT

## Status

Accepted for [#2450](https://github.com/randomparity/hmcpctl/issues/2450#issuecomment-8007430179).

## Context

A reply may supply a member UUID only in a location header. Two writes
on one client can finish in either order.

## Decision

Return the optional row and original member UUID together from each
private network creation call. Select the spelling from this response
after [member](0534-network-member-identity.md) and
[owner](0535-network-owner-agreement.md) checks. Keep the public methods
as callers that return only the row or `None`.

## Consequences

The result needs no shared state. A missing UUID leaves the identity
unknown. A refusal can follow a completed write and cannot justify retry.

## Considered & rejected

- Keep just the row. verified: at `ed70ad0ae` the final comprehension in
  `_network_response.rows` projects zero rows for zero entry pairs.
- Save the latest UUID on the client. judgment: the next completion could
  replace it before the first caller uses it.
- Pass a callback for each write. judgment: a second delivery mechanism
  complicates the lifetime of evidence that belongs with the return value.
