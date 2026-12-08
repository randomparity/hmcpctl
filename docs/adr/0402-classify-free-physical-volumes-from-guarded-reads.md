# 0402 — Classify free physical volumes from the guarded storage reads

## Status

Proposed for #2102. The campaign assigned this number.

## Context

Volume-group create and extend need a disk that is not already in use. The HMC offers two
routes to finding one. The first is the POST job `VirtualIOServer/{uuid}/do/GetFreePhysicalVolumes`.
It returns the disks the HMC considers "available for usage"
(`docs/refs/hmc-rest-api-p11/jobs/virtualioserver-jobs/148-getfreephysicalvolumes_virtualioserver-job.md:26`).
The second is the three GETs that the volume-group guards already admit (ADR 0379): the VIOS
detail, its `VolumeGroup` collection, and its `ViosSCSIMapping` group. A disk should be called
free only when that HMC data shows it belongs to no volume group and backs no mapping. The tool
must never conclude that a disk is free because a field is missing.

## Decision

`storage.list_physical_volumes` classifies each disk in the VIOS `PhysicalVolumes`
collection from those three guarded GETs alone, and makes no POST. A disk is `free` only when
all four of these hold:

- the VIOS is `running` with RMC `active`;
- no group lists the disk by name or by `UniqueDeviceID`;
- no `PhysicalVolume` mapping backing names the disk;
- `AvailableForUsage` is exactly `true`.

A group member or a mapped disk is reported as such. Every other combination is `unknown`,
and the row says why: a missing field, conflicting evidence, or a stale VIOS. A read that
fails admission fails the whole listing.

The GetFreePhysicalVolumes VIOS job row in the capability inventory is not marked
`supported`. The repository's precedent is that an equivalent route does not establish a REST
row (`docs/capabilities/README.md`, the system-profile paragraph). The row stays
`coverage-child` under #2102. When #2102 closes, it marks this deliberate non-use and not
pending work.

## Consequences

The disks reported as `free` are a subset of the ones the job would report, because the
listing also requires that no volume group lists the disk and no mapping is backed by it.
A disk used only through a Shared Storage Pool, or outside the HMC's view, reads `unknown`
rather than `free`. The listing is scoped to one VIOS. A LUN that a peer VIOS uses can still
read `free` here, so `create-vg` and `extend-vg` keep their own peer guards. The inventory
keeps one pending row, which only a later decision to call the job, or to exclude it, can
close.

## Considered & rejected

- **Call the GetFreePhysicalVolumes job.** verified: the job's documented response is a
  `PhysicalVolumeCollection` of disks "available for usage", with no group or mapping fields
  (`148-getfreephysicalvolumes_virtualioserver-job.md:26,51`). It cannot show that a disk
  has no group or mapping, which this decision requires.
- **Call the job and cross-check it against the GETs.** judgment: it adds a POST to a read
  tool, and its shape would need a live capture, yet it removes no `unknown` case.
- **Mark the job row `supported`.** verified: `docs/capabilities/README.md` states that
  approved equivalent routes "do not establish the unresolved REST inventory"; the
  campaign orchestrator applied that precedent to this row on 2026-12-08.
- **Treat a missing `AvailableForUsage` as free when no group or mapping claims the disk.**
  judgment: it infers `free` from a missing field, which is exactly what the issue forbids.
