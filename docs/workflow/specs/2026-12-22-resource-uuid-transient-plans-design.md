# UUID evidence for creation and transient LPAR plans

For #2374 under #2365, apply [ADR 0469](../../adr/0469-resource-uuid-ownership.md)
where a domain operation turns controller observations into a target.
Local case folding can make malformed strings look equal, or obscure whether
a duplicate row contradicts the selected resource.

## Global Constraints

Python 3.11 or later, amd64 CI, existing dependencies only. Keep exact names,
kinds and numeric IDs. Preserve public interfaces, persisted formats, delegation
and ownership policy. Test offline only.

## Scope

Use `resource_uuid_key` on raw resource identifiers before comparison,
deduplication or hashing. Keep the original spelling for requests. Replacing
the folds in callers lets each operation retain its missing and duplicate
rules. Normalizing the client response would lose request spelling and
require changes to unrelated consumers.

- Creation and Linux roles check the contained partition against the selected
  and fresh targets before allowing dependent writes, including ownership
  stamping on the role path. Keep serial and vSCSI
  peer checks, including independent name and ID uniqueness.
- Planning checks system summaries against detail before evaluating candidates.
  Admit distinct selectors separately and keep the first spelling for equivalent
  candidates. Preserve the enumeration bound. A contradictory alias cannot win
  by arriving first. Check VIOS and group identities before filtering by state,
  name or capacity. Corroborate supplied system links on groups and VIOSes.
  Check the VIOS on storage detail before inferring absence.
  Only validated targets contribute to the unchanged plan digest.
- Reconfiguration checks the resolved system and partition against supplied
  UUIDs, including before writes, and checks the partition view against the
  target. Retain the canonical keys at the operation store and policy boundary.
  Validate disk membership before counting capacity. Keep distinct disk names
  exact and refuse ambiguous groups. Require one readable root mapping for
  the correct disk kind, name and client.
- Check adapter identities across the feed before using presence or absence.
  Preserve the pinned MAC and unpinned VLAN selection rules. A missing create
  reply can still trigger a fresh listing. A conflicting reply cannot confirm
  the add. Delete only the freshly confirmed planned UUID and MAC. Compare
  observed and recorded adapter identities using validated keys and check
  supplied MAC and VLAN evidence before saving.

## Success

Offline workflows cover mixed case, malformed and contradictory observations,
missing evidence, original request spelling and refusal before a dependent
write. The resource UUID gate must pass after retiring 47 owned entries and
must still reject another local fold.

## Failure model

- Actors and deployments
  - Authorized callers of the domain and registered tools, and offline CI.
- Invariants and assets at stake
  - Partition ownership, disk access, adapter selection and reproducible plans.
  - Unreadable target identity cannot prove absence. Preserve unavailable
    blockers, failed workflow steps and uncertain post-write outcomes.
- Accepted failure classes
  - A change after a fresh read remains possible. Existing exclusive writer
    requirements and readbacks apply where available. Boot alone requires
    no exclusive window. Its pending string cannot rule out remapping.
- Covered elsewhere
  - #2363 covers raw schemas. #2366 owns journals and replay, including
    `InstallerMedia.check_plan` and `_mapping_ids` in #2398.
  - #2370 owns client protocol links, #2372 memory and #2375 standalone adapters.

## Threat model

No added or widened trust boundary. Treat operator selectors and controller
observations as untrusted. The existing resolver and delegated permissions
constrain scope. At domain entry and readback check supplied resource identity,
kind, parent and exact names before deriving membership. A UUID alone does
not authorize a write. Use existing bounded failure channels without echoing
raw malformed data. Trust the client to decode protocol wrappers and the
operation store to supply admitted records. Compromised credentials, hidden
wire data discarded during decoding and ledger corruption are outside this
domain comparison change.
