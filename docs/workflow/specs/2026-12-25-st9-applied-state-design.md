# ST9 rereads the partition's state and separates its refusal tests

[Issue #2506](https://github.com/randomparity/hmcpctl/issues/2506) is the second part of
[#2390](https://github.com/randomparity/hmcpctl/issues/2390). The first part,
[the switch binding](2026-12-25-st9-switch-binding-design.md), stays as it is.

## Problem

ST9 checks once that the test partition is inactive with its resources applied. It then adds and
removes a client adapter without looking again. Its two refusal tests run inside that round trip:
the adapter is added only if a duplicate VLAN was refused, and removed only if the delete of an
unknown UUID was refused. A release check cannot leave them out.

## The round trip

`vlan_round_trip` creates the run's network, adds the client adapter, reads the partition's
state, removes the adapter, reads the state again, and removes the network. It sends no refusal
test, knows of none, and records its own evidence, so #2395 can call it as it is.

**State read.** The target check gets a second entry, `check_partition`, that uses its existing
rules on two fresh reads: the one `lssyscfg` row must have the partition's name and ID, state
`Not Activated` and `resource_config` `1`, and `hmc_get_lpar` must return the same UUID under the
same system, with no conflicting name, ID or state. With an approved target, `hmc_get_lpar` is
asked by UUID. A read that fails, or shows anything else, records a `network partition (<when>)`
failure row and stops ST9. The stop applies with and without an approved target.

**What a stop leaves.** ST9 writes nothing more to the partition after a failed state read. It
still removes its own network when nothing of the run can be using it, because that delete goes to
the system, not the partition, and leaving the network would only add residue:

| Stop | Adapter | Network |
|---|---|---|
| State read after the add fails | left, with a manual-recovery row | left, named in the same row |
| State read after the removal fails | already removed | removed, if a fresh read shows no adapter of the partition on its VLAN; otherwise left with a manual-recovery row |
| Adapter add refused, or the approved switch moved before it | none was added | the same rule |
| Adapter not proven, changed, or not confirmed removed | left, with a manual-recovery row | the same rule |

After any of these, no refusal test, storage exercise or label exercise runs. The adapter's two
evidence rows are recorded only after both state reads pass.

**Reason for the stop.** The `remaining round trips` SKIP row now gives the true reason when the
stop is not about a reversal: the switch moved, the add added nothing, or the partition's state.
Every stop with a manual-recovery row keeps today's text, "stopped after a reversal was not
confirmed". Recovery matches that text only for a stop in the label exercise, which always has
such a row, so its check does not change.

## The refusal tests

The network arm runs both after the round trip has been shown fully removed. If the round trip was
skipped, or its create did not succeed, one SKIP row says that the tests did not run.

- **Duplicate VLAN.** It takes its own baseline and creates its own network with the same request
  and name as the round trip's. It sends nothing if the baseline is unreadable or already uses the
  VLAN, and no duplicate unless its own network is shown as the only addition. It then sends the
  duplicate and removes what it can prove it added. A duplicate that is accepted fails the test and
  is removed with the first network. Any other change to the networks stops ST9 with a
  manual-recovery row and removes nothing. If the switch moved before the duplicate, the duplicate
  is not sent and the test's network is removed. The test's network is one more create and delete
  per run. It is needed because the round trip's network is gone, and keeping that one for the test
  would tie its cleanup to the test.
- **Unknown UUID.** It lists the partition's client adapters, sends the delete of a random UUID and
  lists them again. It sends no delete unless the first listing is readable, matches the partition
  and lacks that UUID. A reply other than the expected refusal, or a changed or unreadable second
  listing, fails the test and stops ST9 with a manual-recovery row. Nothing is recreated or
  deleted.

An unexpected result in the duplicate test that leaves no residue does not stop ST9, as today.

**Evidence.** The matrix allows one observation per tool name and subtask, so each test records
its assertion under its own name, `duplicate_vlan_test` and `unknown_uuid_test`. The operations,
scenarios and assertion names stay: `duplicate-vlan-refused` for `network.create_network` and
`unknown-uuid-refused` for `adapter.delete`. The matrix and its requirements do not change. The
round trip's records no longer fail with a refusal test, so a run in which only a test failed can
add positive history for the round trip. The test's own failed row stays in the matrix, and the
release window's check refuses it. A separate `hardware_matrix.py qualify` refuses a failed or
skipped row for an operation its plan requires, and one that names no operation. The duplicate
test's row names `network.create_network`, which no plan requires. Since #2542 `qualify` refuses
every matrix of the full `network` group, so such a run does not qualify a release either.

## Recovery

Recovery compares ST9's network rows with an exact order to prove the run's generated name, which
it uses to judge a skipped label exercise. A new file holds the round trip's rows first, then the
duplicate test's rows in the old order. When the round trip's part is there, recovery takes the
name from it alone, with the existing rules: it shows the one addition and its removal. The
duplicate test's rows are then not needed, but the file must hold that test's baseline or the row
that skips the tests. Without either, rows are missing and the name is not proven. A file without
that part is read by the old rule, unchanged. A missing, repeated, reordered or altered row in the
part that is read gives no proven name, as today.

## Rejected

- **Hooks or a flag in the round trip** to run the tests at their old places. The round trip would
  still know about them, and #2395 would have to choose.
- **Removing the adapter after a failed state read.** The partition may be running, or may be
  another one.
- **Leaving the network after a failed state read that follows the removal.** Nothing of the run
  uses it, and the operator would have to delete it by hand.

## Failure model

- **Actors and deployments:** the operator running the network arm against a shared HMC, and
  recovery reading files saved by this version or an earlier one.
- **At stake:** a partition that someone starts during the run; other partitions' networks and
  adapters; ST9's own objects left behind.
- **Accepted:**
  - The partition can change state after a read. The two new reads cover the Ethernet round trip
    only. The state is not read again before the unknown-UUID delete, or before the storage and
    label exercises, which rely on the check at the start as they do today.
  - `lssyscfg` takes the system by name, so `resource_config` can come from another system if the
    name moves to one whose partition has the same name and ID and is inactive. The UUID and
    REST state are still checked on the verified system when a target is set.
  - `hmc_get_lpar` may omit the name, ID or state, as the target check already allows.
  - A run on the normal arm creates and deletes one more network than before.
  - The unknown-UUID delete now runs when the run's adapter is gone, so the partition may have no
    client Ethernet adapter. No capture shows how the HMC refuses it then. Another reply fails the
    test and stops ST9. The hardware run (#2279) will show it.
  - Stops with a manual-recovery row where nothing was written, such as a contradictory baseline,
    keep the old text about a reversal.
- **Covered elsewhere:** switch binding (#2505), release dispatch (#2395), interrupted runs
  (#2394), storage slots (#2407), hardware runs (#2279).

## Threat model

- **Boundaries:** none added. The two reads use tools and commands ST9 already uses.
- **Actors:** the operator is trusted. The HMC authenticates but may send incomplete or
  contradictory replies, and other administrators can change the system during a run.
- **Controls:** the target check's rules on each reply before the next write.

## Success

Tests run ST9 through the registered tools against mocked HTTP that keeps state, and recovery on
the saved rows.

- C1: for each state read, each of a running partition, one without applied resources, another ID,
  another UUID and an unreadable reply gives the outcome in the table and no later write to the
  partition, both with the refusal tests and when the round trip is called alone.
- C2: the round trip called alone sends one create, one add and the two deletes, restores both
  inventories and records its evidence. In the normal arm, those deletes precede each refusal test.
  An accepted duplicate, a duplicate that fails but takes effect, an unknown delete that changes
  the adapters, and a refusal test whose own first step fails each give the outcome above.
- C3: the normal arm records the same operations, scenarios and assertions as before, all with
  distinct observation IDs that the unchanged matrix code accepts.
- C4: the saved-row checks prove the generated name on a clean file and refuse a damaged row in the
  part they read, in both orders.
