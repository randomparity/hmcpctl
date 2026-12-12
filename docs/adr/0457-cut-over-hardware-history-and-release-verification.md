# ADR 0457: Cut over hardware history and release verification

## Status

Accepted (2026-12-11), issue #2267 under #2262. Implements ADR 0454 and consumes
ADR 0456. The operator approved the candidate-bound plan and filtered JSON matrix.

## Context

The candidate cannot contain evidence of its own future run. Closure snapshots and
promotion alter the tested SHA and do not establish exact-tag coverage. The existing
scenario-definition registry describes argument templates; it is not executed evidence
or a consumer coverage contract.

## Decision

Keep implementation scope in the structural maturity catalog. Derive historical
hardware presentation from append-only hardware history, retaining typed provenance.
A generated matrix is a separate filtered artifact, outside the candidate checkout.
Successful asserted rows may be appended later with their original SHA and matrix
reference/digest. Legacy sources remain historical and cannot qualify an exact tag.

Read the core operation set from the tested candidate's accepted ADR 0454 table.
An external operator-approved plan binds the candidate, selected existing named arms,
and required asserted scenarios. The authorization includes that complete plan.
Require network-boot coverage for power-on. Qualification requires every requirement
at the exact candidate SHA, with clean attribution, complete runs and successful
asserted postconditions. Missing, failed and skipped requirements hold qualification.
No source registration is an admission condition for an attributable history row.

The window retains preflight, recovery after attempted arms and independent baseline
comparison. It emits filtered JSON and Markdown without changing branches or candidate
files. Later reviewed history updates may project exact-tag states only from separately
retained generated exact-tag evidence; a tagged package need not contain its future matrix.
Remove closure hashing, registered claims, promotion and per-PR verification duties in
one change, including their fixtures and current operator instructions.

## Consequences

History is durable evidence of earlier work, not a promise at another SHA. Installed
metadata states only what its packaged evidence supports; the published exact-tag matrix
remains authoritative for the tag. Offline checks prove shape, attribution and coverage;
operator review establishes that the supplied authorization and hardware run are real.

## Considered & rejected

- **Keep legacy gates alongside history.** judgment: two evidence policies would give
  contradictory release outcomes and preserve the obsolete maintenance duty.
- **Load release matrices into installed commands at runtime.** judgment: it adds a new
  runtime input and state source where packaged historical presentation is sufficient.
- **Commit another core scenario catalog.** judgment: it duplicates the canonical ADR
  core and confuses generated argument templates with consumer verification requirements.
