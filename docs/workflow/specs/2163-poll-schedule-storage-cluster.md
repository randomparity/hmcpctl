# PollSchedule in storage cluster operations (issue 2163)

Part of epic 2139 (child of 2161). Internal refactor; no wire, CLI, or MCP change.

## Scope

- `create_logical_unit` and `delete_logical_unit` in
  `operations/storage/cluster.py` replace `(wait, timeout_seconds, poll_interval)`
  with `polling: PollSchedule | None = None`; `None` is submit-only.
- `validate_logical_unit_create` and `validate_logical_unit_wait` are deleted: a
  `PollSchedule` is valid by construction, so nothing is left for them to check.
- The CLI (`cluster create-lu`, `cluster delete-lu`) and MCP
  (`hmc_create_logical_unit`, `hmc_delete_logical_unit`) keep flat
  `wait`/`timeout_seconds`/`poll_interval` parameters and build the schedule with
  `PollSchedule.from_wait`.
- Exclusions: other operations modules (issues 2157-2160, 2164-2166, 2168); shared
  boundary helpers (2168); `HMCClient.wait_for_job_entry`.

## Design

- Create keeps its order: logical-unit type validation, then timing. Both boundaries
  call `validate_logical_unit_types` before `from_wait`, so an invalid type still wins
  over invalid timing. Delete has only timing.
- `from_wait(False, ...)` returns `None` without validating, so submit-only calls
  ignore timing values.
- The MCP tools now raise a timing or type `ValueError` before connecting to the HMC
  (the CLI already did). Messages are unchanged; authorization runs before the tool
  body, so it still precedes both errors.
- No compatibility re-export (ADR 0118).

## Failure model

1. Actors: a CLI operator and an MCP client acting on one HMC.
2. Invariants: invalid timing is refused with unchanged wording before any
   submission; `wait=False` never validates or polls; type errors precede timing.
3. Accepted failure classes: a missed caller fails at call time under the suite.
4. Covered elsewhere: other modules' adoption, issues 2157-2168.

## Validation

- Unit: operations take `polling` and no triple (signature test); the schedule or
  `None` reaches `wait_for_submitted_job`.
- MCP: invalid timing with `wait=True` raises without any HMC request; type error
  precedes timing error; `wait=False` ignores invalid timing and submits.
- CLI: timing rejected before confirmation or connection; submit-only ignores it.
- `just verify` and prek.
