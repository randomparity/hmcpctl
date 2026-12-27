# Ignore UUID letter case when checking a profile write or copy (#2558)

## Problem

After an update, a default change or a recovery copy, the partition profile tools compare the
profile they read back with the expected one. A UUID in another letter case is reported as
drift, or stops a force-save after its recovery copy was made. #2546 fixed only the
freshness check before a write.

## Scope

`compare_profiles` has four product callers: the freshness check, which already ignores case,
and the three places above. `_fold_uuid_case` therefore moves from `client_profiles.py` to
`documents/partition_profile.py`, unchanged, and `compare_profiles` applies it to copies of
both trees. The copies decide which elements differ. The reported `before` and `after` come from
the original trees, so they show the HMC's own text, and case-only elements use none of the
space for reported differences. `require_fresh_profile` no longer folds by itself. ADR 0469
still owns the UUID key.

`_same_identity` compares `AtomID` by `resource_uuid_key`. Each profile read already refuses an
`AtomID` that is not a UUID or is not the profile's own, so no new error can occur.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC.
- Invariants and assets: saved profiles. A failed write must not be reported as verified, and
  a force-save must not follow a recovery copy that differs. Two spellings of one UUID name one
  resource, so ignoring case hides neither. Requests and records keep the HMC's spelling.
- Accepted failure classes
  - A UUID outside `AtomID`, `PartitionUUID`, the Atom `id` and links made of resource types and
    UUIDs compares as text, as in the freshness check.
  - Comparing copies doubles the work, within the existing element and depth limits.
- Covered elsewhere: the live tests' comparisons (#2383) and hardware runs (#2279). System
  profiles are not changed; no issue owns them.

## Success

1. After an update, a default change and a recovery copy, a profile that differs only in the
   case of the UUIDs named above counts as equal. An `AtomID` in another case is the same
   identity after an update and an overwrite.
2. Another, missing or malformed UUID, and any other difference, gives the present result.
3. Reported differences contain the original text on both sides.
4. Requests, the ETag rule and the freshness check do not change.
5. The two specs of 2026-12-25 on activation and freshness describe this behavior.

## Validation

- Criteria 1 and 2, `focused-test`: `tests/lpar/test_partition_profile_operations.py`, a case
  variant and a real difference for each of the four places. The variants fail before the change.
- Criteria 2 and 3, `focused-test`: `tests/lpar/test_partition_profiles.py`, `compare_profiles`
  on both, with the text of the differences and more than 100 case-only elements. The variants
  fail before the change.
- Criterion 4, `focused-test`: the freshness tests in `tests/unit/test_client_profiles.py` pass
  unedited; removing the fold makes them fail.
- Green command: `uv run --no-sync pytest --no-cov` on these three files.
- Criterion 5, `task-test-not-applicable`: prose that no program reads.
