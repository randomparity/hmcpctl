# Recovery rows that no check covers

## Problem

`scripts/live_test_recovery.py` skips a results row with a wrong subtask, a row that its dispatch
list does not explain, and some damaged slot markers, and can then print `CLEAN` (#2522).

## Scope

- `common.row_problem` is the one row check. It names, by position, each row whose subtask is not a
  number that the runner writes (`runner.SUBTASKS` and `st42_history.CHILD_ROWS`), and each row
  that `run.subtasks` does not explain; an empty or unreadable list explains none. It also reports
  `results` that is not a list. `recorded_calls` skips the first kind. The media check's own message
  goes.
- Generic recovery reports the problem and runs its other checks. `recover_document_group`, the
  paging, statistics, ST39 guest, ST46 and ST42 routes print it on stderr, and none exits 0 with
  one. The guest route prints it only after it has reserved the attempt. A stop for missing
  credentials or a failed read prints it too.
- ST59 and ST76 without a system name report that beside the other problems.
- `CHILD_ROWS` gains the rows of shared functions: 25 writes 29, 30 and 34; 72 and 73 write 41. The
  saved ST42 file check reads the same table, and those rows are valid there too.
- Activation-source files (their group, an empty list) may hold that arm's own text labels.
- `pcie.custody_problem`: a row of 35 that is no skip shows a selected slot. The fixture name is the
  saved prefix and the marker. The baseline must parse as `io_slots`.
- `docs/live-testing.md` explains the new line.

### Failure model

1. **Actors and deployments:** a local operator who runs recovery offline on a saved file.
2. **Invariants and assets:** no `CLEAN` for the damage above; no needless exit 2 that holds a
   release window.
3. **Accepted:** a file edited to look undamaged, or damage that leaves another valid number of the
   same dispatch; nothing signs the file. Rows 47 and 48 under 39: one check covers all three.
   ST63, ST68, ST69 and packet files hold no runner rows. No runner omits `results`.
4. **Covered elsewhere:** lost system names and network rows (#2595), printed values (#2596), label
   names (#2597), interrupted runs (#2394).

## Success

- Each damaged shape in Scope exits 2, names the row or marker and prints no `CLEAN`.
- Its undamaged control keeps its exit code, as do child rows and activation-source files.

## Validation

All are `focused-test`, in `tests/scripts/`. The first covers generic, groups, paging, statistics,
ST39 guest, ST46, ST42, ST59, ST76 and stops.

| Contract | Test; red |
|---|---|
| unusable rows | `test_live_test_recovery.py -k unusable`; exit 0 or no row named |
| unexplained rows, child rows | the same file, `-k "outside_the_dispatch or child_row"`; exit 0 |
| activation source | the same file, `-k records_no_dispatch`; exit 0 for a damaged label |
| slot rows, markers | `test_pcie.py -k "slot_file or slot_fixture or other_files"`; exit 0 or 1 |
| guide | `tests/test_live_testing_doc.py`; a wrong path or flag |
