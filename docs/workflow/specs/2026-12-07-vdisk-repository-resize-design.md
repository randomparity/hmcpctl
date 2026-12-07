# Grow a virtual disk and the media repository in place

Issue #1979 (part of #662). A virtual disk (logical volume) and the virtual media
repository (`VMLibrary`) can be created and deleted but not resized. Both live in the
VolumeGroup document. IBM lists "Extend Virtual Disk" and "Change Media Repository size"
among the VolumeGroup POST operations
(`docs/refs/hmc-rest-api-p10/virtual-storage-management/218-volume-group.md:46`).
The transport and unit decision is [ADR 0399](../../adr/0399-grow-disks-and-repository-by-rest-target-size.md).

## Contract

Two mutating operations, growth-only, each a whole-group read-modify-write on the
existing `_get_vg_raw_xml` / `_post_vg_xml` helpers (ADR 0171):

| Operation | MCP tool | CLI | Input |
| --- | --- | --- | --- |
| `storage.extend_disk` | `hmc_extend_virtual_disk` | `storage extend-disk` | VIOS, `vg`, `disk_name`, `size_gib` |
| `media.resize_repository` | `hmc_resize_media_repository` | `storage resize-media-repo` | VIOS, `vg`, `size_gib` |

`size_gib` is the **target** size in whole GiB, the unit the HMC stores in
`DiskCapacity` and `RepositorySize`; it is never an increment. Both tools return
`previous_size_gib` and `size_gib`; the disk tool adds `rescan_required` and
`mapped_lpar_uuids`. The create tools take MiB; the docstrings state that these take GiB.

### Refusals before any write

Each raises before the POST, naming the observed values:

1. `size_gib` not a positive integer (the CLI and tool schema bound it to 1..1048576).
2. The GET has no ETag, or is an incomplete inventory (`require_complete=True`).
3. The group is `rootvg` (`refuse_system_group`): IBM states no operation can be
   performed on rootvg (`218-volume-group.md:31-33`).
4. Disk: no disk of that name (404) or several (409). Repository: none (404).
5. The current size is missing or not a plain decimal (409): never guess.
6. Target equal to or smaller than the current size (409). A smaller target is
   never sent; shrinking is excluded from #1979 with no owner.
7. Increase (`size_gib - current`) larger than the group's `FreeSpace` (409).
8. The target is not a whole number of the group's physical partitions (409), or the
   partition size cannot be read. REST exposes no partition size, so the operation
   reads it after the GET, before the POST, with one read-only
   `viosvrcmd ... -c 'lsvg <group>'` over the existing VIOS command path
   (`_vios_native_identity`, `run_hmc_command`). The captured `lsvg` shape carries exactly
   one `PP SIZE: <n> megabyte(s)` field, in the right-hand column of the `VG STATE:` line;
   any other count or unit refuses. The group's `GroupName` must match
   `[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}`; a leading `-` would reach `lsvg` as a flag. The
   first live run read `lslv <lv>` instead, and the VIOS refused `lslv` on the media
   repository's reserved name (HSCL2970), before any write. An aligned target cannot
   round, so the readback can require equality.

### The write and its verification

1. GET the whole group; keep the ETag; derive `VolumeGroupState` with
   `volume_group_state` (identity and capacity validation).
2. Change exactly one text node, the disk's `DiskCapacity` or the repository's
   `RepositorySize`, to `str(size_gib)`.
3. POST with `If-Match`. A 412 or other 4xx is a refusal: nothing was applied. Any other
   failure after the POST is sent — a 5xx, a transport error or timeout, or a failed
   readback GET — raises "may have been applied; read the size before acting; re-running
   with the same target refuses if it took effect". Nothing is retried (#779).
4. Read back with a fresh complete GET and require:
   - the target node equals `size_gib`;
   - every group child is canonically equal to the pre-write document with the
     target node masked, except `FreeSpace` and `AvailableSize`. This covers the other
     disks, physical volumes and repository media, including `MountType` as observed.
   A mismatch raises `HMCError` stating the write was accepted, what differs, and that
   nothing is retried.

For a disk, the capture (below) showed the HMC changes only `FreeSpace` and
`AvailableSize` besides the target. For the repository the same exclusion set is
inferred, not captured: its first REST size change is the ST78 acceptance run.

### Mapped disks and ownership

Before the write, the disk operation reads the VIOS's mappings fail-closed with the
existing `_guarded_mapping_view` (a missing or malformed collection refuses), and matches
them with the rule `delete_virtual_disk` uses (extracted to one helper both call). For each mapping it
backs, the client partition is resolved and authorized with
`resolve_and_authorize_lpar_mutation`, honouring `ownership_override`. A mapping that
does not identify its partition refuses. The result then carries
`rescan_required: true`: the client OS must rescan to see the new size. Nothing claims
the guest sees it. An unmapped disk has no partition owner.

### Transport

REST is the only write transport (ADR 0399); the VIOS command path only reads the
partition size. The capture accepted the REST disk change. The native fallback named in
#1979 stays narrowed out with no owner. If the repository acceptance run refuses the REST
change, `media.resize_repository` stays `unevidenced`, a follow-up issue owns a decision,
and no further repository growth runs without new operator authorization. No path falls
back to a native write after a REST failure: an ambiguous write can already have grown
the volume.

## Live evidence

Pre-implementation capture, 2026-12-07, V10R3 M1060, under the campaign lease: a 1 GiB
scratch disk in the test volume group, one whole-group POST changing only its
`DiskCapacity` 1 → 2 with `If-Match`. The HMC answered 200 with the updated entry; a
fresh GET read `DiskCapacity` 2; the VIOS `lslv` showed 2 → 4 partitions of 512 MB.
Only `FreeSpace` and `AvailableSize` changed elsewhere, both fractional GiB
(`447.5` → `446.5`). The repository reads `RepositorySize` 10 and a medium with
`MountType` `rw` and `Size` `0.1016`. The disk was deleted; baseline restored.

Acceptance: an opt-in `vdisk-resize` group, subtasks 0 and 78 (ST78 reserved):

- `st78-disk-extend`: create a `hpctl<8 hex>` scratch disk of 1 GiB (name stored in run
  artifacts first, so ST40's recovery witness covers it), extend it to 2 GiB, verify by
  REST and `lslv` partition count, delete it, confirm the baseline volume list.
- `st78-repository-resize`: only with `LIVE_TEST_REPOSITORY_RESIZE_GIB` set, grow the
  existing repository to that target and verify the size by REST; `lsrep` must show it grew
  but not past the target (it reports the file system, not the logical volume). The target must be
  exactly one GiB above the observed size, else SKIP; a rerun therefore never grows it
  again. The row records `cleanup: not-required`, states the growth is permanent, and
  on a readback mismatch records which children differed, as the repository capture.
  `docs/live-testing.md`'s vmedia statement that an existing repository is never resized
  is scoped to that arm.
- Why a new arm: ST40 maps its disk to the test partition, and this run's authorization
  excludes mapping changes.

Both operations stay `unevidenced` until a run on the matching commit (ADR 0212).

## Failure model

1. **Actors and deployments**
   - A local operator or MCP client with a configured HMC profile.
   - The live-test operator running the opt-in `vdisk-resize` arm.
2. **Invariants and assets at stake**
   - Data on other disks, physical volumes and media in the same group.
   - A grown volume cannot be shrunk: a wrong target is permanent.
   - No double growth after an ambiguous write (#779).
3. **Accepted failure classes**
   - A concurrent writer to the same group can be lost: the HMC may ignore
     `If-Match` (ADR 0328); callers serialize writers, as for every sibling RMW.
   - A mapping created between the mapping check and the write is not authorized and
     the result under-reports `rescan_required`; bounded because growth never
     removes data and the same serialization rule applies.
   - The VIOS can still refuse an aligned request that passed the free-space check
     (for example a placement policy); the refusal reaches the caller, nothing retries.
   - The partition size is read between the GET and the POST; a group whose partition
     size changes between the two reads is outside the model (AIX fixes it at creation).
4. **Covered elsewhere**
   - Guest-side rescan: none (report only). Shrinking: none (refused).
   - Volume group membership and delete: #1978 / #2042. VIOS mappings: #680.
     Media device listing: #694. Free-PV discovery: #659.

## Validation

| Contract | focused-test |
| --- | --- |
| Refusals 1-8 raise before any POST | `tests/storage/test_storage_growth.py` |
| One text node changes; another disk, a PV and `MountType` survive | same |
| Readback mismatch, 5xx, timeout and failed readback raise "may have been applied" with one POST | same |
| `lsvg` partition-size parse and name rule | same |
| Mapped disk authorizes its partition, reports `rescan_required`; unidentified partition or missing mapping collection refuses | `tests/storage/test_operation_selectors.py` |
| Tool schema, result shape, CLI mirror | `tests/storage/test_storage_tools.py`, `tests/app/test_cli_commands.py` |
| ST78 refusals, recording, repository gate | `tests/test_live_vdisk_resize_arm.py`, `tests/scripts/test_live_vdisk_resize.py` |
