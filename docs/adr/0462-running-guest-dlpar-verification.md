# ADR 0462: Require running guest DLPAR evidence from ST39

## Status

Accepted on 2026-12-14 for #2311. Extends the evidence rules in
[ADR 0454](0454-consumer-driven-release-verification.md).

## Context

The ST39 scratch partition has no operating system. Its SMS diagnostic
can expose a firmware refusal but cannot demonstrate that a running guest
received memory or processor entitlement. The release needs both demonstrations
on its exact candidate, alongside the inactive and boot-order checks.

## Decision

Keep the standalone diagnostic. For release verification, bind one separate
disposable guest and an explicit four-write allowance to the authorized
candidate and an exclusive attempt. Complete inactive scratch work and
cleanup first. Require ordinary ownership and active RMC through the guest
sequence. Increase memory by one region and restore it. Then increase shared
entitlement by 0.10 units and restore it.

The ordinary tool result loses duplicate Atom identities during parsing.
Use a private observer for this guest on the original MCP read and write
documents and on independent reads. Require one consistent partition identity
before reducing any of these documents. Public tool signatures stay unchanged.

Persist intent before each request. Require agreement between fresh partition
and runtime reads at each step. Stop on uncertainty, even if a later read
shows the intended value. Recovery reads state independently and never writes
to the guest. Require its matching private receipt to project the activated
proofs. Require the inactive, activated and boot-order proofs for qualification.

## Consequences

The operator supplies and isolates the running guest, preserves private
records and handles uncertain changes manually. A clean release may require
a new attempt after a transient read failure. This record authorizes no live
work and claims no hardware result.

## Considered & rejected

- **Keep the SMS diagnostic as release proof.** verified: the
  [ST39 live gap](../workflow/specs/2026-10-06-lpar-config-contract-verification-design.md#live-gaps-durable-record)
  records the activated refusal and missing RMC prerequisite.
- **Add an independent arm.** judgment: splitting the evidence makes it
  harder to bind the scratch and guest results to one authorized attempt.
- **Automatically undo an uncertain write.** judgment: another write could
  conflict with a pending operation or change an unexpected baseline.
