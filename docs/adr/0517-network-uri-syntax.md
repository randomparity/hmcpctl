# ADR 0517 — Check network response URI syntax before resolving paths

## Status

Accepted for [#2424](https://github.com/randomparity/hmcpctl/issues/2424#issuecomment-7972467562).

## Context

A link can contain a bad segment that disappears during resolution. A parser
can also include the link in its error. A refusal may follow a completed write.

## Decision

At the private [network response boundary](0493-network-response-structure.md),
check the original URI components before resolving path segments. Keep the
original and resolved evidence together in that call. Report a fixed error
with the request method, path and status. Do not follow links or retry.

## Consequences

An invalid reference can make a successful HTTP response unusable, including
a creation acknowledgement. Valid syntax alone establishes no resource identity.

## Considered & rejected

- Keep the presence check. verified: at `9e2cc503d`,
  `src/hmcpctl/client/_network_response.py:155–175` checks link structure
  and pagination while leaving the address syntax unchecked.
- Validate only resolved paths. verified: the
  [discarded segment cases](https://github.com/randomparity/hmcpctl/issues/2418#issuecomment-7969580682)
  reached conversion despite the invalid supplied characters.
- Put the rule in generic XML conversion. judgment: it would couple other
  endpoints to a policy for two families and require separate header handling.
