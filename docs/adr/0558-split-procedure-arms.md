# 0558 — Split the procedure-arms test group in two

## Status

Accepted (2026-12-26) for [#2576](https://github.com/randomparity/hmcpctl/issues/2576). Supersedes
the four-group count in [ADR 0309](0309-distributed-test-groups.md) and
[ADR 0387](0387-rebalance-four-test-groups.md), and with it the four coverage artifacts and the
unchanged `procedure-arms` group. The rest of both records stands.

## Context

`procedure-arms` runs every root `tests/test_live*.py` file. On Python 3.12 the job took 1,299,
1,298 and 1,308 seconds on three `main` runs, and one slow runner passed the 1,500-second limit.
ADR 0387 left a fifth group to a separate record.

## Decision

1. Two groups replace `procedure-arms`. `procedure-arms-pairing` runs the four files listed in
   `PAIRING_ARMS` in `scripts/run_tests.py`: network pairing, network arm, network state and
   credential files. `procedure-arms-rest` runs every other `tests/test_live*.py` file.
2. A new file goes to `procedure-arms-rest` without an edit. When a listed file is renamed or
   removed, `procedure-arms-pairing` fails until the list is corrected.
3. The combined coverage check requires one artifact for each of the five groups.

## Consequences

- Each run has five more jobs. `max-parallel` stays 20, so the last five of the 25 group jobs
  start when earlier ones end.
- Pytest hands out whole files, so neither job can be shorter than its longest file. Network
  pairing is about a quarter of the old group and fills one of the two workers by itself.
- The list is a measurement, not a rule about content. When the two jobs drift apart, measure
  again and change the list.
- The check name `tests / procedure-arms` disappears. No branch rule requires it.

## Considered & rejected

- **Keep one group and repeat a slow run.** verified: the first attempt of run 52017372771 hit the
  limit with 96% of its tests done and no failure; the usual margin is about 200 seconds.
- **A stable hash of the file name.** verified: file times from 25 JUnit artifacts (five `main`
  runs, 52006775484 to 52070713463), replayed in pytest-xdist's `loadfile` order with two workers,
  give 492 and 315 seconds on average for SHA-256 parity, and 407 and 395 for the list.
- **All `test_live_network*` files in one group.** verified: the same replay of the five largest
  gives 392 and 439 seconds, because the other job keeps credential files.
- **Balance by total time alone.** verified: pairing, network arm, running guest and vmedia hold
  half of the time, but the replay gives 544 and 406 seconds, because pairing starts late.
- **Raise the limit or the worker count.** judgment: outside the approved scope.
