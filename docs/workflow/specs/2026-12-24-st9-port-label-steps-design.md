# ST9 recovery checks the port label steps

[Issue #2473](https://github.com/randomparity/hmcpctl/issues/2473) is the first piece of
[#2437](https://github.com/randomparity/hmcpctl/issues/2437). The
[skip check](2026-12-23-st9-label-skip-proof-design.md) covers runs that wrote no label.
[#2474](https://github.com/randomparity/hmcpctl/issues/2474) adds the group steps next.

## Problem

After ST9 has written a port label, recovery compares the baseline, final and current
inventories. It does not look at the calls, readbacks and summaries between them, so a
missing or impossible summary, or a refusal note on an ordinary write, can end in exit 0.
An earlier attempt judged summaries, notes and skip reasons in separate checks and kept
missing combinations.

## The step table

`scripts/live_test/recovery/network_labels.py` holds one table, taken from
`fc_port_label_round_trip` in the arm, and replays the saved rows against it. The first
port in the baseline is the port written. `T` is the run's test label, `O` the port's
original label.

| Step | Call row | Readback | Reply that counts | Port's label if reached |
|---|---|---|---|---|
| 1 | set (test label) | after set | PASS | `T` |
| 2 | set (absent port) | after absent port | verified refusal | `T` |
| 3 | remove (remove) | after remove | PASS | empty |
| 4, only if `O` is not empty | set (restore) | after restore | PASS | `O` |

A step is reached when its reply counts, and its readback equals the baseline ports with
only that label changed and the baseline groups unchanged. As in the arm, a readback in
which a group of another kind holds `T` or `T-r` does not reach the step. The first step
that is not reached is the last one with rows. The port is restored when every step is
reached.

Everything else follows from the steps reached:

| Rows, in order | When | Content |
|---|---|---|
| eight baseline reads | always | a baseline the arm would write to |
| call, eight readback rows | each step up to the first not reached | above |
| set summary | always | `label-set`: step 1, `unknown-port-refused`: step 2, `labels-equal-baseline` and cleanup: restored |
| remove summary | step 2 reached | `label-removed`: step 3, `labels-equal-baseline` and cleanup: restored |
| group rows | restored, and only then | start with the group create; no port write, port summary or port-step readback among them |
| eight final reads, two comparisons | always | each comparison agrees with the saved inventories |
| warning, stop row | not restored, group summary failed, or final differs from baseline | the arm's exact warning |

The rows must be adjacent, in this order, each once, after the vFC adapter stage. Summary
status and note are computed with the runner's own `grade_assertions`. Any difference is
one `NOT READ` message and exit 2.

### Replies

- PASS with no note is a success. On the absent-port step it means the probe was accepted.
  Its payload is not read, because the readback decides.
- PASS with `device refused probe` is valid on the absent-port step only, and only when
  its text is the refusal that the arm accepts for this system, VIOS, `T` and `fcs9999`.
  The recorder redacts host names, so the expected text is redacted before comparing.
- FAIL is the HMC's refusal or a lost reply. The readback says what happened.
- FAIL whose text is the runner's own dispatch problem, which starts with the tool's name,
  is a write the runner rejected. It always gives exit 2.
- Anything else is contradictory.

### The test label

`T` comes from the warning if there is one, otherwise from the first readback. If the
network rows prove the run's tag, it must be the same.

## Exit codes after a port write

- **0:** the rows match the table, the port is restored, and the current inventory equals
  the baseline. The final read must equal it too.
- **1:** the rows match the table and the current inventory differs from the baseline. The
  final read must show no difference that the current read lacks. If
  the port was not restored, the last readback, the final read and the current read must
  also hold the same ports, with the written port off its original.
- **2:** anything else. That includes a first write that the HMC refused without effect:
  nothing is left, but the arm did not prove a restoration and printed its warning.

Findings from the current inventory, the `hmcl-*` scan and the other network checks are
reported whatever the replay says.

A removal that reports success and leaves the label fails step 3 on its readback, so it
reaches exit 1 when the reads agree.

## Native rows and messages

Three gaps left by #2472 and #2406, in `scripts/live_test/recovery/network.py`:

- A row of ST9, or without a usable subtask, that names a vSCSI or vFC adapter listing
  counts as a native row even without its opening bracket, and holds recovery.
- The saved vFC refusal text is printed escaped.
- Tests cover slot numbers 65534, 65535 and one of 4,301 digits, for both kinds, saved and
  fresh. The accepted range stays as `network_native` has it.

## Failure model

- **Actors and deployments:** the operator running recovery after a network run, against
  the same HMC, with a private results file the runner wrote. CI runs it offline.
- **At stake:** a false clean. Recovery sends only reads.
- **Accepted:**
  - A label that changes and changes back between two reads is not seen.
  - Drift on another port during a failed attempt gives exit 2, even if the leftover is
    plain, because the reads do not agree. The finding is still printed.
  - Group rows between the port summaries and the final read are checked only for their
    place and kind (#2474). A failed group summary explains a warning.
  - A file with several consistent edits can pass.
- **Covered elsewhere:** inspection guidance (#2475), interrupted runs without a surviving
  record (#2394), native slot rows (#2472).

## Threat model

- **Boundary:** the saved results file and HMC replies, both already read. None is added
  or widened, and no call is added.
- **Actor:** a damaged or hand-edited file, and an HMC trusted to authenticate.
- **Control:** exact titles, types and values. Saved text is never run. Messages name the
  VIOS and the step from the table, not text from the file.
- **Out of scope:** a file forged to look sound.

## Success

Each history is made by the scripted arm, alone and after ST2, and judged by the exit code
of `main()`.

- C1: a clean run gives 0 with an empty and a non-empty original. Removing, repeating or
  altering the title, subtask, status, result, note or readback content of any one port
  label row of those runs gives 2.
- C2: the refusal note on any other port write, or without the refusal text, gives 2.
- C3: each step refused, ineffective or accepted unexpectedly gives 1 when a label is left
  and 2 when none is; with one read contradicted it gives 2. A rejected dispatch gives 2.
- C4: a group row after failed port cleanup gives 2, and an independent `hmcl-*` group is
  still named.
- C6: the three gaps above.
