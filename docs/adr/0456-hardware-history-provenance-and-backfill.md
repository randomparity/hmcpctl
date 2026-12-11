# ADR 0456: Retain typed hardware history and attributable legacy backfill

## Status

Accepted (2026-12-11), issue #2266 under #2262. The operator approved legacy
sources for history and the append-only design with a public metadata snapshot.
Clarifies [ADR 0454](0454-consumer-driven-release-verification.md) only for legacy
history import; its exact-tag matrix and live safeguard requirements remain.

## Context

The catalog retains successful asserted observations with dates and tested SHAs,
but no matrix URL. #2007 has generated matrices and separately described manual
procedures. Discarding those sources loses attributable history; calling them all
matrices overstates the evidence.

## Decision

Retain successful observations in a format-1 append-only JSON array, validated by
an offline script. Operation/date/tested SHA/scenario and typed source provenance
are required. Keep `generated-matrix`, `legacy-catalog`, and `legacy-manual`
distinct, with source URL, source digest, event identity and explicit limitations.
A source/event identity is immutable (operation and evidence class are content): exact repeats do nothing and
conflicting content is rejected before writing. First/last views derive from the
record, retaining ties when source dates cannot establish a finer order.

Backfill the pinned catalog and a reviewed public metadata snapshot of #2007.
Failed, unasserted or insufficient observations do not enter positive history;
retain their gaps separately. Missing matrices remain gaps. #2007's accepted
[manual ST4 recovery acceptance](https://github.com/randomparity/hmcpctl/issues/2007#issuecomment-7016327030)
applies only to its recorded run and remains disclosed.
Neither legacy class qualifies an exact tag or authorizes a recovery exception.

## Consequences

Offline validation can establish structure and repeatability, while review checks
source truth. Import preserves old observations and publishes no operational text.
Live writers, packaged consumers and retirement remain #2267's work. The offline
format provides no release state and makes no claim about a later commit.

## Considered & rejected

- **Keep links without an offline snapshot.** judgment: repeatable offline validation
  needs the reviewed metadata when GitHub is unavailable.
- **Treat catalog/manual records as matrices.** verified: the catalog at
  `99fe229a34aee7bfea6bcdb9ff151e4664582c0d` has no matrix URL field; #2007's
  manual procedure comments explicitly distinguish themselves from generated results.
- **Replace observations with first/last values.** judgment: it discards intermediate
  history and makes conflicts and repeat imports harder to assess.
