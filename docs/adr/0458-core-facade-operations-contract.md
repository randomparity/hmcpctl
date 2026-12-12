# ADR 0458: Core facade operations contract

## Status

Proposed (2026-12-11). Independent internal design reviews and the earlier Bunson
consumer feedback are recorded for #2260. The first external review requested
changes; the next resolved B1–B5 and M/Q while raising R1–R5, subsequently addressed
through operator-approved decisions and source-grounded corrections. The operator
ended further Bunson review and directed delivery; this records no new consumer
acceptance. Ordinary independent branch review and delivery gates still apply.

Amends [ADR 0118](0118-core-library-facade.md) for the core operation contract.
Runtime implementation and exports are owned by
[#2261](https://github.com/randomparity/hmcpctl/issues/2261); until that change lands,
`hmcpctl.api` remains its six-name connection boundary.

## Context

Epic [#2258](https://github.com/randomparity/hmcpctl/issues/2258) selected 35 unique
operation IDs. The later operator decision adds nine Bunson primitives, making
44; the next consumer review led the operator to add only `lpar_profile.save_current`
for fresh named profiles, making 45 under the refreshed #2260 scope.
Bunson keeps durable workflow state in Postgres and uses
the 40 primitives; the five logical capabilities remain for other consumers.
Bunson needs a supported Python facade,
including ownership, restart-safe jobs and observable retry postconditions.
The current logical engine starts a background thread and opens its own client;
re-exporting that entry point cannot provide the selected supplied-client flow.

## Decision

The [core facade specification](../workflow/specs/2026-12-11-core-facade-contract-design.md)
is the normative 45-operation signature, guard, error and postcondition inventory.
It is a contract for #2261, not a claim that these exports are installed already.

Use module-level async functions on the caller's `HMCClient` and event loop. The
caller owns one HMC REST session for a backend flow. A facade call neither logs
it on/off nor leaves background work retaining it. Existing required SSH/console
and ISO-transfer transports are separate from that REST session.

Use existing `HMCConfig.agent_id` ownership identity, stamping and audited override
rules. Preserve ADR 0092's opt-in primitive/logical power guard; Bunson enables
`authorize_power_operations=True` for shared ownership. No per-call owner token
or MCP access-policy grant layer is added to the library contract. Preserve
ADR 0193's deliberately unfenced standalone library calls; journal partition
guards are distinct from external-management holds.

Return persistable HMC job handles by default. Consumers wait explicitly through
`wait_for_job`, preserving current ADR 0093 handle, absence and polling-factory
semantics. Netboot may retain its existing bounded GetNetworkBootDevices
prerequisite wait before returning the actual PowerOn handle; PowerOn completion
waiting stays explicit. Caller-driven logical workflows retain request/effect journals and
return when a job requires explicit waiting; the caller resumes on the supplied
client. Explicit lookup by request ID is read-only, never admits/resumes work,
initializes/migrates a store or needs writer acknowledgement. Typed next_action
distinguishes job polling, boot observation, explicit boot, terminal attempts and
operator attention; pending handles alone do not authorize a retry. The existing
SQLite journal, process-held per-directory lock and persistent cleanup ledger remain
requirements for journalled workflows. They are not a Bunson prerequisite.
Local cancellation/timeout does not cancel or roll back remote work.
Fresh-profile save submits SaveCurrentConfig without waiting, then offers a read-only
verification phase under that same operation ID after explicit job.wait. It requires
complete contained profile/resource proof before netboot; overwrite, default-profile
changes and automatic profile sync are excluded. Ordinary no-profile PowerOn omits
the profile parameter and uses current configuration; create does not guarantee sync.

Use frozen dataclasses with typed package-owned fields. Vendor resource mappings
remain opaque. Document the existing exception classes per operation rather than
adding a facade-only error hierarchy. Preserve recorded logical outcome channels.

Permit replay only where the stated contract proves what another call will do;
uncertain mutations require observation or same-request effect reconciliation.
A finite caller observation budget can end in operator reconciliation when no
supported predicate proves the effect. No HMC queue-lifetime bound or unconditional
post-crash retry guarantee is introduced. Existing partial exception fields are
documented; generic exception text is not a typed identity/retry API.
During 0.x, export changes and incompatible supported contract changes require a
minor release. Patches are limited to compatible fixes. #2261 pins the exact
facade/type/error contract and one-session behavior in executable tests.

## Consequences

Bunson can share a session, persist job identity and reconcile partial mutations
without depending on unsupported client mixins or presentation handlers. Promoted
input/result types and their constructors become compatibility commitments.
#2261 needs actual adapters, especially caller-driven logical execution and typed
wrappers for current mapping/scalar results; a list of aliases is insufficient.
Existing MCP background behavior and release mechanics remain with their owners.
The minimal [ADR 0454](0454-consumer-driven-release-verification.md) core-table
amendment applies its unchanged exact-tag evidence requirement to all 45 IDs.

Ownership remains cooperative, power guarding remains opt-in, and neither a job
success nor a hold proves guest readiness or distributed fencing. A failed stamp,
readback or cleanup can leave resources allocated. The spec makes those outcomes
visible; it does not promise rollback, automatic retries or hardware evidence.

Independent internal review checks design soundness. The recorded Bunson feedback
addresses consumer use separately; internal review does not substitute for it.
The operator ended the further-review condition without adding a new acceptance.

## Considered & rejected

- **New session wrapper with operation methods.** judgment: duplicates the existing
  client lifecycle and adds another public ownership boundary for no core criterion.
- **Directly re-export current logical handlers.** verified: at source commit
  `49ca10cb3c45ce88fd7033a7154581950d49ba42`,
  `operations/logical/engine.py::_start_worker` starts a thread and
  `operations/lpar/power.py::power_body` opens a client; that cannot reuse the
  supplied async client under the chosen single-session contract.
- **Always guard facade power.** judgment: changes accepted ADR 0092 policy; the
  operator selected existing opt-in guarding with explicit Bunson configuration.
- **Wait internally by default.** judgment: hides restart-persistable job identity
  and conflicts with the operator's explicit-wait choice.
- **TypedDict results or new facade error hierarchy.** judgment: the selected frozen
  typed dataclasses and existing error classes avoid a second consumer model.
- **Require Bunson to use SQLite-backed workflows.** judgment: conflicts with
  its chosen Postgres workflow state and still leaves primitive seed-media cleanup
  unowned by that ledger; the operator expanded the primitive core instead.
- **Status reads through complete start/resume calls.** judgment: can admit or
  continue work; explicit lookup on existing operations provides a read-only path.
- **Infer completion from pending handle presence or warning text.** judgment:
  typed next_action distinguishes waiting, observation and actual attention.
- **Keep the six-name facade indefinitely.** judgment: leaves the 45-operation
  consumer contract unsupported and does not satisfy the epic's chosen interface.
