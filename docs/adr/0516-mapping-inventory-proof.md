# ADR 0516 — Validate general vSCSI backing evidence before filtering

## Status

Accepted for [#2423](https://github.com/randomparity/hmcpctl/issues/2423).

## Context

A missing mapping collection can look empty. Once projected, a logical target
missing its disk looks like an unloaded optical drive. Delete and detach also
use the general reader.

## Decision

Apply [ADR 0459](0459-shared-inventory-validation.md)'s validation order to
general vSCSI inventory. Check the original grouped VIOS response and backing
names before LPAR selection. Reject missing inventory and contradictory
evidence through the existing operation error. Retain unidentified mappings
under [ADR 0168](0168-vscsi-mapping-adapter-target-identity.md).

## Consequences

An unreadable row can stop even a partition-specific read. An explicitly empty
collection, an unmapped server adapter and an unloaded optical drive remain
valid. A successful read makes no promise about later changes on the VIOS.

## Considered & rejected

- Keep the reader unchanged. verified: #2423 reproduces successful reads with
  missing storage or conflicting names.
- Check only the operation. verified: at 9e2cc503d, client_storage.py lines
  1308–1330 already discard missing collections and filtered rows.
- Apply optical ownership checks to general inventory. verified: ADR 0168
  requires listable rows without a complete mapping identity.
