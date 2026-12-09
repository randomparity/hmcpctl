# PollSchedule value type (issue 2156)

Part of epic 2139 (child of 2145). Internal refactor of the jobs layer; no wire,
CLI, or MCP change.

## Scope

- `PollSchedule(timeout_seconds, poll_interval)` in `hmcpctl.jobs.core`, exported
  from `hmcpctl.jobs`, `@dataclass(frozen=True, slots=True)`.
- `PollSchedule.from_wait(wait, timeout_seconds, poll_interval) -> PollSchedule | None`.
- `wait_for_submitted_job(client, job, schedule: PollSchedule | None)` replaces
  the `(wait, timeout_seconds, poll_interval)` triple. It is the only `jobs/`
  function that takes the triple.
- Existing callers change only at the call expression, because the signature
  change forces it.
- Exclusions: adopting the type in operations modules (issues 2157-2161);
  `HMCClient.wait_for_job_entry`, which keeps its integer parameters (no owner);
  MCP and CLI schemas stay flat.

## Design

- `__post_init__` calls `validate_wait_timing(True, ...)`, so direct construction
  and `from_wait(True, ...)` raise the identical `ValueError` wording and check
  order (timeout, then interval). `validate_wait_timing` stays as the one source
  of wording and remains exported for its other callers.
- `from_wait(False, ...)` returns `None` without validating, matching the old
  `wait=False` early return. A `None` schedule makes `wait_for_submitted_job`
  return the submission untouched.
- Call sites that already waited unconditionally (`wait=True` literal) construct
  `PollSchedule(timeout, poll)`; the rest use `from_wait(wait, ...)`. Validation
  still happens at the call, before the missing-job and missing-identifier checks,
  so ordering is unchanged.
- No compatibility re-export or shim: `HMCClient` domain methods and `jobs/` are
  not stable API (ADR 0118).

## Failure model

1. Actors and deployments: a local operator through the CLI; an MCP client; both
   against one HMC.
2. Invariants and assets: invalid timing must be refused before polling begins
   and with unchanged wording; `wait=False` must never validate or poll.
3. Accepted failure classes: a missed caller fails at import or call time under
   the test suite, not silently; schedules are immutable.
4. Covered elsewhere: operations-module adoption, issues 2157-2161.

## Validation

- Unit: invalid timeout or interval raises the `validate_wait_timing` message from
  the constructor and from `from_wait(True, ...)`; `from_wait(False, <invalid>)`
  returns `None`; the type is frozen and slotted; `wait_for_submitted_job`
  forwards the schedule values and returns the job untouched for `None`.
- Existing operations, server-tool, and system tests pass unchanged apart from
  the one direct caller in `tests/unit/test_operations_jobs.py`.
- `just verify` and prek.
