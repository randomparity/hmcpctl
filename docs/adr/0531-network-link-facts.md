# ADR 0531 — Determine network link positions before validating UUIDs

## Status

Accepted for [#2438](https://github.com/randomparity/hmcpctl/issues/2438#issuecomment-7992975275).

## Context

The two network clients need the original reply and its link declarations
until validation finishes. An owner can qualify a member without naming its kind.

## Decision

At the private network response boundary, check each supplied link independently
after URI validation and before conversion. Determine the positions required
by the path, placement, relation and type, then check the supplied IDs.
Retain the evidence together in memory, separating representation from resource
kind and inherited context from supplied ownership.

## Consequences

An invalid link can prevent observation after a completed write. Do not retry.
An untyped alias may still need comparison with other links under #2439.

## Considered & rejected

- Recognize shorthand by a successful UUID parse. verified: the
  [qualified case](https://github.com/randomparity/hmcpctl/issues/2418#issuecomment-7971191767)
  let a malformed member escape the check.
- Validate links in each caller. judgment: splitting header and XML rules
  across four call paths makes consistent treatment harder to maintain.
