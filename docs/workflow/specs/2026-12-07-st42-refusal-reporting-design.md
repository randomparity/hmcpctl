# ST42 refusal reporting and admission tests (#2092)

## Problem

#2078 gaps under [ADR 0398][adr]: a started journal write ends in a final report (1); legacy
refusal recovery hides it (2); untested refusal gate (3); post-create errors read as refusals (4).

## Scope

1. `st42_reservation.reserve` gains a required keyword `started`, called with the new row
   immediately before the journal-row `private_files.write`. The write-start point is that
   call: earlier failures (prior-terminal refusal, receipt archive) leave no new row. The
   lifecycle's callback sets `st42_attempt` and `st42_connection`, so its existing
   re-raise keeps the report partial from that point.
2. `_st42_verdict`'s `legacy-skip` branch calls `_report_original_storage_failures` before
   generic recovery; `_ORIGINAL_CHECK_LABELS[42]` gains `RESERVATION_REFUSED` so the row
   prints by name. Exit codes unchanged.
3. Tests only. No ownership transition: each change extends its current owner.
4. Disposition: **re-raise**. The arm enters `custody.locked` through an `ExitStack`; the
   `RESERVATION_REFUSED` `try` covers lock entry, `prior_terminal` and the locked snapshot
   comparison. `scenario.run` stays under the lock, outside the `try`. Its errors reach the
   runner, which writes a partial report and runs no later subtask (intended: no mutation
   follows a possibly outstanding group). `kind` already rejects partial legacy reports, so
   classification stays fail-closed; a distinct FAIL label would add a final-report shape.

### Failure model

- Actors and deployments: a local operator running the ST42 runner or recovery; offline tests.
- Invariants and assets at stake: a journal row or created group is never described by a
  final report; recovery exit codes.
- Accepted failure classes: any failure after the write starts (row persisted, absent, or
  prior terminal row left) makes recovery refuse; a persisted row blocks the disk until the
  operator inspects it, as existing post-reserve checkpoint failures do.
- Covered elsewhere: preflight refusal message → #2094; output custody, packet journal → #2091.

## Success

- S1: an `OSError` after the row write leaves `run.partial` true, the attempt recorded and
  the row outstanding; a refusal before the write still produces a final report.
- S2: legacy refusal recovery prints `scratch disk reservation`; exit code unchanged.
- S3: each listed mutation of a real refusal document makes `kind` raise `ValueError`; the
  unmutated control is `legacy-skip`.
- S4: an `OSError` from `scenario.run` propagates, records no `scratch disk reservation` row,
  and leaves a partial report.

## Validation

- S1 — focused-test: `tests/test_live_st42_reservation.py -k reservation_write` injects a
  write that persists then raises (red on main); an outstanding prior row asserts a final
  report with the FAIL row and no attempt.
- S2 — focused-test: `tests/test_live_volume_group.py` recovers a real refusal report and
  asserts the printed label and unchanged status; red on main.
- S3 — focused-test: parametrized table in `tests/test_live_volume_group.py`: FAIL baseline
  row, null baseline data, inventory violating `create_guard`, missing VIOS target, a
  non-snapshot locked row, six locked rows, REST/VIOS disagreement, oversized listing, plus
  control; each asserts `ValueError` and bites when its guard is removed.
- S4 — focused-test: `tests/test_live_volume_group.py` raises inside `scenario.run`; red on
  main (refusal row recorded, final report).

[adr]: ../../adr/0398-st42-disk-reservation-and-custom-output-ownership.md
