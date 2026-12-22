# UUID evidence for resource sharing and memory (#2372)

## Problem

A pool read can look inconsistent solely because the system UUID changed
case. Permissive UUID parsing can also make a malformed member look valid.
An incorrect match can authorize a write or falsely report completion.

## Global Constraints

Use Python 3.11 or newer and existing dependencies. Verify offline on the
local host and hosted amd64 CI. Keep names exact and request spelling intact.
Leave public interfaces, stored formats and authorization policy unchanged.

## Scope and design

Apply [ADR 0469](../../adr/0469-resource-uuid-ownership.md) to #2372's
operations after #2363. Use `resource_uuid_key` for both sides of a comparison,
including set keys and the UUID fields inside tuples and snapshots. Rewriting
inputs would lose request spelling. Centralizing evidence decisions would
conflate callers with different rules for missing or repeated members.

- **Sharing and pools** compare the selected partition with its document
  before submission. Validate capacity members before counting entitlements.
  Reject repeated inventory identities even across feeds. Treat reported
  membership as a set. Check system and pool identity on independent readback.
- **Processor and memory changes and moves** compare the UUID separately
  from the exact kind, names, numeric IDs and other admission facts. Include
  the full snapshot rechecks and postconditions. Statistics also bind the
  selected system to the CLI name. Persistent memory checks the volume UUID
  before using it as a mutation target and when verifying the result.
  Check supplied partition identity against the authorized partition
  before relying on its numeric ID or state under
  [ADR 0373](../../adr/0373-persistent-memory-volume-operations.md). Preserve
  support for omitted optional evidence.
- **Creation memory and paging** validate identifiers before lossy projection.
  Accept supported Atom wrappers only where the reader already handles them.
  Keep original identifiers for detail requests, with validated keys in
  comparison records and duplicate checks. Check each UUID component of a
  contained link while preserving its origin, route and resource kind checks.
  Compare providers, devices and profiles across observations without folding
  names or other metadata.

## Success

C1 and C2 require case-only variants to agree and malformed evidence to fail
admission where identity is required. After submission, an unreadable identity
cannot establish a match or a difference. A valid contradictory observation
remains visible even alongside missing evidence under the caller's existing
outcome rules. C3 exercises the shared corpus, wrong identities, exact names,
wire paths and write counts. Retire the 94 #2372 entries and check the three
manual loops in the [guard inventory](2026-12-21-resource-uuid-guard-design.md).

## Failure model

- Operators use the CLI or MCP operations against managed systems.
- Incorrect identity risks a write to another partition, lost capacity,
  an unsafe volume operation or false verification.
- Independent reads can race another writer. Keep the existing freshness
  checks, single attempts and uncertain outcomes. These checks cannot
  establish causation or provide a transaction.
- #2370 owns client evidence. Operations can check the projected volume
  identifier, but cannot recover padding removed during XML projection.
  #2373 owns lifecycle checks, #2374 other
  creation and plans, and #2375 shared inventory readers. This change uses
  their existing contracts. The offline guard supplements behavior tests.

## Threat model

- Existing inputs are operator selectors, HMC XML, projected identities
  and native observations. No new or widened trust boundaries.
- Authenticated operators can be mistaken. HMC data can be stale, malformed
  or inconsistent. Trust the configured transport and ownership controls.
- Keep selector resolution, ownership, capacity and exact native checks.
  Validate resource identities at comparison and before using raw links.
  Keep existing XML limits and error handling. Add no raw payload diagnostics.
- A compromised HMC providing mutually consistent false evidence is outside
  the identity comparison contract. Transport and credentials stay with
  the client. No live hardware or release operations.
