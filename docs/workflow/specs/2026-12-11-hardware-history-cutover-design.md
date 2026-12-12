# Hardware history cutover

Scope: [#2267](https://github.com/randomparity/hmcpctl/issues/2267), frozen charter
[q2267-ba4aa4ed](https://github.com/randomparity/hmcpctl/issues/2267#issuecomment-7632254446).
Governing decisions: ADR 0454, ADR 0456 and the operator's approval of external
candidate-bound verification plans and filtered JSON matrices.

## Outcome and boundary

Switch the producer, history integration, installed projection, release runner and
offline consumers atomically (C1–C5). Preserve structural inventory and implementation
scope. #2266 owns historical schema/backfill; this change extends its generated-matrix
integration for new authorized observations. #2263 owns listing/warnings; #2260/#2261
own the facade; #2264/operator owns actual scenario selection, hardware and publication.
No live access, tag, publication, sibling workspace change or duplicate core catalog.

## Data and ownership

`maturity.json` moves to format 5: the existing root admission policy and operations
remain; each operation contains operation and implementation only. Missing/implemented
scope retains variant/parameter data, while legacy confirmation caches are removed.
Automated-test links remain in operations.json. Historical live evidence was already
backfilled by #2266; do not rewrite hardware history or its source snapshot.

Hardware history retains format 1 and its immutable source/event identity. Existing
legacy source validation remains. New generated-matrix provenance uses a public HTTPS
GitHub issue/PR/release artifact reference, SHA-256 of the filtered JSON and a closed
row event. A reviewed history append validates the supplied matrix, operation, original
SHA, timestamp and scenario before merging through #2266's merge_observations and
atomic_write. Replays are no-ops; conflicting identities refuse before writing.

New external matrix format 1 contains tested_commit, tree_clean, partial, group,
finished, observations and outcomes. Every observation contains operation, id, scenario,
observed_at, result, cleanup and assertions. Strings are closed tokens/timestamps;
no raw tool labels, host environment, result data or notes are copied. Success requires
nonempty held assertion IDs and successful/not-required cleanup. Failed/skipped rows
remain visible but cannot enter positive history. Outcomes retain registered operation
(or null), subtask and PASS/FAIL/SKIP from result rows, without raw labels. Duplicate coordinates, malformed
JSON, unknown fields, excessive input and invalid attribution refuse safely.
The matrix generator associates sidecars with actual result rows and source-declared
record_verified sites, but does not require a release-route registration. Inline CLI observations are independently checked against their existing CLI labels
and st35-bare-cec-cli scenario, retaining that distinct scenario rather than joining
them to the MCP sidecar. Unasserted outcomes supply no positive coverage. Qualification
accepts one matrix per selected arm, rejects repeated arms, and vetoes FAIL/SKIP for
a required operation even without an observation. Unmapped negative outcomes fail
closed for release qualification; unrelated mapped operations do not block it. Every reader also
requires each observation to have a filtered outcome with the recording subtask encoded in its
observation id, matching result status and operation; only the existing inline CLI scenario may use its unmapped null operation.
Unasserted outcomes remain valid. Missing or contradictory outcomes refuse append, qualification
and retained replay.

The external plan format 1 contains candidate, arms and requirements. A requirement
contains operation, scenario and assertions (nonempty required assertion tokens).
Its operation set equals the core table parsed from candidate ADR 0454; never pin a
count. Every core operation has at least one requirement. lpar.power_on additionally
requires the named `network-boot-started` asserted postcondition. The operator must
choose a scenario that actually establishes that condition. Unsupported current arms
or missing assertions fail qualification rather than obtaining invented evidence.
The plan is entirely included in candidate-bound window authorization, alongside
existing mutation boundaries and VIOS permission. The selected arms execute through
existing named scripts. scenario_definitions.json and its generator remain argument
inventory, unchanged; no new registry controls historical admission.

An offline qualifier consumes the plan and generated matrices, checks their exact SHA,
complete clean attribution, selected arm and all required scenario/assertion coverage.
A failed or skipped matching requirement blocks even if another row passed. It emits
an external candidate coverage document containing the complete validated plan and
filtered matrices. It makes no tag claim. After the operator creates the annotated tag,
an offline bind-release command takes that coverage, tag token and public matrix
reference. It checks the local annotated tag target equals the tested candidate and
writes a later reviewed `docs/capabilities/releases/vX.Y.Z.json` containing tag,
reference and complete coverage. This is generated exact-tag evidence, not a claims
route. Canonical JSON matrix digests bind its filtered inputs. Both inventory checking
and projection regeneration discover these optional files, revalidate their matrices,
read ADR0454 from the original tested Git object (not current HEAD), and verify the
annotated tag again. Missing candidate objects/tags refuse with a fetch remedy.
The first cutover has no new release-evidence file; historical packaged state remains.
The projection retains tag/SHA/reference/digests separately from historical provenance.
There is no empty committed release qualification initially and no claim for v0.3.0.

`capability_evidence.verification` owns projection from implementation records, #2266
history views and optional validated exact-tag evidence. Projection format 2 preserves
runtime_eligibility and operation/implementation/verification while replacing obsolete
reason with first/last historical observation lists and separate release evidence.
States are never-on-hardware, hardware-verified, or verified-at-vX.Y.Z. CLI and MCP
metadata include last attribution; human table/docs render `hardware-verified (last …)`.
Sparse defaults are never-on-hardware; guards/admission are untouched.

## Failure model

Actors/deployments: local maintainers running offline tooling, authorized operators
using named live arms from a clean candidate, and installed CLI/MCP consumers.
Assets/invariants: positive history remains immutable and attributable; release evidence
names the tested SHA; raw infrastructure values stay private; candidate source is
unchanged; failed recovery/baseline checks hold the window. Parse external input as
untrusted data, never executable commands. Fixed named arm scripts remain the execution
boundary. Preserve signal cleanup and bounded private child logs.
Accepted: offline validation cannot prove a human actually ran hardware or supplied
truthful approved scenario meaning; operator review remains required (ADR 0454/0456).
No concurrent hardware-history writers are supported; ordinary branch review serializes
committed appends. A failed atomic append leaves the original artifact intact.
Other owners: actual core hardware scenario gaps and tag publication are #2264/operator;
historical evidence gaps remain #2266. Offline tests cannot discharge those obligations.

## Success and validation

C1: generated attributable passing matrix rows append idempotently; conflicts and
legacy-as-exact-tag fail. C2: exact SHA and every plan requirement pass; bad/missing,
partial, dirty, failed, skipped and wrong-SHA fixtures fail. C3: package resource parser,
CLI JSON/table, MCP metadata, generated references and wheel checks agree on states and
separate provenance. C4: old modules, commands, catalog evidence and fixtures are gone;
structural inventory and implementation checks remain. C5: mocked phase tests preserve
exact authorization, preflight/recovery/baseline order, cancellation and candidate checks.
Run meaningful focused tests before each code commit; new/changed behavior tests first
fail against the old implementation, then pass. Mutate one attribution/coverage guard
and one consumer state guard to establish regression bite, then restore. Final one-owner
`just verify` and `uv run --no-sync prek run --all-files` precede push. Hosted CI covers
Python 3.11–3.15 amd64; local arm64 Python 3.11 does not establish those legs. No HMC run.
