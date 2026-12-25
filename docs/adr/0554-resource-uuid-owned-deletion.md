# ADR 0554 — Delete owned storage only on checked group evidence

## Status

Accepted for [#2435](https://github.com/randomparity/hmcpctl/issues/2435). Amends
[ADR 0323](0323-decommission-deletes-owned-storage-as-journaled-effects.md) Decision 1 (which
rows make an item `ledgered_elsewhere`), Decision 2 (the group read) and Decision 3 (the two
delete checks and when a worker's delete is applied).

## Context

ADR 0323 confirms a delete when the volume group no longer lists the item. A worker takes
that from an unchecked reply, in which a missing collection and an empty one look the
same. A worker's delete also counts as applied when the client call returns, although the
call returns normally when it finds nothing to remove.

## Decision

1. Workers and the facade read an owned item's group through one checked reader, for
   planning, cleanup and replay. The reply must identify the requested group, contradict
   neither its VIOS nor its system, and hold the item's collection. Anything else is
   unreadable: the item is retained, or the delete stays open. A worker's delete reads the
   group again to edit it and posts the whole document back. It refuses that reply before
   writing if it is marked partial in its HTTP headers, is for another group, has no single
   `PhysicalVolumes` and `VirtualDisks` element, or lists the item twice in the list it
   edits. This is an option of the two client delete methods, off by default. It is not
   complete: see Consequences.
2. A worker's delete is verified by its replay check before it settles, as the facade's
   already is. It is applied only if the item is gone; otherwise it settles `uncertain`.
3. Replay checks that the saved key and target agree before it reads, and verifies the
   VIOS under the guarded system before the group. A target that does not agree needs
   attention. An applied receipt whose kind or target does not agree with its key keeps
   its ledger row and pauses the run.
4. A ledger row that is not this partition's, and has an item's kind and name but an
   unreadable VIOS or group, retains the item as `ledgered_elsewhere`.
5. Links are checked in their raw form, before a URL parser can drop characters. Direct
   and system-scoped URIs and URNs are read by the same rule: a parent they name must match.
6. Relisted mappings are looked up for every item before cleanup's first write.

## Consequences

- A worker pauses on group replies it used to accept, and resumes once they are readable.
- A media delete whose repository has gone or moved stays open, and so does one after
  which the HMC no longer lists the repository's media collection. If that lasts, the
  operator checks the image and abandons the operation.
- Apart from the refusals listed, a worker's delete does not detect that the reply it edits
  has lost or changed other contents of the group. It can post that reply back and record
  success. The write drops what the document omits, so the HMC may then drop those contents.
  Accepted here; [#2489](https://github.com/randomparity/hmcpctl/issues/2489) owns the fix,
  a comparison with the VIOS's group listing. Examples:
  - a disk delete's reply that lost its media repository, which looks like a group that
    never had one;
  - a disk delete's reply whose repository lost its image list (`OpticalMedia`). It is
    posted back and the delete is recorded as done;
  - a reply whose disk list is shortened, or empty on an image delete;
  - an image listed twice across repeated repositories or image lists;
  - an empty `PhysicalVolumes`;
  - a wrong system link, an unexpected attribute, or a name padded with spaces.
- Each worker delete costs one more VIOS read and group read, and each replayed delete one
  more VIOS read.
- Keys, kinds, targets and identities are unchanged, so saved operations still resume.

## Considered & rejected

- Leave workers on the unchecked read. judgment: a reply without a disk collection would
  still confirm a delete, which is the reported fault.
- Move workers to the facade's delete functions. judgment: they also check the VIOS's
  mappings and the group's other contents, and no live run shows a worker passing them, so
  an unrelated fault in the group could stop its cleanup.
- Check the edited reply for every caller of the client delete methods. judgment: the
  standalone delete commands are outside this change; #2489 owns them.
- Trust the worker's delete response. verified: at `28fe3ae0f`,
  `client_optical_media.py` `delete_optical_media` returns `None` without a write when
  the repository or image is not found.
- Treat a missing repository as proof that the image is gone. judgment: a moved repository
  gives the same reply for the recorded group.
- Check only that links are plain text. judgment: the client readers compare the parent
  links they use, but skip an entry link that names another group or system, so a
  contradicting reply would pass.
- Fix the link parsing in the client readers. judgment: it is the root cause, but those
  readers serve every storage command and are outside this change. Reported as follow-up.
