# Checked mapping and backing evidence for decommission (#2434)

## Problem

The inline facade reads each VIOS through `checked_storage_detail`. CLI and MCP workers
use a permissive read that takes the first entry of the reply and checks nothing. Their
planning, owned-storage cleanup and replay then rely on it, so a partial reply can
confirm an unmap. Neither mode checks a link inside a backing element: a physical volume
or logical unit that links to an owned virtual disk is filed under its own kind and never
counted against the disk. Replay also takes a mapping ID held by another client as proof
that this client's mapping was removed.

## Scope

Keep `checked_storage_detail` in `decommission/core.py` as the one owner of mapping
evidence, and use it for planning, cleanup and replay in both modes. The permissive read
leaves decommission. `inspect` and provisioning keep their calls to the shared reader, so
strict `inspect` and installer checks also refuse a VIOS with an unexpected backing link.
Fixing only `_references` would leave planning and replay open.

## Global Constraints

Python >=3.11, hosted amd64 3.11–3.15, existing dependencies only.
Keep wire spelling, journal formats, keys and digests. Offline verification only.

## Success

- C1. Both modes take the VIOS list from the checked partition listing, which refuses a
  duplicate. A listed VIOS without a UUID blocks planning and cleanup. As today, a worker
  reads HTTP 204 from an operating system as no VIOS, and the facade refuses it. Each
  detail names the requested VIOS and the guarded
  system. Its vSCSI rows pass the existing checks of client link, adapter and target
  names, storage kind against target kind, and storage name against `BackingDeviceName`.
- C2. The only link a mapping's `Storage` element may hold is one `VolumeGroup` child of
  the backing element, in the form `/rest/api/uom/VirtualIOServer/{V}/VolumeGroup/{G}`
  for the VIOS that was read. Any other `href` there refuses the VIOS, whatever the
  storage kind or the order of the rows. Cleanup also keeps an owned disk when a backing
  of another kind carries its exact name and volume group link, and owned media when a
  backing of another kind carries its exact name and any volume group link.
- C3. When a VIOS is refused, a non-dry-run decommission stops before power-off, cleanup
  retains the owned items as `inventory_incomplete`, and replay leaves the unmap open.
- C4. Replay matches the saved key and target before any read. An absent mapping ID is
  `applied`. The ID held by the guarded client is `not_applied` for a worker and
  `needs_attention` inline, as today. The ID held by another client is
  `needs_attention`.
- C5. If an unmap is recorded as applied but its mapping is listed again for the same
  client, teardown stops before its next write with a warning that names the VIOS and
  mapping, and cleanup keeps the item as `inventory_incomplete` with its `mapping_id`.
  The operation pauses. A VIOS refused on a resume also stays visible in the result's
  warnings.
- C6. An unloaded optical mapping is still detached. A server adapter that serves no
  client is not a mapping and no longer blocks, unless its slots contradict another
  adapter's. The captures `rest-vios-groups-comma` and `rest-vios-groups-comma-v11r2`
  are accepted in both modes, and `rest-vios-scsi-mapping`, `-unmapped-adapter` and
  `-replace-storage`, which hold no fibre channel group, for a worker and at the
  narrower query they were taken with. The last needs distinct adapter IDs, which
  redaction merged. The 13 mapping rows leave `scripts/resource_uuid_sites.tsv`.

## Failure model

- Actors and deployments — authorized CLI and MCP workers and inline Python callers
  against one HMC.
- Invariants and assets — no unmap, and no owned-disk or media delete, planned or
  confirmed from partial or contradictory mapping evidence. Interrupted operations stay
  recoverable.
- Accepted failure classes
  - A foreign mapping without adapter or target names, or without readable storage, now
    stops a worker as it already stops the facade. The operator fixes the VIOS or the
    mapping and resumes.
  - A truthful link form that C2 does not list is refused. No capture under
    `tests/fixtures/live` holds any link inside `Storage`, so the accepted form rests on
    the documented group URI, not on an observed one.
  - State can change between a read and the write. The unmap itself rereads the VIOS and
    matches the ID and client under the ETag.
  - Virtual fibre channel rows still only warn for a worker (ADR 0192). The unmap never
    touches them, so replay and cleanup do not check them in either mode.
- Covered elsewhere — group contents, ledger rows and delete settlement (#2435), final
  inventory (#2378), partition targets (#2432), adapters (#2433).

## Threat model

- Boundaries — existing VIOS responses and saved journal effects. None added or widened.
- Actors — the HMC is authenticated but its responses may be partial or inconsistent.
  Saved effects may be inconsistent with the guard.
- Controls — C1 and C2 check responses, under the existing XML limits, before any
  filtering by client, kind or name. C4 checks the saved effect before any read. Errors
  name the VIOS UUID and, for an unexpected backing link, the mapping ID. They do not
  carry link targets or other resource content.
- Outside scope — an HMC that is consistently untruthful, and replacement of the whole
  local store.
