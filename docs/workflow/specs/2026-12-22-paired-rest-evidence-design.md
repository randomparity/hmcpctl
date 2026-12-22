# ST9 paired REST ownership before comparison

[Issue #2405](https://github.com/randomparity/hmcpctl/issues/2405) covers
REST observations in the paired vSCSI and vFC exercises. Follow
[ADR 0495](../../adr/0495-paired-rest-evidence.md) at this private boundary.

## Global Constraints

Python >=3.11 with locked dependencies, offline pytest on macOS and Linux.
Preserve exact names, wire UUID spelling, the existing public and result
formats and ADR 0463's hardware group rules. No live run or release work.

## What survives the readers

The scoped system and partition tools return Atom entries. A scoped fleet
read returns entries plus unreadable systems. The XML reader retains one
entry UUID, resource kind, SELF link and resource. It strips text, preserves
some attributes, groups repeated children and can retain competing siblings
beside a child called text. A text projection alone loses that competition.
The adapter listing and add tools attach ADR 0374's paired identity to the
entry. Add also supplies a change location. ST9 currently discards the
projection and link when indexing by UUID.

## Checks and consumers

C1 and C2 move paired validation into the private network_rest module.
Validate before indexing. Keep raw observations available in the existing
result rows. Use the same checks on the following returned fields in the
arm and independent recovery.

- Require a single scalar of the reader's type. Accept a string leaf or
  its text and attribute map. Reject wrong types, blanks, repeated values,
  extra children and malformed metadata. Compare UUIDs with
  `resource_uuid_key`. Check supplied resource kind, resource UUID,
  Metadata/Atom/AtomID, partition UUID and typed SELF path against the
  entry and its parents. Validate supplied SystemName against the exact
  selected system, including on unselected rows. Check the full typed
  UOM path in AssociatedManagedSystem and ConnectingPartition, including
  a managed system parent when supplied. Links are references only.
- Require the system and partition probe identities. Retain the inactive
  state and selected name and number checks where supplied. Before the
  paired exercises, read system-scoped LPAR and VIOS inventories through
  the existing registered tools without filtering or limits. Require
  readable envelopes, distinct UUIDs, exact names and positive partition
  numbers. Check supplied partition types and associations. Resolve the
  client by name and confirm its REST identity. Keep VIOS rows by number
  to verify supplied peers, including unrelated valid peers.
- Check the complete adapter list before slot selection or claiming a
  missing slot. Require distinct adapter UUIDs and local slots. Check a
  supplied AdapterType independently of ResourceType. Require exactly
  one Client value on both kinds of read and creation replies. Check a
  supplied local partition number and parent link against the client.
  Validate the kind's remote partition ID and slot and the linked VIOS
  against one another and the REST inventory. Bound numeric text by the
  existing one to five ASCII digits. Keep valid empty lists and missing
  optional local ID, names, roles, links, metadata and remote evidence.
  A supplied vFC WWPN pair requires two distinct 16-hex tokens. Reconcile
  supplied projection numbers, UUID and ordered port pair with validated
  raw fields, preserving the reader's nulls for omitted values.
- Apply the same checks to paired creation and rereads before existing
  fixture proof, deletion or restoration. Creation still requires kind,
  UUID, local slot and matching remote number and slot. Use the readback
  spelling for deletion. Keep existing placement comparison with validated
  scalar values and UUID keys at collision, final comparison and
  recovery. Leave Ethernet processing unchanged.
- Reject conflicting probes before mutation and unreadable paired
  evidence before the next paired write. An invalid add or readback
  prevents deletion and stops further mutations. Preserve existing
  refusal and residue diagnostics. Revalidate supplied saved ownership
  rows and fresh REST reads before clearing paired recovery. Retain
  supplied probe, inventory, add and later listing rows even without
  a baseline in the private recovery input. Use the
  allowed system and scoped inventories for the current REST context.
  Report unreadable evidence and preserve independent mapping findings.

## Field placement and independent residue

At each position below check **all** recognized claims before reducing
values. Reject a known claim outside its listed positions, even when
another value agrees. This covers the immediate members and retained
attributes of the listed objects. Leave unrelated resource subtrees
alone. They can describe their own objects, such as a VIOS mapping.

- The scoped list envelope carries no owner claims. A returned entry
  carries UUID, optional uuid, ResourceType, link and Resource. A storage
  entry can also carry paired_identity. UUID, uuid and ResourceType on
  a resource must agree with the entry. SystemName, SystemUUID,
  ManagedSystemUUID and AssociatedManagedSystem may occur on either.
  A sparse read without a Resource object can combine both positions.
  Creation requires its own Resource object.
- Every resource can carry Metadata. Only Metadata can carry Atom, and
  only that Atom can carry AtomID. Keep an empty Atom valid. Check each
  supplied ID against its entry.
- PartitionName, PartitionID, PartitionType and PartitionState belong
  to LPAR and VIOS resources. Validate each supplied state as a single
  value, requiring inactivity only for the selected client. PartitionUUID
  identifies that partition on those resources. On either client adapter
  it must identify the scoped client, including with an attribute wrapper.
- AdapterUUID, AdapterType, LocalPartitionID, VirtualSlotNumber and
  ConnectingPartition belong to storage client adapters. Only vSCSI
  carries RemoteLogicalPartitionID and RemoteSlotNumber. Only vFC carries
  ConnectingPartitionID, ConnectingVirtualSlotNumber and WWPNs.
  PortVLANID belongs to Ethernet. Reject it on both storage kinds before
  the shared placement reader can convert it to text.
- Use the existing exact shapes for links, scalar wrappers and projections.
  Keep href inside a reference and text inside a scalar wrapper. Forbid
  competing values, including ownership names in attribute maps and
  projected fields outside paired_identity. Accept ordinary metadata.

Resolve saved and current owners separately from validation of saved
adapter rows. Unreadable common owners prevent dependent comparisons.
With readable owners, any bad saved add or later read keeps recovery
unreadable. Still compare every independently readable baseline with its
current listing. A bad baseline or current listing prevents comparison of
that kind alone. Carry all confirmed differences in StateUnreadable alongside
label and mapping findings. A difference alone never proves ownership.

## Failure model

- Actors and deployments — local operator running ST9 and read-only
  recovery against an HMC, offline test runners.
- Invariants and assets — protect existing clients, avoid deleting a
  foreign fixture and prevent false absence or restoration.
- Accepted failures — a conflicting successful add can require manual
  cleanup because deletion needs positive proof.
- Covered elsewhere — discarded XML and shared tool behavior belong to
  maintainers. Native parsing belongs to #2406, cross-source and temporal
  agreement to #2407, mapping parsing to #2392 and attempt history to #2394.

## Threat model

- Boundaries — existing HMC replies and local result documents enter
  ST9. The paired path reads two additional scoped inventories. No new
  entry point or widened permission.
- Actors — trust the authorized operator and configuration. Treat returned
  and saved resource fields as fallible.
- Controls — validate shapes, ownership and typed references before use.
  Keep added failure messages bounded to field or operation labels. Keep
  raw observations local and retain read-only recovery.
- Exclusions — an internally consistent dishonest HMC and forged custody
  are outside single-source validation. Custody belongs to #2347 and #2348.

## Proof

C3 uses registered tools over mocked HTTP and the offline arm and recovery.
Check valid wrapped and sparse controls, malformed entries before and after
the target, empty adapter feeds, UUID case, contradictory ports, owners and
projections, skipped adds, withheld deletion and refusal to clear recovery.
Check the placement table across roles and positions with sparse and
wrapped controls. Reproduce adapter PartitionUUID and direct AtomID
conflicts in both registered reads and adds. Reject scalar and repeated
PortVLANID in each of those paths. Exercise saved add and later
read failures alongside residue in each kind, including an unreadable
sibling baseline or current read.
