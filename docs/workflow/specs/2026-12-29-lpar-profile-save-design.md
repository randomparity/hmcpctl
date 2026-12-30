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
job identity or status, foreign targets and conflicting results.
Allow only forward or repeated NOT_STARTED, RUNNING and COMPLETED_OK states.
Completion needs matching operation, group, target and profile echoes and successful
results. Check each original link in its supported position and account for all
href, rel and link elements. Retain the attachment spelling rules. An Atom SELF
must identify the job both before normalization and on the requested route.
Allow a rotating UUID suffix, a matching entry nulljobs companion and a relative
LogicalPartition save request echo with absent or exact via relation. The companion
cannot choose the route. Match console links against the recorded console.

## Which observations matter

Use the console entry ID and direct VersionInfo fields Version, Release and
ServicePackName for eligibility and drift. Check a supplied AtomID. Require one
JobID and Status across the original job document. Match the original job ID
and guest UUID to their named fields and target links. Before projection,
check that the direct job identity, request and result fields across the
original document belong to this job. For placement, look for operation
and parameters under the request or directly on the job if the request
is absent. Completion still requires a JobRequestInstance. A displaced
request on the feed invalidates that poll even if a later job reports
success.

Read HMC diagnostics before selecting the job. A Web LogicalPartitionProfileUUID
is a job parameter alias recognized by the discovery reader. It cannot identify
the new profile in a saved row. Use the original entry ID, partition parent and
profile fields instead.

The operator needs evidence of a persisted configuration. Existing readers
handle general XML and metadata. This procedure adds no general title,
type or schema policy. It cannot infer a protocol claim from an arbitrary
lookalike field. For example, the service pack comes from ServicePackName.
The local 31-character admission limit is specific to this script.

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

- #2665 owns the console ManagedSystems links that stop the full recorded
  console response during admission.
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

Exercise the real facade and transport guard in both simulated labs. Model
the guest, adapter and profile states after writes. Verify the submitted
resources, unique writes, four public results and cleanup. Preserve independent
native rows and the original deletion route. A harmless extra read can observe
the same state. Keep general capability test guidance in tests/system/AGENTS.md.
Use tests/scripts/AGENTS.md to link to it and describe the standalone two-lab,
no-replay and recovery requirements.

Cover the name boundary, changed console, wrong owner, reused MAC, unsupported
job links and relations, feed error, wrong job or guest, nonzero return code,
timeout and the captured save. Test a contradictory saved feed while detail
agrees, and the converse. Exercise post-save native disagreement, lost writes,
interruption and incomplete restoration. A refusal before creation must make
no write. Uncertainty after creation blocks further writes and requires cleanup.
