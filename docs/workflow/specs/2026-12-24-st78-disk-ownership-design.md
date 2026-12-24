# Require creation proof before ST78 extends or deletes a disk

## Problem

`_Resize.disk` in `scripts/live_test/arms/storage_resize.py` deletes the scratch name
when it is listed or when the listing after the create fails, whatever the create
returned. After a refused create this can delete an unrelated volume (#2401).

## Global Constraints

Python 3.11 minimum, existing dependencies, CI on Ubuntu amd64 with Python 3.11–3.15.
Offline work only; the #2279 hold stays. ST40, its shared helpers, recovery, the
repository growth steps, release routing and UUID handling do not change.

## Design

Implements [ADR 0552](../../adr/0552-st78-disk-ownership.md) inside `_Resize`, which
keeps extending ST40's `_Scenario`. The current owner stays; no caller migrates.

- `volumes` is overridden for ST78 to return names only from a complete listing, using
  `_selected_volumes`, the check recovery uses. The command sent is the same. The
  baseline, post-create, post-cleanup and restored-name reads all go through it.
- `disk` skips without a create when the drawn name is in the baseline, and forgets it.
- The disk is proven only when the create was accepted and a complete listing after it
  holds the name. Then ST78 extends and deletes it. Every other combination of create
  status and post-create listing is unresolved.
- Unresolved means no extend, no delete, the name kept in `storage_disk_name`, and one
  `MANUAL RECOVERY REQUIRED` row whose advice is to inspect.
- The free-space read after the extend resolves the volume group again. If its UUID is
  not the one that received the create, the disk becomes unresolved and is not deleted.
- `delete_command`, which the shared `delete` helper prints for a disk that may remain,
  is overridden to return the inspection advice.
- A name restored from an earlier document gets an ST78 check in place of
  `_clear_restored_disk`, whose text says the disk was created by the run and must be
  removed. It stops the arm unless a complete listing lacks the name.

  > **Amended by #2464** (2026-12-24). **"It stops the arm unless a complete listing lacks
  > the name" no longer holds**, and there is no restored-name read. The check always keeps
  > the name and stops the arm, because the listing can be from another VIOS or volume group.

- The repository step is skipped while `storage_disk_name` is still set.

## Success

- C1. An unreadable or incomplete baseline, or a baseline holding the drawn name, sends
  no create, extend or delete.
- C2. In the three cases of the issue (volume listed in the baseline, appearing after it,
  present while the post-create listing fails) with a refused create, no extend or
  delete is sent and the fake group's volumes are unchanged.
- C3. Each unresolved case (failed create with the name listed or absent, accepted create
  with the name absent, unreadable or incomplete listing, changed group) keeps the name in
  the artifacts, sends no later mutation including the repository growth, and prints
  inspection advice without `delete-disk`. The same advice applies when a proven disk's deletion is unconfirmed
  and when a restored name may still exist.
- C4. The proven path still extends, confirms and deletes; a failed extend still deletes.
- C5. Tests run these through `exercise_vdisk_resize` with the scripted HMC.

## Failure model

- Actors and deployments. One operator runs the named arm against one VIOS and
  serializes writers to its volume group (ADR 0171). CI runs the offline tests.
- Invariants and assets at stake. Volumes the run did not create, and the evidence an
  operator needs to find one it did.
- Accepted failure classes.
  - A listing cut exactly between rows looks complete. It can only hide a row; the
    client also refuses a create or an ambiguous deletion by name in its own fresh read.
  - Another writer replacing the proven disk with one of the same random name before the
    deletion is excluded by the serialized-writer rule.
- Covered elsewhere. ST40 ownership: #2421, #2410. Mapped-disk guard on deletion: the
  delete tool. Leftover detection: `scripts/live_test_recovery.py` (ADR 0501).

## Threat model

- Boundary inventory. Existing: tool replies and a restored results document enter the
  arm. None added or widened.
- Actor model. Trust the operator and the tool dispatch. Treat listings as fallible.
- Controls. The complete-listing check gates each decision. Names in advice are the
  run's own or a restored one, printed as text and never sent in a command.
- Out of scope. A compromised HMC returning coherent false data.
