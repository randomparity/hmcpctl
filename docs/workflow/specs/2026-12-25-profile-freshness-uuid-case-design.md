# Ignore UUID letter case when checking that a profile did not change (#2546)

## Problem

The partition and system profile tools read a record twice and stop if it changed. Parts of
that comparison treat a UUID as text. If the HMC spelled one UUID in another letter case the
second time, the tool would report a change and stop, sometimes after its own write. No
capture shows an HMC doing this.

## Scope

ADR 0469 gives UUID syntax and the comparison key to `hmcpctl._resource_uuid`. This change adds
the link form of that key there, and uses both in two places.

**Shared rule.** `resource_link_key(href)` returns a link with its UUIDs in lowercase. It applies
only to a link whose path after `/rest/api/uom` consists of resource types, each followed by one
or more UUIDs. A last type without a UUID is allowed. Host, query and fragment stay as they
are. Any other link is returned unchanged, so a link with a malformed UUID compares as text.
`RESOURCE_UUID_FIELDS` names the elements known to hold a resource UUID: `AtomID` and
`PartitionUUID`. Their text is folded only if the whole text is a UUID.

**Partition profiles.** `require_fresh_profile` parses both saved replies again for this
comparison. It folds `href` attributes, those two elements and the Atom `id`, with or without
its `urn:uuid:` prefix, in these two trees. Then it calls `compare_profiles` as before. The
trees are dropped afterwards.

**System profiles.** `_evidence` builds the copies that `_stable`, `_facts` and `_fact_key`
compare. It now applies the rule at every depth, instead of to three named links. It still
refuses a malformed association first. The private `_link_key` is replaced by the shared
function, also in the two checks that a link names the expected partition or profile. The
special case for `PartitionUUID` in `_fact_key` goes, because `_observe` already refuses a
partition whose `PartitionUUID` is malformed or differs from its entry.

### Comparisons of two reads

| Place | Before | Now |
|---|---|---|
| `require_fresh_profile`: ETag | exact | unchanged |
| `require_fresh_profile`: selector UUIDs | key | unchanged |
| `require_fresh_profile`: XML | exact | folded |
| `_inventory`, `_refresh`, `_metadata`, `_activation_invariants`, `activate_system_profile`: `_stable` | three links by key | folded at every depth |
| `_activation_execution`, `activate_system_profile`: `_fact_key` | three links and `PartitionUUID` by key | folded at every depth |
| `_refresh`, `_metadata`, `activate_system_profile`: `_record_key` | key | unchanged |
| `_new_witness`, `_contrary`, `_coherent_resources`, `_member_observations` | names, states, quantities; UUIDs by key | unchanged |

`compare_profiles` itself does not change. Its other callers, in
`operations/lpar/profiles/core.py`, return the differences to the user with the HMC's text.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC, and the live
  tests that call the same functions. No trust boundary is added.
- Invariants and assets: saved partition and system profiles. A write must not follow another
  writer's change. Two spellings of one UUID name one resource, so folding them hides no such
  change. Folded text is only compared; requests, results and `NativeProfile` keep the HMC's
  spelling.
- Accepted failure classes
  - A UUID in any other field, in a name or in free text compares as text. A field is added
    only when it is known to hold a resource UUID. So does a link of any other shape, such as
    one that also names a resource by number. No capture has one in these records.
  - Within one record, two nested links that differ only in case count as the same link, because
    they name the same resource. Two partitions, or two profiles of one partition, that differ
    only in case are still refused by the inventory checks.
  - The `system-profiles` live test saves the output of `_stable` in its private results. That
    output already held keys, and its comparison already ignores case.
  - After a write or a copy, `core.py` compares whole profiles or the `AtomID` as text. A
    difference that is only letter case can still be reported as drift after an update or a
    default change, and can stop a force-save after its recovery copy was made. The issue
    names only the check for a changed profile. No issue owns this; it is reported as a
    follow-up.
- Covered elsewhere: the live tests' comparisons (#2381, #2382, #2383) and hardware runs (#2279).

## Success

1. Two reads that differ only in the case of a UUID in an `href` of the shape above, an
   `AtomID`, a `PartitionUUID` or the Atom `id` count as unchanged in both places, at any depth.
2. Another UUID, a missing or malformed one, a duplicated partition or profile, and any other
   text, attribute or element are refused with the present error types.
3. The ETag rule, the requests and the returned records do not change.
4. A test of the source live test changes case between its first snapshot and the one after its
   delete, and fails if that comparison is made exact.
5. In `2026-12-25-activation-uuid-identity-design.md`, the passages on the two profile tools and
   on replies that share one spelling describe the present behavior.

## Validation

- `tests/unit/test_resource_uuid.py`: accepted link shapes, and links that stay exact.
- `tests/unit/test_client_profiles.py`: case variants, real differences and the unchanged input.
  One existing assertion there required an uppercase UUID to be refused; it changes on purpose.
- `tests/system/test_system_profiles.py`: nested case variants and real differences through the
  public delete and validate calls.
- `tests/lpar/test_partition_profile_operations.py`: a partition profile delete whose replies
  change case before and after the write, with the request spelling.
- `tests/scripts/test_live_system_profile_source.py`: criterion 4.
- Success 5 is prose that no program reads.
