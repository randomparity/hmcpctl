# ADR 0463 — Reuse complete hardware groups at the release commit

## Status

Accepted by the maintainer on 2026-12-20 for #2340. This decision extends
[ADR 0454](0454-consumer-driven-release-verification.md) and preserves the handoffs in
[ADR 0461](0461-release-window-handoff-and-evidence.md). The current
[release procedure](../development.md) and [runbook](../live-testing.md) govern until
#2344 demonstrates the implemented procedure. This decision grants no operational authority.

## Context

A late boot-service outage stopped the window before final comparison and export.
The [audit](https://github.com/randomparity/hmcpctl/issues/2339#issuecomment-7889981527)
found that all twelve repeated successful groups crossed commits. Same-commit reuse
would have saved none of those runs. Five recovery checks failed to clear in 28 attempts.
The first opportunities are portable tests and fewer unrelated writes.

## Decision

Keep the 45 operations and their required hardware scenarios and assertions. Finish
packaged changes before freezing a clean candidate. The annotated tag must resolve to
the full tested SHA. Even a documentation-only change to that candidate requires fresh
evidence and approval for the new SHA.

After an interruption, assess each complete group against the **full** plan before
selecting work. Retain it only when its original records establish all of the following.

- The same clean candidate, matching plan requirements and attributable inputs, with
  custody from authorization through results, recovery and comparison.
- Passing witnesses for the whole group, independent recovery and matching independent
  before and after baselines for the system, VIOS and affected resources as applicable.
  Check applied state too. Inventory alone missed unapplied network changes in ST9.
- Unchanged relevant dependencies at reuse. Recheck target identity, ownership, fixtures,
  configuration, capabilities and shared resources against the original evidence.
  A changed HMC, host or service invalidates dependent groups. Where independence is
  unproven, include the group in the work to repeat, up to the entire plan.

Preserve failures and the original status of each attempt. Apply these rules in order.

1. **Stop and reconcile** conflicting observations, possible unresolved writes, drift
   or unsafe or unknown recovery before retry. Trace the original intent and receipts,
   independently read back effects and account for protected state on the original
   target. Keep the hold if uncertainty remains. A later pass cannot resolve a conflict.
2. **Block required coverage** for a product failure until resolved and verified.
   Never select around a failed assertion. A fix that changes the candidate starts over.
3. **Hold affected work** for an unavailable dependency. Once safe and ready, repeat
   incomplete or ineligible groups under fresh authority. Missing proof cannot earn
   credit. The interrupted candidate in #2258 remains unqualified.

Obtain one explicit operator grant per attempt, renewed for a change of scope or
deployment. Bind it to the candidate, full plan, selected work, targets, protected
resources, effects, mutation limits, recovery and VIOS access. Include justified
repeats in the limits. Take a fresh baseline on a changed deployment and never
redirect recovery. Keep immediate preflight, serial execution and independent
recovery after each attempted group once the child has stopped, including on failure.

Run directed boot last. Preserve the operator's switch decision. On success verify
restoration of the original service assignment before independent Running recovery.
Then preserve console events and require separate operator authority and action to
restore inactive state before baseline comparison. Equivalent verified records may
replace typed acknowledgements. They grant no authority and waive no checks.

Retirement of a service leaves an unknown assignment unverified. A new isolated
attempt may proceed with that historical hold intact only if records prove no switch
acceptance and no directed intent, unchanged protected state, uninterrupted custody,
first-use eligibility and isolation from the old service. Verify the replacement's
starting assignment, directed boot capability and restore path before use. A timeout
alone settles none of these questions. Reconcile possible effects first.

## Consequences

The [group map and acceptance checks](../workflow/specs/2026-12-20-release-evidence-reuse-design.md)
govern the reduction. Rechecking provenance and dependencies costs time. Only complete
coverage can qualify, even if one group remains. #2279 stays paused through #2344.

## Considered & rejected

- **Leave the procedure unchanged.** `verified:` The audit's Interruption and
  Qualification rows show that the runner can stop before comparison and export.
  The qualifier accepts separate matrices but cannot establish common custody or
  baseline agreement on its own.
- **Repeat the entire window after each interruption.** `judgment:` Repeating
  independently proven work exposes protected resources to unnecessary changes.
- **Carry evidence across a documentation edit.** `verified:` ADR 0454 requires
  the hardware-tested commit even for documentation changes.
- **Trust passing rows alone.** `verified:` The
  [storage arm](https://github.com/randomparity/hmcpctl/issues/2258#issuecomment-7844650367)
  reported 83 passes before independent recovery rejected the ST42 report.
