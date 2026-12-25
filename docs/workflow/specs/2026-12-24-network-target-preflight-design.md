# Preflight and ST2 check ST9's approved target

[Issue #2499](https://github.com/randomparity/hmcpctl/issues/2499) is the second part of
[#2389](https://github.com/randomparity/hmcpctl/issues/2389). The setting, the check and its rules
are in [the first part's design](2026-12-24-st9-approved-target-design.md) and do not change.

## Problem

A wrong switch, VLAN or partition in `LIVE_TEST_NETWORK_TARGET_JSON` is found only when ST9
refuses, inside the authorized live run. Preflight prints the VLAN range whatever the setting
holds, and ST2 lists the network without comparing it with the target.

## One collection of readings

`read_target` in `scripts/live_test/arms/network.py` makes the eight reads that `Readings` lists,
with the registered tools ST9 uses, and returns them. The `lssyscfg` command text and its parser
are shared with ST9. The caller passes a function that turns each result into data. ST2's records
the result and returns `None` for a failed read, which `check` refuses. Preflight's refuses there.
ST9 keeps its own collection: its reads also feed its baselines and are spread over its steps.

## ST2

When the setting is present, ST2 ends by making these reads again and recording each as a
`<tool> (approved target)` row. One `network target` row follows: PASS, or FAIL with the text
ST9's refusal has. The rows come after ST2's existing rows and before any ST9 row. Recovery
ignores ST2 rows with these names, and the results matrix treats them as plain outcomes. They
prove no operation, so none is a verified observation.

A refusal does not stop the run. ST9 makes its own check before its first write, on newer reads.
This holds in each selection that runs ST2, so in round2 a set target that does not match is a
FAIL row too.

## Preflight

Preflight checks the target when the setting is present and the selection runs ST2: `network`,
`round2`, `all`, and the default of every arm. Every selection that runs ST9 also runs ST2.

- It reads through `runner.served_client`, the composition a live run and recovery use, so the
  replies have the shapes ST9 sees. A wrapper around the client passes on only tools the catalog
  marks as `read`, and `hmc_run_command` only with the one shared `lssyscfg` text. The calls are
  fixed already; the wrapper keeps a later edit to the shared collector from writing here.
  That one listing uses the HMC's command channel (SSH); the other reads use REST.
- **Match:** it says so and goes on to today's last line.
- **Refusal:** it prints the difference and exits 2, the code of the existing hardware refusals.
  It does not print "the runner would start". An HMC that cannot be reached is a refusal here,
  although the envelope and provision VLAN probes stay advisory.
- **Failed read:** the first one ends the check, because a timeout can take minutes and no later
  read can change the refusal. The refusal names the tool. The error text can hold the HMC's
  address, so it is not printed, and logging is off during the reads: the in-process server
  would log each failure to stderr with a traceback.
- **`--skip-hardware`:** it says the target was NOT checked and exits as today. It contacts no
  HMC, and the template refusals and verdicts it exists for still apply.
- **Configuration or credentials that fail** still exit 1, before any read.
- The network arm's text names the approved VLAN and switch in place of the range. A release
  window prints the same table, but it refuses to start with this setting (#2395).

Without the setting, neither preflight nor ST2 makes a new call or prints or records a new line.

## Failure model

- **Actors and deployments:** the operator running preflight and the live arms from a private
  checkout, against a shared HMC.
- **At stake:** a false pass, which the operator would trust when authorizing a live run; and a
  write from preflight.
- **Accepted:**
  - The system can change after preflight or ST2 reads it. ST9 checks again before it writes.
  - ST9 also stops for reasons the check does not cover, such as an ambiguous vSCSI listing.
    Preflight does not predict them, as it does not today.
  - ST9 reports a partition that is not inactive as a SKIP before it reaches the check, where
    preflight and ST2 report a refusal. No path writes.
  - An HMC that cannot serve its console record (HTTP 500, #880) refuses each time.
  - Refusals print identifiers the HMC returned to the operator's terminal. They go through the
    redaction that ST9's row gets, which removes host names but not bare IP addresses.
- **Covered elsewhere:** later writes and readback (#2390), release dispatch (#2395), storage
  slots (#2407), interrupted runs (#2394).

## Threat model

- **Boundaries:** none added. Preflight's existing HMC connection carries more reads.
- **Actors:** the operator is trusted but can mistype. The HMC authenticates but may send
  incomplete or contradictory listings.
- **Controls:** the first part's rules on every reading; the read-only wrapper on every call
  preflight's check makes.
- **Out of scope:** a hostile HMC returning consistent false listings.

## Success

- C1: for each kind of refusal, preflight exits 2, names the reading that differs and sends only
  reads of the eight. The wrapper refuses a write tool and any other command.
- C2, C6: the same constructed readings give preflight, ST2 and ST9 the same verdict, for a valid
  target and for each refusal in the first part's tests. ST2 gives the text of `check` itself.
  Preflight does too unless a read failed, and ST9 unless one of its earlier stops comes first.
- C3: each of the eight reads failing alone, and a client that cannot connect, are refusals.
  Through the real served client, a failed read prints the HMC's address on neither stream.
- C4: the network text names the approved VLAN and switch and not the range.
- C5: without the setting, ST2's calls and rows, and preflight's calls, output and exit code, are
  today's.
- The guide describes the check, its exit code, `--skip-hardware` and ST2's rows.
