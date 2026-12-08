# ST77 console-free directed netboot

Issue: #2033. Scope token `q2033-512f8478`.

## Problem

The second live ST77 attempt held a sealed console on the partition while it
submitted the directed PowerOn. The HMC job failed with `REST0293`: its netboot
utility "cannot connect to" the partition terminal. The IBM `lpar_netboot`
reference documents a force-close flag for that terminal
(`docs/refs/hmc-commands-p11/commands/lpar-netboot.md:77`). The PowerOn job has no
equivalent parameter.

On `main` the arm already opens its passive console only after the directed job
reaches a terminal status and the partition reads `running`. The end-to-end
simulation pins that order: every console open asserts the directed `PUT` and
terminal poll happened first (`tests/lpar/test_netboot.py`, `Session.__aenter__`).
Three gaps remain:

- Readiness requires `running` on the first read after the terminal status. The
  partition can still be `starting` or `open firmware` at that read.
- The guest witness requires the kernel `Linux version` and `Kernel command line`
  lines. Both are printed early. If the console attaches after them, a booted
  guest is classified `missing` and the single attempt fails.
- A console-held failure is reported only as a generic `ValueError`.

## Design

1. **Readiness polling.** `running()` reads only the partition state
   (`hmc_get_lpar_state`), every 2 s, while the state is `starting` or
   `open firmware`. The existing readiness timeout (directed terminal + 60 s)
   bounds the loop. It then runs the unchanged
   `_baseline(required_state="running")` comparison once. Any other state fails
   in that comparison.
2. **Graded guest witness.** `netboot_guest.guest_result` gains the value
   `initramfs-only`. It is returned only when the stream contains no kernel,
   command or firmware event and contains exactly one CentOS Stream 9 banner, and
   nothing contradicts it. Every other classification is unchanged. In
   particular, firmware lines without kernel lines remain `missing`: a console
   that saw firmware output was attached in time to see the kernel lines too.

   The arm and recovery accept `verified` or `initramfs-only` (`WITNESSED`). The
   guest row already records `guest_result`, and recovery checks it against the
   capture. The witness row drops its `network_kernel_and_image` field, and
   recovery requires `facts.guest_result in WITNESSED` there.
   `package_source_verified` remains `verified`-only.
3. **Console-held diagnostic.** `netboot_jobs.console_conflict(entry)` is true when
   the job's string leaves, taken together, contain both `REST0293` and
   `cannot connect to`. The real leaf layout was never captured, so the match is
   deliberately leaf-agnostic. When the directed outcome failed and
   `console_conflict` is true, the arm raises
   `ConsoleConflict(ValueError)`. Its witness FAIL row text is exactly
   `netboot_jobs.CONSOLE_CONFLICT`:

   > ST77 directed PowerOn failed with REST0293: a virtual terminal was open on
   > the partition during the job. The operator must close it (rmvterm) before
   > any later attempt. This attempt is spent; a retry needs fresh authorization.

   Recovery prints that text in two cases: the WITNESS FAIL row equals it, or
   the directed job readback matches.
4. **Runbook.** The ST77 section is updated in three places:
   - It describes the graded witness: `initramfs-only` does not verify the guest
     `ip=`, the boot image or the stage2 URL.
   - It adds a capture step immediately after recovery. Run
     `lssvcevents -t console -i <minutes since the attempt began>` and write the
     output to a mode-0600 file in the attempt directory. That file is never
     published or transcribed.
   - It notes `terminal_to_ack_seconds` for diagnosing a `missing` result.
5. **Directed echo name.** A captured live directed job entry shows that the HMC echoes a
   netboot PowerOn, submitted to `/do/PowerOn`, as `OperationName` `PowerOn2`.
   `check_directed_echo` accepts exactly `PowerOn2` on the receipt, on polls and
   on the recovery readback. An echo of `PowerOn` or any other name fails closed.

## Failure model

1. Actors and deployments: one local operator runs the named ST77 arm against a
   lab HMC under the campaign lease. CI runs the offline tests.
2. Invariants and assets:
   - One first-use directed activation.
   - The partition's disk, NIC and profile.
   - Private evidence custody: no HMC text in results rows or recovery output.
3. Accepted failure classes:
   - **An `initramfs-only` result proves less.** It proves that a CentOS Stream 9
     installer initramfs booted on the attested first-use disk after a directed
     job whose HMC parameters were echo-verified. It does not prove the
     settings the boot server served (`ip=`, boot image, stage2). The grade is
     recorded distinctly, and the runbook says so.
   - **The banner can be printed before the console acknowledges.** The result
     is then `missing`. This is accepted for this attempt; no live timing exists
     to design against. The private capture, `terminal_to_ack_seconds` and the
     console-event log are retained for diagnosis.
   - **A foreign terminal opened during the job still fails it.** The diagnostic
     names the cause. The arm never closes terminals.
4. Covered elsewhere: the boot-server assignment and its re-confirmation belong to
   the operator. Product PowerOn behavior belongs to #868.

## Success

- The existing ordering assertion bites when the console opens before the
  `PUT`. This is shown by a temporary mutation, then restored.
- A partition reading `starting` and then `running` passes readiness. One that
  stays in `open firmware` past the readiness deadline fails.
- A banner-only capture passes as `initramfs-only`. Firmware plus banner stays
  `missing`. Every existing `mismatch` case in `tests/test_live_netboot_guest.py`
  stays `mismatch`.
- A failed `REST0293` "cannot connect to" job yields exactly `CONSOLE_CONFLICT`.
  The FAIL row and the recovery output both carry it, without the partition name.
- Exactly one live ST77 attempt runs on the final reviewed, pushed commit. The
  sequence is preflight, the arm, recovery, the console-event capture, then
  filtered evidence. Any outcome ends the attempt with no retry.

## Amendment: installer-only witness (#2099)

### Problem

A live run of `e6a57d641` attached its console 18 s after the directed terminal, after the
kernel and initramfs lines: the witness graded `missing` despite the installer's prompt.

### Scope

`guest_result` gains a third passing grade, `installer-only`; `WITNESSED` (design
item 2) lists it, so the arm and recovery accept it. `package_source_verified`
stays `verified`-only. Two events, shaped from that run's private capture:

- `welcome`: the post-switch-root banner `Welcome to CentOS Stream 9!` once
  color codes are removed. It ends with two carriage returns.
- `anaconda`: `anaconda <version> for CentOS Stream 9 started.`, version in the
  dracut version alphabet, optionally preceded by terminal control sequences
  (`ESC [ ... <letter>`). An anaconda line for another distribution, or a welcome
  line naming another one with a release number (` <digit>`), is `mismatch`.

Every line loses all trailing carriage returns before matching, not just one.
Event order is `kernel`, `command`, `banner`, `welcome`, `anaconda`. A repeated or
out-of-order event, or firmware after any event, is `mismatch` before any grade.

- `verified` and `initramfs-only` keep their rules; later in-order, unrepeated
  `welcome` and `anaconda` events do not change them.
- `installer-only`: no firmware, kernel, command or banner event, and `welcome`
  then `anaconda`. Otherwise `missing`: `welcome` alone is an installed boot.

#### Failure model

1. Actors and deployments: unchanged.
2. Invariants and assets: unchanged; a passing grade still excludes a disk boot.
3. Accepted failure classes:
   - **`installer-only` proves no more than `initramfs-only`.** It shows a CentOS
     Stream 9 installer reached stage 2 after the echo-verified directed job, on
     an attested first-use disk holding no CentOS install. It does not verify
     `ip=`, the boot image or the stage2 URL.
   - **The start line can print before acknowledgement**, or another release can
     word it differently. Both grade `missing`; an `anaconda <token> for <text>
     started.` line that is not the CentOS Stream 9 shape is `mismatch`.
4. Covered elsewhere: live acceptance is #2099; attach latency and product PowerOn have no owner.

### Success

- A capture of the observed shapes, with synthetic values, grades `installer-only`.
- `welcome` alone and firmware before `welcome` stay `missing`. Firmware after it,
  `anaconda` before it (also after a banner), a repeated `welcome`, or either line
  for another release (welcome only with a release number) is `mismatch`. Existing
  `tests/test_live_netboot_guest.py` grades hold.
- An end-to-end fault where the console attaches at the installer passes the arm
  and recovery, with `package_source_verified` false.

### Validation

- Grades: `focused-test`, `tests/test_live_netboot_guest.py`; the installer-only,
  doubled-carriage-return and contradiction cases fail before the change.
- Arm and recovery acceptance: `focused-test`, a `late-installer` fault in
  `tests/lpar/test_netboot.py`; the arm fails before `WITNESSED` lists the grade.
- Runbook text: `task-test-not-applicable`; prose with no executable consumer.

### Recovery of run directories recorded before #2099 (#2113)

Recovery recomputes the guest grade from the stored private capture with the
current classifier and compares it with the recorded `guest_result`. A run
recorded before #2099 can hold a capture that graded `missing` then and grades
`installer-only` now. Recovery reports that as a contradiction: the witness is
not accepted, the stage failure keeps the verified job prefix, and job recovery
and operator-assignment restoration proceed unchanged.

Decision: recovery compares against the current classifier and does not stamp or
read a classifier version. The recorded grade of such a run was a failed
attempt, and the fail-closed contradiction directs the operator to the private
capture rather than silently re-grading a spent attempt. A version stamp would
add a persisted field and a second reading path for a case that cannot produce a
passing witness.
