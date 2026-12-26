# Media integration tests: one group for the repository, one for the boot test

## Problem and decision

The `vmedia` group runs subtasks 16 to 22 on one record. Its repository lifecycle (ST17) needs a
VIOS with no media repository, and its optical boot (ST20) powers the test partition. A site can
seldom meet both needs, and a failure of one spoils the other. The arm also claims a repository
that it may not have created: ST16 claims whatever reads back after its create call, even when the
call failed (#2527, from the #2525 reviews).

Replace the group with two integration groups, and record a claim only for a create that returned
PASS. The release route `vmedia-core` (#2526) does not change.

| Group | Subtasks | Needs | Exit 1 also when |
|---|---|---|---|
| `vmedia-repository` | 16, 17, 22 | a VIOS with no media repository | any step is skipped |
| `vmedia-boot` | 16, 20, 21, 22 | exactly one media repository, the ISO file, a test partition that is not protected | the partition was not powered on |

`vmedia-boot` finds its repository with the read-only ST16 of the release route, so it creates and
deletes no repository. The test partition ends powered off, whatever its state was before. ST21
lists the mappings on that VIOS and moves with it.

The full group goes. ST18 and ST19 are the release route, a default or `all` run still dispatches
16 to 22 in order, and #2484 kept its full group only because no other group ran that test.
Keeping it would leave a third way to run the same subtasks. `vmedia` stays the name of the arm in
a release plan, and saved `vmedia` files stay recoverable. This replaces the line of the #2526
design that keeps the full group.

## Ownership

The claim is `vmedia_repo_created` with the group in `vmedia_vg_uuid`. `vmedia_repo_pending` is a
new artifact that names a volume group whose repository may be the run's.

| Event | Claim | `vmedia_repo_pending` |
|---|---|---|
| before a create call | cleared | set to the group |
| the create returns PASS | set | cleared |
| the create fails, its reply is lost, or the run stops there | stays cleared | stays set |
| ST17 deletes the first repository with PASS | cleared | unchanged |
| any other delete, and a read then shows no repository | cleared | unchanged |
| ST16 read every group, and the group of a restored claim holds a repository | cleared | set to that group |
| ST16 read every group, and the group of a restored claim or pending mark holds none | cleared | cleared |

- The product's create returns PASS, and writes nothing, when a repository of the requested size
  already exists. So ST16 reads the group once more right before its create, apart from the
  discovery reads. When that read shows a repository or fails, ST16 creates and claims nothing.
- The run and recovery never delete a pending repository and never print a complete delete command.
  They print the command that lists its media and tell the operator to find out who made it, and
  then to move aside every saved file that the runner may restore: the run's own,
  `test-results-vmedia.json` and `test-results-round2.json`.
- ST16 settles a restored claim by the last two rows in both of its forms, read-only and creating,
  before it records the group it found. So a claim never moves to a repository in another group. A claim that
  names no group becomes a pending mark on the first group that holds a repository.
- A file saved before this change may hold a claim on a create that failed, or rows alone that
  show a doubt. When a run restores it, the rule for older files below decides, and any claim or
  doubt becomes a pending mark. So ST22 does not delete on it, and the file that ST22 writes keeps
  it. An empty mark stands for a group that the file does not name. A run that deleted its own
  repository leaves no mark. The SKIP row and the guide give the steps by hand.
- ST17 deletes only a repository that it still claims. It stops at the first failed create or
  delete, and when it cannot confirm that the small repository is gone. The steps it did not reach
  are SKIP rows. When it stops with no claim it clears the volume group, so ST18 to ST20 skip.
- ST16 changes the recorded volume group only when its search is over. An interrupted ST16 keeps
  the group that recovery needs for media already on record. Whether ST17 to ST20 may write
  depends on the result of the search, not on a kept group.
- ST22 deletes a claimed repository. Its SKIP row gives one of three reasons: the run created
  none, a claim is kept because it could not be confirmed, or a create is pending.
- A create that passed stays claimed when the read after it fails. The targets stay unconfirmed, as
  today, so ST17 to ST20 and ST71 skip. ST22 of the same run removes the repository.

ST16 and ST22 also serve `vmedia-media-change` and default runs, which get the same claims. Their
steps, and every step of ST71, stay as they are.

## Boot test

ST20 sets a new artifact, `vmedia_powered_on`, before it calls power-on and clears it when the
power-off after the test passes. Today an interrupted power-on call leaves no row, and recovery
does not look at the partition. ST20 does not start while a saved boot order is not restored,
because its new baseline would replace the saved one. The saved boot order is already recorded
before its write. A run on the same file keeps the power record, so subtask 22 or a rerun does not
hide a running partition. A run that restores another run's file does not take it. It does not
take that file's claim either: the claim becomes a pending mark, because a copy would outlive the
repository. The file that made the claim keeps it.

## Recovery

One function in the arm judges the rows of an older file, for recovery and for a restore. A file with the `vmedia_repo_pending` key
is judged by its artifacts alone. An older file is judged by its rows, as the next section says.

- Claimed and present: `media repository left` with its commands, as today.
- Pending and present: `media repository unconfirmed`, with a listing command only. The text names
  both causes: a create that failed or was interrupted, and a repository made later.
- Claimed or pending, and the VIOS or the group is not recorded, or the read fails: NOT READ. The
  line says to look in every volume group of the VIOS by hand.
- `vmedia_powered_on` is true: recovery reads the partition state, as it does for a power-on row.

For any other file that a media subtask wrote, a row that names no subtask or step exits 2. So does
a file saved since this change, whatever it ran, whose claim, pending, power or boot order record
is absent or of the wrong type. An empty pending mark is not damage.

For a file of either new group recovery exits 2, and still makes every check it can, when:

- the group and the subtasks do not agree, or a row belongs to another subtask;
- the group or a row label is a list or an object, or the rows are not a list;
- the completion marker is not true or false;
- the system name, partition name or ISO media name is missing, blank or not text;
- the media record is missing, or holds a name that this arm does not generate;
- the claim, pending or power record is absent or of the wrong type, or a claim names no group;
- the run finished, and one of the group's subtasks has no row.

These are the checks of the release route's file, now by group. That file must also hold no
pending create and no power record. A test fails when that file could lead to a repository delete
command (also from #2526).

### A file saved before this change

Such a file can hold a claim that its run did not earn, and it has no pending mark. Before this
change, any create or delete row counted as a claim. Now recovery reads the create and delete rows
of subtasks 16 to 22 and 71 in their saved order, and ends in one state:

| Row | State after it |
|---|---|
| none, or a SKIP row of a call that was not made | unchanged; `none` at the start |
| a create that passed | `made`; `unclear` when the state was `unclear`, or was `none` and no passed ST16 read of a repository comes before it |
| a create with any other status | `unclear` |
| a delete that passed, or a SKIP row that says the repository was already gone | `gone` |
| a delete with any other status | `unclear` |
| the ST16 row `hmc_get_media_repository (restored ownership)`: a rerun dropped an earlier claim | `unclear` |
| the ST16 create, skipped because `a repository read failed`: an older arm then dropped a claim silently | `unclear` |

A create that passed after an unclear step proves nothing, because the product also returns PASS
for a repository that was already there. The same holds for the first arm (#967), which read nothing
before its create. An unclear delete may have worked, so it ends the proof.

| The file | Result when the group holds a repository |
|---|---|
| `made`, `vmedia_repo_created` true, the claimed group is the one the calls used | the run's own |
| `made` without that claim, or with a claim on another group, or with a row that cannot be read | unconfirmed |
| `unclear`: a create or a delete that failed or gave no clear reply, or a dropped claim | unconfirmed |
| `gone`: the repository was made after the run's own was deleted | unconfirmed |
| `none` with the claim true: its rows are missing | unconfirmed |
| `none`, with rows of subtask 16 but no create row of any status, and a group is recorded | unconfirmed |
| `none` otherwise: the run changed no repository | not read, no finding |

- The calls used the configured group, which these files keep in `vg_uuid`. So a file with calls
  is read there, and in `vmedia_vg_uuid` when `vg_uuid` is empty. A file with a claim alone is read
  in the group of the claim, and in `vg_uuid` when it names none, as files from before #1347 do.
- The old subtask 16 always left a create row, also when it did not create. So a file without one
  was interrupted there. It recorded the listing row and the group before it sent the create, so
  without an ST16 row or a group no create was sent.
- When the group holds no repository there is no finding. No case ends without a read, a finding
  or a NOT READ line, except the last row.
- `made` needs the claim too. The old arm claimed after it had read the repository back, and it
  kept the group of an earlier file when that read failed.
- An operator's repository that was made after an old run now reads as unconfirmed, with exit 1,
  where it read as the run's own. The guide says to record who made it and to accept the line.

## Release

`qualify` refuses a matrix of `vmedia`, `vmedia-repository` or `vmedia-boot` by name. A release
plan with a new name fails validation, because the window has no such arm.

## Places that name the full group

`SUBTASK_GROUPS`; the static verdict and template fields in preflight; `scripts/live_vmedia.py`,
which now needs one of `--core`, `--repository` or `--boot`; comments in recovery and the runner;
the guide's group list, arm table, arm section, results list, recovery table and storage
passages; and the tests that select the group. `test-results-vmedia.json` stays in the runner's
list of earlier files and in the messages that name it. Preflight marks `vmedia-boot` not
runnable by the check that its ST16 makes: no ISO, or a protected partition.

The guide's check before a release window asks for recovery of the latest `vmedia` file. It now
also names the files of both new groups, and what to do when recovery cannot list the media of a
group whose repository is gone (from the #2526 reviews). Its hand checks for a run that saved no file
gain the
repository, the power state, the boot order and the optical mappings.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64 CI on 3.11 to 3.15. Offline tests with
sanitized doubles only. No packaged code changes. No change to ST71's steps or the release route.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - the arm deletes a repository only after its own create in that group returned PASS
  - a failed, lost or interrupted create never reads as clean while a repository is in its group
  - an interrupted boot test leaves a file that shows a changed boot order and a running partition
  - for an older file, recovery prints a repository delete command only on the proof of its rows
  - neither new group qualifies a release
- Accepted failure classes
  - a killed process that saves no file: the guide gives the hand checks
  - another writer creates an empty repository of the same size between the last read and the
    create: the create returns PASS, and the run claims and deletes it. A delete still refuses one
    that holds media
  - ST71's own interrupted power-on is not recorded: its behavior is out of scope, with no owner
  - another writer that replaces the run's repository with its own between two calls
  - a claim in a saved file whose repository was deleted by hand, or with another copy of the
    file: the file cannot show it. The guide says to find out who made the repository first
  - a run refused before the VIOS is confirmed: recovery exits 2 although nothing was written
  - a file edited by hand
  - an older file whose run was interrupted during a delete, after a create that passed: no row
    shows the delete, so a repository in that group still reads as the run's own
  - an older file of a rerun: one rerun after a create that was never claimed, or two after a
    claim, leave no trace of it. The guide says to find out who made the repository
  - an older file whose create passed because another writer had just made the same repository
- Covered elsewhere
  - target checks #2525; release route #2526; whole route #2354; selective reruns #2343;
    replay and runbook #2344; hardware runs #2279 and the operator

## Threat model

- Boundaries: two new named selections and one removed. No new endpoint, tool, command or
  credential use. ST20 already serves the ISO on the configured address and powers the partition.
- Actors: the operator and checkout are trusted. Saved results and HMC replies can be wrong.
- Controls: the claim rules above; typed artifact decoding; the custody checks in recovery; shell
  quoting of every value in a printed command, as today.
- Out of scope: a trusted operator who edits evidence on purpose.
