# Save the attached guest’s configuration once

## Purpose and scope

#2663 completes the disposable cycle after #2652. Replace the transition from
attachment to deletion with a mandatory fresh save, its verification and a new
snapshot. Keep the operation in the existing procedure and ControlClient. The
operator supplies the unused profile name. No second command or mode is needed.

## Global Constraints

Use Python >=3.11 and existing locked dependencies. Preserve exact names and wire UUID
spelling. Compare validated UUIDs with resource_uuid_key. Keep one standalone script
and two offline labs. No production changes, live execution, automatic replay or
release credit. Keep execution and #2643 on hold until #2652 and #2663 both land.

## Evidence and sequence

1. Require one `--fresh` value using the script’s exact name checks, profile name
   validation and a local maximum of 31 characters before connection. Require the
   facade’s supported console version before creation. Remember the console UUID
   and version tuple and compare both when submission and verification recheck it.
2. Preserve the approved baseline, creation receipt, caller stamp, default profile
   and attachment checks. After native and API agreement on the inactive guest and
   adapter, submit `save_current_partition_profile` once under the exclusive window.
   Use the original guest UUID and approved system. Require matching owner and
   target checks and only the original default on both pre-submit profile inventories.
   Refuse an existing name. Consume write authorization only for the expected path.
3. Retain the submission’s JobHandle. Pass its ID and supplied href to
   `wait_for_job` with the existing bounded schedule, then the same handle to
   `save_current_partition_profile` in verify mode. Require the retained binding,
   completed execution, zero code and verified configuration without diagnostics,
   mismatch or missing evidence. A timeout or unresolved reply stops the cycle.
4. Check the saved member on the verify feed and detail and again in the subsequent
   snapshot’s feed and detail. Require one fresh UUID distinct from the stable
   default. Match name, parent, setting, creation and type across reads. Require
   dedicated mode and the same sharing mode, minimum, desired and maximum CPU
   and memory as the approved guest. Reject contradictory or misplaced resource
   fields. Require one untagged Ethernet card matching slot, switch ID, port VLAN
   and MAC. Check supplied UUID, partition, slot limit and switch name. Require
   empty client SCSI inventories and identical guest and adapter observations on
   both current reads. Keep the default’s identity and selection, including its
   absolute HTTPS partition parent on the approved origin.
5. Repeat the native inventory, guest detail, profile and Ethernet controls.
   Require exactly the default and fresh names for this guest and the same
   uniquely matching adapter. Native reads corroborate identity and placement.
   The approved quantities and original guest and profile XML establish settings.
   Only then permit the existing final ownership, inactive power and deletion checks.
   Require absence at the original UUID and exact baseline restoration without
   leftover profiles or adapters. Print four safe operation results. Exit zero
   requires four passes and restored cleanup.

## Original responses

The public facade owns submission, waiting, verification and deletion. Its job
reader projects a selected resource and its profile comparison uses the detail.
Native names and later reads cannot recover a discarded feed error, altered link
or contradictory feed configuration. Inspect the original documents in the
existing request guard before projection. A separate reader would sample other
replies. Reuse the facade’s XML, job binding, result and resource checks and the
script’s URI, placement, identity and cleanup checks.

For the submission, each poll and the verify job read, check the full XML root,
including feed and entry elements and attributes. Reject error evidence, ambiguous
identity or status, misplaced claims, foreign targets and conflicting results.
Allow only forward or repeated NOT_STARTED, RUNNING and COMPLETED_OK states.
Completion needs matching operation, group, target and profile echoes and successful
results. Check each original link in its supported position and account for all
href, rel and link elements. Retain the attachment spelling rules. An Atom SELF
must identify the job both before normalization and on the requested route.
Allow a rotating UUID suffix, a matching entry nulljobs companion and a relative
LogicalPartition save request echo with absent or exact via relation. The companion
cannot choose the route. Match console links against the recorded console.

## Agreement before projection

Check each reply at the same guard, including the submission, each poll, the
verification job read and both saved profile feed/detail pairs. A later match
never repairs an earlier contradiction.

1. Transport. Check framing, approved route and status. Match any Atom type to
   the root, PowerVM media to the namespace and declared type to the actual
   resource. Generic XML without a type makes no claim about the kind. Stop on a
   conflicting header even with a successful job body.
2. Envelope. Require direct Atom declarations and match any category scheme and
   term to the resource namespace and kind. Require the kind on supplied category
   labels and empty category content. Check title, inline type and links
   before flattening. Reject a declaration of an error or different member,
   including one in the feed.
3. Fields. Check HMC diagnostics across the entire original XML, including
   attributes and surrounding elements. Require agreement on the request,
   observations, status and results above. Reject ReasonCode, Message, HTTPStatus
   and error evidence even beside a matching status or saved profile.

Treat each declaration and its value as one observation. Reject a nil
attribute, including on a surrounding element, even if text is present. Keep
absent and exact kind-only Atom titles where supported. A profile entry may
also use `LogicalPartitionProfile:<name>` only with its own exact ProfileName.
Compare the complete title without trimming, splitting the name or consulting
another entry. This includes the pre-submit default and both saved feed/detail
pairs. Refuse any other suffix, including on feeds or job entries. A title
suffix has no single meaning across resources. For example, system fixtures
use both names and machine identifiers. The standalone check can therefore
stop on valid but unsupported layouts. Keep this policy local to the script.

Limit XML type attributes to exact unqualified `type` on direct Atom titles
and entry content. For titles the envelope check accepts only text. For
content the entry reader checks generic XML or PowerVM media matching the
namespace and verifies a supplied kind against the enclosed resource. Do
not rely on a prefix or parse a second type vocabulary. Stop even on matching
type attributes elsewhere, including links, or on namespaced forms such as
`xsi:type`. Keep HTTP Content-Type checks separate.

Apply this rule to every original resource XML through restoration. Use the
existing read and receipt guard for inventory, creation and attachment and the
job inspection callback for submission, polls and verification. Retain separate
checks for session setup and teardown, quick JSON, native rows, empty write
acknowledgements and the final absence status. They supply no resource XML
for this decision.

Reuse the existing media, framing and XML helpers. Keep reporting booleans in
their observed locations. Job progress may contain NLSMessage, MessageKey and
UntranslatedMessage. These names do not declare an HMC Message field.
Preserve the first refusal on default name collision before the ownership stamp,
on inconsistent system identity including unsupported ManagedSystemUUID in
profiles, and on console or guest errors before any dependent operation.
After creation, require private cleanup on any such refusal and never delete.
Retain the same one-job sequence and operation output.

## Which observation establishes console support

At admission, before submitting and before verifying, inspect one complete
ManagementConsole feed with one entry. Match the UUID in the entry ID to any
supplied direct resource metadata AtomID. The feed ID identifies the collection.
Retain the existing route and link checks. Reject alternate and misplaced UUID
claims across the reply, including attributes or additional nested identities.

Require exactly one direct UOM VersionInfo. Accept only the three measured
fields Version, Release and ServicePackName, optional captured numeric
BuildLevel, Maintenance and Minor, and metadata. Require unique, unambiguous
scalar values with supported renderer attributes. Reject competing claims
anywhere in the response, including an entire extra tuple. Match a supplied
direct BaseVersion to the same version and release in V10R3 form. Match
any direct ManagementConsoleCurrentLevel to the same version, release
and service pack using the captured V10 R3 SP1060 / MF71703 format. The
suffix identifies a fix. It cannot supply the service pack. Keep the
existing profile minimum version gate. Compare the three measured fields
and entry UUID with admission before any dependent operation. The extra
fields never establish console eligibility.

Use the version fragment from the console capture with a distinct feed ID
as a positive control. The complete capture includes unrelated ManagedSystems
links that this procedure already refuses. Keep that limit. Mutate one reply
in both labs. Require no creation at admission and required cleanup without
deletion on the two subsequent refusals.

## Which replies may carry a job

Only the save submission, job polls and verification job read can supply job
evidence. Inspect the complete document before flattening. The job reader
accepts one Web or UOM Job or JobResponse, bare or in a single Atom entry,
possibly inside a feed. Accept the existing envelope fields needed for
identity, title, category, links, publication, author, inline content and
counts. Stop on unfamiliar fields including free-form summaries. Corroborate
any direct metadata AtomID against its own entry ID. Neither this ID nor a
rotating SELF suffix identifies the durable job.

Keep the resource in one namespace. Accept one direct job ID and status,
the existing matching UUID and URL bindings, request echoes and results.
Accept the supported renderer metadata, bounded progress structure and
optional timestamps. Require supplied nonzero start and completion times to
agree across replies, in order and consistent with status. A zero denotes
an event not yet reached. Treat progress as advisory, never authorization.
Refuse populated results before completion. Reject unfamiliar elements and
attributes, mixed text in containers and misplaced claims, including a guest
name or number even beside the correct UUID. A friendly name cannot select
the guest on a job response.

On every other XML resource observation refuse job elements and attributes
regardless of namespace and case, including status or result evidence on its
own. Share UUIDs, Atom and ordinary metadata with the resource owners.
Standalone Status and GroupName are unsupported here. Storage and SR-IOV
observations using those fields are outside this procedure.

## Failure model

Actors and deployments

- Approved operator on a prepared compatible lab under exclusive control.
- Offline tests with two synthetic HTTP and SSH environments.

Invariants and assets at stake

- Original inactive guest and stamp, switch, adapter, profiles, job and controls.
- Stop on contradictory evidence. Never resubmit. A lost save reply permits one
  bounded native sample, then requires private reconciliation. Interruption can
  prevent sampling. Retain cleanup required until absence and restoration are proven.

Accepted failure classes

- Unfamiliar layouts can stop a valid run. This costs a manual reconciliation.
- Changes concealed between samples are unobservable. Require exclusive access
  and stable visibility throughout recovery.

Covered elsewhere

- #2662 owns mixed-case configured DNS comparison. Preserve refusals here.
- The operator owns authorization, private records and unresolved recovery.
  #2279 owns qualification and #2643 the manual checklist.

## Threat model

The approved checkout and operator are trusted. The new local name crosses into a
profile request through admission and the existing facade serializer. Expanded
REST and native observations can disagree even on an approved endpoint. Retain
TLS, SSH, configuration isolation, response bounds and owner checks. Verify
original XML before projection and compare it with approved selectors, the
retained handle and independent native rows before deletion. Expose only scenario,
operation, tested commit when known, fixed outcome and cleanup. A compromised
controller fabricating consistent observations or another writer violating the
exclusive window lies outside this procedure’s trust assumptions.

## Validation

Drive the real facade and transport guard in both labs. Compare the exact sequence
on success. Change one observation at a time, including later polls and repeated
profile and current reads. Assert the first comparable conflict stops progress,
no subsequent mutation occurs and output reports the correct operation and cleanup.
Cover the name boundary, valid rotating links, rejected spellings, feed errors,
contradictory profile contents, unchanged controls sharing the guest MAC, lost
replies, interruption and incomplete restoration. Alter job status, terminal
return code, console version and profile evidence with nil declarations. Vary
a single title while holding the body fixed. Check actual native row consumption,
attachment and save separately when the native control disagrees. Change
one type declaration in each original XML reply, including the final inventory.
Check both supported typed positions and refuse alternate instance prefixes.
Insert a failed job at every non-job XML observation through restoration.
Insert a different guest into the reply to the save, each poll and verification.
Compare with a complete captured save response, metadata-only running progress
and the existing UOM controls. Check the earliest stop and cleanup in both labs.
