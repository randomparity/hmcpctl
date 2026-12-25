# Refuse damaged links in three more VIOS readers (#2531)

## Problem

`urlparse` deletes tabs, newlines and carriage returns. Three VIOS readers parse links
themselves, so a damaged link still passes as a valid one:

- `_system_uuid_from_vios` gives the managed system a mapping create puts in its partition link;
- `_vios_native_identity` gives the managed system a VIOS command runs on;
- `_backing_target` compares a mapping's `VirtualDisk` link with its backing name.

## Scope

Each reader calls `is_plain_link`, which #2511 added, on the raw text before it parses. A damaged
link then takes the reader's existing failure path:

- `_system_uuid_from_vios` returns `None`, and the create raises its `HMCError` before the POST;
- `_vios_native_identity` raises its `HMCError` before the system name is looked up;
- `_backing_target` raises `ValueError`, which `_mapping_rows` reports as an `HMCError`.

An absent `VirtualDisk` link stays accepted. The `first` and `last` links of a volume group feed
are already refused and only gain tests. No code moves, and no signature changes. The #2511
design now names this issue as the owner of the three readers.

### Failure model

- Actors and deployments: authorized CLI, MCP and Python callers against one HMC. The HMC is
  authenticated, but its replies may be damaged. No boundary is added.
- Invariants: a damaged link in these readers does not choose the system for a mapping create or
  a VIOS command, and does not confirm a backing disk. Messages do not quote the link.
- Accepted: a command stops on a damaged link that it used to accept. No such link has been seen
  from an HMC.
- Accepted: a detach still works when the managed-system link is damaged. It does not use that
  link and already works without one (ADR 0179).
- Accepted: job, partition, adapter and profile links are read as before (#2511).
- Covered elsewhere: UUID migration (#2382, #2383), hardware runs (#2279).

## Success

1. The three readers refuse a tab, newline, carriage return, space or other non-printable
   character in the link, with their present failure types.
2. A mapping create with such a system link sends no POST. An optical unload with such a system
   or disk link sends no VIOS command.
3. Path-only and `https` links, and a mapping without a `VirtualDisk` link, work as before.
4. A volume group feed with such a character in its `first` or `last` link is refused.

## Validation

- `focused-test`, 1 and 2: `test_mapping_rmw.py` (both creates, no POST), `test_optical_load.py`
  (system and disk link, no command) and `test_mapping_inventory.py` (disk link), all in
  `tests/storage`. Red before the change: a tab, newline or carriage return is accepted.
- `focused-test`, 3: existing tests in the same files, plus a path-only system link.
- `focused-test`, 4: `test_guarded_inventory.py`. It passes before the change. A tab, newline
  or carriage return is red when the `first` and `last` check uses `plain=False`.
- `task-test-not-applicable`, the #2511 design entry: prose that no program reads.
