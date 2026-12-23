# Interrupting parallel pytest waits

On macOS, a single SIGINT can leave the controller waiting to be reaped even after
it prints its diagnostic. In [#2441](https://github.com/randomparity/hmcpctl/issues/2441)
an exception at lock acquisition prevented `Popen` from collecting that status.

## Scope and success

Use one non-raising SIGINT handler through parallel launch, both waits and cleanup.
Keep status collection in `_wait_parallel`. Check the shared count between operations
including the existing 100 ms wait slices. Respect ignored SIGINT and restore the
caller's handler on exit, including errors. Count interruptions even on child exit.
A check only around timed waits leaves polling exposed. Accessing the interpreter's
lock in production would tie cleanup to an implementation detail.

For C1–C2, `_run_suite` forwards SIGINT once to the owned group when the controller is
still unreaped. A second delivery skips or ends diagnostic grace. A third skips TERM or
cuts it short. Further deliveries leave KILL cleanup and errors intact. Interruption
replays diagnostics and returns 130. Keep timeout 124, ordinary statuses and failure 1
for cleanup errors. No caller migration or new policy is needed.

## Global Constraints

Python >=3.11, standard library only in production. Keep Linux subreaping, macOS group
ownership, serial behavior, worker admission and the 1500 s, 300 s and 3 s bounds.

## Failure model

- **Actors and deployments** — Local operators on macOS and Linux, Linux verification jobs.
- **Invariants and assets** — One owner per child status, bounded waits, diagnostics and no survivors.
- **Accepted failure classes** — Signals coalesced before Python delivery cannot be counted separately.
- **Covered elsewhere** — ADRs 0130, 0208 and 0385 govern grace, ownership and readiness.
  The implemented macOS behavior follows proposed ADR 0396.

## Trust boundaries

No new inputs or privileges. The existing unreaped-leader and platform inventory
checks still limit signalling to owned processes. The tests use fixed checkpoints
inside existing isolated fixtures. Hostile same-user code already controls the runner.

## Validation

For C3–C4 inject real SIGINT at both acquisition returns, the timed-wait controls,
grace and handoff. Check the first cleanup signal and whether grace expired.
Keep pre-containment survivor checks and the original macOS and Linux tests.
Run local verification and Linux CI across Python 3.11–3.15.
