# Independent ST9 inventory evidence

[Issue #2451](https://github.com/randomparity/hmcpctl/issues/2451) addresses lost
inspection targets and false agreement on serving slots. Apply [ADR 0537](../../adr/0537-st9-label-inventories.md).

## Global Constraints

Python >=3.11, local 3.11, CI Ubuntu amd64 3.11–3.15. No dependency or public
format changes. Use exact names, resource_uuid_key for UUID comparisons and
original spelling for requests. Offline only. Preserve shared inventory policy
and producer behavior. Keep label guidance local and limited to inspection.

## Evidence and ownership

Replace recovery's port baseline and group flag with ordered private results.
Keep actions, warnings, summaries, comparisons and readbacks before filtering
by subtask or outcome, even without an inventory. Keep the existing file reader.

Verify each saved inventory's four owner reads against the original system
and client probes, partition lists and selected mapping. Use the REST and
#2427 inventory checks. Require unambiguous ST9 observations. Check current
ownership with the existing system and partition feeds. Require each explicit
mapped slot pair in the corresponding saved and current reciprocal label reads
for that client and VIOS. Accept extra valid pairs and optional absent slots.

## Success

Compare baseline, final and fresh listings pairwise under verified owners.
Keep port, membership and name comparisons independent. Check vFC names
across detailed and unfiltered lists. Preserve empties, the independent
current `hmcl-*` scan and unrelated findings. Identify serving context,
affected ports and groups and verified members when available.
A failed later mapping cannot discard a verified baseline or current read.
Disputed, malformed, missing, duplicate or null required evidence gives
exit 2 with surviving inspection clues. A saved change alone is a clue.
Confirmed current changes from baseline or prefix residue give 1 when
evidence is complete. Clean gives 0. Test both ST9 file routes offline.

## Failure model

- **Actors and deployments.** Local recovery operators and scripted CI.
- **Invariants and assets.** Read-only checks, correct ownership and independent findings.
- **Accepted failure classes.** Separate reads miss changes wholly between snapshots.
- **Covered elsewhere.** #2452 owns skips and ST2, #2437 stage completeness and
  restoration, #2407 general pairing and #2394 absent history.

## Threat model

- **Boundaries.** Existing result and reply readers. One new exact group listing.
- **Actors.** Trust local code and connection settings. Verify operator and HMC data.
- **Controls.** Check scoped identities and row shapes. Generate commands locally
  with quoted selectors and check the exact new listing. Keep raw replies private.
- **Outside scope.** #2347 owns custody. Consistently fabricated HMC replies need
  an independent source this checker lacks.
