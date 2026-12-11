# Weekly mutation pilot

## Scope

Issue #2245 schedules the existing two-module mutation pilot and retains its
report. The local recipe owns the module selection, controls, runner and exit
status. [Local pilot design](2026-12-10-local-mutation-pilot.md).

## Workflow

Run one `ubuntu-24.04` job each Wednesday at 09:23 UTC and on manual dispatch.
Both triggers share the workflow-wide `mutation-pilot` concurrency group. An
active run keeps its slot and GitHub retains at most one pending run.

Reuse the pinned checkout, uv, just and artifact actions from the
[coverage diagnostic](../../../.github/workflows/coverage-worker-cost.yml).
Check out the event commit with history and tags for package versioning. Use
Python 3.11, disable the shared uv cache and run `just setup` with a three-minute
step limit. Run the unchanged local recipe through GNU `timeout` with an
eight-minute deadline and a 15-second kill grace. The 15-minute job limit
allows three minutes and 45 seconds for checkout, tool installation and upload
when the other steps use their full budgets. Slow preparation can consume
that time. Serial pilot measurements took about 140 and 141 seconds. One
baseline replay under local contention took about 197 seconds.
[Survivor comparison](../mutation-pilot-survivors.md).

Keep the recipe or deadline exit status visible. Attempt to upload only
`build/mutation-pilot.json` as `mutation-pilot` for seven days, even after a
failed recipe. The runner atomically checkpoints the report as it measures
each module. A missing report fails the upload. Keep this diagnostic separate
from the pull-request checks.

## Failure model

- Actors and deployments. The GitHub schedule and repository operators launch
  a diagnostic on a fresh GitHub-hosted Linux runner.
- Invariants and assets. Only one job runs at a time. The run owns a bounded
  execution window and one commit-stamped report. Control failure, incomplete
  measurement, recipe deadline expiry or failed upload must be visible in run status.
- Accepted failure classes. GitHub can replace a pending run with a newer
  request. A hard job or runner stop can prevent upload. Treat a stopped run
  or missing report as incomplete.
- Covered elsewhere. The local runner owns control validation, mutant accounting
  and the report schema. See the local pilot design.

## Threat model

- Boundary inventory. GitHub events select the checkout commit. Pinned actions
  and the lockfile supply tools. The job publishes a file from its workspace.
- Actor model. Trust repository operators with dispatch access and the selected
  repository revision. Public recipients can read the resulting evidence.
- Controls. Only schedule and manual dispatch launch the job. It has
  contents-read permission, with checkout credentials removed after checkout.
  The shell commands and artifact path are fixed. Upload the structured report,
  which carries selected source diffs and excludes raw test output. The workflow
  supplies no HMC configuration or secrets.
- Out of scope. Repository operators and the checked-out source are already
  trusted to execute the repository's CI code. A compromised action or runner
  is outside this workflow's boundary.

## Verification

Run repository workflow security and CI-structure checks. Execute the timed
recipe on the candidate and inspect the JSON and its commit stamp. Exercise
the timeout wrapper with a controlled expired command and verify its nonzero
status and retained checkpoint.

After landing, manually dispatch this workflow on the default branch and
verify its conclusion is successful. Inspect the `mutation-pilot` artifact
and confirm schema version 1 and `tested_commit` equal to the run's head SHA.
For both pilot modules, check `complete: true`, both controls, elapsed time,
the generated count against the number of result rows, and at least one
test-determined outcome. Tally kills, survivors, skips, errors and timeouts
from those rows, including zero counts. Verify each survivor has an identifier
and source diff. Record the hosted run and artifact as completion evidence.
