# Guarded power and deletion replay (#2443)

## Problem

A partition effect can name a different target from the guard. Reading just
the UUID prefix or trusting an applied key can turn the wrong observation
into permission to continue decommissioning.

## Scope

Keep the two partition effects with the decommission workflow under ADRs
0320 and 0469. Share the check between journal steps, classifiers, body and
result projection. A classifier-only fix misses applied effects. Changing
the generic journal would make it interpret decommission-specific targets.

## Global Constraints

Python >=3.11, hosted amd64 3.11–3.15, existing dependencies only.
Keep exact names, authorization, wire spelling, journal formats, keys and digests.
Offline verification only.

## Success

- C1. Before retry, confirmation or reuse, require the ADR 0320 key and kind
  pair, exact `lpar:<uuid>` target and valid guarded system and partition.
  Compare with `resource_uuid_key`. Check supplied deletion receipt UUIDs.
  Check effects by key or kind before early completion or cleanup and when
  returning stored or rebuilt results. Require the stored partition, blast
  radius and successful delete step UUIDs to agree with the guard.
  Leave a fresh operation without partition evidence free to acquire its guard.
- C2. Use the strict scoped partition reader for power and worker deletion.
  Only a listed match followed by its inactive quick state confirms power.
  Presence means worker deletion is not applied. Only proven absence confirms
  it. Inline deletion still needs a 404 for the checked target.
- C3. Preserve a validated saved target verbatim on retry. New journal values
  use lowercase keys. Reuse #2432 reads and retain its prewrite checks.
  Exercise old records offline and remove just the six matching inventory rows.

## Failure model

- Actors and deployments — authorized CLI and MCP workers and inline callers.
- Invariants and assets — one guarded partition, no false confirmation or
  repeat write based on conflicting evidence, recoverable journal.
- Accepted failure classes — state can change between reads. The existing
  guard coordinates local operations and cannot lock the HMC.
- Covered elsewhere — selection and prewrite ownership (#2432), adapters
  (#2433), mappings (#2434), owned storage (#2435), engine locking (ADR 0190).

## Threat model

- Boundaries — existing saved journal and result inputs, scoped HMC observations
  and authenticated write calls. No added or widened boundary.
- Actors — trust the engine's admitted operation and guard. Treat saved
  partition references and HMC observations as potentially inconsistent.
- Controls — C1 rejects contradictions before reuse. Classifiers leave mismatches
  unresolved, the body pauses, and projection refuses inconsistent records.
  C2 uses the existing checked reader for missing, duplicate, wrong-parent or
  partial rows. Keep existing error handling and ownership checks before writes.
- Outside scope — replacement of the entire trusted local store and untruthful
  but consistent HMC responses lack an independent source of truth here.
