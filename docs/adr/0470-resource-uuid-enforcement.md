# ADR 0470: Enforce resource UUID ownership per occurrence

## Status

Accepted

## Context

[ADR 0469](0469-resource-uuid-ownership.md) gives resource UUID rules a
single owner. Production code and operational scripts still contain local
implementations with different migration owners under #2360.

## Decision

Check both Python trees offline. Match each detected use to one reviewed
occurrence by source path, enclosing definitions, rule, syntax and ordinal
among identical occurrences. A temporary entry names its migration issue.
A distinct protocol needs a rationale and a test at that site. Reject
unmatched uses and unused entries in both local and hosted checks.

## Consequences

Migrations remove their entries in the same change. Moving or editing a
matched expression can require review. Unrelated line shifts do not.
Reviewers still inspect SQL, opaque mappings and indirect uses.

## Considered & rejected

- Rely on the existing request checks. verified: at `e1bfa0bdb`,
  `tests/unit/test_request_path_safety.py:1196` inventories request
  segments, while `scripts/live_test/arms/lpar_config.py:116` embeds
  UUID syntax outside that inventory.
- Permit entire functions. judgment: that gives a second use the same
  exemption without review.
- Bind entries to line numbers. judgment: unrelated edits would cause
  needless inventory changes during concurrent migrations.
