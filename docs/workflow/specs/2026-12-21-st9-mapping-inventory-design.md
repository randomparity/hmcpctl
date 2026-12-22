# ST9 mapping inventory

[Issue #2392](https://github.com/randomparity/hmcpctl/issues/2392) needs proof that
client adapter removal preserved storage mappings. The public listing can lose
ambiguity before ST9 sees it. [ADR 0481](../../adr/0481-st9-mapping-inventory.md)
sets the private read policy.

## Global constraints

Keep Python >=3.11 and existing dependencies on macOS arm64 and Ubuntu amd64 CI 3.11–3.15.
Use sanitized offline tests only. Preserve public storage behavior, the current release
procedure and the #2279 pause through #2344. Keep 45 operations, 46 pairs and 58 assertions.

## Scope and success

- Share the private checked grouped VIOS GET between both adapter round trips
  and independent recovery. Resolve the exact serving name under the selected
  system and reconcile its UUID and number with the grouped detail. Check the
  selected client UUID and number against available mapping evidence.
- Require one complete detail and one explicit mapping collection. Require one
  same-origin, same-system client link on each mapping before filtering, including
  other clients. Reject conflicting client identities, duplicate targets and
  incomplete backing evidence. An explicit empty collection or only verified
  mappings for other clients gives an empty client snapshot.
- Compare client mappings by adapter and target, with backing identity, regardless
  of row order. Preserve the first baseline across the two adapter kinds.
  Record a failure and stop further changes on an unreadable or changed baseline
  or post-delete read. Keep failed cleanup visible.
- Save bounded target fields and selected identities in private ST9 result rows.
  Check recorded mapping reads against the first baseline and independently reread
  the same scope. Report drift as a finding and unreadable evidence as unknown.
  Preserve earlier findings. Runs without a mapping read retain their other checks.

## Comparable evidence

Check the entire selected projection before recording it and before comparing any
saved observation. Require the same selector and target fields the reader emits.
Each key has exactly one separator and two nonblank, trimmed device names.
Target names are unique across adapters. Several targets can share one adapter.
Where known, its device ID and each end's slot must agree with its other targets
and identify just that adapter within this projection. A physical volume requires
its backing `UniqueDeviceID`. Missing optional evidence makes no ownership claim.
An internally valid change in evidence still counts.

Only the live read can verify XML structure, links, peer numbers and other clients.
Without a usable first baseline, recovery cannot establish mapping drift or
safely select a reread. With one, compare each readable observation and the
fresh inventory independently. A damaged observation requires exit 2 even
when other comparisons confirm drift. Only those comparisons can report it.

## Failure model

- Actors and deployments — local operators running the network arm and read-only
  recovery against their configured HMC, plus offline CI with mocked transports.
- Invariants and assets — ambiguous or changed evidence at these reads stops
  further writes and precludes clean recovery. Existing storage must survive.
- Accepted failure classes — an unsupported reply can stop a safe run. Manual
  inspection costs less than relying on an unverified absence. Snapshots cannot
  observe changes made and reversed between reads.
- Covered elsewhere — adapter ownership #2391, interrupted attempt accounting
  and absent records #2394, custody and eligibility #2347 and #2348.

## Threat model

The configured HMC and saved result can supply malformed data. The private read
adds no public entry point. Validate recorded selectors before constructing a
request, use the existing XML and link checks and never follow supplied links.
Use read-only inventory calls. Keep device identities in the original private
document and diagnostics generic. Trust operator configuration and custody.
A fabricated but internally consistent inventory requires independent evidence
outside this check under [ADR 0463](../../adr/0463-release-evidence-reuse.md).

## Validation

Exercise real grouped response parsing with mocked HTTP at baseline, after
deletion and during independent recovery. Vary placement, cardinality, scope,
order and backing. Assert mutation cutoffs and failed recovery on uncertainty.
Retain public storage tests including the sanitized adapter-only capture.
Test each saved position against matching and changed fresh inventory. Damage
names, target uniqueness, adapter identities and slot ownership in both directions.
Include an intact physical volume and a valid multi-target adapter in a clean
round trip. Remove the physical volume ID from each saved position in turn.
