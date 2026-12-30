# Caller requirements for SR-IOV writes

## Problem

[Issue #2672](https://github.com/randomparity/hmcpctl/issues/2672) concerns a caller that
approved a particular guest and saved port configuration. The guest can start before
assignment. A saved capacity of 2% can become 3% without changing the three port IDs.
The operation sees those changes before it writes, but its caller learns the result later.

## Design

The caller wraps one directly awaited facade call in a private context manager in
`operations/virtualization/pcie.py`. A frozen value holds the resolved system and partition
names, profile name, three port IDs and expected saved Ethernet field. This follows the
scoped ownership witness pattern while keeping the comparison inside the operations
that observe the data. An extra operation argument would require bypassing or changing
the facade. A callback would leave comparison policy to each caller.

The context binds the requirement to its asyncio task. Reset its token on exit, including
exceptions. A child task with an inherited requirement must refuse a write. A caller that
needs a separate task opens the scope there. The context grants no permission.

## Success

- C1. After normal assignment checks, require `Not Activated` even with active RMC.
  Compare the approved target and saved field with the existing observations, including
  an expected `none` when the caller approved an empty profile.
- C2. Removal already requires inactivity. After the single-port check, require the same
  target and exact saved field, including capacity. Compare the string returned by the
  existing profile reader, without parsing or normalizing it again.
- C3. Raise `ValueError` before dispatch on a failed extra check. Preserve existing
  refusals, no-ops, readback, partial errors and unguarded running assignments.
- C4. Exercise the facade with simulated external reads and writes. Verify refusals
  leave the write boundary untouched, matching writes reconcile and scope exit restores
  normal behavior.

## Global Constraints

Python 3.11 or newer, existing dependencies only. Keep names exact and use existing
SR-IOV mutation admission under [ADR 0056](../../adr/0056-evidence-bounded-sriov-logical-port-assignment.md).
Run offline with simulated external I/O.

## Failure model

- Actors and deployments — trusted in-process Python caller using one approved client
  and a directly awaited operation. Existing CLI, MCP and provisioning callers opt out.
- Invariants and assets at stake — avoid assigning to an observed running guest or
  clearing a changed saved record under the guard. Preserve unguarded behavior.
- Accepted failure classes — changes after observation remain possible because the HMC
  supplies no atomic comparison here. A no-op makes no write and proves no transition.
- Covered elsewhere — existing ownership and resource resolution bind identities.
  [#2637](https://github.com/randomparity/hmcpctl/issues/2637) owns exclusive access,
  independent observations and recovery. Hardware access and qualification are excluded.
