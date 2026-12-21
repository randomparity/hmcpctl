# Offline resource UUID enforcement (#2362)

## Problem

The client request-path tests check segment safety. The same resource can
also appear in a schema, an inventory key or an operational script. Apply
[ADR 0470](../../adr/0470-resource-uuid-enforcement.md) without changing
runtime behavior, selector policy or the request-path tests.

## Global Constraints

Python 3.11 or newer, standard library only for the check. Run offline on
local checkouts and hosted amd64 CI, Python 3.11 through 3.15. Preserve the
shared owner, exact names and original UUID spelling.

## Detection and review

Run `just resource-uuid` on Python under `src/` and `scripts/`, including
nested files. Parse without importing. Only `src/hmcpctl/_resource_uuid.py`
owns the grammar, schema and comparison key. Check for these signals.

- Standard UUID parsing or schema annotations including import aliases,
  copied UUID patterns in regexes or schemas, and manual shape checks such
  as 36 characters or 8-4-4-4-12 groups.
- Local UUID validation or normalization wrappers. Keep protocol parsing,
  generation and shared helper calls distinct.
- Case conversion, equality, membership and identity keys with a recognizable
  UUID operand such as a variable, attribute or literal field access.
  Preserve plain presence checks and exact non-UUID name comparisons.

Review `scripts/resource_uuid_sites.tsv` alongside source changes. A row
names the migration issue or the distinct protocol, test and reason, then
identifies the occurrence per ADR 0470. Remove a migrated row. Review new
exceptions individually, including what their tests prove. The guard can
check a test reference, while pytest exercises the behavior.

## Manual inventory

At `e1bfa0bdb`, #2366 owns the following cases in
`src/hmcpctl/operations/logical/` that need checks beyond recognizable
Python operands.

- `holds.py` lines 90, 147, 173, 186, 243, 245 and 295 use equality
  with durable keys. Lines 112–113 fold system and partition identifiers
  to check for active operations. Preserve stored spelling and lookup semantics.
- `store.py` lines 76 and 95 define key constraints. Lines 763 and 997
  fold both IDs. Lines 826, 937 and 1021 compare stored spelling. Lines
  958–966 use NOCASE for partitions only.
- `store.py` lines 687–697 fold selected mapping fields. Line 980 compares
  generic keys by value in `ledgered_elsewhere`. Review its callers in
  LPAR reconfiguration and provisioning with mixed-case UUIDs and exact
  disk names. Line 1028 compares decoded fields in `remove_ledger` during
  decommission. Line 787 of `engine.py` compares a saved partition tuple.

Other mapping and indirect identity checks found by inspection at the same
commit have the following owners. #2378 reconciles the inventory at closure.

- #2369 owns the candidate set in `client/client_resolution.py:29`.
- #2372 owns the LPAR readback loops in
  `memory/current.py:239`, `memory/move.py:161` and `processors/current.py:515`.
- #2375 owns the remaining LPAR accelerator readback in `accelerator.py:201`.
- In `scripts/live_test/arms/`, #2380 owns `partition_profiles.py:182,343,584`,
  #2381 owns `memory_statistics.py:538`, and #2383 owns
  `ethernet_update.py:530,673` and `vnic_creation_policy.py:2269,2368`.
  Distinguish identity checks from required exact journal bindings.

## Success

Unclassified occurrences, including a second identical expression, fail
with file, location and guidance to use `is_uuid`, `ResourceUUID` or
`resource_uuid_key`. Stale, repeated or unowned entries and unsupported
protocol claims fail with an inventory location. Positive and negative
fixtures exercise both trees and exception evidence. The same check runs
under `just static` and the unrestricted prek hook used by CI.

## Failure model

- Actors and deployments — contributors, local hooks and hosted CI.
- Invariants and assets — one shared contract, occurrence counts, explicit
  owners and reviewable exceptions. Unreadable inputs fail the check.
- Accepted failure classes — indirect dispatch, runtime-built patterns,
  opaque aliases and generic data flow need manual review because syntax
  alone cannot prove identity. Identical syntax moved within a scope can
  keep its ordinal. Ambiguous matches require human classification.
- Covered elsewhere — #2363–67 own migrations. Request-path tests cover
  construction safety. Pytest and code review establish test relevance.

## Threat model

- Added inputs are checkout Python and inventory rows. No existing trust
  boundary widens.
- Contributors supply changes. The checkout and CI already trust reviewed
  tooling, while the scanner treats inspected files as data.
- Parse source without evaluation. Match protocol references against tests
  discovered in the checkout. Report locations and rules without dumping
  source or executing inventory text.
- Malicious edits to CI or the guard itself require repository review.
  This check cannot contain an untrusted checkout executing its own tools.
