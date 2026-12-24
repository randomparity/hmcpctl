# Complete adapter inventories for decommission (#2433)

## Problem

Decommission reads four client adapter feeds to plan, to refresh before detach and to
settle an interrupted delete. The feed check recognises only a literal `next` link, and
ignores links and content that name another partition or adapter. Replay then takes a
missing UUID as proof of deletion, even on a partial page.

## Scope

Keep the feed check in `decommission/core.py` behind `_inventory_adapters`, which its
three callers already share. Build it on the checked Atom reader that partition,
network and storage reads use, and drop the local checks that reader covers. Replay
keeps journal interpretation in `decommission/operation.py`. Fixing only the
classifier would leave planning and refresh open.

## Global Constraints

Python >=3.11, hosted amd64 3.11–3.15, existing dependencies only.
Keep wire spelling, journal formats, keys and digests. Offline verification only.

## Success

- C1. Refuse a feed whose Atom links include `next`, `prev` or `previous` in any letter
  case, alone, in a list or as the IANA relation URI. Refuse a response that carries a
  `Link` or `Content-Range` header, as the shared reader does.
- C2. For each entry in the four adapter feeds:
  - The entry ID, and `AtomID` and `AdapterUUID` when supplied, name one UUID. The
    content is one resource of the requested kind.
  - A supplied `LocalPartitionID` equals the partition number (ADR 0374). An unknown
    partition number cannot confirm one.
  - A feed or entry SELF link names the requested collection or the entry. Other
    Atom links there cannot name a different partition, adapter kind or
    adapter UUID.
  - A UUID appears once across the four feeds, compared by `resource_uuid_key`.
- C3. An HTTP 204 without a body or partial marker, and a complete feed with no
  entries, still mean no adapters.
- C4. Replay first matches the saved key and target to the guarded partition and an
  adapter kind that decommission deletes. It then reads the guarded partition's number
  through the checked partition reader and runs the same four-feed inventory. Absence
  from all four feeds is `applied`. The saved kind and UUID together are
  `not_applied`. Anything else, including the UUID under another kind, stays open.
- C5. Final revalidation compares kind and UUID key. Journal keys and targets keep
  their lowercase text and requests keep the observed spelling. The 10 adapter rows
  leave `scripts/resource_uuid_sites.tsv`.

## Failure model

- Actors and deployments — authorized CLI and MCP workers and inline Python callers
  against one HMC.
- Invariants and assets — no adapter or partition deleted, and no deletion confirmed,
  from partial or contradictory evidence. Interrupted operations stay recoverable.
- Accepted failure classes
  - State can change between a read and the next write. The HMC offers no lock.
  - A partial feed with no marker is indistinguishable from a complete one.
  - A system that stops operating after the partition read may answer 204. That read
    requires a body and comes immediately before the feeds.
  - An unrecognised but truthful link form is refused, so decommission stops safely.
  - A worker run does not reread an adapter effect already recorded as applied
    (ADR 0320). The inline facade verifies it again.
- Covered elsewhere — partition targets (#2432), mappings (#2434), owned storage
  (#2435), final inventory (#2378).

## Threat model

- Boundaries — existing HMC adapter responses and saved journal effects. None added
  or widened.
- Actors — the HMC is authenticated but its responses may be partial or inconsistent.
  Saved effects may be inconsistent with the guard.
- Controls — C1 to C3 check responses with the existing XML parser limits before use.
  C4 checks saved effects before any read. Feed check failures name the adapter kind
  and the failed rule, not link targets or resource content.
- Outside scope — an HMC that is consistently untruthful, and replacement of the whole
  local store.
