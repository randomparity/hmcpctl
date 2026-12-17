# Independent SR-IOV recovery

## Problem and scope

The release window requires clean recovery after each attempt. Subtask 23
runs the assignment cycle including cleanup, but the independent checker
cannot confirm it. Extend generic recovery for #2318. The existing runner
already records the connection identity, target configuration and dispatch.
Its cleanup summary cannot prove current state. A new producer or a second
release path would duplicate those responsibilities.

## Global Constraints

Python >=3.11, existing dependencies and read-only guards. Offline tests only.
Keep the release gate, public API and write authority unchanged.

## Success

Check subtask 23 in the named arm, explicit single subtask, default
selection or full group. Preserve sibling checks even if the recorded
selection contradicts its group. Require `partial=false`, declared parent
or child rows and ordered, non-repeated SR-IOV actions, including the
baseline, pre-cleanup read and cleanup conclusion. Require the exact
sequence for the recorded baseline outcome, assignment changes and
cleanup path. Require a Boolean `changed` on successful mutation tool
results. Only changed assignments earn post-cleanup grades.
Arm pass/fail remains a separate verdict.
For an interrupted attempt with a known target still report visible residue.

Match recorded HMC host, port, user and TLS setting and the system,
partition, profile, adapter, physical port and logical port to trusted
local settings before reading the target. Use two guarded calls.

1. Use the supported Python facade with the verified connection. Its
   bounded inventory reads validate raw ownership, capacity and parent
   claims before selecting the system, adapter and logical port. Check the
   inventory envelope and require one matching row with the expected physical
   parent. Only explicit `unconfigured` with both owner and both capacity
   fields present and null is clean.
   A configured port is residue, including when owned by another partition.
2. Filter `lssyscfg -r prof` by partition and profile. Require one row echoing
   both names with `sriov_eth_logical_ports` equal to `none`. One matching
   assignment is residue even if the effective port is free. Check the
   adapter, physical and logical IDs and capacity bounds before reporting
   residue. Multiple entries, mismatches and unsupported text are unreadable.

Use the existing exits. Both checks must pass for 0. Report residue with
manual inspection guidance and exit 1. Incomplete runs, failed reads,
missing or contradictory identities and ambiguous responses exit 2,
retaining confirmed findings from the other check.

## Failure model

- Actors and deployments — local operator with the private results and live environment.
- Invariants and assets — a clean decision requires fresh proof for both resources.
- Accepted failure classes — unsupported output may hold the window for manual review.
- Covered elsewhere — release qualification and hardware proof belong to #2279.

## Threat model

- Boundaries — interpret result fields and HMC replies. Use only the fixed
  facade inventory read and existing guarded MCP profile query. A failed
  inventory session, including logoff, holds the window.
- Actors — trust the local connection and target settings. Treat saved
  selectors and remote output as untrusted.
- Controls — compare typed fields, restrict names to safe ASCII tokens and
  use the runner’s lowercase hexadecimal logical ID and numeric adapter
  and physical IDs. Build calls from local values only and
  report fixed diagnostics without raw returned values.
- Outside scope — a compromised workstation or lying HMC defeats independent
  local observations. The operator controls the exclusive writer window.
