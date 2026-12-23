# ADR 0532 — Compare network links by destination and owner

## Status

Accepted for [#2439](https://github.com/randomparity/hmcpctl/issues/2439#issuecomment-7997832766).

## Context

A network and its switch can share a UUID. A reply can also put the member
and its parent in separate links. Misreading either case can invalidate a
PUT reply after the write has completed.

## Decision

Use the [observations](0531-network-link-facts.md) before converting the
response. Preserve explicit role assignments to qualified shorthand. Use
the remaining declarations to resolve other aliases only when unambiguous.
Compare owners by resource kind and member UUID. Pair a parent only with
the subject of its feed or entry. Keep collections separate from members.

## Consequences

Reject inconsistent replies without retrying or following a link. Agreement
within a reply cannot prove that it describes the requested resource.

## Considered & rejected

- Keep only individual checks. verified: the
  [split claim](https://github.com/randomparity/hmcpctl/issues/2425#issuecomment-7976602554)
  passed even when two owners disagreed.
- Group by UUID alone. verified: the
  [two destinations](https://github.com/randomparity/hmcpctl/issues/2425#issuecomment-7992188053)
  shared a member UUID while only one had an owner.
- Assign one owner to a placement. verified: the
  [mixed controls](https://github.com/randomparity/hmcpctl/issues/2425#issuecomment-7991109236)
  gave another member the subject's owner.
