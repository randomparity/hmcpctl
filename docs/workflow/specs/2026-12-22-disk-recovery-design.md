# Inspect possible run disks during ST40 and ST78 recovery

## Problem

A partition mapping can change without changing its server adapter. Counting adapters
loses that evidence. A matching name alone cannot authorize cleanup.

## Global Constraints

Python 3.11 minimum, existing dependencies, CI on Ubuntu amd64 with Python 3.11–3.15.
Use exact names and the existing hpctl plus eight lowercase hex digits rule.
Preserve ADR 0240, ADR 0171 writer serialization, ADR 0463 and the #2279 hardware hold.
Offline checks only. No new calls, public contracts, persisted fields or execution changes.

## Scope

Implement [ADR 0501](../../adr/0501-disk-recovery.md) inside the existing partition
checker. Replace the recovery-only filter in the lifecycle arm with private checks
usable by #2410. Keep the permissive volume reader for its existing execution and
other recovery callers. Do not change ST42, the 45/46/58 release sets or release routing.

## Success

- C1. Require the selected group line and full LV header. A header alone in that group
  is empty. Check row shape, numeric counts, state and unique names. Preserve observed
  names from valid rows in that group if another row fails.
- C2. During storage recovery check each storage mapping reply already read for the
  VIOS, adapters and recorded ST71 devices. Require adapter/target IDs and explicit
  backing kind and name, either both null or a supported kind with a name. Retain
  distinct ID and run-name pairs across reads, including valid rows beside bad ones.
  An invalid row cannot establish a clean result. Count adapters separately.
- C3. Report observations for inspection. Suppress removal advice for a disputed
  target across adapters, including ST71 empty devices and mounted optical mappings.
  Keep guidance for independent targets and preserve adapter findings.
- C4. Exercise real offline CLI reporting. Verified clean exits 0, residue 1, unreadable
  evidence 2 with confirmed findings. Preserve calls, their order and read-only guard.

## Failure model

- Actors and deployments. Operators run recovery against a VIOS. CI exercises offline replies.
- Invariants and assets at stake. Retain observed matches and protect possibly unrelated disks.
- Accepted failure classes. A coherent but stale or silently truncated reply cannot be
  detected if no existing read exposes it. A transient match may require extra inspection.
- Covered elsewhere. #2410 and #2401 own writes. #2382 owns broader identity checks.
  Storage tool maintainers own the projection from raw HMC data.

## Threat model

- Boundary inventory. Existing saved selectors and tool projections enter local recovery.
  The operator reads the report. No boundary added or widened.
- Actor model. Trust the local operator and existing tool dispatch. Treat returned inventory
  as fallible and names as insufficient proof of ownership.
- Controls. Keep the command guard and validated selectors. Check the listing and projection
  before admitting absence. Emit bounded diagnostics and inspection advice for disputed
  devices. Keep untrusted disk data out of removal commands.
- Outside scope. Compromised transport and deliberately falsified but coherent data require
  independent operational verification under ADR 0463.
