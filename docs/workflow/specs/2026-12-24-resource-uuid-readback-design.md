# Resource UUIDs in live-test readbacks and captures (#2376)

## Problem and scope

Read-only live-test scripts fold UUIDs themselves, copy the UUID pattern into
two profile-link parsers and compare some UUIDs by exact text. Two unread values
can compare equal, and a partition name can match in the wrong case. Apply
[ADR 0469](../../adr/0469-resource-uuid-ownership.md) to the 20 occurrences that
`scripts/resource_uuid_sites.tsv` assigns to #2376. ADR 0469 already settles
ownership, so this change needs no new decision record.

Write and recovery scripts belong to #2377, ST39 routing to #2350 and the final
inventory to #2378.

## Design

`scripts/live_test/results.py` gains two readers that the arms share. They hold
only the missing-value policy and leave UUID syntax to `hmcpctl._resource_uuid`.

- `same_resource(found, expected)` is true when both are HMC resource UUIDs with
  one key. Anything else, including two missing values, is no match. It is a
  deliberate exception to "no local wrapper": it adds no UUID rule, only the one
  answer these sites share for unreadable evidence. The guard does not report it.
- `profile_link_uuid(link)` returns the UUID, as spelled, in the last segment of
  the link's href, allowing one trailing slash. It reads `@attrs` when the link
  has it. Any other link returns `None`. It accepts the hrefs accepted today.

| Site | Behavior |
|---|---|
| `live_capture_sweep.resolve_system` | A UUID selector matches by key only, any other selector by exact name only. It still returns the lowercase UUID that the client's system map holds. |
| `bare_cec`, `lpar_config` profile links | Both use `profile_link_uuid`. A refused link still fails the activation row or skips the activated case. |
| `bare_cec._identity_matches` | The caller token stays exact. The UUID uses `same_resource`, so a missing UUID never confirms identity. |
| `lpar_config._rename_case` | `same_resource`. Two unread UUIDs no longer pass. |
| `connectivity` | UUID comparisons use `same_resource` and name comparisons use `==`. A malformed UUID in the listing or the raw feed fails `feed-served-directly`, and in the listing also `entries-carry-uuid`. An entry with no UUID at all is still left out of that comparison. |
| `metrics` links | Read the identifier after `/ManagedSystem_` or `/ManagedSystem/` in the link path, then use `same_resource`. Both forms occur in one captured system feed. |
| `metrics` document and template | `same_resource`. |
| `baseline` volume groups | Key each group by VIOS ID and UUID key. Refuse a group listed twice in different case, and a malformed UUID. Saved text is unchanged. |
| `recovery/baseline` | `same_resource` between the saved partition and `lp3_uuid`. |
| `packets._uuid` | Calls `resource_uuid_key` and keeps raising `Held`. Its other callers belong to #2377. |

## Success

1. The sites in the table accept case variants of one UUID and refuse the shared
   invalid corpus and the malformed envelopes that their tests list.
2. Names match exactly, and a UUID-shaped selector never matches a name.
3. The profile UUID sent to the HMC and the validated baseline keep their
   original spelling. Attempt IDs, generation and redaction code are untouched.
4. A baseline that `baseline.capture` wrote still validates. Capture has refused
   non-UUID volume groups since its first version (`b0e90f895`).
5. Exactly the 20 #2376 rows leave the inventory, and `just static` passes.

## Global Constraints

Python >=3.11, existing dependencies, offline tests only. Reuse
`tests/resource_uuid_cases.py`.

## Failure model

- Actors and deployments
  - An operator running a named live-test arm, the capture sweep or recovery from
    a checkout, and offline CI. The HMC and saved results supply the data.
- Invariants and assets at stake
  - Bare-CEC teardown acts only on the partition this run created.
  - The comparisons in the design table never pass on missing or malformed
    identity, except that a raw feed entry with no UUID is ignored as today.
  - Recovery admits baselines that earlier genuine runs wrote.
- Accepted failure classes
  - Two systems that share one name: the sweep takes the first, as today. It
    only reads.
  - An HMC that changes UUID case between recovery reads:
    `inventory.core_partitions_match` and the snapshot comparison still compare
    text, so recovery stops or reports drift and changes nothing.
- Covered elsewhere
  - Exact comparisons in `dedicated_pcie` and the other write arms: #2377.

## Threat model

- Boundaries: existing HMC responses and local results files. None are added or
  widened.
- Actors: a local operator is trusted. HMC data and saved files are unverified.
- Controls: the shared validator bounds each UUID, and the link readers use only
  the marked path segment. Refusals add no HMC data to messages.
- Out of scope: a forged results file, which the operator owns.
