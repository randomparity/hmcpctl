# Match UUIDs in any letter case when a creation has start options (#2533)

## Problem

After a create with a start option, `operations/lpar/creation/start.py` compares UUIDs as text.
If two HMC replies spell one UUID in different letter case, the check fails and the new
partition stays behind.

## Scope

Three functions in `start.py` compare UUIDs by `resource_uuid_key`; every other field stays exact:

- `confirm_start_created`, after the create: the new partition against the inventory and a
  fresh read;
- `recheck_start_controllers`, at admission, just before the create and again after it: each
  selected controller against the same two sources;
- `_power_set`, after the create: each controller link against the two paths it may have.

Two inventory rows whose UUIDs differ only in case are already refused as ambiguous, and stay so.
Keys are only compared. Requests and returned records keep the HMC's spelling.

The boot-start live test does not change. It gains a test for its own controller check, and its
guide says which power controller case can run. No owner, caller or signature changes.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC. No trust
  boundary is added.
- Invariants: a partition or controller with another UUID, name, number or kind is never
  accepted as the selected one. An accepted link names the configured HMC and an admitted
  controller.
- Accepted: whether an HMC accepts another letter case in a request path is not tested. Each
  partition read sends a spelling that the HMC gave.
- Covered elsewhere: profile links and other writes (#2383), hardware runs (#2279).

## Success

1. A create with a start option completes when the replies spell the new partition, its
   controllers or the system in different letter case.
2. The three functions refuse a different, missing, malformed or duplicated resource with their
   present failure types.
3. Their reads send the spelling from the reply that named the resource.
4. A test fails when the live test's controller check is removed.
5. The guide names the power controller case that fits the limits: an AIX/Linux create, with a
   65536-byte response cap, whose one controller is the only original partition and has no
   saved profile.

## Validation

- `focused-test`, 1 to 3: `tests/lpar/test_start_creation.py`, before and after the create.
  Case variants are red before the change. Real differences pass before it, and are red when the
  matching comparison is removed.
- `focused-test`, 4 and 5: `tests/test_live_lpar_boot_start_arm.py` runs that case within the
  real limits. It passes before the change, and is red when the controller check is removed.
- `task-test-not-applicable`, the guide sentence: prose that no program reads.
