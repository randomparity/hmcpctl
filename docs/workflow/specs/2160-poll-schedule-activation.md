# PollSchedule adoption in LPAR activation, decommission and VIOS power (issue 2160)

Part of epic 2139 (child of 2145), after 2156. Internal refactor; no wire, CLI,
or MCP schema change. `PollSchedule` and `from_wait` come from issue 2156
(`hmcpctl.jobs`).

## Scope

Functions migrated from the `(wait, timeout_seconds, poll_interval)` triple:

- `operations/lpar/activation.py`
  - `power_off_lpar`: `polling: PollSchedule | None = None`, `wait` removed.
  - `power_on_lpar`, `submit_power_on_lpar`: keep `wait: bool` and take
    `polling: PollSchedule | None = None`. `wait` stays because netboot needs a
    schedule for adapter discovery even when the PowerOn job is not awaited.
    A needed schedule that is `None` falls back to a module default
    `PollSchedule(DEFAULT_JOB_TIMEOUT_SECONDS, DEFAULT_JOB_POLL_INTERVAL)`,
    reproducing the old parameter defaults. The job is awaited with the schedule
    only on `wait`. `_submit_netboot` keeps its flat parameters (issue 2166).
- `operations/lpar/decommission/core.py`: `decommission_lpar`,
  `_power_step_with_errors` and `_power_off` take `polling: PollSchedule`
  (always waiting; `decommission_lpar` defaults to the module default).
- `operations/vios/core.py`: `power_vios` takes `polling: PollSchedule | None = None`,
  `wait` removed.
- The operations drop their own `validate_wait_timing` calls; the schedule is
  validated when constructed.

Boundaries build the schedule from unchanged flat parameters at the position
where timing was validated:

- `server_tools/lpar/lifecycle.py`: `hmc_power_on_lpar` builds it eagerly
  (`from_wait(wait or netboot, ...)`), before the activation object, as before.
  `hmc_power_off_lpar` and `hmc_dump_restart_lpar` build it inside the client
  callback, as the operation validated there.
- `cli_commands/lpar/lifecycle.py`: power-on keeps its two validation points
  (non-netboot first, netboot after the netboot model validates); power-off
  builds it first.
- `server_tools/vios/core.py` builds it inside the client callback;
  `cli_commands/vios/core.py` builds it first.
- Decommission: the recorded operation arguments stay flat (persistence). The
  two `decommission_lpar` call sites in `operations/lpar/decommission/operation.py`
  build `PollSchedule(arguments[...], arguments[...])` where the operation used
  to validate. This is a call-site-only edit in a module owned by issue 2168.
- `operations/lpar/provisioning/core.py` `_power_on` builds the schedule from
  its assessment where it previously passed the integers. Call-site-only edit in
  a module owned by issue 2166.
- Exclusions: `PowerOnActivation` (2144), decommission `_rest` (2146),
  `vios/install.py` (2147), other operations modules (2161, 2163-2166, 2168),
  shared boundary helpers (2168). `HMCClient.wait_for_job_entry` stays flat.
  No re-exports (ADR 0118).

### Failure model

1. Actors: a local operator through the CLI; an MCP client; one HMC.
2. Invariants: invalid timing is refused with unchanged wording at the same
   point relative to selector, authorization and preflight errors as before;
   `wait=False` without netboot never validates timing; netboot still validates
   timing without `wait`.
3. Accepted: a direct caller passing `polling=None` with a needed schedule uses
   the default schedule, matching the old parameter defaults.
4. Covered elsewhere: other modules' adoption, issues listed under Exclusions.

## Success

- No function above takes `timeout_seconds` or `poll_interval` (issue Expected).
- Each tool and command refuses invalid timing with the old message at the old
  position; `wait=False` accepts it (issue AC1, AC2).
- MCP parameters and CLI flags are unchanged (AC4); `wait_for_job_entry`
  receives the same integers (AC3).

## Validation

- focused-test: operation tests pass `polling=PollSchedule(...)`; red is the
  `TypeError` on the removed keywords, green is `uv run --no-sync pytest tests/lpar`.
- focused-test: MCP and CLI tests assert invalid timing raises the old message
  with no HMC request, `wait=False` accepts it, netboot without `wait` still
  validates, and power-off/VIOS timing errors keep their order after client errors.
- focused-test: `rg` for the migrated names across src, scripts and tests shows
  no caller passing the removed keywords.
- task-test-not-applicable: removal of unused `validate_wait_timing` imports;
  ruff fails on a leftover.
- `just verify` and prek.
