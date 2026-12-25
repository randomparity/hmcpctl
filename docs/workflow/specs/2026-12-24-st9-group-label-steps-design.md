# ST9 recovery checks the port group steps

[Issue #2474](https://github.com/randomparity/hmcpctl/issues/2474) is the second piece of
[#2437](https://github.com/randomparity/hmcpctl/issues/2437). It extends the step table of
the [port label design](2026-12-24-st9-port-label-steps-design.md) to the group steps.
[#2475](https://github.com/randomparity/hmcpctl/issues/2475) adds the [names to
inspect](#names-to-inspect).

## Problem

After ST9 has restored the port label, it creates a vFC port group, probes a duplicate name,
renames the group and removes it. Recovery checks those rows only for their place and kind.
A refused rename, an ineffective removal, a lost group property or an impossible summary can
therefore end in exit 0 or in the wrong exit code.

## The step table

`_group_steps` in `scripts/live_test/recovery/network_labels.py` holds the steps of
`group_label_round_trip` and `rename_and_remove_group` in the arm. They are replayed by the
code that replays the port steps. `N` is the run's test label, `R` is `N-r`, `B` the baseline
groups, and `G` the complete record listed under `N` after the create.

| Step | Call row | Readback | Reply that counts | Groups if reached |
|---|---|---|---|---|
| 1 | create (create) | after create | PASS | `B` and `N: G` |
| 2 | create (duplicate) | after duplicate | verified refusal | `B` and `N: G` |
| 3 | update (rename) | after rename | PASS | `B` and `R: G`, with only the name changed |
| 4 | none, a read alone | before remove | none | as step 3 |
| 5 | remove (remove) | after group remove | PASS | `B` |

Step 1 also needs `G` to be a member record that the arm accepts: this VIOS alone, of kind
`vfc` and type `include`, where a field the HMC omits is allowed. Later steps compare the
whole record, so a field that disappears later does not match. Each readback must also show
the baseline ports, and no group of another kind may hold `N` or `R`. As with the port, the
first step not reached is the last one with rows, and the group is restored when all five are
reached. Step 1 is not reached when the groups could not be read.

### Permitted combinations

This is every way the arm can leave the group stage. "Unmet" lists what the summary's note
names. Every summary of a run that is not restored also has a failed cleanup.

| Last step with rows | Create summary | Update summary | Remove summary | Warning and stop row |
|---|---|---|---|---|
| 1, not reached | unmet: group-created, duplicate-refused | none | none | yes |
| 2, not reached | unmet: duplicate-refused | none | none | yes |
| 3, not reached | only the cleanup | unmet: group-renamed | none | yes |
| 4, not reached (stopped before removal) | only the cleanup | only the cleanup | none | yes |
| 5, reply not PASS | only the cleanup | only the cleanup | unmet: group-removed, groups-equal-baseline | yes |
| 5, reply PASS, not reached | only the cleanup | only the cleanup | unmet: groups-equal-baseline | yes |
| 5, reached | PASS | PASS | PASS | only if the final read differs from the baseline |

`group-removed` follows the reply alone, unlike the port's `label-removed`, because that is
what the arm records. The summaries follow the last readback in the order shown. The group
stage has rows only when the port was restored. Then come the eight final reads and the two
comparisons, as before. Any other row, order or content is one `NOT READ` message and exit 2.

Replies are judged by the rules of the port label design. Only step 2 has a probe, so only
that row may carry `device refused probe`, and only with the refusal text that the arm accepts
for this system, VIOS and `N`. A write the runner rejected before sending it gives exit 2.

## Exit codes after a label write

- **0:** the rows match, both the port and the group are restored, and the final and current
  inventories equal the baseline.
- **1:** the rows match and the current inventory differs from the baseline. The final read
  shows no difference that the current read lacks. If ST9 stopped early, the last readback,
  the final read and the current read must also agree. After a port stop they must hold the
  same ports, with the port off its original, and none of the three may hold `N` or `R`. After
  a group stop they must hold the same ports and groups, with `N` or `R` among the groups.
- **2:** anything else. That includes a failed create that left nothing, and a removal whose
  reply was lost although the group is gone: ST9 did not prove its own cleanup.

A group of this run cannot exist after a port stop, so recovery names it and exits 2 whichever
of the three reads shows it. Until now only the final read was checked.

Findings from the current inventory, the `hmcl-*` scan and the other network checks are
reported whatever the replay says.

## Names to inspect

Each check used to name what it saw itself. A set that timed out and was followed by a failed
final read therefore gave exit 2 without the names. Now one place collects them.

The run's own targets are:

- **Port:** the first port of the verified baseline, if any row of a label write survives.
  Without that baseline it is the port in the run's warning, if the warning is exactly the one
  the arm prints for this VIOS. A port that shows `N` in a verified read is a target too, and so
  is `fcs9999` if its call or readback survives without the verified refusal. If neither
  `N` nor the port is known, a port whose label has the form of a run's label counts as showing
  it. If there is one such label, it is taken for `N`.
- **Groups:** `N` and `R`, if any row of a group write survives. After a port stop, only those
  of the two that a verified read shows.

A saved stage is a verified read if its owners and slots match the original owners and the first
saved mapping. A mismatch with a later mapping row is reported, but the stage still counts. The
current read is verified if its owners and slots are not disputed. The rows of any other read
are not used.

`N` comes from the network rows, the warning or the first readback, as in the replay. From the
network rows or the warning it carries the run's random tag, so `N` and `R` never name another
run's label. If a damaged file leaves only a port label to go by, that can be the label of an
earlier run, and recovery then names that run's port or group. If no VIOS is verified, recovery
names `N`, the port in the warning, `fcs9999` if its probe was sent and, after a group write,
`R`. It says that the VIOS is not verified. `N` then comes only from the network rows or the
warning. For a file without a usable system or partition name, it comes only from the warning.

- **Exit 0** names nothing.
- **Exit 1** names what the current read shows, as before. If the `fcs9999` probe was not
  refused, the port's finding mentions it. A port proven restored is not named.
- **Exit 2 from a label check** names every target that no finding names, in one line. It also
  names any other port or group that differs between two verified reads, middle stages included.

The names are added only when another message or a saved difference already gives exit 2, so
they cannot change the exit code. They ask for inspection and suggest no repair. The messages
about a failed step no longer repeat them.

## Damaged subtask values

`recorded_calls` in `scripts/live_test/recovery/common.py` looks up a saved row's subtask in a
set. A list or an object there raises `TypeError`, and the report is lost with exit 1.

- `recorded_calls` raises `ValueError` with the row's position, not its content.
  `users_witnessed` already runs where that becomes `NOT READ` and exit 2.
- `lpar_inputs_from_document`, its other caller, does not. It reads the other rows, and carries
  the message in `LparResidueInputs` so that `check_test_partition` reports it after its other
  checks. That gives exit 2 whatever else is found.

The damage is looked for first. If the file's `config` or `artifacts` is not an object, nothing
names a partition to read, so only the damage is reported. The unarmed-creation shortcuts, which
can end in exit 0 before any check runs, still see the damaged row and do not apply.
`scripts/live_test_recovery.py` does not change.

## Failure model

- **Actors and deployments:** the operator running recovery after a network run, against the
  same HMC, with a private results file the runner wrote. CI runs it offline.
- **At stake:** a false clean, a leftover that is not named, and a name that points at
  someone else's label. Recovery sends only reads.
- **Accepted:**
  - A group that changes and changes back between two reads is not seen.
  - Another group or port that changes after ST9 stopped in its group steps gives exit 2, even
    if the leftover is plain, because the reads do not agree. The finding is still printed.
  - After a proven removal, a group of this name in the current read alone gives exit 1, as
    any later change does.
  - A file with several consistent edits can pass.
  - After exit 2, a target may turn out to be unchanged: the write was refused or never sent, or
    its restoration was proven before another check failed.
  - A file that lost or changed saved rows can leave a name out, even if another row, read or
    warning still holds it. It can also add a port or group that carries the label of an
    earlier run. The operator then compares the baseline, the saved port and group
    reads, the final rows and the warning, if there is one, by hand.
- **Covered elsewhere:** interrupted runs without a surviving record (#2394).

## Threat model

- **Boundary:** the saved results file and HMC replies, both already read. None is added or
  widened, and no call is added.
- **Actor:** a damaged or hand-edited file, and an HMC trusted to authenticate.
- **Control:** exact titles, types and values. Saved text is never run. Messages name the VIOS,
  the port, the step from the table and group names of the run's own fixed pattern.
- **Out of scope:** a file forged to look sound.

## Success

Each history is made by the scripted arm, alone and after ST2, and judged by the exit code of
`main()`.

- C1: a clean run gives 0, also when the HMC lists no type for any group. Removing one field of
  one group from any one readback of that run gives 2. A type lost for good after the rename
  gives 1.
- C2: the refusal note on any other label write of a clean run, or on the duplicate probe
  without its refusal text, gives 2.
- C3: a changed or failed read before removal leaves no removal row; adding a removal call or
  summary gives 2.
- C4: each group write refused, ineffective, accepted unexpectedly or lost gives 1 when a group
  is left and 2 when none is. With one read, warning, stop row or label row of such a run
  damaged it gives 2. A rejected dispatch gives 2.
- C5: removing, repeating or altering the title, subtask, status, result or note of any one
  label row of a clean run gives 2. The clean run is also made with the HMC's native
  `HSCLC3A2` refusal.
- C6: a group of this run after a port stop gives 2 and is named, whether the last, the final
  or the current read shows it. A list or an object as a row's subtask gives 2 with a report.
- C7: a set or create that is lost, followed by a failed final read, a failed current read or
  both, gives 2 and names the port, or `N` and `R`. The same holds when one of the
  baseline read, the warning or a call row is lost, or when the owners are disputed. A lost
  label read of a clean run gives 2 and names both. Clean runs name nothing.
