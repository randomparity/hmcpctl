# Damaged recovery files and unchecked volumes

## Problem

`scripts/live_test_recovery.py` prints `CLEAN` for some damaged results files, and for volumes it
did not look for (#2516).

## Scope

The present checks grow; none is added.

- `pcie.custody_problem`: a `pcie_*` artifact that is neither text nor null is damage in any file, and
  is never used as a name or slot. A recorded marker or a row that only a slot run writes makes
  the file a slot file, whatever its group and dispatch list say. The damaged-row message names no arm.
- `partition.lpar_power_custody_problem` also covers 72 and 73. 41, 72 and 73 each need a
  system name and a volume group name.
- `reporting.is_partial`: a missing marker counts as unconfirmed completion, in recovery and in the
  evidence matrix. This replaces the older-file rule of
  [the #1340 spec](1340-partial-results-readers.md). `recover_document_group` applies it too, because
  `partition-profile-contract` does not check the marker itself.
- When no VIOS lists the volume group, or the file names none, the storage check returns a
  `NotChecked` note. The report prints `NOT CHECKED` and limits the `CLEAN` line to what was checked.
  The exit code does not change.
- Commands that PCIe recovery prints quote each value for one shell. The `-i` argument keeps its
  double quotes when safe.
- `docs/live-testing.md` states the new exits, the check by hand for older files, and that a
  `NOT CHECKED` line leaves volumes unproven.

### Failure model

1. **Actors and deployments:** a local operator who runs recovery on a saved file and pastes the
   printed commands into a POSIX shell. Names in the file and from the HMC are untrusted text.
2. **Invariants and assets:** no `CLEAN` for the damage listed here; no needless exit 2 that holds a
   release window; no pasted value that the shell splits or runs.
3. **Accepted:** a file edited to look undamaged; nothing signs it. HMC attribute syntax in a name
   inside `-i`: the operator reviews each command.
4. **Covered elsewhere:** wrong scalar subtasks and damaged rows in other procedures (#2522);
   interrupted runs (#2394); release routing (#2395). Unowned: a missing system name in
   other files, reported as a follow-up.

## Success

- Each damaged shape above exits 2, names the problem and prints no `CLEAN`; its undamaged control
  keeps its exit code. Files without a `partial` marker exit 2.
- A `lpar-power-core` file whose group no VIOS lists exits 0 with a `NOT CHECKED` line.
- A PCIe command with safe names prints as before; one with a space or `;` parses back to its values.

## Validation

All rows are `focused-test`, in `tests/scripts/` unless named.

| Contract | Test; red |
|---|---|
| slot file and message | `test_pcie.py -k "slot_file or other_files"`; exit 0 or old text |
| 41, 72, 73 names | `test_live_test_recovery.py -k power_file`; exit 0 |
| `partial` marker | `-k complet` there and in `test_live_test_evidence.py`; `CLEAN` |
| `NOT CHECKED`, quoting | `test_live_test_recovery.py -k "unlisted_group or quoted"`; no note, split words |
| guide | `tests/test_live_testing_doc.py`; a wrong path or flag |
