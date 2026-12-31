# Prove one scratch disk round trip

## Problem and scope

An operator needs to know which disk changed and whether it is safe to release
the lab. The [project goal](../../../PROJECT_GOAL.md) calls for verifiable
effects. Under #2630 and #2638, a successful API submission alone leaves both
questions open. This check is independent of the release procedure.

Use Python 3.11 or later and the existing locked tools. Hosted checks run on
amd64 Linux with Python 3.11–3.15. Keep the check standalone. Use exact names,
compare UUIDs with resource_uuid_key and preserve wire spelling. No hardware
in CI or just, new dependencies, production changes or release credit.

## Evidence before each decision

Use a clean prepared checkout. The operator privately pins its commit, profile,
endpoint and ports, named system, VIOS, volume group and disposable inactive
client with their UUIDs. Reserve the disk name, capacity and virtual target
and exclude other writers across those resources until recovery ends. Start
with full visibility and no client vSCSI attachment.

The script calls four hmcpctl.api mutations. Keep protocol checks in product
readers. The script owns agreement across observations and adds no shared
interface. At each stage confirm the operating frame, running VIOS, inactive
guest and ownership, then compare direct HMC storage and adapter evidence.

1. Record group and disk identities, mappings and native adapter slots.
   Require a VIOS-wide fresh disk and target. Create once and bind the
   synchronous returned disk name, device ID and exact MiB to a fresh list
   and group detail. Require preservation of prior disks.
2. Map the new disk to the approved guest and target once. Check the backing
   seen by the facade. Require one added mapping with that backing, client
   link and paired slots. Compare REST client adapters and native HMC vSCSI
   inventories for both ends. Preserve unrelated mappings and slots.
3. Detach by the observed server adapter and target. Require the original
   mapping and adapter inventories, including absence on the client.
   A residual adapter stops deletion even if a filtered mapping list is empty.
4. Reconfirm the disk before deleting once. Require baseline storage, mappings
   and adapters afterwards.

Map and delete select by name. For example, a second device with the same name
in the facade's backing feed defeats a preflight-only check. Observe the
facade's repeated inputs with the same product readers. Bind each edit to the
observed version of its own resource using If-Match. A VIOS version says
nothing about a disk. No transaction spans the resources. Require exclusive
control, consistent reads and meaningful version changes on this lab.

### Removal confirmation

The storage facade can return the same result for a clean empty response
and a rejected acknowledgement. Before accepting either detach or delete,
run the product acknowledgement reader on the submitted response, including
an empty body. For example, an empty reply with a next page is incomplete.
Stop on rejection, jobs or disagreement with a supplied resource. Require
the independent reads even after a valid synchronous acknowledgement.
A failed check permits only bounded inspection.

## Failure model

- Actors and deployments
  - An approved operator on a prepared lab and offline tests with simulated I/O.
- Invariants and assets
  - Preserve other disks, mappings and adapters. Protect private identifiers.
  - Lost responses and uncertain cleanup must not authorize another submission.
- Accepted failure classes
  - An asynchronous result or sparse inventory can stop a compatible-looking
    check early. False refusals cost an inspection and protect unrelated data.
  - Process death can prevent output and readback. The private record and
    operator inspection cover recovery.
- Covered elsewhere
  - Product readers own protocol validation and authorization.
  - Operators own exclusivity, approval, private evidence and orphan repair.
    Qualification belongs to #2279.

## Threat model

- Added boundaries are local arguments and profile selection, lab replies and
  terminal output. No product entry point or permission changes.
- Trust the approved operator, checkout, profile file and HMC access controls.
  Treat overrides, mistaken selectors and partial or stale replies as unsafe.
- Reject conflicting environment settings before connecting. Require verified
  TLS and SSH, quoted native reads, checked identities, ordinary ownership
  authorization and bounded observations. Suppress diagnostics and log noise.
- Compromised endpoints, malicious local administrators and concurrent writers
  are outside the authorized deployment. Stop on observed drift.

## Success and validation

Report four short scenario lines with full tested commit, outcome and shared
cleanup status. Exit zero only for four verified operations and restoration.
On interruption or failure after submission, attempt one read-only reconciliation,
keep uncertain cleanup unresolved and return control without retry or repair.

Two synthetic labs exercise the real facade over simulated HTTP and SSH.
Check exact writes, preservation and readback. Change one consequential
observation at a time to show where a write must stop. Exercise lost replies,
interruptions and residual adapters. Review the private recovery instructions
against these cases without using a real profile or device.
