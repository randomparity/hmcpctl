# Network recovery finds the approved system by its UUID

[Issue #2545](https://github.com/randomparity/hmcpctl/issues/2545).

## Problem

Network recovery finds the system by name. If the name moved to another system after a run with an
approved target, recovery looks there. It can miss a network that was left, or name a wrong one.

## Scope

The change is in `scripts/live_test/recovery/network.py`. Its owner stays the same.

**Evidence.** The results file already holds the target, with the system's UUID and name. ST9 writes
only after fresh reads showed that UUID and name, so a file with writes holds the verified UUID. No
new field is saved.

**Which files.** A file has a target if the setting is not empty, its group is `network-core`, or a
row is titled `network target` or `… (approved target)`. Other files are read by name, as before.

**Check.** For a file with a target, recovery first reads the system by the UUID. It must show that
UUID and the run's system name. The name rule is `network_target.check`'s, moved to a function that both
use. The networks are then listed by the UUID. If the setting is lost, malformed or names another
system than the run, or the check fails, recovery says that the networks were not checked, makes
no further network-arm read, and exits 2. It still names what the saved rows show.

**Reads that stay by name.** They run only after the check, so the name is the verified system's:

| Read | Why by name |
|---|---|
| client adapters (`_compare_adapter`, `_check_vlan_free`) | same system; the wider move is #2382 |
| `hmc_get_system`, `hmc_list_lpars`, `hmc_list_vios` (`_rest_owners`) | they check that the name leads to one consistent system |
| `lshwres -m` (`_scsi_listing`), `hmc_list_fc_ports` | the HMC command takes a name |
| mappings and labels (called from this file) | HMC commands, compared with saved rows that hold the name |

**Cleanup.** The suggested deletion names the selector that was read: the UUID, or the name
without a target.

### Failure model

- **Actors and deployments:** an operator running recovery on a private file; one HMC that others change.
- **At stake:** a clean result although a network was left; cleanup on another system.
- **Accepted:** a name that moves during recovery; a file edited to agree with itself; a file that
  lost its group, setting and every target row. A run refused because its target named another
  system now gives exit 2, although it wrote nothing.
- **Covered elsewhere:** interrupted runs (#2394), damaged files (#2522), test comparisons (#2553),
  hardware (#2279).

## Success

- S1 (C1, C4): for both groups, a network left on the approved system is found by the UUID, and the
  cleanup names that UUID.
- S2 (C2): a moved name, an unreadable system, and a lost or malformed UUID give exit 2 and "not
  checked", with no read by name.
- S3 (C3): a file without a target, or without the setting, makes the same reads as before.
- S4 (C5): the cut-listing test fails without the slot filter.

## Validation

- `focused-test` S1, S2, S3: `tests/test_live_network_core.py`, recovery section; red before the
  change because the read uses the name. Green: `uv run --no-sync pytest --no-cov` on that file.
- `focused-test` S4: `test_recovery_cut_leftover`; red with the filter removed.
- `task-test-not-applicable`: `docs/live-testing.md`; prose without a consumer that checks it.
