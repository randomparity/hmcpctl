# Residual PollSchedule sweep (issue 2168)

Part of epic 2139 (child of 2161). Internal refactor; no wire, CLI, or MCP change.

## Scope

- Sweep result: after the module children (2157-2166) merged, `rg
  "validate_wait_timing|timeout_seconds|poll_interval" src` leaves one operations
  function outside the client layer that takes the loose pair: `wait_for_job` in
  `operations/jobs.py`. `decommission/operation.py` was migrated by 2160 (its `_polling`
  helper) and the profile artifact calls by 2159/2156.
- `wait_for_job` replaces keyword-only `timeout_seconds`/`poll_interval` with
  `polling_factory: Callable[[], PollSchedule] | None = None`, the shape used by
  2157/2159 where other input checks precede timing. Omitted, a module-level
  `_DEFAULT_POLLING` (300 s / 5 s, the prior defaults) applies. The issue's
  `PollSchedule()` default does not exist; per-module default constants are the
  established pattern.
- Boundaries: `cli_commands/jobs.py` and `server_tools/jobs.py` pass
  `polling_factory=lambda: PollSchedule(timeout, interval)`. The flat CLI option and MCP
  parameter names, defaults and descriptions are unchanged. The direct
  `validate_wait_timing(True, ...)` call in `wait_for_job` is removed; the validator
  remains only behind `PollSchedule.__post_init__`.
- `profiles/artifacts.py`: the two `PollSchedule(300, 5)` literals become one module
  `_DEFAULT_POLLING` built from `DEFAULT_JOB_*`.
- No boundary `validate_wait_timing` caller remains in `cli_commands/` or `server_tools/`
  (removed by 2157-2165), so none is removed here.
- Exclusions: `lpar/console.py` `idle_timeout_seconds`, `affinity/rest.py` wire fields,
  `HMCClient.wait_for_job_entry`, the `PollSchedule` type (2156), and the sibling
  modules' designs.

## Design

- The factory is called after `_require_job_id` and `_clean_job_href`, so an invalid
  identifier or link still outranks an invalid timing, exactly as before.
- `wait=False` never reaches this function (always-waiting); the `wait=False`
  skip is `PollSchedule.from_wait` and is covered by `tests/unit/test_job_waiting.py`.
- No compatibility re-export or keyword shim (ADR 0118).

## Failure model

1. Actors: a CLI operator and an MCP client waiting on a persisted job.
2. Invariants: invalid timing is refused with unchanged wording; identifier and link
   errors outrank timing errors; defaults stay 300 s / 5 s.
3. Accepted failure classes: a caller still passing the old keywords fails with
   `TypeError` at call time; the suite covers the in-tree callers.
4. Covered elsewhere: other modules' adoption, issues 2157-2166.

## Validation

- Unit: schedule values drive the poll loop (existing wait tests, re-expressed);
  invalid timing still raises the same messages; invalid identifier outranks invalid
  timing; the factory is called once and only when supplied.
- `just verify` and prek.
