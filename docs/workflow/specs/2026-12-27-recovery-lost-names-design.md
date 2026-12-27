# Recovery of files that lost a name or their rows

## Problem

`scripts/live_test_recovery.py` can print `CLEAN` for a results file that lost its system name, its
`results` or the rows of the network arm (#2595).

## Scope

- `common.saved_name` reads a name from `config`; a blank or non-text value counts as lost. The
  storage, partition, backup, PCIe, round2 and ST65 inputs use it.
- A lost name is reported, and nothing is read with it. `common.require_names` does this for 39 and
  the subtasks that share its check, 37, 65 and round2; it replaces the copies for 59 and 76. The
  storage checks report a lost system name before their first read. Without only the partition name,
  they still read what does not need it.
- `row_problem` also reports a missing `results`.
- Network arm:
  - A finished file of group `network` exits 2 if it has no row of subtask 9. With a target it also
    exits 2 if it has neither a row of a write nor one that says why ST9 stopped before a write:
    the partition not ready, an unreadable system, partition or baseline, a refused target, or a
    manual recovery.
  - A file with a row of a write and no usable names is reported as not checked. The message lists
    what is missing and replaces "Invalid ST9 … result envelope".
  - A listed network whose VLAN cannot be read is reported, unless its name shows that it is not
    the run's.
- ST39 guest route: a failed second read is reported and exits 2. The attempt is already reserved.
- The designs of #2522 and #2545 and `docs/live-testing.md` are corrected.

### Failure model

1. **Actors and deployments:** a local operator who runs recovery on a saved file.
2. **Invariants and assets:** no `CLEAN` for the damage above; no needless exit 2, which holds a
   release window; recovery only reads.
3. **Accepted:** a file edited to look undamaged; damage that removes the rows of the writes and
   leaves one that explains a stop; a file without a target that lost some rows of subtask 9,
   because older versions stopped in more ways.
4. **Covered elsewhere:** damaged rows and dispatch lists (#2522), interrupted runs (#2394), printed
   values (#2596), label names (#2597), hardware (#2279).

## Success

- Each damaged file in Scope exits 2, says what was not checked and prints no `CLEAN`.
- Its undamaged control keeps its exit code. So do files of other selections with subtask 9,
  refused and interrupted runs, older files, and `network-core`.

## Validation

All are `focused-test`. R is `tests/scripts/test_live_test_recovery.py`, N is
`tests/test_live_network_core.py`.

| Contract | Test; red |
|---|---|
| lost names, each witnessed subtask that needs one | R `-k lost_name`; exit 0 or a read |
| missing `results` | R `-k unusable_results`; exit 0 |
| second guest read | `tests/test_live_running_guest.py -k second_read`; exit 0 |
| lost network rows, refused runs, target clauses | N `-k "lost or refused or clause"`; exit 0 |
| unreadable network entry | R `-k unreadable_network`; no error |
| guide | `tests/test_live_testing_doc.py`; a wrong path or flag |
