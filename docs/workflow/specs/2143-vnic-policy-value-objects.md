# vNIC policy value objects (issue 2143)

Part of epic 2139. Operation-layer refactor of `add_vnic` and
`update_vnic_policy`; no wire, CLI, or MCP change.

## Scope

- `add_vnic` takes one keyword `policy: VnicPolicy = VnicPolicy()` instead of the
  five policy parameters (11 -> 7 parameters).
- `update_vnic_policy` takes one positional `change: VnicPolicyChange` instead
  of five optional kwargs (10 -> 6 parameters).
- `VnicPolicy` becomes `@dataclass(frozen=True, slots=True)` and is registered in
  ruff `extend-immutable-calls`.
- Exclusions: MCP and CLI schemas stay flat; plan/provision adapter dedupe
  (issue 2148); `VnicPolicyVerification` rework.

## Design

- `validated_policy(policy)` in `vnic_policy.py` re-runs `creation_policy`
  canonicalization on any `VnicPolicy`, converting tuple members back to lists.
  `add_vnic` calls it after the selector and port VLAN checks, exactly where
  `creation_policy(...)` ran, so a directly constructed policy is held to the
  same rules and error wording.
- `VnicPolicyChange(field, value)` is frozen and slotted; `field` is a
  `VnicPolicyField` literal equal to the old keyword names. `vnic_policy_change()`
  is the factory: it keeps the exactly-one check and wording via the existing
  `_requested_update`, and stores the canonical value (sorted tuple for lists).
  `update_vnic_policy` re-validates via `_validated_change`, which also rejects an
  unknown `field`, so direct construction cannot bypass validation.
- Behavior preservation (epic rule). The CLI and MCP boundaries build a raw,
  unvalidated `VnicPolicy(**values)` and forward the caller's values unchanged
  (lists, original MAC case). They call `vnic_policy_change(...)` inside the
  async operation, after client construction and the confirmation prompt. Hence
  validation order, error wording, and values reaching the operation are as
  before. `creation_policy` at the boundary was rejected because it would move
  policy validation ahead of selector, VLAN, client and prompt steps.
- `scripts/live_test/arms/vnic_creation_policy.py` builds `creation_policy(**packet["policy"])` at both `add_vnic` calls (it already validated the same packet).
- `operations/lpar/assignments.py` calls `add_vnic` without policy; unchanged
  because `policy` defaults to `VnicPolicy()`.

## Failure model

1. Actors and deployments: a local operator through the CLI; an MCP client
   through the server; both against one HMC.
2. Invariants and assets: policy validation must run for every caller before any
   HMC mutation; validation order and wording are tested contracts; HMC state
   from a dispatched add or update is not recoverable.
3. Accepted failure classes: a caller mutating a `VnicPolicy` is impossible
   (frozen); `HMCClient` domain signatures are not a stable API (ADR 0118), so
   there is no compatibility shim.
4. Covered elsewhere: plan/provision adapter duplication, issue 2148;
   verification-object rework, none.

## Validation

- Raw `VnicPolicy` with each invalid field is refused before preflight.
- Directly constructed invalid `VnicPolicyChange` (bad value, empty tuple, unknown
  field) is refused before any HMC read.
- CLI and MCP forward-tests assert the raw policy and the factory-built change.
- `just verify` and prek.
