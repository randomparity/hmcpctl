# Check the volume group reply before a whole-group write (#2489, #2510)

## Problem

Six client methods read a volume group, edit the reply and post the whole group back: create
and delete of a virtual disk, an optical image and a media repository. The write drops what
the document omits. Two of the six have an opt-in check that only decommission turns on, and
that check cannot tell a reply that lost contents from a group that never had them.

## Scope

One function, `editable_group` in `client/inventory.py`, checks a group reply against the
VIOS's group listing. One client method, `_editable_group`, reads the listing, then the group,
and calls it. The six methods read through it. `inventory.py` is the owner because the strict
reply reader and the facade's detail-against-listing checks are already there, and
`volume_group_inventory.py` and `volume_group_lifecycle.py` cannot import it without a cycle.

The `require_complete` options and the unchecked read they switched off are removed. The live
`If-Match` probe also calls `_get_vg_raw_xml`; its read becomes strict and needs no edit. Adding
or removing a group's physical volumes keeps its present check. The facade's delete functions
keep theirs. "The six methods" below always means the six named above.

Since #2510 the two growth methods, `extend_virtual_disk` and `resize_media_repository`, also
read the group they edit through `_editable_group`, in their shared `_grow_group_size`. C7
covers them. Their read after the write stays on `_get_vg_raw_xml`: it is not written back, and
a failure there must say that the change may have been applied. That reader is stricter:
it accepts only the PowerVM content type and ignores the reply's HTTP character set. A reply
that only `_editable_group` can read is therefore written, then reported as possibly applied. As
in the six methods, a wrong character set in the HTTP header can alter non-ASCII text in the
posted group. No captured group reply has either form.

## Global Constraints

Python >=3.11, hosted amd64 3.11–3.15, existing dependencies only. Tool schemas and the
posted document do not change. Offline verification only.

## Success

- C1. Each of the six methods refuses, before its POST, a reply marked partial in its HTTP
  headers or by a `next` or `prev` link in the document, one that is not a readable group, and
  one for another group or VIOS. The message names the group and the reason, says that nothing
  was written, and says to retry or inspect.
- C2. Everything the listing shows for the group must be in the reply:
  - a listed physical volume, disk, repository or image must be there under its name;
  - each other listed element must be there, inside the same parent;
  - an element with text in the listing must have text in the reply.
  The group's own name, serial number and device ID must also be the listing's, and no other
  listed group may share its serial number or device ID. No other text is compared, only its
  presence. Nor are `Metadata`, attributes, or the group's two parent links, which C3 checks.
  The reply may show more than the listing. A group that is not listed is refused.
- C3. Whatever the listing shows, the reply is refused if it has: no physical volume; a
  second list of one kind, or more than one repository; one name twice among its physical
  volumes, disks or images; one device ID twice among its images; an attribute outside those
  the HMC is known to send; a group, volume, disk, repository or image name padded with
  whitespace; or a system link that differs from the listing's. If only the reply names a
  system, the VIOS's own record must name the same one. A reply without a system link passes:
  the captured group has none.
- C4. On a complete reply the POST body and headers are unchanged. An absent item still gives
  404 for a disk, `None` for an image or repository, and the existing entry for a repository
  that already has the requested size.
- C5. Neither client delete method takes `require_complete`; decommission calls them plainly.
- C6. Tests run each refused reply through each method it applies to and check that no POST
  is sent. The captured group, alone and with the captured repository, passes all of C1 to C3.
- C7. The two growth methods refuse, before their POST, each reply that C1 to C3 refuse, with the
  same message. That check comes first, after the range check of the target. The refusals for
  a missing `ETag`, `rootvg`, the disk or repository, and the size follow it with their own
  messages, so a reply with both faults now gets the group check's message. A listing
  that cannot be read stops both methods with that read's own error, as it does the six. On a
  complete reply the POST and the check after it are unchanged. C6 applies to both methods.

## Failure model

- Actors and deployments — authorized CLI, MCP and Python callers, and decommission and
  reconfiguration workers, against one HMC.
- Invariants and assets — none of the eight methods drops a disk, image, repository or physical
  volume that the listing shows because the edited reply did not. Normal groups stay editable.
- Accepted failure classes
  - Contents missing from both reads are not detected. This includes the disks of `rootvg`,
    which IBM documents as never listed, and a group that shows no `VirtualDisks` element in
    either read: a create adds the element, as it does today. IBM also says that no operation
    can be performed on `rootvg`, and the growth methods refuse it (ADR 0399). The six methods
    accept it today, and C4 keeps that: a media repository can already be in `rootvg`.
  - The two reads are not one snapshot. A change between them can cause a refusal; the
    message says to retry. So can a listing that still shows an item deleted earlier. A
    decommission or reconfiguration run records such a refusal as `uncertain`, pauses, and
    settles it from a fresh read when it resumes. A change after the second read is the
    ADR 0328 limit.
  - If an HMC shows something in the listing that it leaves out of the group itself, every
    write to that group is refused. The message names the element. No
    group listing has been captured, so this rests on constructed replies.
  - An unreadable listing, whichever of the VIOS's groups causes it, stops the write. The
    standalone commands already need that listing to select the group. A decommission disk
    delete did not, and now does.
  - A reply that shows more than the listing, or another value outside the names and IDs in C2,
    is posted as read. The group's own reply is the later read, so a difference is not evidence
    of a loss.
- Covered elsewhere — other decommission behavior (#2435), hardware runs (#2279).
- Not covered — these readers drop a tab or newline in a parent link before they compare it.
  This was already reported as a follow-up of #2435.

## Threat model

- Boundaries — existing HMC replies. None added or widened; one more listing read per write.
- Actors — the HMC is authenticated, but its replies may be partial or inconsistent.
- Controls — C1 to C3, under the existing XML limits. Rows are matched by name through an
  index, so a large group costs time in proportion to its size.
- Outside scope — an HMC that tells the same untruth in both reads.
