# ST9 recovery checks native adapter rows

[Issue #2472](https://github.com/randomparity/hmcpctl/issues/2472) is the
recovery half of the [native slot check](2026-12-24-st9-native-slot-check-design.md)
that ST9 makes since #2471. Comparing owners across sources is
[#2407](https://github.com/randomparity/hmcpctl/issues/2407).

## Problem

Recovery compares REST adapters and never looks at the native vSCSI and vFC
listings ST9 saved. It cannot read the vFC listing afresh either, because
`hmc_list_fc_ports` is not on its read allowance. A results file with a bad
native row can therefore end in exit 0.

## The check

`scripts/live_test/recovery/network.py` applies `network_native.checked`, unchanged,
to the saved rows and to one fresh listing of each kind. Each problem below joins the
`NOT READ` message, naming the saved row or the fresh listing, and makes recovery
exit 2. The other network checks still run.

### Which saved rows count

ST9 records native rows under a fixed set of titles: the vSCSI and vFC tools, each
with the read's label. Recovery takes:

- every row with one of those titles;
- a row whose title mentions `(vSCSI adapter` or `(vFC adapter`;
- a row of ST9, or without a usable subtask number, that names `hmc_list_fc_ports` or
  whose data has the shape of native slot rows.

A row taken by the last two rules, or recorded under a subtask other than 9, has a
malformed label and holds recovery. ST2's own `hmc_list_fc_ports` rows are left out,
as ST9 does not use them.

### What a saved row must hold

- PASS: a sound listing. vSCSI is text, or a list of all lines. vFC is a list of rows.
- FAIL with text: the read failed. One of the four vFC refusal messages, or text with
  the shape of native rows, is a bad listing. Any other failure is not, because ST9
  took nothing from that read.
- Anything else holds recovery.

The recorder cuts text at 2,000 characters, so a sound vSCSI listing from a system
with many adapters is saved cut. ST9 saves its label-owner reads whole. When one of
those, or recovery's fresh listing, begins with the cut text, recovery checks that
whole copy in its place. Otherwise it holds and says the saved listing was cut. The
arm is not changed.

### Fresh listings

Recovery reads both kinds when the file has a native row, subtask 9 was dispatched,
the artifacts block is present, and the system and partition names are valid. What the
saved rows hold makes no difference. It sends the arm's own `lshwres` listing and
`hmc_list_fc_ports`, which joins the read allowance. The label check already reads the
same `lshwres` listing, so the two checks share one reply.

- If the names or the envelope are invalid, recovery holds without a call, as it does
  for the other ST9 evidence. It still names the bad saved rows.
- If the label checks' selector rule refuses the system name, recovery makes neither
  native read and holds. The other checks still run.
- A vFC refusal is a bad listing and holds.
- Any other failed read holds, unless every saved read of that kind also failed and a
  REST baseline of that kind was saved. ST9 then took no slot of that kind, and the
  REST comparison covers the partition's own adapters. Only vFC can meet this.
  Recovery exits 0 for such a file today, and an existing test pins that. If anything
  else holds recovery, the failed read is named too.

## Failure model

- **Actors and deployments:** the operator running recovery after a network run,
  against the same HMC, with a private results file the runner wrote.
- **At stake:** a false clean. Recovery sends only reads.
- **Accepted:**
  - A saved bad row holds that file for good, even after the HMC is repaired. The
    message then also names each fresh listing that is bad or could not be read.
  - A cut listing with no matching whole copy holds, even on a clean run. That needs an
    adapter to change among its first 2,000 characters before the label reads, and again
    or still by the time of recovery.
  - A whole copy proves the cut listing's first 2,000 characters, not its tail at the
    earlier read. Since #2471 the arm checks that tail itself. In an older file, a bad
    tail that is gone from the matching copy passes.
  - A vFC listing that neither ST9 nor recovery could read gives exit 0 without a
    message, under the exception above. The live-testing guide says so.
  - A native row that is missing, or that has lost both its title and its shape, is not
    noticed (#2394).
- **Covered elsewhere:** agreement of owners and ports across sources (#2407), label
  recovery (#2428), bounds on REST fields (ADR 0495).

## Threat model

- **Boundary:** the saved results file and HMC output, both already read by recovery.
  The read allowance widens by one listing tool.
- **Actor:** a damaged or hand-edited file, and an HMC trusted to authenticate but not
  to print sound rows.
- **Control:** the shared check, before any conversion. The system name enters the
  `lshwres` command quoted, after the selector rule, and the allowance refuses shell
  metacharacters. Printed titles are cut to 80 characters.
- **Out of scope:** a file forged to look sound.

## Success

- C1: a bad saved row and a bad fresh row, tested separately for both kinds, each give
  exit 2 and name the listing and the row. So does a saved vFC refusal.
- C2: with a bad saved row of either kind, both fresh reads are made.
- C3: a damaged title on a native row of either kind, or a wrong subtask, gives exit 2.
- C4: `hmc_list_fc_ports` is allowed. The refusals of mutating calls keep their tests.
- A fresh read that fails gives exit 2 when a saved read of that kind passed.
- C5: these tests go through `main()` and the registered tools over scripted SSH, with
  TLS verification on. A clean run is the control and exits 0, also with a listing
  longer than 2,000 characters.
- C6: the three documentation sentences are corrected.
