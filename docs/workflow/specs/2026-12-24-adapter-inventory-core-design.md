# Release adapter inventory without slot changes

## Problem and decision

The release needs two ST29 witnesses, `pcie.list_sriov_adapters` and
`pcie.list_sriov_logical_ports`. Both come from reads, but the reads run only inside
subtask 24, which also creates a partition and changes dedicated slots. The release
therefore needs a spare slot for nothing (#2483, under the
[ADR 0463 group map](2026-12-20-release-evidence-reuse-design.md)).

Add a read-only route, `dedicated-core`, beside `storage-core` and `round2-core`. It
dispatches its own subtask, 29, the number its rows already carry. Two alternatives
lose. Filtering the report after a full run keeps the writes. Branching inside
subtask 24 on the group name, as ST46 does, leaves one saved `run.subtasks` value for
two kinds of run, and recovery could then not tell them apart.

## Route

- The plan arm stays `dedicated`. The release window preflights
  `--group dedicated-core`, runs `live_dedicated.py --core` and recovers
  `test-results-dedicated-core.json`.
- The route and its preflight need only `LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME`. It ignores the prefix,
  profile and slot settings, because it names no partition and picks no slot. Without
  the system name it records a SKIP. It never falls back to `LIVE_TEST_SYSTEM_NAME`.
- It does not apply the release and model check of the slot arm. That check protects raw
  profile writes. Each served read keeps its own admission rule.
- It lists the dedicated slots, then runs the existing `record_inventory_reads`. That
  function and the slot arm's rows do not change. Slot ownership is not a condition.
- Every call goes through the read-only client that preflight uses for its network
  target. The client moves from `live_test_preflight.py` to `live_test/inventory.py` so
  both callers share one rule. It passes tools whose catalog effect is `read` and one
  exact `lshwres` vNIC listing. Any other call is refused before it reaches the server and
  returns a failure, which the read that made the call records as FAIL.
- The runner accepts subtask 29 only as `--group dedicated-core` with its reserved
  result name and fresh private outputs. No earlier artifacts are restored.

## Evidence

The matrix admits a `dedicated-core` document only when all of the following hold.

- Its outcomes are the six reads in order, all PASS: dedicated slots, I/O slots, SR-IOV
  adapters, physical ports, logical ports, vNICs.
- Its observations are those six, each passed with its full assertion set. This includes
  `parents-are-listed-ports` and `ports-belong-to-adapter`.
- The one exception is `vnic.list`. When the vNIC discovery read passes and lists no
  vNIC, the row is `hmc_list_vnics (empty)` and there is no observation. Generation
  checks that exact label, because the filtered matrix no longer holds it. The release makes no vNIC claim, and a system without vNICs is a valid target.

An empty adapter or logical-port listing, a skipped read and a failed read each lack a
required row or observation, so generation refuses the file. `qualify` maps
`dedicated-core` to the `dedicated` arm and refuses a full `dedicated` matrix, as it does
for the other core routes.

## Recovery

A completed read-only run leaves nothing, so recovery reports it clean without contacting
the HMC. An interrupted one keeps the existing exit 2 for partial runs. It needs no system
cleanup, but its files must be preserved elsewhere before a rerun.
Recovery accepts a document as read-only only when the group is `dedicated-core`, the
subtasks are exactly `[29]`, no `pcie_*` artifact is set, and every row is ST29 with a
label the route writes. If the document claims either the group or subtask 29 and
fails any of these, recovery exits 2.

For subtasks 24 and 25 and the two groups that run them, a document without usable markers still means "stopped before
selection", but only while the rest of the file agrees. Recovery exits 2 and says that the
markers are missing when any `pcie_*` artifact is set, when the rows are not a list, or
when a row shows that a slot was selected or a later phase ran (rows 30 to 34 and 36).
A document with its run, partition and slot markers takes the existing checks unchanged.
Without the slot marker those checks still run, but recovery exits 2. The baseline may be
missing, because the arm records it later. A list or object as the group or a row label also
exits 2 for these arms and the read-only route. Other arms' files are not judged here.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64 CI on 3.11 to 3.15. Offline tests
with sanitized doubles only. The 45 operations and the plan's requirements stay fixed.
No packaged code changes.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - the route sends no write
  - a skipped, failed or missing required read never qualifies a release
  - a stranded slot or partition is never reported clean on the evidence of its own file
- Accepted failure classes
  - only the first SR-IOV-mode adapter's ports are read, as today; the plan's witnesses
    ask for no more
  - a file edited by hand to remove both the markers and every row that shows them: the
    runbook's custody rule covers it
  - a system with no SR-IOV-mode adapter or no logical port cannot qualify, as today
- Covered elsewhere
  - attempt custody and eligibility: #2347, #2348; whole route: #2354; selective reruns:
    #2343; runbook cutover: #2344

## Threat model

- Boundaries: one new named selection. No new endpoint, tool or credential use. The
  read-only client narrows what an existing connection can do.
- Actors: the operator and checkout are trusted. Arguments, saved results and HMC replies
  can be wrong.
- Controls: exact group, subtask and result-name match; the read-only client; quoted
  system name in the one command; strict row and label checks in the matrix and recovery.
- Out of scope: a trusted operator replacing evidence on purpose, and other writers on
  the HMC during the window.
