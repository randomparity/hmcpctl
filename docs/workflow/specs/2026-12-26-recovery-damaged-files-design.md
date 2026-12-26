# Damaged recovery files and unchecked volumes

## Problem

`scripts/live_test_recovery.py` prints `CLEAN` for some damaged results files, and for volumes that it
did not look for (#2516).

## Scope

The present checks grow; no second check is added.

- `pcie.custody_problem`: the four `pcie_*` artifacts must be text or null. It judges a file that
  holds a passed slot selection row, whatever its group and dispatch list say. Other
  values are never used as a name or slot. The damaged-row message names no arm.
- `partition.lpar_power_custody_problem` also covers subtasks 72 and 73. All three need a
  system name and a volume group name.
- `reporting.is_partial`: only `run.partial` equal to `false` confirms completion. A missing marker or
  `run` object reads as "completion unconfirmed" in recovery and in the evidence matrix. This replaces
  the older-file rule of [the #1340 spec](1340-partial-results-readers.md).
- When no VIOS lists the named volume group, the storage check returns a `NotChecked` note.
  The report prints it as `NOT CHECKED` and limits the `CLEAN` line to what was checked. The exit code
  does not change.
- Commands that PCIe recovery prints quote each value with `shlex.quote`. The `-i` argument keeps its
  double quotes when safe.
- `docs/live-testing.md` states the new exits, the check by hand for older files, and that a
  `NOT CHECKED` line leaves volumes unproven.

### Failure model

1. **Actors and deployments:** a local operator who runs recovery on a saved file and pastes the
   printed commands into a POSIX shell. Names in the file and from the HMC are untrusted text.
2. **Invariants and assets:** no `CLEAN` for the damage listed here; no needless exit 2 that holds a
   release window; no pasted command that does something else.
3. **Accepted:** a file edited to look undamaged; nothing signs it. HMC attribute syntax
   inside `-i`, such as a comma in a name: the HMC refuses it.
4. **Covered elsewhere:** wrong scalar subtasks and the procedures of other groups (#2522);
   interrupted runs (#2394); release routing (#2395).

## Success

- Each damaged shape above exits 2, names the problem and prints no `CLEAN`; its undamaged control
  keeps its exit code.
- Files without a `partial` marker exit 2. All other undamaged files keep their exit codes.
- A `lpar-power-core` file whose group no VIOS lists exits 0 with a `NOT CHECKED` line.
- A PCIe command with safe names prints as before; one with a space or `;` parses back to its values.

## Validation

| Contract | Mode |
|---|---|
| slot marker type, selection row | `focused-test`: `tests/scripts/test_pcie.py -k "slot_file or other_files"`; red: exit 0 or 1 |
| 41, 72, 73 names | `focused-test`: `tests/scripts/test_live_test_recovery.py -k power_file`; red: exit 0 |
| `partial` marker | `focused-test`: `-k complet` there and in `test_live_test_evidence.py`; red: `CLEAN` |
| `NOT CHECKED` note | `focused-test`: `-k unlisted_group`; red: no note |
| command quoting | `focused-test`: `-k quoted`; red: split words |
| guide text | `task-test-not-applicable`: prose that no program reads |
