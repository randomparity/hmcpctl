# PollSchedule in template deployment (issue 2164)

Part of epic 2139 (child of 2161). Internal refactor of
`operations/templates/core.py` and its two boundaries; no wire, CLI, or MCP change.

## Scope

- `deploy_partition_template(hmc, draft, target, *, polling: PollSchedule | None = None)`
  replaces `wait`, `timeout_seconds`, `poll_interval`. `None` means submit-only.
- The operation drops its own `validate_wait_timing` call and the unused default
  imports; waiting is `polling is not None`.
- MCP tool and CLI command keep flat `wait`/`timeout_seconds`/`poll_interval`
  parameters and build `PollSchedule.from_wait(...)` from them.
- Exclusions: other operations modules (2157-2160, 2163, 2165, 2166, 2168); the
  shared `validate_wait_timing` boundary helper (2168); `wait_for_job_entry`.

## Design

- MCP: `from_wait` is evaluated inside the `with_client` callback, so the timing
  `ValueError` still follows profile/client setup and precedes the system lookup,
  exactly where the operation's own validation ran.
- CLI: the existing `try`/`usage_error` block builds the schedule (so the message
  and its position before the confirmation prompt are unchanged) and passes it on.
- `PollSchedule.__post_init__` reuses `validate_wait_timing`, so wording and
  timeout-then-interval order are unchanged. `wait=False` yields `None` unvalidated.
- No compatibility shim (ADR 0118).

## Failure model

1. Actors: a local operator via CLI; an MCP client; both against one HMC.
2. Invariants: invalid timing refused before any HMC request and with unchanged
   wording; `wait=False` never validates or polls.
3. Accepted failure classes: a missed caller fails at call time under the test suite.
4. Covered elsewhere: other modules' adoption (2157-2168).

## Validation

- Unit: operation with `polling=None` submits only; with a schedule it waits and stamps;
  invalid MCP timing raises before system resolution; `wait=False` with invalid timing
  does not raise at MCP or CLI; CLI invalid timing exits with the usage error.
- `just verify` and prek.
