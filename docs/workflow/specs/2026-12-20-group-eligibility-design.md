# Checking a completed hardware group

## Global Constraints

Use Python 3.11 or later and existing dependencies on macOS arm64 and Linux amd64.
Keep the current runbook and #2279 pause through #2344. No public API or live access.

## Original records

For #2348 apply [ADR 0466](../../adr/0466-group-evidence-eligibility.md) in the
window runner. Link the attempt to the private window path, group, authorization
inputs, frozen plan, originals and copies, recovery log, baseline files and filtered
outputs by file digest. Use the actual recovery phase and its original results path.
Check unchanged result and sidecar bytes across recovery. Generic recovery consumes
the result. ST39 and ST46 receipts additionally bind the sidecar. Check the
sidecar against the original result and matrix in each group.
Keep unsafe or incomplete attempts visible. A missing link cannot earn credit.

The offline caller supplies the complete private history, including each attempt's
original physical result and window paths, grant and attempt digests held independently
since capture. It supplies independent before, after and fresh readings for each group
and current validated plan and boundary. These are evidence inputs under continuous
operator custody. They cannot be derived from the filtered exports. No caller uses
this check for selection or qualification in this change.

## Eligibility

Check the exact clean checkout, validated complete plan and matching authorization
including VIOS access, systems and mutation boundaries. Require the full release route
of 11 groups, 45 operations, 46 operation/scenario pairs and 58 required assertions.
Use the candidate observation sites and the reviewed group map. Preserve both
power-on scenarios and the seven checks on each DLPAR operation. Rebuild the
matrix from originals, match the export, require the named selection and passing
attributed witnesses for the group's requirements. Reject failures, skips,
partial results and missing assertions. Keep ST39 guest and ST46 core receipt checks.
For ST77 verify the original fixture and its attempt receipt against the recorded
baseline. Recheck directed job, guest, console release, assignment restoration,
Running recovery and separate inactive handoff before comparison.

Require ordered successful phase evidence including independent recovery. Validate
and compare original system snapshots with complete VIOS inventory and mappings,
then compare against fresh inventory. Independently compare target and ownership,
fixtures, configuration, capabilities, shared dependencies, affected resources
and applied state. Each reading identifies its source attempt, group and stage.
Missing independence withholds credit. A shared change invalidates every dependent
reading. Use a conservative full dependency comparison when isolation is unknown.

Preserve the status of each attempt. Reconcile possible writes, contradictory
records, unsafe or unknown recovery and baseline drift first. Keep product failures
blocking even alongside unavailable dependencies and subsequent success. Preserve
unavailability separately only for independently attributed rows. Do not mask
an assertion failure in the same attempt. Check unresolved effects across the
supplied history before filtering to one group. Changed
source, stale inputs or missing coverage give no credit. Repeated claims do not
select a winner. A later pass cannot clear a hold. No retry logic here.

## Failure model

- **Actors and deployments** — exclusive operator with local serialized windows,
  and offline CI with simulated original records.
- **Invariants and assets at stake** — private evidence, attributable clean commit,
  protected resources, independent recovery and no credit for unresolved effects.
- **Accepted failure classes** — missing proof can conservatively withhold safe
  work because a fresh authorized attempt after reconciliation is preferable.
- **Covered elsewhere** — #2343 supplies history and current readings for selection
  and qualification. #2344 owns procedure and replay. #2279 owns hardware checks.

## Threat model

- **Boundary inventory** — add offline reads of private window files and independent
  observations. Extend private capture with integrity links. No new external writer.
- **Actor model** — trust the operator, offline caller and candidate programs.
  Treat device responses, old files, interrupted writes and path mix-ups as unsafe.
- **Controls** — caller identifies physical paths independently of parsed evidence.
  Use known group names, bounded regular unlinked files, existing strict readers
  and type-sensitive comparisons. Return fixed verdicts without printing private
  values. Compare every digest against the original chain.
- **Out of scope** — a hostile operator able to rewrite the program or substitute
  the trusted history and independent readings defeats local custody itself.

## Offline checks

Use sanitized private files, real plan and matrix validation, and simulated device
boundaries. Vary grant, path, source, assertions, receipt identity, phase order,
system and VIOS coverage, dependency scope, applied state and competing attempts.
Verify the existing ST39, ST46 and ST77 readers and the interrupted capture path.
