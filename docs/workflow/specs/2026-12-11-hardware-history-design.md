# Offline hardware history and legacy backfill

## Problem and authority

#2266, under #2262 and accepted ADR 0454, needs retained successful observations
before live writers or installed consumers switch. The operator approved typed
legacy evidence and the append-only design with a public metadata snapshot on
2026-12-11. [ADR 0456](../../adr/0456-hardware-history-provenance-and-backfill.md)
records the persisted contract. Exact-tag release qualification remains unchanged.

## Design

One offline script, `scripts/hardware_history.py`, owns validation, import and
first/last views. It imports no product/server modules. Existing maturity tooling,
live writers and packaged consumers retain their current owners until #2267.

`docs/capabilities/hardware-history.json` is format 1 with an `observations` array.
Each observation has `id`, `operation`, `observed_at`, `tested_commit`, `scenario`
and `provenance`. Provenance has `kind`, `reference`, `source_sha256`, `event`
and `limitations`, plus `recovery_reference` (null except the accepted ST4 run). Kinds are `generated-matrix`, `legacy-catalog`, `legacy-manual`.
References are canonical repository blob URLs or #2007 comment URLs, not arbitrary
URLs. Catalog digests hash the exact UTF-8 Git blob bytes. Comment digests hash only the
REST comment `body` string encoded as UTF-8, with no newline or whitespace
normalization and no API envelope. IDs hash the JSON array [reference, event]
(compact separators, UTF-8, SHA-256). Operation and evidence class are immutable
content under that identity. Operation IDs must exist in operations.json.
Catalog identifiers come only from the pinned blob; #2007 uses a finite reviewed
comment-to-kind/digest/scenario/required-limitations map and safe row coordinates
or bounded manual event identifiers. Shape-valid account/host slugs are rejected.

Dates preserve source precision: canonical UTC timestamps when recorded, otherwise
an ISO calendar date. Manual #2007 records use their documented run date, without
inventing an observation time from the comment's publication timestamp. First/last
views compare UTC instants where available. A date-only observation spans that UTC
day: retain it as a possible first/last alongside the earliest/latest exact instant
on that day. Equal instants retain ties. Sort returned records by date/timestamp and
identity for presentation, without claiming chronology inside an unknown time.

Backfill reads the immutable catalog at commit
`99fe229a34aee7bfea6bcdb9ff151e4664582c0d` through local Git, and a reviewed
`docs/capabilities/hardware-history-sources.json` metadata snapshot of #2007.
The snapshot retains only operation/date/commit/scenario/event, source URL/digest,
result classification and provenance limitations. The reviewed mappings distinguish
asserted generated rows from merely observed rows. Manual mappings retain only
operations actually described as successful; refusal checks do not become successes
for unrelated operations. The catalog is legacy evidence without a matrix reference.

Positive import requires known operation, valid date and full tested SHA, source
reference/digest, scenario, and a passed/asserted result. Catalog successes also
require assertions and passed/not-required cleanup. Generated #2007 ST4 observations
retain the run-specific manual recovery acceptance comment as `recovery_reference` and a required limitation; it
neither asserts automated CLEAN nor grants future recovery authority. Manual #2007
records remain manual. Evidence gaps are emitted separately to
`docs/capabilities/hardware-history-gaps.json`, including failed/unasserted rows and
missing generated matrices. Gaps have a separate minimal closed shape: source
provenance/event, nullable registered operation and reason, with the same stable ID.
No operation, date or commit is invented for a non-operation or insufficient row.
Malformed positive requests fail; explicitly insufficient evidence becomes a gap.
Classifications/content are checked across source rows, gaps and retained history
before splitting outputs. Failed/unasserted/insufficient evidence conflicting with
a retained positive fails closed; a derived missing-matrix annotation is compatible.

The default command validates history; `--views` prints derived JSON views;
`--backfill` computes validated candidates and appends unseen identities. Exact
reimports preserve bytes. Conflicting identities fail before writing. A single
maintainer owns a local import; no concurrent writer service is introduced. Writes
read and validate both current documents before either replacement. Each write
uses a same-directory temporary file and atomic replace, cleaning up its own
temporary file. A filesystem error between the two replacements may leave the
derived gaps stale; replay repairs it without changing retained positives. Existing
observations retain their order and values.
The gaps file is a derived backfill report, not an append-only observation ledger.

## Success and validation

- Retain sufficient catalog/#2007 successes with typed public provenance and explicit
  gaps; compare the checked-in artifacts with a fresh offline import in paired tests.
- Repeat imports preserve bytes; conflicts/malformed records produce a safe nonzero
  error and leave history untouched. Tests cover each validation class and write failure.
- Views are derived over retained observations, including empty history and tied dates.
- Reject unknown keys, source URL query/credentials, unknown operations, invalid SHA,
  duplicate JSON keys and malformed dates without echoing their values to diagnostics.
- Run focused pytest with `--no-cov`, a deliberate behavioral mutation, named static
  checks, then `just verify` and pinned prek before push. No hardware access is needed.

## Global Constraints

Python >=3.11; existing locked environment only; no new dependencies.
Darwin arm64 local and hosted CI amd64 Python 3.11–3.15 remain supported.
Use `uv run --no-sync`, `just setup`, and the repository's canonical guardrails.
No live writer, packaged consumer, facade, release, old gate retirement or Bunson change.

## Failure model

- Actors and deployments: trusted repository maintainers running the standalone offline
  script in a local Git checkout; CI validates checked-in artifacts and test fixtures.
- Invariants and assets: positive history attribution, append-only observation identity,
  repeatability, truthful evidence classes, safe public metadata and diagnostics.
- Accepted failure classes: a malicious maintainer can fabricate source mappings just as
  they can edit evidence; source truth is reviewed against cited public records. Offline
  validation is structural, not an authorization or release qualification service.
  Concurrent writers are unsupported: one maintainer owns the local import invocation.
  Missing historical matrices remain disclosed gaps, as explicitly operator-approved.
- Covered elsewhere: live writer/recovery and installed consumer cutover #2267;
  exact-tag windows/publication #2264/operator; MCP/CLI #2263; facade #2260/#2261.

## Threat model

- Added boundaries: local JSON history/snapshot and pinned Git blob enter the validator;
  validated metadata crosses to committed artifacts/stdout. No existing entry widens.
- Actor model: reviewed source metadata may be malformed or accidentally contain private
  fields. The local maintainer controls output paths and owns the checkout.
- Controls: exact schemas; operation membership; canonical fixed-origin references;
  identifier/date/hash grammars; duplicate-key rejection; no raw values in errors;
  positive/gap separation; validate and merge before atomic write. Subprocess uses fixed
  Git arguments, no shell and a child-only transport-denying environment. A missing
  promised blob in a partial clone fails without remote access; prepare it online first. Tests inject disclosure canaries through rejected fields.
- Out of scope: hostile filesystem races and malicious repository writers, because this
  is a single-maintainer offline import, not a privileged multiuser service. No network,
  raw live-run results, HMC identifiers, account names, locations or recovery actions enter.
