# ST14 temporary partition and disk safety

## Problem

In #2322 ST14 allocated a disk before learning that three desired virtual processors
require explicit processing units. A successful empty partition lookup then prevented
cleanup. That reply alone cannot tell the runner whether deletion is safe.

## Scope and success

- Python >=3.11, existing dependencies, no changes to product APIs or qualification policy.
- ST14 retains baseline resource selection with configured fallbacks. Default to one
  desired virtual processor. Check the selected request with the create validator
  before allocating storage. Submit those same fields without guessing processing units.
- Use one managed-system CLI listing for each partition decision. Parse the complete
  header-bearing name and ID table. Require unique, nonblank, unpadded printable names,
  unique canonical positive IDs and the selected VIOS ID. An absent exact fixture
  name admits allocation only after the existing disk and network checks.
- After a disk attempt, probe again. If the partition exists, require the run's
  ownership token before decommission, then prove absence with a fresh listing.
  Keep the VIOS mapping, volume group, exact disk name and removal checks.
  A failed provision stays failed even when cleanup succeeds.

## Failure model

- Actors and deployments — operator running round2 in an authorized writer window.
- Invariants and assets — preserve existing partitions and disks. On a resource
  refusal or uncertain inventory, record failure and stop dependent writes.
- Accepted failure classes — a failed or ambiguous read may strand a fixture for
  manual recovery. Deleting with uncertain ownership or mapping risks data loss.
- Covered elsewhere — operator preflight and recovery under #2279 check real hardware
  and drift. Product maintainers own create semantics. #2258 and #2264 own qualification.

## Threat model

- Boundary inventory — no new entry points. Cleanup now consumes the same external
  CLI inventory as admission. Configuration and captured values supply resources.
- Actor model — trust the operator and authenticated HMC for scope and completeness.
  Account for bad configuration, malformed output and conflicting partition identities.
- Controls — validate resources locally, quote the system selector, parse both columns
  and reject inconclusive results without echoing the listing. Retain token and disk guards.
- Out of scope — a dishonest HMC or concurrent writer can defeat a snapshot. The
  operator controls hardware access, writer isolation, recovery and release under #2264.

## Validation

Exercise the runner with scripted tool replies for invalid and default resources,
failed creation, owned teardown, mismatched ownership and uncertain inventories
at admission, cleanup and after decommission. Require fresh same-commit live proof
and clean recovery under #2279 before release.
