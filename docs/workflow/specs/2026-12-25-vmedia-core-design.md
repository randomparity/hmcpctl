# Release media check: one upload and one blank medium

## Problem and decision

The release needs six media witnesses: upload, listing, mount, mapping, unmount and delete.
All six come from ST18 and ST19. The `vmedia` group also creates and deletes a repository,
powers the test partition for a boot test and restores its boot order, which the release does
not need (#2526, under [ADR 0463](../../adr/0463-release-evidence-reuse.md)).

Add the group `vmedia-core`, which dispatches subtasks 16, 18, 19 and 22 and needs a VIOS that
already has a media repository. The `vmedia` group keeps all its subtasks as an integration
test and can no longer qualify a release.

Two alternatives lose. Selecting 18 and 19 alone leaves nothing to confirm the targets, and a
failed step would leave the run's medium behind. New subtask numbers would change the identity
of the recorded evidence, which the release plan names by subtask.

## Route

| Subtask | `vmedia-core` | `vmedia` |
|---|---|---|
| 16 | confirms the VIOS and the partition, then finds the one existing repository by reading; refuses otherwise | also creates a repository when there is none |
| 18, 19 | unchanged | unchanged |
| 22 | only when a medium of the run is still recorded: unmounts it from the test partition and deletes it | also restores the boot order and deletes the run's repository |

- ST16 and ST22 test the group first and call a function of their own for this route. That
  function contains no repository write, boot-order write or power call. It shares the target
  checks, the repository reads and the media cleanup of the `vmedia` group.
- ST16 refuses with a FAIL row when the ISO file is absent, the test partition is protected, a
  target is not confirmed, a volume group cannot be read, or the number of repositories is not
  exactly one. It confirms the targets only after the repository's name and size read back.
  Without that confirmation ST18 and ST19 write nothing, and ST22 has nothing to remove.
- When every step passes, ST22 makes no call and records no row.
- The run exits 1 when any row is not PASS, a skipped one included.
- The runner accepts the group only with these subtasks and the reserved result name
  `test-results-vmedia-core.json`, and only when no earlier output exists. It restores nothing,
  so no medium, repository or partition of another run can be in its record.
- Preflight reports the group as not runnable for an absent ISO or a protected partition, by the
  same check as ST16.

The plan arm stays `vmedia`. The release window maps it to `vmedia-core` for preflight, dispatch,
recovery and evidence. Before, later arms in a window restored the VIOS, partition and volume
group that the `vmedia` file held. No arm of the release route reads them: ST0 and ST1 set them
again, and the SR-IOV, workflow, profile and netboot arms find their own targets.

## Evidence

The matrix admits a `vmedia-core` document only when both hold.

- Its outcomes are the route's rows in order, all PASS. Only the reads of ST16 may vary in
  number, with the count of VIOSs and volume groups. A row of ST22 means a step failed.
- Its observations are the nine of the route in order, each with its full assertion set. These
  include `refused-while-mounted` and `reupload-refused`. The baseline listing of an empty
  repository proves no entry, so that one observation may be absent, and then only when the file
  has the row that records the empty listing.

`qualify` maps `vmedia-core` to the `vmedia` arm and refuses a `vmedia` matrix by name.

## Recovery

Recovery makes its existing ST16-ST22 checks for the core file. Today it reads a damaged file as
clean when the damage hides the partition or the media names. It exits 2 instead for a file that
claims the route, by group or by subtasks, when:

- the group, or a row label, is a list or an object, or the rows are not a list;
- the group and the subtasks do not agree, or the completion marker is not true or false;
- the system name, partition name or ISO media name is missing, blank or not text;
- the record of the run's media is missing, or holds a name that this arm does not generate;
- the file claims a repository or a saved boot order, or has a row of another subtask or of a
  repository write. Recovery prints no command for a repository or a boot order of a core file;
- an upload or create row reports a failed cleanup without a readable name, and no medium of
  its kind is recorded. The runner's redaction can hide an ISO name in a FAIL row;
- the run finished, and subtask 16, 18 or 19 has no row.

A passing run records no medium, so an empty record alone cannot show damage. For a core file,
recovery therefore also looks for the name in the run's own ST18 upload and ST19 create proofs,
never for a name that only a media listing shows. A medium that is gone reads as clean, and one
that is still listed or mapped is reported.

A group that is a list or an object is refused for any file with a media subtask. A recorded
media list that is not a list gives exit 2 for every group, where recovery now ends with a
traceback. Recovery still runs every check the file allows. Other files of the `vmedia` group
keep their current result.

### Cleanup after a stopped run

The reserved name refuses the guide's `22 --results-file` command, and a new core run restores
nothing. The operator runs recovery on the core file, runs the unmount and delete commands it
prints, and runs recovery again on the same unchanged file. A partial file always exits 2, so
that one needs a report without a STRANDED or NOT READ line. Before a window,
before the operator arranges a repository, which recovery of an old `vmedia` file would call that
run's, and before the old file is moved aside, the guide asks for this check on the latest `vmedia-core`, `vmedia` and
`vmedia-media-change` file, the groups whose media have these generated names. When a run saved
no file, it asks for a listing of the repository, with the two name patterns to look for.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64 CI on 3.11 to 3.15. Offline tests with
sanitized doubles only. The 45 operations and the plan's requirements stay fixed. No packaged
code changes.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - the core route never writes a repository, a boot order or a power state
  - it unmounts and deletes only media whose name it generated and recorded before the write
  - a skipped, failed, repeated or missing core step never qualifies a release
  - damage listed under Recovery never makes a core file read as clean
- Accepted failure classes
  - a VIOS with no repository, or too little room for the ISO or the 1 GiB medium, cannot qualify
  - a killed process that saves no file leaves a medium the guide tells the operator to look for
  - a refusal before the VIOS is confirmed leaves a file without a VIOS, for which recovery exits
    2 although nothing was written
  - a failed run that then deleted an ISO whose name redaction hides: recovery exits 2 for its
    file, and the guide lets the operator record a look by hand instead
  - a finished file that lost single rows of a subtask but kept others
  - a file edited by hand to remove both the group and the subtasks: the runbook's custody rule
- Covered elsewhere
  - target checks: #2525
  - repository and boot tests, the open notes from #2525 and the repository claim fix: #2527
  - ST0 and ST1 recording the first listed VIOS: #2532
  - attempt custody: #2347, #2348; whole route: #2354; selective reruns: #2343; runbook: #2344

## Threat model

- Boundaries: one new named selection. No new endpoint, tool, command or credential use. ST18
  already serves the ISO on the configured address.
- Actors: the operator and checkout are trusted. Arguments, saved results and HMC replies can be
  wrong.
- Controls: exact group, subtask and result-name match; the generated-name and holder checks
  before any unmount or delete; strict sequence and marker checks in the matrix and recovery.
- Out of scope: a trusted operator replacing evidence on purpose, and other writers on the HMC
  during the window.
