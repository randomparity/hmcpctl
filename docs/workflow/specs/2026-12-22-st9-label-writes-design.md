# ST9 label writes on verified VIOS inventory

The integration arm can set a physical port label while the probe port or a generated
group already exists. [#2427](https://github.com/randomparity/hmcpctl/issues/2427)
implements [ADR 0519](../../adr/0519-st9-label-writes.md) for both exercises.

## Global Constraints

Python >=3.11 using the locked environment. Preserve CI on Ubuntu amd64 with
Python 3.11–3.15 and local macOS support. Add no dependency, public API, persistent
format or release requirement. Match names exactly. Use hmcpctl._resource_uuid
for comparison and preserve wire spelling. Run offline under ADR 0463. Keep
45 operations, 46 pairs, 58 assertions and the #2279 hold through #2344.

## Ownership

The ST9 arm calls the existing tools, checks exact probe refusals and records results.
Replace the two independent admissions with one check before the first write.
Keep the four original owner rows. Retain VIOS names by number in the private REST
owner inventory alongside UUID keys. At admission, after each request and at final
comparison, reread the selected system, scoped partitions, VIOSes and serving vSCSI
rows. Distinguish these reads from the original owner rows. Require the same system,
client and VIOS identities, one serving VIOS for the client and agreement with the
validated mapping baseline's system, client, server, names and partition numbers.

A private label module checks the two list responses without issuing calls.
Index complete string rows by unique exact names. Keep location evidence when
present. A port needs its VIOS name and number, a usable port name and an explicit
label, including the empty string. Refuse ambiguous columns and selectors.
A group needs complete membership. Resolve comma-separated name/number pairs
(`vios`) or names (`vios_names`) against the scoped VIOS inventory. Require supplied
representations including `vios_ids` to agree without duplicates. Check resource and
membership type where present. Only the serving VIOS can belong to the new group.
Corroborate vFC names against a read-only listing of group names and resources.
Require explicit no-results evidence for an empty system listing. Other resource
types may coexist, but their names cannot collide with either generated name.

## Success

- #2427 baseline. Admit the first listed port only with a writable or empty original,
  no probe port, no conflicting generated names and valid inventories. No label
  write on missing or unsafe proof, including a portless inventory.
- #2427 transitions. Require successful dispatch and readback of only the intended
  row change, including unrelated rows in both comparisons. Set the test label,
  probe the absent port, remove the verified test label and restore a nonempty
  original exactly. Create the group, probe duplicate creation, rename and remove
  only the verified renamed group. Reconfirm before removal. Both probes require
  exact device refusal and unchanged inventories. Drifting or unreadable evidence,
  failed dispatch or an unexpected probe success ends writes without speculative undo.
- #2427 evidence. Preserve raw baseline and final reads plus separate comparisons
  in the private results. On unconfirmed changes or final drift, emit a compact
  manual warning identifying the VIOS by number and name, test and probe ports and both generated groups.
  Keep it separate from bulky inventories. No repair commands.

## Failure model

- Actors and deployments — authorized operators of the named network integration
  arm and offline tests using simulated tools.
- Invariants and assets at stake — real label values, exact ownership, group
  membership, diagnostic visibility and comparable private evidence.
- Accepted failure classes — unknown projections may skip the exercises to
  avoid unsafe writes. A concurrent edit entirely between observations cannot
  be excluded by separate list and mutation calls under ADR 0105.
- Covered elsewhere — #2428 owns independent recovery, #2394 interrupted action
  history, #2389 target selection, #2391 adapter writes and #2392 mapping reads.

## Threat model

- Boundary inventory — existing HMC REST and SSH results, tool arguments and
  local result rows. No new or widened entry points.
- Actors — trust the authorized operator and deployed tools. Treat observations
  from the HMC and other administrators' changes as potentially inconsistent.
- Controls — validate complete identities and rows before using them. Keep
  argument construction in the existing tools. Match refusal diagnostics to
  exact requests. Use existing failure redaction and keep inventories private.
- Out of scope — compromised hosts or a consistently dishonest HMC defeat the
  observation channel. This work grants no additional authority.

## Validation

Drive the real producer with simulated tools. Check ordered writes, zero writes on
unsafe baselines, owner and member drift across both probes, missing responses,
failed reversals and exact empty and nonempty restoration. Serialize results with
400 groups and inspect both inventories and the independent warning. Keep the
exact command builder inventory and quoted probe tests.
