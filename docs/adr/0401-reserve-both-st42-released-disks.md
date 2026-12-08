# 0401 — Reserve both released disks for the two-disk ST42 run

## Status

Proposed for #2046. The campaign assigned this number.

## Context

[ADR 0398](0398-st42-disk-reservation-and-custom-output-ownership.md) places one durable current
reservation per released PVID and keys each attempt to that disk. The opt-in two-disk ST42 run
([design](../workflow/specs/2026-12-07-st42-two-disk-membership-design.md)) also writes group
membership on a second released disk. If the attempt were recorded only under the first disk,
the second disk could be released, or reserved by a one-disk attempt, while the two-disk group
might still hold it.

## Decision

This amends ADR 0398's binding of each attempt to one released disk. One durable current
reservation per PVID still holds, but a two-disk attempt holds the current slots of both PVIDs:
the first disk's slot is the authority, and the second disk's slot mirrors it. Archive-before-reuse
applies to each slot unchanged. Retirement qualifies the attempt once, from the primary slot and
its original result; the mirror slot takes the primary's terminal row and is archived under its
own disk's key.

The two-disk attempt reserves both PVIDs. It takes both disk locks in sorted PVID order and
holds them for the whole attempt. One attempt row, which names the second disk, is written at
every checkpoint. It goes first to the first disk's current slot, the primary, and then to the
second disk's current slot, a mirror. Before the attempt is reserved, each slot must be empty or
hold terminal evidence for an attempt that names that slot's PVID. A terminal row, primary or
mirror, is archived under its own disk's key. Recovery takes both locks and qualifies the attempt
from the primary. It requires the mirror to hold the same attempt and rewrites the mirror to
equal the primary. The one-disk row shape, its `Release` record and the single-slot path are
unchanged.

## Consequences

After reservation completes, a crash leaves both disks reserved, so neither disk can be released
while the other is still held. The mirror can lag the primary by one write but is never ahead.
A failure between the two reservation writes, before any storage write and before the result
names the attempt, leaves only the primary outstanding with no attempt in the result. Recovery
cannot retire that row. The operator confirms that the attempt row is still at `reserved` with
no counts and archives it by hand, as for the equivalent one-disk interruption. Re-running
recovery completes a lagging mirror. A later attempt on either disk, one-disk or two-disk,
archives a terminal mirror under that disk's key. A mirror holding a different attempt from its
primary preserves both reservations until the operator reconciles them.

## Considered & rejected

- **Record the attempt only under the first disk, and scan every row for the second disk.**
  judgment: this makes the second disk's custody depend on reading every other reservation,
  not on its own durable slot, which departs from ADR 0398's per-PVID model.
- **Key one slot by the disk pair.** judgment: a later one-disk attempt on either disk would
  not find the pair key, so an outstanding pair would not block it.
- **Add the second disk to `Release`.** verified: `st42_history.matching` compares the stored
  `row["release"]` with `asdict(release_from(config))` (`scripts/live_test/st42_history.py`,
  `0c966f64e`). A new field would make every existing one-disk receipt fail this comparison.
