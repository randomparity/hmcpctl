# PollSchedule in LPAR netboot and provisioning power-on (issue 2166)

Part of epic 2139 (child of 2161). Internal refactor; no wire, CLI, or MCP change.

## Scope

- `_verified_boot_location` and `_submit_netboot` in `operations/lpar/netboot.py`
  replace keyword-only `timeout_seconds`/`poll_interval` with `polling: PollSchedule`.
  Netboot discovery always waits for its `GetNetworkBootDevices` job, so the schedule
  is required, not optional. The inner `hmc.wait_for_job_entry(identifier, timeout,
  interval, ...)` stays flat (client layer).
- `_power_on` in `operations/lpar/provisioning/core.py` already builds
  `PollSchedule(assessment.timeout_seconds, assessment.poll_interval)` (or `None`) after
  issue 2160; this change adds no edit there. The one-line `_submit_netboot` call in
  `submit_power_on_lpar` changes to `polling=schedule`, forced by the new signature.
- `ProvisionAffinityAssessment` keeps flat `timeout_seconds`/`poll_interval` fields and
  its `affinity assessment ... must be ...` wording; `affinity/rest.py` is not edited.
- Exclusions: the rest of `activation.py` (issue 2160), shared boundary helpers (issue 2168),
  `HMCClient.wait_for_job_entry`.

## Design

- Netboot callers receive an already-valid `PollSchedule`; timing validation happens
  where the schedule is built, so ordering relative to selector, authorization and
  preflight errors is set by the callers (issue 2160 for power-on).
- No compatibility re-export (ADR 0118).

## Failure model

1. Actors: a CLI operator and an MCP client provisioning or powering on an LPAR.
2. Invariants: invalid timing is refused with unchanged wording; submit-only calls
   never validate or poll; netboot discovery always polls with a valid schedule.
3. Accepted failure classes: a missed caller fails at call time under the suite.
4. Covered elsewhere: other modules' adoption, issues 2157-2168.

## Validation

- Unit: the given schedule's values reach `wait_for_job_entry`.
- Netboot discovery still polls with the default schedule when the PowerOn job is not
  awaited (`polling=None`).
- Provisioning `_power_on`: an assessment yields `wait=True` with its `PollSchedule`;
  none yields `wait=False` and `polling=None` (`tests/lpar/test_provision_tool.py`).
  Power-on ordering is covered by the issue 2160 tests.
- `just verify` and prek.
