# ADR 0379: Guard VIOS volume-group membership changes and deletion

## Status

Accepted for [#2041](https://github.com/randomparity/hmcpctl/issues/2041).

## Context

The HMC supports changing the physical members of a VIOS volume group by posting its document
and deleting the group at its resource URL. The document shows virtual disks, repositories
and total and free capacity. It does not establish per-physical-volume allocation.
[ADR 0171](0171-virtual-disk-volume-group-read-modify-write.md) describes whole-group writes.

## Decision

Share the mutation guards between the direct client, CLI and MCP. Bind the requested VIOS,
volume group and disk names to verified resource and device identities. Reconcile advertised
storage-pool links with the group feed and each selected group member with VIOS physical inventory. Check the backing
identity, availability and visible consumers of a proposed disk before adding it. For each peer VIOS, check its group and mapping consumers even if its
physical inventory omits the requested device. Two false transport flags
cannot prove exclusive ownership, so check all candidates across the managed system. If a group contains VIOS
system storage, refuse the write. Check the selected members against rootvg by name and device ID.

Reduce and delete require an empty group, including exact free and total capacity equality.
Keep at least one member on reduction. For deletion, also require operator consent and
verify that the group's physical members do not back a mapping.

Post only the membership edits to the original ETagged group document, or delete the selected
group once. Verify membership and storage children or enumerate the surviving group UUIDs
after deletion. Report uncertain outcomes and require inspection before retry.

## Consequences

Callers must serialize writers to the VIOS and any shared disk across its VIOS paths because conditional writes do not reliably prevent
races on V10R3. Checks on visible VIOS paths cannot establish external SAN consumers.
Operators may need to migrate data before reducing a populated group. Offline fixture
verification covers the child issue. Hardware evidence and runner work belong to #2042.

## Considered alternatives

Separate guards in the CLI and MCP would leave direct Python callers without equivalent
protection. Delegating validation of allocated volumes to the VIOS would leave the client
unable to predict which data a reduction could destroy.

### Reconciling independent storage views

Tie the selected system, VIOS and group to one consistent identity through submission.
Check positive claims across the system feed, selected or peer VIOS, mapping projection
and group inventory for each mutation. Limit system-wide inspection to 64 VIOS entries,
refusing oversized observations before peer reads. Require a unique group owner for
advertised repositories before empty-group changes. Match advertised group backing
identifiers and stable reservation settings for retained disks. Edit and post the exact
typed XML element whose complete evidence admitted the write.
