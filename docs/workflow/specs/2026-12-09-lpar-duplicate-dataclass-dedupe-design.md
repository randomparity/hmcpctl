# LPAR duplicate dataclass dedupe (#2148, part of #2139)

## Problem

Three dataclass pairs carry the same fields and are converted by hand. The
`ProvisionStorage` to `PlanStorage` conversion in
`server_tools/lpar/provision.py` is positional while the two classes order
`storage_name` and `vios_uuid` differently, so a field swap type-checks.
`_evidence()` in `operations/affinity/rest.py` copies twelve fields.
`StartController` and `PartitionIdentity` hold the same four fields.

## Scope

In scope (issue Proposed Change 2 to 4):

- `PlanStorage.from_provision(storage)` classmethod in
  `operations/lpar/plan.py`, building by keyword; the positional call site is
  replaced.
- `AffinityEvidence.from_input(value)` classmethod in
  `operations/affinity/rest.py`, converting the two datetimes with
  `isoformat()`; `_evidence()` is deleted and its callers use the factory.
- One frozen `PartitionIdentity(uuid, name, partition_id, kind)` defined in
  `client/client_profiles.py` beside `PartitionKind`. `StartController` and
  `start.py`'s duplicate `PartitionKind` alias are removed; `start.py`,
  `paging_observation.py`, `paging.py`, the live arm `lpar_boot_start.py` and
  tests import it from there. Field order differs from `StartController`, so
  every construction in `start.py` and the live arm is by keyword. No
  compatibility re-export (ADR 0118).

Excluded: `PlanAdapters` dedupe (owner none), MCP parameter description or
schema changes (owner none). Field metadata on moved classes is untouched, so
generated tool docs must not change.

## Failure model

- Actors: a developer and CI; the changed code runs inside the local MCP
  server operated by one local operator.
- Invariants: wire schemas and `just tool-docs` output unchanged; the plan
  digest input unchanged; `StartController` set equality (frozen hash) kept.
- Accepted: none beyond ordinary refactor regressions, held by the existing
  suite.
- Covered elsewhere: `PlanAdapters` duplication, left open on #2148.

## Success

- `from_provision` and `from_input` produce field-for-field equal values to the
  prior code paths, including `vios_uuid`, `vg_uuid`, `capacity_mib`.
- `StartController` no longer exists; admission comparison still treats equal
  identities as equal.
- `just verify` and prek are green and `just tool-docs` leaves no diff.

## Validation

- `PlanStorage.from_provision`: focused-test in `tests/unit/test_lpar_plan.py`;
  red `AttributeError`; green `uv run --no-sync pytest tests/unit/test_lpar_plan.py`.
- `AffinityEvidence.from_input`: focused-test in
  `tests/unit/test_affinity_assessment.py`; red `AttributeError`; green by
  running that file.
- `PartitionIdentity` consolidation: task-test-not-applicable for a new test;
  existing `tests/lpar/test_paging_observation.py`, `tests/lpar/test_start_*.py`
  and `tests/test_live_lpar_boot_start_arm.py` carry the contract; keyword
  construction guards the field-order difference.
- Generated tool docs: `just tool-docs` shows no diff.
