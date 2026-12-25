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
| `vmedia-boot` | 16, 20, 21, 22 | exactly one media repository, the ISO file, a test partition that is not protected and may be powered | the partition was not powered on |

`vmedia-boot` finds its repository with the read-only ST16 of the release route, so it creates and
deletes no repository. ST21 lists the mappings on that VIOS and moves with it.

The full group goes. ST18 and ST19 are the release route, a default or `all` run still dispatches
16 to 22 in order, and #2484 kept its full group only because no other group ran that test.
Keeping it would leave a third way to run the same subtasks. `vmedia` stays the name of the arm in
a release plan, and saved `vmedia` files stay recoverable.

## Ownership

| Event | Claim (`vmedia_repo_created`, `vmedia_vg_uuid`) | `vmedia_repo_pending` |
|---|---|---|
| before a create call | cleared | the volume group's UUID |
| the create returns PASS | set | cleared |
| the create fails, its reply is lost, or the run stops there | not set | kept |
| ST17 deletes the first repository with PASS | cleared | unchanged |
| any other delete, and a read then shows no repository | cleared | unchanged |
| ST16 finds a repository that a restored file claims | cleared | the claimed group |
| ST16 reads every group and the pending one has no repository | unchanged | cleared |

- `vmedia_repo_pending` is a new artifact. It means that a repository in that group may be the
  run's. The run and recovery never delete it and never print a delete command for it. They print
  the command that lists its media and tell the operator to find out who made it. After that the
  operator moves the file aside. ST16's row for a restored claim changes in the same way.
- ST17 deletes only a repository that it still claims, and stops at the first failed create or
  delete. The steps it did not reach are SKIP rows that name the reason. It no longer creates a
  second repository after a delete that failed.
- ST16 changes the recorded volume group only when it has the new one. An interrupted ST16 keeps
  the group that recovery needs for media already on record.
- ST22 deletes a claimed repository. Its SKIP row gives one of three reasons: the run created
  none, a claim is kept because it could not be confirmed, or a create is pending.
- A create that passed stays claimed when the read after it fails, so ST22 can remove it.

ST16 and ST22 also serve `vmedia-media-change` and default runs, which get the same claims. Their
steps, and every step of ST71, stay as they are.

## Boot test

ST20 sets a new artifact, `vmedia_powered_on`, before it calls power-on and clears it when the
power-off after the test passes. Today an interrupted power-on call leaves no row, and recovery
does not look at the partition. The saved boot order is already recorded before its write.

## Recovery

One function decides whether a repository is the run's. A file with the `vmedia_repo_pending` key
is judged by its artifacts alone. An older file keeps today's rule, under which any create or
delete row counts as a claim. That rule can call a later repository the old run's; changing it is
an open question to the operator, and this function is the one place to change.

- Claimed and present: `media repository left` with its commands, as today.
- Pending and present: `media repository unconfirmed`, with a listing command only.
- `vmedia_powered_on` is true: recovery reads the partition state, as it does for a power-on row.

For a file of either new group recovery exits 2, and still makes every check it can, when:

- the group and the subtasks do not agree, or a row belongs to another subtask;
- the group or a row label is a list or an object, or the rows are not a list;
- the completion marker is not true or false;
- the system name, partition name or ISO media name is missing, blank or not text;
- the media record is missing, or holds a name that this arm does not generate;
- the claim, pending or power record is absent or of the wrong type, or a claim names no group;
- the run finished, and one of the group's subtasks has no row.

These are the checks of the release route's file, now by group. That file must also hold no
pending create and no power record.

## Release

`qualify` refuses a matrix of `vmedia`, `vmedia-repository` or `vmedia-boot` by name. A release
plan with a new name fails validation, because the window has no such arm.

## Places that name the full group

`SUBTASK_GROUPS`; the static verdict and template fields in preflight; `scripts/live_vmedia.py`,
which now needs one of `--core`, `--repository` or `--boot`; comments in recovery and the runner;
the guide's group list, arm table, arm section, results list, recovery table and storage
passages; and the tests that select the group. `test-results-vmedia.json` stays in the runner's
list of earlier files and in the two messages that name it. Preflight marks `vmedia-boot` not
runnable without the ISO, for a protected partition, or without power authorization.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64 CI on 3.11 to 3.15. Offline tests with
sanitized doubles only. No packaged code changes. No change to ST71's steps or the release route.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - the arm deletes a repository only after its own create returned PASS
  - a failed, lost or interrupted create never reads as clean while a repository is in its group
  - an interrupted boot test leaves a file that shows a changed boot order and a running partition
  - neither new group qualifies a release
- Accepted failure classes
  - a killed process that saves no file: the guide gives the hand checks
  - an ST22 run on an older file still trusts that file's claim
  - ST71's own interrupted power-on is not recorded: its behavior is out of scope, with no owner
  - another writer that replaces the run's repository with its own between two calls
  - a run refused before the VIOS is confirmed: recovery exits 2 although nothing was written
  - a file edited by hand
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
