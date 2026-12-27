# One disk cycle in the release storage check

Issue #2603, first part of #2351. It applies the accepted
[group map](2026-12-20-release-evidence-reuse-design.md) of ADR 0463: storage keeps ST3 inventory
and ST40 create, map, refusal, detach and delete, and the second attach cycle moves out. It changes
the route of [core storage in the release window](2026-12-18-release-storage-design.md).

## Problem

`storage-core` runs two disk cycles: the direct one, then a second one through
`hmc_attach_disk_to_lpar`. The release needs only the first. `storage.attach_disk` is not one of the
45 core operations (ADR 0454), so no release plan asks for it, but the evidence checks do.

## Scope

| Group | Subtasks | Disk cycles in subtask 40 | Command |
|---|---|---|---|
| `storage-core` | 0, 3, 40 | direct, then the final comparison | `live_storage.py --core` |
| `storage-attach` (new) | 0, 3, 40 | attach | `live_storage.py --attach` |
| `storage` | 0, 3, 40, 42 | direct, then attach | `live_storage.py` |

**Owner.** `storage_lifecycle.py` owns the cycles and, per route, the exact ordered subtask 40 rows
of a complete run. The runner, the matrix and the ST42 history check read that table.

**`storage-core`.** Today the start of the attach cycle repeats the baseline reads and the client
read, so a release run also proves that nothing changed after the last delete. The final comparison
keeps those checks: volumes, mappings, adapters and free space against the baseline, the private
second look at the mappings and volumes, and the client read. It uses the read-back that ends the
attach cycle, so its rows are labelled `post-cleanup`. A difference in the volumes, mappings,
adapters or free space records a `MANUAL RECOVERY REQUIRED` row, saves the disk name again and fails
the run. A changed client fails it with the skip row that this read gives today.

**`storage-attach`.** The attach cycle with its present checks, writes, rows and cleanup, after its
own baseline. It has the same result custody as `storage-core`: the fixed file
`test-results-storage-attach.json`, refused when it or its observations file exists, and no artifacts
from earlier files. It can never qualify a release.

**`storage`.** Unchanged, including the rule that subtask 42 needs both cycles.

**Evidence.** Each reader takes the group from the file and compares with that group's rows.

- *Run and raw file:* a route is complete only when its subtask 40 rows are exactly the table's
  rows in order, each passed, with no pending disk. The matrix refuses anything else.
- *Filtered matrix:* the operations in order, and exactly the subtask 40 proofs of that route.
- *Release plan:* 45 operations, 46 pairs and 58 assertions, before and after. `storage-core`
  answers for the plan arm `storage`; the other two groups are refused.
- *ST42 history check:* accepts a complete `storage-core` file with the rows of either this version
  or the two-cycle version, and otherwise applies today's rules to both routes.

**Recovery** reads the subtasks from the file, so it needs no change. It still inspects a
two-cycle `storage-core` file, and a file that the history check refuses.

### Alternatives

- Reuse the row labels of the second baseline for the final comparison. The new rows would then
  be the start of the old ones, and a shortened file of an earlier version would pass.
- Select the attach cycle with a flag inside `storage-core`. One file name and group would then
  stand for two sets of evidence.
- Leave out subtask 3 in `storage-attach`. It only reads, and it resolves the volume group that the
  file checks compare.

## Failure model

1. **Actors and deployments.** One operator, a lab HMC and a VIOS whose other writers are held off
   (ADR 0171); offline reviewers and CI.
2. **Invariants and assets at stake.** Release evidence that shows each write and its cleanup. A disk
   or adapter that a run leaves is reported. The ST42 check opens for no file of an earlier version
   that it refuses today.
3. **Accepted failure classes.**
   - The history check accepts a partial or failed file whose rows are a mix of both cycles, as
     today: recovery inspects it, and the matrix refuses it.
   - A file whose last group listing omits the configured group stays refused, as today. Recovery
     still runs its reads and exits 2.
   - A deliberately forged, consistent private record set (release storage design).
4. **Covered elsewhere.** Which system, VIOS and partition were used, and the saved ST3 and ST40
   payloads: #2351, parts 2 and 3. Selective reruns: #2343. Whole-route proof: #2354. First real
   run: #2279.

## Success

1. `storage-core` sends the five direct requests (create, map, refused delete, detach, delete) and no
   attach request, records exactly its table rows and leaves the scripted VIOS as found.
2. `storage-attach` sends attach, detach and delete only, never runs subtask 42, records exactly its
   table rows and leaves the scripted VIOS as found.
3. `storage` sends the same writes and records the same rows as before.
4. A run of either route that is interrupted after any one of its writes leaves a partial file. The
   history check reads it, recovery reports a disk or adapter that is left, and the matrix refuses it.
5. For each route, the raw and filtered checks refuse a missing, repeated, reordered or foreign
   subtask 40 row, a two-cycle file, and the other route's rows under this route's group.
6. A leftover adapter, volume, mapping or missing free space after the last delete fails
   `storage-core` with a manual recovery row.
7. A complete two-cycle `storage-core` file still passes the history check and recovery. Cut after its
   first cycle, or before the attach result, it is refused as before.
8. The plan counts are unchanged, and `storage-attach` cannot qualify.
9. The guide, the preflight verdicts and the script help name the three routes and their cycles.
