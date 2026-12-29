# Read an inactive control LPAR

## Purpose

#2657 extends [native readiness](2026-12-28-lpar-native-design.md) to compare
an approved control guest before #2635. The existing standalone script owns
the check. Requiring an unrelated free name would broaden read approval.
Keep the two paths distinct and reuse admission, inventory and reporting.
No production caller or interface changes.

## Global Constraints

Use Python >=3.11 and the locked app environment on macOS arm64 and Linux amd64.
Keep names exact and UUID spelling on requests. No live testing or release credit.

## Success

- Keep `--lpar` for an unused name. Alternatively require `--control-lpar` and
  `--control-uuid` together. Apply #2653 and #2654 system-wide checks to both.
- Bind the control to one native AIX/Linux row. Compare its UUID, name, positive
  decimal ID, inactive state, type, default profile and entire owner-stamped
  description with REST on the exact system. Require the configured agent
  (default hmcpctl). Match native profiles and Ethernet by verified name and ID.
- Validate original XML before projection. Reject duplicate, nested or otherwise
  conflicting identity fields. Require one matching profile in native inventory,
  REST feed and detail with matching guest parent. Require no guest virtual
  Ethernet rows and an empty client network adapter collection.
- Reject incomplete feeds, pagination and ambiguous metadata. When supplied,
  total equals observed entries, start is 1 and page capacity covers the count.
  Require evidence for the named parent and reject contradictory references.
- Keep the safe result and exits. The documented check grants no deletion
  authority and saves no proof. Exercise both XML regressions in both labs.

## Identity and containment

Use one projection for the Atom entries of each kind, whether listed or
returned as detail. Validate the original element before conversion.

- Bind exactly one managed-system detail. Compare supplied system names,
  UUIDs and parent links against that system. Refuse reported operations.
- Require the guest fields above in both listing and detail. For the
  profile, require name, parent, setting ID and creation identity. Compare
  supplied parent fields against the guest. If either reply supplies
  profile type, require the same unambiguous type in both.
- Resource roots belong immediately under Atom content. Reject embedded
  peer resources. Keep Atom entry IDs on the envelope, UOM AtomID and
  AtomCreated in resource Metadata/Atom, and identity fields directly
  under the corresponding resource.
  Refuse duplicates, attribute substitutes and conflicting text.
- Allow unrelated nested configuration such as processor pool IDs.
  Check network devices in both guest and saved profile. Compare identity
  only. The captured profile with nested configuration must still pass in
  both simulated labs. No processor or device configuration proof.

## Failure model

- **Actors and deployments** — Approved operator, clean checkout, stable and
  fully visible system. Offline tests simulate both labs.
- **Invariants and assets at stake** — Correct private identity, complete
  sampled evidence, read-only resources. Refuse uncertainty or interruption.
- **Accepted failure classes** — Sequential reads cannot prove later stability
  or detect consistently hidden resources. Unsupported reply shapes may fail
  closed because guessing would weaken attribution.
- **Covered elsewhere** — Operator owns approval and recovery. #2635 repeats
  the checks on its own guest. #2652 verifies attachment and fresh save.

### Threat model

- **Boundaries** — Add paired operator selectors. Widen authenticated REST and
  SSH reads to include guest detail, profiles and adapters. No new output sink.
- **Actors** — Trust the prepared host and reviewed routes. Validate operator
  input and external responses including data set by other administrators.
- **Controls** — Reuse explicit approval, override rejection, name and UUID
  checks, TLS and SSH verification, bounded responses and suppressed diagnostics.
  Use only validated IDs and quoted system names in fixed reads. Check origin,
  containment, scalar shape and agreement. Print only the safe result.
- **Outside scope** — A compromised host or consistently dishonest source
  violates the operator's preparation and visibility assumptions.
