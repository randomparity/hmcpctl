# PollSchedule adoption in LPAR migration (issue 2157)

Part of epic 2139 (child of 2145). Internal refactor; no wire, CLI, or MCP change.
`PollSchedule` and `from_wait` come from issue 2156 (`hmcpctl.jobs`).

## Scope

- `operations/lpar/migration.py` replaces the `(wait, timeout_seconds,
  poll_interval)` triple in its seven functions with `PollSchedule`:
  - `_finish_job(hmc, job, polling: PollSchedule | None)`; `None` is submit-only.
  - `validate_lpar_migration`, `abort_lpar_migration`, `recover_lpar_migration`,
    `remote_restart_lpar`: `polling: PollSchedule | None = None`, `wait` removed.
  - `migrate_lpar`: keeps `wait: bool` and adds `polling: PollSchedule | None = None`.
    `migrate_lpar_with_affinity_preflight`: keeps `wait` and takes
    `polling_factory: Callable[[], PollSchedule] | None = None`, called only after
    a proceeding preflight, so a rejected or failing preflight still wins over
    invalid timing. `wait` stays because
    validation-first always polls, while the migration job is awaited only on
    `wait`. `None` falls back to a module default
    `PollSchedule(DEFAULT_JOB_TIMEOUT_SECONDS, DEFAULT_JOB_POLL_INTERVAL)`,
    reproducing the old parameter defaults.
- The operations drop their own `validate_wait_timing` calls; the schedule is
  validated when constructed.
- Boundaries in `server_tools/lpar/migration.py` and `cli_commands/lpar/migration.py`
  build the schedule from their unchanged flat parameters at the position where
  timing was validated: `PollSchedule.from_wait(wait, ...)` for the optional-wait
  commands, `from_wait(wait or validate_first, ...)` for `migrate`, and
  `PollSchedule(...)` for the always-validating affinity command, passed as a
  factory to its operation (the CLI keeps its eager check). MCP builds it
  inside the client callback, as the operations validated there before.
- Exclusions: other operations modules (issues 2158-2163, 2155, 2152); shared
  boundary helpers (issue 2168); `HMCClient.wait_for_job_entry` stays flat. No
  re-exports (ADR 0118).

### Failure model

1. Actors: a local operator through the CLI; an MCP client; one HMC.
2. Invariants: invalid timing is refused before any HMC work, with unchanged
   wording; `wait=False` without validation never validates timing; the
   validation-first path still polls with the supplied schedule.
3. Accepted: `polling=None` with `wait` or validation-first uses the default
   schedule, matching the old parameter defaults for direct callers; the
   boundaries always pass a schedule.
4. Covered elsewhere: other modules' adoption, issues listed under Exclusions.

## Success

- Every function above takes `PollSchedule` and no `timeout_seconds` or
  `poll_interval` (issue Expected).
- Each tool and command refuses invalid timing before selector resolution and
  before any submission, with the old message; `wait=False` and no validation
  accepts invalid timing (issue AC1, AC2).
- MCP parameters and CLI flags are unchanged (AC4).
- `wait_for_job_entry` receives the same integers as before (AC3).

## Validation

- focused-test: operation tests pass `polling=PollSchedule(...)`; red is the
  `TypeError` on the removed keywords, green is `uv run --no-sync pytest tests/lpar`.
- focused-test: MCP tool tests assert invalid timing raises the old message with
  no HMC request, and `wait=False` accepts it (`tests/lpar/test_lpm_tools.py`).
- focused-test: MCP affinity tool with a rejected preflight and invalid timing
  returns the rejection; with an invalid `preflight_timeout_seconds` it raises that
  error, not the timing error.
- focused-test: after migration, `rg` for the seven names across src, scripts and
  tests shows no caller passing the removed keywords.
- focused-test: CLI test asserts invalid `--timeout` with `--wait` exits non-zero
  before any client call.
- task-test-not-applicable: removal of unused `validate_wait_timing` imports;
  ruff and the unused-import gate fail on a leftover.
- `just verify` and prek.
