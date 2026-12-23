# Disk and installer media replay during reconfiguration

Issue #2398 applies ADRs 0168, 0321, 0322, 0392 and 0469 to the reconfiguration
worker. A filtered listing can hide a second client using the same mapping ID.
A spelling difference in a saved UUID can also make a write look absent.

## Global constraints

Python 3.11 through 3.15, amd64 CI. Keep the locked dependencies, exact names,
selector and authorization rules, request spelling and existing journal format.
Use offline tests only.

## Success

- C1. Inspect the unfiltered VIOS disk mapping inventory. A repeated nonempty
  adapter/target ID is ambiguous across backing names and clients in either order.
  Require a single identifiable virtual disk mapping to the guarded partition for
  detach, both at planning and at the operation's last listing before deletion.
  An unreadable client, a conflicting kind or an unidentified matching mapping
  cannot show absence. Leave an uncertain effect open on ambiguous evidence.
- C1. For map recovery require a unique matching client, disk and supplied group
  evidence. For unmap require the recorded ID if present. A changed ID, a reused
  ID or a conflicting client does not establish success or authorize retry.
  A readable absence permits map retry or confirms unmap. Keep other names
  distinct. An ambiguous optical listing cannot settle an uncertain detach.
- C2. Compare validated partition, VIOS and volume group UUIDs by key at the
  operation guard, admission, plan, classifier and retry boundaries. Match effect
  keys and kinds exactly and parse target wrappers separately. Check disk creation
  against the same scoped group identity as planning. Keep media names exact and
  preserve historical plans with absent optional legs. Reuse the existing ledger
  and receipt paths without rewriting stored values, lookup keys or digests.
- C3. Remove the seven migrated inventory rows. Test offline with mixed case,
  distinct targets and inconclusive observations on both sides of a lost reply.

## Failure model

- Actors and deployments — authorized operators using the logical operation
  engine against a managed system and its VIOS, including interrupted operations.
- Invariants and assets — avoid detaching another mapping, repeating an uncertain
  write or attributing a disk to the wrong operation. Preserve recovery evidence.
- Accepted failure classes — a duplicated ID can stop an otherwise unrelated
  detach on that VIOS because the listing contradicts the identity contract.
  Unmapped adapters and unloaded drives alone do not identify disks. The
  exclusive writer window still matters between observation and mutation.
- Covered elsewhere — #2396 owns the store, #2397 provisioning and #2399
  decommission. The grouped reader (#2430) validates the XML before projection.
  ADR 0168 governs mapping ID extraction and the client's final ID and LPAR check.

## Threat model

- Boundaries — existing selectors, local ledger and journal, VIOS and optical
  inventories, and delegated writes. No added or widened boundaries.
- Actors — trust local storage integrity and the authenticated connection.
  Treat caller selections and inventory details as unverified evidence.
- Controls — retain specialist authorization and scoped resolution. Reconcile
  the guard, recorded step and live evidence before trusting a retry. Preserve
  operation refusals and report uncertainty without including raw inventory.
- Outside scope — changes by concurrent writers require the existing exclusive
  window. No new hardware identity evidence, credentials or access paths.
