"""Presentation-neutral LPAR decommission orchestration."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any, Protocol
from urllib.parse import unquote, urljoin, urlsplit
from xml.etree.ElementTree import Element  # nosec B405 -- type annotation only

import httpx
from typing_extensions import TypedDict

from hmcpctl import _api_xml
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.audit import records as audit
from hmcpctl.client import inventory as wire
from hmcpctl.client import mapping_inventory
from hmcpctl.client._network_links import relation
from hmcpctl.client.client_contracts import AdapterType
from hmcpctl.client.client_storage import (
    _mapping_targets_lpar,
    mapping_lpar_uuid,
    storage_mapping_id,
)
from hmcpctl.client.core import HMCClient
from hmcpctl.client.volume_group_inventory import _check_links
from hmcpctl.client.volume_group_lifecycle import parent_system
from hmcpctl.errors import HMCError, HMCTLSFingerprintError
from hmcpctl.jobs import (
    DEFAULT_POLLING,
    SUCCESSFUL_JOB_STATUSES,
    PollSchedule,
    job_identifier,
    job_outcome,
    power_off_lpar_job,
    wait_for_submitted_job,
)
from hmcpctl.operations.logical.engine import OperationFailed
from hmcpctl.operations.logical.models import EffectRecord, OperationRecord
from hmcpctl.operations.lpar.ownership import (
    MutationTarget,
    authorize_decommission_lpar_ownership_snapshot,
    check_override,
)
from hmcpctl.operations.lpar.workflow_contract import WorkflowStep
from hmcpctl.resource_identity import guard_partition, resolve_system_uuid
from hmcpctl.xmlutil import element_to_dict, leaf_text

__all__ = [
    "DecommissionAdapterRecord",
    "DecommissionBlastRadius",
    "DecommissionResult",
    "DecommissionStorage",
]

_ADAPTER_ORDER: tuple[AdapterType, ...] = (
    "ClientNetworkAdapter",
    "VirtualSCSIClientAdapter",
    "VirtualFibreChannelClientAdapter",
    "VirtualNICDedicated",
)
_STORAGE_MAPPING_TYPES: tuple[tuple[str, str], ...] = (
    ("VirtualSCSIMappings", "VirtualSCSIMapping"),
    ("VirtualFibreChannelMappings", "VirtualFibreChannelMapping"),
)
# Persisted contract (ADR 0320 Decision 4): never change while an operation can be open.
POWER_OFF_KEY = "power_off"
DELETE_LPAR_KEY = "delete_lpar"
EFFECT_KINDS: Mapping[str, str] = {
    "power_off": "lpar.power_off",
    "unmap": "vios.storage_unmap",
    "adapter": "lpar.client_adapter_delete",
    "delete_lpar": "lpar.delete",
}
Write = Callable[[], Awaitable[Mapping[str, Any]]]


class DecommissionJournal(Protocol):
    """Where a decommission's writes are recorded; ``OperationContext`` is one (ADR 0320)."""

    def set_phase(self, name: str) -> None: ...

    def guard(self, system_uuid: str, partition_uuid: str) -> None: ...

    def recorded(self, key: str) -> EffectRecord | None: ...

    async def effect(
        self, key: str, kind: str, target: str, write: Write
    ) -> Mapping[str, Any]: ...


class _Direct:
    """No journal: each write runs once, as a direct Python call (ADR 0029)."""

    def set_phase(self, name: str) -> None:
        return None

    def guard(self, system_uuid: str, partition_uuid: str) -> None:
        return None

    def recorded(self, key: str) -> EffectRecord | None:
        return None

    async def effect(
        self, key: str, kind: str, target: str, write: Write
    ) -> Mapping[str, Any]:
        return await write()


def unmap_key(vios_uuid: str, mapping_id: str) -> str:
    """The effect key of one mapping detach; a mapping id is not a valid key itself."""
    identity = f"{resource_uuid_key(vios_uuid)}|{mapping_id}"
    return f"unmap.{hashlib.sha256(identity.encode()).hexdigest()[:16]}"


def unmap_target(vios_uuid: str, mapping_id: str) -> str:
    """The effect target of one mapping detach."""
    return f"vios:{resource_uuid_key(vios_uuid)}/mapping:{mapping_id}"


def adapter_key(adapter_uuid: str) -> str:
    """The effect key of one client-adapter delete."""
    return f"adapter.{resource_uuid_key(adapter_uuid)}"


def adapter_target(lpar_uuid: str, adapter: DecommissionAdapterRecord) -> str:
    """The effect target of one client-adapter delete."""
    parent, uuid = resource_uuid_key(lpar_uuid), resource_uuid_key(adapter["uuid"])
    return f"lpar:{parent}/{adapter['type']}:{uuid}"


class _Recorded(Protocol):
    def recorded(self, key: str) -> EffectRecord | None: ...


def relisted(journal: _Recorded, vios_uuid: str, mapping_id: str) -> bool:
    """Whether a mapping still listed for its client is recorded as removed (ADR 0553)."""
    effect = journal.recorded(unmap_key(vios_uuid, mapping_id))
    return effect is not None and effect.status == "applied"


class _StepFailed(Exception):
    """A write whose step reported an error: raised so its effect settles uncertain."""

    def __init__(self, step: WorkflowStep) -> None:
        super().__init__(f"{step.step} reported an error")
        self.step = step


class _VScsiDetach(TypedDict):
    vios_uuid: str
    mapping_id: str


def _clientless(mapping: Mapping[str, Any]) -> bool:
    """A server adapter that serves no client: listed as a mapping, but not one."""
    fields = {key for key in mapping if not key.startswith("@")} - {"Metadata"}
    adapter = mapping.get("ServerAdapter")
    return (
        fields == {"ServerAdapter"}
        and isinstance(adapter, dict)
        and not leaf_text(adapter.get("BackingDeviceName"))
    )


def _vscsi_detach_inventory(
    resource: dict[str, Any], vios_uuid: str, lpar_uuid: str
) -> tuple[tuple[_VScsiDetach, ...], tuple[str, ...]]:
    if "VirtualSCSIMappings" not in resource:
        return (), (f"VIOS {vios_uuid!r} omitted its vSCSI mapping collection.",)
    block = resource["VirtualSCSIMappings"]
    if block == "" or block == {}:
        return (), ()
    if not isinstance(block, dict):
        return (), (f"VIOS {vios_uuid!r} has malformed vSCSI mappings.",)
    if "Metadata" in block and block["Metadata"] != {"Atom": ""}:
        return (), (f"VIOS {vios_uuid!r} has malformed vSCSI mappings.",)
    members = {
        k: v for k, v in block.items() if not k.startswith("@") and k != "Metadata"
    }
    if not members:
        return (), ()
    if set(members) != {"VirtualSCSIMapping"}:
        return (), (f"VIOS {vios_uuid!r} has malformed vSCSI mappings.",)
    raw = members["VirtualSCSIMapping"]
    items = raw if isinstance(raw, list) else [raw]
    targets: list[_VScsiDetach] = []
    errors: list[str] = []
    identities: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            errors.append(f"VIOS {vios_uuid!r} has a malformed vSCSI mapping.")
            continue
        if _clientless(item):
            continue
        client = mapping_lpar_uuid(item)
        identity = storage_mapping_id(item)
        if identity is not None:
            identities.append(identity)
        if client is None or not is_uuid(client):
            errors.append(f"VIOS {vios_uuid!r} has an unverified vSCSI client UUID.")
            continue
        if not _mapping_targets_lpar(item, lpar_uuid):
            continue
        if identity is None:
            errors.append(
                f"VIOS {vios_uuid!r} has a target mapping without an exact ID."
            )
            continue
        targets.append({"vios_uuid": vios_uuid, "mapping_id": identity})
    for target in targets:
        if identities.count(target["mapping_id"]) != 1:
            errors.append(f"VIOS {vios_uuid!r} has a duplicate target mapping ID.")
    return tuple(sorted(targets, key=lambda item: item["mapping_id"])), tuple(errors)


class DecommissionAdapterRecord(TypedDict):
    """Adapter identity included in a decommission blast-radius inventory."""

    type: AdapterType
    uuid: str


class _MappingEvidence(TypedDict, total=False):
    mapping_evidence: tuple[dict[str, str], ...]


class DecommissionBlastRadius(_MappingEvidence):
    """Stable inventory returned before an LPAR decommission mutates resources."""

    lpar_uuid: str
    lpar_name: str
    partition_id: int | None
    state: str | None
    owner: str | None
    adapters: tuple[DecommissionAdapterRecord, ...]
    storage_mappings: tuple[dict[str, str], ...]
    unresolved_storage_mapping_count: int
    unavailable_storage_source_count: int


class DecommissionStorage(TypedDict):
    """What ``delete_owned`` deleted, retained (with a reason) and has yet to delete."""

    deleted: tuple[dict[str, str], ...]
    retained: tuple[dict[str, Any], ...]
    pending: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class DecommissionResult:
    """Truthful outcome of an LPAR decommission request."""

    resource_deleted: bool = field(
        metadata={"description": "Whether the final LPAR delete completed."}
    )
    workflow_completed: bool = field(
        metadata={"description": "Whether every requested workflow step completed."}
    )
    lpar_uuid: str = field(
        metadata={"description": "UUID of the resolved target LPAR."}
    )
    dry_run: bool = field(
        metadata={"description": "Whether the call only inventoried the blast radius."}
    )
    steps: tuple[WorkflowStep, ...] = field(
        metadata={"description": "Ordered per-step status and curated result records."}
    )
    warnings: tuple[str, ...] = field(
        metadata={"description": "Non-fatal warnings discovered during inventory."}
    )
    blast_radius: DecommissionBlastRadius = field(
        metadata={
            "description": "Curated inventory of the LPAR, adapters, and observed storage mappings."
        }
    )
    operation: OperationRecord | None = field(
        default=None,
        metadata={
            "description": "The logical operation that ran the decommission (ADR 0320), "
            "or null for a dry run."
        },
    )
    storage: DecommissionStorage | None = field(
        default=None,
        metadata={
            "description": "Owned-storage cleanup under storage_cleanup=delete_owned "
            "(ADR 0323): deleted items, retained items with a reason, and items still "
            "pending; null under retain."
        },
    )


@dataclass(frozen=True)
class _Inventory:
    system_uuid: str
    system_name: str
    ownership_lpar_name: str
    lpar_uuid: str
    lpar_name: str
    partition_id: int | None
    state: str | None
    owner: str | None
    adapters: tuple[DecommissionAdapterRecord, ...]
    storage_mappings: tuple[dict[str, str], ...]
    unresolved_storage_mapping_count: int
    unavailable_storage_source_count: int
    warnings: tuple[str, ...]
    vscsi_detaches: tuple[_VScsiDetach, ...]
    vscsi_inventory_errors: tuple[str, ...]
    mapping_evidence: tuple[dict[str, str], ...]

    def blast_radius(self) -> DecommissionBlastRadius:
        return {
            "lpar_uuid": self.lpar_uuid,
            "lpar_name": self.lpar_name,
            "partition_id": self.partition_id,
            "state": self.state,
            "owner": self.owner,
            "adapters": self.adapters,
            "storage_mappings": self.storage_mappings,
            "unresolved_storage_mapping_count": self.unresolved_storage_mapping_count,
            "unavailable_storage_source_count": self.unavailable_storage_source_count,
        }


def _skip_steps(steps: list[WorkflowStep], *names: str) -> None:
    steps.extend(WorkflowStep(name, "skipped") for name in names)


def _resource(entry: dict[str, Any] | None) -> dict[str, Any]:
    value = (entry or {}).get("Resource")
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _as_int(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _records(container: Any, singular: str) -> tuple[dict[str, Any], ...]:
    if isinstance(container, list):
        return tuple(item for item in container if isinstance(item, dict))
    if isinstance(container, dict):
        if singular in container:
            return _records(container[singular], singular)
        return (container,)
    return ()


def _children_matching_uuid(
    children: list[dict[str, Any]], lpar_name_or_uuid: str
) -> list[dict[str, Any]]:
    normalized_selector = resource_uuid_key(lpar_name_or_uuid)
    return [
        child
        for child in children
        if isinstance(child_uuid := child.get("UUID"), str)
        and is_uuid(child_uuid)
        and resource_uuid_key(child_uuid) == normalized_selector
    ]


def _children_matching_name(
    children: list[dict[str, Any]], lpar_name_or_uuid: str
) -> list[dict[str, Any]]:
    return [
        child
        for child in children
        if leaf_text(_resource(child).get("PartitionName")) == lpar_name_or_uuid
    ]


def _missing_target_error(system_uuid: str, lpar_name_or_uuid: str) -> ValueError:
    if is_uuid(lpar_name_or_uuid):
        return ValueError(
            f"No LPAR {lpar_name_or_uuid!r} found on managed system {system_uuid!r}."
        )
    return ValueError(
        f"No LPAR named {lpar_name_or_uuid!r} found on managed system {system_uuid!r}."
    )


def _ambiguous_name_error(
    matches: list[dict[str, Any]], system_uuid: str, lpar_name_or_uuid: str
) -> ValueError:
    identities = ", ".join(
        str(child.get("UUID") or "unknown")
        for child in sorted(matches, key=lambda item: str(item.get("UUID")))
    )
    return ValueError(
        f"Ambiguous LPAR name {lpar_name_or_uuid!r} on managed system "
        f"{system_uuid!r}: {identities}"
    )


def _mapping_matches_target(
    mapping: dict[str, Any], lpar_uuid: str, partition_id: str | None
) -> bool | None:
    if mapping_lpar_uuid(mapping) is not None:
        return _mapping_targets_lpar(mapping, lpar_uuid)

    candidate_ids = (
        _text(mapping.get("AssociatedLogicalPartitionID")),
        _text(mapping.get("ClientPartitionID")),
        _text(mapping.get("RemoteLogicalPartitionID")),
        _text(
            _resource({"Resource": mapping.get("ClientAdapter")}).get(
                "RemoteLogicalPartitionID"
            )
        ),
        _text(
            _resource({"Resource": mapping.get("ServerAdapter")}).get(
                "RemoteLogicalPartitionID"
            )
        ),
        _text(mapping.get("ConnectingPartitionID")),
    )
    for candidate in candidate_ids:
        if candidate is not None and partition_id is not None:
            return candidate == partition_id
    return None


def _named_storage_value(
    storage: dict[str, Any], section_name: str, field_name: str
) -> str | None:
    section = storage.get(section_name)
    if not isinstance(section, dict):
        return None
    return _text(section.get(field_name))


def _storage_backing_device(storage: dict[str, Any]) -> str | None:
    candidates = (
        ("PhysicalVolume", "VolumeName"),
        ("VirtualDisk", "DiskName"),
        ("LogicalUnit", "UnitName"),
    )
    for section_name, field_name in candidates:
        name = _named_storage_value(storage, section_name, field_name)
        if name is not None:
            return name
    return None


def _backing_device(mapping: dict[str, Any]) -> str | None:
    storage = mapping.get("Storage")
    if isinstance(storage, dict):
        name = _storage_backing_device(storage)
        if name is not None:
            return name
    port = mapping.get("Port")
    if isinstance(port, dict):
        return _text(port.get("WWPNPair"))
    return None


def _guarded(child: dict[str, Any]) -> dict[str, Any]:
    """Run the ADR 0193 hold hook on the resolved child; one without a UUID is refused later."""
    lpar_uuid = _text(child.get("UUID"))
    if lpar_uuid is not None:
        guard_partition(lpar_uuid)
    return child


async def workflow_partitions(
    hmc: HMCClient, system_uuid: str, *, strict: bool
) -> list[dict[str, Any]]:
    if not strict:
        return await hmc.list_logical_partitions(system_uuid)
    from hmcpctl._api_inventory import _partitions

    rows = await _partitions(hmc, system_uuid, "LogicalPartition", require_body=True)
    if any(not row.uuid for row, _ in rows):
        raise HMCError("Unidentified logical partition in scoped inventory.")
    return [dict(row.raw) for row, _ in rows]


async def resolve_target_lpar(
    hmc: HMCClient, system_uuid: str, lpar_name_or_uuid: str, *, strict: bool = False
) -> dict[str, Any]:
    children = await workflow_partitions(hmc, system_uuid, strict=strict)
    return _select_target(children, system_uuid, lpar_name_or_uuid)


def _select_target(
    children: list[dict[str, Any]], system_uuid: str, lpar_name_or_uuid: str
) -> dict[str, Any]:
    if is_uuid(lpar_name_or_uuid):
        matches = _children_matching_uuid(children, lpar_name_or_uuid)
        if len(matches) == 1:
            return _guarded(matches[0])
        raise _missing_target_error(system_uuid, lpar_name_or_uuid)

    matches = _children_matching_name(children, lpar_name_or_uuid)
    if len(matches) == 1:
        return _guarded(matches[0])
    if not matches:
        raise _missing_target_error(system_uuid, lpar_name_or_uuid)
    raise _ambiguous_name_error(matches, system_uuid, lpar_name_or_uuid)


@dataclass(frozen=True, slots=True)
class _StorageMappingInventory:
    mappings: tuple[dict[str, str], ...]
    unresolved_count: int
    source_warnings: tuple[str, ...]
    vscsi_detaches: tuple[_VScsiDetach, ...]
    vscsi_errors: tuple[str, ...]
    mapping_evidence: tuple[dict[str, str], ...]


async def checked_workflow_target(
    hmc: HMCClient,
    system_uuid: str,
    selector: str,
    child: dict[str, Any],
) -> MutationTarget:
    """Keep the original scoped REST identity through unique CLI name resolution."""
    from hmcpctl._api_lifecycle import mutation_target

    uuid = _text(child.get("UUID"))
    if not uuid:
        raise HMCError("Missing partition identity. Refresh scoped inventory.")
    target = await mutation_target(
        hmc,
        uuid,
        selector,
        False,
        require_system=True,
        resolved_system_uuid=system_uuid,
    )
    resource = _resource(child)
    if (
        (resource_uuid_key(target.system_uuid), resource_uuid_key(target.uuid))
        != (resource_uuid_key(system_uuid), resource_uuid_key(uuid))
        or target.name != leaf_text(resource.get("PartitionName"))
        or target.number != _as_int(resource.get("PartitionID"))
    ):
        raise HMCError("Partition identity changed during ownership resolution.")
    return target


async def checked_partition_resource(
    hmc: HMCClient, system_uuid: str, lpar_uuid: str, name: str
) -> dict[str, Any]:
    from hmcpctl._api_inventory import _detail

    detail = await _detail(hmc, (lpar_uuid, name), system_uuid)
    if detail is None:
        raise HMCError("Missing partition detail. Refresh scoped inventory.")
    return _resource(dict(detail[0].raw))


_ATOM = "{http://www.w3.org/2005/Atom}"
_UOM = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
_FEED_FIELDS = frozenset(
    [
        "id",
        "title",
        "updated",
        "link",
        "generator",
        "category",
        "author",
        "contributor",
        "subtitle",
        "rights",
        "icon",
        "logo",
        "entry",
    ]
)
_ENTRY_FIELDS = frozenset(
    [
        "id",
        "title",
        "updated",
        "published",
        "author",
        "contributor",
        "category",
        "link",
        "summary",
        "rights",
        "content",
    ]
)


class _AdapterFault(ValueError):
    """A rule an adapter feed broke, in fixed text that quotes none of the feed."""


def _check_adapter_metadata(root: Element) -> None:
    """Refuse Atom children that could hide a resource outside an entry's content."""
    metadata = [child for child in root if child.tag != _ATOM + "entry"]
    if any(child.tag not in {_ATOM + name for name in _FEED_FIELDS} for child in root):
        raise _AdapterFault("unknown feed child")
    entry_tags = {_ATOM + name for name in _ENTRY_FIELDS} | {_UOM + "etag"}
    for entry in root.findall(_ATOM + "entry"):
        if any(child.tag not in entry_tags for child in entry):
            raise _AdapterFault("unknown entry child")
        metadata.extend(child for child in entry if child.tag != _ATOM + "content")
    # Native Atom person fields are metadata, never another resource/entry container.
    person_fields = {_ATOM + name for name in ("name", "uri", "email")}
    if any(
        descendant.tag not in person_fields
        for item in metadata
        for descendant in item.iter()
        if descendant is not item
    ):
        raise _AdapterFault("unsupported metadata descendants")


def _check_adapter_pages(root: Element) -> None:
    """Cover the entry links, relation lists and URIs the shared reader does not."""
    if any(
        relation(token) in {"next", "prev", "previous"}
        for link in root.iter(_ATOM + "link")
        for token in link.get("rel", "").split()
    ):
        raise _AdapterFault("paginated feed")


def _check_adapter_links(
    element: Element, request: str, expected: Mapping[str, str]
) -> None:
    """Refuse a link of any relation that names another partition, kind or adapter."""
    for link in element.findall(_ATOM + "link"):
        path = unquote(urlsplit(urljoin(request, link.get("href", ""))).path)
        segments = [part.strip().rpartition(":")[2] for part in path.split("/")]
        parts = ["", *filter(None, segments)]
        if any(part in _ADAPTER_ORDER and part not in expected for part in parts):
            raise _AdapterFault("a link names another adapter kind")
        for collection, member in pairwise(parts):
            key = resource_uuid_key(member) if is_uuid(member) else None
            named = expected.get(collection)
            # URN, relative and system-scoped links name a member without its type.
            typed = collection[:1].isupper() and collection.isalnum()
            untyped = key is not None and not typed
            if (named and key != named) or (untyped and key not in expected.values()):
                raise _AdapterFault("a link names another partition or adapter")


def _adapter_uuid(entry: Element, node: Element) -> str:
    """Return the entry's UUID, in wire spelling, if its content agrees with it."""
    from hmcpctl import _api_inventory

    uuid = entry.findtext(_ATOM + "id") or ""
    if not is_uuid(uuid):
        raise _AdapterFault("missing its UUID or invalid UUID")
    row = _api_inventory._inventory_entry(entry, node, "AdapterUUID")
    _api_inventory._check_identity(_api_inventory._resource(row), uuid, "AdapterUUID")
    return uuid


def _adapter_uuids(
    response: httpx.Response,
    path: str,
    lpar_uuid: str,
    adapter_type: AdapterType,
    partition_id: int | None,
) -> list[str]:
    """Return every adapter UUID of a complete feed that agrees with its request."""
    try:
        payload = _api_xml._payload(response, path)
        if payload is None:
            return []
        root = _api_xml._root(payload)
        _check_adapter_metadata(root)
        _check_adapter_pages(root)
        request = str(response.request.url)
        pairs = _api_xml._feed(root, {_UOM + adapter_type}, request, path)
        parent = resource_uuid_key(lpar_uuid)
        _check_adapter_links(
            root, request, {"LogicalPartition": parent, adapter_type: ""}
        )
        uuids = []
        for entry, node in pairs:
            uuid = _adapter_uuid(entry, node)
            key = resource_uuid_key(uuid)
            paths = {
                f"/rest/api/uom/LogicalPartition/{parent}/{adapter_type}/{key}",
                f"/rest/api/uom/{adapter_type}/{key}",
            }
            _check_links(entry, paths, request)
            _check_adapter_links(
                entry, request, {"LogicalPartition": parent, adapter_type: key}
            )
            owner = mapping_inventory._optional(node, "LocalPartitionID")
            if owner is not None and owner != partition_id:
                raise _AdapterFault("adapter does not match the partition ID")
            uuids.append(uuid)
        return uuids
    except (HMCError, *_api_xml._INVALID) as exc:
        rule = exc if isinstance(exc, _AdapterFault) else "unreadable or conflicting"
        raise ValueError(f"Incomplete {adapter_type} inventory: {rule}") from exc


async def _inventory_adapters(
    hmc: HMCClient, lpar_uuid: str, partition_id: int | None
) -> tuple[DecommissionAdapterRecord, ...]:
    adapters: list[DecommissionAdapterRecord] = []
    identities: set[str] = set()
    for adapter_type in _ADAPTER_ORDER:
        path = f"/rest/api/uom/LogicalPartition/{lpar_uuid}/{adapter_type}"
        response = await hmc._request_with_uuid_path_arguments(
            "GET",
            path,
            headers=hmc._uom_headers(adapter_type),
            uuid_path_arguments={"parent_uuid": lpar_uuid},
        )
        if response.status_code != (200 if response.content else 204):
            raise HMCError(
                f"Incomplete {adapter_type} inventory: HTTP {response.status_code}",
                response.status_code,
                response.text,
            )
        for uuid in sorted(
            _adapter_uuids(response, path, lpar_uuid, adapter_type, partition_id)
        ):
            key = resource_uuid_key(uuid)
            if key in identities:
                raise ValueError(f"Incomplete {adapter_type} inventory: duplicate UUID")
            identities.add(key)
            adapters.append({"type": adapter_type, "uuid": uuid})
    return tuple(adapters)


def _mapping_record(
    mapping: dict[str, Any], vios_uuid: str, item_name: str
) -> dict[str, str]:
    record = {
        "vios_uuid": vios_uuid,
        "type": item_name,
        "uuid": _text(mapping.get("UUID")) or "unknown",
    }
    backing_device = _backing_device(mapping)
    if backing_device is not None:
        record["backing_device"] = backing_device
    return record


def collect_storage_records(
    detail_resource: dict[str, Any],
    vios_uuid: str,
    lpar_uuid: str,
    partition_id_text: str | None,
) -> tuple[tuple[dict[str, str], ...], int]:
    storage_mappings: list[dict[str, str]] = []
    unresolved = 0
    for block_name, item_name in _STORAGE_MAPPING_TYPES:
        for mapping in _records(detail_resource.get(block_name), item_name):
            matches = _mapping_matches_target(mapping, lpar_uuid, partition_id_text)
            if matches is True:
                storage_mappings.append(_mapping_record(mapping, vios_uuid, item_name))
            elif matches is None and not (
                item_name == "VirtualSCSIMapping" and _clientless(mapping)
            ):
                unresolved += 1
    return tuple(storage_mappings), unresolved


def _evidence_backing_device(mapping: dict[str, Any]) -> str:
    storage = _resource({"Resource": mapping.get("Storage")})
    for section, field_name in (
        ("PhysicalVolume", "VolumeName"),
        ("VirtualDisk", "DiskName"),
        ("LogicalUnit", "UnitName"),
        ("VirtualOpticalMedia", "MediaName"),
    ):
        device = _resource({"Resource": storage.get(section)})
        name = _text(leaf_text(device.get(field_name)))
        if name is not None:
            return name
    port = _resource({"Resource": mapping.get("Port")})
    return _text(leaf_text(port.get("WWPNPair"))) or "unknown"


def _scsi_identity_evidence(
    mapping: dict[str, Any],
) -> tuple[str, str, list[str]]:
    adapter = _resource({"Resource": mapping.get("ServerAdapter")})
    target = _resource({"Resource": mapping.get("TargetDevice")})
    devices = [value for key, value in target.items() if not key.startswith("@")]
    device = devices[0] if len(devices) == 1 and isinstance(devices[0], dict) else {}
    server_adapter = _text(leaf_text(adapter.get("AdapterName")))
    target_device = _text(leaf_text(device.get("TargetName")))
    missing = []
    if not server_adapter:
        missing.append("ServerAdapter.AdapterName")
    if not target_device:
        missing.append("TargetDevice.TargetName")
    return server_adapter or "unknown", target_device or "unknown", missing


def _mapping_evidence(
    resource: dict[str, Any], vios_uuid: str, lpar_uuid: str, partition_id: str | None
) -> list[dict[str, str]]:
    evidence = []
    for block, kind in _STORAGE_MAPPING_TYPES:
        collection = resource.get(block)
        if isinstance(collection, dict) and all(
            key.startswith("@") or (key == "Metadata" and value == {"Atom": ""})
            for key, value in collection.items()
        ):
            continue
        for mapping in _records(collection, kind):
            if not mapping:
                continue
            client = mapping_lpar_uuid(mapping)
            valid_client = client is not None and is_uuid(client)
            matches = _mapping_matches_target(mapping, lpar_uuid, partition_id)
            scsi = kind == "VirtualSCSIMapping"
            if scsi and matches is not True and _clientless(mapping):
                continue
            if matches is False and (valid_client or not scsi):
                continue
            observed_uuid = _text(leaf_text(mapping.get("UUID")))
            identity = storage_mapping_id(mapping) if scsi else observed_uuid
            missing = []
            if not valid_client:
                missing.append("AssociatedLogicalPartition UUID")
            record = _mapping_record(mapping, vios_uuid, kind)
            if scsi:
                server_adapter, target_device, missing_scsi = _scsi_identity_evidence(
                    mapping
                )
                record.update(
                    server_adapter=server_adapter, target_device=target_device
                )
                missing.extend(missing_scsi)
                if identity is None and all(
                    record[field] != "unknown"
                    for field in ("server_adapter", "target_device")
                ):
                    missing.append("supported mapping identifier")
            elif identity is None:
                missing.append("mapping UUID")
            record.update(
                uuid=observed_uuid or "unknown",
                mapping_id=identity or "unknown",
                client_uuid=client or "unknown",
                missing_identity=", ".join(missing) or "none",
                relationship="target" if matches is True else "unknown",
                disposition="retained"
                if matches is True and (not scsi or not missing)
                else "unproven",
                backing_device=_evidence_backing_device(mapping),
                backing_storage="retained",
                reason="No mapping detach proven; backing storage is retained.",
            )
            evidence.append(record)
    return evidence


def _unavailable_evidence(vios_uuid: str, name: str, reason: str) -> dict[str, str]:
    return {
        "vios_uuid": vios_uuid,
        "vios_name": name,
        "type": "unknown",
        "mapping_id": "unknown",
        "uuid": "unknown",
        "backing_device": "unknown",
        "missing_identity": "storage inventory unavailable or incomplete",
        "disposition": "unproven",
        "relationship": "unknown",
        "backing_storage": "retained",
        "reason": reason,
    }


async def checked_sources(
    hmc: HMCClient, system_uuid: str, *, require_body: bool
) -> list[dict[str, Any]]:
    """The system's VIOSes, from the listing that refuses a duplicate."""
    from hmcpctl._api_inventory import _partitions

    rows = await _partitions(
        hmc, system_uuid, "VirtualIOServer", require_body=require_body
    )
    return [dict(row.raw) for row, _ in rows]


async def inventory_sources(
    hmc: HMCClient, system_uuid: str, *, strict: bool
) -> list[dict[str, Any]]:
    if not strict:
        return await hmc.list_vios(system_uuid)
    return await checked_sources(hmc, system_uuid, require_body=True)


def _check_fc_clients(
    node: Element, request: str, system: str, selected: str, partition_id: int | None
) -> None:
    """A different client link cannot hide a mapping to the selected partition number."""
    group = wire._one(node, _UOM + "VirtualFibreChannelMappings")
    wire._placed(node, "VirtualFibreChannelMappings", [group])
    if group.get("group", "ViosFCMapping") != "ViosFCMapping":
        raise ValueError("Unexpected FC mapping projection")
    channels = group.findall(_UOM + "VirtualFibreChannelMapping")
    wire._placed(node, "VirtualFibreChannelMapping", channels)
    clients: dict[int, str] = {}
    numbers: dict[str, int] = {}
    if partition_id is not None:
        clients[partition_id] = selected
        numbers[selected] = partition_id
    vios_id = mapping_inventory._optional(node, "PartitionID")
    for channel in channels:
        client = mapping_inventory._client(channel, request, system)
        vios_id, adapter_id = mapping_inventory._adapters(channel, vios_id)
        client_id = mapping_inventory._single_id(
            adapter_id,
            *(
                mapping_inventory._optional(channel, field)
                for field in (
                    "AssociatedLogicalPartitionID",
                    "ClientPartitionID",
                    "RemoteLogicalPartitionID",
                    "ConnectingPartitionID",
                )
            ),
        )
        if client_id is not None:
            if partition_id is None:
                raise ValueError("Missing target ID for FC client comparison")
            mapping_inventory._claim(clients, client_id, client)
            mapping_inventory._claim(numbers, client, client_id)


def _check_backing_links(rows: list[Element]) -> None:
    """A backing may link only to its volume group. The envelope check validates that
    link and ``_checked_rows`` binds it to the VIOS."""
    for row in rows:
        for storage in row.findall(_UOM + "Storage"):
            groups = storage.findall(f"*/{_UOM}VolumeGroup")
            if any("href" in n.attrib and n not in groups for n in storage.iter()):
                mapping = element_to_dict(row)
                identity = isinstance(mapping, dict) and storage_mapping_id(mapping)
                raise HMCError(
                    f"The storage of mapping {identity} has a link other than its "
                    "volume group. Correct the mapping on the VIOS."
                )


def _check_groups(resource: Mapping[str, Any]) -> None:
    for block, kind in _STORAGE_MAPPING_TYPES:
        collection = resource.get(block)
        if collection == "":
            continue
        if not isinstance(collection, dict) or any(
            key not in (kind, "Metadata") and not key.startswith("@")
            for key in collection
        ):
            raise ValueError("missing or malformed group")
        if kind in collection:
            value = collection[kind]
            if not all(
                isinstance(row, dict)
                for row in (value if isinstance(value, list) else [value])
            ):
                raise ValueError("malformed mapping")


def _refused(vios_uuid: str) -> str:
    return f"VIOS {vios_uuid} returned incomplete grouped storage inventory"


@dataclass(frozen=True, slots=True)
class _GroupedDetail:
    """One VIOS's grouped mappings: its identity is checked, its rows are not yet."""

    vios_uuid: str
    system: str
    request: str
    node: Element
    entry: dict[str, Any]

    def check(
        self,
        lpar_uuid: str,
        partition_id: int | None,
        *,
        require_clients: bool,
        fibre_channel: bool,
    ) -> None:
        selected = resource_uuid_key(lpar_uuid)
        try:
            rows = mapping_inventory._rows(self.node)
            owners = mapping_inventory._check_ownership(rows, self.request, self.system)
            if require_clients and len(owners) != len(rows):
                raise ValueError("Unresolved installer SCSI client")
            _check_backing_links(rows)
            if fibre_channel:
                _check_fc_clients(
                    self.node, self.request, self.system, selected, partition_id
                )
                _check_groups(self.entry["Resource"])
            mapping_inventory._checked_rows(
                rows,
                owners,
                self.vios_uuid,
                mapping_inventory._optional(self.node, "PartitionID"),
                selected=selected,
                partition_id=partition_id,
                optical_only=False,
            )
        except HMCError as exc:
            raise HMCError(f"{_refused(self.vios_uuid)}: {exc}") from exc
        except wire._INVALID as exc:
            raise HMCError(_refused(self.vios_uuid)) from exc


async def _grouped_detail(
    hmc: HMCClient, system_uuid: str, vios_uuid: str
) -> _GroupedDetail:
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping,ViosFCMapping",
        uuid_path_arguments={"vios_uuid": vios_uuid},
        headers=hmc._uom_headers("VirtualIOServer"),
    )
    try:
        [(node, entry)] = wire._observations(
            response, "VirtualIOServer", collection=False
        )
        system = parent_system(entry["Resource"])
        if system != resource_uuid_key(system_uuid):
            raise ValueError("unexpected parent")
    except wire._INVALID as exc:
        raise HMCError(_refused(vios_uuid)) from exc
    return _GroupedDetail(vios_uuid, system, str(response.request.url), node, entry)


async def checked_storage_detail(
    hmc: HMCClient,
    system_uuid: str,
    vios_uuid: str,
    lpar_uuid: str,
    partition_id: int | None,
    *,
    require_clients: bool = False,
    fibre_channel: bool = True,
) -> dict[str, Any]:
    """Check grouped identity, completeness and remote ownership before filtering."""
    detail = await _grouped_detail(hmc, system_uuid, vios_uuid)
    detail.check(
        lpar_uuid,
        partition_id,
        require_clients=require_clients,
        fibre_channel=fibre_channel,
    )
    return detail.entry


async def _inventory_storage_mappings(
    hmc: HMCClient,
    system_uuid: str,
    lpar_uuid: str,
    partition_id: int | None,
    *,
    strict: bool = False,
) -> _StorageMappingInventory:
    storage_mappings: list[dict[str, str]] = []
    unresolved = 0
    source_warnings: list[str] = []
    evidence: list[dict[str, str]] = []

    targets: list[_VScsiDetach] = []
    errors: list[str] = []
    partition_id_text = str(partition_id) if partition_id is not None else None
    try:
        sources = await checked_sources(hmc, system_uuid, require_body=strict)
    except HMCTLSFingerprintError:
        raise
    except HMCError as exc:
        source_warnings.append(f"VIOS inventory could not be read: {exc}")
        evidence.append(
            _unavailable_evidence("unknown", "unknown", source_warnings[-1])
        )
        sources = []
    for vios in sources:
        vios_uuid = _text(vios.get("UUID"))
        vios_name = _text(_resource(vios).get("PartitionName")) or "unknown"
        evidence_name = (
            _text(leaf_text(_resource(vios).get("PartitionName"))) or "unknown"
        )
        if vios_uuid is None or not is_uuid(vios_uuid):
            source_warnings.append(
                "Storage blast radius may be incomplete: listed VIOS "
                f"{vios_name!r} has no UUID, so its storage mappings could not be "
                "inventoried."
            )
            evidence.append(
                _unavailable_evidence(
                    vios_uuid or "unknown", evidence_name, source_warnings[-1]
                )
            )
            continue
        try:
            detail = await _grouped_detail(hmc, system_uuid, vios_uuid)
            refused = _refusal(detail, lpar_uuid, partition_id, strict=strict)
        except HMCTLSFingerprintError:
            raise
        except HMCError as exc:
            source_warnings.append(
                f"VIOS {vios_uuid!r} storage detail unavailable: {exc}"
            )
            evidence.append(
                _unavailable_evidence(vios_uuid, evidence_name, source_warnings[-1])
            )
            continue
        detail_resource = detail.entry["Resource"]
        records, unresolved_count = collect_storage_records(
            detail_resource, vios_uuid, lpar_uuid, partition_id_text
        )
        storage_mappings.extend(records)
        unresolved += unresolved_count
        found, failures = _vscsi_detach_inventory(detail_resource, vios_uuid, lpar_uuid)
        failures = (*refused, *failures)
        observed = _mapping_evidence(
            detail_resource, vios_uuid, lpar_uuid, partition_id_text
        )
        evidence.extend(dict(row, vios_name=evidence_name) for row in observed)
        if failures and not observed:
            evidence.append(
                _unavailable_evidence(vios_uuid, evidence_name, "; ".join(failures))
            )
        targets.extend(() if refused else found)
        errors.extend(failures)
    return _StorageMappingInventory(
        mappings=tuple(storage_mappings),
        unresolved_count=unresolved,
        source_warnings=tuple(source_warnings),
        vscsi_detaches=tuple(
            sorted(targets, key=lambda item: (item["vios_uuid"], item["mapping_id"]))
        ),
        vscsi_errors=tuple(source_warnings + errors),
        mapping_evidence=tuple(evidence),
    )


def _refusal(
    detail: _GroupedDetail, lpar_uuid: str, partition_id: int | None, *, strict: bool
) -> tuple[str, ...]:
    """Why the rows were refused; a worker still reports what they showed."""
    try:
        detail.check(
            lpar_uuid, partition_id, require_clients=False, fibre_channel=strict
        )
    except HMCError as exc:
        if strict:
            raise
        return (str(exc),)
    return ()


def _inventory_warnings(
    partition_name: str, unresolved: int, source_warnings: tuple[str, ...]
) -> tuple[str, ...]:
    warnings: list[str] = []
    if unresolved:
        warnings.append(
            "Storage blast radius may be incomplete: "
            f"{unresolved} mapping(s) lacked enough client identity to prove they belong "
            f"to LPAR {partition_name!r}."
        )
    warnings.extend(source_warnings)
    return tuple(warnings)


def _partition_number(node: Element) -> int | None:
    from hmcpctl.client.discovery import _one
    from hmcpctl.documents.common import UOM_NS

    try:
        if _one(node, UOM_NS, "PartitionID") is None:
            return None
        return wire.number(node, "PartitionID")
    except ValueError as exc:
        raise HMCError("Malformed partition ID. Refresh scoped inventory.") from exc


async def _decommission_partition(
    hmc: HMCClient, system_uuid: str, selector: str, *, require_body: bool
) -> tuple[str, str, int | None, str | None]:
    """Bind the scoped row and detail before projection loses numeric evidence."""
    from hmcpctl._api_inventory import _detail, _partitions

    rows = await _partitions(
        hmc, system_uuid, "LogicalPartition", require_body=require_body
    )
    if any(not row.uuid or not row.name for row, _ in rows):
        raise HMCError("Incomplete partition identity in scoped inventory.")
    child = _select_target([dict(row.raw) for row, _ in rows], system_uuid, selector)
    uuid = child["UUID"]
    name = leaf_text(_resource(child).get("PartitionName"))
    if not isinstance(name, str) or sum(row.name == name for row, _ in rows) != 1:
        raise HMCError("Ambiguous partition ownership name.")
    numbers = {
        resource_uuid_key(row.uuid): _partition_number(node) for row, node in rows
    }
    number = numbers[resource_uuid_key(uuid)]
    if number is not None and list(numbers.values()).count(number) != 1:
        raise HMCError("Ambiguous partition ID in scoped inventory.")
    detail = await _detail(hmc, (uuid, name), system_uuid)
    if detail is None or _partition_number(detail[1]) != number:
        raise HMCError("Partition detail differs from the scoped inventory.")
    return uuid, name, number, detail[0].state


async def _inventory(
    hmc: HMCClient,
    system_name_or_uuid: str,
    lpar_name_or_uuid: str,
    *,
    ownership_override: bool,
    strict: bool = False,
    expected: Mapping[str, Any] | None = None,
) -> _Inventory:
    from hmcpctl._api_inventory import _system_name

    system_uuid = await resolve_system_uuid(hmc, system_name_or_uuid)
    lpar_uuid, partition_name, partition_id, state = await _decommission_partition(
        hmc, system_uuid, lpar_name_or_uuid, require_body=strict
    )
    if strict:
        check_override(ownership_override)
    system_name = await _system_name(
        hmc,
        system_uuid,
        expected_name=None if is_uuid(system_name_or_uuid) else system_name_or_uuid,
    )
    if expected is not None:
        preview_id = expected.get("partition_id")
        if (
            partition_name != expected.get("lpar_name")
            or (preview_id is not None and type(preview_id) is not int)
            or partition_id != preview_id
            or resource_uuid_key(lpar_uuid)
            != resource_uuid_key(expected.get("lpar_uuid"))
        ):
            raise HMCError("Partition identity differs from the authorized inventory.")
    owner = await authorize_decommission_lpar_ownership_snapshot(
        hmc, system_name, partition_name, ownership_override=ownership_override
    )
    adapters = await _inventory_adapters(hmc, lpar_uuid, partition_id)
    storage = await _inventory_storage_mappings(
        hmc, system_uuid, lpar_uuid, partition_id, strict=strict
    )

    return _Inventory(
        system_uuid=system_uuid,
        system_name=system_name,
        ownership_lpar_name=partition_name,
        lpar_uuid=lpar_uuid,
        lpar_name=partition_name,
        partition_id=partition_id,
        state=state,
        owner=owner,
        adapters=adapters,
        storage_mappings=storage.mappings,
        unresolved_storage_mapping_count=storage.unresolved_count,
        unavailable_storage_source_count=len(storage.source_warnings),
        warnings=_inventory_warnings(
            partition_name, storage.unresolved_count, storage.source_warnings
        )
        + tuple(
            error
            for error in storage.vscsi_errors
            if error not in storage.source_warnings
        ),
        vscsi_detaches=storage.vscsi_detaches,
        vscsi_inventory_errors=storage.vscsi_errors,
        mapping_evidence=storage.mapping_evidence,
    )


async def _power_off(
    hmc: HMCClient,
    inventory: _Inventory,
    *,
    immediate: bool,
    polling: PollSchedule,
) -> WorkflowStep:
    if inventory.state == "not activated":
        return WorkflowStep(
            "power_off",
            "ok",
            {"already_off": True, "state": "not activated"},
        )
    # ADR 0180 as amended by #1115: before the submit, because a submit that raises
    # may still have reached the HMC. The values are the ones the document below carries.
    audit.record_lpar_power_off(
        lpar=inventory.lpar_uuid,
        host=hmc.config.host,
        operation="shutdown",
        immediate=immediate,
        restart=False,
        agent_id=hmc.config.agent_id or "hmcpctl",
    )
    submitted_job = await hmc.submit_job(
        f"/rest/api/uom/LogicalPartition/{inventory.lpar_uuid}/do/PowerOff",
        power_off_lpar_job(immediate=immediate),
    )
    completed_job = await wait_for_submitted_job(hmc, submitted_job, polling)
    submitted_id = job_identifier(submitted_job) if submitted_job is not None else None
    outcome = job_outcome(submitted_id or "", completed_job)
    if outcome.timed_out:
        return WorkflowStep(
            "power_off",
            "error",
            f"PowerOff for LPAR {inventory.lpar_name!r} timed out before reaching "
            "a successful terminal status.",
            outcome,
        )
    if outcome.status not in SUCCESSFUL_JOB_STATUSES:
        detail = outcome.error or "no error detail returned"
        return WorkflowStep(
            "power_off",
            "error",
            f"PowerOff for LPAR {inventory.lpar_name!r} did not complete successfully "
            f"(status {outcome.status!r}: {detail}).",
            outcome,
        )
    return WorkflowStep(
        "power_off",
        "ok",
        {
            "already_off": False,
            "job_id": outcome.job_id,
            "status": outcome.status,
        },
        outcome,
    )


def _stop_relisted(inventory: _Inventory, journal: DecommissionJournal) -> _Inventory:
    """Block teardown on a mapping that came back after its recorded unmap (ADR 0553)."""
    messages = tuple(
        f"Mapping {item['mapping_id']} on VIOS {item['vios_uuid']} is recorded as removed "
        "but is listed again. Inspect it and detach it with hmc_detach_storage_mapping, "
        "then resume."
        for item in inventory.vscsi_detaches
        if relisted(journal, **item)
    )
    if not messages:
        return inventory
    return replace(
        inventory,
        warnings=inventory.warnings + messages,
        vscsi_inventory_errors=inventory.vscsi_inventory_errors + messages,
    )


async def _detach_storage_mappings(
    hmc: HMCClient, inventory: _Inventory, journal: DecommissionJournal
) -> WorkflowStep:
    detached: list[_VScsiDetach] = []
    for mapping in inventory.vscsi_detaches:

        async def unmap(mapping: _VScsiDetach = mapping) -> Mapping[str, Any]:
            await hmc.delete_storage_mapping(
                mapping["vios_uuid"], mapping["mapping_id"], inventory.lpar_uuid
            )
            return {
                "vios_uuid": resource_uuid_key(mapping["vios_uuid"]),
                "mapping_id": mapping["mapping_id"],
            }

        try:
            await journal.effect(
                unmap_key(**mapping),
                EFFECT_KINDS["unmap"],
                unmap_target(**mapping),
                unmap,
            )
        except OperationFailed:
            raise
        except HMCError as exc:
            return WorkflowStep(
                "detach_storage_mappings",
                "error",
                {
                    "mappings": tuple(detached),
                    "error": str(exc),
                    "failed_mapping": mapping,
                },
            )
        detached.append(mapping)
    return WorkflowStep("detach_storage_mappings", "ok", {"mappings": tuple(detached)})


async def _detach_adapters(
    hmc: HMCClient,
    inventory: _Inventory,
    adapters: tuple[DecommissionAdapterRecord, ...],
    journal: DecommissionJournal,
) -> WorkflowStep:
    deleted: list[DecommissionAdapterRecord] = []
    for adapter in adapters:

        async def delete(
            adapter: DecommissionAdapterRecord = adapter,
        ) -> Mapping[str, Any]:
            await hmc.delete_adapter(
                inventory.lpar_uuid,
                adapter["type"],
                adapter["uuid"],
            )
            return {"type": adapter["type"], "uuid": resource_uuid_key(adapter["uuid"])}

        try:
            await journal.effect(
                adapter_key(adapter["uuid"]),
                EFFECT_KINDS["adapter"],
                adapter_target(inventory.lpar_uuid, adapter),
                delete,
            )
        except OperationFailed:
            raise
        except HMCError as exc:
            return WorkflowStep(
                "detach_adapters",
                "error",
                {
                    "adapters": tuple(deleted),
                    "error": str(exc),
                },
            )
        deleted.append(adapter)
    return WorkflowStep(
        "detach_adapters",
        "ok",
        {"adapters": adapters},
    )


async def _detach_state_error(
    hmc: HMCClient, inventory: _Inventory
) -> WorkflowStep | None:
    try:
        state = await hmc.get_quick_property(
            "LogicalPartition", inventory.lpar_uuid, "PartitionState"
        )
    except HMCError as exc:
        return WorkflowStep(
            "detach_adapters",
            "error",
            f"Could not verify LPAR {inventory.lpar_name!r} state before "
            f"detaching adapters: {exc}",
        )
    if state == "not activated":
        return None
    return WorkflowStep(
        "detach_adapters",
        "error",
        f"Cannot detach adapters from LPAR {inventory.lpar_name!r}: current state "
        f"is {state!r}; expected 'not activated'.",
    )


def _build_decommission_result(
    inventory: _Inventory,
    *,
    resource_deleted: bool,
    workflow_completed: bool,
    dry_run: bool,
    steps: tuple[WorkflowStep, ...],
) -> DecommissionResult:
    blast_radius = inventory.blast_radius()
    evidence = [dict(row) for row in inventory.mapping_evidence]
    mapping_step = next(
        (step for step in steps if step.step == "detach_storage_mappings"), None
    )
    outcome = (
        mapping_step.result
        if mapping_step and isinstance(mapping_step.result, dict)
        else {}
    )
    for row in evidence:
        identity = {"vios_uuid": row["vios_uuid"], "mapping_id": row["mapping_id"]}
        if (
            row["type"] != "VirtualSCSIMapping"
            or row["disposition"] == "unproven"
            or identity not in inventory.vscsi_detaches
        ):
            continue
        if identity in outcome.get("mappings", ()) and not dry_run:
            row.update(
                disposition="detached",
                reason="Mapping detach completed; backing storage retained.",
            )
        elif identity == outcome.get("failed_mapping"):
            row.update(
                disposition="failed",
                reason=f"Detach request failed; resulting mapping state is unproven: {outcome['error']}",
            )
        elif dry_run and not inventory.vscsi_inventory_errors:
            row.update(
                disposition="planned detach",
                reason="Dry-run only; no mutation performed.",
            )
        else:
            row.update(
                disposition="retained",
                reason="Detach not attempted; workflow blocked or stopped.",
            )
    blast_radius["mapping_evidence"] = tuple(evidence)
    return DecommissionResult(
        resource_deleted=resource_deleted,
        workflow_completed=workflow_completed,
        lpar_uuid=inventory.lpar_uuid,
        dry_run=dry_run,
        steps=steps,
        warnings=inventory.warnings,
        blast_radius=blast_radius,
    )


def _dry_run_steps(inventory: _Inventory) -> tuple[WorkflowStep, ...]:
    return (
        WorkflowStep("power_off", "dry_run", {"state": inventory.state}),
        WorkflowStep(
            "detach_storage_mappings", "dry_run", {"mappings": inventory.vscsi_detaches}
        ),
        WorkflowStep("detach_adapters", "dry_run", {"adapters": inventory.adapters}),
        WorkflowStep("delete_lpar", "dry_run", {"lpar_uuid": inventory.lpar_uuid}),
    )


def _incomplete_result(
    inventory: _Inventory, steps: list[WorkflowStep]
) -> DecommissionResult:
    return _build_decommission_result(
        inventory,
        resource_deleted=False,
        workflow_completed=False,
        dry_run=False,
        steps=tuple(steps),
    )


def partition_target(key: str, uuid: str, effect: EffectRecord | None) -> str:
    """Keep the original journal spelling after checking the whole target."""
    expected = resource_uuid_key(uuid)
    if effect is None:
        return f"lpar:{expected}"
    label, _, saved = effect.target.partition(":")
    if (
        effect.key != key
        or effect.kind != EFFECT_KINDS[key]
        or label != "lpar"
        or resource_uuid_key(saved) != expected
        or (
            key == DELETE_LPAR_KEY
            and effect.identity
            and "lpar_uuid" in effect.identity
            and resource_uuid_key(effect.identity["lpar_uuid"]) != expected
        )
    ):
        raise ValueError("Effect differs from the guarded partition")
    return effect.target


async def _power_step_with_errors(
    hmc: HMCClient,
    inventory: _Inventory,
    journal: DecommissionJournal,
    *,
    immediate: bool,
    polling: PollSchedule,
) -> WorkflowStep:
    async def power_off() -> WorkflowStep:
        return await _power_off(
            hmc,
            inventory,
            immediate=immediate,
            polling=polling,
        )

    ran: list[WorkflowStep] = []

    async def write() -> Mapping[str, Any]:
        step = await power_off()
        ran.append(step)
        if step.status != "ok":
            raise _StepFailed(step)
        return {"job_id": step.result.get("job_id")}

    try:
        recorded = journal.recorded(POWER_OFF_KEY)
        if inventory.state == "not activated" and recorded is None:
            return await power_off()
        identity = await journal.effect(
            POWER_OFF_KEY,
            EFFECT_KINDS["power_off"],
            partition_target(POWER_OFF_KEY, inventory.lpar_uuid, recorded),
            write,
        )
    except _StepFailed as exc:
        return exc.step
    except OperationFailed:
        raise
    except HMCError as exc:
        return WorkflowStep("power_off", "error", str(exc))
    if ran:
        return ran[0]
    # Replayed: an earlier run of this operation powered the partition off.
    return WorkflowStep(
        "power_off", "ok", {"already_off": False, "job_id": identity.get("job_id")}
    )


async def _delete_lpar_step(
    hmc: HMCClient, lpar_uuid: str, journal: DecommissionJournal
) -> WorkflowStep:
    async def delete() -> Mapping[str, Any]:
        await hmc.delete_logical_partition(lpar_uuid)
        return {"lpar_uuid": resource_uuid_key(lpar_uuid)}

    try:
        await journal.effect(
            DELETE_LPAR_KEY,
            EFFECT_KINDS["delete_lpar"],
            partition_target(
                DELETE_LPAR_KEY, lpar_uuid, journal.recorded(DELETE_LPAR_KEY)
            ),
            delete,
        )
    except OperationFailed:
        raise
    except HMCError as exc:
        return WorkflowStep("delete_lpar", "error", str(exc))
    return WorkflowStep("delete_lpar", "ok", {"lpar_uuid": lpar_uuid})


async def _check_decommission_target(hmc: HMCClient, inventory: _Inventory) -> None:
    from hmcpctl._api_inventory import _system_name

    _, name, number, _ = await _decommission_partition(
        hmc, inventory.system_uuid, inventory.lpar_uuid, require_body=True
    )
    if name != inventory.lpar_name or number != inventory.partition_id:
        raise HMCError("Partition identity changed during decommission.")
    await _system_name(hmc, inventory.system_uuid, expected_name=inventory.system_name)


async def _reauthorize(
    hmc: HMCClient, inventory: _Inventory, *, override: bool, strict: bool
) -> None:
    if strict:
        check_override(override)
        await resolve_system_uuid(hmc, inventory.system_uuid)
    await _check_decommission_target(hmc, inventory)
    await authorize_decommission_lpar_ownership_snapshot(
        hmc,
        inventory.system_name,
        inventory.ownership_lpar_name,
        ownership_override=override,
    )


async def decommission_lpar(
    hmc: HMCClient,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str,
    dry_run: bool = False,
    ownership_override: bool = False,
    immediate: bool = False,
    polling: PollSchedule = DEFAULT_POLLING,
    journal: DecommissionJournal | None = None,
    strict: bool = False,
    expected: Mapping[str, Any] | None = None,
) -> DecommissionResult:
    """Inventory, authorize, and optionally decommission one LPAR.

    With *journal*, every write is recorded through it (ADR 0320): a repeat skips an
    applied write, and a write that ends in error is left for the journal to classify.
    """
    journal = journal or _Direct()
    journal.set_phase("validating")
    inventory = await _inventory(
        hmc,
        system_name_or_uuid,
        lpar_name_or_uuid,
        ownership_override=ownership_override,
        strict=strict,
        expected=expected,
    )
    journal.guard(
        resource_uuid_key(inventory.system_uuid), resource_uuid_key(inventory.lpar_uuid)
    )

    if dry_run:
        return _build_decommission_result(
            inventory,
            resource_deleted=False,
            workflow_completed=True,
            dry_run=True,
            steps=_dry_run_steps(inventory),
        )

    inventory = _stop_relisted(inventory, journal)
    if inventory.vscsi_inventory_errors or (
        strict and inventory.unresolved_storage_mapping_count
    ):
        return _incomplete_result(
            inventory,
            [
                WorkflowStep("power_off", "skipped"),
                WorkflowStep(
                    "detach_storage_mappings",
                    "error",
                    {
                        "mappings": (),
                        "errors": inventory.vscsi_inventory_errors,
                    },
                ),
                WorkflowStep("detach_adapters", "skipped"),
                WorkflowStep("delete_lpar", "skipped"),
            ],
        )

    steps: list[WorkflowStep] = []
    journal.set_phase("tearing_down")
    if inventory.state != "not activated":
        await _reauthorize(hmc, inventory, override=ownership_override, strict=strict)
    power_step = await _power_step_with_errors(
        hmc,
        inventory,
        journal,
        immediate=immediate,
        polling=polling,
    )
    steps.append(power_step)
    if power_step.status != "ok":
        _skip_steps(steps, "detach_storage_mappings", "detach_adapters", "delete_lpar")
        return _incomplete_result(inventory, steps)

    await _reauthorize(hmc, inventory, override=ownership_override, strict=strict)
    detach_state_error = await _detach_state_error(hmc, inventory)
    if detach_state_error is not None:
        steps.append(
            WorkflowStep("detach_storage_mappings", "error", detach_state_error.result)
        )
        _skip_steps(steps, "detach_adapters", "delete_lpar")
        return _incomplete_result(inventory, steps)
    mapping_step = await _detach_storage_mappings(hmc, inventory, journal)
    steps.append(mapping_step)
    if mapping_step.status != "ok":
        _skip_steps(steps, "detach_adapters", "delete_lpar")
        return _incomplete_result(inventory, steps)
    detach_state_error = await _detach_state_error(hmc, inventory)
    if detach_state_error is not None:
        steps.append(detach_state_error)
        _skip_steps(steps, "delete_lpar")
        return _incomplete_result(inventory, steps)

    try:
        await _reauthorize(hmc, inventory, override=ownership_override, strict=strict)
        adapters = await _inventory_adapters(
            hmc, inventory.lpar_uuid, inventory.partition_id
        )
        authorized = {
            (item["type"], resource_uuid_key(item["uuid"]))
            for item in inventory.adapters
        }
        if any(
            (item["type"], resource_uuid_key(item["uuid"])) not in authorized
            for item in adapters
        ):
            raise ValueError(
                "Refreshed adapter inventory contains an unauthorized identity"
            )
    except (HMCError, ValueError, PermissionError) as exc:
        steps.append(
            WorkflowStep(
                "detach_adapters", "error", {"adapters": (), "error": str(exc)}
            )
        )
        _skip_steps(steps, "delete_lpar")
        return _incomplete_result(inventory, steps)
    detach_step = await _detach_adapters(hmc, inventory, adapters, journal)
    steps.append(detach_step)
    if detach_step.status != "ok":
        steps.append(WorkflowStep("delete_lpar", "skipped"))
        return _incomplete_result(inventory, steps)

    if strict:
        await _reauthorize(hmc, inventory, override=ownership_override, strict=True)
    else:
        await _check_decommission_target(hmc, inventory)
    delete_step = await _delete_lpar_step(hmc, inventory.lpar_uuid, journal)
    steps.append(delete_step)
    if delete_step.status != "ok":
        return _incomplete_result(inventory, steps)

    return _build_decommission_result(
        inventory,
        resource_deleted=True,
        workflow_completed=True,
        dry_run=False,
        steps=tuple(steps),
    )
