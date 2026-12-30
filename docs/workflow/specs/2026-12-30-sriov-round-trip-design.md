# Follow one SR-IOV logical port through teardown

## Scope

[Operators](../../../PROJECT_GOAL.md) need to verify which hardware changed
and what cleanup restored. For #2637 under #2630, exercise the four SR-IOV
facade operations together in one standalone script. Use the
[ADR 0056](../../adr/0056-evidence-bounded-sriov-logical-port-assignment.md)
mutation environment with a working REST create and SaveCurrentConfig.
Require the fresh save to persist the Ethernet port in the named profile.
Check that lab prerequisite on each run. Firmware behavior remains unverified.

## Global Constraints

Python 3.11 or later, existing dependencies only. Match names exactly.
Preserve UUID spelling on the wire. Keep hardware out of CI and just.

## Success

1. Before creating anything, match the approved endpoint and operating system
   name and UUID. Prove the selected adapter is healthy and the precise
   physical and logical port is free. Compare facade results to fresh native
   reads. Require the mutation environment and capacity headroom and granularity.
2. Create one disposable AIX/Linux guest in the exclusive window. Refuse
   CLI creation fallback on rejected or unreadable replies. Match the system
   on repeated resolutions. Before stamping, compare the receipt with the
   native inventory delta. Bind the original UUID, partition number, inactive
   state, stamp with unique caller, and empty default profile across reads.
   Refuse a reused name or identity. Recheck the port before assigning.
   Retain the other configured ports on the adapter as controls. Refuse
   an extra attachment or a change to sibling ownership, assigned percentage
   or maximum percentage. Apply one comparison keyed by logical port ID to
   the facade and the independently read rows, then compare with baseline.
3. Require a changed dynamic assignment, the same empty profile, and the exact
   effective parent, owner and capacity. Save once under a fresh name, wait
   on the original job and verify it. Save verification compares ordinary
   resources only. Independently read the native profile field for the sole
   port and its capacity before permitting removal.
   Use the [private requirement](2026-12-30-sriov-preconditions-design.md)
   in the same task around each SR-IOV write. Supply the exact guest, system,
   selector and profile with the approved empty or just-observed saved field.
4. Require a changed profile removal with that exact prior value and an empty
   result. Recheck both profiles and the still-owned effective port. Delete
   only that inactive guest. Require direct UUID absence, restored native
   guest and profile inventories and the original free port before passing.
5. Emit four short operation results with the full clean commit, scenario and
   cleanup. A failure or interruption stops further mutations. After an
   uncertain write take bounded readback, never replay. Only proven final
   restoration can clear cleanup, even after a lost delete reply. A lost
   reply still fails the run. Preserve interruption status on readback failure.
   Stop for approved private recovery otherwise.

## Evidence boundaries

Use existing product readers on the receipt and scoped guest responses.
The facade returns only after stamping and can resolve a changed name inside
a mutation. A comparison only after return would be too late. Keep the
lifecycle safeguards by using the facade for setup. No caller changes.
Read the saved Ethernet field directly because save verification omits it.
Check just the fields needed to attribute this port and percentage.

## Failure model

**Actors and deployments**

- An authorized operator uses one prepared checkout and one exclusive lab.
- Two synthetic profiles exercise the facade with simulated HTTP and SSH.

**Invariants and assets at stake**

- No pre-existing guest, profile or port may be removed or reassigned.
- Saved and effective state have separate lifetimes. Neither implies the other.
- Cleanup uncertainty and skipped checks cannot yield a pass.

**Accepted failure classes**

- A transient change entirely between observations or a consistent omission
  across sources is invisible. Require exclusive access and full visibility.
- Process death can prevent reporting. Missing evidence requires private recovery.

**Covered elsewhere**

- The product owns transport framing, protocol validation and request construction.
- Operators own live authorization, private records and unresolved recovery.
  Qualification belongs to #2279.

## Threat model

- Added boundaries are operator input, local configuration and attribution,
  console observations and the result stream. No existing interface widens.
- Trust the operator, installed code, host and authenticated console. Treat
  accidental overrides, stale replies and ambiguous targets as unsafe.
- Require explicit approval and exact arguments. Reject environment overrides
  and insecure transports. Use existing profile resolution, validated selectors,
  bounded native reads and product authorization. Expose only fixed result
  labels, status and verified commit, including on malformed input.
- Compromised hosts or consoles are outside this exclusive lab procedure.

## Validation

Drive the actual facade with stateful external responses in both offline
labs. Vary the target, owner, capacity, profile and final state independently.
Check the authorized write set, refusal after uncertainty, no replay and safe
results after interruption and lost replies. Pair the procedure with the script.
