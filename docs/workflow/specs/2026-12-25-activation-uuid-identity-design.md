# Resource identity in the activation, profile, netboot and power arms (#2380)

## Problem and scope

Ten live-test arms compare UUID text exactly in some places and fold it in
others. A reply that differs from a saved UUID only in letter case looks like
another resource. The arms then stop before cleanup and leave partitions behind.
[ADR 0469](../../adr/0469-resource-uuid-ownership.md) already settles who owns
UUID rules, so this work needs no new decision record.

The operator split #2380 into four pull requests, in this order. This design
covers all four. The sections for #2518 and #2519 are complete. The later pieces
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
the HMC except two. Before the first ownership stamp on a new partition,
`_create_fixture` checks that partition and the rest of the inventory inline.
Before deleting the run's own finished job, `_finish_job` checks the job's identity.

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

Damaged values can change the exception type. Where a saved UUID or a parent link
is not text, a check may now raise `TypeError` instead of `ValueError`, or the
reverse. It still refuses.

## #2519: boot and start settings

`lpar_boot_start.py` reads a packet that names a system, up to two power
controllers or one boot target, and runs one case. A create case makes one
partition and deletes it. A boot case writes a boot order and restores it.
`recover` checks a finished run without writing.

**Packet.** The system, controller and boot target UUIDs may use any letter case.
Two controllers whose UUIDs differ only in case are one resource, and the packet is
refused. The digest still covers the raw bytes of the packet file, so changing the
case of a letter makes a different packet that needs its own approval.

**The packet selects, and writes use the HMC's spelling.** `snapshot` reads the
system by the packet's UUID and checks that the reply names the same system. Its
inventory reads, the writes that name the system and the saved VIOS stamp record then
use the spelling in the reply. The boot target is looked up by key in the inventory, and its writes use the
UUID found there. `pending` and `admit_boot_payloads` only read. They use the
packet's spelling for the system and the target.

| Write | How it names the resource |
|---|---|
| Create over REST | The system UUID as the HMC spelled it in the latest `snapshot` |
| Create over SSH | System and partition names |
| Ownership stamp | System and partition names |
| Delete | The new partition's UUID in lowercase |
| Boot test and restore, LPAR | The target's UUID in lowercase |
| Boot test and restore, VIOS | System name and partition number |

The lowercase partition UUIDs come from `lpar_serial_adapter.py`, which #2383 owns.
This arm sends and saves them today, so it stays an exception to rule 2.

**Comparisons.** The arm compares more than the inventory in
`scripts/resource_uuid_sites.tsv` lists, so this piece covers these too:

- `_request` compares the path of each REST write to a resource with the paths
  allowed for the current step. Both sides use keys.
- `admit` compares a controller's or boot target's whole identity with the
  inventory.
- `execute`, `fixture`, `stamp_fixture` and `recover` compare whole partition,
  profile and system records from different moments. A change of case between two
  replies would stop the run after its first write.
- `complete_feed` compares links in a list reply with the requested path. The
  helper in `packets.py` compares text, so the arm gives it a copy with keys.
- `verify_start_snapshot` passes the power controllers and their links to product
  code that compares text. The arm gives it keys for both.

The record comparisons use a private `_folded`, as in #2518. It copies a record with
keys in place of the UUIDs in `uuid`, `PartitionUUID`, `AtomID` and `href` values,
and leaves other text alone. The copies are only compared.

**Refusals.** `uuid.UUID` also accepted braces, `urn:uuid:` and missing hyphens. The
packet and saved identity checks refused those forms already, because they also
required the lowercase form with hyphens. For profile IDs from the HMC,
`complete_feed` already refuses them in the list reply, and `snapshot` now applies
the shared rule as a second check. If the UUID in the system reply is not text, `snapshot` now raises
`ValueError` instead of `AttributeError`.

**Earlier results files.** Every packet and saved identity that this arm accepted
before is still accepted, and the file format does not change, so `recover` accepts
the contents of earlier files. As before, recovery first requires a clean checkout of
the commit named in the packet. An earlier file is therefore recovered from its own
commit.

In `lpar_power.py`, `_create_cases` tries to create partition A a second time and
checks that the name still belongs to A. That check now uses `same_resource`. The
seven storage-mapping rows move to #2382 unchanged, as the operator decided on
2026-12-25.

## Later pieces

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

## Success of #2519

1. A create case without power controllers and both boot cases complete and recover,
   for an LPAR and for a VIOS, with a packet whose UUIDs are uppercase and with
   replies that change the case of UUIDs and links at each session and after each
   write. Replies between two writes share one spelling. A case with power
   controllers accepts an uppercase packet when all replies share one spelling.
2. A packet UUID that is missing or malformed, or two controllers with one key, is
   refused before the arm connects.
3. If the system or a selected partition is missing, malformed or different in the
   inventory, or two partitions or two profiles of one partition share a key, the
   arm makes no write.
4. `recover` accepts the contents of a file from an earlier run, and refuses one
   whose created partition is malformed or was present before the run.
5. Exactly 16 rows leave `scripts/resource_uuid_sites.tsv`, seven rows name #2382,
   and `just static` passes.

## Global constraints

Python >=3.11, existing dependencies, offline tests only. Reuse
`tests/resource_uuid_cases.py`.

## Failure model

- Actors and deployments
  - An operator running the named arm or its recovery from a clean checkout of
    the packet's commit, and offline CI.
- Invariants and assets at stake
  - Each arm powers off and deletes only partitions its run created.
  - The boot case writes only to the target its packet names. It does not restore the
    target if the state after the test write is unknown or has changed, if the time,
    request limits or approval no longer allow it, or if the restore itself fails.
    The results file keeps the original boot order.
  - A case difference alone does not strand those partitions, except in the
    profile link check named above and in the product's create check named below.
- Accepted failure classes
  - A case change between preparing the baseline digest and the first write
    refuses the run. Nothing exists yet to clean up.
  - A profile link whose case differs from the UUID in the profile list, which is
    a separate read, stops calibration and keeps the partitions, as today.
  - `lpar_boot_start.py` reads the system and the boot target by the packet's
    spelling. Whether an HMC accepts another case in a path is not tested here. If it
    does not, a read fails before any write.
  - When a create case sets a start option, the product checks the result in
    `src/hmcpctl/operations/lpar/creation/start.py` and compares UUIDs as text: the
    new partition in the list and detail replies, each power controller before and
    after the create, and the links to power controllers with the system and
    controller UUIDs. If their case differs, the run can stop and keep the partition.
    That file is outside this work, and no open issue owns the check.
  - One such case is new. The link check used the packet's lowercase system UUID and
    now uses the spelling in the system reply. A VIOS case with power controllers
    stops if that reply and the links spell the system differently. In the offline
    routes, whose controllers each have a saved profile, the request limits refuse
    every case with power controllers before the create.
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
  jobs, which the job identity check covers. In `lpar_boot_start.py`, `admit` checks
  the packet's targets, `fixture` and the ownership marker identify the partition to
  delete, and the packet's approval is checked again before each write.
- Out of scope: a forged results file, which the operator owns.
