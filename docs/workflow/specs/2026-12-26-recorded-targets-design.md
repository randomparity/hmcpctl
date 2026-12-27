# ST0 and ST1: record the VIOS and partition that the media tests use

## Problem and decision

ST0 and ST1 record the first VIOS that the HMC lists, and outside `round2-core` they read the test
partition by name on any system. The media tests choose the VIOS by the rule of #2525 and refuse a
record that differs. On a system with two VIOSs a run can so record a wrong target, and the media
tests then refuse to start (#2532).

The rule stays in the media arm, `scripts/live_test/arms/vmedia.py`. ST0 and ST1 now call it there,
through `record_vios` and `record_partition`. There is no second copy, and the saved record gets no
new field. Moving the rule to `inventory.py` was considered: it only moves code, about 140 lines.

## The rule and the record

`_intended_vios` takes the VIOS listing that its caller has read. It returns the only VIOS listed, or
the only one whose volume groups include `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, as today. With two or
more VIOSs it reads the volume groups of each. It raises `_Refused` with the reason when no single
VIOS follows. The media arm records each group read as a row, as today. ST0 and ST1 do not: the
release checks of `storage-core` and `round2-core` accept only a fixed set of ST0 rows, so a new row
would make the evidence of a good run invalid.

- **ST0** records what the rule gives. When it gives none, ST0 records none, and the note of its row
  `hmc_list_vios (baseline)` holds the reason. The status of that row stays that of the listing.
- **ST1** adds a SKIP row `recorded VIOS` with the reason instead, because its listing row is an
  observation. No release route gets there: ST0 has then stopped `round2-core`. ST1 applies the rule
  only while no VIOS is recorded, as it does today. Its two assertions on the listing stay and do not
  depend on the rule. A partition ID of a wrong type is now a reason to record none; it no longer
  stops the run.
- **Partition.** ST0 and ST1 pass the configured system to `hmc_get_lpar`, `hmc_lpar_summary` and
  `hmc_list_adapters` in every group. A read that fails records no partition, and the properties that
  a saved file holds for ST14 are dropped before the read.

`round2` and `round2-core` already refuse to change anything when ST0 recorded no VIOS. That holds,
and now also covers a system with two VIOSs of which not exactly one has the group. A run of these
groups no longer takes the first one as its witness.

## A record restored from a saved file

A run can start from a saved file, also one of an earlier version, which recorded the first VIOS.
Today ST0 replaces that record, and a failed read keeps it. Both can be wrong now.

- The file names nothing that is left there: ST0 replaces the record, also with none. When the VIOS
  changes, the recorded volume groups are dropped, because their UUIDs belong to the other VIOS.
- The file names something left there, and the target found is not the recorded one, or none was
  found: ST0 stops the run before anything is changed. Otherwise recovery would look on the wrong VIOS
  and could report CLEAN. The stop is `RecordedTargetConflict`. The runner prints it and exits 1, and
  it is the one stop for which no results file is written, because the earlier file is still the
  right record. The message names what is left and where. After a failed read, rerun. For a
  different target, run recovery on the file of the run that made it, or check by hand: recovery on a
  file that only copied the record does not look for it. Then move the files that name it aside.
- Recovery looks a partition up by its name. When the recorded partition's name now belongs to another
  one, it checks the wrong one. So the message about a recorded partition, here and in ST16, also says
  to check the partition with the recorded UUID by hand, before it says what to do after a CLEAN
  result (#2570). The guide says the same. Without a recorded UUID there is no such sentence. Recovery
  itself is unchanged.

Left on a VIOS: a medium of the run, a claimed or pending repository, a disk or a volume group of the
storage arm. Left on a partition: a saved boot order, or a power-on that was not undone.

ST1 follows the same check when it records a target. The special case in the runner that clears the
restored partition before the `storage` group goes away, because ST0 now does this for each group.

## Later steps without a recorded target

| Step | No VIOS | No partition |
|---|---|---|
| ST3 | SKIP | not used |
| ST8 `round2-core` | not used | not reached: ST0 has a FAIL row and the run stops |
| ST1 partition views | not used | the assertions that compare the UUID fail |
| ST13 | SKIP | not used |
| ST14 | FAIL `pre-flight check` | not used |
| ST16 to ST22, ST71 | ST16 chooses by the rule and refuses; ST17 to ST21 and ST71 SKIP; ST22 deletes nothing | ST16 reads it again, and refuses when it cannot |
| ST40 | SKIP | SKIP |
| ST42 | SKIP | not used |
| ST78 | SKIP | not used |
| `round2` snapshot | the run stops before a change | `round2-core` stops |
| evidence readers (`hardware_matrix.py`, `st42_history.py`) | only the skip of ST42 is accepted | ST40 has no applied client |
| recovery | each check that needs the VIOS is unread: exit 2, not CLEAN. `vg-if-match` is CLEAN, rightly: ST42 skipped before any write | `round2-core` file refused; other checks use the name on the configured system |

ST2, ST9, ST10 of the `profiles` arm (which changes the first VIOS's `msp` flag), ST37 and the arms that
make their own partition choose a VIOS themselves (no owner). The group `vg-lifecycle` runs ST0 but takes its VIOS from its own setting.

## Verification

Tests cover, for ST0 and for ST1: one VIOS; two VIOSs in both orders; two with the group on none or
on both; an unreadable group list, with the other checks still run; the ST0 rows of a run with two VIOSs
equal to those with one, against the check of each release route; a partition of the same name on
another system; and a restored record that agrees, differs, or names something left. A rerun in place
that ST0 stops leaves its file byte for byte unchanged. The tests of the media arm's selection stay unchanged.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - ST0 and ST1 record only a VIOS that the shared rule gave, or none
  - a restored record that names one of the things listed above is not replaced by another target
- Accepted failure classes
  - a single step started alone on a saved file, without ST0 or ST16, uses the VIOS that the file
    recorded, also one of an earlier version (#2343)
  - a VIOS whose volume groups cannot be read leaves a system with two VIOSs without a record, so
    storage steps are skipped until it can be read
  - a partition or disk that an interrupted ST14 left: a restore drops that record, and a finished
    run keeps it, so it proves nothing. Recovery must run on that file before a rerun, as today
  - the volume groups are read again by ST16, because ST16 confirms its own targets
- Covered elsewhere
  - steps that choose a VIOS themselves: no owner; reruns #2343; UUID migration #2378, #2382, #2383;
    release work #2258, #2280; hardware #2279

## Threat model

- Boundaries: none added. HMC replies and saved results are read as before.
- Actors: the operator and the checkout are trusted. Replies and saved results can be wrong.
- Controls: one selection rule, a valid UUID and a positive partition ID, typed decoding of the file.
- Out of scope: an operator who edits evidence on purpose.
