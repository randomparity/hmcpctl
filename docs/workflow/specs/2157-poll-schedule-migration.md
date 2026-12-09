# PollSchedule adoption in LPAR migration (issue 2157)

Part of epic 2139 (child of 2145). Internal refactor; no wire, CLI, or MCP change.
`PollSchedule` and `from_wait` come from issue 2156 (`hmcpctl.jobs`).

## Scope

- `operations/lpar/migration.py` replaces the `(wait, timeout_seconds,
  poll_interval)` triple in its seven functions with `PollSchedule`:
  - `_finish_job(hmc, job, polling: PollSchedule | None)`; `None` is submit-only.
  - `validate_lpar_migration`, `abort_lpar_migration`, `recover_lpar_migration`,
    `remote_restart_lpar`: `polling: PollSchedule | None = None`, `wait` removed.
  - `migrate_lpar` and `migrate_lpar_with_affinity_preflight`: keep `wait: bool`
    and add `polling: PollSchedule | None = None`. `wait` stays because
    validation-first always polls, while the migration job is awaited only on
    `wait`. `polling=None` falls back to a module default
    `PollSchedule(DEFAULT_JOB_TIMEOUT_SECONDS, DEFAULT_JOB_POLL_INTERVAL)`,
    reproducing the old parameter defaults.
- The operations drop their own `validate_wait_timing` calls; the schedule is
  validated when constructed.
- Boundaries in `server_tools/lpar/migration.py` and `cli_commands/lpar/migration.py`
  build the schedule from their unchanged flat parameters at the position where
  timing was validated: `PollSchedule.from_wait(wait, ...)` for the optional-wait
  commands, `from_wait(wait or validate_first, ...)` for `migrate`, and
  `PollSchedule(...)` for the always-validating affinity command. MCP builds it
  inside the client callback, as the operations validated there before.
- Exclusions: other operations modules (issues 2158-2163, 2155, 2152); shared
  boundary helpers (issue 2168); `HMCClient.wait_for_job_entry` stays flat. No
  re-exports (ADR 0118).

### Failure model

1. Actors: a local operator through the CLI; an MCP client; one HMC.
2. Invariants: invalid timing is refused before any HMC work, with unchanged
   wording; `wait=False` without validation never validates timing; the
   validation-first path still polls with the supplied schedule.
3. Accepted: the MCP affinity tool now refuses invalid timing before running the
   preflight, as the CLI already did; a rejected preflight combined with invalid
   timing formerly returned the rejection. Accepted because the schedule must
   exist before the operation is called, and the CLI sets that precedent.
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
- focused-test: CLI test asserts invalid `--timeout` with `--wait` exits non-zero
  before any client call.
- task-test-not-applicable: removal of unused `validate_wait_timing` imports;
  ruff and the unused-import gate fail on a leftover.
- `just verify` and prek.
