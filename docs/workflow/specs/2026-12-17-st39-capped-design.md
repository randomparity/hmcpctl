# Corroborating a capped ST39 guest

## Scope

[ADR 0462](../../adr/0462-running-guest-dlpar-verification.md) requires fresh evidence of
runtime changes. In #2316 a shared guest reports literal `Unknown` for
runtime sharing. ST39 can verify the capped configuration and effective
entitlement independently. The native projection has no runtime sharing
mode, so this cannot demonstrate that the HMC reported runtime capping.

Keep the admission rule local to the existing running guest observer.
The common CPU quantity query lacks sharing, pool and weight evidence.
Extending it for unrelated callers would make them depend on these fields.

## Global Constraints

Python >=3.11, existing dependencies, offline tests. Preserve four guest
writes, authorization, ownership, containment, recovery and exact-candidate
release gates. No public API or privilege changes.

## Success

Accept only configured and current `capped`, runtime `Unknown`, with
shared flags, matching pools, absent REST weights and consistent resources.
Record `runtime_mode` as `Unknown` in the private policy for this case.
The explicit capped and uncapped rules still require three agreeing modes.
Compare the original policy at the same detail, edit and response checks.
A switch in either direction is drift.

Corroborate this case on each guest snapshot (preflight, before scratch,
before and after each guest edit, and read-only recovery) and during
membership validation inside each guarded edit against its journaled
before-state. Require one scoped processor row matching guest ID and name,
both shared processor modes, current and pending caps and pools, three
zero weights and the expected processor and entitlement quantities.
Abort on disagreement or missing evidence. Preserve independent runtime
readback and refusal of uncertain writes. Test through offline FastMCP
and the existing private fixtures.

## Failure model

- Actors and deployments — the operator runs ST39 with exclusive control.
- Invariants and assets — guest resources, intent order and release evidence.
- Accepted failures — unsupported projections stop the attempt safely.
- Covered elsewhere — hardware confirmation belongs to #2279.

## Threat model

- Boundaries — additional CLI projection, wider REST admission.
- Actors — trust the operator and authenticated destination, validate HMC data.
- Controls — quote the system, filter by validated numeric ID, bound SSH
  output to 65536 bytes and validate a strict CSV record against trusted
  stage expectations. Keep raw rows out of validation errors.
- Out of scope — compromised HMC and concurrent administrators violate the
  destination trust and exclusive control prerequisites. Reads are sequential.
