# Recovery of files that lost a name or their rows

## Problem

`scripts/live_test_recovery.py` can print `CLEAN` for a file that lost its system name, `results` or
network rows (#2595).

## Scope

- `common.saved_name` reads a name from `config`; blank or non-text counts as lost. The storage,
  partition, backup, PCIe, round2 and ST65 inputs use it. An unset PCIe name is normal:
  `custody_problem` judges it.
- Any other lost name is reported, and nothing is read with it. `common.require_names` does this for
  39 and the subtasks that share its check, 37, 65 and round2. The storage checks report a lost
  system name before their first read, and a lost partition name after reads that do not need it.
- `row_problem` also reports a missing `results`.
- Network arm:
  - A finished file of group `network` exits 2 if it has no row of subtask 9. With a target it also
    exits 2 if it has neither a row of a write nor a subtask 9 row that says why ST9 stopped before
    one: the partition not ready (the missing-VIOS row shares its title but is no stop), an
    unreadable system, partition or baseline, a refused target, or a manual recovery.
  - A file with a row of a network write, but without a name, the create row or the test VLAN, is
    reported as not checked, naming what is missing.
  - A listed network whose VLAN cannot be read is reported, unless its name shows it is not the
    run's.
- ST39 guest route: a failed second read is reported and exits 2. The attempt stays reserved.

### Failure model

1. **Actors and deployments:** a local operator, on a saved file.
2. **Invariants and assets:** no `CLEAN` for the damage above; no needless exit 2; only reads.
3. **Accepted:** a file edited to look undamaged; damage that removes the write rows and leaves
   one that explains a stop; a file without a target that lost its write rows, as older
   versions stopped in more ways; lost `artifacts` outside the network arm.
4. **Covered elsewhere:** damaged rows and dispatch lists (#2522), interrupted runs (#2394), printed
   values (#2596), labels (#2597).

## Success

- Each damaged file exits 2, says what was not checked and prints no `CLEAN`.
- Its undamaged control keeps its exit code, as do other selections with subtask 9, refused and
  interrupted runs, older files, and `network-core`.

## Validation

All are `focused-test`. R: `tests/scripts/test_live_test_recovery.py`; N:
`tests/test_live_network_core.py`.

| Contract | Test; red |
|---|---|
| lost names, per witnessed subtask | R `-k lost_name`; exit 0 or a read |
| missing `results` | R `-k unusable_results`; exit 0 |
| second guest read | `tests/test_live_running_guest.py -k second_read`; exit 0 |
| lost network rows, refusals, target clauses | N `-k "lost or refused or clause"`; exit 0, a read by name, or a control's exit 2 |
| unreadable network entry | R `-k unreadable_network`; no error |
| guide | `tests/test_live_testing_doc.py`; wrong path or flag |
