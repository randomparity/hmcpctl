# ADR 0537 — Keep ST9 label inspections independent

## Status

Accepted for [#2451](https://github.com/randomparity/hmcpctl/issues/2451).

## Context

The ST9 producer checks labels under [ADR 0519](0519-st9-label-writes.md).
A failed group read can leave a readable port change in a private result.

## Decision

Validate ownership per observation stage. Compare usable port, membership and name
listings separately. Preserve saved differences for inspection when current state
is disputed. Add only the canonical, locally generated group name and resource
listing to the read-only command guard.

## Consequences

An operator can see inspection targets even on exit 2. Recovery needs a current
group name listing to compare with the saved observations.

## Considered & rejected

- **Keep only complete snapshots.** verified: [The #2436 review](https://github.com/randomparity/hmcpctl/issues/2436#issuecomment-8001946895)
  reproduced a missing port identifier when the final group read failed.
- **Admit a general group command prefix.** judgment: Matching one generated
  listing keeps the permitted operation explicit.
