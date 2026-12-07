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
