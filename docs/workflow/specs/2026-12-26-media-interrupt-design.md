# Media tests: what an interrupted or copied record may still do

## Problem and decision

The [media split](2026-12-25-vmedia-split-design.md) (#2527) lets a run delete only a repository that
its own create made. Five gaps are left (#2560). A run that stops during a repository delete keeps
its claim, so subtask 22 can delete a repository that someone made later. A run that restores
another run's file writes that file's boot order. A contradictory record still gives a delete
command. Three rules have no test, and the guide moves a file aside too early.

This design changes those rules of the split design and adds no record field. Everything else in
it stands.

## Repository delete

A delete uses the pending mark as a create does. The arm sets the mark in place of the claim, saves
the results file, and only then sends the call. The save covers a process that is killed, because
the file on disk could otherwise still hold the claim. If the save fails, no delete is sent. The
mark and the save are one plain function; the calls stay where they are, because the runner's
startup check pairs each expected outcome with its call in the same function.

| Event, for the three deletes of ST17 and ST22 | Claim | Pending mark |
|---|---|---|
| before the call | cleared | set to the group |
| the run stops during the call, or during the read that confirms it | cleared | set |
| ST17's first delete returns PASS | cleared | cleared |
| the confirming read shows no repository | cleared | cleared |
| that read shows a repository | set | cleared |
| that read fails | cleared | set |

ST17's second delete and that of ST22 are read back whatever their status is, and ST17's first one
when it did not return PASS (#2570). So the end of a delete is one of three: gone, still there, or
unknown. An unknown end keeps the mark that was set before the call, and the row of the failed read
says what to do by hand. ST17 stops after a delete that did not return PASS, whatever the read
shows. A run whose deletes and confirming reads all pass has the same calls and rows as before. A repository
that a stopped run did not delete, or whose delete has an unknown end, is left to the steps by hand.

## Boot order of another run's file

The step in the runner that already turns a copied claim into a pending mark also drops the copied
`vmedia_orig_boot_order`. It prints that the file holds a saved boot order, names the file, and
says that this run does not write it and how subtask 22 on that file does. The file keeps its
record. A run on its own file restores as today. The message is printed, not saved, so the guide
asks for recovery of each of the two files that a run can restore, also when it is not the latest.

Without the copied record ST20 is no longer held back by it: it reads its own baseline and puts
that back, so the order that was there stays there. The check in `_require_recorded` loses only a
case about a boot order that the run no longer holds.

## Contradictory record

A claim that names no group, or that stands beside a pending mark, proves nothing.

- `_owns_repository` in the arm also requires that there is no pending mark. A claim whose
  group is missing or blank is no match, also when the configured group is blank too: the
  comparison accepts only two UUIDs of one resource (#2550).
- `_repository_claim` in recovery owns a repository only for a claim with a group and no mark.
  Otherwise it reports the marked group, or the claimed one, or the empty mark that names no group,
  as pending.
- `_unreadable_claims` also calls a claim beside a mark damaged, so recovery exits 2.
- When a run restores a claim beside a mark, it keeps the empty mark, because either group can hold
  the repository. One function decides this for the runner's step for another run's file and for
  `_settle_restored_claim`. ST16 then marks the group that holds one, and recovery of a file with
  the empty mark is never CLEAN.

Files from before #2527 have no mark, and their rows decide as today.

## Text

The preflight text of the groups with subtask 22, other than the release route, says that subtask 22 also removes a medium and mapping that a
restored earlier file names, and that of `vmedia-repository` says that a boot order is written only
when the run's own file saved one. The guide
says that an interrupted delete, or one with an unknown end, leaves an unconfirmed repository and which rows of the copy show
it, that a boot order is restored only from its own file and holds back the boot test only there,
that the operator compares it with the present one first, and that saved files are moved aside
after the last recovery check. The arm's note on a pending repository gives that same order.
Recovery's unconfirmed text names both too.

## Verification

Tests cover: a stop at each delete and each confirming read, before and after the HMC acts, then
recovery and subtask 22 with a repository made later; the file on disk at the moment of each
delete; a copied boot order; both contradictory records in recovery and in subtask 22; and the
three rules of the issue's evidence item 4. For #2570 they cover, for the three deletes, a refused
delete and one that the HMC did but reported as failed, each with a read that shows a repository,
shows none, or fails, and a passed delete whose read fails, then recovery and subtask 22 with a repository made later. Each new test fails without its rule.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - a repository that someone made after an interrupted delete is not deleted by subtask 22, and
    recovery prints no delete command for it
  - a run writes no boot order that this version took from another run's file
- Accepted failure classes
  - those of the split design, except the interrupted delete of a file saved since this change
  - after a failed read the run does not delete its own repository when that is still there. The
    operator finds out who made it and removes it by hand (#2570)
  - a repository that someone makes between a delete that the HMC did and the read after it counts
    as still there, and the run claims it. So does the run's own, when the HMC finishes the delete only
    after that read. Nothing in the reply tells these apart
  - a read that passes with an empty reply counts as no repository, as in ST16. If the reply was
    wrong, the run's own repository stays and is not reported. The row of the failed delete remains
  - a file saved before #2570 can hold a claim after a delete with an unknown end. The file cannot
    show it, and the guide says to find out who made the repository first
  - a file saved before this change can hold a claim although its run stopped during a delete, or
    a boot order copied from another file. The file cannot show it. The guide says to find out who
    made the repository, and to compare the boot order, first
  - a killed process whose last save is older than its last step: the file can report a repository
    as unconfirmed that is gone or is the run's own, never as owned after a delete was sent
  - subtask 22 on the file that saved a boot order writes it, also over a later one: C3 asks for
    this. The message and the guide say to compare first
  - media names restored from another file: out of scope, and they carry the tag of a run
- Covered elsewhere
  - VIOS and partition that ST0 and ST1 record #2532; reruns #2343; replay #2344; hardware #2279

## Threat model

- Boundaries: none added. Saved results and HMC replies are read as before.
- Actors: the operator and the checkout are trusted. Saved results and replies can be wrong.
- Controls: the ownership rule in one function on each side, typed decoding, and quoted commands.
- Out of scope: an operator who edits evidence on purpose.
