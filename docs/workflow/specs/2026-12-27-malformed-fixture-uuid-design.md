# Malformed fixture UUIDs and packet letter case

Issue #2589. ADR 0469 owns UUID syntax and comparison; no new ADR.

## Problem

The PCIe slot test assigns its slot before it notices that the create returned a malformed
UUID. Cleanup then refuses, so the partition keeps the slot. After a failed create, the message
hides that the run's marker was read. The virtual NIC test compares packet UUIDs as text.

## Scope

**`dedicated_pcie.py`.** A present but malformed UUID, from a structured or text reply or the
read after the create, writes a FAIL row and is dropped.

- Fixture: the create step fails, so nothing assigns the slot. Cleanup runs as for a missing
  UUID: it deletes only if the partition of that name shows this run's marker, else it prints
  its manual-recovery row. An empty UUID counts as missing.
- Probe: its create may already hold the slot. Its cleanup checks the marker and removes the
  slot. The fixture, with its own check, follows only if that succeeds.
- Failed create: `_Absence` gains a second unconfirmed value: marker read, UUID malformed. Both
  creates keep their "not confirmed absent" row, state that and delete nothing.

`bare_cec.py` shares the fixture create and cleanup and needs no edit.

**`vnic_creation_policy.py`.** `_fixture_prepared` compares `system_uuid`, and `_fixture_inputs`
`system_uuid` and `lpar_uuid`, with `same_resource`. Other fields stay exact. Digests
cover each packet's own text; requests use each packet's own spelling.

### Failure model

1. **Actors and deployments:** one operator, one live run, an HMC that may return a malformed
   UUID. The operator may write either letter case.
2. **At stake:** a slot assigned to, or a delete sent for, a partition not proven to be the
   run's own.
3. **Accepted:** a partition whose marker cannot be read stays for manual recovery. Whole saved
   records and digests compare UUIDs as text, as the guide says.
4. **Covered elsewhere:** network test #2553, hardware runs #2279.

## Success

1. A malformed fixture UUID from the three sources above leads to no assignment request.
2. That partition is deleted if name and marker match, else kept with a recovery row. The
   malformed value is not sent as a delete target, for fixture or probe.
3. After a failed create, the row says that the marker was read and the UUID is malformed.
4. The two packet comparisons accept another letter case and refuse another, missing or
   malformed UUID, even if equal on both sides.
5. Stored forms and request spellings do not change.
6. The guide stays true.

## Validation

- `focused-test`, `tests/scripts/test_pcie.py`: the three sources with own and foreign marker
  (1, 2), a malformed probe UUID (2), failed fixture and probe creates (3). Red: an assignment
  is sent, the partition stays, or the row lacks the text.
- `focused-test`, `tests/test_live_vnic_creation_policy_arm.py`: a cleanup whose packets differ
  in letter case ends CLEAN; bad values are refused (4). Red: "different context". The
  digest pin covers 5.
- Green: `uv run --no-sync pytest --no-cov` on both files and `test_live_bare_cec.py`.
- `task-test-not-applicable`, guide (6): prose.
