# Prove the disk before each cleanup write in ST40's attach cycle (#2493)

This extends the [first-cycle design](2026-12-24-st40-write-evidence-design.md) (#2492) to the second
cycle. The private read, the unmapped-adapter rule and the threat model there apply here unchanged.

## Problem

ST40's second cycle attaches a disk with one request, then cleans up from listings alone. It detaches
any single mapping with the disk's name and deletes any listed disk with that name, even when the
reply says the create failed. It clears the saved name after one listing. The runbook does not say
what ST40 checks or how to finish with a saved name.

## Decision

The rule is the same: the next write is sent only when every result so far holds. Otherwise the cycle
records a failure, keeps the saved name, tells the operator to inspect only, and stops.

**The reply.** `hmc_attach_disk_to_lpar` returns `workflow_completed`, the partition's UUID and two
ordered steps. Only two replies show that this run created the disk:

| Reply | `workflow_completed` | `create_disk` | `storage` |
|---|---|---|---|
| attached | true | ok | ok |
| created, not mapped | false | ok | error |

Both must name the test partition. Any other reply, including a failed request, a failed create, a
missing or extra step and steps out of order, stops the cycle after the two listings are recorded.

| # | Before | The write is sent only when | Otherwise |
|---|---|---|---|
| 1 | detach | the reply is "attached"; a complete listing shows exactly the earlier volumes plus this disk; the public list shows the disk once, with an ID, on the test partition, and otherwise the earlier mappings | stop |
| 2 | delete, after a detach | the detach passed and the public list shows exactly the earlier mappings; then row 4 applies | stop |
| 3 | delete, disk not mapped | the reply is "created, not mapped"; the volumes are as in row 1 and the public list shows exactly the earlier mappings; then row 4 applies | stop |
| 4 | each delete | the private read shows the earlier volumes plus this disk, and exactly the earlier mappings | stop |

**Clearing the name.** After the delete, the name is cleared only when the listing after the delete,
the recorded volumes, mappings, adapters and free space, and then a last private read all equal the
baseline. A lost reply to the delete does not keep the name when all of these hold; its FAIL row
still blocks ST42.

**Two differences from the first cycle.** A create that failed keeps the name even when nothing seems
to have changed, because #2493 asks for that on every failed reply. A leftover adapter also keeps the
name, because #2493 lists the adapters among what must be restored.

**Shared code.** The complete-listing read, the inspection-only commands and `stop` move from
`_Lifecycle` to `_Scenario` and replace the versions there that suggested a detach, a delete or an
adapter removal. ST78 overrides the listing read and the delete advice with the same behavior, uses
none of the others, and is unchanged.

**The clean run.** It sends the same writes and records the same rows. The private reads record no
row. The adapters are first read after the delete, since a read after the detach would add rows.

**Runbook.** The storage arm section gains ST40's checks, the stop for a mapping open to any client,
the block while a name is saved, and the steps to finish with a saved name: run recovery on the saved
file; inspect the volumes, mappings and adapters on every VIOS of the system; verify who created what
remains and resolve it; then move aside each file that holds the name and that the next run would
read. A clean recovery alone does not clear the name. If recovery cannot read the file, the operator
keeps it and inspects by hand.

A `storage` run restores a name only from the first file that exists: `test-results-storage.json`,
`test-results-vmedia.json`, then `test-results-round2.json`. `storage-core` restores none; it only
refuses to start while its own earlier results or observations file exists. The runbook therefore
says to resolve a saved name before moving that file or starting `storage-core`.

No ADR: this applies ADR 0171 and ADR 0501 in one test arm, as #2492 did.

### Alternatives

- Clear the name after a failed create when all reads look unchanged, as the first cycle does. It
  would save an inspection, but #2493 asks to keep it.
- Record a free-space or adapter read before the detach. It changes the rows that saved evidence pins,
  which #2351 owns.

## Failure model

1. **Actors and deployments.** As in the first-cycle design: one operator, a lab HMC, a shared VIOS
   with other writers held off (ADR 0171). CI runs offline tests.
2. **Invariants and assets at stake.** Another client's disk or mapping. The saved name that marks
   unfinished work. The writes and rows of a clean run.
3. **Accepted failure classes.**
   - The arm stops although the disk is its own, for example after a lost reply. The disk and perhaps
     its mapping stay for the operator, and the saved name records it.
   - Free space is not compared before the detach. The new name was unused in the baseline, and the
     reply and the listing both show the disk; free space is compared before the name is cleared.
   - A lost adapter is seen only after the delete. It does not change whose disk is deleted.
   - A writer that ignores ADR 0171 between a read and the write after it.
   - A trusted HMC reports a consistent but false inventory.
4. **Covered elsewhere.** ST78: #2464. Evidence rules, the ST42 gate and recovery's exit codes: #2351.
   Hardware runs: #2279. UUID comparison helpers: #2382.

## Success

1. A clean run sends the same writes and records the same rows as before.
2. For each stop in the tables, tests show the exact writes sent, the disk and mapping left, the saved
   name kept, a failed attach row and inspection-only guidance. They cover a failed create step,
   steps out of order, a mapping to another partition, two mappings, a failed detach and a disk that
   reappears.
3. After "created, not mapped" with no mapping, the disk is removed and the verdict is failed. The
   name is cleared unless an adapter is left over.
4. After a stop in the tables, `disk_lifecycle_complete` is false and ST42 is skipped. Recovery and
   the saved results reader accept the file of a `storage` run. A `storage-core` file whose last
   group listing omits the configured group is still refused, as today; #2351 owns that.
5. A first-cycle test fails when the recorded listing after the last delete is dropped from the check
   that clears the name.
6. ST78's tests pass unmodified.
7. The runbook states the checks and steps listed under "Runbook".
