# Check ST40 disk names before both creation requests (#2470)

## Problem

ST40 saves a random disk name and sends the create without comparing the name with anything. A
rerun forgets a saved name after one listing without it. The VIOS is shared, so a used name can
put another client's disk at risk, and a forgotten one can leave a disk behind.

## Decision

The checks stay in `scripts/live_test/arms/storage_lifecycle.py`, which already owns both cycles.
Helpers that ST78 and other arms import do not change. No ADR: this applies ADR 0171 and ADR 0501
inside one test arm.

Before anything else, ST40 looks for a saved disk name. If there is one, it keeps the name, sends
no request at all, and says to inspect only: run the recovery script and verify who created the
disk. No listing can clear the name. The `storage` group restores the name from its results file.
`storage-core` refuses to start over an old results file, so there the runner stops first. ST40's existing start checks follow.

The mapping read takes the system UUID, VIOS UUID and VIOS partition number as given, so ST40 checks
them, and the partition UUID, before any other read. The storage runs do not save a system UUID:
ST0 never looks it up. When none is saved, ST40 gets it with `hmc_get_system` through the existing
`_discover_system_uuid` helper, which saves it and records no row. That is one more tool
call for each run, besides one mapping read for each cycle.

Each cycle then reads its own baseline and stops unless all of these hold:

| Check | Evidence |
|---|---|
| Volume group | the configured name is listed and has 1 GiB free; if the run resolved its UUID earlier, the UUID is the same |
| Volumes | `lsvg -lv` shows the configured group and every row is readable |
| Mappings | `network_mappings.read_all` accepts the VIOS, and the public list has the same mapping IDs, leaving out rows without an ID (adapters with no mapping) |
| Adapters | every row of both listings is readable, no slot repeats, and each mapped server adapter is listed with the same two slots; the test partition's mappings, and only those, name it, and its own listing has the other end |
| Client | the existing `lssyscfg` row check, unchanged |

The attach cycle's baseline must also equal the first cycle's. The first cycle continues only
after it restored everything, and writers are serialized (ADR 0171), so a difference means someone
else is changing the VIOS.

Only then is a name drawn and compared with the volumes and with the backing names in both mapping
reads. A used name stops the arm. It is not redrawn: a match on a random 32-bit name is unexpected
and needs a person. An unused name is saved, and written to the results file when the runner
provides a checkpoint, before the create request.

A failed check records a SKIP, which already holds ST42. A successful `read_all` records nothing,
because `st42_history.py` and `hardware_matrix.py` compare the exact row sequence of a clean run.

### Limits

- The configured name selects the volume group. If ST3 did not resolve it, the first cycle has no
  earlier UUID to compare.
- `read_all` refuses a mapping open to any client. ST40 therefore stops before any write on such
  a VIOS.
- An adapter without a mapping is not compared across the two adapter listings. A partition can
  hold leftovers from earlier work, and they do not affect a name. A row whose other end is open
  (`any`) is readable, but cannot match a mapping.
- The runs do not save the VIOS name, so the test partition's end is matched by its slots alone.

### Alternatives

- Record the new read as a row. It breaks saved-evidence rules that #2351 owns.
- Check names in the shared `new_name`. ST78 uses it, and its rules belong to #2464.

## Failure model

1. **Actors and deployments.** An operator runs the storage arm against a lab HMC and a VIOS that
   other partitions use, with other writers held off (ADR 0171). CI runs offline tests.
2. **Invariants and assets at stake.** Another client's disk. A saved name that marks unfinished
   work. The row sequence of a clean run.
3. **Accepted failure classes.**
   - A writer that ignores ADR 0171 between the last read and the create. No read closes that gap.
   - A safe VIOS is refused, for example because of an unknown mapping shape or a slot the HMC did
     not send. Nothing was written, and the reason is recorded.
   - A trusted HMC reports a consistent but false inventory.
4. **Covered elsewhere.** Anything after a create request is sent, including when a name is then
   forgotten, and the runbook, including how to finish with a saved name: #2410. ST78: #2464. Evidence rules and the ST42 gate: #2351.
   Hardware runs: #2279.

### Threat model

- **Boundary.** Existing HMC and VIOS replies and the saved results file enter the arm. ST40 newly
  uses `read_all`; no new actor gains access.
- **Actors.** The operator and their configured HMC are trusted. Replies can be incomplete.
- **Controls.** Whole-row patterns for listings, UUID checks before the read, and fixed skip text
  instead of the read's error text. A saved name is printed with `repr` and never sent.
- **Out of scope.** A hostile HMC.

## Success

1. A clean run sends the same writes in the same order and records the same rows as before.
2. For each check above and each of the two cycles where it can fail, a test shows that ST40 sends
   no write for that cycle or a later one, and leaves no saved name.
3. A name used by a volume, by a mapping of any client, or by a pool unit stops the cycle. The name
   is not saved.
4. A run with no saved system UUID looks it up once and completes. If the lookup fails, nothing is
   written.
5. A rerun with a saved name sends no request, keeps the name and tells the operator to inspect.
6. The saved name is in the artifacts and has been checkpointed when each create request is sent.
7. ST78's tests pass unmodified.
8. `read_all` refuses a physical volume name with extra spaces (test only).
