# Probe cleanup compares the saved UUID

Issue #2598. ADR 0469 owns UUID comparison; no new ADR.

## Problem

`_cleanup_probe_partition` in `dedicated_pcie.py` checks this run's marker on the partition with
the probe's name, but deletes by the UUID saved from the create. It never checks that both mean
one partition. If the HMC had returned another partition's UUID, that partition could be deleted.

## Scope

The function takes its first read from `_read_dedicated_state`, as Guard A of the main cleanup
does. That read returns the profile's slots, the UUID and the marker of the partition with the
probe's name. It replaces the separate description and first profile reads, and adds two
read-only calls: the partition and the slot list.

- Marker differs: refused as today.
- UUID saved, and `same_resource` finds no match with the live one: a FAIL row, "probe uuid
  mismatch", and no write. The row names the partition, the slot, both UUIDs and the manual steps.
- No UUID saved: deleted by the checked name, as today.

A refusal keeps `probe_created` set, so no fixture is created and the final cleanup tries once
more, as after every other refusal of this function. The delete keeps the saved spelling.

The main cleanup does not change. The bare-CEC test shares only that and creates no probe.

### Failure model

1. **Actors and deployments:** one operator, one live run, one HMC.
2. **At stake:** a delete or slot removal on a partition not proven to be the run's own.
3. **Accepted:**
   - The reads and the slot removal go by name; the HMC command for the removal takes no UUID. A
     partition that gets this name between them is not noticed. The main cleanup has the same gap.
   - The main cleanup reads again just before its delete; this one does not. With a saved UUID the
     delete still reaches only the compared partition. Without one it goes by name, as today. A
     slot added after the last profile read is not noticed.
   - A probe whose UUID stays unreadable is left for manual recovery.
4. **Covered elsewhere:** other pieces of #2383 (#2553), hardware runs (#2279).

## Success

1. A saved UUID that matches in another letter case: slot removed, probe deleted.
2. Marker matched, UUID saved, and the live one different, malformed, missing or unreadable: no slot
   removal and no delete is sent for the probe, and the row above is written.
3. No saved UUID: the probe is deleted by name after the marker check.
4. The guide stays true.

## Validation

- `focused-test`, `tests/scripts/test_pcie.py`: a probe cleanup test with each live UUID of 1 and 2.
  Red: the probe is deleted despite the mismatch.
- `focused-test`, same file: the existing text-reply and malformed-reply probe tests cover 3, with
  a live UUID that differs from the one in the text.
- Green: `uv run --no-sync pytest --no-cov tests/scripts/test_pcie.py
  tests/scripts/test_live_bare_cec.py`.
- `task-test-not-applicable`, guide (4): prose, and no statement in it changes.
