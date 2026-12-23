# Partition evidence before decommission writes (#2432)

## Problem

A change in UUID spelling can hide a partition. A checked system listing
and a later partition read can disagree before an ownership check or write.

## Scope

Keep selection, ownership checks and guard creation in decommission core.
Check inventory before projection because a flattened list loses pagination
and conflicting identifiers. Preserve inspection, handoff, power and
provisioning callers of shared helpers. ADRs 0320 and 0469 still govern.

## Global Constraints

Python >=3.11, existing dependencies and supported platforms. Preserve exact
names, numeric IDs, authorization, holds, wire spelling and saved formats.
Offline fixtures only. No live HMC, public changes or ledger migration.

## Success

- C1. Select one UUID and one ownership name in the managed system.
  Compare checked listing and detail at ownership resolution and subsequent
  reads. Stop before the affected action on ambiguous, conflicting or
  malformed identities, including supplied parent, ID and preview evidence.
  Preserve optional IDs when absent. Ownership override still requires identity.
- C3. Compare validated UUID keys and keep canonical guard identities.
  Remove the ten selection, ownership and guard entries from the inventory.
  Preserve original UUID spelling in requests.

## Failure model

- Actors and deployments — CLI and MCP operators and in-process API users
  starting, previewing or resuming a journaled teardown.
- Invariants and assets — availability and ownership of one authorized
  partition on one managed system.
- Accepted failure classes — unavailable evidence can pause work. The
  operator can reconcile under ADR 0320. Reads cannot prevent an external
  change after the final observation under the existing writer model.
- Covered elsewhere — power and deletion journal effects and replay #2443,
  ledger semantics #2396, adapters #2433, mappings #2434, owned storage #2435
  and reconfiguration #2398.

## Threat model

- Boundaries — existing selectors, HMC listings and details, ownership
  snapshots, supplied preview and guard. None added or widened.
- Actors — trust installed policy and local operation engine. Validate caller
  and service identities independently.
- Controls — C1 checks scoped REST evidence before ownership or mutation.
  C3 preserves canonical guard keys. Retain existing sanitized diagnostics
  without adding raw response data.

## Validation

Offline transport and caller tests cover the shared UUID corpus, changed
targets, duplicate identifiers and wrong parents. Check wire spelling
and guard keys through the workflow. Run the UUID guard.
