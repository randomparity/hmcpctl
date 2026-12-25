# ST9's Ethernet writes stay on the approved switch

[Issue #2505](https://github.com/randomparity/hmcpctl/issues/2505) is the first part of
[#2390](https://github.com/randomparity/hmcpctl/issues/2390). The setting and the check before
the first write are in [the approved-target design](2026-12-24-st9-approved-target-design.md).

## Problem

ST9 checks the approved target once. After that it names the system and partition by name, sends
a switch ID that the create tool resolves again, and never reads back which switch a new network
is on. A name or switch ID that starts to mean something else moves the writes, and a network on
another switch passes.

## What changes with an approved target

**Addressing.** The Ethernet calls (the network and switch listings, the client-adapter listings,
and each network or adapter create and delete) name the system and partition by the UUIDs the
check verified, spelled as the HMC returned them. The registered tools already accept them, and
the adapter tools refuse a partition that is no longer on that system. The two refusal probes use
the same addresses.

**The switch.** The tools take only the numeric switch ID, and widening a public tool is out of
scope. So ST9 lists the switches again right before each write that sends the ID: the create, the
duplicate probe and the adapter add. The approved ID must still have the verified UUID. If not,
or if the listing cannot be read, ST9 records a `network target` failure row, does not send that
write and stops. It first removes the network it already proved is its own, under the removal rule
below: if that network now reports another switch ID, it stays with a manual-recovery row.

**Readings.** Each network row keeps its VLAN, name and switch, and each client adapter its
placement and switch. The switch is the pair of the row's switch ID and the UUID in its switch
link, read by the rule the target check uses for trunk adapters, now shared in `network_rest.py`.
A missing, unreadable or foreign-system link gives no pair, and the row then keeps the ID and link
as listed. That never counts as the verified switch. Existing objects may be like this; they only
have to stay the same from read to read, so a change in either value is still seen.

**Acceptance.** A new network is ST9's when it is the only addition, no earlier network changed,
and it has the run's VLAN, its generated name and the verified switch pair. A new adapter is
ST9's when it is the only addition in the listing of the verified partition, no earlier adapter
changed, its UUID is the one the add returned, and it has the run's VLAN and the verified switch
pair. If the add's reply or the row gives a partition number, it must be the partition's; if the
reply gives a switch link, it must be the verified one.

The partition is shown by the collection itself: the listing is requested under the partition's
UUID, and the client already refuses a row whose link names another owner. `LocalPartitionID` is
therefore checked when present and not required. No capture shows it on this resource, and
requiring it could leave ST9's own adapter behind on each run.

**Removal.** A delete still follows a fresh read that equals the accepted one, so a changed switch
link now also stops it. It sends the UUID as that read spelled it. Anything else stays, and
the `MANUAL RECOVERY REQUIRED` row says what to inspect, including the switch link, and names the
verified system and partition by UUID. After the
deletes, both inventories must equal the baseline, switches included.

## What stays the same

Without the setting, ST9's calls, rows and rules are today's. Row names, assertions and
their order do not change in either mode. The only new rows are the switch listings, which
recovery and the results matrix ignore; the `network target` failure row can now also follow a
write. Recovery reads the saved raw rows, so older files still work, and its two calls to
`_added_network` keep their meaning. The storage exercises (#2407) and the label exercises keep
their addresses.

Rejected: matching by VLAN and name and only reporting the switch, because the wrong network would
still be deleted; and adopting a new adapter after a lost reply, because an adapter has no name
that proves whose it is.

## Failure model

- **Actors and deployments:** the operator running the network arm against a shared HMC.
- **At stake:** other partitions' networks and adapters; ST9's own objects left behind.
- **Accepted:**
  - The switch can change between the last listing and the write. The window is one tool call, and
    the readback then refuses the network and leaves it for inspection.
  - An adapter add or duplicate network create that took effect but lost its reply, or a partition
    that moves after the network create, leaves ST9's objects in place, the first network
    included, with a manual-recovery row, as today.
  - If the HMC omits the switch link or ID on a new object, ST9 leaves it in place. The criterion
    asks for this.
  - A complete, consistent but false reading passes.
- **Covered elsewhere:** the partition's applied state after writes and separate refusal probes
  (#2506), release dispatch (#2395), storage slots (#2407), interrupted runs (#2394).

## Threat model

- **Boundaries:** none added. HMC replies already enter ST9; more of each reply is now checked.
- **Actors:** the operator is trusted. The HMC authenticates but may send incomplete or
  contradictory replies, and other administrators can change the system during a run.
- **Controls:** UUID addressing, the switch listing before each write, and the pair check on
  each listing. UUIDs come from replies the client validated before they reach a URL.

## Success

Tests run ST9 through the registered tools and the real client against mocked HTTP that keeps
state, with the setting present, and inspect the requests sent.

- C1: the create, duplicate, add and delete requests carry the verified system or partition UUID,
  the verified switch link or ID, and the approved VLAN. When the approved ID moves to another
  switch before one of the three writes that send it, that write is not sent. When a name moves
  to another system or partition, no write follows the name.
- C2: a new network or adapter with a missing link, another switch's link or ID, another VLAN, or
  a second addition beside it, is not accepted.
- C3: the delete URLs name only the accepted UUIDs in the listing's spelling. In each C2 case, and
  when the switch link changes before the delete, the object stays and a manual row is recorded.
- C4: after success both inventories equal the baseline. A failed delete, or an existing
  network or adapter that changed switch (one without a link included), is a failure.
- C5: the cases above cover success, conflicting creation evidence, a moved target, a partial add
  (the add fails but took effect) and a failed reversal. Recovery reads the resulting files.
- C6: the live-testing guide and the preflight design carry the three corrections.
- Without the setting, today's network-arm tests pass unchanged.
