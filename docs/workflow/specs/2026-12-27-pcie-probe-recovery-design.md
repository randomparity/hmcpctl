# Recover a retained PCIe probe (#2605)

## Problem

The dedicated arm can keep its create-time probe before it creates the main
partition. Recovery can then report CLEAN if the slot inventory reads unowned.

## Scope

Keep the existing owners. The dedicated arm supplies the same `-createtime`
name to creation and recovery. Derive it from the recorded fixture name so
older files need no new field. A separate saved name would duplicate that rule.
After slot inventory succeeds, PCIe recovery checks both names independently
using the existing description, ownership stamp and state reads. For a marked
probe, select its exact profile as the arm does, even without a main baseline.
Keep the main profile drift check separate. Document this in the operator guide.

### Failure model

- **Actors and deployments** — local operator checking a private run against its HMC.
- **Invariants and assets** — read only. A name cannot establish ownership.
- **Accepted failures** — the inventory may lag or change between reads.
  This check reports observations and the operator rechecks before acting.
- **Covered elsewhere** — in-run cleanup #2598 and hardware validation #2279.

### Threat model

- **Boundaries** — none added. Existing result inputs, HMC replies and
  printed remedies extend to the probe.
- **Actors** — trust the operator and the selected run file. Another operator
  could reuse the name. HMC replies may be malformed.
- **Controls** — retain file checks, the read allowlist, marker comparison,
  exact slot parsing and quoted commands. Report failed reads locally.
- **Out of scope** — deliberate marker forgery by an HMC administrator.
  Recovery relies on that system's account of ownership.

## Success

1. For a complete readable run, a marked probe gives exit 1. Show its name,
   state and whether the profile lists the selected slot. Explain how to
   clear the slot if listed before deleting the inactive partition.
2. A foreign marker gives no claim or probe cleanup advice. With no other
   residue, absent or foreign partitions leave a complete run clean (exit 0).
3. Unreadable replies give exit 2 while retaining confirmed findings,
   including when one partition is unreadable and the other survives.

## Validation

In `tests/scripts/test_live_test_recovery.py`, use the offline CLI and
the existing result format. Run both focused checks with
`uv run --no-sync pytest --no-cov tests/scripts/test_live_test_recovery.py`.

- Mode: focused-test. For 1–2, vary probe marker, state and profile membership.
  Include a foreign probe named as slot owner and padded system and profile settings.
  Before the fix the second name goes unchecked and a retained probe exits 0.
- Mode: focused-test. For 3, fail description, state and profile reads.
  Before the fix a failed probe read escapes detection or its finding is lost.
- Mode: task-test-not-applicable. Compare the guide with those reports by hand.
  It gives advice in prose with no machine-readable output contract.
