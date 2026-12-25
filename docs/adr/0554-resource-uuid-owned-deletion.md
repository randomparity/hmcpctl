# ADR 0554 — Delete owned storage only on checked group evidence

## Status

Accepted for [#2435](https://github.com/randomparity/hmcpctl/issues/2435). Amends
[ADR 0323](0323-decommission-deletes-owned-storage-as-journaled-effects.md) Decision 1 (which
rows make an item `ledgered_elsewhere`), Decision 2 (the group read) and Decision 3 (the two
delete checks and when a worker's delete is applied).

Amended for [#2489](https://github.com/randomparity/hmcpctl/issues/2489): the check of the
edited reply in Decision 1 applies to every caller and compares the reply with the VIOS's group
listing. See the [design](../workflow/specs/2026-12-24-whole-group-write-check-design.md).

Amended for [#2510](https://github.com/randomparity/hmcpctl/issues/2510): the check also applies
to the two client methods that extend a disk or grow a repository.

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
   group again to edit it and posts the whole document back. The client refuses that reply
   before writing if it is partial, unreadable, for another group, contradicts itself, or lacks
   something that the VIOS's group listing shows. The check always applies, to every caller of
   the eight client methods that create or delete a disk, an image or a repository, extend a
   disk or grow a repository.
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
- The check of the edited reply compares two reads. It does not detect contents that both
  leave out, such as the disks of `rootvg`, which the HMC does not list, or a value that
  differs, other than the names and the group's own IDs. A change between the reads, or a
  listing that still shows an earlier delete, can refuse a write; retry it. A change after the
  second read can still be lost (ADR 0328).
- An unreadable listing, whichever of the VIOS's groups causes it, stops the write.
- If an HMC lists something that it leaves out of the group itself, writes to that group are
  refused. No listing has been captured, so this has not been ruled out.
- Each of the eight client writes costs one more read, of the group listing. It costs one VIOS
  read more if the reply names a system and the listing does not.
- Each worker delete costs one more VIOS read and group read, and each replayed delete one
  more VIOS read.
- Keys, kinds, targets and identities are unchanged, so saved operations still resume.

## Considered & rejected

- Leave workers on the unchecked read. judgment: a reply without a disk collection would
  still confirm a delete, which is the reported fault.
- Move workers to the facade's delete functions. judgment: they also check the VIOS's
  mappings, and no live run shows a worker passing them, so an unrelated fault in the VIOS
  could stop its cleanup.
- Require the reply and the listing to be equal. judgment: a listing that lags behind a create
  would refuse the next write, although the reply shows everything.
- Refuse `rootvg`, whose disks are never listed. judgment: the create and delete methods accept it
  today, and a media repository can already be in it.
- List the kinds of loss to refuse. verified: each review pass of #2435 found another kind
  (PR #2507, review record).
- Trust the worker's delete response. verified: at `28fe3ae0f`,
  `client_optical_media.py` `delete_optical_media` returns `None` without a write when
  the repository or image is not found.
- Treat a missing repository as proof that the image is gone. judgment: a moved repository
  gives the same reply for the recorded group.
- Check only that links are plain text. judgment: the client readers compare the parent
  links they use, but skip an entry link that names another group or system, so a
  contradicting reply would pass.
- Fix the link parsing in the client readers. judgment: it is the root cause, but those
  readers serve every storage command and are outside this change. #2511 did it later
  ([design](../workflow/specs/2026-12-25-plain-group-links-design.md)).
