# ST9 pre-write label skips

## Problem

[Issue #2452](https://github.com/randomparity/hmcpctl/issues/2452) requires evidence of a skip.

## Scope

Extend `scripts/live_test/recovery/network_labels.py` over #2451's ordered observations.
Preserve handoff, ownership, comparisons, attempt checks, independent scan and inspection guidance.
Match exact titles, integer subtasks, statuses, results, notes and data shapes.
Separate ST2 graded and observed-empty listings from ST9. Match label comparisons
for serving VIOS ports and vFC groups separately from adapter names containing `labels`.

Require an immediate ST9 vFC predecessor with data `"None"` and the exact producer note.
Bare `hmc_add_vfc_adapter` requires PASS/passed. Both round-trip titles require SKIP/skipped.
The adapter type alone signals unreadable baseline. The add title with a round-trip
suffix signals no assigned server slot.

Require one ordered baseline then one port-set skip. Unavailable returns immediately.
Verify explicit failed reads, surviving siblings, owner and serving evidence.
Non-vFC collisions on either generated name also make the baseline unavailable.
For collisions verify the eight-hex tag against the test VLAN and isolated network addition.
Check consistent sightings. Verify deletion of two additions in after-duplicate order.
Check exact remaining UUID, VLAN and name after each delete despite listing reordering.
Only the last delete can fail and still reach labels with the baseline restored.

Readable unsafe requires no eligible port, oversized guidance, an occupied probe port,
occupied generated port label or vFC name, or unrepresentable refusal probe.
Require final inventory, both ordered comparisons and consistent warnings.

### Failure model
- Local operators and offline CI require read-only inspection, accurate ownership
  and independent findings. Accept unobserved changes between snapshots.
- #2437 covers attempted-stage completeness and restoration, #2394 absent history.

### Threat model
- Trust local code and settings. Validate existing private results and HMC replies
  for shape, identity, sequence and reason. Keep diagnostics local. Never run saved commands.
- Custody belongs to #2347. Consistent fabrication needs an independent witness.

## Success

A proven skip alone gives 0. Confirmed current residue with readable evidence gives 1.
Missing, duplicated, misplaced, contradictory or foreign proof gives 2 with surviving clues.
A label write, summary or change readback precludes skip proof.

## Validation

Mode: focused-test.
Run `uv run --no-sync pytest -q --no-cov tests/test_live_network_arm.py -k label`.
Use sanitized producer files through recovery with ST9 alone and after ST2.
- Expect 2 for wrong reason, displaced skip, lone comparison, wrong owner or tag,
  truncation, duplicates, writes and summaries. Check `labels-lp3` before and after
  contradicting its group comparison. Expect 0 then 2.
- Expect 0 for proven collisions without residue. Exercise genuine failures, unsafe causes,
  both ST2 forms, clean attempts, 400 groups, history, independent clues and zero writes.
- At `a895dc016` exchanged survivor, failed nonfinal delete, mismatched predecessor
  title and missing status each give 0. Expect 2. Keep all three vFC outcomes,
  reordered listings and a restored final failure clean.
