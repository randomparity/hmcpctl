# Console membership in the LPAR lifecycle

The console feed in `tests/fixtures/live/rest-management-console.json`
contains 16 managed-system links. The lifecycle script rejects the feed
because none of those links has a recognized role there (#2665).

## Decision

Extend the original reply checks in `ControlClient.entries`. The console
entry supplies its own parent UUID. Keeping this check local avoids teaching
system inventory about a different parent and requires no caller migration.

On each console read, allow one optional direct UOM `ManagedSystems` group.
Check its direct UOM `link` children with the existing related-member reader.
Require absolute HTTPS at the approved origin and a path of
`/rest/api/uom/ManagementConsole/{console}/ManagedSystem/{uuid}`.
Reject ambiguous groups and repeated member UUIDs. Keep the existing checks
on link spelling, placement, Atom identity and console version (#2665).

The group describes associations. It neither selects nor confirms the approved
system. Check each reply independently, with no list comparison between reads.
Keep the independent system and ownership checks under #2630.

## Success

Both inventory and profile version reads accept the complete recording and
the same reply without the group. In both offline labs, valid membership
permits the approved cycle and verified restoration. Invalid evidence stops
the next write. Document the accepted form in the operator procedure (#2665).

## Failure model

- Actors and deployments — local operator with exclusive access, offline CI labs.
- Invariants and assets — approved guest and system, original evidence, no replay.
- Accepted failures — unsupported layouts stop the cycle for private review.
- Covered elsewhere — #2663 owns version and save proof, #2635 owns recovery.

## Threat model

- Boundaries — no new input. Widen the existing console XML reader only.
- Actors — trust the operator's approved endpoint and targets. Check HMC data.
- Controls — validate original links before projection. Keep the safe failure
  report and mark cleanup required after an uncertain mutation.
- Out of scope — establishing actual fleet membership from the feed. The
  lifecycle already verifies its approved system independently (#2630).

## Global Constraints

Python >=3.11 using existing locked tools and dependencies. Preserve the
Ubuntu amd64 Python 3.11–3.15 CI matrix. Keep the script standalone, name
matching exact, UUID comparisons case insensitive and output free of lab data.
Offline tests only. No production change, new interface or live authorization.
