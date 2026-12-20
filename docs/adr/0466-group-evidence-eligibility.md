# ADR 0466 — Check original group evidence before reuse

## Status

Accepted for #2348 under [ADR 0463](0463-release-evidence-reuse.md).

## Context

[ADR 0465](0465-group-evidence-capture.md) preserves work after interruption.
A recovery exit status alone cannot identify the input it checked.

## Decision

Bind the private attempt to its window, original files, recovery log and snapshots.
Require independent observations from before and after the attempt and at reuse.
Rebuild the matrix from the originals and test the group's share of the full plan.
Keep each verdict and withhold credit on conflicting history. This offline check
does not run groups, authorize actions or qualify a release.

## Consequences

The operator must retain original paths and uninterrupted custody. No evidence
from an older window missing these links earns credit. The caller must supply the
complete history and fresh observations. Losing either can cost a repeat once safe.

## Considered & rejected

- **Use the matrix alone.** verified: at ec0df6ef2,
  `scripts/hardware_matrix.py:1016–1107` does not read window baseline files.
- **Use the window summary.** verified: at ec0df6ef2,
  `scripts/run_release_window.py:927–944` writes that summary only at finalization.
- **Introduce a permanent ledger.** judgment: retaining private originals under
  operator custody suffices for one candidate and keeps authority separate.
