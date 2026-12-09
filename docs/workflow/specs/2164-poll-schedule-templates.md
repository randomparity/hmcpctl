# PollSchedule in template deployment (issue 2164)

## Problem

`deploy_partition_template` takes the loose `(wait, timeout_seconds, poll_interval)`
triple and validates it itself. Part of epic 2139; `PollSchedule` came with 2156.

## Scope

- Operation: `polling: PollSchedule | None = None` replaces the triple (`None` is
  submit-only); its own `validate_wait_timing` call goes.
- MCP tool builds `PollSchedule.from_wait(...)` inside the `with_client` callback, so
  the timing `ValueError` stays after client setup and before the system lookup.
- CLI builds it in the existing `try`/`usage_error` block, before the confirmation.
- MCP/CLI parameters stay flat. Excluded: other operations modules, the shared
  `validate_wait_timing` helper (2168), `wait_for_job_entry`. No shims (ADR 0118).

## Success

Wording and check order unchanged (`__post_init__` reuses `validate_wait_timing`);
`wait=False` never validates or polls; no wire, CLI, or MCP output change.

## Validation

- Operation tests pass `polling=PollSchedule(60, 1)` or omit it.
- MCP: invalid timing raises before system resolution; `wait=False` skips validation.
- CLI: existing invalid-timing test keeps exit 2 and wording.
- `just verify` and prek.
