# ADR 0469: HMC resource UUID ownership

## Status

Accepted

## Context

ADR 0013 gives REST name resolution to `resource_identity`. Client helpers
also need the UUID grammar specified by ADRs 0112 and 0160 (#2360).

## Decision

Keep selector policy in resolution. Put the string predicate, strict schema
and validated lowercase comparison key in `hmcpctl._resource_uuid`, independent
of client and resolver imports. Preserve the existing predicate import.

## Consequences

Clients can validate raw identities without loading resolution. Keep original
text for requests. The key proves syntax only. Callers still decide containment,
duplicates, missing evidence and protocol envelope handling.

The VIOS AME and boot source packets select `resource_identity.py` for
individual hashing. Their commit and tree checks cover the new module,
which falls outside the selected file list (ADR 0357).

## Considered & rejected

- Keep the predicate in resolution. verified: at `0108a5c0f`,
  `src/hmcpctl/resource_identity.py:12` already imports `summary_for`
  from client resolution, so importing back creates a dependency cycle.
- Maintain separate client rules. judgment: two owners make future changes
  harder to coordinate across validation and comparison.
