# Resource identity in LPAR lifecycle operations (#2373)

## Problem

A partition may change UUID spelling between a containment feed and detail,
or a saved profile between inventories. Raw comparisons can reject the
same target. Folding unchecked evidence can accept malformed targets.

## Global Constraints

Use Python 3.11 through 3.15 on hosted amd64 CI with existing dependencies.
Follow ADRs 0469 and 0470. Preserve exact names, request spelling, scope,
ownership, ETags, duplicate policy and public and persisted contracts.
Verify offline only.

## Binding and freshness

Use `resource_uuid_key` where an operation needs a comparison or ledger key.
Keep original identifiers alongside keys for HMC requests. Coercing or
rewriting the entire inventory would lose evidence and request spelling.

- Bind the observed owner to the same partition and system. Keep the
  unrelated-partition path, exact CLI names, collision checks and stamp
  fallback refusal. Compare captured affinity system UUIDs by key and keep
  captured system and partition names exact. Use the contained profile spelling for activation.
- Preserve system and partition spelling during power and handoff reads,
  authorization and new submissions. Keep the existing lowercase keys for
  guards, holds, lookups, effects and results. #2396 owns durable replay.
- Compare boot and security policy observations with the authorized target
  before submission and on readback, including name and kind checks.
  Bind supplied managed-system UUIDs on the policy name and capability
  reads to the selected system. Keep support for omitted optional fields.
  Preserve the operation's error channel and distinguish missing evidence
  from proven disagreement where the operation reports that distinction.
- Check partition containment and profile identity through selection,
  rename, save, recovery and deletion. Compare UUIDs in association paths,
  job targets and request echoes separately from exact protocol components.
  Validate Atom identifiers separately from their supported envelope.
  Preserve exact names, job IDs and settings. Distinct profiles sharing a
  spelling-independent key in one inventory remain ambiguous.
- Compare delete inventories by validated keys, preserving the original
  selection for DELETE. Match records before comparing their native content.
  Keep ADR 0242's independent ETag and exact XML freshness and preservation
  checks. A spelling change in the feed can match while a changed raw
  profile document still fails the content check.

## Success

Offline tests exercise the shared corpus, mixed case across observations,
invalid or missing evidence, real drift, wrong parents and duplicate keys.
Assert refusal before mutation and honest outcomes after submission.
Retire 43 LPAR occurrences from the guard inventory. Reassign only the owner
of the 29 system profile and four VIOS boot entries to #2375.

## Failure model

- Actors and deployments — operators and authenticated MCP, CLI and library
  callers accessing HMC through the existing client.
- Invariants and assets — authorized writes, retained profiles and ownership
  evidence, stable hold and operation identity, accurate reported outcomes.
- Accepted failure classes — concurrent external changes after the final
  observation remain possible under the existing exclusive writer contract.
  Unverified writes still require reconciliation.
- Covered elsewhere — #2370 owns native client parsing and freshness,
  #2369 resolution, #2396 ledger comparisons and replay, #2375 system
  profiles and VIOS boot. ADR 0242 governs full document comparison.

## Threat model

- Boundaries — caller selectors, HMC inventory, XML, links and job echoes,
  and the existing local hold and operation store. No new or widened boundary.
- Actors — a caller can supply stale or malformed selectors. Remote responses
  can disagree or be incomplete. Trust the configured client and local store.
- Controls — validate UUIDs before equality, retain scoped ownership and
  exact name checks, preserve origin, containment, XML bounds and ETags,
  and use validated keys for local lookups. Keep bounded diagnostics without
  adding raw remote values. Refuse invalid required evidence before mutation.
- Exclusions — transport authentication and local store integrity remain
  existing client and deployment responsibilities.
