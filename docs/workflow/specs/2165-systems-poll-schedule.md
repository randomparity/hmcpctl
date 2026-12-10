# PollSchedule in operations/systems/core.py (issue 2165)

Part of epic 2139 (child of 2161). Internal refactor; no wire, CLI, or MCP change.

## Scope

- `power_system` takes `polling: PollSchedule | None = None` in place of
  `(wait, timeout_seconds, poll_interval)`; `None` submits only.
- The MCP tools `hmc_power_on_system` / `hmc_power_off_system` build the schedule
  with `PollSchedule.from_wait` inside the `with_client` lambda, so the timing
  `ValueError` still follows client and profile errors and precedes selector
  resolution.
- The CLI `systems power-on` / `power-off` commands build it at the position the
  old `validate_wait_timing` call held, before the confirmation prompt.
- Exclusions: other operations modules (issues 2157-2160, 2163, 2164, 2166, 2168);
  `validate_wait_timing` itself (2168); `operations/systems/profiles.py` (2159);
  structured builders (2147, done). Parameters stay flat; no compatibility
  re-exports (ADR 0118).

## Design

`PollSchedule.__post_init__` reuses `validate_wait_timing`, so wording and check
order are unchanged. `from_wait(False, ...)` returns `None` without validating.

## Failure model

1. Actors: a CLI operator and an MCP client against one HMC.
2. Invariants: invalid timing is refused before any system request, with unchanged
   wording; `wait=False` never validates; the timing error never precedes a client
   or profile error at the MCP boundary.
3. Accepted failure: a missed caller fails at call time under the test suite.
4. Covered elsewhere: remaining operations modules.

## Validation

- `tests/lpar/test_power_tools.py`: operation waits with the given schedule and
  submits only for `None`; tools reject invalid timing without a system request,
  report client errors first, and skip validation when `wait=False`.
- `tests/app/test_cli_commands.py`: CLI rejects invalid timing before confirmation.
- `just verify` and prek.
