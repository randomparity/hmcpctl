# ST42 two-disk positive membership

Issue: #2046. Decision record: [ADR 0401](../../adr/0401-reserve-both-st42-released-disks.md).
Builds on the [ST42 reservation and recovery specification](2026-12-04-st42-reservation-recovery.md).

## Problem

The named `vg-lifecycle` arm (ST42) proves guarded creation, refusals and consented deletion of
one run-only group on one released disk. It records the successful extend and reduce paths as
SKIP because no second disk was released. Two disks are now released on the test VIOS. The arm
needs an opt-in mode that proves a successful product extend followed by a successful product
reduce, with the same identity binding, write boundary, custody and read-only recovery that
guard the one-disk run.

## Scope

### Inputs

- `LIVE_TEST_SCRATCH_SECOND_PV_NAME` (`scratch_second_pv_name`) and
  `LIVE_TEST_SCRATCH_SECOND_PVID` (`scratch_second_pvid`) name disk B. Disk A remains the
  existing `LIVE_TEST_SCRATCH_PV_NAME`/`LIVE_TEST_SCRATCH_PVID` release.
- Both empty: the one-disk run is unchanged, including its two `ST42 positive extend/reduce`
  SKIP rows.
- Exactly one set, a malformed name or PVID, a second disk equal to disk A by name or by PVID
  (case-insensitive), or second-disk settings without a complete primary release: refused before
  reservation, with no HMC write. Preflight reports the arm not ready with the same reason.
- `Second(disk, pvid)` is a new frozen value beside `Release`. `Release` itself is unchanged so
  existing one-disk journal receipts, which store `asdict(release)`, keep matching.

### Observation

`observe(call, release, native, *, group=None, second=None)` gains a `second` argument and the
`Snapshot` gains `second_ids` (B's native device and volume identity, or `None`).

- Disk B must appear once in the selected VIOS's native `PhysicalVolumes`, with a non-empty
  `VolumeUniqueID`, and once in the CLI `lspv` inventory with its released PVID. No other alias
  may carry that PVID.
- B's expected ownership follows the pinned group: free (`AvailableForUsage=true`, CLI owner
  `None`, present in `lspv -free`, in no group) unless the pinned group lists B as a member, in
  which case it is owned by that group only.
- The product's cross-VIOS device check (`_verify_devices`) runs for B as it does for A, so a
  peer VIOS that owns or maps B is refused, and the volume identity it returns for B must equal
  B's pinned `VolumeUniqueID`.
- `ReleasedClient.check_vios` applies A's alias checks to B on every VIOS read: on the released
  VIOS only B's alias may carry B's primary identity, and no VIOS may advertise a conflicting
  volume identifier for it.
- `Snapshot.with_group(release, uid, second=None)` derives the expected snapshot. With
  `second`, B moves from free to the group in the CLI tables and appears as a member of the
  group in the neighbor tuple, using the baseline's `second_ids`. Equality with this derived
  snapshot is the independent per-step verification, so unrelated groups, disks and protected
  storage are compared at every step.

### Pinned group

`Group` gains `second: tuple[str, tuple[str, str]] | None` (alias and native identity of B
while B is a member). `Group.verify` requires the member set to be exactly A, or A and B, with
each member's native identity equal to its pin, the group empty, and backing identifiers equal
to the create receipt's. The CLI `lsvg -pv` member list must equal the same set.

### Write boundary

`ReleasedClient` admits exactly these storage writes, in order, each behind a single-use permit
whose intent checkpoint runs immediately before dispatch:

| Order | Write | Permit precondition | Body check |
|---|---|---|---|
| 1 | PUT create on A | none | existing exact body |
| 2 | POST extend | pinned group, B configured, PUT=1, POST=0, DELETE=0 | group name is the run group; members exactly {A, B} |
| 3 | POST reduce | pinned two-member group, POST=1 | members exactly {A} |
| 4 | DELETE | pinned one-member group, PUT=1, POST is 0 (one-disk) or 2 (two-disk) | empty body |

The transport layer repeats the method, route, prior count and body checks on the wire.
While a membership POST is armed or in flight, group detail reads may match either the current
pin or the transition target. After the product call returns, the arm pins the target.

### Arm sequence (two-disk)

1. Baseline: `observe(..., second=B)`. Both disks free and bound to their PVIDs.
2. Reserve both disks (ADR 0401), then create on A as today and pin the receipt.
3. Run the three existing refusal probes on the one-member group.
4. `extend-intent` checkpoint after the group is re-proved to hold A only and B is still free.
   Call `volume_groups.extend_volume_group(group, [B])`, pin the two-member group, then
   checkpoint `extended`. Verify the snapshot and CLI members. Record `ST42 positive extend`.
5. `reduce-intent` checkpoint after the two-member state is re-proved. Call
   `volume_groups.reduce_volume_group(group, B)`, pin the one-member group, then checkpoint
   `reduced`. Verify the snapshot and CLI members. Record `ST42 positive reduce`.
6. Existing consented delete, then independent observation against the two-disk baseline.

Any failure in steps 4–5 records a FAIL row for that operation. The arm then stops without
deleting, so a group holding B is never deleted by the arm. The reservation stays outstanding
for recovery.

### Custody and recovery

ADR 0401 decides custody. It amends ADR 0398's binding of each attempt to one released disk:
each PVID keeps one current slot, and one two-disk attempt holds both disks' slots.
Both PVIDs are flocked in sorted order. The attempt row records `second`.
Disk A's current slot is the primary record, and disk B's current slot is a mirror holding the
same attempt. Every write goes to the primary first and the mirror second, so the
mirror is never ahead.

- `prior_terminal(active, journal)` checks each disk's own slot. It accepts a terminal row
  whose original result matches through the primary lookup and whose release or `second` names
  that PVID. A terminal mirror therefore archives under B's key like a primary row, for a repeat
  two-disk run, swapped disks, a one-disk run on B, or the legacy storage guard.
- `matching` additionally requires `row["second"]` to equal the second disk from the saved
  configuration. Rows written before this change have no `second` key and read as `None`.
- Recovery takes both locks and qualifies the attempt from the primary row. Before writing the
  primary, it requires the mirror to be missing or to hold the same attempt, and afterwards it
  rewrites the mirror to equal the primary's final row.
  Re-running recovery after a crash between the two writes therefore completes the mirror. A
  mirror holding a different attempt is a conflict that preserves both reservations.
- Recovery stays read-only on the HMC. It qualifies only a two-disk attempt at `delete-intent`
  with measured counts `PUT=1, POST=2, DELETE=1` and a pinned group without B. It verifies both
  disks and inventories against the reserved baseline. Every other measured state raises the
  existing "remains unresolved; preserve the reservation" refusal.
- Terminal dispatch evidence admits a POST count of 0, 1 or 2.

### Failure model

1. **Actors and deployments**
   - A local operator on the live-test host, running the named preflight, wrapper, recovery and
     evidence scripts under the orchestrator's live lease.
   - CI runs only the offline tests. It has no HMC access.
2. **Invariants and assets at stake**
   - Data on any disk other than the two released disks. Only A and B may change group
     membership.
   - The released disks must return to free with their inventories at baseline. Otherwise the
     reservation remains outstanding.
   - Protected storage (rootvg and other groups, mappings, peer VIOS) is unchanged at every
     observed step.
   - Existing one-disk receipts in the account journal continue to verify.
3. **Accepted failure classes**
   - A crash after extend or reduce is submitted leaves a group holding A and possibly B. This
     is accepted because recovery is read-only by design (ADR 0398 and its spec): the
     reservation stays outstanding and the operator removes the group by hand.
   - A one-disk attempt still outstanding from before this change can fail recovery's baseline
     digest because the snapshot gained `second_ids`. This is accepted because the failure
     preserves the reservation, and the last one-disk run finished restored.
   - Processes that do not cooperate with the journal lock remain outside the protocol (ADR
     0398).
   - A failure between the primary and mirror reservation writes, before any storage write,
     leaves an outstanding `reserved` primary that the result does not name. This is accepted
     because nothing was written to storage: the operator archives the row by hand, as for a
     one-disk interruption between its reservation write and the result checkpoint.
4. **Covered elsewhere**
   - Free-disk discovery as a product read → #2102.
   - Refusal-row reporting → #2092; preflight refusal text → #2094.
   - Product volume-group contracts → ADR 0379 (unchanged).

## Validation

| Contract | focused-test |
|---|---|
| Second-disk settings: both, neither, one, malformed, equal name/PVID, second without primary | `tests/test_live_st42_reservation.py` |
| Two-disk success trace: PUT 1, POST 2, DELETE 1, extend/reduce PASS rows, checkpoint order | `tests/test_live_st42_storage.py` |
| Pre-write refusal: B owned, B PVID mismatched or duplicated, B missing natively, B owned by a peer, B alias or volume identity conflicting — zero writes | `tests/test_live_st42_storage.py` |
| Failure between steps: extend or reduce reply lost or rejected, readback divergence — FAIL row, no DELETE, POST count measured or `None` when in flight | `tests/test_live_st42_storage.py` |
| Write boundary: wrong POST membership on request and wire, a repeated wire send, extend/reduce/delete permits refused at the wrong counts or pin | `tests/test_live_st42_storage.py` |
| Custody: both slots written primary-first, sorted locks, either slot outstanding refuses, a terminal mirror archives for a repeat run, a one-disk run on B and the legacy guard | `tests/test_live_st42_reservation.py` |
| Recovery: two-disk restored, unresolved phases preserved, both slots updated, a lagging mirror completed, a foreign mirror refused | `tests/test_live_st42_reservation.py` |
| Preflight verdict names both disks and the extend and reduce | `tests/test_live_st42_reservation.py` |
| Operator docs: exact two-disk prerequisites | task-test-not-applicable: documentation, checked by `just doc-links` |
