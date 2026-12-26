# Match UUIDs in any letter case in the remaining live tests (#2547 to #2553)

## Problem

The live tests that write to an HMC still compare UUIDs as text or fold them on their own.
If two replies spell one UUID in different letter case, a test stops, refuses its target or
reports a difference that does not exist. No capture shows an HMC doing this.

[ADR 0469](../../adr/0469-resource-uuid-ownership.md) settles the rules and
`scripts/resource_uuid_sites.tsv` lists the sites. This design serves seven changes, one pull
request each: #2547 (tests that change existing partitions or a pool), #2548, #2549, #2550,
#2551, #2552 and #2553. This pull request makes the first change and adds the guide section.

## Rules for all seven

1. A UUID comparison uses `resource_uuid_key` where a bad UUID must raise, and
   `results.same_resource` where it must count as no match. Each site keeps the failure type
   it has today. Private folding helpers are deleted, not wrapped.
2. Everything else stays exact: names, numbers, placement, quantities, states and owners.
3. A request sends the spelling it sends today. A key is only compared, except where a test
   already sends or saves lowercase.
4. Where a write depends on the match, two entries that are equal once case is ignored are
   ambiguous and refused before the write.
5. Saved files keep their format, and files from earlier versions stay readable.
6. A record that holds one named UUID field may be compared through
   `results.comparable_record`, which copies both sides and changes only that field.
   Other whole records and digests are not changed.
7. A site's inventory row goes in the pull request that converts it.

## This change (#2547)

| Test | Change |
|---|---|
| `accelerator_qos` | Delete `_canonical_uuid`. Match the partition and check the system through the shared rules. Saved records and requests stay lowercase. |
| `paging_switchover` | Compare the configured target and provider with `same_resource`. Count providers and paths by key. |
| `processor_move` | `_same` and the check for two distinct peers use the shared rules. |
| `memory_move` | The two peers must differ by key, in the live run and in recovery. The drift check before each move, the saved intent and recovery ignore case in each peer's `uuid`. |
| `processor_pool` | The pool identity, the check after the checkpoint, the restore check and recovery ignore case in the pool's `uuid`. Whole pools are compared as `asdict` copies. Recovery ignores case in the system's UUID too. |

`memory_move` needs the saved intent as well: it holds the fresh read, whose spelling may now
differ from the baseline. The moves still name the peers as the baseline spells them.

## Known limit

Some tests compare whole mapping, network or resource records, or a digest of them, that hold
UUIDs in the HMC's spelling. Normalizing them would touch saved baselines and approved digests
for a case nobody has seen. The operator accepted the limit on 2026-12-25. A changed spelling
makes such a test stop or report a difference. It never makes two resources equal.

`docs/live-testing.md` gets one section, after "If something goes wrong mid-run", that names
the affected tests in all seven changes, what the operator sees and what to check. A later
change that removes a test's limit also removes it from that section.

## Failure model

- Actors and deployments: an authorized operator running one named test against one HMC, and
  read-only recovery from its saved file. No trust boundary is added.
- Invariants: a different, missing or malformed UUID is never accepted as the target. Two peers
  that are one partition are refused before a move. A partition that changed in another field is
  refused before each move, and a pool before its first update. The pool's restore keeps the
  checks it has today.
- Accepted: the known limit above. Whether an HMC accepts another letter case in a request path
  is not tested; each test sends a spelling it sends today.
- Covered elsewhere: closing the inventory (#2378), hardware runs (#2279).

## Success

1. The 23 rows for the five files leave the inventory, and no others.
2. Each changed match accepts a letter-case variant and refuses a real difference. Each check
   that two UUIDs differ refuses a letter-case variant.
3. The five tests refuse a missing or malformed UUID with the failure type they have today.
4. Both moves of a memory run complete when the HMC changes spelling between reads, and
   recovery of that run passes. A pool run completes and is restored the same way.
5. The guide names every affected test in the seven changes.

## Validation

- `focused-test`, 1: `just resource-uuid`.
- `focused-test`, 2 to 4: the five `tests/test_live_*_arm.py` files. Case variants for text
  comparisons are red before the change. Sites that already folded keep their tests, and a
  removed comparison makes the test for a real difference red. Two system checks in
  `accelerator_qos` are the exception: the comparison of the whole target repeats them.
- `task-test-not-applicable`, 5: prose. Every file that the seven issues name is checked by hand
  and marked affected or not in the pull request. `just doc-links` and `tests/test_live_testing_doc.py` still pass.
