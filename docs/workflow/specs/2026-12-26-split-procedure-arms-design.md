# Split the procedure-arms test group

## Problem

The CI group `procedure-arms` runs close to the 1,500-second limit of the test runner and passed
it once (#2576).

## Scope

Replace the group with `procedure-arms-pairing` and `procedure-arms-rest`, as
[ADR 0558](../../adr/0558-split-procedure-arms.md) decides. The change touches the group list and
selection in `scripts/run_tests.py`, the matrix in `ci.yml`, the tests that state the group list,
the documents that name or count the groups, and a supersession banner in ADRs 0309 and 0387. The
runner keeps the cut, so no caller moves and no old path remains. Tests, the time limit, other
groups, `max-parallel` and the number of workers stay as they are.

### Failure model

1. Actors and deployments: GitHub-hosted CI jobs on the five supported Python versions, and
   developers who run `just test-group`.
2. Invariants: each test in the default collection runs in exactly one group; a green `verify`
   job had the data of all five groups.
3. Accepted: the two jobs drift apart as tests are added, because the limit leaves room and the
   list can be changed; the last five group jobs wait for a free slot, because the earliest jobs
   end within minutes.
4. Covered elsewhere: failed, skipped or cancelled group jobs, by the result guard of the `ci` job
   (ADR 0383).

## Success

- Both groups run for each supported Python version. Each hosted job ends within 1,000 seconds. In
  the ADR's replay the two averages differ by less than 5%.
- The five collections are disjoint and together equal the collection of `tests`.
- An unlisted `tests/test_live*.py` file is in `procedure-arms-rest`.
- `procedure-arms-pairing` fails and names the file when a listed file is missing.
- Combining coverage fails when the artifact of any one of the five groups is missing.

## Validation

- Group selection. Mode: focused-test. `tests/scripts/test_run_tests.py`, the two
  `test_group_selection_partitions_*` tests, the empty-group test and a missing listed file. Red:
  unknown test group. Green: `uv run --no-sync python -m pytest --no-cov tests/scripts/test_run_tests.py -k group`.
- Coverage inputs. Mode: focused-test. Same file and command,
  `test_group_coverage_requires_the_artifact_of_each_group`. Red: the refusal counts four groups.
- CI matrix. Mode: focused-test. `tests/test_ci_pipeline.py`,
  `test_distributed_test_groups_keep_complete_native_producers` and the route tests. Red: the
  matrix still lists four groups. Green:
  `uv run --no-sync python -m pytest --no-cov tests/test_ci_pipeline.py`.
- Documents. Mode: task-test-not-applicable. The changed prose names and counts groups and no
  program reads it; `just doc-links` checks only its links.
- Job times. Mode: task-test-not-applicable. Only hosted runners show them; the pull request
  reports both jobs for each version.
