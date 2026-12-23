# Isolate the ST39 running guest checks

## Scope

The ST39 release route currently tries a dedicated PCIe assignment and a rename.
No free slot produces a skip that blocks guest verification. A rename can also
fail after the HMC applies it. Neither operation tests the resources or pending
boot order required by [ADR 0463](../../adr/0463-release-evidence-reuse.md).
Issue #2387 keeps these exercises in the standalone diagnostic.

## Design

Keep the runner's existing bound attempt as the selector. Guard slot selection
and rename in `exercise_lpar_config`. With no selected slot the existing dedicated
case and comparison do nothing. Keep the ownership, template and reserved-name
checks, including the dedicated prefix that protects other fixtures. Suppressing a
skip after selection would still allow a write when a slot is free. A second arm
would duplicate the inactive checks and their cleanup.

The guest verdict used by preflight and release preparation describes the inactive
scratch changes and the four bounded guest writes. The standalone verdict keeps
the slot disclosure, rename and SMS activation. Separate the rename observation
from the literal boot observations so failed boot checks still block guest writes.

## Success

- A bound run with dedicated settings absent, a free slot or no spare slot
  does no dedicated inventory or profile work and never renames scratch. No dedicated or rename observations or skips appear.
- Scratch retains inactive modification, memory and processor changes, no-ops,
  refusals and pending boot checks. Confirm deletion and baseline agreement
  before increasing and restoring memory, then CPU, with active RMC.
- The existing independent receipt must match the clean candidate and its evidence.
  Preserve the 45 operations, 46 pairs and 58 assertions. The standalone route
  retains its separate slot restoration, rename round trip and SMS diagnostic.

## Failure model

- **Actors and deployments**. An authorized lab operator runs ST39 on the selected
  HMC. Developers and CI exercise sanitized offline transports.
- **Invariants and assets at stake**. Protect unrelated slots, profiles and guests.
  Failed scratch checks block guest writes. Missing active RMC, incomplete restoration
  or missing or mismatched recovery evidence cannot earn release credit.
- **Accepted failure classes**. A standalone diagnostic may skip unavailable
  dedicated hardware. Its observations cannot qualify a running guest attempt.
- **Covered elsewhere**. The current authorization and recovery procedure remains
  in force. Custody and eligibility belong to #2347 and #2348. Hardware verification
  stays paused under #2279 through #2344.

## Trust boundaries

No boundary is added or widened. The operator approves the release window's
mutation list and bound fixture. The existing runner verifies the digest and
refuses drift before writes. Treat hardware replies as fallible. Preserve ownership
checks, independent readbacks and private journals for manual reconciliation.
Custody of artifacts against tampering remains outside this change under #2347.

## Validation

Exercise both routes offline, including refusal, teardown, RMC and restoration
failures. Check the preflight and release boundary, recorded operations and
independent receipts through the existing matrix qualification test.

## Global Constraints

Python 3.11 or newer with locked project dependencies. Hosted CI covers Ubuntu
amd64 on Python 3.11–3.15. Use exact names and literal observation sites. Keep
the existing selectors, authorization, recovery and release contracts.
