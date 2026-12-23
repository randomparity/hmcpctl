# ADR 0519 — Check ST9 label ownership before both exercises

## Status

Accepted for #2427 as part of the #2393 execution and recovery split.

## Context

The absent-port probe is itself a set request. A group rename or removal addresses
a label by name alone. A successful call cannot show who owned the port or group.

## Decision

Require a common baseline and verify the expected change against both inventories
and the serving identities before proceeding. Share private inventory validation
with the independent recovery work in #2428. Keep label dispatch in the ST9 arm.
An unconfirmed write ends the sequence with local inspection guidance.

## Consequences

Additional reads extend the integration run. Unfamiliar rows can prevent both
exercises. A disputed write can require manual intervention. Separate reads and
writes leave a race with concurrent administration under [ADR 0105](0105-explicit-vios-fc-label-administration.md).

## Considered & rejected

- **Keep separate baselines.** verified: At `12d83fff2`,
  `scripts/live_test/arms/network.py:2035–2036` runs the port sequence before
  checking for group collisions.
- **Undo an unexpected probe success.** judgment: A second change on an
  unverified port could remove someone else's label.
- **Validate recovery independently with a second parser.** judgment: Two
  definitions of complete membership would be harder to keep aligned.
