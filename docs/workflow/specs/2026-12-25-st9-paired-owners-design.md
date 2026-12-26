# ST9 compares adapter owners and ports across its two listings

[Issue #2543](https://github.com/randomparity/hmcpctl/issues/2543) covers the vSCSI
and vFC steps of ST9. Recovery applies the same rule in
[#2544](https://github.com/randomparity/hmcpctl/issues/2544).

## Problem

ST9 lists a storage adapter over REST and over SSH. Each reader checks its own listing
([REST](../../adr/0495-paired-rest-evidence.md),
[native](2026-12-24-st9-native-slot-check-design.md)), but nothing compares the two. ST9 can
add or delete an adapter while the listings name different owners, slots or port pairs.

## The rule

`scripts/live_test/network_pairing.py` holds it. It takes the results of the two readers and
parses no listing. It keeps no arm state, so recovery can call it on saved or fresh results.

`compare(kind, owners, client, vios, rows, listed)` returns what the listings agree on, or
raises `Disagreement`, a `ValueError` that says what differs. `client` and `vios` are pairs of
native number and exact name.

- **Partitions.** The client number is the one in the REST owner inventory. The serving VIOS is
  in it too. Names and numbers in the native rows agree with the names of the client and of
  every VIOS in it. The REST reader has already checked each system name, UUID, client state,
  parent link and peer link that a reply holds against the same inventory.
- **Server slots.** A native server row that names the client is on a VIOS in the inventory. The
  slots assigned to the client on the serving VIOS are
  the ones ST9 can choose from, occupied or not. A slot open to any partition is not one of them.
- **Client slots.** The client's native client rows and its REST adapters occupy the same slots.
  At each slot, both name the same VIOS number and server slot. A REST adapter that omits either
  one, its `LocalPartitionID` or its `ConnectingPartition` link does not agree. The
  [captured replies](../../adr/0374-vfc-vscsi-client-adapter-reads-and-update-disposition.md)
  hold them for both kinds.
- **Ports, vFC only.** A complete native pair is two different WWPNs with a comma between them. It
  must be the REST pair at that slot, in either order and letter case. A single WWPN or no `wwpns`
  field is incomplete. It is kept and proves no pair, but a single WWPN must be one of the REST
  pair when there is one. Any other value is a disagreement. No port of the client's pairs may
  be in another adapter's complete pair, on any partition. A blank `wwpns` value on another
  partition's adapter counts as no ports, as it claims none. On the client's own adapter it is
  malformed, and so a disagreement.

The result maps each adapter's UUID key to its slot, server end and ports. It keeps the listed UUID
spelling for requests. It also holds the server slots with the client slot each one names.

`added(kind, before, after, created, server)` proves the run's own adapter from two results and
the creation reply, and returns its listed UUID:

- the reply's UUID is the one new adapter, and all others and all server slots are as before;
- the reply and the listings agree on its slot, server end and ports;
- its server end is the requested one;
- for vFC, both listings show its complete port pair.

## Where ST9 applies it

1. **Selection.** Each kind's two baseline listings are compared before a slot is chosen or a
   missing slot is reported. A disagreement is a `MANUAL RECOVERY REQUIRED` row, and ST9 stops
   with nothing created. An unreadable listing keeps its skip.

   This changes one outcome. When the serving VIOS had no slot for the client, a REST adapter
   that the native listing does not show gave the missing-slot skip, and a release could
   qualify with it. It is now a FAIL, and the run does not qualify. A client that both listings
   show still gives the skip when its server slot is absent or on another VIOS.
2. **Creation and readback.** After the add, ST9 reads REST and then the native listing, under the
   new label `after add`. It deletes the adapter only when both prove it. Otherwise the manual
   row gives the claimed UUID and the reason, and the adapter stays.
3. **Deletion.** After the delete, both listings must agree and equal the baseline result.
   Otherwise cleanup fails, and ST9 stops. The manual row says what differs.

The rule replaces `_server_slot`, `_can_report_missing_slot` and `_storage_fixture` in the arm.

### The new adapter in the native check

ST9 pairs its adapter with the lowest assigned server slot, which can already have a client. The
native check refuses two clients that name one closed server slot. `checked(rows, added=(name,
slot))` exempts that one client row from the check of the endpoint it names. All else still
applies, including a second server that names the new client slot. The exemption is given only for
the slot in the run's creation reply.

### Recovery

Recovery accepts the two new titles and gives the check the slot from the saved creation reply.
The arm saves the new vSCSI listing whole. Recovery does not use it to complete a listing that the
recorder cut, and reports it if it is itself cut. Exit codes for clean files stay as they are, before and after this change.

## Failure model

- **Actors and deployments:** the operator running the network arm on an inactive test partition
  against an HMC with a shared VIOS. Offline tests.
- **At stake:** adapters of other partitions, the test partition's own adapters, and the hardware
  evidence that qualifies a release.
- **Accepted:**
  - No capture shows the native listing between an add and its delete. The rule expects one new
    client row, with a complete pair for vFC, and an unchanged server row. ST9 reads each listing
    once and does not wait or retry. If the HMC answers otherwise or the listing lags, the adapter
    stays and the operator removes it. The manual row names the UUID in the creation reply and
    what differs. A listing that lags after the delete fails cleanup in the same way. #2466 owns this question and the others below that need a hardware run. The
    run itself is #2279.
  - No capture shows how the native listing treats a client adapter without a server adapter on an
    inactive, applied partition. The HMC accepts such an adapter (ADR 0374, ADR 0376), and the
    command reference says an unfiltered listing shows all resources of the type. The rule
    expects a row. If the HMC leaves it out, ST9 stops without a write and the run does not
    qualify, although nothing is wrong. A hardware run must settle this for both kinds (#2466).
  - The port values in the vFC capture are redacted, so it shows neither how many ports the HMC
    prints nor the comma. If the HMC prints a pair otherwise, ST9 stops. A hardware
    run must settle this (#2466). The order of the two WWPNs is not compared, as the values identify the pair.
  - The HMC chooses the new client slot. If it picks one that another server slot already names,
    the two contradict each other, so the adapter stays and the operator removes it. Whether
    it does so, and whether a REST reply ever omits a required field, are also on #2466.
  - A change between the last read and the write it allows is not seen before the write.
  - The names of other client partitions are compared only within the native listing.
  - The owner inventory is read once per run. A later change shows only if a native row or a REST
    link contradicts it.
- **Covered elsewhere:** recovery (#2544), mappings (#2392), interrupted runs (#2394), Ethernet
  (#2388, #2389, #2390).

## Threat model

- **Boundary:** HMC replies that ST9 already reads, with one more read of the same two kinds per
  round trip. No entry point, permission or persisted format is added.
- **Actor:** the HMC, trusted to authenticate but not to give consistent rows.
- **Control:** both readers' checks, then this rule, before each paired create and delete.
  The rule's own messages hold slot and partition numbers, not port values. A reader's message
  can quote a malformed field, so a manual row is private, like every results row.
- **Out of scope:** a hostile HMC whose two listings agree on a false state.

## Success

- S1 (C1, C5): one module holds the rule and both proofs. Requests use the listed spelling.
- S2 (C2, C3): each disagreement above stops ST9 before the add at the baseline, and before the
  delete after the add, for both kinds where it applies.
- S3 (C4): a real missing slot gives today's skip. A disagreement never does.
- S4 (C6): a clean round trip, reordered records and an interrupted add and delete run through the
  registered tools over mocked HTTP and scripted SSH.
- S5 (C7): clean files with and without the new rows give recovery exit 0.
