# Client inventory and link identity (#2370)

## Global Constraints

Python 3.11 or newer, existing dependencies, offline tests and amd64 CI.
Preserve selector policy, exact names, error types, public interfaces and
persisted formats. Keep original identifiers in requests.

## Design

Use [ADR 0469](../../adr/0469-resource-uuid-ownership.md) at the comparison
sites. Normalizing XML or JSON on receipt would lose request spelling and
could hide stale content. Keep raw text and use validated keys only for
identity comparisons, membership and internal joins. Apply these rules to
the #2370 inventory and the related comparisons on the same client paths.

- C1. Match partition observers on validated system and partition keys.
  Skip unusable quick summaries in the system fallback and reject conflicting
  names for the same key. Confirm the returned system UUID. Preserve exact
  searches and the actionable fallback error.
- C1. Check discovery and saved profile evidence before reduction. Separate
  Atom entry prefixes from raw UOM identities. Enforce the existing link
  origin, type, path and parent rules. Compare profile selectors by key.
  [ADR 0242](../../adr/0242-partition-profile-lifecycle-contract.md) still
  requires a stable opaque ETag and complete structural equality except for
  the outer publication text. Even a case change inside the XML can signal
  a stale snapshot.
- C2. Keep switch, VIOS and volume group evidence consistent across the
  requested path, Atom entry, UOM identity and applicable ownership links.
  Match media and mapping selections by key. Preserve the distinction between
  absent optional links and supplied invalid or conflicting evidence.
- C2. Retain strict duplicate checks on guarded inventories and pool links.
  Check VIOS and backing ownership before writing. Use keys to compare
  group membership on delete readback. Keep disk names, serials, device IDs,
  physical membership and other non-UUID evidence under their existing rules.

## Success

C3 exercises case variation, invalid input from the shared corpus, missing
and conflicting identities, stale profiles and wrong parents offline.
Check the exact request target and refusal before mutation. Remove the
47 #2370 rows from the guard inventory, including the five in
`documents/storage.py`. Verify the guard still detects local comparisons.

## Failure model

- Actors and deployments include CLI, library and MCP callers using HMC REST.
- Invariants protect mutation targets, containment and complete observations.
- Unusable fallback rows may leave a system unresolved. Rejecting a stale or
  unverified target is safer than selecting a different resource.
- Resolution belongs to #2369, raw grammar to #2363, facade comparisons to
  #2371 and domain operations to #2365.

## Threat model

- Callers supply selectors. The HMC supplies JSON, XML, links and ETags.
  No added or widened trust boundary.
- Validate raw UUIDs before comparing and keep protocol wrappers separate.
  Preserve URL and XML checks. Keep existing failure context without
  additional response logging.
- Keep authorization and transport with their existing owners. Identity
  matching cannot prevent concurrent changes after the last observation.
