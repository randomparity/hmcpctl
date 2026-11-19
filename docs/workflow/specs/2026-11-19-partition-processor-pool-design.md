# Assigning a shared partition to a processor pool

Issue #1977 extends the processor resources accepted by the partition update operations.
Operators can select a configured pool on the partition's managed system by integer ID
or exact string name. This follows ADR 0375's lookup and ADR 0298's guarded sharing
update. The six-name Python facade is unaffected.

## Inputs and admission

Add one update-only `shared_processor_pool` selector to `LparResources`. The CLI accepts
a pool ID or an exact name with mutually exclusive options so a numeric name remains
addressable. MCP uses the JSON type to distinguish the two. Refuse booleans, empty names
and negative IDs. Reject this field on creation before effects. The existing explicitly
scoped system and ownership checks bind the LPAR to the system used for the pool feed.
Require managed-system scope for a pool request. Preserve ordinary updates without it.

Resolve the original pool and target by their IDs on that managed system. Verify the LPAR
identity and explicit shared processor context on its configured and current branches.
Reject conflicting configured and current source IDs before a write, or an unconfigured
target. Reuse the capacity operation for target membership and exact decimal entitlement
across LPAR and VIOS feeds. The required entitlement includes a requested increase in the
same operation. For an existing member exclude its old entitlement once. Refuse if the
target maximum minus the other members' entitlement and the applicable reservation falls
below the required entitlement. Cover both current and pending non-default reservations.
The default pool has zero reservation.
On pool 0 the REST maximum is absent. The IBM PowerVM planning reference defines its
maximum by the physical shared pool. Read the physical pool's capacity on the same system
through the documented processor pool level of lshwres. Validate the documented or captured
physical capacity field for the baseline pool before the outward live move. Refuse missing or malformed
capacity rather than interpreting the REST AvailableProcUnits field as a limit.

A pool-only request already proved by configured ID, current ID and target membership
performs no write. A matching ID alone is insufficient. Combined requests still apply
their other updates. Prevalidate before a combined workflow's rename or device changes.
Retain the existing partition If-Match write and recheck the source ID and entitlement
against the write document. Hardware admission resolves changes to other members after
the capacity read. Submit once and independently read back even after an uncertain submit.

## Results

Require the selected LPAR UUID, configured and current pool ID, and the original target
pool UUID with an AssignedPartitions link to that LPAR. Report disagreement and absent
membership separately. Compound operations also require their existing sharing checks.
A partial or unavailable outcome stops later workflow steps. Read the identified saved
profile's pool ID independently of CurrentProfileSync. Report unavailable or mismatched
profile evidence separately from current configuration. An inactive partition supplies
no running proof. A running LPAR with matching sharing mode and weight also has unavailable
pool runtime verification whenever no independent runtime pool ID was observed. No running
DLPAR claim follows from a configured update or an inactive
round trip. No profile activation, profile mutation or automatic repair is performed.

## Verification and failure model

Exercise exact-name and ID resolution, ownership, dedicated mode, ambiguous/missing
or unconfigured slots, insufficient capacity, missing capacity, changed identity and
same-pool membership. Check no POST on precondition failure or pure no-op, the configured
XML field and conditional write, an uncertain submission with fresh reads, and separate
membership, configuration and saved profile outcomes. Check the CLI and MCP schemas
and reject update-only selectors in callers that create partitions.

Use an owned, inactive scratch partition. Record its baseline pool, move to an existing
configured non-default slot with sufficient headroom, then move back and verify both
identities and memberships. Check current configuration and saved profile on each leg.
Follow the named live arm's preflight, cleanup and recovery. Use filtered evidence stamped
with the actual tested revision. Keep any unsupported state and firmware behavior visible.

Reference searches located the physical default-pool capacity definition at
`docs/refs/intro-to-powervm-redbook/03-planning-for-ibm-powervm.md:218` and the physical
pool query at `docs/refs/hmc-commands-p10/commands/lshwres.md:230`. Existing fixtures
carry distinct configured (CUD) and current (read-only) pool ID fields.
