# Lifecycle mutations on the Python facade

[Issue #2274](https://github.com/randomparity/hmcpctl/issues/2274) implements the
13 lifecycle mutations in the [core contract](2026-12-11-core-facade-contract-design.md)
under [ADR 0458](../../adr/0458-core-facade-operations-contract.md). The contract's
inventory defines signatures, fields, guards, errors and completion evidence.
This stage gives the caller one set of typed observations to retain between
provisioning and teardown, including when a follow-up fails.

## Global constraints

- Keep Python >=3.11, locked dependencies and amd64 CI on Python 3.11–3.15.
- Preserve six connection exports, 19 reads and jobs, CLI and MCP behavior.
- Use absolute imports, the existing error hierarchy and one supplied HMCClient.
- No compatibility aliases, live access, new operation IDs or durable state.

## Scope and success

Private adapters project frozen results and expose the reachable existing input,
literal and error types through `hmcpctl.api`. Keep policy in its domain owner.
Extract shared response and submission mechanisms below the existing callers
when those callers wait internally or discard acknowledgement status. That keeps
existing presentation contracts intact. No additional session, background worker,
implicit job wait or replay of an uncertain mutation belongs in these adapters.
The caller retains intent and origin and coordinates writers as #2260 requires.

### Partitions and devices

Use the supplied configuration's agent identity and the existing ownership and
hold guards, including unowned admission, malformed and foreign refusal and only
the documented audited overrides. Keep caller tokens separate from ownership.
Reject non-boolean overrides before delegation. Verify the type, UUID, scope and
unique name used for authorization against the target of the actual mutation.
Preserve plain description prefixes, complete handovers and exact written text.
Delete only an authorized, inactive partition. Return the acknowledged UUID.
The separate proof of absence uses the original HMC's unscoped UUID read and
HTTP 404, never same-name lookup or incomplete inventory.

Check the complete create, add and job response envelopes before first-entry
projection. Conflicting entries, IDs, names, scope or links cannot identify an
object or authorize a dependent write. Retain a TLS cutoff through partial results.
Retain original create response identity through partial stamp and PCIe results.
A subsequent same-name lookup alone cannot supply the public UUID, including
after CLI creation. Unproven identity leaves an incomplete result and warning.
Preserve the required-stamp error. Collect the default profile independently
for a proven UUID only. Stop on TLS identity loss. Reuse the existing explicit
REST refusal policy for CLI fallback, without fallback on uncertain acceptance.

Project processor and memory edits with ETag guards, warnings and sync context.
Keep sharing and pool configuration, runtime, membership, saved profile,
submission and independent observation outcomes distinct. Preserve errors and
partial results from exact SR-IOV assignment and removal, including effective
and profile observations. Network add reports one acknowledged write, change
location, checked extended fields and independently correlated UUID, MAC, slot, VLAN and switch.
For a missing UUID, compare complete inventories before and after even for a
basic add. Require one new row matching the request without contrary evidence.
Missing or ambiguous observations cannot verify identity.

### Storage

Require scoped VIOS, LPAR and backing selection for mapping. Authorize the
exact client before map or detach. Validate the grouped document being edited,
including HTTP and XML completeness, scoped identity, ETag and unique server/target and
client binding on detach. Preserve unrelated rows. Require a unique group and
disk selection, with a fresh name and positive whole GiB expressed in MiB on
create. Before deletion reject incomplete or mis-scoped grouped inventory,
indeterminate backing and references to the selected disk. The caller owns disk
provenance and exclusion of other group writers through readback, since firmware
can ignore If-Match.

Keep real job identity on successful responses, including 200 and 202. Map and
disk creation acknowledgements still need caller readback. Unidentified async
work raises HMCOperationError except where the removal contract allows strict
proof. For detach or disk deletion without a job, require complete fresh exact
absence from the original VIOS or group. A missing, malformed, conflicting or
unavailable observation cannot prove removal. A returned job requires explicit
waiting and caller readback before dependent destruction.

### Fresh profile

Require the explicit writer window, proven minimum HMC version 10.3.1060, a
contained LogicalPartition and ownership authorization in both phases. Submit
rechecks target, authority and fresh name before one SaveCurrentConfig, without
force, sync, default changes or waiting. Return the real handle. Controlled
submit failure, including a malformed acknowledgement, returns unknown with
known facts and a bounded diagnostic. Propagate cancellation and defects.

Verify performs bounded reads only. Bind supplied job ID and href to origin
and check provider-exposed operation, target and request parameters against
the caller's saved intent. The caller retains provenance for unreported fields.
Require strict successful CLI output and an independently identified, unique
contained profile. A pending job stays submitted, missing or insufficient proof
stays unknown, and rejection requires definitive evidence. No job means no proof
of completed execution even if the candidate profile is visible.

Compare saved and independently read current processor mode, sharing, units,
counts and ranges, memory and ranges, Ethernet slot/MAC/VLAN/switch and vSCSI
client/server slots and VIOS identity. Require complete live disk or optical
backing evidence for mapped client adapters. Repeat current observations to
detect drift. Track checked, mismatched and unavailable fields. Unsupported or
incomplete predicates cannot verify the profile. A verified comparison still
requires caller proof that observed live identities match recorded intent,
including the actual disk or media, before selecting that profile.

## Validation

Exercise the 13 mutations through mocked REST and SSH, including exact identity,
partial effects, authorization, lost responses, stale writes, replacement and
incomplete evidence, explicit waiting and no speculative repeat. Pin the 32
operation signatures and reachable contracts in checkout and installed wheel.
Check application import isolation, existing consumers, documentation, full
verification and all-files prek.

## Failure model

1. **Actors and deployments.** Trusted in-process callers use one configured
   HMC serially. CI uses isolated simulated responses and the installed wheel.
2. **Invariants and assets.** Preserve owner and original resource identity,
   data and mappings, session integrity and honest evidence after each write.
3. **Accepted failure classes.** External writers can race cooperative checks.
   Unresolved provider outcomes can require operator reconciliation. No rollback,
   distributed exclusion, job queue deadline or guest readiness guarantee.
4. **Covered elsewhere.** The caller persists intent and coordinates writers.
   #2275 owns installation and power, #2276 owns workflows, #2264 and the
   operator own hardware verification and release.

## Threat model

1. **Boundaries.** New Python mutation calls accept selectors, handles and
   proposed configurations. Existing HMC REST and SSH paths supply identity,
   acknowledgement and observed state to the newly supported results.
2. **Actors.** Trust the backend to supply its own authenticated client and keep
   origin and intent. Treat arguments and responses as potentially inconsistent.
3. **Controls.** Keep domain validation, scoped resolution, host trust, request
   bounds, authorized edits and existing encoders. Validate identities and
   completeness before destructive writes and success claims. Stop further
   requests after a TLS identity failure. Keep raw responses out of new diagnostics.
4. **Out of scope.** Cooperative stamps cannot prevent direct credential misuse.
   A compromised provider can fabricate internally consistent responses.
