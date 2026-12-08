# Refuse in-use disks before volume-group create (#2117)

Decision record: [ADR 0405](../../adr/0405-refuse-in-use-disks-before-volume-group-create.md).

## Problem

`StorageClient.create_volume_group` (`src/hmcpctl/client/client_storage.py`) PUTs a new
VolumeGroup for the disks it is given without checking them. Extend refuses an unavailable,
grouped or mapped disk before writing (`_free_devices` and `_inspect_consumers` in
`src/hmcpctl/client/volume_group_lifecycle.py`); create does not.

## Scope

- New `volume_group_lifecycle.check_create_disks(hmc, vios_uuid, physical_volumes) -> None`.
  It reads `_guarded_vios(vios_uuid)`, `_guarded_groups(vios_uuid)` and
  `_guarded_mapping_view(vios_uuid, vios_identity(detail))`, runs the per-disk checks of
  `_free_devices`, refuses a requested disk (matched by name or device ID) that backs a
  `PhysicalVolume` mapping, naming the requested disk and the server adapter, then runs
  `_inspect_consumers` over the local detail and mapping view only (which also reconciles
  `StoragePools` with the group listing and fails closed on unattributable mappings).
- `_free_devices` takes the verb (`extend` or `create`) and an optional current group state,
  so both callers share one implementation. Extend's behaviour is unchanged.
- `StorageClient.create_volume_group` awaits the guard before `_reconcile_storage_mutation`,
  which still wraps only the PUT. Every caller (MCP tool, CLI, operations) gets the guard.
- Docstrings: client method, `operations.storage.resources.create_volume_group` (Raises
  `ValueError`), `hmc_create_volume_group` (refusals); `just tool-docs` regenerates
  `docs/tools/`.
- No ownership transition: the guard extends the module that owns the volume-group policy
  guards (its module docstring), and create keeps its existing public entry points.

Out of scope (charter exclusions): TOCTOU re-check, peer-VIOS reads, the
GetFreePhysicalVolumes job (#2118), extend/reduce/delete guard changes, the live create run.

## Failure model

1. Actors and deployments: a local operator or an MCP agent calling `storage create-vg` /
   `hmc_create_volume_group` against one HMC.
2. Invariants and assets at stake: a disk already in a volume group or backing a client
   partition's mapping holds data; adding it to a new group can destroy that data. The tool's
   documented refusals are a published contract.
3. Accepted failure classes:
   - a disk claimed between the guard and the PUT — charter exclusion (TOCTOU, owner none);
   - a SAN disk in use only on a peer VIOS — charter exclusion (peer reads, owner none); the
     HMC/VIOS remains the check, as before;
   - an empty `physical_volumes` list — the guard still reads and may fail closed on
     VIOS-wide evidence; otherwise the PUT is sent as before (not a criterion of #2117).
4. Covered elsewhere: inconsistent or malformed HMC evidence fails closed through the shared
   guard helpers (ADR 0379); the HMC trust and path-argument checks in `_guarded_*` reads.

## Success

1. Create raises `ValueError` naming the disk, and sends no PUT, when the requested disk is
   (a) reported unavailable, (b) a member of a listed volume group, or (c) a backing of a
   `PhysicalVolume` mapping on the selected VIOS.
2. Create PUTs the group for a disk the captured VIOS shape reports available, ungrouped and
   unmapped.
3. Each refusal test fails when its check is removed (mutation run recorded in the PR).

## Validation

- Contract 1a–1c: `tests/storage/test_volume_group_create.py`, one parametrized case per
  refusal over `tests/storage/volume_group_fixtures.py` captured shapes; each asserts the
  error text and that the PUT route was not called.
- Contract 2: same file, free-disk case asserts the PUT body names the disk.
- Contract 3: mutation — delete each check in turn and observe its case fail.
- The create test in `tests/unit/test_client.py` moves to the new module; the tool test in
  `tests/storage/test_storage_tools.py` serves the guarded reads from the same fixtures.
