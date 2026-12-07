# ADR 0396: Run local macOS pytest with four workers owned by process group

## Status

Proposed (2026-12-07); operator acceptance pending review. Extends
[ADR 0208](0208-bounded-pytest-evaluation.md) to macOS without changing its Linux decision.

## Context

On macOS, `just test` runs serially: ADR 0208 admits workers only where Linux exposes a
child subreaper and `/proc`. On an 18-CPU, 128 GiB Apple M5 Max at 81907f77, the serial
suite (30,254 tests) took 1,344–1,433 s. That is close to the runner's 1,500 s timeout,
and one earlier `just test` exceeded it. Single screening runs with pytest-xdist loadfile
gave the following results. Every run kept the same test identities and per-file
coverage:

| Workers | Wall time | Peak summed RSS |
|---|---|---|
| 2 | 788 s | 4.6 GB |
| 4 | 428 s | 5.8 GB |
| 8 | 248 s | 8.1 GB |

macOS has no child subreaper and no `/proc` child inventory. On this platform, a
timed-out or interrupted serial run stops only the direct pytest child.

## Decision

On macOS, run four loadfile workers when `os.cpu_count()` reports at least four CPUs and
the host has at least 16 GiB of physical memory. Otherwise run serially; `--serial` still
selects the original path. Admission also requires the same single-thread and default
`SIGCHLD` conditions as ADR 0208.

Ownership is the fresh pytest session's process group:

- SIGINT is forwarded once to that group, keeping ADR 0208's diagnostic window.
- Cleanup sends TERM, then KILL, to the group within the existing 3 s grace per signal.
- Cleanup finishes only when libproc (`proc_listpids` with `PROC_PGRP_ONLY`) reports the
  group empty and the leader has been reaped.
- Until it is reaped, the leader keeps the group ID from being reused; afterwards, the
  remaining members do.
- macOS answers EPERM when the group's only member is a zombie leader; cleanup treats
  that as a group with nothing left to signal.

Linux behaviour, its two-worker limit and its admission rules are unchanged.

## Consequences

- Local macOS runs shorten from about 23 minutes to about 6–7. Two interleaved
  confirmation pairs measured 1,367–1,434 s serial against 382–385 s with four workers
  (72.6% median gain, peak 6.0 GB); `just test` then passed in 352 s.
- Success output reports `workers=4`.
- Descendants that a test starts in a nested session or process group leave the owned
  group, so the runner cannot reap them. They remain the responsibility of the test
  that created them, just as with today's macOS serial stop. That stop never reached
  them either, so this is no weaker than the current macOS behaviour.
- Physical memory is an admission condition, not a reservation: macOS exposes no cheap
  equivalent of Linux's available-memory and cgroup charges.
- macOS lifecycle tests run only on macOS hosts; CI does not run them.

## Considered & rejected

- **Eight workers.** verified: the 8.1 GB peak exceeded the frozen 8,000 MB constraint for
  this evaluation; a larger count needs a separate memory trade-off decision.
- **Two workers, matching Linux.** verified: 43% faster against 69% for four, at a peak
  only 1.2 GB lower.
- **Keep macOS serial.** verified: the serial run sits at 90–96% of the 1,500 s timeout.
- **Emulate a subreaper by polling `ps` for descendants.** judgment: it races with
  process exit and PID reuse, and adds a subprocess dependency to cleanup.
- **Choose workers from available memory via `vm_stat`.** judgment: parsing page
  statistics is fragile, and macOS compresses and swaps memory instead of failing.
