# Resource UUIDs in transient domain inventory (#2375)

## Problem

A case change can move a system across a cursor, hide an existing
partition in a deployment snapshot or make a verified member look stale.
A sparse summary can label a system without supplying a usable read target.

## Global Constraints

Use Python 3.11 or newer and existing dependencies. Verify offline on Linux
amd64 with local Python 3.11 and hosted Python 3.11 through 3.15. Keep
public interfaces, wire spelling, persisted formats and exact names.
Use the [shared UUID contract](../../adr/0469-resource-uuid-ownership.md).

## Scope and success

For #2375 C1 and C2, operations compare validated resource keys. Keep the
original row for requests and results, including the VIOS selected for
volume group changes. Preserve existing normalized presentation fields.
A global rewrite of response dictionaries would lose wire spelling and
could alter disk names, unrelated identifiers or preserved payloads.

- Logical inventory sorts, groups and resumes on the same UUID keys.
  Preserve the first selected system. For partition rows tied on a key,
  use spelling only to retain their prior order within that key. Resume
  after the exact spelling when present, otherwise after the key. This
  preserves distinct spellings on a stable feed across pages. Identical
  duplicates at the boundary still share one cursor position.
  A selected placeholder produces unavailable sources and no partition
  request. Continue reading healthy systems. Ignore unusable identities
  where enumeration already omits missing rows. Fleet retry evidence
  requires a valid matching system. A malformed profile UUID cannot
  establish a utilization claim.
- Deployment compares snapshot sets by key and still requires a single
  row for the new identity before stamping. Keep advisory failure reporting.
- For accelerator, affinity, inspection and shared partition observations,
  validate raw details and recheck membership by kind and key. Keep names,
  numeric IDs, placement and ownership checks. After an effect, unusable
  readback cannot establish drift or success.
- For adapter reads, inventory, refresh and verification, compare resource
  keys and retain slot checks, exact preservation of unrelated resource
  data, and existing duplicate refusal. Keep system and partition spelling
  when reading the selected parent and its children.
- For storage, retain exact disk names and supported unscoped mapping
  forms. Validate explicit group IDs before comparing. An invalid group
  on evidence for the target disk cannot justify treating it as unmapped.
  Preserve refusal for incomplete or ambiguous volume group selection.
  Authorize each disk growth mapping and list each authorized client once
  by key, retaining its first spelling.
- System profile inventory, selectors, refresh, metadata and activation
  use keys for membership, profile witnesses and comparisons of snapshots,
  records and facts. In recognized parent and profile links, compare UUID
  segments by key while retaining path shape, destination, resource kind
  and conflicting-reference checks. Preserve opaque fields. VIOS boot
  compares REST identity with fresh reads and native evidence by key,
  retaining exact name, numeric ID and description.

For C3, exercise these outcomes offline with the shared corpus, mixed-case
refreshes, malformed, missing and conflicting observations, including
no-write assertions. Remove the 52 #2375 entries and 33 system profile
and VIOS boot entries assigned here from #2373. Run the existing
[UUID guard](../../adr/0470-resource-uuid-enforcement.md) unchanged.

## Failure model

- Actors and deployments — CLI, library and MCP callers using an HMC,
  plus offline test and CI runners.
- Invariants and assets — correct read and write targets, diagnostic
  status, unique ownership evidence and disk mappings.
- Accepted failure classes — transient read failures can leave outcomes
  unavailable. Existing operation results bound the uncertainty.
- Covered elsewhere — #2370 client links, #2371 facade, #2372 pools,
  #2373 lifecycle, #2374 transient plans and #2366 persisted workflow keys.

## Threat model

- Boundaries — existing selectors and cursors, HMC REST identities and
  links, native rows and mutation targets. No added or widened boundary.
- Actors — treat caller text and HMC observations as untrusted. Rely on
  existing client transport checks and operation authorization.
- Controls — validate cursor structure and resource UUIDs, retain exact
  names, scope and ownership, reject ambiguous mutation evidence before
  dispatch. Retain existing error channels without adding raw payloads.
- Outside scope — client protocol parsing and persisted replay have
  separate owners. Existing exclusive-writer requirements govern races.
