# ADR 0535 — Use one link decision for network owner comparisons

## Status

Accepted for [#2449](https://github.com/randomparity/hmcpctl/issues/2449#issuecomment-8004392965).

## Context

A relative link may identify a switch when its UUID also names an adapter.
The two resources have different parents. A refusal can follow a completed PUT.

## Decision

Keep role resolution in [link agreement](0532-network-link-agreement.md).
Supply field evidence for unresolved references there. Carry its decisions
to the private comparison of request scope, returned owners and switch
descriptions. Check the entire response before converting rows.

## Consequences

A contradiction invalidates the reply. Missing evidence stays absent.
Neither outcome authorizes a retry.

## Considered & rejected

- Keep only link agreement. verified: at `02fa86394`, the call in
  `_network_response.py` line 340 supplies links and family alone.
- Reconstruct roles from member IDs. verified: the
  [shared UUID example](https://github.com/randomparity/hmcpctl/issues/2419#issuecomment-8001768636)
  assigns a switch link to the partition under that rule.
- Move request checks into the four callers. judgment: maintaining the
  same comparisons at four sites would make sparse replies harder to reason about.
