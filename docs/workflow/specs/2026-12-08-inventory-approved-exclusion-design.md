# Inventory approved-exclusion disposition (#2131)

## Problem

`scripts/check_capability_inventory.py` has no terminal exclusion kind. A row whose
non-implementation an accepted ADR decides stays `coverage-child` or `proposed-exclusion`,
and both block a complete-coverage claim.

## Scope

Add disposition kind `approved-exclusion` with fields `reason` (string) and `adr` (integer).
`_validate_rows` receives the ADR directory (`<repo_root>/docs/adr`, from `validate_inventory`'s
existing `repo_root`) and reports one error per failed rule:

- `reason` is a string with non-whitespace content;
- `adr` is an `int`, not `bool`, and at least 1;
- exactly one file matches `docs/adr/<adr:04d>-*.md`;
- that file's `## Status` section opens with the word `Accepted` and does not contain
  the word "superseded".

A valid row joins no unknown, proposed or pending list, so `Report.complete` ignores it.
`docs/capabilities/README.md` documents the kind and its difference from
`proposed-exclusion`. No rows change: ADR 0406 is Proposed, so the #2118 row stays
`coverage-child` (charter exclusion). No ADR is written; the kind follows the issue's design.

### Failure model

- Actors and deployments: a contributor editing `rows.json`; the `just` inventory recipe
  locally and in CI. No HMC, no runtime path.
- Invariants and assets at stake: a complete-coverage claim must not be reachable through a
  row whose ADR is missing, ambiguous, or not Accepted.
- Accepted failure classes: fail-closed rejection of an ADR whose Status contains
  "superseded" or lacks `## Status` (cite the Accepted successor); the path uses a
  validated integer formatted as four digits, so it cannot leave `docs/adr/`.
- Threat boundary: `rows.json` (contributor-controlled, PR-reviewed) selects an ADR path;
  control is the integer check and fixed directory; errors echo only row id and number.
- Covered elsewhere: ADR number uniqueness, `just adr-numbering`; ADR 0406 acceptance and the
  #2118 row move, owner #2118.

## Success

1. `approved-exclusion` is in `DISPOSITIONS`.
2. A row with a non-empty reason and an Accepted ADR validates with no error.
3. A missing or blank reason, a missing or non-integer `adr`, an `adr` with no matching
   file, and an ADR whose status is not Accepted each produce an error naming the row.
4. An inventory whose only non-supported row is a valid approved exclusion is complete.
5. The README names the kind and contrasts it with `proposed-exclusion`.

## Validation

- Success 1-2 — Mode: focused-test. `test_approved_exclusion_with_accepted_adr_is_complete`
  in `tests/scripts/test_check_capability_inventory.py`; red: invalid disposition error;
  green: `uv run --no-sync pytest tests/scripts/test_check_capability_inventory.py -k approved`.
- Success 3 — Mode: focused-test. Parametrized
  `test_approved_exclusion_rejects_invalid_record` (blank reason, missing, bool, string or
  zero adr, absent or duplicate file, Proposed status); red: no error; green: same command.
- Success 4 — Mode: focused-test. The Success 1-2 test asserts `report.complete` and empty
  pending, proposed and unknown tuples; red and green as above.
- Success 5 — Mode: task-test-not-applicable. README prose has no executable consumer;
  `just doc-links` checks its links only.
