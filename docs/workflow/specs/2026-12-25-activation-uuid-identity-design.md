# Resource identity in the activation, profile, netboot and power arms (#2380)

## Problem and scope

Ten live-test arms compare UUID text exactly in some places and fold it in
others. A reply that differs from a saved UUID only in letter case looks like
another resource. The arms then stop before cleanup and leave partitions behind.
[ADR 0469](../../adr/0469-resource-uuid-ownership.md) already settles who owns
UUID rules, so this work needs no new decision record.

The operator split #2380 into four pull requests, in this order. This design
covers all four.

| Issue | Files under `scripts/live_test/arms/` | Rows |
|---|---|---|
| #2518 | `system_profile_activation_source.py` | 29 |
| #2519 | `lpar_boot_start.py`, `lpar_power.py` (`_create_cases`) | 16 |
| #2520 | `partition_profiles.py`, `profile_contract_run.py`, `partition_profile_contract.py`; also `calibrated` in `system_profile_activation_source.py` | 20 |
| #2521 | `system_profile_source.py`, `system_profiles.py`, `product_netboot.py`, `netboot_jobs.py` | 17 |

Other owners: storage mapping #2382, compute fixtures #2381, other writes #2383,
hardware runs #2279, and the product's check after a create with start options
#2533.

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

`calibrated` compares the end of the activated profile link with the profile's UUID.
#2518 left this check as text, and #2520 changes it, as described there.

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

## #2520: partition profiles

Two arms change saved profiles. Subtask 46 (`partition_profiles.py`) saves a scratch
profile on a prepared partition, changes it, and deletes it and the recovery copy
through the product's tools. Subtask 45 (`profile_contract_run.py` and
`partition_profile_contract.py`) creates a partition, writes its profiles over REST
and deletes the partition. Each has a recovery that only reads.

**What each write names.**

| Write | How it names the target |
|---|---|
| 46: save, change default | The partition UUID from the latest `snapshot`, and the exact profile name |
| 46: patch, overwrite, delete the scratch or recovery profile | The same, plus the profile's ETag from that `snapshot` |
| 46: create the recovery copy | The product does this inside the overwrite call, under a new random name |
| 46, core group: delete the scratch profile | The same, but the profile's UUID as saved after its creation |
| 45: create, stamp | System and partition names |
| 45: patch | System, partition and profile UUIDs in the path, plus the ETag |
| 45: copy | System and partition UUIDs in the path, and the new name in the body |
| 45: delete | The partition UUID from the latest inventory |

In subtask 46 the product tool looks the profile up again and sends the spelling
from its own read. In subtask 45 the arm sends the UUIDs itself. Until now it saved
and sent the partition UUID in lowercase and the system UUID as the packet spells it.
It now uses the spelling in the HMC's replies for both. The first read of the system
still uses the packet's spelling, and the packet may use any letter case.

**Single UUIDs.** All lookups and checks in the inventory's 20 rows use
`same_resource` or keys. So do `_baseline`, `_check_fresh_save`, `_read_identity` and
the check of the delete result in `_check_stage`, which the inventory does not list.
Before the core delete, the arm still requires the scratch profile to have the saved
UUID, ETag, setting ID and content. Before every write after the save, both groups now
also require the scratch and recovery profiles to have the UUIDs that the save and the
overwrite reported. Until now the full group checked only their names.

**Selectors.** `_matches` in subtask 46 compares the configured system and partition
with the resolved ones. A selector in UUID form is only compared with the UUID, and
any other selector only with the exact name. A partition whose name looks like a UUID
still matches nothing by that name.

**Whole records.** Both arms also compare whole records from different moments:

- Subtask 46 compares profile XML in `_baseline`, `_delete_uuid`, `_check_copy` and
  the check of the retained copy in recovery. The partition record it saves already
  has keys in its profile link.
- Subtask 45 compares partition records in `observations_equal` and `cleanup`, link
  lists in `fixture`, and profile XML in `same_read`, `compare_profiles` and
  `normalization_permitted`. `compare_profiles` still reports a case difference in
  `strict_equal`, `root_identity_deltas` and `differences`, which describe the raw
  text. Only `configuration_equal`, which decides whether the experiment goes on,
  ignores it.

Subtask 45 sorts partitions, profiles and links by key, so that order does not depend
on case. Copies with keys are used for these comparisons only. In XML the keys replace the
UUIDs in `AtomID` and Atom `id` text and in `href` attributes. In records they replace
those in `UUID`, `PartitionUUID`, `AtomID`, `href` and `link` values.

**Helpers.** Both arms compare XML, so `scripts/live_test/results.py` gets
`comparable_xml`, and `link_key`, which it uses for links. Only subtask 45 compares
parsed records, so its `_folded` stays private. #2518 and #2519 keep theirs. The three
differ in which fields hold a UUID, in how a field is named, and in whether a query
after a UUID is allowed. One shared version would need options for each and would change
two reviewed arms to save about ten lines.

**Earlier results files.** The format of both files is unchanged. Subtask 46 recovery
has no commit check, so it reads files from earlier commits, and it accepts every file
that it accepted before. Subtask 45 recovery first requires a clean checkout of the
commit named in the packet, so an earlier journal is recovered from its own commit.

**Refusals.** If the UUID in a saved profile row of subtask 46 is not text, recovery now
raises `ValueError` instead of `AttributeError`.

**`calibrated`.** The link must still end in a slash and the profile's UUID. The UUID
may now differ in letter case. Another profile, a missing link or a link that ends
differently, for example with a slash, is still refused. `profile_link_uuid` accepts a
final slash, so this check does not use it.

## #2521: system profiles and network boot

`system_profile_source.py` creates one scratch system profile from two member
partitions, reads it and deletes it. `system_profiles.py` (subtask 44) does more of
this through the product's tools and can activate its profile. `product_netboot.py`
and `netboot_jobs.py` (subtask 77) start one prepared partition from the network and
leave it running. Each has a recovery that writes nothing to the HMC.

**What each request names.**

| Request | How it names the target |
|---|---|
| Source: create, read and delete the scratch profile (three jobs) | The packet's system UUID in the path. In the body, create has the scratch name and the members' names, delete has the scratch name, and read has nothing |
| Source: delete each finished job of its own | The job's ID |
| 44: create, update, activate without validation (REST job) | The system UUID from the first snapshot in the path; the scratch name and, for create and update, the members' names in the body |
| 44: delete, validate, validate and activate (SSH) | The system's type, model and serial number, and the scratch name |
| 77: discovery job, boot job | The fixture's partition UUID in the path, and the selected profile's UUID in the body, as the product reads it from the HMC just before |
| 77: open and release the console | System and partition names |

For subtask 44 the product builds these requests. The arm gives its tools the system
UUID, the scratch name and the member selectors as configured.

Three of these are exceptions to rule 2. The source packet's system UUID, the fixture's
partition UUID and, if `system_name` is configured as a UUID, the system UUID of subtask
44 are sent as the operator wrote them. So are the UUIDs in some reads: the members'
partitions in the source arm, and the system and VIOS in subtask 77. Each run first reads the resource by that same
spelling. If the HMC does not accept it, the read fails before
the first job.

**Source arm.** The packet and the HMC's lists were already compared without case. Two
members whose partition UUIDs differ only in case are still refused, as are two
partitions or two profiles in a list that share a key. The arm now also requires the
system in the reply to have the packet's UUID. Until now it checked only the name.

The arm compares its whole baseline before the create, before the delete, after it and
in recovery. These comparisons were text, so a change of case after the create left the
scratch system profile behind. They now ignore case in the `UUID`, `PartitionUUID`
and `href` values. The saved baseline keeps its format. It lists profiles in
the order of the spelled UUIDs, so the comparison sorts them again.

**Subtask 44.** The product already gives the member records keys, so `snapshot` and
`activation_baseline` must look them up by key. With an uppercase reply they raised
`KeyError`. Comparisons of whole snapshots and of the profile list ignore case in the
same fields, in `AtomID`, and in the system, partition and profile UUIDs of the
records. The three checks of the system UUID in tool results use `same_resource`.

Results files from before 2026-12-22 hold spelled UUIDs in the `stable` part of the
snapshot, where the product now puts keys: the system UUID that comes first, the names
under which the member records are kept, and the profile UUID that starts each profile
entry. The comparison ignores case there too, and sorts the profile entries of each
member again, because older files list them in the order of the spelled UUIDs. It
compares the member records as a list sorted only by key, so two saved records that share
a key stay two and are refused. A damaged record compares as different and does not raise
another exception type.

**Subtask 77.** `Fixture` had its own UUID pattern. For text it accepts exactly what
`ResourceUUID` accepts. It also accepted `bytes`, which JSON cannot hold, and
`ResourceUUID` does not. Nothing that `ResourceUUID` accepts was refused. A bad value in
a fixture or saved file is still a `ValueError` that hides the value.

- `_baseline`, `_inventory` and `_check_profile` compare the system, partition, VIOS and
  profile with `same_resource`. Two profiles that share a key are refused.
- The adapter UUIDs in the saved inventory are compared as keys in `_after_discovery`,
  in the later baseline checks and in `recover`.
- The digest that binds the stages still covers the saved baseline as text. The arm
  computes it once per run, and recovery computes it from the same saved text.
- `ObservedClient` lets only the two expected jobs through. The product sends the
  profile UUID as the HMC spells it. The client now accepts that spelling of the
  fixture's profile for the discovery job, and requires the same one in the boot job.
- The checks of the partition and profile that the HMC echoes for a job use
  `same_resource`. An echo that names another resource still stops the run. For the
  discovery job the product checks this too, before the boot job is sent.

**Helper.** The source arm and subtasks 44 and 77 compare parsed records with different
field names, so `scripts/live_test/results.py` gets `comparable_record`, which takes the
names. The earlier arms keep their private copies, because changing reviewed arms is not
part of this piece.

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

## Success of #2520

1. Both arms complete and recover when the case of UUIDs and links in the replies
   changes from one snapshot or profile read of the arm to the next, and the replies
   within one product tool call or one inventory share a spelling. For subtask 45 this
   includes a packet whose system UUID is uppercase.
2. If an inventory shows the target partition or an original profile as missing,
   malformed, duplicated or different, the arm makes no later write. The same holds for
   the scratch and recovery profiles in subtask 46, until the run deletes them, and for
   the fixture in subtask 45. Subtask 45 checks the names of the fixture's profiles and
   that their links match the partition's own. Before it patches or copies a profile, it
   reads that profile again by UUID and requires the same ETag and content.
3. Subtask 45 sends the partition and system UUIDs as the HMC spelled them.
4. Recovery accepts the contents of a file from an earlier run. It refuses one in which
   the UUID of an original partition or profile is malformed, names another resource or
   shares a key with another. For an LPAR, subtask 46 also refuses this for the profile
   it created. Subtask 45 uses the saved fixture UUID only to look for a leftover
   partition, so it does not refuse a file in which that UUID is malformed.
5. `calibrated` accepts a link that differs only in letter case, and refuses another
   profile and a malformed link.
6. Exactly 20 rows leave `scripts/resource_uuid_sites.tsv`, and `just static` passes.

## Success of #2521

1. The source arm and subtask 44 complete and recover when the case of UUIDs and links
   changes, within a snapshot or from one to the next. For the source arm this includes a
   packet whose UUIDs are uppercase. For subtask 44 it excludes the values that the
   failure model names.
2. Subtask 77 completes and recovers with a fixture whose UUIDs differ in case from the
   HMC's, and when the case of the adapter UUIDs changes between inventories.
3. Before its first job, each arm refuses a selected system, partition or profile that is
   missing, malformed or different. It also refuses two that share a key: for the source
   arm among the selected partitions and all their profiles, for subtask 44 among all
   partitions and the profiles of each, and for subtask 77 for the selected profile. After it, the source arm and subtask 44 make no
   later write if a snapshot shows this. Subtask 77 sends no boot job if the baseline it
   reads after discovery shows this, or if the job names another partition or profile.
4. Recovery accepts the contents of a file from an earlier run. It refuses one in which a
   saved partition or profile UUID is malformed, names another resource or shares a key
   with another, with the same exception type as before.
5. Exactly 17 rows leave `scripts/resource_uuid_sites.tsv`, and `just static` passes.

## Global constraints

Python >=3.11, existing dependencies, offline tests only. Reuse
`tests/resource_uuid_cases.py`.

## Failure model

- Actors and deployments
  - An operator running the named arm or its recovery from a clean checkout of
    the packet's commit, and offline CI.
- Invariants and assets at stake
  - Each arm powers off and deletes only partitions its run created. Subtask 46 changes
    and deletes only profiles whose name and UUID its run saved, in an exclusive writer
    window, and restores the default profile name. A run that stops early leaves them
    for the operator.
  - The source arm and subtask 44 change and delete only system profiles with the names
    their run chose, after checking that no such name exists. Subtask 44 activates only
    its own profile, and only if the operator configured an activation. Subtask 77 starts
    only the partition its fixture names, at most once.
  - The boot case writes only to the target its packet names. It does not restore the
    target if the state after the test write is unknown or has changed, if the time,
    request limits or approval no longer allow it, or if the restore itself fails.
    The results file keeps the original boot order.
  - A case difference alone does not strand those partitions, profiles or system profiles, except in
    the product's checks named below.
- Accepted failure classes
  - A case change between preparing the baseline digest and the first write
    refuses the run. Nothing exists yet to clean up.
  - The profile tools in `src/hmcpctl/operations/lpar/profiles/core.py` compare whole
    profile XML as text between the reads of one call. If the case of a UUID in it
    changes between those reads, the call fails or reports a difference. Subtask 46 then
    stops and can keep its scratch or recovery profile, as today. No issue owns this.
  - `lpar_boot_start.py` reads the system and the boot target by the packet's
    spelling, and subtask 45 reads the system by it. The source arm uses its packet's
    system and partition UUIDs, and subtask 77 its fixture's. Whether an HMC accepts another case in a path is not tested here. If it
    does not, a read fails before any write.
  - When a create case sets a start option, the product checks the result in
    `src/hmcpctl/operations/lpar/creation/start.py` and compares UUIDs as text: the
    new partition in the list and detail replies, each power controller before and
    after the create, and the links to power controllers with the system and
    controller UUIDs. If their case differs, the run can stop and keep the partition.
    That file is outside this work. #2533 owns the check.
  - One such case is new. The link check used the packet's lowercase system UUID and
    now uses the spelling in the system reply. A VIOS case with power controllers
    stops if that reply and the links spell the system differently. In the offline
    routes, whose controllers each have a saved profile, the request limits refuse
    every case with power controllers before the create.
  - The system profile tools in `src/hmcpctl/operations/systems/profiles.py` read the
    inventory twice in one call. They ignore case in the links to a partition, profile or
    system that they know, but compare any other link or UUID inside a profile as
    text. If its case changes between those reads, the call fails, and subtask 44 can
    keep its scratch system profiles, as today. No issue owns this.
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
  delete, and the packet's approval is checked again before each write. In
  `partition_profiles.py`, `_baseline` runs before and after each write. In
  `profile_contract_run.py`, an inventory check runs before each write, and the
  ownership stamp is checked before each write after the stamp itself. In
  `system_profile_source.py` and `system_profiles.py`, a whole snapshot is compared
  before each create, update, activation and delete, and the source arm deletes only
  finished jobs whose ID matches its own submission. In subtask 77, `ObservedClient`
  checks each job before it is sent.
- Out of scope: a forged results file, which the operator owns.
