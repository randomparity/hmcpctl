# ADR 0493 — Check network reply elements by location before conversion

## Status

Accepted for [#2403](https://github.com/randomparity/hmcpctl/issues/2403#issuecomment-7951979326).

## Context

Network inventory and creation callers need the complete HTTP and XML evidence to
distinguish empty replies from malformed observations. A peer resource can look just
like a field, including text and field attributes. No complete adapter reply schema
accompanies the captured network feed.

## Decision

For VirtualNetwork and ClientNetworkAdapter GET and PUT, check known elements by
namespace, parent and family before projecting rows. Reject unknown elements with
HMCError. Keep the original response and XML available together through validation.
Leave link target and identity reconciliation to #2404.

## Consequences

A new firmware field can make the observation unavailable. Verify its location with
a sanitized example before extending support. A refused creation reply may follow a
successful write. This check cannot certify success or authorize a retry.

## Considered & rejected

- Keep separate paths. verified: at c8db7a0ce, client_network.py lines 47–49 and
  94–99 flatten replies before checking completeness or uniqueness.
- Infer scalar fields from text or field attributes. verified: the
  [parent review](https://github.com/randomparity/hmcpctl/issues/2388#issuecomment-7935588385)
  found 16 false acceptances of a text-bearing VolumeGroup.
- Apply a general schema to other endpoints. judgment: this would couple unrelated
  contracts to the compatibility decision for two families.
