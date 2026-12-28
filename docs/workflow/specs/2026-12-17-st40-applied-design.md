# Guard the release storage cycles (#2328)

## Outcome

An inactive partition can lack applied resources. A rejected mapping can leave a VIOS
adapter behind ([ADR 0319](../../adr/0319-provision-mounts-installer-media-before-the-profile-save.md)).
Moving storage earlier reduces intervening changes but cannot prove eligibility.

## Success

- Preserve selected-arm filtering, preflight, recovery and evidence. Run selected
  round2, network, lpar-config and storage first, then the remaining arms in their prior order.
- ST40 retains the existing VIOS, client, capacity and cleanup safeguards. After each
  disk baseline and immediately before naming the disk, read the configured client on the
  selected system with a filtered native inventory command. Replace the state-only check.
  Require one row with the exact client name, ST0 UUID (case insensitive),
  `Not Activated` and `resource_config=1`. A failed or uncertain read skips that cycle
  and stops ST40. Full storage runs require this invocation’s ST0 UUID, including
  when resuming from a saved report. Do not apply a profile or repair the fixture.
- Only in a full storage run, the runner skips ST42 before dispatch unless ST40 rows
  are successful, create, map, detach, delete and attach have verified passes, and no
  run disk remains pending. Use this invocation's results. A failed check still blocks
  if cleanup succeeds. Preserve explicit ST42 selection, vg-if-match, vg-lifecycle
  and the existing physical-volume checks and reservations.
- The history reader admits the pre-dispatch skip for generic recovery only on a
  complete full-storage report. Require a single terminal ST42 skip, evidence that
  ST40 was incomplete or unsuccessful or retained a disk, and no ST42 activity,
  reservation evidence or residue. Contradictions remain unresolved. Independent
  ST40 recovery still checks disks, mappings and adapters.

## Global Constraints

Python >=3.11 with existing dependencies. Offline fixtures only. No production or saved-format changes.

## Failure model

- Actors and deployments — an authorized operator runs the serial live harness on a release candidate.
- Invariants and assets — guard client identity, VIOS mappings, disks and the released scratch PV.
- Accepted failures — conservative skips leave evidence gaps. A read cannot lock the partition
  against subsequent changes. The operator reserves the fixture and checks recovery after an attempt.
- Covered elsewhere — hardware authorization and fresh evidence belong to #2279, release to #2280,
  manual recovery to the operator and product behavior to storage maintainers.

## Threat model

- Added boundary — ST40 consumes a native client listing through the existing command tool.
  The existing history reader also checks the skip against the saved disk results.
  No permissions expand.
- Actors — the operator and runner are trusted. Treat names and HMC output as potentially malformed.
- Controls — validate selectors, quote filters, admit a bounded single row and compare against
  ST0 before mutation. Keep read results in private runner output. Report a skip with the requirement.
- Outside scope — a compromised management console could fabricate matching inventory.
  Console trust and independent checks stay with the operator.

## Validation

Exercise release selection offline and drive the storage harness against a scripted HMC.
Cover matching and adverse inventory, loss of applied resources between cycles, incomplete
work and residual disks, plus existing stand-alone group tests. See the
[live guide](https://github.com/randomparity/hmcpctl/blob/02e0885892fa5258bf052f20d89415f26e0162c1/docs/live-testing.md#the-storage-arm) for the operator procedure.
