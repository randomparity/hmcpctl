# ADR 0553 — Settle decommission unmaps on checked VIOS mappings

## Status

Accepted for [#2434](https://github.com/randomparity/hmcpctl/issues/2434). Amends
[ADR 0323](0323-decommission-deletes-owned-storage-as-journaled-effects.md) Decision 2 and the unmap check of
[ADR 0320](0320-decommission-is-a-journaled-operation.md) Decision 4.

## Context

The inline facade checks grouped VIOS storage before use. Workers do not, although both
plan, clean up and replay from it. A mapping ID is an adapter and target name pair
([ADR 0168](0168-vscsi-mapping-adapter-target-identity.md)), so the HMC can give it to another client.

## Decision

1. Workers and the facade read VIOS mappings through one checked reader for planning,
   cleanup and replay. A refused VIOS blocks the unmap and leaves a saved one open.
2. A backing element may hold one link, to its volume group on the VIOS that was read.
   Any other link refuses the VIOS before mappings are filtered by kind or name.
3. A server adapter without a client, target or storage is not a mapping. It has no
   effect on the unmap or on cleanup.
4. An unmap is confirmed only when its mapping ID is absent. If another client now holds
   the ID, the unmap needs attention.
5. If an unmap is recorded as applied and its mapping is listed again for the same
   client, decommission stops. It does not skip the write or repeat it.

## Consequences

Workers now stop on a VIOS reply they used to accept, such as one where another
partition's mapping has no target name. Resuming after the VIOS is corrected continues
the operation. After Decision 4 or 5 the operator inspects the mapping, and may have to
remove it with `hmc_detach_storage_mapping` or abandon the operation.

## Considered & rejected

- Check backing links only in cleanup. judgment: planning and replay would still accept
  a reply that cleanup refuses.
- Count a physical volume's link as a reference to the linked disk. judgment: the reply
  contradicts itself about the backing, so neither reading is safe to delete on.
- Read an ID held by another client as a completed unmap. judgment: it shows that the
  name pair was reused, or that the client link is wrong, and the reply cannot say which.
- Keep refusing a VIOS with an unmapped server adapter. verified: at `8f10e3130`,
  `_vscsi_detach_inventory` on the `rest-vios-scsi-mapping-unmapped-adapter` capture
  returns "has an unverified vSCSI client UUID", which blocks every decommission there.
