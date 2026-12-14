# Verify running guest resource changes in ST39

## Problem

Issue #2311 requires proof of live memory and shared processor changes.
The existing standalone SMS diagnostic remains useful for studying firmware
refusals. [ADR 0462](../../adr/0462-running-guest-dlpar-verification.md)
defines how the release route obtains runtime evidence.

## Global Constraints

Use Python 3.11 or later, existing locked dependencies and the named live scripts.
Keep CI and local checks offline. No public API change, hardware authorization,
guest provisioning, guest power, network changes, force, replay, tag or publication.

## Scope and architecture

Extend the existing lpar-config group, preflight, runner, recovery and matrix
consumers. No ownership transition is needed. Keep the two ST39 DLPAR observation
sites and the boot-order set site. The release window must require the new route.
With no options the standalone script still runs the scratch SMS diagnostic,
even if the supplementary settings name a guest.

### Admission

An operator supplies LIVE_TEST_DLPAR_FIXTURE in the supplementary file. Require
an absolute physical mode-0600 regular JSON file in a fresh operator-owned
mode-0700 directory outside Git. Bind that directory to one attempt. Use bounded,
strict parsing, exact keys and types, canonical UUIDs and finite quantities.
Bind the clean deployed commit and tree, effective HMC account, endpoint, agent
and trust settings (explicit REST port to exclude fallback), system name
and UUID, guest name, UUID and numeric ID,
explicit exclusive and disposable permissions, original and target values,
and exactly four authorized writes. The release window describes the exact
boundary and binds its digest in authorization. Pass the authorized digest
through the named preflight, wrapper and recovery. Refuse changed inputs.

A hardware preflight records a fresh private baseline. Configuration-only
inspection cannot produce it. Reuse ST61's snapshot checks, ownership guard
and independent CLI oracle for a single guest. Require same-system containment,
a positive matching ownership stamp, running AIX/Linux with active RMC, both
dynamic capabilities, dedicated memory, shared processors, disabled or suspended
profile sync, no operation in progress and no current, pending or runtime
quantity disagreement. Exclude protected guests and aliases of scratch and
other selected release targets. Require one aligned memory region and 0.10
additional units within guest bounds, virtual processors and free capacity.
Require a stable system inventory with no reserved scratch names.

### Original response identity

Install a private observer on the existing in-process MCP client path before
starting the server. Scope it to the guest UUID and this run. Check each original
detail document before reducing quantities and each Advanced ETag read and write
reply before extracting the resource. Require one typed partition entry, agreeing
UUIDs, name, numeric ID, type and any parent or SELF links. A matching SELF link
may be bare or carry exactly `group=Advanced`. Reject duplicate or missing
observations. A private witness on the existing ownership guard checks the
guest's native description between the detail and Advanced reads. Require
one matching ownership stamp on each document and that native read. No new
SSH request is needed. Exercise real FastMCP dispatch with offline transport
fixtures. Ordinary clients and the public signatures are unchanged.

### Effects

Exclusively reserve results.json beside the fixture before effects.
No other result basename may consume this preflight. Compare a new read with preflight
before scratch work. Keep the inactive cases, rename, optional dedicated work
and boot-order proof, skip SMS entirely and use inactive-only scratch teardown.
Require successful scratch assertions, cleanup and baseline comparison before
guest writes. A non-applicable optional dedicated probe supplies no core proof.

Recheck the candidate, binding, owner, guest identity, state, capability,
resource vector and capacity before each of four UUID-scoped ordinary MCP calls.
Change only desired memory, first to target then to original. Next change only
desired processor units, first to target then to original. Before each call,
durably checkpoint the intended target and prior state. Require an unambiguous
successful reply with matching UUID and profile sync context. A normal
profile-scope warning is allowed. Require fresh agreeing HMC and CLI runtime
reads. Compare the expected resource vector, including desired values, with
unrelated quantities unchanged. Record the readback before continuing. Refusal,
uncertain outcome, checkpoint failure or drift stops subsequent guest writes.
Leave the intent and baseline for manual reconciliation. No automatic retry.

### Recovery and qualification

Read-only recovery checks scratch absence and freshly compares the entire
original guest and system baseline against the preflight record, independent
of the arm's success report. A partial or ambiguous attempt remains unqualified
even after manual restoration. Validate the ordered four intent and observation
pairs against the authorized values, candidate, result and private baseline.
Reserve the recovery verdict before independent reads. A failed or interrupted
recovery permanently prevents a success receipt for that attempt. Subsequent
reads are diagnostic only. A complete first recovery earns a receipt binding the digest,
result and sidecar. A missing or invalid receipt cannot supply recovery proof.

Use the existing asserted ST39 recording sites for both resources. Add explicit
runtime increase and restoration assertions on the release route. Require
receipt validation before projecting activated proof and include the recovery
assertion in the filtered projection. Enforce the named ST39 IDs, arm, scenario,
passed cleanup and required assertions for inactive and activated changes and
the pending boot string in both plan validation and qualification. Preserve
exact-commit checks, negative outcomes and independent window baselines.
The public matrix contains no guest identity, private digest or raw records.

## Success

- A scripted authorized run performs the four guest writes in order only after
  scratch cleanup. Independent recovery sees both original quantities.
- Missing authority, ambiguous reads or a failed step prevent further guest
  effects. Operators can identify the last intended write from private state.
- The offline 45-operation route qualifies with complete proofs. A firmware
  success, refusal, skip, partial attempt or mismatched proof cannot replace them.

## Failure model

**Actors and deployments**

- A trusted operator and the named scripts in a clean exclusive candidate checkout.
- A managed system and HMC that can refuse a request or return incomplete observations.

**Invariants and assets at stake**

- Exact guest identity, ownership, bounded effects, private recovery information.
- Accurate candidate attribution, scratch cleanup and independent runtime evidence.

**Accepted failure classes**

- Delayed convergence can stop the attempt. The cost is manual reconciliation
  and fresh authorization, preferable to acting on ambiguous state.
- No atomic exclusion across HMC reads and writes. The operator holds exclusive
  control through recovery. Detected drift still stops the sequence.

**Covered elsewhere**

- The operator owns guest lifecycle, exclusivity and manual recovery.
- #2279 owns hardware validation and candidate selection. Release maintainers own publication.

## Threat model

- **New boundaries.** Private fixture, preflight, digest, checkpoint and receipt
  cross script invocations. Check custody, bounds, exact content, freshness and
  candidate binding. Reject existing outputs and use durable private files.
- **Widened boundaries.** The named ST39 runner can affect a second guest.
  Validate containment, ownership, capability, capacity and precise identity.
  Validate evidence before projecting only fixed public proof fields.
- **Actors.** Trust the operator, checkout and exclusive private directory.
  Treat stale configuration, malformed results and inconsistent HMC replies as
  untrusted. Report bounded failure reasons and retain operational details privately.
- **Out of scope.** A malicious operator who can replace the scripts, authorize
  another attempt or fabricate an entire matrix already controls the deployment.
  Transport trust remains with the configured client and operator.
