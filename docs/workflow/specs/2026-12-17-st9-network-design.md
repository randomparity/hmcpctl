# ST9 applied resources and network refusals

## Problem

In #2324 an inactive partition no longer had applied resources by ST9. The point
of transition is unknown. After manual application, two precise HMC refusals
were unrecognized. A generic server error or disappearance of an arbitrary
resource cannot establish the intended negative probe. Offline replay also
identified two older vSCSI and label refusal formats in the same classifier.

## Success

- Keep selection in the release window's ordered arm map. Schedule network
  directly after round2, before vmedia, sriov and dedicated, filtering to
  selected arms as today. Ordering reduces exposure but cannot prove eligibility.
- In the named network arm, extend the existing filtered CLI read before the
  first write. Require one row with the configured name, positive decimal
  partition ID, `Not Activated` and `resource_config` exactly `1`. Stop on
  unreadable or conflicting data. Keep both scoped REST UUID checks and the
  serving VIOS rule. Profile application remains an operator decision.
- Keep existing coded refusals except that HSCL3685 and HSCLC3A2 are reserved
  for the verified messages below. Only the duplicate VLAN PUT to the resolved
  system's VirtualNetwork collection may also match HTTP 500 REST019E with
  the observed introduction and one bracketed HSCL3685 sentence. Bind its
  exact VLAN and switch to this request. Match the selected switch name
  after removing one literal terminal `(Default)` inventory suffix. Ambiguous
  IDs or names, malformed switch data and additional text cannot qualify.
  Require the independent UUID, VLAN and name inventory to equal the baseline
  plus the run's single network both before and after this probe. Do not add
  an adapter after a failed probe. Preserve independent cleanup of proven
  run networks, including an unexpectedly accepted duplicate.
- Only the DELETE of the independently absent probe UUID under the resolved
  partition's ClientNetworkAdapter collection may also match the exact
  HTTP 404 REST000B invalid-URL sentence. Retain the unchanged identities and
  placements check before cleanup and the fresh fixture check before deletion.
  Stop for manual recovery on uncertainty. Keep the existing rule for removing
  run networks only when a fresh read proves the VLAN free after an adapter stop.
- Compare the full adapter listing again immediately before deletion. Require
  the network listing at cleanup to match the proven inventory, including the
  exact UUID, name and VLAN of each addition. An accepted duplicate can add
  only the exact second name with the `-dup` suffix. Replacement identities
  and unexpected suffixes require manual inspection, as does an unproven
  post-create delta even if a later listing looks clean.
- Accept HTTP 500 REST0126 only on the intentional vSCSI client collision
  PUT to the resolved partition. Match the single duplicate-adapter sentence
  and correction text for the requested occupied slot. Require the fresh
  client placements to corroborate that slot before the PUT. Keep the independent
  comparison of adapter placements. The vFC client cannot use this response.
- Accept HSCLC3A2 only for the duplicate vFC group label with the exact
  generated SSH command, exit status 1 and the full sentence naming that
  label. The label inventory must still agree after the probe.

## Global Constraints

Python 3.11+, existing dependencies and named arms. Offline verification only.
No product API, release qualification, profile application or recovery policy changes.

## Failure model

- **Actors and deployments** — Local authorized operator, HMC via existing
  MCP and SSH tools, offline scripted callers in tests.
- **Invariants and assets at stake** — Preserve partition resources, unrelated
  networks, adapter placements and group labels. No refusal credit without
  independent reads.
- **Accepted failure classes** — Unrecognized wording can require operator
  recovery. False negatives cost a rerun and avoid uncertain writes.
- **Covered elsewhere** — Operator owns profile and recovery decisions.
  #2279 owns fresh candidate authorization and hardware proof, #2258 release
  criteria and product scope, operator under #2264 tagging and publication.

## Threat model

- **Boundary inventory** — No new entry point. Existing filtered CLI output
  and switch inventory now inform eligibility and diagnostic validation.
  Four additional HMC messages cross the refusal boundary.
- **Actor model** — Trust operator selection and existing scoped tool routing.
  Device output can be malformed or stale and names may contain misleading text.
- **Control per boundary** — Retain quoting and filter encoding, validate the
  single row, and match whole non-denied ToolError messages on the exact tool,
  method, resource path, status and parameters. Reject ambiguous switch labels.
  Compare fresh independent listings. Keep existing private runner results and
  use synthetic transcripts in offline tests.
- **Explicitly out of scope** — A compromised HMC falsifying independent reads
  cannot be detected here. The operator controls the exclusive hardware window
  and mandatory recovery checks under #2279.
