# List free VIOS physical volumes (#2102)

## Problem

VG create/extend (#1978, #2046) and repository growth (#1979) need a free VIOS disk; no read
lists one. Decision: [ADR 0402](../../adr/0402-classify-free-physical-volumes-from-guarded-reads.md).

## Scope

Add `storage.list_physical_volumes`, exposed as the tool `hmc_list_physical_volumes` and the
CLI `hmcpctl storage list-pvs VIOS [--system]`. It resolves the VIOS as `list_volume_groups`
does and reads `_guarded_vios`. Unless rule 1 applies, it also reads `_guarded_groups` and
`_guarded_mapping_view`. It returns one row per VIOS `PhysicalVolumes` disk: name, `state`,
`reason`, `volume_group`, `mapped_by` (server adapter names), `UniqueDeviceID`, and these
values from the VIOS detail, each `None` if absent: `VolumeCapacity`, `VolumeState`,
`AvailableForUsage`, `ReservePolicy`, `ReservePolicyAlgorithm`, `IsFibreChannelBacked`,
`IsISCSIBacked`, `LocationCode`.

A disk is a member, or is mapped by a `PhysicalVolume` backing, when the name or the
`UniqueDeviceID` matches. The first rule that applies sets the state:

1. VIOS not `running`, or RMC not `active`: every disk `unknown`.
2. Both a member and mapped: `unknown`.
3. A member is `volume_group`; a mapped disk is `mapped`. If the VIOS reports
   `AvailableForUsage` `true` for it, the state is `unknown` instead.
4. Otherwise `free` only when `AvailableForUsage` is exactly `true`, and both backing flags are
   exactly `false`. Anything else is `unknown`.

Every `unknown` row has a reason. `HMCError` aborts the listing (no partial rows) when (a) a
read fails or fails admission, including a PhysicalVolume without `UniqueDeviceID`; (b) a
mapping row is malformed (`_backings`); or (c) a name and ID point to different VIOS disks.

The GetFreePhysicalVolumes job row stays `coverage-child` (#659 to #2102); the operation gets
its own inventory entries.

### Failure model

- Actors: an operator or MCP agent with read access to one HMC.
- Invariant: `free` only on proof of no group, no mapping, availability and local backing.
- Accepted: a disk changes after the reads (a point-in-time listing; nothing writes from it).
- Covered elsewhere: Shared Storage Pool disks (#659); writes are excluded.

## Success

- Fixtures (vios-R1, hdisk-A, hdisk-B, vg-R1) yield `free`, `volume_group` and `mapped`. They
  yield `unknown` for: missing or `false` availability; member `true`; member and mapped;
  FC/iSCSI-backed or unreadable flags; VIOS stopped; RMC inactive.
- Each of the three abort causes raises `HMCError`.
- The CLI and the tool return the same rows; the tool's effect is `read`.
- `just capability-inventory` passes; the job row is not `supported`.
- `docs/live-testing.md` gains a read-only `lspv` comparison procedure.

## Validation

| Contract | Mode | Evidence |
|---|---|---|
| Classification, aborts | focused-test | `tests/storage/test_physical_volumes.py`: each case above |
| Tool and CLI | focused-test | `tests/storage/test_storage_tools.py`, `tests/app/test_cli_commands.py` |
| Inventory, tool docs | focused-test | `just capability-inventory`; `just doc-freshness` |
| Live procedure | task-test-not-applicable | instructions for a human; nothing executes them |
