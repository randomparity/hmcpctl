# Guarded VIOS volume-group mutations

[Issue #2041](https://github.com/randomparity/hmcpctl/issues/2041) covers the public client,
CLI and MCP contract. [ADR 0379](../../adr/0379-volume-group-membership-and-delete-guards.md)
records the storage policy.

## Operations

The CLI commands `storage extend-vg`, `reduce-vg` and `delete-vg` and their MCP counterparts
resolve the authorized VIOS selector to one verified resource. The operation layer passes the
validated target to the shared client guard. Keep the originally authorized name and optional
system scope until a singleton typed VIOS detail confirms its UUID, exact partition name and
associated managed-system UUID. Direct UUID callers also require that singleton detail. Extend is a mutation.
Reduce and delete carry destructive tool effects. Delete additionally requires affirmative
boolean consent. Use the existing CLI confirmation and MCP target checks.

Reconcile any advertised VIOS StoragePools links with the scoped group feed. The complete
group listing must assign each physical name and unique device ID to one group. Match each
selected group member to its name and unique device ID in the VIOS physical inventory.
Reject overlap with rootvg even when the other group uses an alias. The storage client selects a unique group from a complete feed and compares its UUID, name,
physical members and storage children with the detail. It protects rootvg and VIOS system
storage before writing. Collection parsing accepts the grouping annotations on the captured
VIOS documents. Repeated identity containers, unresolved links, conflicting resource fields
or ambiguous backing identities refuse the request. The expected ViosStorage and ViosSCSIMapping group attributes are valid. An adapter-only row
or an identified empty optical target with no backing is valid. A populated row must reconcile
its backing name and target kind. A complete group may omit MediaRepositories, as the captured
empty group does. Require evidence for physical membership and VirtualDisks.

Extend requires distinct bounded names, an affirmative availability flag and no use by a group
or mapping. Transport flags describe the backing. They alone cannot exclude shared paths. Check every
candidate against the complete managed-system VIOS inventory by unique device ID. Refuse an
unverified transport classification or peer path. Compare eligible paths across the system and
verify the selected VIOS still pairs each requested name with its original device ID. Extend
retains the exact candidate name and ID for verification after the write.
Reduce requires an empty group, an identified member and at least one retained member.
Delete requires an empty group whose members do not back mappings. Empty means no virtual disks
or media repositories and free space equal to the positive group capacity.

The writer changes just the requested physical members in the ETagged group document. Readback
compares the exact expected membership and device identities and checks unrelated storage children.
After deletion, require a correctly scoped complete feed omitting the selected UUID and retaining
other known UUIDs. Validate reported self links against the requested path. An empty feed must
identify its collection, or independent scoped evidence must establish absence.
A pre-dispatch refusal identifies its failed check. HTTP 412 reports rejection. For any uncertain
write keep its original failure, compare one independent read to the same expected result as on
success, and report a changed member identity, storage child or missing survivor. If the read
fails, report that state is unverified. Direct the operator to inspect before retry.
No mutation is replayed to resolve uncertainty.

## Failure and threat model

The HMC and each managed-system inventory supply evidence to a caller authorized to mutate a
particular VIOS. Conflicting Atom and partition identities, contradictory mapping descriptions,
duplicate names, changing device IDs and incomplete collections can otherwise direct a write to
the wrong storage. Enforce consistency before transport, including on direct-client calls.
Allow up to 64 distinct PV names per extend and 256 characters per selector or disk name.
Check count before traversing the list, before any inventory I/O.
The HMC's lack of reliable conditional writes leaves a concurrent writer race. Operators must
serialize writes to this VIOS and requests that can claim the same shared device across VIOSes
from eligibility reads through readback. SAN use outside the managed system can be unobservable.
Refuse populated reductions because REST cannot establish per-disk allocation.

## Verification

Use unmodified captured documents for parsing and refusal controls. The captured PVs are all
unavailable and their IDs were redacted. For extend success make the requested disk free,
assign distinct test IDs, narrow the advertised group links to the modeled set, and supply
independent matching feed and readback observations. Change one identity, collection, flag, or association at a time and count writes.
Verify zero writes on refusals, one write on success and uncertainty, and independently read
the intended resource after mutation. Exercise CLI/MCP contracts and regenerate tool references.
Runner, recovery, hardware and other storage work retain the issue owners named in #2041.

## Corrected design for the approved review findings

Build the guarded operation around one selected system, VIOS and group. Resolve a system
name from summaries only after checking that a UUID has one name and that the requested
name has one UUID. Apply the same check to VIOS search and system inventory. Match the
VIOS wrapper, PartitionType (`Virtual IO Server`), Atom and partition UUID, exact name
and system on detail and grouped reads. Keep this verified evidence for the operation.
Ordinary public read operations retain their existing contracts.

For all three mutations, read the system VIOS collection once. Refuse more than 64
entries before issuing per-peer reads. This is an inspection budget, independent of the
disk count. Reconcile each VIOS's group links, group members and authoritative physical
paths by name and unique device ID. A member reported under two names or assigned to
different groups produces inconclusive ownership. Names have VIOS-local meaning.
Check every peer group's and mapping's device IDs even when the peer omits a matching
physical path. Use positive backing claims from the selected detail, system entry and
grouped mappings. Normalized SSP logical-unit mappings use the documented
`SharedStoragePoolLogicalUnitVirtualTargetDevice` target. Extend needs affirmative free
evidence on every matching path. Reduce and delete permit membership in the selected
group only and refuse other consumers or inconclusive ownership on another VIOS.

The VIOS-level media repository view omits a group reference in the capture. Account
for each advertised repository by matching its name and contents to exactly one group
in the reconciled group inventory before accepting an empty-group operation. Reject
unattributed or conflicting positive evidence. The group's own empty-media representation
may omit the collection. Preserve membership identity, advertised group serial and
device ID, and the existing members' stable reservation policy and algorithm. Compare
like fields across listing, detail, final write preparation and membership readback.
Retain observed presence as well as value. Disk size and free space may change with
membership. Reduce must still report equal capacity and free space after removal.

Parse the final HTTP response into one namespace-aware XML tree. Select exactly its
bare UOM VolumeGroup or its single direct Atom entry/content/UOM VolumeGroup, check
its identity and children, then edit and serialize that same element. Validate the
namespace on fields used as storage evidence before flattening. Accept captured UOM
metadata and grouping annotations. Resolve SELF links against the request URL, require
the same HTTPS authority with its effective port and the requested projection, and
reject fragments, unexpected query parameters and a partial collection. Accept the
captured duplicate-UUID VIOS SELF spelling only for that same identified resource.

Gate the raw extend list before generic traversal at both MCP dispatch routes, including
strict validation and nested gateway arguments. Existing authorization, audit and tool
visibility still apply. Parse CLI confirmation retries to verify one option per disk
in its original order. Use the existing terminal-safe usage-error renderer and document
each mutation's individual eligibility rules.

Use checked-in captures for real shapes and safe offline matched or conflicting controls.
Count transport writes. Cover each operation, selection and refusal boundary, the same
readback after success and uncertain submission, and both MCP ingress routes. A candidate
must pass the CLI terminal-output guard and the existing read contracts. No hardware
evidence is added by this change.

### Decisions from the fixture audit

* Local names belong to a VIOS UUID. Matching observations of the same pair on
  that VIOS corroborate it. Refuse inconsistent local aliases and group ownership.
  Different VIOSes may give one disk different names. Check every retained member and
  proposed addition against the peer inventories. Group members must be in use in
  local physical inventory, and their own availability flag must agree when present. On another VIOS the same ID must have a free
  matching path or be absent from a complete physical inventory, with no positive
  group or mapping use. All local observations advertising a secondary volume ID
  must agree for the same member. Matching VG names on two VIOSes cannot establish joint ownership.
* Preserve the matched selector/search row as evidence alongside detail, system feed
  and grouped mapping observations. The system feed must also identify a name-selected
  VIOS uniquely. A named system requires readable names and UUIDs throughout the
  complete HTTP quick summary. The VIOS must agree with any parent name supplied
  by the selector. A populated mapping needs a single named target of the expected
  kind. Within each VIOS, observations of an adapter and target pair must agree on
  backing type, name, owner and advertised identifiers. A physical mapping binds
  the backing PV name and
  device ID. For reduce/delete, a virtual disk must resolve to a unique group from
  its scoped VG association or its disk name and any advertised stable ID. A listed
  disk's own association must identify its containing group. The HMC omits rootvg
  logical volumes, so a mapping can establish their owner through an explicit
  association to the identified rootvg when other disk evidence agrees. Mounted
  optical media must resolve to the unique repository owner by media name and any
  advertised ID. A nonphysical claim that belongs to another group may coexist.
  Extend also resolves local child ownership. Children of the selected group must
  appear in the verified document being posted. An equivalent owner URI spelling
  identifies the same virtual disk owner during verification.
  A target-group or unattributed virtual disk or mounted medium prevents an empty-group
  decision. A well-formed SSP logical unit and a confirmed empty optical target do
  not establish a local VG consumer. A capture-derived positive destructive case with
  one empty group must model release of its unrelated virtual-disk mapping in every
  observing copy, or provide its identified owning neighbor.
* Establish at most one repository owner per VIOS across group entries first.
  Multiple groups claiming VMLibrary or disagreeing positive views refuse the write.
  Match repository name, advertised size and optical members by stable name and
  advertised media ID, independent of order and incidental XML metadata. An absent
  repository projection supplies no contradictory positive evidence. An identified
  empty library is still an occupied group child.
* Supported detail shapes are a qualified bare UOM resource, direct Atom entry or
  complete singleton Atom feed. The wholly unqualified V10R3 structural excerpt
  documents the write layout. The guarded writer requires a qualified bare resource
  or qualified Atom content body, including every storage field used for admission.
  A qualified bare positive derives from the actual REST capture. Select direct
  children at the envelope boundary. Preserve legitimate nested VG association links.
* Bind nonempty SELF, parent-system, group and storage ownership associations to the
  HTTPS origin of the actual response request, including its negotiated port.
  Accept rooted relative or matching absolute references, reject a differing XML base,
  and compare the stipulated relation, case-sensitive resource path and selector text,
  case-normalized UUIDs and exact requested query. A grouped mapping observation
  requires the one ViosSCSIMapping projection and its typed collection. Extra query
  fields and pagination projections cannot identify a complete feed. An empty feed
  identifies the exact scoped collection with a valid SELF link. First and last links
  must also identify the same page and a reported start index must be one. A delete
  readback retaining the group name or a stable backing identifier under a different
  UUID leaves the result unverified. Apply this same check to the initial group
  listing before any mutation. Compare the validated identity text across changes
  in schema annotations. Ownership href and rel are unqualified attributes
  checked before converting the XML to dictionary fields.
* Place the disk-list type, count and bounded name checks for visible direct and nested gateway extend calls at
  FastMCP call-tool middleware, before strict FunctionTool traversal. Use the same
  registered exposure set as dispatch. A direct call to the gateway handler also
  checks a visible extend argument list before JSON sizing. Unavailable tool names
  retain their existing response. Record the gateway's normal authorization decision
  once before refusing a nested call at this boundary. The bound applies to already
  decoded arguments.
  Exercise these paths with a composed strict and ordinary server. CLI validation
  uses terminal-safe usage errors, preserving exit code 2 and the Invalid value diagnostic.
* An explicit empty MediaRepositories collection is authoritative for that VIOS.
  When any group on that VIOS advertises a repository, an explicit empty observation
  conflicts with it and refuses reduce/delete. Omitting the collection from a
  projection carries no such assertion. Two explicit observations must agree.
* Bind each identifier to its direct qualified field at the expected level. In an
  Atom entry, require a direct Atom ID, one direct content element, and one direct
  qualified resource root. Any advertised Atom content media type must agree with
  the wrapped resource kind. Use the direct UOM partition type/UUID/name, metadata
  AtomID and parent association; nested slot partition types cannot identify the VIOS.
  Validate cardinality and shape before flattening. Required direct identity leaves
  and the Metadata/Atom/AtomID chain must each occur exactly once. A scalar has
  nonblank text and no children; validate its allowed schema attributes and reject
  identity-bearing attribute conflicts. Required associations have exactly one
  qualified element, one valid href and their stipulated relation; repeated or
  alternative identity-bearing attributes, nested values and contradictory evidence
  refuse the operation. Apply the same scalar rules to optional identifiers when present.

## Product integration after the guarded reader

#2052 consumes the byte-based inventory and final-document preparation from #2051.
Read the listing, detail, projected VIOS observations and postcondition independently.
Use the admitted resource element from the final GET as the membership POST body.
The direct client, the operation selectors, the CLI and MCP share the mutation guard.
The inspected group, member names and device IDs must match the intended target.

For every retained physical volume, compare the text of each advertised VolumeUniqueID,
ReservePolicy and ReservePolicyAlgorithm across its group and local VIOS observations.
An omitted optional field on a supplementary VIOS projection adds no evidence.
Every advertised value must agree with earlier observations for that disk. A
reservation field present on the original group child must still be present with
equal scalar text on the final group GET and independent post-write group GET.
An omission on the final GET prevents submission. An omission on readback leaves
the outcome unverified after one submission.

Collect mapping evidence separately for each VIOS. For each populated virtual-disk or
optical mapping with a known group, reconcile the resolved owner UUID under its
adapter/target identity with all previously resolved owners of that pair. This covers
a group link in one view and a backing-device identity in another. Equal observations
support one mutation. A conflicting owner or reservation requires refusal before
dispatch. The merged reader's scalar helpers define equality for annotated disk IDs
and ambiguous rootvg claims.

Offline transport tests vary group and VIOS observations independently and count
actual POST and DELETE requests. Parse the recorded membership POST bytes and compare
the retained member subtree, including both reservation values and non-ASCII text,
and unrelated storage children with the final GET. Only the requested membership
edit is allowed. Assert the subsequent independent GET separately. Exercise an eligible change and a refusal at the
direct-client, CLI and MCP boundaries. Include non-ASCII retained XML, unsupported
or malformed document encoding, annotated disk IDs, and a conflicting rootvg claim.
On an uncertain response, report the independent observation without replaying the
write. Live hardware and recovery remain assigned to #2042.
