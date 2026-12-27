# Network recovery finds the approved system by its UUID ([#2545](https://github.com/randomparity/hmcpctl/issues/2545))

## Problem

Network recovery finds the system by name. If the name moved after a run with an approved target, it
can miss a leftover network or name a wrong one.

## Scope

**Evidence.** The results file already holds the target, with the system's UUID and name. ST9 writes
only after fresh reads showed both, so a file with writes holds the verified UUID.

**Which files.** A file has a target if the setting is not empty, its group is `network-core`, or a
row is titled `network target` or `… (approved target)`. Other files are read by name, as before. A
finished `network` file needs a row of subtask 9 and, with a target, the row of its network create or
of a stop before it; otherwise recovery exits 2 ([#2595](2026-12-27-recovery-lost-names-design.md)).

**Check.** For a file with a target, recovery first reads the system by the UUID. It must show that
UUID and the run's system name, a rule shared with `network_target.check`. The networks are then
listed by the UUID. If the setting is lost, malformed or names another system, or the
check fails, recovery says that the networks and the rest of this arm were not checked, reads
nothing more for it, and exits 2. It still reports what the saved rows show, such as labels.

**Reads that stay by name.** They run only after the check, so the name is the verified system's:

| Read | Why by name |
|---|---|
| client adapters (`_compare_adapter`, `_check_vlan_free`) | same system, just checked |
| `hmc_get_system`, `hmc_list_lpars`, `hmc_list_vios` (`_rest_owners`) | the same |
| `lshwres -m` (`_scsi_listing`), `hmc_list_fc_ports` | the HMC command takes a name |
| labels (called from this file) | compared with saved rows that hold the name |

The mapping read already uses the saved UUID.

**Cleanup.** The suggested deletion names the selector that was read: the UUID, or the name
without a target.

### Failure model

- **Actors:** an operator running recovery; one shared HMC.
- **At stake:** a leftover reported clean; cleanup on another system.
- **Accepted:** a name that moves during recovery; a file edited to agree with itself; a file that
  lost its group, setting and every target row. A run refused because its target named another
  system now gives exit 2.
- **Covered elsewhere:** interrupted runs (#2394), damaged files (#2522), hardware (#2279).

## Success

- S1 (C1, C4): for both groups, a network left on the approved system is found by the UUID, and the
  cleanup names it.
- S2 (C2): a moved name, an unreadable system, and a lost or malformed UUID give exit 2 and "not
  checked", with no read by name.
- S3 (C3): a file with no sign of a target, older files included, is read as before.
- S4 (C5): the cut-listing test fails without the slot filter.

## Validation

- `focused-test` S1–S3: `tests/test_live_network_core.py`; red because the read uses the name.
- `focused-test` S4: `test_recovery_cut_leftover`; red with the filter removed.
- `task-test-not-applicable`: `docs/live-testing.md`; prose that no program checks.
