# Assign the SR-IOV logical port once in the live arm (#2482)

## Problem

The SR-IOV arm (subtask 23) assigns its logical port, verifies it, unassigns it,
assigns it again (row 27) and then cleans up. The second assignment is one more
write to undo. The [release reduction](2026-12-20-release-evidence-reuse-design.md)
lets it go only if one cycle preserves the ownership, capacity, profile and
effective-port checks ([ADR 0463](../../adr/0463-release-evidence-reuse.md)).

## Change

- `scripts/live_test/arms/sriov.py`: remove the reassignment step, its row 27
  records and its evidence field. The sequence is baseline, assign, verify,
  unassign, verify, cleanup. The baseline and cleanup functions do not change.
- The assign row (24) is now labelled `hmc_assign_sriov_logical_port (single)`.
- `scripts/live_test/recovery/sriov.py`: the row 24 label selects the form. The
  old label requires the row 27 records as before. The new label admits none.
- `docs/live-testing.md`: drop the sentence about the reassignment.

The label is needed because absence cannot identify the new form. A skipped
reassignment is a single row 27 record, so a saved file that lost it would
otherwise read as a complete new run. Every run that gets past the baseline
writes row 24, unless it is interrupted. A run that stops at the baseline has
the same rows in both forms.

`scripts/hardware_matrix.py` needs no change. It requires witnesses from rows 25
and 26 and refuses a group with a failed or skipped outcome.

## What the reassignment proves about cleanup

The assign writes only the effective port. The unassign writes only the profile.
After a passing row 26 the port is therefore still assigned and the profile reads
`none`. The reassignment finds the port assigned as asked and changes nothing, so
cleanup starts from the same state with or without it.

| Shown by row 27 | Still shown by |
|---|---|
| The port is configured after the profile unassign | Cleanup's own read before it writes (row 28). A port that is already free skips the removal, and the final reads still check both layers |
| The target partition owns the port | The same read. Another owner is a `MANUAL RECOVERY REQUIRED` failure and cleanup leaves the port alone |
| Cleanup can undo an assignment | Row 28 removes the effective port left by the first assignment, then reads the port and the profile separately |
| The first unassign did not pass (row 27 SKIP) | The row 26 FAIL or SKIP that caused it |
| Recovery refuses a failed profile check beside a passing run, because row 27 must then be SKIP | Recovery requires the row 26 verified record to fail with the profile check |
| A reassignment that did write is undone (row 27 observation) | No second write exists. The row 25 observation still carries cleanup's outcome |

Nothing about cleanup is lost. Cleanup removes the port by adapter and logical port
id, so it does not depend on the two things below, which do go:

- The live call that shows an assign of an already assigned port is a no-op. It never
  backed an observation or a release requirement, and
  `tests/unit/test_sriov_logical_port_operations.py` covers that behavior offline.
- That call also refused an adapter out of healthy SR-IOV mode, a physical port that
  was missing or down, and a logical port whose physical port or capacity had changed.
  The baseline checks adapter health, the first assign checks the adapter and physical
  port again, and row 25 checks capacity after it. None of these is checked again
  after the profile unassign, which does not write the effective port.

The unassign check has the same limit as before. It dispatches a write, and
records its observation, only when the profile lists the port at the start.

## Success

1. One assign call per run, with the baseline and cleanup rows unchanged.
2. Cleanup runs after a passing sequence, after a failed or raising step, and
   after cancellation, and reports the profile and the port separately.
3. Recovery accepts a complete file in either form. In either form it refuses a
   file with a missing, extra or contradictory row, including row 27 records under
   the new label and an old label without them. It still reads both layers and
   reports residue when it refuses the rows.
4. A failed or skipped row 24–28 record, or a missing row 25 or 26 witness, keeps
   the `sriov` group from qualifying.

## Failure model

**Actors and deployments**
- A local operator runs the arm and the recovery check against one authorized HMC.
- Offline tests run in CI. Nothing there reaches an HMC.

**Invariants and assets at stake**
- No logical port or profile assignment is left behind without being reported.
- A port owned by another partition is not touched.
- Recovery never reports a damaged or interrupted record as clean.

**Accepted failure classes**
- An edited file whose row 24 label was rewritten to match its other rows. Results
  are private operator files, and recovery reads both layers whatever the rows say.
- Recovery code from before this change refuses a new file (exit 2). The runbook
  uses one checkout for the run and its recovery.
- An unreadable profile in the final cleanup check records PASS. This is existing
  behavior. The assign observation fails and recovery reads the profile itself.

**Covered elsewhere**
- Dedicated slots #2483, ST41 #2484, whole-route proof #2354, hardware runs #2279.

## Validation

Offline tests drive the real arm through a scripted tool transcript: the passing
sequence, a failed assign, a failed unassign, a profile and port that disagree in
each direction, a leaked port, and cancellation during cleanup. Recovery tests run
the arm's own output and the old form of it through every single-row deletion and
the cross-form contradictions. A matrix test runs the arm's rows through the
release group check.
