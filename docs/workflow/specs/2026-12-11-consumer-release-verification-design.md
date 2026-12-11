# Consumer-driven release verification design

## Problem

Issue #2259 replaces release currency bookkeeping with the fixed consumer core
contract in epic #2258. ADR 0454 records policy; installed tooling changes later.

## Scope

Create [ADR 0454](../../adr/0454-consumer-driven-release-verification.md), add
partial-supersession notices only to ADRs 0127 and 0212, and align Releasing in
`docs/development.md` and the release-window/evidence guidance in
`docs/live-testing.md`. The policy owner becomes ADR 0454; these two procedures
are its direct readers. No executable ownership or caller migration occurs.

Retain installed command descriptions as a labelled staged-cutover path until
#2262 replaces history, promotion and gates. Do not invent replacement commands.
#2263 owns default MCP listing and non-core CLI warnings; #2260/#2261 own the
facade; #2264/operator owns live execution, changelog and publication. No ADR index.

## Success

- ADR 0454 carries epic #2258's exact operation IDs and required network-boot
  coverage, three hardware states, append-only first/last history and core-code freeze.
- The tag SHA equals the clean tested candidate SHA. Later evidence/history
  commits never inherit qualification; a new candidate requires a newly authorized run.
- The two procedures preserve preflight, recovery, independent baselines,
  `record_verified` postconditions, authorization and filtered-matrix privacy.
- Readers can distinguish future policy from installed ADR 0212 commands and
  understand why their old gate cannot prove the exact-tag contract.
- Only the Status sections of merged ADRs 0127/0212 change; ADR numbering passes.

## Failure model

1. Actors and deployments
   - Maintainers reading repository documentation; operators planning authorized local windows.
   - Consumers reading release notes, matrices and installed hardware-history presentation.
2. Invariants and assets at stake
   - Exact tag-to-tested-SHA attribution, complete core coverage and honest staged-cutover guidance.
   - Existing authorization, cleanup, baseline and public-evidence safeguards.
3. Accepted failure classes
   - No automated proof of prose semantics: independent design/branch review supplies that check.
   - Installed old tooling persists during staging, explicitly labelled; no release qualification
     is inferred from it and #2264 remains dependent on implementation.
4. Covered elsewhere
   - History schema/writer/backfill/gate removal: #2262. MCP/CLI behavior: #2263.
   - Facade: #2260/#2261. Hardware runs, tags and release publication: #2264/operator.
   - Relative Markdown links and ADR filename/H1 uniqueness: existing doc-links/adr-numbering gates.

## Validation

Compare the ADR core IDs with the epic and operations catalog; walk two operator
paths: final run followed by external publication/history append, and a later
repository change requiring a new candidate. Inspect installed release-window,
evidence and inventory entry points to ground retained commands. Run
`just adr-numbering` and `just doc-links`, then repository-required final
`just verify` and `uv run --no-sync prek run --all-files`. No live hardware run.
