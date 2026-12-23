# General vSCSI inventory evidence

## Problem and scope

[#2423](https://github.com/randomparity/hmcpctl/issues/2423) requires the
reader to distinguish missing data from a valid empty observation.
[ADR 0516](../../adr/0516-mapping-inventory-proof.md) extends the existing
inventory validation order. Callers and their write checks stay in place.

## Global Constraints

Python >=3.11, existing locked dependencies, Ubuntu amd64 CI on 3.11–3.15.
Keep exact names, UUID spelling, the grouped request, case-insensitive UUID
filter and the existing operation names and four result fields. No write,
authorization, live runner, hardware, dependency or public interface changes.

## Success

- For the grouped GET, accept one VIOS with one direct mapping collection,
  including an explicitly empty one. Reject an absent, unreadable, partial or
  ambiguous reply with `HMCError`. Check supplied VIOS identities against
  the request. Preserve stand-alone UOM and single-entry Atom envelopes.
- Validate the original XML for the collection and its rows before selecting
  an LPAR. A supplied storage element must describe one supported backing
  with its own exact name. Check a supplied server backing name for agreement
  and reject incompatible identified targets. An identified target without
  storage is valid only for an unloaded optical drive without backing evidence.
- The partition association may be absent. If supplied, its `href` must be
  nonblank. A nonempty link with no final partition segment still identifies
  no partition under ADR 0168.
- Keep the ADR 0168 null ID when adapter or target names are unavailable or
  targets are multiple. Retain readable backing data even without an ID.
  Keep the partition filter and projection for disks, physical volumes and
  optical media, including names on XML leaves carrying HMC metadata.
- Exercise mocked GET through the operation and tool serializer. Check the
  redacted #1250 capture, filtered and unfiltered controls and malformed rows
  outside a filter. Recheck detach and the offline ST40 tests.

## Failure model

- Actors and deployments — MCP, CLI and Python callers reading a configured HMC.
- Invariants and assets at stake — disk and mapping safety, complete inventory,
  unchanged authorization, write behavior and result shape.
- Accepted failure classes — a bad unrelated row stops a filtered read because
  the shared inventory cannot establish absence. Unidentified rows remain
  visible with null ID as required by ADR 0168.
- Covered elsewhere — ST40 creation and subsequent ownership checks (#2421,
  #2410), recovery (#2409), ST78 (#2401), ST9 (ADR 0481), optical behavior
  (ADR 0317 and #1900), hardware (#2279).

## Threat model

- Boundary inventory — existing HMC response to client, then inventory to
  operation consumers. No new or widened boundary.
- Actor model — configured HMC and its data may supply malformed XML or
  conflicting evidence. Treat even successful replies as unverified.
- Controls — existing HTTP and hardened XML readers, placement, cardinality
  and name checks precede filtering. Return ordinary errors without embedding
  raw mapping data in new messages. Keep authorization and POST guards intact.
- Out of scope — a consistent but false reply or concurrent changes after
  observation require independent evidence beyond the single read (#2410).
