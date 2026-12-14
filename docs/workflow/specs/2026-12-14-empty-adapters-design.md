# Empty adapter inventory on inactive partitions

## Problem

On an inactive partition with an applied configuration, the HMC can return HTTP 204
for a collection with no adapters. The first Ethernet add needs a trustworthy
baseline. Fresh-profile verification needs two independent current observations
of Ethernet and virtual SCSI, including when only one collection is empty.

## Global Constraints

Python >=3.11 with the locked dependencies. Keep public signatures, ownership checks,
job handling, saved MAC checks and one-shot writes unchanged. Verification for
[#2309](https://github.com/randomparity/hmcpctl/issues/2309) is offline.

## Proof and caller boundaries

Keep the existing Atom reader and per-kind checks for feeds. Only the Ethernet
baseline and the two current reads per kind in profile comparison may request
corroboration. A 204 after PUT remains insufficient to identify an adapter.

The private adapter proof helper handles one 204 at a time. Reject content,
pagination, partial or contradictory framing, warnings and ambiguous identity.
Require the authorized inactive target with a positive numeric ID and, during
comparison, an inactive current REST observation. Resolve its system UUID to a
matching name and complete machine type, model and serial (MTMS). Scope three
bounded commands to that quoted MTMS and the same partition ID.

1. Read one partition row with `lssyscfg`. Match name, ID, UUID, state
   `Not Activated` and `resource_config=1`.
2. Read `lshwres -r virtualio` for Ethernet at partition level or SCSI.
   Require the exact CLI no-results message, allowing a single line terminator.
3. Recheck the partition row. A check only before the query would miss a
   reassigned ID or a state change visible immediately afterward.

Reuse no proof across adapter kinds or comparison passes. A failed check blocks
the PUT or leaves verification unavailable. Preserve existing TLS handling.

## Failure model

- **Actors and deployments** — Python facade callers using an authenticated HMC
  and the existing coordinated writer window for profile saves.
- **Invariants and assets at stake** — a false empty inventory can authorize an
  incorrect write or falsely verify a profile. Preserve independent readback.
- **Accepted failure classes** — a transient change undone between samples or
  a change after the last sample cannot be excluded by separate reads. Missing
  CLI access or unfamiliar output can deny service to these two paths safely.
- **Covered elsewhere** — transport trust and timeouts belong to the client and
  SSH transport. Hardware validation belongs to #2279 and release to #2280.

## Threat model

- **Boundaries** — widen the interpretation of two REST collections. Add filtered
  CLI commands and interpretation of untrusted stdout and stderr.
- **Actors** — other operators may change configuration or names. Trust the
  authenticated HMC to report its own inventory truthfully.
- **Controls** — retain scoped REST identity checks. Validate MTMS components,
  quote the selector and interpolate only numeric IDs and fixed command fields.
  Use the caller's configuration, finite output limits including stderr and the
  existing timeout. Reject extra output, malformed rows and command failures.
  Proof diagnostics omit raw rows. Keep existing transport error handling.
- **Out of scope** — a compromised HMC can fabricate both channels. The existing
  ownership check governs the caller and no new permission is granted.

## Validation

Mock both channels. Exercise confirmed, mixed, repeated and contradictory reads,
identity drift on either side of the CLI query, partial responses, no PUT on
uncertainty, and strict post-add readback. Retain the facade regression suites.
