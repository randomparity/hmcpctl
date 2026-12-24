# ADR 0553 — Settle decommission unmaps on checked VIOS mappings

## Status

Accepted for [#2434](https://github.com/randomparity/hmcpctl/issues/2434). Amends
[ADR 0323](0323-decommission-deletes-owned-storage-as-journaled-effects.md) Decision 2, and
[ADR 0320](0320-decommission-is-a-journaled-operation.md) Decision 4 (the unmap check) and
Decision 7 (the warnings of a rebuilt result).

## Context

The inline facade checks grouped VIOS storage before use. Workers do not, although both
plan, clean up and replay from it. A mapping ID is an adapter and target name pair
([ADR 0168](0168-vscsi-mapping-adapter-target-identity.md)), so the HMC can give it to another client.

## Decision

1. Workers and the facade read VIOS mappings through one checked reader for planning,
   cleanup and replay. A refused VIOS blocks the unmap and leaves a saved one open.
   Cleanup and replay do not check virtual fibre channel rows, which no unmap touches.
2. A backing element may hold one link, to its volume group on the VIOS that was read.
   Any other link refuses the VIOS before mappings are filtered by kind or name.
3. A server adapter without a client, target or storage is not a mapping. It has no
   effect on the unmap or on cleanup, unless its slots contradict another adapter's.
   The checked reader then refuses the VIOS.
4. An unmap is confirmed only when its mapping ID is absent. If another client now holds
   the ID, the unmap needs attention.
5. If an unmap is recorded as applied and its mapping is listed again for the same
   client, decommission stops and names the mapping. It does not skip the write or
   repeat it.
6. A result rebuilt from the journal keeps the warnings of the stored inventory it
   already takes its blast radius from.

## Consequences

Workers now stop on a VIOS reply they used to accept, such as one where another
partition's mapping has no target name. Resuming after the VIOS is corrected continues
the operation. The stops of Decisions 4 and 5 need an operator:

- Decision 4: the mapping belongs to another client and stays. Confirm its owner, then
  abandon the operation and start a new one.
- Decision 5 before the partition is deleted: detach the mapping with
  `hmc_detach_storage_mapping`, then resume.
- Decision 5 during cleanup: that tool needs the deleted partition. Remove the mapping on
  the VIOS and resume, or abandon and keep the disk and its ledger row.

## Considered & rejected

- Leave workers on the unchecked read. judgment: a partial reply could still confirm an
  unmap, which is the reported fault.
- Skip or repeat an applied unmap that is listed again. judgment: a skip, as today,
  deletes the partition with a mapping in place, and a repeat writes twice under one
  recorded effect.
- Check backing links only in cleanup. judgment: planning and replay would still accept
  a reply that cleanup refuses.
- Count a physical volume's link as a reference to the linked disk. judgment: the reply
  contradicts itself about the backing, so neither reading is safe to delete on.
- Read an ID held by another client as a completed unmap. judgment: it shows that the
  name pair was reused, or that the client link is wrong, and the reply cannot say which.
- Keep refusing a VIOS with an unmapped server adapter. verified: at `8f10e3130`,
  `_vscsi_detach_inventory` on the `rest-vios-scsi-mapping-unmapped-adapter` capture
  returns "has an unverified vSCSI client UUID", which blocks every decommission there.
