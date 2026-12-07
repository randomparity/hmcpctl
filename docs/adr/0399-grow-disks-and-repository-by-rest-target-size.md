# 0399. Grow virtual disks and the media repository by REST target size

## Status

Accepted (2026-12-07, #1979).

## Context

A virtual disk (logical volume) and the virtual media repository live inside the
VolumeGroup document. IBM lists "Extend Virtual Disk" and "Change Media Repository size"
as VolumeGroup POST operations
(`docs/refs/hmc-rest-api-p10/virtual-storage-management/218-volume-group.md:46`). The VIOS
also offers `extendlv` and `chrep -size`, which take a minimum **increase**, not a target.
A failed VolumeGroup POST can still have had effects (#779). A grown logical volume
cannot be shrunk. A live capture on V10R3 M1060 (2026-12-07) accepted a whole-group POST
changing only one disk's `DiskCapacity`; the VIOS confirmed the growth. The repository
size change was not captured; its first REST attempt is the opt-in acceptance run. REST
exposes no physical-partition size, the unit the VIOS allocates in.

## Decision

- `storage.extend_disk` and `media.resize_repository` take a **target** size in whole GiB,
  the unit of `DiskCapacity` and `RepositorySize`, and grow only.
- The write is the existing whole-group read-modify-write (ADR 0171) that changes exactly
  one text node, followed by a fresh-GET readback that requires the target size and every
  other child unchanged except `FreeSpace` and `AvailableSize`.
- The target must be a whole number of the group's physical partitions, read before the
  write with a read-only VIOS `lsvg <group>`, so the VIOS cannot round it. The volume
  group, not the logical volume, is read: the VIOS refuses `lslv` on the media
  repository's reserved name.
- REST is the only write transport. After any failure once the POST is sent the operation
  reports that the growth may have been applied and stops; it never retries and never
  falls back to a native write.

## Consequences

- An ambiguous REST failure leaves the operator to read the state before acting; the
  tool cannot finish the job by another route.
- A mapped disk's growth is reported with `rescan_required`; whether the guest sees the new
  size is outside the tool.
- Shrinking stays unavailable; a mistaken target is permanent.
- The tools need the profile's HMC CLI access as well as REST, for the partition-size read.
- `rootvg` refuses, as IBM allows no VolumeGroup operation on it, so a repository in
  `rootvg` cannot be grown by this tool.
- If the repository acceptance run is refused or shows other changed fields,
  `media.resize_repository` stays unevidenced and needs a follow-up decision.
- If a future HMC refuses the REST size change, a native transport needs a new decision; it
  cannot be added as a fallback.

## Considered & rejected

- **Native `extendlv` / `chrep -size` as the transport.** judgment: two units (increase vs
  target) for one contract, and the VIOS command path bypasses the VolumeGroup readback this
  repository verifies against.
- **REST first, native fallback on refusal.** verified: #779 records a failed VolumeGroup
  POST that still changed VIOS state; a fallback after an ambiguous failure can grow the
  volume twice.
- **MiB input validated to whole GiB, matching the create tools.** judgment: the issue asks
  for a whole-GiB target and the HMC stores GiB; a MiB argument adds a conversion without
  removing the unit contrast, which the docstrings state instead.
- **Accept a rounded-up readback instead of reading the partition size.** judgment: the
  overshoot would be permanent and found only after the write; the trajectory on #1979
  asks for the allocation unit to be checked first.
- **An increment argument (`grow_by_gib`).** judgment: a retried or replayed call would
  grow again; a target makes a repeated request refuse as same-size.
- **Allow shrinking when the HMC accepts it.** judgment: logical volumes cannot shrink
  without data loss; #1979 excludes shrinking.
