# Verify one fresh profile save for the core release

Issue #2332 limits the release use of ST46 to the fresh save in
[ADR 0454](../../adr/0454-consumer-driven-release-verification.md). The old window
required a later overwrite before emitting the save observation. An uncertain
outcome could leave scratch state without failing the process.

## Global Constraints

Use Python 3.11 or later and existing dependencies. Preserve all 45 operations,
assertions and storage selection. Only use offline fixtures for development.

## Selection

Keep plan arm `partition-profiles` and its scenario. Require the exact
`partition-profiles-core` selection and two-write limit in preflight and
candidate authorization, with system, target and writer boundary. Dispatch
`live_profiles.py --core` for ST46 only. Retain the full standalone
`--partition-lifecycle` and the unrelated system profiles arm. Separate groups
let recovery and qualification distinguish the two routes without a new wrapper.

Reserve fresh ignored `test-results-partition-profiles-core.json`, observations
and recovery receipt alongside it. Refuse existing files, symlinks and cross-arm
reuse. Do not import earlier artifacts. Match path, group, integer task, journal,
stages and recorded operations before accepting private evidence.

## Execution and success

Keep the exclusive writer, owned inactive unprotected disposable, empty system
profile inventory and scratch namespace, current/default and disabled or suspended
sync checks. Core requires a LogicalPartition and has no patch-memory prerequisite.
Require one valid owner stamp matching the authorized agent on each core snapshot,
including independent recovery. Retain original profile documents and ETags. Check those and parent identity
before and after each write. Persist the selection and intent durably before each
write, then retain the outcome. Never retry a mutation.

Save once under a fresh random name. Before proceeding require verified outcome,
fresh UUID and ETag, an immediate contained profile document and a terminal
success job bound to the job ID, operation, target and name. Keep this witness
separate from the standalone pre-overwrite copy. Before core cleanup match the
new profile again including UUID, setting ID, name, parent, document and ETag.
Delete only by that UUID and ETag with existing product guards. Check deletion
identity and restored baseline. No core patch, overwrite, copy, default change
or activation. Keep standalone LPAR and VIOS seven-stage execution, copy
comparison and four distinct job confirmations.

On uncertainty, stop subsequent writes, fail the arm and retain private state
for manual reconciliation. Require complete stage and observation sets for
success. Core requires exactly list, read, save_current and delete in that order,
including persisted observations for guarded scratch deletion. Enforce this set
at arm completion, recovery, filtered generation and qualification.
Independent recovery after an attempt rechecks selection, HMC identity,
original baseline, scratch absence and live jobs without hardware writes.
Reserve a held private core receipt before recovery and record success only on
the first complete check, binding both files including run and candidate.
Later diagnostic reads cannot clear an interrupted or failed attempt.
Missing, stale, partial or inconsistent proof fails closed. Require complete
evidence before filtered publication. Only the core group may satisfy the plan
arm, including the fresh save and restoration assertions. Keep standalone
results separate. A failed window remains held for the operator.

## Failure model

- Actors and deployments include an authorized operator in an exclusive checkout
  and a coordinated writer window, the HMC and offline CI with simulated hardware.
- Assets include originals and default, scratch identity, private reports and
  attribution to the authorized commit.
- Accepted failures include stranded scratch on uncertain execution, since
  guessing ownership risks deleting another profile. Require manual reconciliation.
- Other owners include #2333 for force-save parsing, #2279 for hardware and
  recovery decisions, #2264 for publication and #2331 for storage.

### Threat model

- New boundaries include the core switch, selected result and recovery receipt.
  Extended boundaries include authorization, HMC response and evidence readers.
- Trust the operator for physical custody and writer coordination. Treat stale
  inputs, conflicting markers and incomplete service replies as untrusted.
- Validate configuration before dispatch, recheck contained identity at mutation,
  and require exact proof before allowlisted output. Keep diagnostics and raw
  values private. Retain existing bounds, transport and candidate checks.
- Coordinated forgery by the trusted operator and competing writers violating
  the exclusive window are outside this deployment.

## Validation

Use offline wrapper, product simulation, independent recovery, filtered matrix
and qualification tests. Include authorization drift, stale files and identity,
unsafe cleanup, changed originals, missing or unrelated jobs, conflicting
selection, interrupted or empty execution and both standalone kinds.
