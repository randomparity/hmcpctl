# HMC reference capability ledger

This directory inventories the four IBM documentation snapshots named by issue
[#621](https://github.com/randomparity/hmcpctl/issues/621). It separates the
reference denominator from current implementation and verification maturity.

The artifacts use format version 1:

- `corpora.json` identifies the POWER10 and POWER11 command and REST snapshots,
  records archive and per-file hashes, classifies all 832 documents, and accounts
  for 14,311 structured source units. Source units cover command synopsis lines,
  option and attribute table rows, REST resources, methods and fields, and explicit
  version or capability statements.
- `rows.json` groups source units into 382 normalized command or REST capabilities.
  Each row preserves its POWER10/POWER11 presence. Coverage-child rows map to
  concrete children of epic #620. A missing page in either snapshot records only that delta;
  it does not claim that an HMC release lacks the capability.
- `operations.json` reconciles registered MCP operations to reference
  families or explains a repository-specific composite. It records the current
  handler signature, registered surface and relevant test paths. These links do
  not claim that a test passed or that hardware verification exists.

Run `just capability-inventory` for the offline structural and registry check.
The command succeeds when the ledger is internally sound even while coverage
children remain. Its second output line states whether implementation coverage is
complete; the initial ledger is deliberately incomplete until those children land.

To reproduce the source identity and source-unit extraction, provide the four
retained directories explicitly:

```text
uv run --no-sync python scripts/check_capability_inventory.py \
  --source commands-p10=<SOURCE_ROOT>/hmc-commands-p10 \
  --source commands-p11=<SOURCE_ROOT>/hmc-commands-p11 \
  --source rest-p10=<SOURCE_ROOT>/hmc-rest-api-p10 \
  --source rest-p11=<SOURCE_ROOT>/hmc-rest-api-p11
```

The validator checks only those named roots, rejects symlinks and unexpected files,
and compares file bytes and regenerated source units. The large third-party source
snapshots remain outside Git; their URLs, capture timestamps and hashes remain here.

`supported`, `coverage-child`, `proposed-exclusion`, `approved-exclusion` and `unknown`
are accounting states for this inventory; `approved-exclusion` extends the list in
[ADR 0125](../adr/0125-versioned-capability-ledger.md). They are separate from the
maturity and live-evidence contract owned by #622 and from runtime eligibility. A
proposed exclusion is not an approved exclusion, and either it or an unknown blocks a
complete-coverage claim.

An `approved-exclusion` row records a decision not to implement the operation. It
requires a non-empty `reason` and an integer `adr` naming exactly one
`docs/adr/NNNN-*.md` record whose `## Status` section opens with `Accepted` and does
not contain the word "superseded". A Proposed or missing record, or one whose Status
contains that word, fails validation; cite the Accepted successor instead. Supersession
recorded in other wording, or outside `## Status`, is not detected, so check the record
before citing it. A `proposed-exclusion` needs only a reason and an owner and still blocks
completeness. A valid approved exclusion does not, so "capability coverage: complete"
can include approved exclusions; both summary lines report how many there are.

The [existing-code baseline](baseline.md) reconciles the supported operation set and links
native procedures, prerequisites and remaining obligations. The inventory gate requires
a maturity record and nonempty automated-test links for each registered operation;
this does not claim complete reference coverage or native verification.

System-profile operations retain all five assigned rows and 152 source-unit bindings.
Their approved equivalent CLI routes do not establish the unresolved REST inventory,
delete or validation transports. Parent coverage-child accounting remains unchanged;
operation implementation and unevidenced maturity records do not close that accounting.

The [LPAR allocation map](lpar-allocation.md) records the approved whole-row transfers,
shared-family responsibility boundaries and twenty native #638 children. It preserves
the reference denominator without treating planning ownership as implemented coverage.

## Maturity and hardware evidence

`maturity.json` format 5 contains implementation state and implemented/missing scope
only. It carries no hardware observations, cached confirmations or release qualification.
Implementation and runtime eligibility remain separate: existing authorization, ownership,
validation and safety guards control admission.

[Hardware history](hardware-history.md) retains append-only successful observations with
original date, tested SHA, scenario and typed source provenance. First/last views preserve
uncertain date-only ties. Legacy catalog/manual sources remain distinct from generated
matrices and cannot qualify a release tag. Historical evidence never expires merely because
code or time changes, and it does not establish fitness at another SHA or environment.

The packaged `_operation_maturity.json` format 2 derives implementation plus first/last
history and separate exact-tag evidence. `just capability-metadata` regenerates it;
`just tool-docs` regenerates the references. `hmcpctl capabilities --json`, CLI tables,
MCP metadata and generated references expose these hardware states:

- `never-on-hardware`: no successful asserted observation is recorded.
- `hardware-verified` (displayed with its last date): historical observations only.
- `verified-at-vX.Y.Z`: separately validated generated core coverage at that tag's exact SHA.

A tagged package may contain earlier history: the external published release matrix is
its authoritative exact-tag evidence. A later reviewed commit may retain filtered coverage
and tag binding in `releases/vX.Y.Z.json` and regenerate its own packaged presentation.
Inventory checks revalidate the original candidate's ADR 0454 table, annotated tag target,
plan and matrices, never a later HEAD's core set. Missing Git objects/tags require fetching
them locally before checking. The initial cutover adds no release qualification record.

### Recording an observation

Follow [live testing](../live-testing.md) for explicit candidate-bound authorization,
preflight, asserted postconditions, independent recovery and before/after baselines.
Raw results and observation sidecars remain private and ignored. The runner still
requires clean attribution and validates environment/schema tokens for its sidecars;
no closure hash or registered release route is required.

After successful recovery and baseline comparison, from the tested candidate checkout:

```sh
uv run --no-sync python scripts/live_test_evidence.py test-results-round2.json
uv run --no-sync python scripts/hardware_matrix.py matrix test-results-round2.json \
  --output "$MATRIX_OUTPUT"
```

`MATRIX_OUTPUT` is a new file outside the checkout. Publish only the generated filtered
Markdown and JSON. The JSON has a closed field set with asserted operation/scenario rows
and filtered outcomes; it omits raw data, notes, labels, hostnames and accounts. It records
failed/skipped outcomes without turning them into positive history.

In a later ordinary reviewed branch, after publishing the filtered matrix, append its
successful observations using its public GitHub issue/PR comment or release asset reference:

```sh
uv run --no-sync python scripts/hardware_matrix.py append --matrix "$MATRIX_OUTPUT" \
  --reference "$MATRIX_REFERENCE"
just capability-metadata
just tool-docs
```

Stage the evidence and regenerated files, then run `just secrets`. Review new findings
against the public source IDs and digests; update only those reviewed baseline entries
and their exact count pins in `tests/test_ci_pipeline.py` as needed. Preserve the scanner's
scope and filters. Run the baseline tests and all-file prek hook before committing.

The append retains the original tested SHA and canonical JSON matrix digest, validates
attribution, and rejects conflicting source/event identities. Exact replays change no bytes.
It writes hardware history only; regeneration updates the presentation separately.
No command here authorizes a live run, publishes evidence, creates a tag or proves source truth.
See [release verification](../development.md#evidence-gate) for complete exact-candidate coverage.

Live scenarios remain hand-written; declared definitions (below) are not evidence.
`uv run --no-sync python scripts/scenario_gap_report.py` reports, offline, the operations
and rows no registered live scenario exercises, dispatches in scenario functions `SUBTASKS`
no longer reaches, tools or operations the registry no longer has, and dispatches whose
argument names the served input schema rejects. It exits 0; `--fail-on-dispatch` exits 1
on an unregistered, mismatched or unreadable dispatch. `just scenario-gap`
runs it with that flag as a `static` member, so a dispatch finding fails `just verify`.

Declared scenario definitions (ADR 0247) live in
`scripts/live_test/scenario_definitions.json`, validated by `scripts/live_test/definitions.py`:
one `st100-<operation slug>` definition per operation, its read-only or mutating class, and
arguments in which every target identity is a `{"target": "<kind>"}` placeholder. The report
checks each definition's arguments against the served schema (`definition-mismatch:`) and
counts defined operations; a definition never counts as exercised, and nothing runs one.
`just scenario-definitions` regenerates the registry from `operations.json` and the served
schemas (ADR 0249): an operation is defined only when every required argument is a target,
and a mutating one only when every other argument it declares is a target selector, the
connection argument or `ownership_override`. It prints every other operation as needing a
hand-written scenario; the suite fails when the committed registry is stale.

The catalog records no runtime eligibility. `existing-runtime-guards` neither grants
nor revokes admission: authorization, ownership, validation, capability, and safety
guards continue to control runtime behavior. Validate the catalog and its joins with
`just capability-inventory`.
