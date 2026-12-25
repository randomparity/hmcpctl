# Checked group evidence for owned storage deletion (#2435)

## Problem

Decommission deletes an owned disk or image after it reads the ledger, the VIOS mappings
(checked since ADR 0553) and the volume group. The group read is not checked for a worker:
`get_volume_group` takes the first entry of the reply, and a reply without a disk
collection counts as "no such disk". Replay relies on the same count, so a partial or
misdirected reply can confirm a delete. Replay also trusts the saved target without
comparing it to the effect key.

Three smaller faults share the path. `urlsplit` drops tabs and newlines, so a parent link
whose UUID ends in a newline passes every later check. Decommission and provisioning find
the media repository through two functions. Cleanup looks for a relisted mapping inside
its write loop, so a mapping it removed for one disk looks relisted for the next one.

## Scope

`decommission/storage.py` reads an owned item's group through one checked reader, for
planning, replay and the check after a delete. `provisioning/media.py` keeps one
`repository_group`, which all callers use, and the raw link check both modules share. The
two client delete methods read the group again to edit it. They gain an option, off by
default, that refuses some faults in that reply (C1); only decommission sets it. The client
readers, `decommission/core.py`, effect kinds and the inline delete writers stay as they are.

## Global Constraints

Python >=3.11, hosted amd64 3.11–3.15, existing dependencies only. Saved formats, effect
keys, digests and wire spelling do not change. Offline verification only.

## Success

- C1. An owned item needs a readable ledger row: UUIDs for its VIOS and, for a disk, its
  group, and a name. It is retained as `ledgered_elsewhere` when a row that is not this
  partition's names it, or has its kind and name but an unreadable VIOS or group. Before a
  delete, the VIOS detail names the guarded system, and the group reply names the requested
  group and contradicts neither the VIOS nor the system. A worker's delete reads the group
  again to edit it, and writes nothing if that reply is marked partial in its HTTP headers,
  is for another group, has no single `PhysicalVolumes` and `VirtualDisks` element, or lists
  the item twice in the list it edits. The failure model states the limit of this second
  check.
- C2. A raw link is refused, before it is parsed, if it holds whitespace or a
  non-printable character, literally or percent-encoded in its path. In the
  links that remain, the segment after `ManagedSystem`, `VirtualIOServer` or `VolumeGroup`
  must be the expected UUID, and a UUID without a resource type before it must be one of
  the expected ones. Direct and system-scoped URIs and URNs are read alike. A link may end
  at a collection. The rule covers every link of the group reply. For a row of the
  repository lookup, and for the system in the VIOS detail that cleanup reads, it covers
  the SELF link and the links inside the resource; the client drops the others.
- C3. An item is absent only when a complete reply for its recorded group omits it. A
  reply that is empty, misdirected, malformed, or lacks the disk or media collection
  leaves the item retained or the delete open. After a worker's delete returns, the replay
  check runs, as it does for the facade. Unless it proves the item gone, the delete
  settles `uncertain`. Replay first checks that the saved key and target agree, then the
  VIOS, then the group. A target that does not agree needs attention, without a read.
  An applied receipt that does not agree pauses the run and keeps its ledger row.
- C4. `repository_group(hmc, vios_uuid, system_uuid)` returns the group's observed UUID
  spelling. It raises `ValueError` for zero or several repositories, as today, and
  `HMCError` for a malformed repository collection or a contradicting link. Media requests
  use the observed spelling; targets and identities keep the lowercase key.
- C5. UUIDs are compared through `hmcpctl._resource_uuid`. The six `#2366` rows for
  `decommission/operation.py` and `decommission/storage.py` leave
  `scripts/resource_uuid_sites.tsv`.
- C6. Offline tests cover saved receipts, missing and moved repositories, duplicate names,
  malformed rows, wrong parents and empty collections, for a worker and the facade.
- C7. Cleanup looks up relisted mappings for all items before its first write. Two owned
  disks with one name in two groups that share a mapping without a group link are both
  deleted. A mapping recorded as removed by an earlier run and listed again still retains
  the disk.
- C8. A test shows that decommission refuses an adapter feed that holds an adapter of
  another kind under `generator`, and fails without the feed-level half of `_check_adapter_metadata`.

## Failure model

- Actors and deployments — authorized CLI and MCP workers and inline Python callers
  against one HMC.
- Invariants and assets — no disk or image is deleted, and no delete is recorded as done,
  on partial or contradicting evidence, except for the edited reply described below.
  Interrupted operations stay recoverable.
- Accepted failure classes
  - A worker now stops on a group reply it used to accept. The operator corrects the VIOS
    or resumes later.
  - A listing with a contradicting link stops an install before its upload. The upload
    then settles `uncertain`, like any other listing error, and stays paused until the
    listing is readable.
  - If the HMC omits `OpticalMedia` once a repository is empty, the delete of its last
    image stays open. The operator checks the image and abandons the operation.
  - A truthful link form that C2 does not list is refused. Every link inside a VIOS or
    group in `tests/fixtures/live` passes. The only group capture has no disks,
    repository or parent links, and there is no capture of a group listing, so those
    parts rest on constructed replies.
  - A group reply without a parent link is accepted, because the capture has none. The
    request path and the VIOS detail then carry the parent evidence.
  - State can change between a read and a write. The worker's delete sends `If-Match`,
    which the HMC may ignore (ADR 0328).
  - Apart from the refusals listed in C1, a worker's delete does not detect that the reply it
    edits has lost or changed other contents of the group. It can post that reply back and
    record success, and the HMC may then drop what the reply omits. #2489 owns the fix, a
    comparison with the group listing. Examples:
    - on a disk delete, a lost media repository, which looks like a group without one;
    - on a disk delete, a repository that lost its image list (`OpticalMedia`). The delete
      is recorded as done;
    - a reply whose disk list is shortened, or empty on an image delete;
    - an image listed twice across repeated repositories or image lists;
    - an empty `PhysicalVolumes`;
    - a wrong system link, an unexpected attribute, or a name padded with spaces.
  - A mapping whose backing is of another kind, has a disk's name and has no group link is
    still ignored, as #2434 disclosed.
- Covered elsewhere — final inventory (#2378), device fingerprints (#1889), the general
  ledger (#2396), complete checks of every edited group reply, standalone deletes included
  (#2489).
- Not covered — the client readers still drop control characters when other storage
  commands use them. This is reported as a follow-up and has no issue yet.

## Threat model

- Boundaries — existing HMC replies, ledger rows and saved effects. None added or widened.
- Actors — the HMC is authenticated, but its replies may be partial or inconsistent. A
  ledger row or saved effect may be malformed.
- Controls — C1 to C3, under the existing XML limits. Errors never quote the refused
  link.
- Outside scope — an HMC that is consistently untruthful, and replacement of the whole
  local store.
