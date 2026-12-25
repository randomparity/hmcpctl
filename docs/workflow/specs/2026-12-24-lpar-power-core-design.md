# Release power check on one directly created partition

## Problem and decision

The release needs five ST41 witnesses: `lpar.create`, `lpar.power_on`, `lpar.power_off`,
`lpar.capture_console` and `lpar.delete`. All five come from partition A, which the arm
creates directly. The arm then provisions a second partition, P, with a disk and, when one
is free, a dedicated slot. The release takes its provision and decommission witnesses from
ST73, so it needs nothing from P (#2484, under
[ADR 0463](../../adr/0463-release-evidence-reuse.md)).

Split the arm at that line. A new group, `lpar-power-core`, runs partition A. The existing
`lpar-power` group runs partition P. Both dispatch subtask 41.

Two alternatives lose. Keeping both cycles in `lpar-power` beside the core route repeats
partition A for no new proof and leaves P without a test of its own. A new subtask number
for P would change the identity of its recorded evidence and of the shared teardown rows.
[The inventory route](2026-12-24-adapter-inventory-core-design.md) needed its own number
because its recovery reads nothing. Here recovery makes the same checks for both groups, so
it never has to tell them apart.

## Routes

| | `lpar-power-core` (release) | `lpar-power` (integration) |
|---|---|---|
| Command | `live_lpar_power.py --core` | `live_lpar_power.py` |
| Runs | partition A | partition P: provision, dry run, decommission |
| Reads before and after | partitions, free processors and memory, slot owners | the same, and the VIOS mappings, adapters and volumes |
| Settings beyond the system | `HMC_AUTHORIZE_POWER_OPERATIONS` | that one, the volume group, the VLAN and the profile writer window; the dedicated slot stays optional |
| Results | `test-results-lpar-power-core.json`, fresh | `test-results-lpar-power.json` |

- The plan arm stays `lpar-power`. The release window maps it to the core group for
  preflight, dispatch, recovery and evidence.
- The core route does not look for a VIOS and does not read volumes or dedicated settings.
  Its slot-owner comparison shows that no slot moved. Partition A's steps, names, ownership
  checks, teardown and assertions do not change.
- The runner accepts the core group only with subtask 41 and its reserved result name, and
  only when no earlier output exists. `--detach-probe` stays with `lpar-power`, whose disk
  and VIOS it uses.
- Preflight reports a route as not runnable when the arm would skip it for a missing
  setting: power authorization for both, and the writer window for `lpar-power`.
- ST72, ST73 and the detach probe use helpers of this arm. Those helpers do not change.

## Evidence

The matrix admits an `lpar-power-core` document only when both hold.

- Its outcomes are the route's rows in order, all PASS: the baseline, the four create
  calls, the power, console and refused-delete steps, the five composite operations with
  their status rows, the delete, the baseline comparison and the six observations.
- Its observations are those six, passed, with `cleanup` passed and their full assertion
  sets.

A skipped, failed, repeated or missing step breaks the sequence, so generation refuses the
file. `qualify` maps `lpar-power-core` to the `lpar-power` arm and refuses an `lpar-power`
matrix by name.

## Recovery

Recovery makes the same ST41 checks for both groups and for files saved before this
change: any `hmcpctl-live-pwr-*` partition, and on each VIOS any `lppwr*` volume, any
mapping backed by one and any adapter serving such a partition. The core route creates no
VIOS object, but the wider read does not depend on the group label. It also reports a
leftover `lppwr*` volume of an earlier run, which the core route no longer looks for before
it writes. The release checklist therefore asks for a clean recovery check of those names
before the window.

Today a damaged ST41 file can read as clean, because a file without a system name selects no
check. Recovery exits 2 instead for a file that claims ST41, by subtask or by either group, when:

- the group, or a row label, is a list or an object;
- the group is one of the two but the subtasks are not exactly `[41]`;
- the system name or the volume group setting is missing, blank or not text.

It still runs every check the file allows. The configuration loader refuses a blank value
and ST41 has always saved both settings, so older files keep their current result.

## Global Constraints

Python >=3.11, existing dependencies, hosted amd64 CI on 3.11 to 3.15. Offline tests with
sanitized doubles only. The 45 operations and the plan's requirements stay fixed. No
packaged code changes.

## Failure model

- Actors and deployments
  - one operator in a serial candidate checkout, the local runner, one HMC
  - offline CI with doubles
- Invariants and assets
  - the core route writes only to the partition it created
  - a skipped, failed or missing core step never qualifies a release
  - a partition, volume or mapping under the reserved names is never reported clean
    because of damage to the file's ST41 markers listed above
- Accepted failure classes
  - an HMC that refuses the current-configuration activation cannot qualify, as today
  - a file edited by hand to remove both the group and the subtask: the runbook's custody
    rule covers it
  - a volume group setting changed in the file to another valid name, for the same reason
- Covered elsewhere
  - attempt custody and eligibility: #2347, #2348; whole route: #2354; selective reruns:
    #2343; runbook cutover: #2344

## Threat model

- Boundaries: one new named selection. No new endpoint, tool, command or credential use.
- Actors: the operator and checkout are trusted. Arguments, saved results and HMC replies
  can be wrong.
- Controls: exact group, subtask and result-name match; the caller-token check before any
  teardown write; strict sequence and marker checks in the matrix and recovery.
- Out of scope: a trusted operator replacing evidence on purpose, and other writers on the
  HMC during the window.
