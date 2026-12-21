# Round2 release checks

## Problem and decision

The full round2 integration exercise can leave an unrelated temporary volume behind
(#2322). For #2349 the [ADR 0463 group map](2026-12-20-release-evidence-reuse-design.md)
requires ten ST1 inventory witnesses, ST4 and ST10 description proof and two ST12
checks using an ST8 job. Use the approved storage-style core selection. Filtering
the report after a full run would retain the provisioning risk. Changing the default
would silently drop integration coverage.

## Global Constraints

Python >=3.11, existing dependencies, local Python 3.11 and hosted amd64 CI 3.11–3.15.
Use sanitized offline tests only. The clean commit, 45 operations, 46 pairs and 58
assertions stay fixed. The existing procedure governs and #2279 stays paused through
#2344. No hardware grant or new public API.

## Route and success

- Keep plan arm `round2`. The release window preflights `round2-core`, runs
  `live_round2.py --core` and recovers its own `test-results-round2-core.json`.
  Preflight names the system, scratch lifecycle and configured description round trip.
  Remove ST14 effects and its VLAN probe from this route. Keep VIOS baseline access.
- Runner owns ordered ST0, 1, 4, 8, 10, 12. Keep the ST0 independent snapshot,
  partition UUID, description, compatibility and serving VIOS. Omit the extra
  summary, MSP, adapter and CLI diagnostics. ST1 retains the feed comparison,
  system and partition lists and gets, VIOS, capacity, ownership, boot order, state
  and refcodes. ST4 requires text matching the ST0 text after stripping
  the CLI line terminator. Missing, malformed or conflicting reads stop before
  mutation. A matching empty string is valid. ST8 admits an absent scratch name and
  creates, powers and removes the scratch partition to obtain a job. Omit its
  unrelated modification. Do not power or remove on failed creation or uncertain
  identity. Verify scratch absence on the selected system after deletion.
- Core ST8 submits each power operation with `wait=False`. Require a fresh PowerOn
  submission and wait by submitted ID alone, never by SELF link. Read the scratch
  state by UUID and system and require an activated state. Submit immediate PowerOff
  and wait by its own distinct ID before deleting. Each wait requires a matching
  raw and normalized ID and successful status, without timeout or error. Hold
  uncertain effects for independent reconciliation before further mutation.
- ST10 requires a writable baseline and a distinct probe, then verifies change and
  restoration. Skip the other property probes and ST15's redundant writes. ST12
  gets and waits on the original PowerOn job. Reject missing identifiers, mismatches
  and failed reads. Require identity in the original job entry of each reply as
  well as its normalized ID. For both ST8 submissions and all ST8 and ST12 job replies,
  require a nonempty Resource.JobID. An Atom UUID or SELF link cannot stand in for
  the submitted identifier. Keep existing success and cleanup assertions.
- Default round2 retains diagnostics and ST14 with its own baseline and recovery.
  ST2 and ST3 remain with integration for adapter and storage discovery. Core safety
  depends on ST0, ST1 and scoped scratch admission, independent of those subtasks.
  A failed or interrupted attempt keeps private evidence for independent recovery.
  A premature stop marks the report partial and retains the complete selected list.
  A last-task failure remains fully dispatched. Both groups require their exact task list,
  target, system and VIOS comparison and original property readback. Partial or
  unreadable recovery cannot clear. Core requires explicit completion, even if
  independent comparison succeeds.
- Keep the existing matrix schema. Map only the core group to the round2 release
  arm, using the existing 14 witnesses. Check attribution, retained subtask order
  and passing proof. Independently check both submission and wait pairs, activation
  and ST12 agreement against saved rows before projection. Full integration cannot
  substitute. No change to selection of outstanding work or to the broader
  qualification and tag policy.

## Failure model

- Actors and deployments — operator in an exclusive, serial candidate checkout,
  local runner, HMC and VIOS, offline CI with sanitized doubles.
- Invariants and assets — approved targets, ownership, descriptions, temporary
  resources, real job identity, private evidence and exact candidate attribution.
- Accepted failure classes — hard kill can preclude result capture. Missing proof
  holds recovery under ADR 0463. In-process interruption preserves partial results.
- Covered elsewhere — attempt custody and eligibility #2347/#2348, selection and
  new authorization policy #2343, aggregate route #2354 and cutover #2344.

## Threat model

- Boundaries — add explicit named selection. Extend existing local preflight,
  runner and recovery inputs and result readers. No new remote endpoint.
- Actors — trust the exclusive operator and checkout. Treat arguments, saved
  results and hardware replies as fallible.
- Controls — parse exact options, require fresh ignored core outputs and no
  resumed artifacts, use the configured targets and existing ownership checks,
  validate job and property reads, compare original recovery scope independently.
  Use existing private diagnostics and filtered exports.
- Outside scope — malicious replacement by a trusted operator and concurrent
  hardware writers violate the runbook's custody assumption. #2343 owns approval
  redesign. This change conveys no authority to deploy or retry.
