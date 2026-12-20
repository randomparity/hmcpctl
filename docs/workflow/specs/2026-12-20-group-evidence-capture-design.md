# Evidence after each hardware group

## Global Constraints

Python 3.11 or later, existing dependencies, local macOS arm64 and hosted Linux amd64.
Keep the current procedure, exact clean candidate, full plan and handoffs under
[ADR 0463](../../adr/0463-release-evidence-reuse.md). No hardware work or release authority.

## Sequence

Apply [ADR 0465](../../adr/0465-group-evidence-capture.md) to #2347. The window runner
already owns child lifetime, independent recovery and qualification. Move its final
comparison and export loops into the serial arm loop. Keep the independent initial
system and VIOS snapshots as the reference throughout the window. Compare a fresh,
distinct after snapshot per group and system against that reference.

Record the validated authorization inputs and grant digest beside the frozen plan.
Link each attempt by group to that window, its original result path, private copies,
recovery log, handoff outcome and phase verdicts. Copy available results, observations
and ST39/46 receipts after recovery, including failed or partial originals. Leave
original files in place. Missing records, capture errors and unfinished phases provide
no proof. Reject missing required observations and changed originals before advancing.

After child termination, attempt independent recovery even on failure. Unsafe or
unknown recovery stops evidence processing after private retention. ST77 still runs
last and requires restoration before successful Running recovery and a separate
inactive acknowledgement before comparison. For a recovered group with records,
finish safe comparison and both filtered exports even on cancellation. Stop on
a failed phase. Use the original result path for both existing exporters.
Only successful, complete, uncancelled attempts can advance. Keep final clean-source
and full-plan qualification. Eligibility and selective execution remain separate.

## Failure model

- **Actors and deployments** — one operator with exclusive local custody and serial
  authorized children, or offline tests with simulated transport.
- **Invariants and assets at stake** — private originals, independent recovery and
  comparison, accurate outcomes, no new mutation or qualification after interruption.
- **Accepted failure classes** — abrupt host loss or unavailable storage can leave
  incomplete records. Missing proof blocks progress and requires investigation.
- **Covered elsewhere** — #2348 checks later eligibility and dependency drift.
  #2343 owns selection and tag binding. #2344 owns procedure activation.

## Threat model

- **Boundary inventory** — new private copies from local output files. Existing
  authorization and child output handling now retain provenance and group exports.
- **Actor model** — trust the checked-out programs and exclusive operator, treat device
  data, errors and stale or malformed local files as untrusted.
- **Controls** — use fixed group names, bounded regular files, exclusive creation and
  the existing private directory outside the checkout. Retain no replayable grant.
  Keep diagnostics out of filtered Markdown. Use the existing row filters and expose
  no raw document on the terminal. Fail closed on uncertain capture.
- **Out of scope** — a hostile operator replacing files concurrently can also replace
  the runner. Continuous custody and original path checks remain required.

## Offline validation

Drive the CLI with simulated hardware, then interrupt or fail a later group.
Check earlier copies, modes, filtered outputs and distinct comparisons. Inject
unsafe recovery, capture, comparison and export failures. Verify preserved failures,
handoff ordering and absence of qualification.
