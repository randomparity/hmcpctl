# Caller-driven LPAR workflows

## Problem

[#2276](https://github.com/randomparity/hmcpctl/issues/2276) completes the
[core contract](2026-12-11-core-facade-contract-design.md) under
[ADR 0458](../../adr/0458-core-facade-operations-contract.md). A Python caller
needs to inspect a partition, prepare a handoff and resume work after its
own process restarts. The existing worker owns a second session. Its live
checks can allow another allocation when the first one may still be queued.

## Global Constraints

Python >=3.11, CI on Linux amd64 with Python 3.11–3.15. Use the existing
locked dependencies. Preserve the six connection exports, 40 primitives,
MCP and CLI behavior, schema, execution lock, ledger and hold policy.
No HMC access during verification. Use the five signatures, exceptions,
typed projections and postconditions in the core contract without aliases.

## Execution and recovery

Operator Decision 1 keeps admission, request binding, partition exclusion,
effect intent and execution ownership in the logical engine. Sharing these
rules avoids divergent implementations in separate facade workflow bodies.
The MCP entry point keeps its thread and client factory. A facade attempt
registers under the same admission lock before yielding control, runs in the
calling task with the borrowed client and unregisters its own entry in
`finally`. Cancellation attempts to persist interruption before propagating.
Store refusals during effects, classifiers or finalization and unexpected defects
propagate after cleanup. A failed final write leaves orphan recovery to a later
authorized admission. No job wait or worker holds the caller's session after return.

A lookup validates the ID and rejects mutation options. Open the existing
private database read-only in one transaction with matching schema and
sentinel. Check owner, connection, captured HMC and tool before returning
the snapshot. No creation, upgrade, execution lock, orphan recovery, client
I/O or writer acknowledgement occurs. Use the contract's refusal reasons
for missing, unreadable, corrupt, conflicting and pruned evidence. The caller
must compare retained operation IDs when a store could have been replaced.

A complete new request validates selectors, ownership policy and arguments.
A retained repeat observes the same request. A continuation binds to the
original ID, canonical arguments and guarded target. Refuse missing records
and actions outside the retained state. Abandon changes only local state.
Provisioning and delete-owned cleanup need a fresh writer window for each
attempt except lookup, abandon and preview. Previews reject continuation
and perform no journal admission. Check an expected provision digest against
a fresh domain plan before preview or new admission, refusing physical I/O
with a digest. Retain the original digest on continuation.

Journal intent before each write. On a submitted job, persist its real ID
and optional link in the effect identity and pause before dependent work.
Inspect a facade write response before domain code can wait or discard
it. This includes both save and default profile jobs, activation and removals.
Limit observation to the current task, client and effect. Require live
readback before settling removals or releasing ledger ownership. Partition
deletion requires unscoped HTTP 404 for the original UUID.
The caller waits explicitly. Resume obtains a bounded observation on the
same HMC and reconciles the original effect. Keep a live job pending. A
missing or unsuccessful job requires domain evidence of application. A
restart needs successful job evidence plus activation. An empty inventory
cannot prove a possibly submitted create, add, map or upload safe to retry,
including a prior absence-based classification. Require an acknowledged disk
creation or a matching successful job and verify the unique disk in its
scoped group before recording ownership. A matching name and size cannot
resolve an unconfirmed disk create. Check the retained device ID again
before mapping. Stop on ambiguous identity, incomplete evidence or
unresolved effects. Preserve MCP's own classifiers.

Store the waiting or investigation disposition with the open effect identity.
Use a separate observation phase for boot. Unknown or conflicting markers stop
automation. Resume facade work through the facade. Reconcile outstanding calls
before switching executor or downgrading because existing MCP and older readers
have different reconciliation rules. Terminal attempts and previews
yield `complete`. Only pending jobs blocking progress yield `poll_jobs`.
An explicit `boot` continues a deferred install from ready_to_boot. Immediate
installation boots once its prerequisites are verified. After reconciled PowerOn,
use the original baseline and zero-wait refcode window for boot evidence.
Missing evidence of boot start alone yields `observe_boot`. Other ambiguity
yields `operator`, retaining known handles. A running lookup without evidence
of a next step also yields `operator`. Warning text carries no authority.

## Observations and cleanup

Keep inspection, handoff and decommission in their domain owners. Resolve
contained identities, validate grouped storage data before filtering and
preserve unavailable sections and unknown fields in frozen projections.
Distinguish empty collections from missing evidence. Validate persisted
network declarations before projection. Preserve existing same-agent hold
release semantics. A lost release calls for observation and coordination
before a retry. The storage cleanup vocabulary moves from the MCP module
to the domain so both callers can use it without importing presentation code.
Decommission pauses before destruction on unresolved power. Recheck the
original target, ownership and ledger evidence before cleanup. Incomplete or
shared storage evidence cannot authorize deletion. Report partial results.

## Success

Exercise the five functions through one client, including cancellation,
restart, stale and competing requests, job and boot continuation, and
operator stops. Count remote writes at mocked transport boundaries. Verify
the 45-operation contract and reachable types in checkout and installed
wheel. Run the local verification recipes and all-files hooks.

## Failure model

- Actors and deployments
  - Trusted Python processes with an authenticated client and private local state.
  - A competing caller, cooperating MCP tools or another process on the same store.
- Invariants and assets at stake
  - Preserve partition, profile, media and disk identity and ownership.
  - Keep uncertain writes durable and prevent duplicate or premature writes.
  - Preserve client lifetime, request privacy and the supported Python contract.
- Accepted failure classes
  - Delayed HMC completion can require an operator because queue lifetime is unknown.
  - Lost or replaced storage can defeat historical matching. Callers retain identities
    and coordinate backup and restore under ADR 0190.
- Covered elsewhere
  - External writers and same-agent hold coordination remain under ADR 0193.
  - Hardware verification and release evidence belong to #2264.

## Threat model

- Boundary inventory
  - Added Python workflow inputs and local snapshot reads.
  - Widened access to existing HMC jobs, grouped inventories and ownership checks.
  - Built installers pass partition and network metadata to a local producer.
    Both prepared and built installers fetch an ISO from the caller’s network.
- Actor model
  - Trust the in-process caller and private state directory. Treat conflicting
    writers, stale records and ambiguous firmware responses as unreliable.
  - The operator selects a trusted executable and argument list for built
    media. The child can read the target file and inherits the caller’s
    privileges. Treat producer output and downloaded bytes as unverified.
- Control per boundary
  - Validate selectors, request binding, writer windows and opt-in power ownership.
  - Verify private store identity and disclose no other owner's record.
  - Match job and target identities and require complete evidence for destruction.
    Use existing typed errors and curated journal warnings.
  - Execute the producer directly with a mode-0600 request file in a private
    mode-0700 directory. Remove `HMC_*` variables from its environment,
    limit stdout to 64 KiB and fail the operation after one hour. The
    timeout targets the local producer process group. A separately managed
    build can continue publishing the ISO after timeout under ADR 0324.
  - Require an allowlisted HTTP(S) source and reject redirects. Bound the
    download and compare its SHA-256 and byte count with the values bound
    to the installation request before uploading. The operator remains
    responsible for trusting the provenance of the selected image.
- Explicitly out of scope
  - A malicious local process controlling the store or authenticated client can
    bypass the library. Access to those resources remains an operator boundary.
  - A standalone library call cannot fence other HMC clients under ADR 0193.
