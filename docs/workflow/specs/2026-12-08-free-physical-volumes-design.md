# List free VIOS physical volumes (#2102)

## Problem

VG create/extend (#1978, #2046) and repository growth (#1979) need a free VIOS disk; no read
lists one. Decision: [ADR 0402](../../adr/0402-classify-free-physical-volumes-from-guarded-reads.md).

## Scope

Add `storage.list_physical_volumes`, exposed as the tool `hmc_list_physical_volumes` and the
CLI `hmcpctl storage list-pvs VIOS [--system]`. It resolves the VIOS the same way
`list_volume_groups` does, then makes the existing guarded GETs: `_guarded_vios`,
`_guarded_groups` and `_guarded_mapping_view`. It returns one row per disk in the VIOS
`PhysicalVolumes`. A row carries the name, `state`, `reason`, `volume_group` and `mapped_by`
(the server adapter names), plus these raw attributes, each `None` when missing:
`UniqueDeviceID`, `VolumeCapacity`, `VolumeState`, `AvailableForUsage`, `ReservePolicy`,
`ReservePolicyAlgorithm`, `IsFibreChannelBacked`, `IsISCSIBacked` and `LocationCode`.

A disk is a group member, or is mapped by a `PhysicalVolume` backing, when its name or its
`UniqueDeviceID` matches. The first rule that applies sets the state:

1. A VIOS that is not `running`, or whose RMC is not `active`, makes every disk `unknown`.
2. A disk that is both a member and mapped is `unknown`.
3. A member is `volume_group`, a mapped disk `mapped`; either is `unknown` if available `true`.
4. Any other disk is `free` when `AvailableForUsage` is exactly `true`, and `unknown`
   otherwise.

Every `unknown` row has a reason; a read failure raises `HMCError`. The GetFreePhysicalVolumes
job row stays `coverage-child`, re-pointed #659 to #2102; the operation gets its own entries.

### Failure model

- Actors: an operator or MCP agent with read access to one HMC.
- Invariants at stake: `free` only on this VIOS's proof of no group, no mapping and
  availability `true`. `create-vg` and `extend-vg` re-check the disk before they write.
- Accepted failure classes: a disk changes between reads, which is tolerated because the
  listing is point-in-time and mutations re-guard (ADR 0379); a LUN used only by a peer
  VIOS reads `free`, which is tolerated because the listing is scoped to one VIOS, reports
  the backing flags, and the mutations inspect peers.
- Covered elsewhere: Shared Storage Pool disks (#659); writes are excluded.

## Success

- Fixtures using vios-R1, hdisk-A, hdisk-B and vg-R1 produce `free`, `volume_group` and
  `mapped`. They produce `unknown` for each of five causes: a missing or `false`
  availability, a member reporting `true`, a disk that is both a member and mapped, and a
  stopped VIOS.
- The CLI and the tool return the same rows, and the tool's effect is `read`.
- `just capability-inventory` passes, and the job row is not `supported`.
- `docs/live-testing.md` gains a read-only procedure that compares the rows with `lspv`.

## Validation

| Contract | Mode | Evidence |
|---|---|---|
| Classification, read failure | focused-test | `tests/storage/test_physical_volumes.py`: one case per state; a VolumeGroup 500 raises |
| Tool and CLI | focused-test | `tests/storage/test_storage_tools.py`, `tests/app/test_cli_commands.py` |
| Inventory, tool docs | focused-test | `just capability-inventory`; `just doc-freshness` after `just tool-docs` |
| Live procedure | task-test-not-applicable | instructions for a human; nothing executes them |
