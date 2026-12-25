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
  VIOS that lists the volume group `LIVE_TEST_VDISK_VOLUME_GROUP_NAME`. The lpar-power,
  provision-boot, logical-workflow and lpar-reconfigure arms already choose their VIOS by
  that setting, so none is added. No match, two matches or an unreadable group listing
  is a refusal. The repository itself may be in another group of that VIOS.
- **Partition.** The test partition is read by name within the configured system, and the
  reply must have that name and a UUID.
- **Earlier identities.** A VIOS or partition UUID already recorded, by a saved file or by
  an earlier step of the run, must be the same resource as the one just read. A different
  one is a refusal. It is not replaced, because recovery needs it to find what that run left.
  The row names both, and tells the operator to run recovery on the file and then to move
  aside every file the runner restores from: the run's own, `test-results-vmedia.json` and
  `test-results-round2.json`.

ST16 applies the rules first. A refusal is a FAIL row with the reason, and ST17 to ST20 and
ST71 then write nothing. ST16 next finds the repository as before, except that a volume
group entry without a UUID now counts as unreadable instead of being passed over. An
in-memory flag on the run, `vmedia_targets_confirmed`, is true only when ST16 confirmed both
targets and found or created the repository. ST17 to ST20 go ahead when it is true and refuse
when ST16 failed. When ST16 did not run in this process, they apply the same rules
themselves and read the recorded repository first. ST71 also refuses after a failed ST16.
What these steps test does not change.

When ST16 cannot find the repository while run media are still recorded, it keeps the
recorded volume group for ST22 and recovery only.

## Media and mappings of the run

- ST18 and ST19 check that their random name is free before they record it. If the upload
  is refused because the name now exists, the name is dropped from the run's record and the
  medium is left alone.
- After any other failed upload or create, one listing without the name does not prove that
  the medium will not appear. The name moves to the recorded `vmedia_change_names`, which
  ST22 and recovery already read, and a manual-recovery row names it. It does not block ST20.
- ST19 addresses the partition by its confirmed UUID. Before its final delete it reads all
  mappings of the VIOS again. If the list is unreadable, or a mapping still names the
  medium, it does not delete and records a manual-recovery row.
- ST22 confirms what it needs, and only when there is something to clean. The recorded VIOS
  must have a row in the system's listing; the volume group rule is not repeated and other
  rows are not judged, so an unrelated VIOS cannot block cleanup. ST22 therefore still
  removes recorded media after ST16 refused. The partition is confirmed as in ST16. A boot order is restored
  only on a confirmed partition.
- ST22 unmounts a run medium only from the confirmed partition. It then reads the mappings
  again and deletes only media that no mapping names. An unreadable list, or an entry
  without a medium name, stops the unmounts and deletes. A mapping toward another partition
  is a FAIL row, and that medium stays. The row names the medium, the partition UUID and the
  VIOS, and the commands to list the mappings, unmount and delete once the owner is known.
- A medium that was not removed stays in the run's record, so recovery reports it.

No saved field is added, removed or reinterpreted, so recovery is unchanged and reads
earlier files as before.

## Failure model

- **Actors and deployments:** an operator running the `vmedia`, `vmedia-media-change` or
  `all` group, or one of the subtasks 16 to 22, against an HMC whose system has one or more
  VIOSs. Other administrators may work on the same VIOS.
- **At stake:** media, mappings and repositories of others, and the run's ability to clean up.
- **Accepted:**
  - Two VIOSs that both list the configured group name are refused. The operator sets a
    group name that only the intended VIOS has.
  - In a run of `all`, ST0 records the first listed VIOS. If that is not the target, ST16
    refuses. The operator moves the saved files aside and runs the `vmedia` group.
  - A first run that is refused records no VIOS, so recovery exits 2 for its file. The row
    says that nothing was written; the operator corrects the setting and moves the file aside.
  - A medium whose upload or create reply was lost and that appears only after ST22 listed the
    repository is no longer in the record. The manual-recovery row still names it.
  - Another writer can take a 32-bit random name between the check and the create, or map
    the medium between the last mapping read and the delete. The product refuses to upload
    over a name and to delete a mounted medium.
  - A partition renamed or recreated after an interrupted run is refused for unmounting and
    boot order; the row says what to do by hand.
- **Covered elsewhere:** the product's own checks on names, scope and mounted media; what
  ST17, ST20 and ST71 do once started (#2527 for the first two); the case-insensitive
  comparison in `_owns_repository` (#2382).

## Threat model

- **Boundary:** HMC replies and the private results file, both already read by the arm. None
  is added or widened.
- **Actor:** a stale or edited results file, and an HMC trusted to authenticate but not to
  return complete rows.
- **Control:** the rules above, with UUIDs checked by `hmcpctl._resource_uuid`.
- **Out of scope:** a file forged to match the live system.

## Success

Each test also checks the exact set of writes.

- C1: two VIOSs select the one with the group in either listing order. Neither, both, an
  unreadable group listing, an incomplete entry, or no VIOS gives no write in ST16 to ST20
  and ST71, and none in ST22 when nothing is recorded.
  A partition of the same name on another system is never used.
- C2: a stale VIOS or partition UUID gives no write in ST16 to ST20, in the group or for a
  step alone. ST22 does not write to a recorded VIOS that is gone. A matching UUID lets the
  run continue.
- C3: an existing name, a name taken during the upload, and a mapping toward another
  partition leave that medium and mapping alone, in ST19 and in ST22.
- C4: ST22 removes the media of an interrupted run on the second VIOS, alone and after ST16
  refused. A medium that appears after a failed upload or create is removed by ST22. A failed
  mapping read or delete keeps the record. Existing recovery tests pass unchanged.
- C5: a failed mount, an unreadable mapping list and a failed cleanup have their own tests.
