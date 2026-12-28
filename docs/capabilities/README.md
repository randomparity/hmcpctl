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

The packaged `_operation_maturity.json` format 2 derives implementation and
first/last historical observations. `just capability-metadata` regenerates it and
`just tool-docs` regenerates the references. Operations with observations display
`hardware-verified` with the last date. Other operations display `never-on-hardware`.
The release field remains empty. No exact-tag qualification is recorded.

### Recording an observation

The former release runner and matrix importer are retired. The retained
[hardware history](hardware-history.md) covers reviewed sources only.
Read-only captures provide fixtures for offline tests. They do not add a hardware
observation or meet the [release requirements](../development.md#evidence-gate).

The catalog records no runtime eligibility. `existing-runtime-guards` neither grants
nor revokes admission: authorization, ownership, validation, capability, and safety
guards continue to control runtime behavior. Validate the catalog and its joins with
`just capability-inventory`.
