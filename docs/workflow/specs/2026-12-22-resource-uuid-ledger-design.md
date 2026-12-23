# Resource UUIDs in partition guards, ledger lookups and power replay

## Problem and scope

In #2396 a non-terminal operation or ledger owner can disappear from a
lookup when one spelling changes case. A submitted power path can also
preserve the HMC spelling while its guard is lowercase. Apply
[ADR 0469](../../adr/0469-resource-uuid-ownership.md) to these comparisons
under #2360 and #2366. Keep the decisions on persisted identity in ADRs
0190, 0193, 0199, 0323, 0327 and 0329. Rewriting saved identifiers would
change digest inputs. Folding only incoming values misses existing mixed-case rows.

## Success

1. Holds retain their lowercase key and exact release credentials. The
   logical store validates system and partition UUIDs together. Check both
   columns against validated keys with SQLite ASCII case-insensitive
   equality inside the current write transaction. The existing unique index
   alone distinguishes case. Exclude the operation itself, honor terminal
   release and preserve the original guard on repeated acquisition. Before
   resume or boot, refuse a partial or malformed saved guard and a second
   active owner. Keep unguarded work and abandonment available.
2. The store applies the same equality to system and partition filters on
   ledger reads, removal and terminal reclamation. Keep the newest-request
   rule separate from the unique-owner query, which must expose a second
   owner or resource. For ownership and removal, compare only the requested
   fields. Validate LPAR, VIOS and volume group UUIDs before comparing.
   Missing or invalid stored UUIDs cannot establish a match. Keep names and
   other fields exact. Preserve unreadable-row evidence requirements and
   require matching deletion evidence for reclamation.
3. Power replay checks the partition in the effect against the saved guard
   before using it, including on an applied effect. Caller-driven checks
   also compare the resolved system and partition and retain the observed
   request spelling. The facade compares the submitted partition with
   that guard. Keep protocol labels, job action and parameters exact.
   Validate receipt integrity over the original data.
4. Offline tests reopen mixed-case records and exercise distinct resources,
   invalid identities, refusal before another write, saved keys, original
   lookup results and a fixed receipt digest. Keep the database schema,
   journal, requests, selectors and public contracts unchanged.
5. Remove the 16 migrated #2366 entries from the UUID inventory. Exercise
   the guard, focused tests, full verification, hooks and CI.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64. Offline tests only.
Keep names exact, validate resource UUIDs with the shared primitives and
preserve original wire spelling and persisted formats.

## Failure model

- Actors and deployments
  - Local CLI, MCP and library callers using an existing SQLite journal.
  - Concurrent attempts, process restarts and HMC responses.
- Invariants and assets at stake
  - One active guard per system and partition. No cross-target replay.
  - Stable digests and keys, exact names and evidence-backed removal.
- Accepted failure classes
  - An uncertain power outcome may require operator reconciliation under
    ADR 0199 because the observed state alone can be inconclusive.
- Covered elsewhere
  - Provisioning #2397, reconfiguration #2398 and decommission #2399
    own their workflow-specific evidence. Transient power belongs to #2373.

## Threat model

- Boundary inventory
  - Existing caller selectors, HMC inventory, journal rows and job receipts.
    No new or widened access boundary.
- Actor model
  - Local operators control requests. Treat returned and replayed identities
    as unverified. Trust the existing store location and process lock.
- Controls
  - Keep scoped resolution and authorization. Use validated UUID keys and
    bound SQL values. Preserve invalid evidence without treating it as proof.
  - Check the effect target, path, parameters and original receipt digest.
    Conflicts stop replay or require attention. Report refusal reasons without
    adding request or credential details.
- Out of scope
  - Host compromise and forged journals are outside the local trust model.
    Digest checks detect inconsistent evidence and provide no authentication.
