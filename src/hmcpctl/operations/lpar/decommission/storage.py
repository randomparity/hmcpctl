"""``delete_owned`` storage cleanup for ``hmc_decommission_lpar`` (ADR 0192, ADR 0323).

Ownership is the ADR 0190 resource ledger and nothing else: a disk or medium is a
candidate only when a ledger entry names it for the decommissioned partition, and it is
deleted only when one read pass over every VIOS shows no mapping to another client.
Messages name UUIDs and resource names only (``engine`` module note).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Protocol

from hmcpctl import _api_xml
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client import inventory as wire
from hmcpctl.client.client_storage import mapping_lpar_uuid, storage_mapping_id
from hmcpctl.client.core import HMCClient
from hmcpctl.client.volume_group_lifecycle import _scoped_group_link, group_system
from hmcpctl.documents.storage import storage_items
from hmcpctl.errors import HMCError, HMCTLSFingerprintError, HMCValidationError
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.engine import (
    Classification,
    EffectNotApplied,
    OperationContext,
)
from hmcpctl.operations.logical.models import EffectRecord
from hmcpctl.operations.lpar.decommission.core import (
    EFFECT_KINDS,
    DecommissionStorage,
    Write,
    _grouped_detail,
    _records,
    _text,
    checked_sources,
    checked_storage_detail,
    relisted,
    unmap_key,
    unmap_target,
)
from hmcpctl.operations.lpar.provisioning.media import (
    check_links,
    link_targets,
    repository_group,
)
from hmcpctl.operations.lpar.workflow_contract import DISK_LEDGER, MEDIA_LEDGER
from hmcpctl.xmlutil import leaf_text

ClientFactory = Callable[[str, str], AbstractAsyncContextManager[HMCClient]]
# Persisted contract (ADR 0323 Decision 3): never change while an operation can be open.
DELETE_KINDS: Mapping[str, str] = {
    DISK_LEDGER: "vios.virtual_disk_delete",
    MEDIA_LEDGER: "vios.optical_media_delete",
}
_LEDGER_OF = {kind: ledger for ledger, kind in DELETE_KINDS.items()}
_STORAGE_SECTIONS = {
    "VirtualDisk": ("DiskName", DISK_LEDGER),
    "VirtualOpticalMedia": ("MediaName", MEDIA_LEDGER),
    "PhysicalVolume": ("VolumeName", None),
    "LogicalUnit": ("UnitName", None),
}
INCOMPLETE = "inventory_incomplete"


@dataclass(frozen=True)
class OwnedItem:
    """One ledgered disk (``vg_uuid`` set) or medium (``vg_uuid`` None) of a partition."""

    kind: str
    vios_uuid: str
    name: str
    vg_uuid: str | None = None

    def identity(self) -> dict[str, str]:
        """The ADR 0313 Decision 6 identity, which the ledger rows hold."""
        if self.kind == DISK_LEDGER:
            return {
                "vios_uuid": self.vios_uuid,
                "vg_uuid": self.vg_uuid or "",
                "disk_name": self.name,
            }
        return {"vios_uuid": self.vios_uuid, "media_name": self.name}

    def entry(self, **extra: str) -> dict[str, str]:
        return {"kind": self.kind, **self.identity(), **extra}


@dataclass(frozen=True)
class Plan:
    """An item the pass found deletable: its group, as spelled for a request, and this
    partition's mappings to it."""

    item: OwnedItem
    vg_uuid: str
    unmaps: tuple[str, ...]


@dataclass(frozen=True)
class Assessment:
    plans: tuple[Plan, ...]
    retained: tuple[dict[str, str], ...]


class CleanupJournal(Protocol):
    """The journal cleanup writes through; ``OperationContext`` is one."""

    verify_writes: frozenset[str]

    def recorded(self, key: str) -> EffectRecord | None: ...

    async def effect(
        self, key: str, kind: str, target: str, write: Write
    ) -> Mapping[str, Any]: ...

    def ledger_remove(
        self,
        kind: str,
        system_uuid: str,
        partition_uuid: str,
        match: Mapping[str, Any],
    ) -> int: ...


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def delete_key(item: OwnedItem) -> str:
    """The effect key of one delete, keyed by the resource (ADR 0323 Decision 3)."""
    if item.kind == DISK_LEDGER:
        return f"disk.{_digest(item.vios_uuid, item.vg_uuid or '', item.name)}"
    return f"media.{_digest(item.vios_uuid, item.name)}"


def _target(item: OwnedItem, vg_uuid: str) -> str:
    noun = "disk" if item.kind == DISK_LEDGER else "media"
    return f"vios:{item.vios_uuid}/vg:{vg_uuid}/{noun}:{item.name}"


def _item(kind: str, identity: Mapping[str, Any]) -> OwnedItem | None:
    vios = identity.get("vios_uuid")
    if kind == DISK_LEDGER:
        name, group = identity.get("disk_name"), identity.get("vg_uuid")
    else:
        name, group = identity.get("media_name"), None
    if not isinstance(name, str) or not name:
        return None
    try:
        vg_uuid = resource_uuid_key(group) if kind == DISK_LEDGER else None
        return OwnedItem(kind, resource_uuid_key(vios), name, vg_uuid)
    except ValueError:
        return None


def owned_items(
    system_uuid: str, partition_uuid: str
) -> tuple[tuple[OwnedItem, ...], tuple[dict[str, Any], ...]]:
    """The partition's ledgered items, and those retained because an entry that is not
    this partition's names, or may name, them too (ADR 0554 Decision 4). No store means
    nothing is owned."""
    partition = resource_uuid_key(partition_uuid)
    with store.read_session() as conn:
        rows = (
            []
            if conn is None
            else [
                (kind, entry)
                for kind in (DISK_LEDGER, MEDIA_LEDGER)
                for entry in store.ledger_entries(conn, kind, system_uuid)
            ]
        )
    mine: dict[OwnedItem, None] = {}
    elsewhere: set[OwnedItem] = set()
    unclear: set[tuple[str, str]] = set()
    unreadable: list[dict[str, Any]] = []
    for kind, (_operation, lpar, identity) in rows:
        item = _item(kind, identity)
        ours = is_uuid(lpar or "") and resource_uuid_key(lpar) == partition
        if item is None:
            if ours:
                unreadable.append(
                    {
                        "kind": kind,
                        "reason": "unreadable_record",
                        "ledger_identity": identity,
                    }
                )
            else:
                name = identity.get(
                    "disk_name" if kind == DISK_LEDGER else "media_name"
                )
                unclear.add((kind, str(name)))
            continue
        if ours:
            mine[item] = None
        else:
            elsewhere.add(item)
    shared = [i for i in mine if i in elsewhere or (i.kind, i.name) in unclear]
    retained = [i.entry(reason="ledgered_elsewhere") for i in shared]
    owned = tuple(i for i in mine if i not in shared)
    return owned, (*unreadable, *retained)


def _reference(
    storage: Mapping[str, Any], vios_uuid: str
) -> tuple[str | None, str, str | None]:
    """(ledger kind or None, name, linked group UUID) of a checked mapping's backing."""
    [(section, device)] = storage.items()
    field, kind = _STORAGE_SECTIONS[section]
    group = device.get("VolumeGroup")
    linked = _scoped_group_link(group["href"], vios_uuid) if group else None
    return kind, str(leaf_text(device[field])), linked


def _references(
    details: Mapping[str, dict[str, Any]],
) -> dict[tuple[str, str, str], list[tuple[str, str | None, str | None]]]:
    """Every checked vSCSI mapping's reference, keyed (VIOS, kind, name) with (client,
    mapping id, linked group)."""
    found: dict[tuple[str, str, str], list[tuple[str, str | None, str | None]]] = {}
    for vios_uuid, resource in details.items():
        block = resource["VirtualSCSIMappings"] or {}
        for mapping in _records(block.get("VirtualSCSIMapping"), "VirtualSCSIMapping"):
            if not mapping.get("Storage"):
                continue
            kind, name, group = _reference(mapping["Storage"], vios_uuid)
            client = resource_uuid_key(mapping_lpar_uuid(mapping))
            for ledger in DELETE_KINDS:
                # A linked backing may be the owned item listed as another kind. Without
                # an ID it retains the item and is never unmapped.
                if ledger != kind and group is None:
                    continue
                identity = storage_mapping_id(mapping) if ledger == kind else None
                found.setdefault(
                    (resource_uuid_key(vios_uuid), ledger, name), []
                ).append((client, identity, group))
    return found


async def _vios_details(
    hmc: HMCClient, system_uuid: str, partition_uuid: str
) -> dict[str, dict[str, Any]] | None:
    """Every VIOS's checked storage detail, or None when any one is refused."""
    details = {}
    try:
        for vios in await checked_sources(hmc, system_uuid, require_body=True):
            uuid = _text(vios.get("UUID"))
            if uuid is None:
                return None
            detail = await checked_storage_detail(
                hmc, system_uuid, uuid, partition_uuid, None, fibre_channel=False
            )
            check_links(link_targets(detail), {"ManagedSystem": system_uuid})
            details[resource_uuid_key(uuid)] = detail["Resource"]
    except HMCTLSFingerprintError:
        raise
    except HMCError:
        return None
    return details


async def _group_names(
    hmc: HMCClient, system_uuid: str, kind: str, vios_uuid: str, vg_uuid: str
) -> list[str]:
    """The disk or image names in one group, from a reply that proves which group it is."""
    parents = {
        "ManagedSystem": system_uuid,
        "VirtualIOServer": vios_uuid,
        "VolumeGroup": vg_uuid,
    }
    response = await hmc._media_response(vios_uuid, vg_uuid)
    try:
        [(_, row)] = wire._observations(response, "VolumeGroup", collection=False)
        root = _api_xml._root(_api_xml._payload(response, vg_uuid) or b"")
        check_links(
            (link for node in root.iter() if (link := node.get("href"))), parents
        )
        group_system([row], system_uuid)
        if kind == DISK_LEDGER:
            disks = storage_items(row["Resource"]["VirtualDisks"], "VirtualDisk")
            return [str(leaf_text(disk["DiskName"])) for disk in disks]
    except wire._INVALID as exc:
        raise HMCError(
            f"Unverified volume group {vg_uuid} on VIOS {vios_uuid}. Refresh the VIOS."
        ) from exc
    images = wire.media_document(response, None, system_uuid, None)[2]
    return [str(leaf_text(image["MediaName"])) for image in images]


async def _locate(
    hmc: HMCClient, system_uuid: str, item: OwnedItem
) -> tuple[str | None, int]:
    """The item's group, as spelled for a request, and how many entries carry its name
    there (group None: no single repository). Raises HMCError when it is unproven."""
    group = item.vg_uuid
    if item.kind == DISK_LEDGER and not group:
        raise HMCValidationError(
            "assessing a virtual disk requires its volume-group UUID"
        )
    if group is None:
        try:
            group = await repository_group(hmc, item.vios_uuid, system_uuid)
        except ValueError:
            return None, 0
    names = await _group_names(hmc, system_uuid, item.kind, item.vios_uuid, group)
    return group, names.count(item.name)


def _verdict(
    item: OwnedItem,
    group: str | None,
    count: int,
    refs: list[tuple[str, str | None, str | None]],
    partition: str,
) -> Plan | dict[str, str] | None:
    """A plan, a retained entry, or None when a mapping to this partition has no id."""
    if group is None:
        return item.entry(reason="repository_unresolved")
    if count != 1:
        return item.entry(reason="absent" if count == 0 else "ambiguous")
    unmaps = []
    for client, mapping_id, linked in refs:
        if item.kind == DISK_LEDGER and linked is not None and linked != group:
            continue
        if client != partition:
            return item.entry(reason="referenced")
        if mapping_id is None:
            return None
        unmaps.append(mapping_id)
    return Plan(item, group, tuple(unmaps))


async def assess(
    hmc: HMCClient,
    system_uuid: str,
    partition_uuid: str,
    items: Iterable[OwnedItem],
) -> Assessment:
    """The single pass of ADR 0323 Decision 2 over *items*."""
    items = tuple(items)
    if not items:
        return Assessment((), ())
    incomplete = Assessment((), tuple(i.entry(reason=INCOMPLETE) for i in items))
    details = await _vios_details(hmc, system_uuid, partition_uuid)
    if details is None or any(
        resource_uuid_key(i.vios_uuid) not in details for i in items
    ):
        return incomplete
    references = _references(details)
    partition = resource_uuid_key(partition_uuid)
    plans: list[Plan] = []
    retained: list[dict[str, str]] = []
    for item in items:
        try:
            group, count = await _locate(hmc, system_uuid, item)
        except HMCTLSFingerprintError:
            raise
        except HMCError:
            return incomplete
        refs = references.get(
            (resource_uuid_key(item.vios_uuid), item.kind, item.name), []
        )
        verdict = _verdict(item, group, count, refs, partition)
        if verdict is None:
            return incomplete
        if isinstance(verdict, Plan):
            plans.append(verdict)
        else:
            retained.append(verdict)
    return Assessment(tuple(plans), tuple(retained))


def _delete_write(
    hmc: HMCClient, plan: Plan, *, strict_system: str | None = None
) -> Write:
    item = plan.item

    async def write() -> Mapping[str, Any]:
        try:
            if strict_system is not None:
                from hmcpctl._api_media import delete_optical_media
                from hmcpctl._api_storage_mutations import delete_virtual_disk

                # The exact group edited for POST must still match its fresh listing.
                delete = (
                    delete_virtual_disk
                    if item.kind == DISK_LEDGER
                    else delete_optical_media
                )
                await delete(
                    hmc,
                    item.vios_uuid,
                    plan.vg_uuid,
                    item.name,
                    system_name_or_uuid=strict_system,
                )
            else:
                remove = (
                    hmc.delete_virtual_disk
                    if item.kind == DISK_LEDGER
                    else hmc.delete_optical_media
                )
                await remove(
                    item.vios_uuid, plan.vg_uuid, item.name, require_complete=True
                )
        except HMCError as exc:
            if exc.status_code == 412:
                raise EffectNotApplied(
                    f"the volume group {plan.vg_uuid} changed before the delete (HTTP 412)"
                ) from exc
            raise
        return {**item.identity(), "vg_uuid": resource_uuid_key(plan.vg_uuid)}

    return write


def _unmap_write(
    hmc: HMCClient, vios_uuid: str, mapping_id: str, partition_uuid: str
) -> Write:
    async def write() -> Mapping[str, Any]:
        await hmc.delete_storage_mapping(vios_uuid, mapping_id, partition_uuid)
        return {"vios_uuid": vios_uuid, "mapping_id": mapping_id}

    return write


async def clean_storage(
    hmc: HMCClient,
    journal: CleanupJournal,
    system_uuid: str,
    partition_uuid: str,
    *,
    authorized_vios: frozenset[str],
) -> tuple[tuple[dict[str, Any], ...], str | None]:
    """Delete the partition's deletable owned items; return the retained ones, and the
    failure to end with when a delete got HTTP 412 (ADR 0323 Decision 3) after every item
    was tried. Any other HMC error propagates with its effect open."""
    items, retained = owned_items(system_uuid, partition_uuid)
    done = [i for i in items if _applied(journal.recorded(delete_key(i)))]
    for item in done:
        saved = journal.recorded(delete_key(item))
        if (
            saved is None
            or saved.kind != DELETE_KINDS[item.kind]
            or _saved_delete(saved, item.kind) is None
        ):
            raise engine.AwaitingEvidence()
        # A run that stopped between the delete and the ledger write: finish the write.
        journal.ledger_remove(item.kind, system_uuid, partition_uuid, item.identity())
    items = tuple(i for i in items if i not in done)
    authorized = {resource_uuid_key(vios) for vios in authorized_vios}
    allowed = tuple(i for i in items if resource_uuid_key(i.vios_uuid) in authorized)
    kept = [*retained]
    kept.extend(i.entry(reason="not_authorized") for i in items if i not in allowed)
    strict = getattr(journal, "inline", False)
    assessment = await assess(hmc, system_uuid, partition_uuid, allowed)
    kept.extend(assessment.retained)
    plans = []
    # Looked up before the first write, so an unmap of this run never counts as relisted.
    for plan in assessment.plans:
        vios = plan.item.vios_uuid
        returned = [m for m in plan.unmaps if relisted(journal, vios, m)]
        if returned:
            kept.append(plan.item.entry(reason=INCOMPLETE, mapping_id=returned[0]))
        else:
            plans.append(plan)
    # A returned call does not prove a delete: the classifier must confirm each one.
    journal.verify_writes |= frozenset(DELETE_KINDS.values())
    refused = []
    for plan in plans:
        item = plan.item
        for mapping_id in plan.unmaps:
            await journal.effect(
                unmap_key(item.vios_uuid, mapping_id),
                EFFECT_KINDS["unmap"],
                unmap_target(item.vios_uuid, mapping_id),
                _unmap_write(hmc, item.vios_uuid, mapping_id, partition_uuid),
            )
        try:
            await journal.effect(
                delete_key(item),
                DELETE_KINDS[item.kind],
                _target(item, resource_uuid_key(plan.vg_uuid)),
                _delete_write(hmc, plan, strict_system=system_uuid if strict else None),
            )
        except EffectNotApplied:
            refused.append(item)
            kept.append(item.entry(reason="precondition_failed"))
            continue
        journal.ledger_remove(item.kind, system_uuid, partition_uuid, item.identity())
    failure = None
    if refused:
        names = ", ".join(f"{i.name} on VIOS {i.vios_uuid}" for i in refused)
        failure = (
            f"precondition_failed: the HMC refused deleting {names} (HTTP 412); remove "
            "it with hmc_delete_virtual_disk or hmc_delete_optical_media"
        )
    return tuple(kept), failure


def _applied(effect: EffectRecord | None) -> bool:
    return effect is not None and effect.status == "applied"


async def plan_storage(
    hmc: HMCClient, system_uuid: str, partition_uuid: str
) -> DecommissionStorage:
    """The dry-run storage plan: deletable items as ``pending``, the rest retained."""
    items, retained = owned_items(system_uuid, partition_uuid)
    assessment = await assess(hmc, system_uuid, partition_uuid, items)
    return {
        "deleted": (),
        "retained": (*retained, *assessment.retained),
        "pending": tuple(p.item.entry() for p in assessment.plans),
    }


def deleted_from_effects(effects: Iterable[EffectRecord]) -> tuple[dict[str, str], ...]:
    """Every applied cleanup delete of the operation, across all of its runs."""
    return tuple(
        {
            "kind": _LEDGER_OF[e.kind],
            **{k: str(v) for k, v in (e.identity or {}).items()},
        }
        for e in effects
        if e.kind in _LEDGER_OF and e.status == "applied"
    )


def same_item(entry: Mapping[str, Any]) -> tuple[Any, ...]:
    """What identifies one item across report entries, whatever else they carry."""
    item = _item(entry.get("kind", ""), entry)
    return () if item is None else (item.kind, item.vios_uuid, item.vg_uuid, item.name)


def pending_from_effects(effects: Iterable[EffectRecord]) -> tuple[dict[str, str], ...]:
    """The cleanup deletes whose outcome the journal does not know yet."""
    return tuple(
        {"kind": _LEDGER_OF[e.kind], "target": e.target}
        for e in effects
        if e.kind in _LEDGER_OF and e.status in ("intended", "uncertain")
    )


def _saved_delete(effect: EffectRecord, kind: str) -> tuple[OwnedItem, str] | None:
    """The item and group *effect* deletes, if its key and target agree."""
    parts = effect.target.split("/", 2)
    if len(parts) != 3:
        return None
    vios, group, name = (part.partition(":")[2] for part in parts)
    names = {"disk_name": name, "media_name": name}
    item = _item(kind, {"vios_uuid": vios, "vg_uuid": group, **names})
    if (
        item is None
        or not is_uuid(group)
        or effect.key != delete_key(item)
        or effect.target != _target(item, group)
    ):
        return None
    return item, group


def storage_classifiers(
    client_factory: ClientFactory,
) -> Mapping[str, engine.Classifier]:
    """The live checks for the two delete kinds (ADR 0554)."""

    async def classify(
        ctx: OperationContext, effect: EffectRecord, kind: str
    ) -> Classification:
        saved = _saved_delete(effect, kind)
        if saved is None or ctx.partition is None:
            return Classification("needs_attention", reason="unverified delete target")
        item, group = saved
        system = ctx.partition[0]
        async with client_factory(ctx.connection, ctx.host) as hmc:
            detail = await _grouped_detail(hmc, system, item.vios_uuid)
            check_links(link_targets(detail.entry), {"ManagedSystem": system})
            names = await _group_names(hmc, system, kind, item.vios_uuid, group)
        count = names.count(item.name)
        if count == 0:
            return Classification("applied", {**item.identity(), "vg_uuid": group})
        if count == 1:
            return Classification("not_applied")
        return Classification(
            "needs_attention", reason=f"{count} entries in group {group} share the name"
        )

    async def disk(ctx: OperationContext, effect: EffectRecord) -> Classification:
        return await classify(ctx, effect, DISK_LEDGER)

    async def media(ctx: OperationContext, effect: EffectRecord) -> Classification:
        return await classify(ctx, effect, MEDIA_LEDGER)

    return {DELETE_KINDS[DISK_LEDGER]: disk, DELETE_KINDS[MEDIA_LEDGER]: media}
