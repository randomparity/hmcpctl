# Prove Ethernet attachment on the disposable guest

## Purpose and scope

After #2635, #2652 adds one approved client adapter before irreversible deletion.
An acknowledgement cannot prove the new adapter belongs to this guest or that
it reached the approved switch. Extend the standalone procedure, paired labs
and existing guarded client in place. Replace the combined candidate with
create, attach and delete. No alternate mode. Preserve its history for #2663.

## Global Constraints

Use Python >=3.11 and existing locked dependencies. Preserve exact names and
wire UUID spelling, compare UUIDs with resource_uuid_key. Keep one standalone
script and two offline labs. No live execution, automatic replay or release credit.

## Success

- Keep all #2635 admission, baseline, caller, ownership and cleanup checks.
  Require the approved slot (1–65535), untagged port VLAN (1–4094), exact switch
  name and ID (0–65535). No fresh profile name or save operation in this unit.
- Read the management console once to identify the target of console links.
  Use the public client reader and inspect the original reply before projection.
  Require one console and a valid UUID. No save-specific version test.
- Before each snapshot resolve one switch by both selectors on the approved
  system and require the same UUID through restoration. Preserve independent
  native membership, roles, default profile identity and selection, inactive
  guest state and the ownership stamp. Keep the dedicated CPU and memory
  comparisons on the guest and any populated default. The operator confirms
  a free slot. Require no client SCSI members or prior Ethernet and check the
  slot against supplied configured and current limits.
- Check the receipt UUID and both guest inventories. Require an empty network
  before attachment. Authorize once by original UUID, native owner and caller.
  Use the existing public add operation with the approved slot, VLAN and switch.
  Require exactly one new adapter. Match any nonempty receipt to the subsequent
  inventory and facade result, including UUID, unicast MAC and placement.
  Corroborate the adapter link on the guest and exactly one matching native
  row with switch name and MAC unique to the guest. Other controls remain
  unchanged. Compare the snapshot again before deletion.
- Require original ownership and the existing power check before one deletion
  by the original UUID without override. Require a complete empty synchronous
  acknowledgement, bounded 404 and full baseline restoration including no
  leftover profiles or adapters. Print only three safe operation outcomes.
  Exit 0 requires three passes and verified restoration.

## Original documents

The facade targets and correlates the mutation. Independent SSH reads establish
native identity and placement. Neither later inventories nor projected objects
can reconstruct the original links. Preserve the centralized transport guard
and use the existing XML, URI and network parsers at the original reply.

- Check every resource root, including creation and nonempty attachment,
  before link normalization. Keep one mandatory spelling check with _parts.
  Admit ASCII relations and explicit paths under `/rest/api/uom/` with a single
  leading slash or absolute HTTPS on the approved origin. Refuse aliases,
  encoded paths, dot segments, empty segments, queries and fragments.
- Account for every link or href or rel carrier by role and position.
  Match SELF against the requested feed or identified entry. Match console
  links to the collection or observed console. Match explicit system and
  guest parents, default member and adapter. Require exact related on guest
  associations. Verify network switch identity and parent at every reply.
  Compare supplied system switch and partition membership links to observed
  inventories. For unrelated children verify the supported parent, role,
  resource type and UUID syntax. Do not claim detail proof for them.
- Logon, quick JSON, empty acknowledgements and absent-resource status have
  no resource link contract. Keep the existing framing and header checks.
  Preserve the first conflict even when a facade lookup can catch an error.

## Failure model

Actors and deployments

- An authorized operator, approved prepared checkout and compatible lab.
- Two synthetic HTTP and SSH labs in offline tests.

Invariants and assets at stake

- One inactive, disposable, exclusively held guest. Stop on uncertainty.
- No adoption, replay, deletion of unrelated resources or private data output.
- A lost attachment permits one bounded native sample, then requires private
  reconciliation. Interruption or loss of trust can prevent sampling. A lost
  deletion still fails even if bounded reads establish restoration.

Accepted failure classes

- Unsupported or incomplete replies can stop a valid cycle. Retain exclusive
  access until the operator verifies recovery.
- Sequential observations cannot detect concealed changes between reads.
  The operator reserves the system and ensures stable, complete visibility.

Covered elsewhere

- #2663 owns the fresh save, original job, saved contents, save-specific
  console checks and cleanup evidence. Hold execution and #2643 through #2663.
- Operator owns live authorization, private records and recovery.
  #2279 owns qualification. No release or publication work here.

## Threat model

The approved operator supplies named configuration and arguments in a clean
checkout. Retain TLS and SSH verification, reject overrides, validate selectors
before login, quote native names and bound replies. Treat console, switch,
guest, adapter and native observations as potentially contradictory. Require
the original target and ownership before writes. Print only the scenario,
operation, full commit when known, fixed outcome and cleanup. Trust the
approved checkout and endpoints. A compromised controller inventing an entire
consistent history or another writer violating exclusivity is out of scope.

## Validation

Drive the actual facade and both simulated labs. Exercise matching and malformed
evidence at the retained repeated positions, including original links, slot
bounds, owner, caller and role. Demonstrate that conflicts stop before later
writes. Exercise interruption, lost replies and incomplete restoration.
