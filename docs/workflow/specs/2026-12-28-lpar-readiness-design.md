# Read-only LPAR readiness

## Problem

Before creating a disposable guest, an operator needs to know whether two independent
views agree on the selected system and whether the proposed name is free. #2653 stages
the read-only part of #2635 under #2630. A pass grants no authority to write.

## Scope

Use one standalone script in a prepared checkout and the existing named profile,
facade, UUID and SSH contracts. No caller migration or new library is needed.
A second script or a saved baseline would let a later write rely on stale evidence.
#2635 must repeat the checks before creation. It owns creation through recovery,
including direct profile parent DNS handling. #2652 owns attachment and fresh save.
Qualification stays on hold. This change grants no live access or release credit.

## Global Constraints

Python >=3.11 with the existing locked app environment. Keep Linux amd64 CI and
local macOS support. Compare names exactly and UUIDs with resource_uuid_key.
Use offline simulations only. No resource mutations, saved baseline or new dependencies.

## Success

- Before contact, require the approved read acknowledgement, exact profile and host,
  system name and UUID and proposed guest name. Reject overrides, a foreign facade,
  a dirty or unattributable checkout, implicit or invalid REST port, disabled TLS or
  SSH host-key verification and nonpositive or nonfinite HTTP or SSH timeouts.
- Match the system name and UUID through the API and native SSH inventory. Match
  complete (UUID, name) pairs separately for logical partitions and VIOS on this
  system. Reject omitted systems, duplicate identities, ambiguous names or IDs,
  invalid roles, wrong parents and an occupied name in either population.
- Require nonempty native profile and virtual Ethernet inventories as positive
  controls. Match each parent name and partition number to one native partition.
  Reject duplicate profile names or slots per parent, missing or malformed fields,
  invalid slot, MAC, VLAN or switch. These are native controls only.
- Exit zero only on agreement. Print one short scenario result with full commit
  (unavailable if attribution failed), outcome and cleanup=not-needed. Pair the
  procedure with two offline lab simulations covering success and failure.

## Failure model

- **Actors and deployments** — Approved operator in a trusted, stable checkout
  with a compatible, fully visible lab and existing guests, profiles and adapters.
- **Invariants and assets at stake** — Exact targets, private evidence, read-only
  resources and no success on incomplete, conflicting or interrupted reads.
- **Accepted failure classes** — Incompatible labs or ambiguous evidence can fail
  closed at the cost of one check. Sequential reads cannot detect later drift or
  a resource hidden from both views. The operator confirms stable, complete access.
- **Covered elsewhere** — The operator owns approvals and unresolved recovery.
  #2635 owns write-time revalidation. #2279 owns candidate qualification.

### Threat model

- **Added boundaries** — Operator arguments and environment, Git and profile
  selection, authenticated inventory responses and the public result. None widened.
- **Actors** — Trust the prepared host, installed code, approved profile and
  effective routes. Treat input mistakes and incomplete lab responses as possible.
- **Controls** — Reject conflicting selectors and routing overrides before login.
  Preserve existing TLS and known-host checks. Validate and shell-quote the system
  name, use fixed read commands, bound SSH output and validate row shapes and
  identities. Suppress raw diagnostics and report only the fixed result fields.
- **Outside scope** — A compromised workstation or dishonest HMC defeats both
  observations. The operator verifies effective SSH configuration before approval.
