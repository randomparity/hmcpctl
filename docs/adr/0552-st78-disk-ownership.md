# ADR 0552 — Require creation proof before ST78 changes a disk

## Status

Accepted for [#2401](https://github.com/randomparity/hmcpctl/issues/2401).

## Context

ST78 creates a scratch virtual disk, extends it and deletes it on a live VIOS. It
decided the deletion from the disk's name alone, and it also deleted when the listing
after the create could not be read. With a refused create, either path can delete a
volume the run did not create. A deleted volume cannot be recovered.

A create call's status is not proof on its own either: an accepted VolumeGroup write
can return nothing to confirm, and a failed one can still have had effects (#779).

## Decision

ST78 owns a scratch disk only when all three hold:

1. a complete baseline listing of the configured volume group does not hold the name;
2. the HMC accepted this run's create in that group;
3. a complete listing of the group after the create holds the name.

A listing is complete only when it passes the check recovery already uses
([ADR 0501](0501-disk-recovery.md)): the group's own heading, the full header, and
only well-formed, distinct rows.

- Without all three, ST78 neither extends nor deletes. If the create failed and a
  complete listing does not hold the name, there is no disk to keep, and the arm skips.
  In every other case it keeps the name in the run's artifacts, reports the
  state as unresolved, and stops before the media repository.
- The deletion goes to the volume group that received the create, even if a later read
  resolves the configured name to another group.
- Every piece of ST78's advice about a disk that may remain is to inspect it. The arm
  never prints a delete command.
- The rule lives in the ST78 scenario. ST40's behavior and shared helpers are unchanged.

## Consequences

- A disk the run did create stays on the VIOS when its proof is incomplete. The operator
  removes it after inspection. Recovery still finds it by its name prefix.
- A failed deletion of a proven disk also stops the arm and no longer suggests a command.

## Considered & rejected

- **Delete when the name is listed, as before.** verified: at 325c33631 the deletion
  condition in `_Resize.disk` is `created is None or self.name in created`, with no
  reference to the create's status.
- **Trust an accepted create when the listing fails.** judgment: a leftover scratch disk
  costs one inspection, and a wrong deletion cannot be undone.
- **Move the rule into the shared ST40 scenario now.** judgment: #2410 owns ST40's
  ownership rule, and its mapping steps need a different one.
- **Compare the disk's `lslv` identifier before each change.** judgment: one more read
  that can fail, for a name already proven absent before the accepted create.
