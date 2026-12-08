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

`storage.list_physical_volumes` classifies each disk in the VIOS `PhysicalVolumes` collection
from the three guarded GETs alone and makes no POST. A disk is `free` only when all five of
these hold:

- the VIOS is `running` and its RMC is `active`;
- no group lists the disk by name or `UniqueDeviceID`;
- no `PhysicalVolume` mapping backing names the disk;
- the VIOS reports `AvailableForUsage` exactly `true`;
- `IsFibreChannelBacked` and `IsISCSIBacked` are both exactly `false`.

A group member or a mapped disk is reported as such. Every other combination is `unknown`,
and the row says why. A read that fails admission, a malformed mapping, or a name and device
ID that point to different disks fails the whole listing.

The GetFreePhysicalVolumes VIOS job row is not marked `supported`. It stays `coverage-child`,
re-pointed from #659 to #2102.

## Consequences

`free` is narrower than the job's "available for usage". A disk backed by Fibre Channel or
iSCSI, which a peer VIOS may use, reads `unknown` because this listing does not read peers. On a SAN-only VIOS no disk reads `free`. A disk the VIOS marks unavailable that
no group or mapping claims, such as one in use outside the HMC's view, reads `unknown`. The
listing is a snapshot, and `create-vg` does not re-check that a disk is free before writing.
The job row remains a pending coverage-child that the inventory gate counts. Only a later
decision to call the job, or to exclude it, can close the row.

## Considered & rejected

- **Call the GetFreePhysicalVolumes job.** verified: the job's documented response is a
  `PhysicalVolumeCollection` of disks "available for usage", with no group or mapping fields
  (`148-getfreephysicalvolumes_virtualioserver-job.md:26,51`). It cannot show that a disk
  has no group or mapping, which this decision requires.
- **Call the job and cross-check it against the GETs.** judgment: it adds a POST to a read
  tool and needs a live shape capture, yet it removes no `unknown` case.
- **Mark the job row `supported`.** verified: `docs/capabilities/README.md` states that
  approved equivalent routes "do not establish the unresolved REST inventory"; the
  campaign orchestrator applied that precedent to this row on 2026-12-08.
- **Dispose of the row as `proposed-exclusion`.** verified: `docs/capabilities/README.md`
  says a proposed exclusion "is not an approved exclusion" and blocks a complete-coverage
  claim, just as a coverage child does. It would add an approval claim nobody made.
- **Leave the row under #659.** verified: #659 is the Shared Storage Pool issue, and the
  operator reassigned the row to #2102 on 2026-12-07.
- **Do nothing and rely on the extend refusals.** judgment: `_free_devices` refuses a bad disk
  only after the operator picked one; the issue asks for the read that picks it.
- **Read the peer VIOSes to clear SAN disks.** judgment: it multiplies the reads per peer for a
  case the `unknown` state already reports honestly.
- **Treat a missing `AvailableForUsage` as free when no group or mapping claims the disk.**
  judgment: it infers `free` from a missing field, which is exactly what the issue forbids.
