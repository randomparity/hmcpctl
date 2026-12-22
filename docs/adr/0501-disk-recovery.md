# ADR 0501. Disk recovery across changing inventories

## Status

Accepted for the read-only recovery scope of #2409.

## Context

A disk named like a test volume can belong to another writer. A partition read can
show it on an already counted adapter after a VIOS-wide read showed no match.

## Decision

Share private group and mapping checks in the storage lifecycle module. Keep the
decision about residue in recovery. Report the union of matching mapping IDs and
backing names across existing reads. A match warrants inspection only, including
when another read shows the target as empty. Preserve findings on unreadable input.

## Consequences

A transient match needs operator attention. Neither a name nor this report proves
ownership. Execution still needs separate proof before writing (#2410).

## Considered & rejected

- Leave the checks alone. verified: at c8db7a0ce, `sed -n '493,520p'
  scripts/live_test/recovery/storage.py` shows removal advice from a name alone.
- Trust the last complete read. judgment: losing an earlier match could lead an
  operator to remove a disputed device.
- Add a new inventory read. judgment: another observation cannot settle ownership.
