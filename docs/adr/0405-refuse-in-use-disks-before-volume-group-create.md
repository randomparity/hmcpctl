# 0405 — Refuse in-use disks before volume-group create

## Status

Proposed for #2117. The campaign assigned this number. It amends one consequence of
[ADR 0402](0402-classify-free-physical-volumes-from-guarded-reads.md): `create-vg` now
re-checks the disks it is given before writing.

## Context

`StorageClient.create_volume_group` sent the VolumeGroup PUT for whatever disks it was
handed. Extend (ADR 0379) refuses a disk the VIOS does not report available, a disk another
group holds, and a disk that backs a virtual SCSI mapping, from guarded reads, before any
write. Create had no such guard, so the HMC/VIOS was the only check.

Two existing definitions of "free" disagree on Fibre Channel and iSCSI disks. Extend's
`_free_devices` admits them when both flags read `true` or `false`, and its peer pass
(`_verify_devices`) then reads every other VIOS on the managed system. ADR 0402's listing
rates them `unknown` because it reads no peer. Reading peers on create was excluded from
#2117 by the operator, and calling the GetFreePhysicalVolumes job belongs to #2118.

## Decision

Before the create write, `volume_group_lifecycle.check_create_disks` reads the selected
VIOS's guarded detail, its `VolumeGroup` collection and its `ViosSCSIMapping` view, and
applies extend's local checks to the requested disks:

- the VIOS physical inventory lists the disk;
- the VIOS reports `AvailableForUsage` exactly `true`;
- no volume group lists the disk by name or `UniqueDeviceID`;
- no `PhysicalVolume` mapping backing on that VIOS names the disk or its device ID (create
  names the requested disk and the mapping's server adapter);
- `IsFibreChannelBacked` and `IsISCSIBacked` each read `true` or `false`.

The checks run in that order and the first failure is reported. An unlisted, unavailable,
grouped or mapped disk raises `ValueError` naming the disk; nothing is written. A disk in a
group or behind a mapping normally reads unavailable, so that is the refusal an operator
usually sees; the group and mapping refusals catch a VIOS that reports such a disk available.
An unreadable shared flag, a duplicate device identity, or inventories that disagree raise
`HMCError` and fail closed, as they do for extend. Create and extend share one
implementation of these checks; only the verb in the refusal differs.

A Fibre Channel or iSCSI disk that passes the local checks is admitted, as extend's local
check admits it. Create does not read peer VIOSes, so a SAN disk in use only on another
VIOS is left to the HMC/VIOS, as before this change.

## Consequences

Create makes three guarded GETs before its PUT and refuses a disk that the local evidence
shows in use. It accepts some disks the ADR 0402 listing calls `unknown`: SAN-backed disks,
which that listing never calls `free`. The listing stays the stricter, advisory view; the
create guard refuses only what the local reads prove. The guard and the write are not
atomic: a disk claimed between them is not caught. Create now also fails closed on
VIOS-wide evidence the guard cannot reconcile, such as a mapping it cannot attribute to one
group, where before only the HMC judged the request. Extend, reduce and delete, including
their refusal messages, are unchanged.

## Considered & rejected

- **Reuse the ADR 0402 classifier and require `free`.** verified:
  `src/hmcpctl/operations/storage/physical_volumes.py` `_classify` returns `unknown` for any
  disk whose shared flags are not `false` (c2d04daaf), so a SAN-only VIOS could no longer
  create a group. It also lives in the operations layer, and
  `rg -n 'import.*operations' src/hmcpctl/client` finds no client module importing it.
- **Refuse every Fibre Channel or iSCSI disk.** judgment: blocks SAN-only VIOSes that create
  groups today, to cover a peer case this guard cannot observe.
- **Read peer VIOSes as extend does.** judgment: excluded from #2117 by the operator; it
  multiplies reads per peer VIOS.
- **Require the VIOS running with RMC active.** judgment: extend does not; a second policy
  for one verb adds a refusal nobody asked for.
- **Do nothing.** judgment: the issue's acceptance requires refusals before the write.
