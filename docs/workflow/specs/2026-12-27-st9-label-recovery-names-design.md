# ST9 label recovery names what the file shows

## Problem

For a damaged results file, recovery of the ST9 label steps can leave out a port, group or label
that the file still holds, or name one from an earlier run
([#2597](https://github.com/randomparity/hmcpctl/issues/2597)). It also misses a group of another
kind that took the run's name after ST9 ended.

## Scope

Only `scripts/live_test/recovery/network_labels.py` changes. It already owns these names, so no
ownership moves. The rules are in [Names to
inspect](2026-12-24-st9-group-label-steps-design.md#names-to-inspect). In short:

- **C1:** if ST9 wrote a label, a group of another kind that holds `N` or `N-r` in the current
  listing gives exit 2.
- **C2:** a later readback or the arm's warning also counts as evidence of a write. `N` comes from
  the network rows, the warning or, without both, any later verified read. A printed port or
  group name is cut after 32 characters.
- **C3:** a label that the baseline shows is not `N` unless a network row or the warning says so.
  If the baseline is lost and ST9's comparison row says that the final read equals it, the final
  read stands in for it.
- **C4:** the group label design is corrected in place. The guide changes only where it became
  wrong.
- **C5:** the replay, its exit codes and its messages do not change. No HMC call is added.

### Failure model

- **Actors and deployments:** the operator running recovery with a private results file; CI,
  offline.
- **At stake:** a leftover that is not named, and a name that points at another run's label.
- **Accepted:**
  - The baseline, the network rows and the warning are lost, and no comparison row proves the
    final read equal. An earlier label can then be taken for `N`. The line only asks for
    inspection.
  - A name that survives only in a row of another kind, such as refusal text, is not used.
  - Several consistent edits to one file.
- **Covered elsewhere:** other damaged files (#2522, #2595), interrupted runs without a record
  (#2394), hardware (#2279).

## Success

Each case runs the scripted arm, and recovery of the same file before the damage is the control.

## Validation

All are `focused-test` in `tests/test_live_network_arm.py`, seen to fail first:

- C1: another kind of group with `N` or `N-r` gives 2; one with another name gives 0.
- C2: both rows of a write lost; `N` left in one port read; no partition name and no warning; a
  port number of 100 digits.
- C3: the warning lost after a refused first write; the baseline port row, or its first entry,
  lost.
- C5: the existing label tests pass unchanged. A run cut off after the set call, its readback or
  the create readback keeps its exit code and names.
- C4: `task-test-not-applicable`: prose. The link check and the review cover it.
