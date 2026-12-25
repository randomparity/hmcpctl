# Resource identity in the activation, profile, netboot and power arms (#2380)

## Problem and scope

Ten live-test arms compare UUID text exactly in some places and fold it in
others. A reply that differs from a saved UUID only in letter case looks like
another resource. The arms then stop before cleanup and leave partitions behind.
[ADR 0469](../../adr/0469-resource-uuid-ownership.md) already settles who owns
UUID rules, so this work needs no new decision record.

The operator split #2380 into four pull requests, in this order. This design
covers all four. The first section below is complete for #2518. The later pieces
confirm their own sites against the rules here.

| Issue | Files under `scripts/live_test/arms/` | Rows |
|---|---|---|
| #2518 | `system_profile_activation_source.py` | 29 |
| #2519 | `lpar_boot_start.py`, `lpar_power.py` (`_create_cases`) | 16 |
| #2520 | `partition_profiles.py`, `profile_contract_run.py`, `partition_profile_contract.py` | 20 |
| #2521 | `system_profile_source.py`, `system_profiles.py`, `product_netboot.py`, `netboot_jobs.py` | 17 |

Other owners: storage mapping #2382, compute fixtures #2381, other writes #2383,
hardware runs #2279. The profile link check in `calibrated`, described below, has
no owner today.

## Rules for every piece

1. Compare two UUIDs with `same_resource` from `scripts/live_test/results.py`.
   Missing or malformed text is no match. Use `resource_uuid_key` for sets and
   dictionary keys, after the value has been checked.
2. Send and save the spelling the HMC gave. A key is never sent or saved.
3. Compare names exactly.
4. Keep each check's exception type unless this design names a change. Add no new
   skip.

## #2518: system profile activation

The arm creates two partitions, activates them, powers them off and deletes them.
`recover` replays the saved run without writing. `guard` runs before each write to
the HMC except two:

- The first ownership stamp on a new partition. `_create_fixture` checks that
  partition and the rest of the inventory inline first.
- Deleting the run's own finished jobs. `_finish_job` checks the job's identity
  first.

- **Live inventory.** `_observe` still refuses a malformed UUID. Its duplicate
  checks count keys, and it sorts by key so that order does not depend on case.
- **Single matches.** The lookups by saved UUID keep their `next(...)` form with
  `same_resource`. `_observe` has already refused duplicates in a live reply.
- **Membership.** `guard`, `_create_fixture` and `recover` key the run's own
  partitions by `resource_uuid_key`.
- **Whole records.** `guard`, `_owned` and the other checks that compare
  partition or profile records would still fail on case. A private `_folded`
  copies a record with the UUIDs in its `UUID`, `PartitionUUID` and `href`
  fields as keys, and leaves all other text alone. Both sides of these
  comparisons use it. The copies are only compared.
- **Parent links.** `_profile_parent` compares paths whose UUID segments are keys.
- **Replay.** `_completed_effects` refuses two saved partitions that share a key
  and a saved partition that was present before the run. Saved effect targets
  still compare as text, because one run writes them all from one saved value.

Some checks stay as text on purpose. `_baseline_digest` hashes the original
spelling, and `capture` compares its two preflight reads exactly. A difference in
either refuses the run before its first write.

`calibrated` also compares the end of the activated profile link as text. The
approved exclusions leave profile links out of #2518, and no open issue owns this
check today. If only letter case differs there, the run stops before teardown and
keeps its two partitions.

One exception type changes. If both saved partition UUIDs are null, recovery now
raises `TypeError`, as it already did for one, instead of `ValueError`.

## Later pieces

- **#2519.** The operator decided on 2026-12-25 that the seven storage-mapping
  rows of `lpar_power.py` (`_complete_mapping_proof`, `_decommission_cases`,
  `_mapped`) move to #2382, and that `lpar_boot_start.py` accepts packet UUIDs in
  any letter case. Its partition UUIDs arrive in lowercase from
  `lpar_serial_adapter.py`, which #2383 owns, so that spelling stays on the wire.
- **#2520.** `partition_profiles.py` also compares UUIDs as text in `_baseline`,
  `_check_fresh_save` and `_read_identity`, which the inventory does not list.
  The piece covers them. Recovery must still accept files from earlier runs.
- **#2521.** Recovery in `system_profile_source.py`, `system_profiles.py` and
  `product_netboot.py` must also accept files from earlier runs.

## Success of #2518

1. A capture and its recovery succeed when UUIDs change case from one inventory
   to the next, once `capture` has finished its two preflight reads. Within one
   inventory, links and UUIDs share a spelling. Power-off and deletion use the
   spelling saved at creation.
2. After an inventory reply in which a partition's UUID is missing, malformed or
   duplicated, or the partition is absent, the arm makes no further write.
3. Recovery refuses a saved run with a malformed partition UUID, two saved
   partitions with one key, or a saved partition that existed before the run.
4. Exactly the 29 rows leave `scripts/resource_uuid_sites.tsv`, and `just static`
   passes.

## Global constraints

Python >=3.11, existing dependencies, offline tests only. Reuse
`tests/resource_uuid_cases.py`.

## Failure model

- Actors and deployments
  - An operator running the named arm or its recovery from a clean checkout of
    the packet's commit, and offline CI.
- Invariants and assets at stake
  - The arm powers off and deletes only partitions this run created.
  - A case difference alone does not strand those partitions, except in the
    profile link check named above.
- Accepted failure classes
  - A case change between preparing the baseline digest and the first write
    refuses the run. Nothing exists yet to clean up.
  - A profile link whose case differs from the UUID in the profile list, which is
    a separate read, stops calibration and keeps the partitions, as today.
  - A UUID inside a name or description compares as text, because names and
    ownership stamps are exact.
- Covered elsewhere
  - UUID syntax: `hmcpctl._resource_uuid`. Untracked uses:
    `scripts/check_resource_uuid.py`.

## Threat model

- Boundaries: existing HMC replies and private local files. None are added.
- Actors: the local operator is trusted. HMC data and saved files are checked.
- Controls: the shared validator, the existing ownership stamp and name checks,
  and `guard` before each write except two: the first ownership stamp, which the
  inline checks in `_create_fixture` cover, and deleting the run's own finished
  jobs, which the job identity check covers.
- Out of scope: a forged results file, which the operator owns.
