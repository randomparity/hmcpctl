# ST9 pre-write label skips

## Problem

[Issue #2452](https://github.com/randomparity/hmcpctl/issues/2452) requires proof of a skip.
A status alone can hide a write. Requiring final reads rejects genuine early returns.

## Scope

Extend `scripts/live_test/recovery/network_labels.py` over #2451's ordered observations, keeping its
inventory comparisons and the existing network handoff. No ownership transition.
Use exact producer titles, numeric subtasks, status, result, note and data shapes.
ST2 uses bare verified or failed listings and observed empty listings. Neither
proves an ST9 read. Match the serving VIOS port comparison and vFC group comparison
separately from adapter comparisons, including names containing `labels`.

For a skip require one ordered baseline, then one port-set skip with the producer's reason.
An unavailable baseline returns immediately. Verify explicit failed reads against
the reached owner and serving checks, preserving successful siblings. Also accept
a non-vFC name collision on either generated name. For occupied names corroborate
the eight-hex run tag against the recorded test VLAN, isolated new network and
consistent subsequent sightings before deletion. A collision alone supplies no tag.

A readable unsafe baseline requires no eligible port, oversized guidance, the
absent probe port present, an occupied generated port label or vFC group name,
or an unrepresentable refusal probe. Require final inventory and both ordered
comparisons consistent with the listings. Preserve attempted changes and their
existing checks, independent group scan and inspection guidance.

### Failure model
- Actors and deployments include local recovery operators and offline CI.
- Invariants include read-only inspection, accurate ownership and independent findings.
- Accepted failures include changes between snapshots, invisible to recorded observations.
- #2437 covers attempted-stage completeness and restoration, #2394 absent history.

### Threat model
- Existing private results and HMC replies cross unchanged boundaries. None added or widened.
- Trust local code and settings. Operator-supplied records and replies can disagree.
- Validate shape, identity, sequence and reason. Keep diagnostics local. No saved command runs.
- Custody belongs to #2347. Consistent fabrication needs an independent witness.

## Success

A proven skip without other findings gives 0. Confirmed current residue gives 1
with readable evidence. Missing, duplicated, misplaced, contradictory or foreign
proof gives 2 with surviving clues. A write, summary or later change readback
precludes skip proof. A comparison alone cannot establish success.

## Validation

Mode: focused-test.
Run `uv run --no-sync pytest -q --no-cov tests/test_live_network_arm.py -k label`.
Use sanitized producer files through recovery with ST9 alone and after ST2.
- Ordering and reason. Wrong reason, displaced skip and lone comparison currently give 0.
  Expect 2. Cover owner tags, truncation, duplicates, write attempts and summaries.
  Expect 0 with `labels-lp3` and 2 if its group comparison alone contradicts the inventory.
- Identity and stage. Genuine non-vFC collision currently gives 2. Expect 0 and reject
  wrong tags. Exercise failed reads, unsafe causes, both ST2 forms and clean attempts.
- Verify history, zero writes, 400 groups and independent residue across exits.
  Dropping independent findings must lose the asserted inspection clues.
