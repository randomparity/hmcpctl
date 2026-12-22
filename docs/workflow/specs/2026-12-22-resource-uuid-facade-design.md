# Resource UUID comparisons in the facade (#2371)

## Problem

The facade uses raw equality, local case conversion and comparison keys
from other layers. Case alone can change the result of a volume group lookup.
Folding malformed text can also make unrelated evidence appear consistent.

## Global Constraints

Python 3.11 or newer, existing dependencies, offline verification on amd64.
Preserve exact names, selector rules, public exports, request spelling and
persisted formats. Follow [ADR 0469](../../adr/0469-resource-uuid-ownership.md).

## Scope and success

Use `resource_uuid_key` for comparisons and keys after separating protocol
wrappers. Keep raw observations for presentation and I/O. Normalizing the
input object would lose evidence of which spelling the HMC returned.
Keep the current facade callers responsible for the following checks.

- Inventory retains sparse system display and rejects duplicate valid
  identities within strict lists. Scoped partition and profile reads check
  parents, links, metadata and exact names. Inventory identity conflicts
  remain HMC errors.
- Adapter corroboration, profile selection, vSCSI mappings and network
  correlation accept case variants of valid IDs. Preserve slot, number,
  state and ownership checks. An existing adapter cannot become a new one
  through spelling alone.
- Storage and optical operations match the selected group and client by
  validated identity. Missing mapping links cannot establish a match.
  Retain lowercase group keys and the exact disk proof structure. Disk
  names and backing evidence keep their own comparison rules.
- Submission and profile job echoes check resource and applicable profile
  UUIDs. Compare system echoes when the binding caller supplies an expected
  system. Preserve optional echoes, URL origin and operation checks.
  Job identifiers and other parameters keep their separate rules.

Inspect CLI and MCP callers for independent comparisons. Remove the 44
#2371 entries from the guard inventory. Resolution, client parsing and
durable workflow bindings stay with #2369, #2370 and #2366 respectively.

## Failure model

- Actors and deployments include Python callers, CLI and MCP users with
  remote HMC inventory, SSH and job responses.
- Invariants include containment, unique targeting, proof compatibility
  and rejection of conflicting evidence before dependent writes.
- Accepted limits include sparse display when identity is absent and
  uncertain outcomes after submission. A conflicting acknowledgement
  cannot undo a write or authorize a retry.
- Client envelope validation and durable receipt replay have their own
  checks outside this migration.

## Threat model

Treat external XML, SSH fields, summaries and user selectors as untrusted.
A duplicated or malformed ID could bind evidence to the wrong resource.
Use the shared ASCII grammar before comparing. Preserve authority, parent,
ownership and completeness checks independently of UUID equality. An
ownership override cannot waive containment.

## Verification

Exercise the shared UUID corpus, aliases, wrong parents, duplicate lists,
exact names and original request paths with offline fixtures. Check refused
mutations send no write. Compare disk proofs across case variants. Run
the UUID guard, facade tests, full local verification and all prek hooks.
