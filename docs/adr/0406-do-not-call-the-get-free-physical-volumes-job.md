# 0406 — Do not call the GetFreePhysicalVolumes job

## Status

Proposed for #2118. The campaign assigned this number. It builds on
[ADR 0402](0402-classify-free-physical-volumes-from-guarded-reads.md), which is also
Proposed.

## Context

#2102 shipped `storage.list_physical_volumes` as a GET-only listing (ADR 0402) and did not
call the POST job `VirtualIOServer/{uuid}/do/GetFreePhysicalVolumes`. The capability
inventory row `rest:jobs/virtualioserver-jobs/getfreephysicalvolumes_virtualioserver-job`
stayed `coverage-child` under #2102. #2102 is closed, so no open issue owned the decision
whether to call the job. The inventory gate accepts a closed owner and counts the row as
pending.

## Decision

hmcpctl does not call the GetFreePhysicalVolumes job. Free-disk classification comes from
the guarded GETs of ADR 0402: the VIOS detail, its `VolumeGroup` collection and its
`ViosSCSIMapping` group.

The reasons are the ones recorded in ADR 0402's "Considered & rejected":

- The job's documented response is a `PhysicalVolumeCollection` of disks "available for
  usage", with no group or mapping fields. It cannot show that a disk belongs to no group
  and backs no mapping, which the classifier requires before it reports `free`.
- Cross-checking the job against the GETs adds a POST to a read tool and needs a live shape
  capture, yet removes no `unknown` case.

No job call and no live response capture is added. `rg -n GetFreePhysicalVolumes src`
returns nothing, and this decision keeps it that way.

The row is not marked `supported`, because no operation implements the job. It stays
`coverage-child` and is re-pointed from closed #2102 to #2118, which stays open. The
inventory schema has no approved-exclusion disposition (`supported`, `coverage-child`,
`proposed-exclusion`, `unknown`), and a `proposed-exclusion` would claim an approval nobody
made. The operator assigned adding that disposition to #2131. When it lands, #2118 moves
this row to it with this record as the rationale.

## Consequences

The row remains pending in the inventory gate until #2131 provides a terminal disposition.
The row now has an open owner, so the gate's accounting no longer points at a closed issue.
A later reason to call the job, such as a live capture showing it adds information the
guarded reads lack, supersedes this record.

## Considered & rejected

- **Call the job where it adds information.** verified: its documented response carries no
  group or mapping data (ADR 0402 cites
  `docs/refs/hmc-rest-api-p11/jobs/virtualioserver-jobs/148-getfreephysicalvolumes_virtualioserver-job.md:26,51`),
  so it adds nothing the classifier can use. No live evidence for the opposite exists.
- **Mark the row `supported`.** verified: no code calls the job. judgment: the
  README precedent applies by analogy: `docs/capabilities/README.md` states that
  approved equivalent CLI routes "do not establish the unresolved REST inventory".
- **Dispose of the row as `proposed-exclusion`.** verified: `docs/capabilities/README.md`
  says a proposed exclusion "is not an approved exclusion" and blocks a complete-coverage
  claim, which nobody has made.
- **Add an approved-exclusion disposition in this change.** judgment: it changes the
  inventory schema, which the operator assigned to #2131.
- **Close #2118 after re-pointing the row.** judgment: the terminal disposition is still
  owed, so the issue stays open and the PR binds with `Refs`.
