# PollSchedule in the profile operations (issue 2159)

Part of epic 2139 (child of 2145), after #2156 (`PollSchedule`). Internal refactor of
two operation modules and their MCP/CLI boundaries; no wire, flag, or message change.

## Scope

- `operations/systems/profiles.py`: `list_system_profiles`, `create_system_profile`,
  `update_system_profile`, `activate_system_profile`, and the private `_metadata` and
  `_rest` take a `PollSchedule` instead of `(timeout_seconds, poll_interval)`.
- `operations/lpar/profiles/core.py`: `set_default_partition_profile`,
  `save_current_partition_profile`, `_profile_job`, and `_job_version`.
- Boundaries (`server_tools/{systems,lpar}/profiles.py`, `cli_commands/{systems,lpar}/profiles.py`)
  keep flat `timeout_seconds`/`poll_interval` and build the schedule from them.
- These functions always wait (no `wait` flag), so `PollSchedule.from_wait` and the
  `wait=False` skip do not apply; the default is a module `_DEFAULT_POLLING`
  (`DEFAULT_JOB_TIMEOUT_SECONDS`, `DEFAULT_JOB_POLL_INTERVAL`, i.e. 300 and 5, as before).
- `delete_system_profile` has no timing parameters and is unchanged. Client
  `wait_for_job_entry`, `artifacts.py` (#2168), `ProfileOverwrite` (#2149) and the
  `_rest` tuple work (#2146) are out of scope. No ownership transition is needed.

### Error ordering

`PollSchedule.__post_init__` raises the same `ValueError` the old `validate_wait_timing`
call raised, so the construction point decides ordering.

- Timing is the first check in `list_system_profiles`, `create_system_profile`,
  `update_system_profile` (via `_metadata`): the boundary builds `PollSchedule(...)` as the
  last argument of its call inside the `with_client` lambda, so earlier boundary arguments
  (CLI member pairs are parsed before the lambda) still fail first. These take
  `polling: PollSchedule = _DEFAULT_POLLING`.
- `activate_system_profile` checks action and `continue_on_error` first;
  `set_default_partition_profile` and `save_current_partition_profile` check the writer
  window (`PermissionError`), and save also checks name and overwrite type, first. These
  take `polling_factory: Callable[[], PollSchedule] | None = None`, called at the old
  validation position (`None` uses `_DEFAULT_POLLING`); the boundary passes
  `lambda: PollSchedule(timeout_seconds, poll_interval)`. This follows #2203; the other
  option, building in the lambda (#2204), would move timing ahead of those errors.
- The factory is called once, before `_job_version` reads the console; the result is held in a
  local and passed to `_profile_job`. `_job_version(hmc)` keeps only the version check.

### Failure model

1. Actors: a local operator (CLI), an MCP client, and in-process callers (`persist.py`,
   `provisioning/operation.py`) that pass no timing and keep the default; each against one HMC.
2. Invariants: invalid timing is refused before any HMC call with unchanged wording; an
   authorization or input error outranks invalid timing as today; no replay behavior
   changes.
3. Accepted: a missed caller fails at call time under the test suite; schedules are
   immutable. A double-invalid call reporting the earlier error is the existing behavior.
4. Covered elsewhere: other modules' adoption (#2157, #2158, #2161, #2163-#2165); shared
   timing helper (#2168).

## Success

- Ordering: invalid timing never outranks the error classes named under Error ordering, and fires before any HMC call otherwise.
- Wording of the timing `ValueError` is unchanged for the six public functions' boundaries
  (four system, two LPAR; the VIOS tools share the LPAR functions).
- Boundary parameters and defaults (300, 5) are unchanged; schemas and docs regenerate
  with no diff.
- No in-scope function accepts `timeout_seconds` or `poll_interval`.

## Validation

- Contract: operations accept a schedule. `focused-test`: `tests/system/test_system_profiles.py`
  deadline tests pass `polling=` (red: unexpected keyword); green:
  `uv run --no-sync pytest tests/system/test_system_profiles.py`.
- Contract: timing precedes nothing it did not precede. `focused-test`: new
  `tests/unit/test_profile_polling_order.py` pins boundary ordering per function (double-invalid
  inputs) and invalid-timing wording with no HMC call; red is checked by moving construction
  to the wrong position; green: `uv run --no-sync pytest tests/unit/test_profile_polling_order.py`.
- Contract: boundary delegation. `focused-test`: existing tool and CLI tests
  (`tests/system/test_system_profile_tools.py`, `tests/lpar/test_partition_profile_tools.py`,
  `tests/app/test_cli_system_profiles.py`) assert a `PollSchedule` is delivered.
- Contract: `wait=False` skip. `task-test-not-applicable`: none of these functions has
  `wait`; no non-waiting path exists to pin.
- `just verify` and `prek run --all-files`.
