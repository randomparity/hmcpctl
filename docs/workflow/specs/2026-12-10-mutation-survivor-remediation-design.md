# Mutation survivor remediation

## Problem

The [local pilot baseline](../mutation-pilot-baseline.json) measured survivors
in the target-scope and XML parsing modules. Issue #2244 needs proof of which
survivors expose a missed behavior and why the others can stand.

## Scope

Keep the pilot's test entry points. Extend the target-scope unit tests for all
four documented denial cases, including the rejected two-selector combination.
The [target-scope design](2026-08-19-target-scope-dispatch-design.md) specifies
those templates. [ADR 0046](../../adr/0046-concise-server-side-authorization-denials.md)
preserves the client-facing error text byte for byte.

Add an empty name element beside the existing whitespace-only case in the
selected Quick and Search client tests. [ADR 0144](../../adr/0144-container-present-empty-discovery-is-authoritative.md)
classifies a present but unusable name as unknown. The existing Quick and Search
empty-name fixtures provide caller-level evidence for this shape.

Reuse the current runner for both controls and generated mutants. The tests
own the behavioral assertions and the runner owns the measurements. No caller
migration is required. Record the comparison in `docs/workflow/mutation-pilot-survivors.md`.

### Failure model

- Actors and deployments: maintainers running the local pilot with mocked
  inputs on the repository's pinned Python minor version.
- Invariants and assets: exact denial text, unknown discovery results, and
  commit-bound evidence that distinguishes assertion failures from runner errors.
- Accepted failure classes: none within the selected local pilot.
- Covered elsewhere: pilot mechanics and initial baseline in #2243, recurring
  hosted execution in #2245, broader mutation coverage outside #2242.

## Success

Disposition each survivor in the retained baseline. Show an original pass
and a test-determined kill for each actionable mutant. Explain the equivalent
and out-of-contract survivors. Keep measured commits, versions, selections,
module durations and counts for each outcome in the comparison.

## Validation

- Mode: `focused-test`. Target denial text and selector delimiter. Each of
  the targeted denial mutations fails its message assertion. The original
  passes `uv run --no-sync pytest --no-cov tests/unit/test_target_scope.py`.
- Mode: `focused-test`. Empty text in a Quick or Search name element leaves the
  names unknown. The fallback mutation fails the returned names assertion. The
  original passes `uv run --no-sync pytest --no-cov tests/unit/test_client.py::test_discovery_classifies_with_one_parse`.
- Mode: `focused-test`. Run `just mutation-pilot` on the committed tests. The
  generated outcomes must account for both modules, with passing original
  controls and failing known controls. Compare row IDs and classifications
  against the baseline. A surviving actionable ID or incomplete module fails
  the comparison.
- Mode: `task-test-not-applicable`. Human dispositions explain the contract
  and equivalence judgment. Review them against the baseline diffs and ADRs.
