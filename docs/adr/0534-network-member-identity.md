# ADR 0534 — Reconcile network members before projecting rows

## Status

Accepted for [#2448](https://github.com/randomparity/hmcpctl/issues/2448#issuecomment-8002410743).

## Context

A network inventory can repeat a member. A PUT may supply an ID only in a
header, and its response may be unusable after the change took effect.

## Decision

Extend the [network reply check](0493-network-response-structure.md).
Compare entry fields and typed subject links per member. Reject duplicate
inventory keys and repeated location fields. A member header must match
a unique GET member or agree with supplied PUT identity. Compare by
[validated key](0469-resource-uuid-ownership.md) before converting rows.

## Consequences

A conflicting claim invalidates the whole reply. A missing ID in a sparse
acknowledgement proves no outcome. Neither case authorizes a retry.

## Considered & rejected

- Keep link agreement alone. verified: at `2729373c2`, `_network_links.py`
  lines 298–324 take typed links and family, with no entry fields.
- Check projected rows. verified: `xmlutil.py` lines 347–365 at that commit
  select one SELF link and omit edit and alternate links.
- Add checks at each client method. judgment: four places would have to
  maintain the same distinction between absent, repeated and conflicting IDs.
