# Core storage in the release window

Since #2603 `storage-core` runs one disk cycle and the attach cycle is a separate arm. For the
cycles, read [the later design](2026-12-27-storage-one-cycle-design.md) instead of this one.

## Problem

The full storage wrapper includes ST42. Its physical volume transaction falls
outside [ADR 0454](../../adr/0454-consumer-driven-release-verification.md).
Recovery refused the previous window (#2258). Issue #2331 changes the next
dispatch and leaves that verdict intact.

## Global Constraints

Use Python 3.11 or later and existing dependencies. Preserve the 45 core
operations, named arms and exact-candidate checks. Exercise only offline
fixtures here. Hardware verification belongs to #2279.

## Selection and custody

For #2331 the plan arm stays `storage`. The release window authorizes and
preflights `storage-core` (ST0, ST3, ST40), then calls `live_storage.py --core`.
The mutation boundary identifies the system, client, VIOS disk work and
volume group. It excludes the physical volume cycle even with scratch settings.
The wrapper without options keeps full storage. A single subtask override
would lose the baseline and inventory. Reusing the full group's identity
would blur the distinction during recovery and qualification.

A fresh runner uses only the three selected tasks, with no fallback to old
artifacts. Reserve the ignored names `test-results-storage-core.json` and
`test-results-storage-core-observations.json` for this selection. Refuse stale
files, symlinks and conflicting destinations before dispatch. Preserve the
existing ST42 custody checks. Keep the applied, inactive client checks for
both disk cycles, including attach, the refused mapped deletion and cleanup.

## Success and failure

After an attempted arm the window requests independent recovery on the same
result, subject to its existing safe-process gate. Check for the exact group,
ordered integer selection and expected destination together. Reject conflicting
group markers, ST42 artifacts, foreign subtasks or relabelled group activity.
A failed or interrupted disk run still needs independent inspection. A missing
sidecar cannot prevent inspection of the disk. Recovery alone cannot qualify it.

Require complete passing disk evidence for release success, including the
attach check and no pending disk. Verify the private selection and sidecar
before publishing filtered Markdown or generating the matrix. Retain
`storage-core` in the matrix. Only at release qualification count this group
as plan arm `storage`, rejecting full storage or inconsistent subtask and
operation evidence. Preserve the existing assertions for the 45 operations.

## Failure model

An authorized operator runs serial arms from a private, clean checkout.
Configuration and saved reports can be stale, incomplete or contradictory.
The assets are client and VIOS state, private artifacts and attributable
release claims. Hold the window on failed dispatch, uncertain evidence,
unresolved recovery or baseline drift. A fresh window needs new authorization.
Concurrent writers and deliberate forgery of a consistent private record set
are outside this model because the operator controls the exclusive checkout.
Standalone ST42 history and reservations remain with the live-test maintainers.
No automated profile application or production API change is authorized.

### Threat model

The operator controls configuration, plan and paths. Validate selection at
dispatch and check saved input again in recovery and evidence readers.
Keep operational identifiers in private files. Use existing read-only
recovery probes and allowlisted projections. A hardware failure may leave
cleanup to the operator under the [runbook](../../live-testing.md).

## Validation

Exercise the release command, actual wrapper, fake system, recovery and
filtered matrix qualification offline. Include configured scratch, stale
files, invalid selections, client refusal, incomplete cleanup, missing attach,
contradictory group activity and sidecar mismatch. Retain standalone coverage.
