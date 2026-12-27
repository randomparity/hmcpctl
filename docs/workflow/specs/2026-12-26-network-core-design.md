# An Ethernet-only network check for a release

[Issue #2541](https://github.com/randomparity/hmcpctl/issues/2541) is the first of two parts of
[#2395](https://github.com/randomparity/hmcpctl/issues/2395). The second,
[#2542](https://github.com/randomparity/hmcpctl/issues/2542), switches the release window to it.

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

## Rejected

- **A flag on the `network` group.** The same group name would then stand for two sets of writes in
  results, recovery and evidence.
- **Trusting the saved rows to say that nothing was written.** A lost row would then read as clean.

## Failure model

- **Actors and deployments:** the operator running the group against a shared HMC, and recovery
  reading its files.
- **At stake:** networks and adapters of others; the run's own objects left behind and not reported.
- **Accepted:**
  - A file that lost the row that skipped the tests after a skipped create is not reported. It looks
    like a file from before #2506, and nothing was written.
  - A finished `network-core` file that lost single rows can read as clean. The fresh check of the
    approved VLAN does not depend on them.
  - A file edited by hand to a consistent other group is read as that group.
  - Recovery finds a leftover label of an earlier full run only from that run's own file.
- **Covered elsewhere:** release dispatch and evidence (#2542), interrupted runs (#2394), finding the
  system by UUID in recovery (#2545), hardware runs (#2279).

## Threat model

- **Boundaries:** none added. The group uses a subset of the calls that `network` makes. Recovery
  reads one more field of the private results file, the saved target.
- **Actors:** the operator is trusted. The HMC can send contradictory replies, and others can change
  the system during a run. A results file can be damaged.
- **Controls:** the target check before each create, and the strict target parser for the saved field,
  which must also agree with the test VLAN that the run saved.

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
- C6: the existing `network`, runner and release-window tests pass unchanged.
