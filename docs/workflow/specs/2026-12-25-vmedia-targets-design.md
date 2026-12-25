# The media tests confirm their targets before they write

[Issue #2525](https://github.com/randomparity/hmcpctl/issues/2525) is the first of three
pieces of [#2352](https://github.com/randomparity/hmcpctl/issues/2352). The release route
([#2526](https://github.com/randomparity/hmcpctl/issues/2526)) and separate repository and
boot tests ([#2527](https://github.com/randomparity/hmcpctl/issues/2527)) follow.

## Problem

ST16 takes the first VIOS the HMC lists, reads the test partition by name without its
system, and trusts both identities when a saved results file supplies them. ST18, ST19 and
the ST22 cleanup write with them. ST22 also unmounts a run medium from whichever partition
maps it, and deletes media after a mapping list it could not read.

## Targets

`scripts/live_test/arms/vmedia.py` keeps discovery. Three rules apply before a write:

- **VIOS.** The system's VIOS listing must be readable, and each entry must have a UUID and
  a partition ID. One listed VIOS is the target. With more than one, the target is the only
  VIOS that lists the volume group `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`, the rule that four
  other arms already use. No match, two matches or an unreadable group listing is a refusal.
  The repository itself may be in another group of that VIOS.
- **Partition.** The test partition is read by name within the configured system, and the
  reply must have that name and a UUID.
- **Earlier identities.** A VIOS or partition UUID that is already recorded must be the
  resource just read. A different one is a refusal, and so is a missing one when media or a
  boot order are still recorded. The record is kept, because recovery needs it. The row names
  both identities and the files to move aside once recovery is clean.

ST16 applies the rules first. A refusal is a FAIL row with the reason, and ST17 to ST20 and
ST71 then write nothing. A volume group entry without a UUID counts as unreadable. An
in-memory flag on the run, `vmedia_targets_confirmed`, is true only when ST16 confirmed both
targets and found or created the repository. When ST16 did not run in this process, ST17 to
ST20 apply the same rules themselves and read the recorded repository first. ST20's power
calls now name the system as well. When ST16 cannot find the repository while run media are
still recorded, it keeps the recorded volume group for ST22 and recovery only.

## Media and mappings of the run

- ST18 to ST20 record their random name after a complete listing showed it free, and before
  the write. If the upload is refused because the name now exists, the name is dropped from
  the record and the medium is left alone.
- After any other failed upload or create, one listing without the name does not prove that
  the medium will not appear. The name stays recorded and a manual-recovery row names it.
  ST18 moves its name to `vmedia_change_names`, so that it does not block ST20.
- ST19 addresses the partition by its confirmed UUID. Before its final delete it reads all
  mappings of the VIOS again. If the list is unreadable, or a mapping may still name the
  medium, it does not delete and records a manual-recovery row.
- ST22 confirms what it needs, and only when there is something to clean. The recorded VIOS
  must have a row in the system's listing. Other rows are not judged, so an unrelated VIOS
  cannot block cleanup, and ST22 still removes recorded media after ST16 refused. The
  partition is confirmed as in ST16, before an unmount or a boot-order restore.
- ST22 unmounts a run medium only from the confirmed partition. It then reads the mappings
  again and deletes only media that no mapping names. An unreadable list, or an entry
  without a medium name, stops the unmounts and deletes. A mapping toward another partition
  is a FAIL row that names both, and that medium stays recorded.
- ST22 does not delete the repository when ST16 ran and failed. The claim stays recorded.

No saved field is added or removed. Recovery already treats every run-tagged name in
`vmedia_change_names` as run media, and ST71 refuses to start while the list has a name.

## Failure model

- **Actors and deployments:** an operator running the `vmedia`, `vmedia-media-change` or
  `all` group, or one of the subtasks 16 to 22, against an HMC whose system has one or more
  VIOSs. Other administrators may work on the same VIOS.
- **At stake:** media, mappings and repositories of others, and the run's ability to clean up.
- **Accepted:**
  - In a run of `all`, ST0 records the first listed VIOS. If that is not the target, ST16
    refuses. The operator moves the saved files aside and runs the `vmedia` group.
  - A first run that is refused records no VIOS, so recovery exits 2 for its file.
  - A medium whose upload or create reply was lost and that appears only after ST22 listed the
    repository is no longer in the record. The manual-recovery row still names it.
  - Another writer can take a 32-bit random name between the check and the create, or map
    the medium between the last mapping read and the delete. The product refuses to upload
    over a name and to delete a mounted medium.
  - ST22 alone trusts a saved claim that the run made the repository, as before. No saved field
    identifies it. If another administrator replaced it, an empty one can be deleted.
- **Covered elsewhere:** the product's own checks on names, scope and mounted media; what
  ST17, ST20 and ST71 do once started (#2527 for the first two); the case-insensitive
  comparison in `_owns_repository` (#2382).

## Threat model

HMC replies and the private results file cross the boundary, and the arm already reads both. A
stale or edited identity, or an incomplete reply, is refused by the rules above. A file forged
to match the live system is out of scope.

## Success

Tests cover each rule above and check the exact set of writes. Existing recovery tests pass
unchanged apart from one added name.
