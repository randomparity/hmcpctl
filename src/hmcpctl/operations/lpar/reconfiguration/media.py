"""``hmc_reconfigure_lpar``'s installer-media detach and root-disk boot legs (ADR 0321).

Both act only on what this partition's provision recorded in the operation ledger: the
``installer_media`` entry names the medium to unmap, the ``virtual_disk`` entry the root
disk to boot. The worker executes the recorded plan. Detach replay compares its recorded
identity with any remaining local provision evidence before returning the journal.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any, TypedDict, cast

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_storage import mapping_lpar_uuid
from hmcpctl.errors import (
    HMCError,
    HMCTLSFingerprintError,
    HMCValidationError,
    LparUpdateError,
)
from hmcpctl.operations.lpar.plan import mapped_storage_name
from hmcpctl.operations.lpar.provisioning.media import device_path
from hmcpctl.operations.lpar.workflow_contract import (
    DISK_LEDGER,
    MEDIA_LEDGER,
    PARTITION_LEDGER,
)
from hmcpctl.operations.storage.optical import unmount_optical_media
from hmcpctl.resource_identity import is_uuid, resolve_vios_uuid
from hmcpctl.ssh.vios_optical import require_media_name

from ....client.core import HMCClient
from ....xmlutil import leaf_text
from ...logical import engine, store
from ...logical.engine import (
    Classification,
    EffectNotApplied,
    OperationContext,
    OperationFailed,
)
from ...logical.models import EffectRecord, OperationRecord
from ..boot_order import read_lpar_boot_order, set_lpar_boot_order
from ..profiles import write as profile_write

if TYPE_CHECKING:
    from .core import PartitionView, ReconfigurationPlan

__all__ = ["InstallerMedia"]


# Persisted contract (ADR 0195 Consequences): never change while an operation can be open.
BOOT_KEY, BOOT_KIND = "boot", "lpar.boot_order"
MEDIA_KEY, MEDIA_KIND = "media_detach", "vios.optical_unmount"
# Identity fields of the ledger entries provision writes (ADR 0313, ADR 0319).
_FIELDS = {
    MEDIA_LEDGER: ("vios_uuid", "media_name"),
    DISK_LEDGER: ("vios_uuid", "disk_name"),
}
Write = Callable[[], Awaitable[Mapping[str, Any]]]
PlanOf = Callable[[OperationContext], "ReconfigurationPlan"]
Opener = Callable[[str, str], AbstractAsyncContextManager[HMCClient]]


class BootPlan(TypedDict):
    before: str | None
    after: str


class MediaPlan(TypedDict):
    vios_uuid: str
    media_name: str


def require_detachable(view: PartitionView, lpar_uuid: str) -> None:
    """Refuse a detach the HMC would leave half done (ADR 0321 Decision 7).

    On a running partition without RMC the mapping removal returns REST0126/HSCL2957
    after the VIOS side is gone and leaves the client adapter (#1844 Q5 capture).
    """
    if view["state"] != "not activated" and view["rmc"] != "active":
        raise OperationFailed(
            f"LPAR {lpar_uuid} is {view['state']!r} with RMC "
            f"{view['rmc'] or 'unknown'!r}: the HMC would remove the VIOS mapping and "
            "leave the client adapter. Power the partition off, then detach"
        )


def target_key(target: str) -> tuple[str, ...]:
    """Keep the effect target syntax exact while comparing its UUID components."""
    if "/profile:" in target:
        lpar, profile = profile_write.parse_target(target)
        return "profile", resource_uuid_key(lpar), resource_uuid_key(profile)
    label, _, uuid = target.partition(":")
    return label, resource_uuid_key(uuid)


class MissingProvisionEvidence(OperationFailed):
    """No row exists for the partition or its resource."""


@dataclass(frozen=True)
class InstallerMedia:
    system_uuid: str
    lpar_uuid: str
    vios_uuid: str
    media_name: str

    def __post_init__(self) -> None:
        if not all(
            isinstance(value, str) and is_uuid(value)
            for value in (
                self.system_uuid,
                self.lpar_uuid,
                self.vios_uuid,
            )
        ):
            raise ValueError("invalid installer-media UUID")
        require_media_name(self.media_name)

    @classmethod
    def from_ledger(cls, system_uuid: str, lpar_uuid: str) -> InstallerMedia:
        media = provision_owned(system_uuid, lpar_uuid, MEDIA_LEDGER)
        return cls(system_uuid, lpar_uuid, media["vios_uuid"], media["media_name"])

    async def verify_vios(self, hmc: HMCClient) -> None:
        """Require the recorded VIOS to be visible on the bound managed system."""
        try:
            await resolve_vios_uuid(
                hmc, self.vios_uuid, system_name_or_uuid=self.system_uuid
            )
        except (HMCError, ValueError) as exc:
            raise OperationFailed(
                "cannot verify the installer-media VIOS on its managed system"
            ) from exc

    def effect(self) -> EffectRecord:
        return EffectRecord(
            "admitted_media",
            "lpar.installer_media_binding",
            f"lpar:{self.lpar_uuid}",
            "applied",
            asdict(self),
        )

    @property
    def partition(self) -> tuple[str, str]:
        return self.system_uuid, self.lpar_uuid

    def identity_key(self) -> tuple[str, str, str, str]:
        return (
            *store.partition_key(*self.partition),
            resource_uuid_key(self.vios_uuid),
            self.media_name,
        )

    def check_plan(self, plan: ReconfigurationPlan) -> None:
        media = plan.get("media")
        if store.partition_key(
            plan["system_uuid"], plan["lpar_uuid"]
        ) != store.partition_key(*self.partition) or (
            media is not None
            and (
                set(media) != {"vios_uuid", "media_name"}
                or resource_uuid_key(media["vios_uuid"])
                != resource_uuid_key(self.vios_uuid)
                or media["media_name"] != self.media_name
            )
        ):
            raise OperationFailed(
                "the reconfiguration plan differs from the authorized installer media"
            )


def recorded_media(
    record: OperationRecord, *, plan_key: str, plan_kind: str
) -> tuple[tuple[str, str] | None, InstallerMedia | None]:
    """Reconcile the immutable admission effect, guard and applied historical plan."""
    effects = {effect.key: effect for effect in record.effects}
    admitted = effects.get("admitted_media")
    binding = None
    if admitted is not None:
        binding = InstallerMedia(**(admitted.identity or {}))
        expected = binding.effect()
        if replace(admitted, target=expected.target) != expected or target_key(
            admitted.target
        ) != target_key(expected.target):
            raise OperationFailed("malformed recorded installer-media admission")
    partition = binding.partition if binding is not None else None
    if record.system_uuid is not None or record.partition_uuid is not None:
        guard = record.system_uuid, record.partition_uuid
        if not all(isinstance(value, str) and is_uuid(value) for value in guard):
            raise OperationFailed("malformed recorded partition guard")
        if partition is not None and store.partition_key(
            *partition
        ) != store.partition_key(*guard):
            raise OperationFailed(
                "the recorded guard differs from the authorized partition"
            )
        partition = cast(tuple[str, str], guard)
    effect = effects.get(plan_key)
    if effect is not None and effect.status == "applied":
        plan = cast("ReconfigurationPlan", effect.identity or {})
        if (
            effect.kind != plan_kind
            or record.partition_uuid is None
            or partition is None
            or store.partition_key(plan["system_uuid"], plan["lpar_uuid"])
            != store.partition_key(*partition)
            or target_key(effect.target)
            != ("lpar", resource_uuid_key(record.partition_uuid))
        ):
            raise OperationFailed("the recorded plan differs from the partition guard")
        media = plan.get("media")
        if binding is None and media is not None:
            binding = InstallerMedia(*partition, **media)
        if binding is not None:
            binding.check_plan(plan)
    return partition, binding


def provision_owned(system_uuid: str, lpar_uuid: str, kind: str) -> dict[str, Any]:
    """The *kind* identity this partition's provision recorded (ADR 0321 Decision 1)."""
    with store.read_session() as conn:
        if conn is None:
            raise MissingProvisionEvidence(
                f"no operation store exists, so no provision owns LPAR {lpar_uuid}"
            )
        conn.execute("BEGIN")
        owner_count, hits = store.owned_partition_ledger_entries(
            conn, system_uuid, lpar_uuid, PARTITION_LEDGER, kind
        )
    if owner_count != 1:
        error = OperationFailed if owner_count else MissingProvisionEvidence
        count = "multiple" if owner_count else "0"
        raise error(
            f"LPAR {lpar_uuid} has {count} provision records in the operation "
            "ledger, not one; only a partition hmcpctl provisioned can use this field"
        )
    usable = (
        len(hits) == 1
        and isinstance(hits[0], dict)
        and all(
            isinstance(hits[0].get(field), str) and hits[0][field]
            for field in _FIELDS[kind]
        )
    )
    if not usable:
        error = OperationFailed if hits else MissingProvisionEvidence
        count = "multiple" if len(hits) > 1 else str(len(hits))
        raise error(
            f"the provision of LPAR {lpar_uuid} recorded {count} {kind} ledger "
            "entries, not one usable entry; nothing was written"
        )
    return {field: hits[0][field] for field in _FIELDS[kind]}


def _child(node: object, name: str) -> object:
    return node.get(name) if isinstance(node, Mapping) else None


def mapping_client_key(mapping: Mapping[str, Any]) -> str:
    """URL parsing can discard control characters and final path parameters."""
    href = _child(mapping.get("AssociatedLogicalPartition"), "href")
    if not isinstance(href, str) or not href.isprintable():
        raise HMCError("Unreadable mapping client link")
    path = href.partition("#")[0].partition("?")[0]
    client = mapping_lpar_uuid(mapping)
    if (
        not client
        or not is_uuid(client)
        or not path.endswith(f"/LogicalPartition/{client}")
    ):
        raise HMCError("Invalid mapping client identity")
    return resource_uuid_key(client)


async def _media_paths(
    hmc: HMCClient, vios_uuid: str, lpar_uuid: str, media_name: str
) -> list[Mapping[str, Any]]:
    """The partition's optical mappings on *vios_uuid* that hold *media_name*."""
    wanted = resource_uuid_key(lpar_uuid)
    paths = []
    for mapping in await hmc.list_optical_mappings(vios_uuid, lpar_uuid):
        if mapping_client_key(mapping) != wanted:
            raise HMCError("Conflicting optical mapping client")
        medium = _child(_child(mapping, "Storage"), "VirtualOpticalMedia")
        if leaf_text(_child(medium, "MediaName")) == media_name:
            paths.append(mapping)
    return paths


async def root_disk_path(
    hmc: HMCClient, lpar_uuid: str, disk: Mapping[str, Any]
) -> str:
    """The device path of the root disk's one mapping to *lpar_uuid*."""
    paths = []
    for entry in await hmc.list_storage_mappings(disk["vios_uuid"]):
        resource = entry.get("Resource", entry) if isinstance(entry, Mapping) else None
        if mapped_storage_name(resource, "VirtualDisk") == disk["disk_name"]:
            if mapping_client_key(resource) != resource_uuid_key(lpar_uuid):
                raise OperationFailed(
                    "Conflicting root disk client. Nothing was written."
                )
            paths.append(device_path(entry))
    if len(paths) != 1 or paths[0] is None:
        raise OperationFailed(
            f"the root disk of LPAR {lpar_uuid} is mapped {len(paths)} times or its "
            "mapping has no client slot and LUN; nothing was written"
        )
    return paths[0]


async def _pending(hmc: HMCClient, lpar_uuid: str, system_uuid: str) -> str | None:
    observed = await read_lpar_boot_order(
        hmc, lpar_uuid, system_name_or_uuid=system_uuid
    )
    return observed["pending_boot_string"]


async def plan_media(
    hmc: HMCClient,
    system_uuid: str,
    lpar_uuid: str,
    *,
    authorized_media: InstallerMedia | None = None,
) -> tuple[MediaPlan | None, dict[str, Any] | None]:
    """The media to unmap and its change, or ``(None, None)`` when already unmapped."""
    media = (
        provision_owned(
            resource_uuid_key(system_uuid), resource_uuid_key(lpar_uuid), MEDIA_LEDGER
        )
        if authorized_media is None
        else {
            "vios_uuid": authorized_media.vios_uuid,
            "media_name": authorized_media.media_name,
        }
    )
    try:
        found = await _media_paths(
            hmc, media["vios_uuid"], lpar_uuid, media["media_name"]
        )
    except HMCError as exc:
        raise OperationFailed(
            f"the optical mappings of LPAR {lpar_uuid} could not be read "
            f"({type(exc).__name__})"
        ) from exc
    if not found:
        return None, None
    if len(found) > 1:
        raise OperationFailed(
            f"the installer media of LPAR {lpar_uuid} is mapped {len(found)} times; "
            "nothing was written"
        )
    change = {
        "field": "installer_media",
        "before": {"current": "mounted"},
        "after": "detached",
        "applied": "live",
        "reason": None,
    }
    return MediaPlan(
        vios_uuid=media["vios_uuid"], media_name=media["media_name"]
    ), change


async def plan_boot(
    hmc: HMCClient, system_uuid: str, lpar_uuid: str
) -> tuple[BootPlan | None, dict[str, Any] | None]:
    """The boot-string change to the root disk, or ``(None, None)`` when already set."""
    disk = provision_owned(
        resource_uuid_key(system_uuid), resource_uuid_key(lpar_uuid), DISK_LEDGER
    )
    try:
        path = await root_disk_path(hmc, lpar_uuid, disk)
        before = await _pending(hmc, lpar_uuid, system_uuid)
    except OperationFailed:
        raise
    except (HMCError, ValueError, LookupError) as exc:
        raise OperationFailed(
            f"the root disk mapping or pending boot order of LPAR {lpar_uuid} could not "
            f"be read ({type(exc).__name__})"
        ) from exc
    if before == path:
        return None, None
    change = {
        "field": "boot",
        "before": {"current": before},
        "after": path,
        "applied": "next_activation",
        "reason": None,
    }
    return {"before": before, "after": path}, change


def boot_write(hmc: HMCClient, plan: ReconfigurationPlan) -> Write:
    """Set the pending boot string; ``set_lpar_boot_order`` verifies its own write."""

    async def write() -> Mapping[str, Any]:
        boot = plan.get("boot")
        if boot is None:
            raise HMCValidationError("The reconfiguration plan requires a boot leg")
        after = boot["after"]
        try:
            await set_lpar_boot_order(
                hmc,
                plan["lpar_uuid"],
                [after],
                system_name_or_uuid=plan["system_uuid"],
            )
        except LparUpdateError as exc:
            if exc.submission == "rejected":
                raise EffectNotApplied(
                    f"the HMC refused the boot order write to LPAR {plan['lpar_uuid']}"
                ) from exc
            raise
        except (ValueError, LookupError, PermissionError) as exc:
            raise EffectNotApplied(
                f"the boot order write was refused before submission "
                f"({type(exc).__name__})"
            ) from exc
        return {"pending_boot_string": after}

    return write


async def resume_media_write(hmc: HMCClient, plan: ReconfigurationPlan) -> Write:
    """Recheck the saved plan before renewing a detach intent (ADR 0321)."""
    media = plan["media"]
    assert media is not None
    left = await _media_paths(
        hmc, media["vios_uuid"], plan["lpar_uuid"], media["media_name"]
    )
    if len(left) > 1:
        raise OperationFailed(
            "Multiple installer media mappings. Inspect the VIOS before resuming."
        )
    if left:
        return media_write(hmc, plan)

    async def already_detached() -> Mapping[str, Any]:
        return {"vios_uuid": media["vios_uuid"], "media_name": media["media_name"]}

    return already_detached


def media_write(hmc: HMCClient, plan: ReconfigurationPlan) -> Write:
    """Remove the installer media's mapping; a refusal is classified by one listing."""
    media, lpar_uuid = plan.get("media"), plan["lpar_uuid"]
    if media is None:
        raise HMCValidationError("The reconfiguration plan requires a media leg")
    identity = {"vios_uuid": media["vios_uuid"], "media_name": media["media_name"]}

    async def write() -> Mapping[str, Any]:
        try:
            await unmount_optical_media(
                hmc,
                media["vios_uuid"],
                lpar_uuid,
                system_name_or_uuid=plan["system_uuid"],
                media_name=media["media_name"],
            )
        except (ValueError, LookupError, PermissionError) as exc:
            raise EffectNotApplied(
                f"the installer media detach was refused before writing "
                f"({type(exc).__name__})"
            ) from exc
        except HMCTLSFingerprintError:
            raise
        except HMCError as exc:
            try:
                left = await _media_paths(
                    hmc, media["vios_uuid"], lpar_uuid, media["media_name"]
                )
            except HMCTLSFingerprintError:
                raise
            except HMCError:
                raise exc from None
            if len(left) > 1:
                raise
            if left:
                raise EffectNotApplied(
                    f"the HMC refused to detach the installer media from LPAR "
                    f"{lpar_uuid} (HTTP {exc.status_code}) and it is still mapped. "
                    "Retry, or power the partition off and then resume a paused "
                    "operation or submit a new request"
                ) from exc
            # Gone despite the error: the shape the #1844 Q5 capture recorded, where
            # the HMC removed the VIOS side and kept the client adapter.
            return {**identity, "error_status": exc.status_code}
        return identity

    return write


def boot_classifier(plan_of: PlanOf, opener: Opener) -> engine.Classifier:
    """``lpar.boot_order`` by the pending boot string (ADR 0321 Decision 5)."""

    async def classify(ctx: OperationContext, _effect: EffectRecord) -> Classification:
        plan = plan_of(ctx)
        boot = plan.get("boot")
        if boot is None:
            raise HMCValidationError("The reconfiguration plan requires a boot leg")
        async with opener(ctx.connection, ctx.host) as hmc:
            pending = await _pending(hmc, plan["lpar_uuid"], plan["system_uuid"])
        if pending == boot["after"]:
            return Classification("applied", {"pending_boot_string": pending})
        if pending == boot["before"]:
            return Classification("not_applied")
        return Classification(
            "needs_attention",
            reason=f"LPAR {plan['lpar_uuid']}'s pending boot order is neither the "
            "planned nor the earlier one; inspect it",
        )

    return classify


def media_classifier(plan_of: PlanOf, opener: Opener) -> engine.Classifier:
    """``vios.optical_unmount`` by the media's mappings (ADR 0321 Decision 5)."""

    async def classify(ctx: OperationContext, _effect: EffectRecord) -> Classification:
        plan = plan_of(ctx)
        media = plan.get("media")
        if media is None:
            raise HMCValidationError("The reconfiguration plan requires a media leg")
        async with opener(ctx.connection, ctx.host) as hmc:
            left = await _media_paths(
                hmc, media["vios_uuid"], plan["lpar_uuid"], media["media_name"]
            )
        if not left:
            return Classification(
                "applied",
                {"vios_uuid": media["vios_uuid"], "media_name": media["media_name"]},
            )
        if len(left) == 1:
            return Classification("not_applied")
        return Classification(
            "needs_attention",
            reason=f"the installer media of LPAR {plan['lpar_uuid']} is mapped "
            f"{len(left)} times; inspect it",
        )

    return classify


async def observed(
    hmc: HMCClient, plan: ReconfigurationPlan
) -> tuple[bool, dict[str, Any]]:
    """Whether the boot and media legs read as planned, and what was read."""
    seen: dict[str, Any] = {}
    done = True
    boot = plan.get("boot")
    if boot is not None:
        seen["boot"] = await _pending(hmc, plan["lpar_uuid"], plan["system_uuid"])
        done = seen["boot"] == boot["after"]
    media = plan.get("media")
    if media is not None:
        left = await _media_paths(
            hmc, media["vios_uuid"], plan["lpar_uuid"], media["media_name"]
        )
        seen["installer_media"] = "mounted" if left else "detached"
        done = done and not left
    return done, seen
