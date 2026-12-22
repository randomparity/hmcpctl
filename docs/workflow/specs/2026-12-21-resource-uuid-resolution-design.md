# HMC resolution with validated UUIDs (#2369)

## Global Constraints

Python 3.11 or newer, existing dependencies only. Verify offline on local
Linux and hosted amd64 CI (Python 3.11 through 3.15). Preserve exact names,
wire spelling, selector policy, public interfaces and persistent formats.

## Resolution

Apply [ADR 0469](../../adr/0469-resource-uuid-ownership.md) at existing
comparison sites. Folding the response on input loses original spelling.
Reimplementing UUID grammar in each resolver would defeat the shared guard.
Keep validation and comparison in the shared helpers and policy in callers.

- C1. Resource identity resolves exact names from quick summaries. A lone
  nonempty UUID placeholder can describe a sparse system (ADR 0197).
  Missing or malformed UUIDs cannot establish identity. Check the system
  hold before rejecting the placeholder so the guard can report
  `system_hold_unverified`. Distinct identities are ambiguous.
  Reuse client summary lookup to check the selected identity across the feed,
  including aliases under other names. Collapse summaries equivalent except
  for UUID case. Refuse conflicting fields. Keep the original row for callers.
- C2. Client ambiguity checks require valid, distinct candidate UUIDs, including
  scoped queries. Join ambiguous children by validated keys. Preserve the
  original candidate for diagnostics and the operating parent's UUID for its
  read. Require valid operating parent metadata and exactly one matching
  occurrence per candidate. Apply C1 to operating parents, checking for
  conflicting aliases even among skipped systems. Collapse equivalent parent
  summaries before reads. Preserve raw fleet bounds, timeout and diagnostics
  for skipped systems. A repeated child observation still fails.
- C3. A named partition or VIOS must yield a valid UUID before use. Keep
  missing-resource diagnostics. A supplied system still requires positive
  UUID membership in its feed, even under ownership override (ADR 0226).
  Leave omitted and blank scope discovery with its existing callers (ADR 0094).
  SSH matches validated UUID fields in CLI rows, skipping unusable rows.
  Conflicting names for the selected identity raise `HMCValidationError`
  to stop fallback before a write. Keep `HMCCLIError` for command failure
  or no match. Preserve CLI name field parsing and skipped-system context.

## Success

Exercise C1–C3 with mixed spelling and malformed inventory, distinct identities,
conflicts, wrong parents and original request targets. For C4 remove the
#2369 entries and verify the guard still rejects a local comparison.

## Failure model

- Actors and deployments — CLI, MCP and library callers using HMC REST or SSH.
- Invariants and assets — correct mutation target, scope, duplicate policy,
  bounded discovery and diagnostic identity.
- Accepted failures — unrelated invalid IDs cannot prove a match and can be
  ignored. Unreadable systems may prevent proving placement under the existing
  discovery limits.
- Covered elsewhere — inventory #2370, strict facade checks #2371, domain
  witnesses #2373.

## Threat model

- Existing boundaries are user selectors and HMC quick summaries, child
  feeds, search results and CLI output. No new or widened access.
- Callers may submit mismatched selectors. HMC data can be inconsistent.
  Transport and authorization remain with the existing client and guards.
- Check selectors and returned identities before comparison. Require exact
  names, enforce C1–C3 and preserve existing request limits. Keep diagnostic
  names, UUIDs and state without adding raw response bodies.
- Transport compromise and changes between discovery and execution remain
  outside this comparison change. Resolution checks evidence from the reads
  it receives and cannot lock a remote system.
