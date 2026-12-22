# ADR 0481 — Require positive mapping evidence for ST9

## Status

Accepted for [#2392](https://github.com/randomparity/hmcpctl/issues/2392).

## Context

The network arm removes a client adapter and checks for storage drift.
The [review of #2350](https://github.com/randomparity/hmcpctl/issues/2350#issuecomment-7929223903)
showed that an ambiguous collection or client link could hide that drift.

## Decision

Use the checked grouped VIOS read privately in ST9 before client filtering.
Require a client association on each row for this proof. Record scoped observations
in the private result and compare them again during independent recovery.
A failed or conflicting read prevents a clean result even if a later read agrees.

## Consequences

A VIOS with an adapter-only row can stop ST9 for manual reconciliation.
[ADR 0168](0168-vscsi-mapping-adapter-target-identity.md) still governs ordinary inventory.
The private comparison neither authorizes a detach nor establishes release eligibility.

## Considered & rejected

- **Keep the existing read.** `verified:` At f27ca824b, client_storage.py lines 1228–1249
  turn missing mappings into an empty list and filter out unknown clients.
- **Change the public listing.** `verified:` The captured unmapped adapter in
  tests/storage/test_mapping_inventory.py lines 208–250 relies on a missing client link.
  [ADR 0459](0459-shared-inventory-validation.md) preserves this behavior.
