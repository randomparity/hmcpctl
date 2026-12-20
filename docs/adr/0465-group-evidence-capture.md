# ADR 0465 — Preserve release evidence at the group boundary

## Status

Accepted for #2347 under [ADR 0463](0463-release-evidence-reuse.md).

## Context

A later failed arm can prevent comparison and export for a recovered group.
ST39 and ST46 receipts depend on the original records and where they were written.

## Decision

Keep each attempt in the private window directory. Retain the authorization inputs
and grant digest, original paths and private copies of the result, available observations
and recovery receipts. Keep the phase logs, independent baselines and comparison per
group. Run both filters against the originals before advancing. A cancelled window
can finish safe evidence work but cannot advance to another group or qualify.

## Consequences

An extra read-only snapshot per system between groups costs time. Preserve the
originals as well as the copies for investigation. Eligibility remains a separate
check under #2348. The private records grant no authority.

## Considered & rejected

- **Wait until the end.** verified: at 71f3f82ca, `scripts/run_release_window.py:662–695`
  returns on a failed arm before comparing or exporting the preceding groups.
- **Move the files and filter the copies.** verified: at 71f3f82ca,
  `scripts/live_test/profile_evidence.py:179–205` checks the ST46 path and receipt.
- **Add a shared journal.** judgment: too much coordination for one serial process
  with a fresh private output directory.
