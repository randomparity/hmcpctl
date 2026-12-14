# Installation and power through the Python facade

## Problem and scope

Issue #2275 implements the eight installation and power rows of the
[accepted contract](2026-12-11-core-facade-contract-design.md) under #2261.
A caller installing one partition needs to distinguish acknowledgement, a job it can wait
for and verified removal. Losing those distinctions can strand an image or repeat a restart.

## Global Constraints

Python >=3.11, existing locked dependencies, CI Linux amd64 on 3.11–3.15.
Keep the six connection exports, 32 existing operations and their contracts.
Add only the eight #2275 rows and their reachable types and errors.
Use the caller's client sequentially. Preserve existing MCP, CLI and workflow behavior.
Exercise mocked transports only. No hardware or release actions.

## Design

Extend private adapters behind `hmcpctl.api`. The domain keeps policy and wire builders.
Direct re-exports would expose wait parameters and discard some storage receipts.
Changing the existing entry points would also change unrelated consumer behavior.
No ownership transfer or caller migration is needed. The accepted contract governs
the public choices, including its error families and reconciliation rules.

- **Media.** Delegate ISO upload to the bounded download, hash, web File cleanup and
  visibility path. Preserve failed-cleanup notes. A local digest cannot establish remote
  content or ownership. For mount and unmount bind the authorized partition to the
  selected VIOS system and edit one validated mapping document under its ETag.
  Require the requested image for mount, reject targets occupied by any device and require one exact
  client/image match for unmount. Delete edits the selected volume group under its ETag
  only after a complete VIOS mapping read excludes both name and normalized ID
  references. Refuse disk or advertised repository sibling discrepancies. Keep the
  existing diagnostic for an adapter that may remain after a failed mapping write.
- **Receipts.** Return the shared storage result with a checked job when supplied.
  Synchronous mount acknowledges submission. An asynchronous mount without a usable
  job raises HMCOperationError. For either removal without a job, including HTTP 202,
  prove absence in a new complete read of the same target. Reject mismatching evidence,
  including a still-present mapping identity or medium. Preserve TLS identity failures.
  Raise HMCOperationError on uncertain completion. Do not retry a write automatically.
- **Boot.** Select exactly one structured or raw request and enforce the existing
  AIX/Linux requirement for raw input. Authorize, write the pending string under the
  scoped partition ETag and independently compare pending state before returning
  ResourceChange. A conflict stops the write. The caller still owns profile persistence.
- **Power.** Keep the opt-in ownership check, audited overrides and shutdown intent.
  Check Boolean power intent before authorization. An override still audits the name
  without SSH or a fleet walk for an unscoped UUID. Ordinary unforced activation can
  return an active no-op. Force does not bypass netboot
  eligibility. Verify the selected profile and forward adapter warnings. With no profile,
  omit it. Netboot requires an inactive AIX/Linux target and an allowed server. Use the
  domain's GetNetworkBootDevices prerequisite with DEFAULT_POLLING (300 seconds,
  5-second interval plus bounded HTTP requests). Failed, ambiguous, timed-out or
  cancelled discovery submits no PowerOn. Return PowerSubmission with the subsequent
  checked job or raise HMCOperationError for an unusable receipt. Shutdown, restart and
  dump keep their existing combination checks. No activation wait or escalation.
- **Console.** Resolve contained SSH names and delegate one bounded passive capture.
  Keep contention, callback exceptions and cancellation behavior. Collection cancellation
  with stop_on_cancel returns partial bytes and interruption evidence. Release handling
  precedes propagation or return. The caller must inspect the independent released flag.

## Success and validation

The shared source and installed-wheel manifest accepts exactly 40 operations with the
specified signatures and model constructors. Test the eight paths via the facade with
mocked HTTP and SSH, including adverse evidence, exact effects, explicit job recovery,
cancellation and cleanup. Run just verify and the all-files prek gate.

## Failure model

1. **Actors and deployments**
   - Trusted Python services using one authenticated HMC REST session per flow.
   - Operator-configured SSH and ISO transports. Offline CI with simulated transports.
2. **Invariants and assets at stake**
   - Correct system, partition, VIOS, group, mapping, boot device and job identity.
   - Tenant ownership checks, seed confidentiality and independent console release evidence.
3. **Accepted failure classes**
   - A lost response or process death can leave an effect pending. The contract requires
     reconciliation because a local exception cannot undo HMC work.
   - Guest readiness and remote byte equality cannot be inferred from host-side evidence.
4. **Covered elsewhere**
   - Bunson records provenance, serializes conflicting writers and associates jobs with
     the original HMC. #2276 owns journalled workflows. #2264 owns hardware verification.

## Threat model

- **Added boundary.** Python clients submit selectors, flags, transfer parameters and a
  callback through eight new imports. Validate and scope inputs, preserve existing
  authorization and propagate typed errors. Treat callbacks as trusted application code.
- **Widened boundaries.** The new calls reach existing REST XML, ISO download and SSH
  boundaries. Treat inventory, acknowledgements, downloaded bytes and console output as
  untrusted. Use strict complete inventory, ETags, escaped document builders, origin-checked
  job handles, allowlisted URLs without redirects, transfer limits and sealed console input.
  Retain existing TLS and SSH identity checks. Diagnostic fields and captured bytes can
  contain sensitive data and belong to the caller. Add no payload logging.
- **Outside scope.** A compromised operator, hostile local code or an independent competing
  writer can bypass cooperative guards. Account security and exclusive writer coordination
  belong to operators and the calling service. No automatic takeover or uncertain replay.
