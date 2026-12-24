# Prove the disk before each write in ST40's first cycle (#2492)

## Problem

ST40's first cycle creates, maps, tries to delete, detaches and deletes a disk on a shared VIOS. It
goes on after a create request that failed if the name is listed, detaches after a refusal that
names another partition, and clears the saved name after one listing. Each can change or lose track
of a disk the run did not create.

## Decision

One rule decides every step: the cycle sends the next write only when every result the last step
recorded holds. Anything else records a failure, keeps the saved name, tells the operator to inspect
only, and stops. Two results only fail the verdict: a failed map that left no mapping (row 3), and a
leftover adapter pair.

| # | After | The next write is sent only when | Otherwise |
|---|---|---|---|
| 1 | create | the request passed; a complete listing of the configured group shows the disk and every earlier volume; the group still has its baseline UUID; free space fell by exactly 1024 MiB | stop |
| 2 | map, passed | the public list shows the disk once, on the test partition, and every earlier mapping | stop |
| 3 | map, failed | the public list shows exactly the earlier mappings; then row 6 applies | stop |
| 4 | guarded delete | the tool's own refusal names this disk and the test partition, and the disk is still listed | stop |
| 5 | detach | the request passed, the public list shows exactly the earlier mappings and the listing still shows the disk; then row 6 applies | stop |
| 6 | before the last delete | a fresh private read (below) shows the earlier volumes plus this disk, and exactly the earlier mappings | stop |

An adapter without a mapping is a public row with no ID and no backing. Rows 3 and 5 leave those rows
out; a row that has a backing but no ID is a mapping and stops the cycle. An adapter difference is a
leftover only when both adapter listings were read and still have every earlier row. Otherwise the
cycle stops.

**The private read.** `_Scenario.unchanged(baseline, *added)` reads every mapping with
`network_mappings.read_all` and then the group's volumes. It is true only when the mappings equal the
baseline and the volumes equal the baseline plus `added`. It also compares the group UUID from the
latest free-space read, which matters after the last delete. An unreadable or partial reply is false.
It records no row, because saved evidence pins the rows of a clean run.

**Clearing the name.** After the last delete the name is cleared only when the recorded listing and
then `unchanged(baseline)` both show the baseline, so two listings and a mapping read must agree. A
refused create clears it on the same evidence, if the free space is also as before. If the request
passed but the disk is not listed, the disk may be elsewhere and the name is kept.

**What does not change.** `_Attach` and ST78 keep their behavior. `_Scenario.delete` is split so the
first cycle can send the request without the part that clears the name; `delete` itself does the same
as before. The first cycle overrides the volume read (complete listings only, as ST78 does) and the
recovery commands (inspection only). #2493 can move those overrides up and call `unchanged`.

**Admission.** Today the second cycle starts whenever the VIOS is restored, even after a failed map or
a last delete that reported a failure. The first cycle now returns true only when every result it
recorded holds and the last private read matches. ST42 is already held by any FAIL row or saved name.

No ADR: this applies ADR 0171 and ADR 0501 in one test arm.

### Alternatives

- Continue after a lost reply when the reads look right. For a create that is the reported defect.
  For the others it treats two conflicting facts as proof.
- Record the private read as a row. It breaks saved-evidence rules that #2351 owns.
- Accept a larger fall in free space, as today. It hides another writer's use of the group.

## Failure model

1. **Actors and deployments.** An operator runs the storage arm against a lab HMC and a VIOS that
   other partitions use, with other writers held off (ADR 0171). CI runs offline tests.
2. **Invariants and assets at stake.** Another client's disk or mapping. The saved name that marks
   unfinished work. The writes and rows of a clean run.
3. **Accepted failure classes.**
   - The arm stops although the disk is its own, for example after a lost reply or an unreadable
     listing. The disk and perhaps its mapping stay for the operator, and the saved name records it.
   - A group whose physical partitions are larger than 1 GiB uses more than 1024 MiB for the disk, so
     the cycle stops after the create. The sizes captured for this project are 512 MiB.
   - A writer that ignores ADR 0171 between a read and the write after it.
   - A failed create that the VIOS completes after both listings.
   - A trusted HMC reports a consistent but false inventory.
4. **Covered elsewhere.** The attach cycle and the runbook: #2493. ST78: #2464. Evidence rules and
   the ST42 gate: #2351. Hardware runs: #2279.

### Threat model

- **Boundary.** Existing HMC and VIOS replies. No boundary, actor, credential or write is added.
- **Actors.** The operator and their configured HMC are trusted. Replies can be incomplete.
- **Controls.** Whole-reply matching for the refusal and whole-row patterns for the volume listing.
  Commands are built from names checked before the arm starts.
- **Out of scope.** A hostile HMC.

## Success

1. A clean run, with either refusal form, sends the same writes and records the same rows as before.
2. For each row of the table, tests show the exact writes sent, the disk and mapping left, the saved
   name kept, and inspection-only guidance. They include each case named in #2492.
3. After a confirmed create and a failed map with no mapping, the disk is removed, the name is
   cleared and the verdict is failed.
4. A disk or mapping that reappears after the last delete keeps the name and fails the cycle.
5. Each first cycle with a result that does not hold sends no attach request and leaves
   `disk_lifecycle_complete` false. This includes a failed map that leaves nothing and a last delete
   whose reply is lost.
6. A new name that only the public mapping list shows is refused; the test fails without that part of
   `names()`.
7. ST78's tests pass unmodified.
