# Partition evidence for decommission (#2432)

## Problem

A journal target can disagree with the guard. A case change can also make
a listed partition appear absent. Either can misdirect a resume.

## Scope

Keep selection and ownership in decommission core. Keep effect interpretation
in operation. Reuse the checked inventory reader before projection because
a flattened list loses pagination and conflicting identifiers. Preserve
inspection, handoff, power and provisioning callers of shared helpers.
ADRs 0320 and 0469 already govern these decisions.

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
- C2. Require the saved power or deletion key, kind and complete
  `lpar:<uuid>` target to agree with the guarded system and partition.
  Check these bindings even when resuming an applied effect. Only a scoped
  member observed inactive confirms uncertain power. A complete system list
  can establish absence on worker resume. Preserve the inline guarded
  detail 404 rule and leave other inline observations unconfirmed.
  No retry on ambiguous evidence.
- C3. Compare validated UUID keys and keep canonical journal identities.
  Remove the 16 corresponding inventory entries. Leave adapter and mapping
  targets to their own readers.

## Failure model

- Actors and deployments — CLI and MCP operators and in-process API users
  starting, previewing or resuming a journaled teardown.
- Invariants and assets — availability, one authorized partition, correct
  recovery status and retained ownership protection.
- Accepted failure classes — unavailable evidence can pause work. The
  operator can reconcile under ADR 0320. Reads cannot prevent an external
  change after the final observation under the existing writer model.
- Covered elsewhere — ledger semantics #2396, adapters #2433, mappings #2434,
  owned storage #2435 and reconfiguration #2398.

## Threat model

- Boundaries — existing operator selectors, HMC listings and details,
  ownership snapshots, guard and journal observations. None added or widened.
- Actors — trust installed policy and local operation engine. Validate caller,
  service and stored identities independently.
- Controls — C1 checks scoped REST evidence before ownership or mutation.
  C2 binds replay before relying on state or absence. Preserve existing
  errors and sanitized journal diagnostics without adding raw response data.
- Outside scope — separate storage proofs above and concurrent replacement
  beyond the existing observation window.

## Validation

Offline transport, operation and caller tests cover the shared corpus, changed
targets, duplicates, wrong parents, partial pages and real absence. Check wire
spelling and journal keys through execution and replay. Run the UUID guard.
