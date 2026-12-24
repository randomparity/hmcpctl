# A stopped SR-IOV baseline sends no write (#2491)

## Problem

When a baseline check stops the SR-IOV arm (subtask 23), the arm still calls
`cleanup_sriov`, which unassigns the port if the test partition owns it. The run
did not make that assignment.

## Scope

When the baseline returns False, `exercise_sriov_assignment` calls a new read-only
check. `cleanup_sriov` does not change and serves only runs past the baseline.

The check reads the port and the profile once each. Two rows hold what it read and
replace all row 28 records of a stopped run:

| Row 28 label | PASS | SKIP | FAIL |
|---|---|---|---|
| `sriov halted port check` | One row for the port, unconfigured, no owner | The inventory does not list the port | Read failed, or any other row |
| `sriov halted profile check` | No port listed | – | Read failed, or a port listed |

SKIP keeps today's result where SR-IOV hardware is missing, and says the state is
not confirmed. SKIP and FAIL ask for a manual check and name no command.

Recovery (`scripts/live_test/recovery/sriov.py`) reads the form of a stopped run
from its first row after the baseline. The new port label requires exactly the two
new rows; anything else requires the old cleanup rows. A passed baseline still
requires the cleanup rows. Both live reads stay.

### Failure model

- **Actors and deployments:** the operator running the arm and then recovery,
  against an HMC that others use.
- **At stake:** assignments the run did not make; a true recovery verdict.
- **Accepted:**
  - A baseline that raises or is interrupted runs no check and sends no write.
  - A profile already listing the test port passes the baseline (existing rule).
  - An empty profile answer counts as no port (#2487). Recovery refuses it.
- **Covered elsewhere:** hardware runs (#2279).

## Success

1. After each `return False` in the four baseline checks, the arm makes one port
   read, one profile read and no other call.
2. The rows follow the table, for each port holder and each read outcome in it.
3. A run past the baseline makes the same calls and records the same rows as before.
4. Recovery accepts both forms of a stopped run. It refuses a missing or repeated
   row, mixed forms, and the new rows after a passed baseline. It still reports a
   remaining port or profile.
5. The runbook says a rerun does not clear an earlier run's port. Removing it by
   hand needs that run's saved assign row (24); the owner's name is not proof.

## Validation

- Arm (1–3) — `focused-test`: `tests/test_live_runner.py`, each stop with the port
  held by the test partition, by another and free; each table cell; a passed
  baseline as control. Today the arm unassigns.
- Recovery (4) — `focused-test`: `tests/scripts/test_live_test_recovery.py`, new
  files and rebuilt old ones. Today the new form exits 2.
- Runbook (5) — `task-test-not-applicable`: operator prose no program reads.
