# An Ethernet-only network check for a release

[Issue #2541](https://github.com/randomparity/hmcpctl/issues/2541) and
[#2542](https://github.com/randomparity/hmcpctl/issues/2542) are the two parts of
[#2395](https://github.com/randomparity/hmcpctl/issues/2395). The first added the group. The
second makes the release window run it, as described under *Release window*.

## Problem and decision

The `network` group also changes storage adapters and port labels and runs two refusal tests, so
a release cannot check Ethernet alone. Add the group `network-core`, in the shape of the other
release routes: subtasks 2 and 9, `scripts/live_network.py --core`, the reserved result name
`test-results-network-core.json`, and a start only when no earlier output exists.
`vlan_round_trip` is called as it is. The `network` group does not change.

## Route

- Subtask 2 is unchanged. It only reads.
- Subtask 9 checks the partition, resolves the system and partition UUIDs and calls the round
  trip. It does not look for the VIOS that serves the partition, which only the other exercises
  use, and records no `refusal tests` row.
- The approved target is required. It must name the configured system and partition. Preflight and
  the runner refuse to start without it, before any contact with the HMC, and subtask 9 repeats
  the check before its first read. The existing target check still compares fresh reads with the
  target before the first write, and again lists the switches before each create.
- The run exits 1 for a skipped row as well as a failed one.
- Preflight names the approved VLAN and switch, the one client adapter, and what is not changed.

A clean run sends four writes: create the network, add the adapter, delete the adapter, delete
the network.

## Recovery

A `network-core` file names its test VLAN in the saved target, so recovery does not depend on the
run's rows to know where to look. For such a file it always lists the networks, and reports one on
that VLAN or with the run prefix for it. It compares the partition's client adapters with
the saved baseline. Without a baseline it requires that no client adapter is on that VLAN. It
reads no labels and no native adapter listing, unless the file holds rows of those steps.

Exit 2 follows, with the checks still run where the file allows, when the file

- has a group and subtasks that do not belong together. A `run` block with exactly subtasks 2 and
  9 and a missing or other group than `network` counts as this route;
- does not say whether the run completed, or finished without rows of both subtasks;
- has a row that does not name its subtask or step, or a row of a step the route leaves out;
- has no readable target for its own system and partition. Then the test VLAN that the run saved
  counts. A `network` file that lost its group is read this way too, with every adapter baseline
  it saved;
- saved a test VLAN other than the target's. Recovery names both, and looks at the target's;
- shows a write, but no saved client-adapter baseline.

**The `refusal tests` row.** For the `network` group, recovery now checks this row whether or not
label rows are saved. A file whose round trip passed or stopped must not have it. Where it is
present it must be there once and unaltered, in one of two places. Either it directly follows the
row that skipped the create, and there is no create reply. Or it directly follows the round trip's
two result rows, and the create reply, the create result and the delete result agree that the
create failed or had no effect and that nothing is left. It must be present when the create result
failed and rows other than a stop follow. Files from before #2506 never have it. They are
recognized by a duplicate VLAN call, or by an unmet duplicate assertion in the create result.

## Release window

A release plan still names the arm `network`, with its 2 witnesses. The plan keeps 45 operations,
46 pairs and 58 assertions. For that arm the window now runs `live_network.py --core`, with
preflight, recovery and evidence of `network-core` and `test-results-network-core.json`. The full
group stays selectable outside a window.

**Approval.** The window no longer refuses the target setting. It needs it, and names it when it is
missing. The authorization list for the arm holds the HMC host and account and the preflight lines, as
for other arms, and one more entry: the whole target as JSON, with its keys in a fixed order. The
authorization and its files are private. Three comparisons bind the run to that entry. Each builds
the entry from the parsed target and requires an equal one in the list, never a part of one:

- Before dispatch, the window reads the target from `.env` again and stops when it differs. The HMC
  connection is the one loaded at preparation; the target's HMC UUID identifies the HMC.
- After recovery, passed or not, the target in the retained results must be the approved one. If
  not, the window says so on the terminal without the values, and the attempt has no complete
  proof. This covers a change of `.env` after the dispatch check.
- The offline replay of an attempt makes the same comparison with the authorization that was granted.

**Evidence.** The filtered matrix holds no target value, so `hardware_matrix.py matrix` checks the
private file before it writes one. It refuses a `network-core` file unless

- subtask 2's saved reads pass the target check again, against the target in the same file;
- the saved test VLAN and switch are the target's, and no test network is left recorded;
- each subtask 2 listing either has its proof, or a row that says it is empty and holds an
  empty list. The switch listing cannot be empty.

A matrix for `network-core` must hold exactly the rows of a clean run, in order and all passed, and
its proofs with every assertion and the right cleanup. `qualify` refuses a matrix of the full
`network` group, and takes `network-core` as the arm `network`.

## Rejected

- **A digest of the target in the public matrix.** The names and small numbers in it can be guessed,
  and nothing that reads the matrix could compare it with an authorization.
- **Only the VLAN and switch in the authorization.** Another partition or HMC would then match.

- **A flag on the `network` group.** The same group name would then stand for two sets of writes in
  results, recovery and evidence.
- **Trusting the saved rows to say that nothing was written.** A lost row would then read as clean.

## Failure model

- **Actors and deployments:** the operator running the group or a release window against a shared
  HMC; recovery, the evidence check and the offline replay reading its files.
- **At stake:** networks and adapters of others; the run's own objects left behind and not reported;
  a release qualified by a run on a target that nobody approved, or by an incomplete run.
- **Accepted:**
  - A file that lost the row that skipped the tests after a skipped create is not reported. It looks
    like a file from before #2506, and nothing was written.
  - A finished `network-core` file that lost single rows can read as clean. The fresh check of the
    approved VLAN does not depend on them.
  - A file edited by hand to a consistent other group is read as that group.
  - Recovery finds a leftover label of an earlier full run only from that run's own file.
  - `hardware_matrix.py qualify`, used by hand, sees no authorization. It cannot tell which target
    was approved. The window and its replay do.
  - A results file edited by hand so that its target and all its reads agree passes the evidence
    check. It passes the window's comparison only if the edit kept the approved target. The window
    pins the file's digest once it has retained it.
  - A connection setting added to `.env` after preparation is not noticed, as for other arms.
  - A target written with other letter case in a UUID asks for a fresh authorization.
- **Covered elsewhere:** interrupted runs (#2394), finding the
  system by UUID in recovery (#2545), hardware runs (#2279).

## Threat model

- **Boundaries:** none added. The group uses a subset of the calls that `network` makes. Recovery and
  the evidence check read the saved target from the private results file, and the evidence check
  also the saved target reads.
- **Actors:** the operator is trusted but can change `.env` between approval and run. The HMC can
  send contradictory replies, and others can change the system during a run. A results file can be
  damaged.
- **Controls:** the target check before each create, and the strict target parser for the saved field,
  which must also agree with the test VLAN that the run saved. The window's three comparisons.
  Refusals of the evidence check name no private value.

## Success

- C1: through the registered tools and mocked HTTP, a run of both subtasks sends exactly the four
  writes above.
- C2: without a target, or with one for another system or partition, nothing is sent. With a reading
  that differs, no write is sent.
- C3: preflight names the approved VLAN and switch and denies the other changes. The runner takes
  only the reserved results name. Recovery exits 0 for a clean file, 1 for a network left on the
  approved VLAN or with the run prefix for it, and 2 for an interrupted file and for each kind of
  damage listed above. No message about a clean or interrupted file names a storage, label or
  refusal step.
- C4: one test for each damaged form of the row: subtask, note, data, count, position, and a create
  row that contradicts it.
- C5: the ST9 applied-state spec says that `hardware_matrix.py qualify` also refuses a failed or
  skipped row that names no operation. The guide promises the `refusal tests` row only for a round
  trip that started, and says that an earlier refusal has its own row.
- C6: the existing `network` and runner tests pass unchanged.

For the release window (#2542):

- W1: a window with the arm runs only `network-core`, and needs the target. The refusal is gone.
- W2: preflight, dispatch, retained files, replay and recovery name one group, one file and one
  target. A target changed before dispatch stops the arm. One changed after it, or in the replayed
  file, leaves no proof, also when its VLAN is a prefix of the approved one.
- W3: the evidence check refuses a substituted target, another VLAN or switch, a missing or extra row
  or proof, a skip, a listing falsely called empty, another cleanup, a test network left recorded, and
  absent files. `qualify` refuses the full group.
- W4: through the arm script and mocked HTTP, the window's command sends the four writes and nothing
  else, and the same script without `--core` also changes storage adapters and labels and runs the
  refusal tests.
- W5: the plan keeps its three counts.
