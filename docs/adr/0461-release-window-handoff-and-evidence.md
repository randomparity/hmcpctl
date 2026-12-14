# ADR 0461: Coordinate recovery and restoration in a release window

## Status

Accepted (2026-12-14), #2277, applying [ADR 0454](0454-consumer-driven-release-verification.md).

## Context

A directed boot must reach Running. The ST77 recovery witness checks that state,
the attached devices, the job receipts, the released console, the guest and the
operator's boot-server restoration. The independent release baseline starts inactive.
ST46 exercises both a fresh profile save and an overwrite under one operation ID.

## Decision

Run ST77 last. Include the attempt and fixture in the candidate authorization.
On success the operator confirms the private assignment restoration before independent
Running recovery. After clean recovery the operator preserves console events and
separately authorizes and performs inactive restoration. A second acknowledgement
permits comparison with the original baseline. No acknowledgement authorizes an
effect by the runner or waives a failed phase. Recovery follows attempted arms
even on failure, once the child has terminated.

Require the network boot assertion at the directed witness and a fresh LPAR save
assertion from ST46's creation. Keep overwritten profile evidence in the private
journal. A successful refusal test records the guard outcome, independently of
the later successful mutation. Non-attempts such as static lists of unsupported
variants belong in diagnostics. Preserve real failed, skipped and unattributed
attempts for qualification.

## Consequences

The operator must maintain custody through both handoffs. A held attempt retains
private evidence and needs human investigation. A later attempt needs fresh authority.
Offline checks prove the runner and qualifier, without making a hardware claim.

## Considered & rejected

- **Leave the release runner unchanged.** verified: before #2277 at f0bd0c705,
  the wrapper table and dispatch in `scripts/run_release_window.py` cannot supply
  the lifecycle and external results arguments.
- **Power off in the runner.** judgment: this would take a separate operator
  decision away from the party responsible for the installation.
- **Ignore power-state differences.** verified: ADR 0454 requires independent
  baselines to agree. A Running recovery and inactive restoration prove different facts.
- **Permit negative rows when another attempt passes.** verified: the
  [qualification contract](../workflow/specs/2026-12-11-hardware-history-cutover-design.md)
  rejects required and unmapped negative outcomes.
