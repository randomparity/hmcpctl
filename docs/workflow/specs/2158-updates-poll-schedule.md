# PollSchedule in operations/updates/service.py (issue 2158)

Part of epic 2139 (child of 2145), after 2156. Internal refactor; no wire, CLI,
or MCP schema change.

## Scope

- The five public functions in `operations/updates/service.py`
  (`update_console_software`, `submit_available_hmc_ptfs_query`, `update_vios`,
  `upgrade_vios`, `update_firmware`) and the private `_wait_for_platform_update`
  replace `wait, timeout_seconds, poll_interval` with the keyword-only
  `polling: PollSchedule | None = None`; `None` means submit-only.
- `server_tools/updates.py` keeps flat `wait`, `timeout_seconds`, `poll_interval`
  parameters and builds `PollSchedule.from_wait(wait, timeout_seconds,
  poll_interval)`. The CLI has no direct caller of the service: its commands
  mirror the tools, so CLI flags are unchanged.
- The service no longer calls `validate_wait_timing`; `PollSchedule.__post_init__`
  validates at construction.
- Exclusions: other operations modules (issues 2155, 2157, 2159-2163); a shared
  boundary timing helper (issue 2168); `HMCClient.wait_for_job_entry` stays flat.
- Callers migrated: `server_tools/updates.py` and tests that pass the triple
  to the service. No scripts call the service. No compatibility shim (ADR 0118).

## Design

- Each tool body builds the schedule inside its `with_client` lambda, so
  construction runs after profile and client resolution and before any
  service-level work (path-length check, VIOS or system resolution, console
  version read, submission). This is where the service validated before, so
  the order of errors is unchanged. Authorization and system-hold checks run
  in the tool wrapper ahead of the lambda and are unaffected.
- `wait=False` yields `None` without validation (`from_wait`), as before.
- `_with_vios_stdout(result, wait)` keeps its boolean; callers pass
  `polling is not None`.
- Error wording is unchanged: `validate_wait_timing` remains its only source.

## Failure model

1. Actors: a local operator through the CLI and an MCP client, against one HMC.
2. Invariants: invalid timing is refused after profile resolution and logon and
   before any job submission or resource read, with unchanged wording; `wait=False` never validates or polls.
3. Accepted: a stale direct caller passing the old triple raises TypeError,
   because the new parameter is keyword-only and the sole caller is migrated
   here; domain functions are not stable API (ADR 0118).
4. Covered elsewhere: other modules, issues 2155, 2157, 2159-2163; shared
   helper, issue 2168.

## Validation

- Unit (`tests/unit/test_update_service.py`): each of the five functions
  forwards the given `PollSchedule` to `wait_for_submitted_job`, and `None`
  yields the submission untouched; VIOS stdout projection follows `polling`.
- Tool tests (`tests/app/test_server_tools.py`), per tool: `wait=True` with
  invalid timing raises the unchanged `ValueError` with the job route uncalled;
  `wait=False` with the same values succeeds; the timing error follows the
  profile error and precedes the path-length (console tools), VIOS-resolution
  (VIOS tools), and console-version (firmware) errors.
- Existing server-tool and system tests pass unchanged.
- `just verify` and prek.
