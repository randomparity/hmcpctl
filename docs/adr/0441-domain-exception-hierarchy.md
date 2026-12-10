# ADR 0441: Domain validation and operation errors

## Status

Accepted for [#2182](https://github.com/randomparity/hmcpctl/issues/2182).
Amends the exception types in ADRs 0170, 0173, 0174 and 0176, and clarifies
the concrete operation failure case in ADR 0333.

## Context

A library caller needs two catch points for common precondition refusals and
execution failures. Console state checks and capability refusals previously
used the same exception family as partially applied changes.

## Decision

Define `HMCValidationError(ValueError)` and `HMCOperationError(HMCError)` in
`hmcpctl.errors`. The concrete exceptions named in #2182 keep their import
paths and structured data. Console lifecycle refusals use the validation base.

The logical engine renders its curated `OperationFailed` advice before
applying ADR 0333's type/status rendering to other HMC errors. Only the
operation body can determine whether a failed submission has known effects.

## Consequences

Consumers can catch either base, or catch individual leaves for their recovery
data. Consumers catching `RuntimeError` for capability, partial or console
failures must update their catches before upgrading. Existing status records
retain the warnings written by the version that produced them. BuildFailed and
PcieAssignmentPartialError now take the inherited HMC error constructor.

## Considered & rejected

- Keep independent roots. **judgment:** this would require each consumer to
  reproduce the grouping specified by #2182.
- Retain `RuntimeError` through multiple inheritance. **judgment:** preserving
  that catch would obscure the distinction between a refused and a partial change.
