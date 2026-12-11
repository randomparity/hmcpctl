# 0452: Separate optical and volume-group client ownership

## Status

Accepted

## Context

The REST storage mixin handles VIOS volume groups and vSCSI mappings as well as
ISO media and File Broker operations. Those flows share whole-resource writes
and the media repository stored in a volume group.

## Decision

Compose `OpticalMediaMixin` and `StorageMixin` in `HMCClient`. The optical
mixin owns File Broker calls, optical media operations, and optical-specific
mapping creation and listing. The storage mixin owns the media repository
lifecycle, volume-group and virtual disk operations, and general vSCSI mappings.
The optical mixin uses the existing group and mapping read-modify-write
operations and their reconciliation.

## Consequences

Repository operations and wire-level checks have one implementation. Storage
callers continue to use the composed client with the existing method signatures.
The protocol for host operations still describes the shared client.

## Considered & rejected

- **Keep one mixin.** judgment: File Broker and optical changes still require
  working inside the volume-group and vSCSI implementation.
- **Give each mixin its own writes.** judgment: Two paths would maintain the
  same whole-resource and write-ambiguity rules independently.
