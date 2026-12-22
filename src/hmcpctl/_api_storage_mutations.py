"""Single submissions with exact scoped storage guards and removal evidence."""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET  # nosec B405 -- serialization only
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
from defusedxml import ElementTree as DET

from hmcpctl._api_inventory import _scope
from hmcpctl._api_lifecycle import mutation_target
from hmcpctl._api_storage import VirtualDiskIdentity, _disks
from hmcpctl._api_submission import acknowledgement, installation_receipt
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client import (
    client_storage as wire,
)
from hmcpctl.client import (
    inventory,
)
from hmcpctl.client import (
    mapping_inventory as mappings,
)
from hmcpctl.client._response_text import observed_payload
from hmcpctl.client.core import HMCClient
from hmcpctl.client.volume_group_inventory import _UOM, _one, _path, _reference, _scalar
from hmcpctl.client.volume_group_lifecycle import _physical_paths, parent_system
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.storage import (
    STORAGE_KINDS,
    StorageKind,
    build_virtual_disk_element,
    build_vscsi_mapping_document,
    checked_storage_selector,
    storage_mapping_id,
    validate_virtual_disk,
)
from hmcpctl.errors import HMCError, HMCOperationError, HMCTLSFingerprintError
from hmcpctl.jobs import JobOutcome
from hmcpctl.operations.lpar.ownership import (
    MutationTarget,
    authorize_lpar_mutation,
    check_override,
)
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
from hmcpctl.operations.storage.resources import (
    selected_group,
    storage_partition,
)
from hmcpctl.xmlutil import ATOM_NS, element_to_dict, leaf_text

_Row = dict[str, Any]


@dataclass(frozen=True)
class StorageMutationResult:
    raw: object
    job: JobOutcome | None = None
    lpar_uuid: str | None = None
    change_location: ChangeLocation | None = None
    resource: Mapping[str, object] | None = None


@dataclass(frozen=True)
class _Server:
    uuid: str
    system: str | None
    number: int | None
    name: str | None = None

    @property
    def path(self) -> str:
        return f"/rest/api/uom/VirtualIOServer/{self.uuid}?group=ViosSCSIMapping"


async def _server(hmc: HMCClient, selector: str, system: str | None) -> _Server:
    return _Server(
        *await storage_partition(hmc, selector, await _scope(hmc, system), vios=True)
    )


@dataclass(frozen=True)
class _View:
    node: ET.Element
    system: str
    rows: tuple[_Row, ...]
    etag: str | None

    def selected(self, identity: str) -> _Row:
        found = [row for row in self.rows if storage_mapping_id(row) == identity]
        if len(found) != 1:
            raise ValueError(
                f"Expected one mapping {identity!r}. Refresh VIOS inventory."
            )
        return found[0]


async def _view(
    hmc: HMCClient,
    server: _Server,
    *,
    client: str | None = None,
    number: int | None = None,
) -> _View:
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        server.path,
        uuid_path_arguments={"vios_uuid": server.uuid},
        headers=hmc._uom_headers("VirtualIOServer"),
    )
    try:
        [(node, entry)] = inventory._observations(
            response, "VirtualIOServer", collection=False
        )
        system = parent_system(entry["Resource"])
        if server.system and system != resource_uuid_key(server.system):
            raise ValueError("Different managed system")
        if (
            server.name is not None
            and _scalar(node, _UOM + "PartitionName") != server.name
        ):
            raise ValueError("Different VIOS name")
        vios_id = mappings._single_id(
            server.number, mappings._optional(node, "PartitionID")
        )
        rows = mappings._rows(node)
        owners = mappings._check_ownership(rows, str(response.request.url), system)
        for row in rows:
            for backing in row.findall(_UOM + "Storage/*"):
                if backing.get("href") is not None:
                    raise ValueError(
                        "Linked backing cannot be verified as inline storage"
                    )
        checked = mappings._checked_rows(
            rows,
            owners,
            server.uuid,
            vios_id,
            selected=resource_uuid_key(client) if client else None,
            partition_id=number,
            optical_only=False,
        )
        return _View(node, system, tuple(checked), response.headers.get("ETag"))
    except inventory._INVALID as exc:
        raise HMCError(
            "Invalid or incomplete mapping inventory. Refresh the VIOS."
        ) from exc


async def scoped_mappings(
    hmc: HMCClient,
    vios_uuid: str,
    *,
    system: str | None = None,
    number: int | None = None,
) -> tuple[_Row, ...]:
    return (await _view(hmc, _Server(vios_uuid, system, number))).rows


def _result(
    hmc: HMCClient,
    response: httpx.Response,
    kind: str,
    *,
    removal: bool,
    optical: bool = False,
    lpar: str | None = None,
    location: ChangeLocation | None = None,
) -> StorageMutationResult:
    try:
        read = installation_receipt if optical else acknowledgement
        receipt = read(hmc, response, kind)
        raw, job = receipt.raw, receipt.job
    except HMCOperationError as exc:
        if not removal:
            raise HMCOperationError(
                f"Unverified storage submission at {response.request.url.path}. Reconcile before retrying."
            ) from exc
        raw, job = None, None
    resource = raw.get("Resource") if raw else None
    return StorageMutationResult(
        raw, job, lpar, location, resource if isinstance(resource, dict) else None
    )


def _collection(row: _Row) -> tuple[VirtualDiskIdentity, ...]:
    disks = _disks(row["Resource"])
    if disks is None:
        raise HMCError("Missing disk collection. Refresh the volume group.")
    return disks


async def _require_backing(
    hmc: HMCClient, server: _Server, system: str, kind: StorageKind, name: str
) -> None:
    if kind == "VirtualDisk":
        groups = await hmc.list_volume_groups(server.uuid)
        inventory.group_system(groups, system)
        names = [disk.name for group in groups for disk in _collection(group)]
    else:
        detail = await hmc._guarded_vios(server.uuid)
        if parent_system(detail["Resource"]) != resource_uuid_key(system):
            raise HMCError("Physical volume inventory belongs to another system.")

        names = list(_physical_paths(detail["Resource"], {}))
    if names.count(name) != 1:
        raise ValueError(f"Expected one {kind} named {name!r}. Refresh VIOS storage.")


async def _write_mapping(
    hmc: HMCClient,
    server: _Server,
    view: _View,
    operation: str,
    *,
    note: str | Callable[[HMCError], str] = "",
) -> httpx.Response:
    ET.register_namespace("", UOM_NS)
    ET.register_namespace("atom", ATOM_NS)
    if not view.etag:
        raise HMCError("Missing mapping ETag. Refresh VIOS inventory.")
    return await wire._post_mappings(
        hmc,
        operation,
        server.path,
        server.uuid,
        view.node,
        view.etag,
        wire._ADAPTER_SIDE_EFFECT if operation == "map_storage" else note,
    )


def _name(value: str) -> None:
    checked_storage_selector(value, "storage name")
    if value != value.strip() or "/" in value:
        raise ValueError("Use an exact storage device name without slashes or padding.")


async def map_storage(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    kind: StorageKind,
    storage_name: str,
    target: str | None = None,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Map exactly one backing device. Acknowledgement still requires readback."""
    check_override(ownership_override)
    if kind not in STORAGE_KINDS:
        raise ValueError("Select PhysicalVolume or VirtualDisk.")
    _name(storage_name)
    if target is not None:
        _name(target)
    server = await _server(hmc, vios_name_or_uuid, system_name_or_uuid)
    owner = await mutation_target(
        hmc,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
        resolved_system_uuid=server.system,
    )
    await authorize_lpar_mutation(
        hmc, owner.system, owner.name, ownership_override=ownership_override
    )
    await _require_backing(hmc, server, owner.system_uuid, kind, storage_name)
    return await _submit_mapping(hmc, server, owner, kind, storage_name, target)


async def _submit_mapping(
    hmc: HMCClient,
    server: _Server,
    owner: MutationTarget,
    kind: StorageKind,
    storage_name: str,
    target: str | None,
) -> StorageMutationResult:
    """Edit exactly the scoped and versioned VIOS document checked for this client."""
    view = await _view(hmc, server, client=owner.uuid, number=owner.number)
    if view.system != resource_uuid_key(owner.system_uuid):
        raise HMCError("VIOS and client must belong to the same managed system.")

    def document(system: str) -> str:
        return build_vscsi_mapping_document(
            kind,
            storage_name,
            hmc.get_lpar_link(system, owner.uuid),
            target_device=target,
        )

    wire._append_mapping("map_storage", document)(
        _one(view.node, _UOM + "VirtualSCSIMappings"), view.system
    )
    response = await _write_mapping(hmc, server, view, "map_storage")
    return _result(
        hmc,
        response,
        "VirtualIOServer",
        removal=False,
        lpar=owner.uuid,
        location=owner.location,
    )


def _mapping_evidence(row: _Row) -> _Row:
    """Compare checked links without changing the mapping used for the edit."""

    def checked_link(link: _Row) -> _Row:
        href = link["href"]
        path = urlsplit(href).path
        return {**link, "href": href.replace(path, _path(path), 1)}

    client = "AssociatedLogicalPartition"
    evidence = {**row, client: checked_link(row[client])}
    for kind, backing in (row.get("Storage") or {}).items():
        if "VolumeGroup" in backing:
            device = {**backing, "VolumeGroup": checked_link(backing["VolumeGroup"])}
            evidence["Storage"] = {**row["Storage"], kind: device}
    return evidence


async def detach_storage_mapping(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    mapping_id: str,
    *,
    system_name_or_uuid: str | None = None,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Authorize one client, detach its exact target, then return a job or prove absence."""
    check_override(ownership_override)
    if mapping_id.count("/") != 1 or any(
        not part.strip() for part in mapping_id.split("/")
    ):
        raise ValueError("Supply server adapter/target device.")
    server = await _server(hmc, vios_name_or_uuid, system_name_or_uuid)
    original = await _view(hmc, server)
    selected = original.selected(mapping_id)
    client = wire.mapping_lpar_uuid(selected)
    if not client:
        raise ValueError("Missing mapping client UUID.")
    owner = await mutation_target(
        hmc,
        client,
        system_name_or_uuid,
        ownership_override,
        resolved_system_uuid=original.system,
    )
    await authorize_lpar_mutation(
        hmc, owner.system, owner.name, ownership_override=ownership_override
    )
    server = _Server(server.uuid, original.system, server.number)
    view = await _view(hmc, server, client=client, number=owner.number)
    if _mapping_evidence(view.selected(mapping_id)) != _mapping_evidence(selected):
        raise HMCError("Mapping changed during authorization. Refresh VIOS inventory.")
    wire._detach_mapping(server.uuid, mapping_id, client)(
        _one(view.node, _UOM + "VirtualSCSIMappings"), view.system
    )
    response = await _write_mapping(hmc, server, view, "detach_storage_mapping")
    result = _result(
        hmc,
        response,
        "VirtualIOServer",
        removal=True,
        lpar=client,
        location=owner.location,
    )
    if result.job is None:
        try:
            after = await _view(hmc, server, client=client, number=owner.number)
            if any(storage_mapping_id(row) == mapping_id for row in after.rows):
                raise ValueError("Mapping still present")
        except HMCTLSFingerprintError:
            raise
        except (ValueError, HMCError) as exc:
            raise HMCOperationError(
                f"Removal unverified. Reconcile {mapping_id!r} on VIOS {server.uuid}."
            ) from exc
    return result


@dataclass(frozen=True)
class _Group:
    server: _Server
    uuid: str
    listed: _Row
    rows: list[_Row]

    async def read(
        self, hmc: HMCClient
    ) -> tuple[str | None, ET.Element, tuple[VirtualDiskIdentity, ...]]:
        path = (
            f"/rest/api/uom/VirtualIOServer/{self.server.uuid}/VolumeGroup/{self.uuid}"
        )
        response = await hmc._request_with_uuid_path_arguments(
            "GET",
            path,
            uuid_path_arguments={"vios_uuid": self.server.uuid, "vg_uuid": self.uuid},
            headers=hmc._uom_headers("VolumeGroup", include_schema_version=False),
        )
        try:
            [(node, row)] = inventory._observations(
                response, "VolumeGroup", collection=False
            )
            inventory._check_group_identity(self.listed["Resource"], row["Resource"])
            inventory.group_system([row], self.server.system)
            inventory._disks(node, row["Resource"])
            disks = _collection(row)
            inventory._duplicates(
                item.unique_device_id for item in disks if item.unique_device_id
            )
            return response.headers.get("ETag"), node, disks
        except inventory._INVALID as exc:
            raise HMCError(
                "Unverified volume group detail. Refresh VIOS inventory."
            ) from exc


def _listed_group(rows: list[_Row], uuid: str) -> _Row:
    key = resource_uuid_key(uuid)
    matches = [row for row in rows if resource_uuid_key(row["UUID"]) == key]
    if len(matches) != 1:
        raise ValueError("Missing or repeated group")
    return matches[0]


async def _group(
    hmc: HMCClient,
    vios: str,
    group: str,
    system: str | None,
    *,
    fresh_name: str | None = None,
) -> _Group:
    server = await _server(hmc, vios, system)
    uuid, rows, scope = await selected_group(hmc, server.uuid, group, server.system)
    if fresh_name is not None and any(
        disk.name == fresh_name for row in rows for disk in _collection(row)
    ):
        raise HMCError(
            f"Virtual disk {fresh_name!r} already exists on VIOS {server.uuid}. Choose a fresh name.",
            status_code=409,
        )
    listed = _listed_group(rows, uuid)
    return _Group(_Server(server.uuid, scope, server.number), uuid, listed, rows)


async def _edit(
    hmc: HMCClient, group: _Group, proof: _Row | None = None
) -> tuple[str, ET.Element, tuple[VirtualDiskIdentity, ...]]:
    etag, node, disks = await group.read(hmc)
    listed = _collection(group.listed)
    if proof is not None:
        detail = element_to_dict(node)
        if not isinstance(detail, dict) or set(disks) != set(listed):
            raise HMCError("Unverified edit inventory. Refresh the volume group.")
        proof.update(_disk_snapshot(group.rows, group.uuid, detail=detail))
    elif disks != listed:
        raise HMCError(
            "Disk inventory changed during selection. Refresh the volume group."
        )
    ET.register_namespace("", UOM_NS)
    ET.register_namespace("atom", ATOM_NS)
    return wire._required_etag(etag), node, disks


async def create_virtual_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    name: str,
    capacity_mib: int,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Create a fresh disk in a writer-serialized volume group."""
    group, node, etag = await _prepare_disk(
        hmc, vios_name_or_uuid, vg_uuid, name, capacity_mib, system_name_or_uuid
    )
    response = await _post_disk(hmc, group, node, etag)
    return _result(hmc, response, "VolumeGroup", removal=False)


async def _prepare_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    name: str,
    capacity_mib: int,
    system_name_or_uuid: str | None,
    proof: _Row | None = None,
) -> tuple[_Group, ET.Element, str]:
    _name(name)
    if type(capacity_mib) is not int:
        raise ValueError("Pass an integer capacity_mib in whole GiB.")
    validate_virtual_disk(name, capacity_mib)
    element = DET.fromstring(build_virtual_disk_element(name, capacity_mib))
    group = await _group(
        hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid, fresh_name=name
    )
    etag, node, _ = await _edit(hmc, group, proof)
    wire._insert_disk(node, name, element)
    return group, node, etag


async def _post_disk(
    hmc: HMCClient, group: _Group, node: ET.Element, etag: str
) -> httpx.Response:
    _, response = await wire._post_group(
        hmc, group.server.uuid, group.uuid, node, "create_virtual_disk", etag
    )
    return response


def _returned_disk(
    response: httpx.Response, system: str, name: str, capacity_mib: int
) -> tuple[_Row, VirtualDiskIdentity]:
    url = response.request.url
    if (
        response.status_code not in (200, 201)
        or "link" in response.headers
        or "content-range" in response.headers
    ):
        raise ValueError("Incomplete disk acknowledgement")
    for header in ("location", "content-location"):
        if header in response.headers and _reference(
            response.headers[header], str(url), ""
        ) != _path(url.path):
            raise ValueError("Unexpected volume group in disk acknowledgement")
    [(node, returned)] = inventory._document_rows(
        response,
        "VolumeGroup",
        observed_payload(response, url.path),
        collection=False,
    )
    inventory.group_system([returned], system)
    inventory._disks(node, returned["Resource"])
    disks = _collection(returned)
    inventory._duplicates(d.unique_device_id for d in disks if d.unique_device_id)
    [created] = [disk for disk in disks if disk.name == name]
    if created.capacity_mib != capacity_mib:
        raise ValueError("Conflicting disk capacity")
    return returned, created


def _fingerprint(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _backings(resource: _Row) -> dict[str, str]:
    values: dict[str, str] = {}
    inventory._remember_identity(values, None, resource)
    return {key: _fingerprint(value) for key, value in values.items()}


def _prior_backings(proof: object) -> dict[str, str]:
    known = proof.get("selected") if isinstance(proof, dict) else None
    if (
        not isinstance(known, dict)
        or set(known) - {"GroupSerialID", "UniqueDeviceID"}
        or any(
            not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value)
            for value in known.values()
        )
    ):
        raise HMCError("Missing group evidence. Reconcile the original disk creation.")
    return known


def _disk_set(
    row: _Row, created: str | None, devices: list[str]
) -> list[tuple[str, str, float | None]]:
    disks = []
    for disk in _collection(row):
        if not disk.unique_device_id:
            raise ValueError("Disk has no device identity")
        devices.append(disk.unique_device_id)
        if disk.name != created:
            disks.append((disk.name, disk.unique_device_id, disk.capacity_mib))
    return sorted(disks)


def _disk_snapshot(
    rows: list[_Row],
    group: str,
    *,
    detail: _Row | None = None,
    created: str | None = None,
    proof: object = None,
) -> _Row:
    """Require the complete original inventory after removing only the new disk.

    Hash the sorted set to bound the journal. A sparse selected group may acquire
    additional identifiers. Preserve each observation and check it against peers.
    """
    prior = _prior_backings(proof) if created is not None else {}
    known = dict(prior)
    if detail is not None:
        inventory._remember_identity(known, None, _backings(detail))
    selected = resource_uuid_key(group)
    groups: dict[str, object] = {}
    devices: list[str] = []
    peers: list[dict[str, str]] = []
    for row in rows:
        key = resource_uuid_key(row["UUID"])
        resource = row["Resource"]
        backing = _backings(resource)
        if key == selected:
            inventory._remember_identity(known, None, backing)
        else:
            peers.append(backing)
        groups[key] = (
            leaf_text(resource.get("GroupName")),
            None if key == selected else backing,
            _disk_set(row, created if key == selected else None, devices),
        )
    if len(groups) != len(rows) or selected not in groups:
        raise ValueError("Missing or repeated group")
    inventory._unique_group_backings([*peers, known])
    inventory._duplicates(devices)
    if created is not None and proof != {
        "selected": prior,
        "inventory": _fingerprint((groups, prior)),
    }:
        raise ValueError("Prior disk inventory changed")
    return {"selected": known, "inventory": _fingerprint((groups, known))}


async def _provision_disk(
    hmc: HMCClient,
    vios: str,
    group_uuid: str,
    name: str,
    capacity_mib: int,
    system: str,
    proof: _Row,
) -> str:
    """Bind the actual edit and any synchronous receipt to the before inventory."""
    try:
        group, edited, etag = await _prepare_disk(
            hmc, vios, group_uuid, name, capacity_mib, system, proof
        )
        key = resource_uuid_key(group.uuid)
        response = await _post_disk(hmc, group, edited, etag)
        returned, created = _returned_disk(response, system, name, capacity_mib)
        peers = [row for row in group.rows if resource_uuid_key(row["UUID"]) != key]
        proof.update(_disk_snapshot([*peers, returned], key, created=name, proof=proof))
        if not created.unique_device_id:
            raise ValueError("Missing returned device identity")
        return created.unique_device_id
    except inventory._INVALID as exc:
        raise HMCError(
            "Unverified disk creation. Reconcile the volume group before continuing."
        ) from exc


def _reject_references(rows: tuple[_Row, ...], disk: VirtualDiskIdentity) -> None:
    for row in rows:
        storage = row.get("Storage")
        if not storage:
            continue
        for backing in storage.values():
            name = leaf_text(backing.get("DiskName"))
            device = leaf_text(backing.get("UniqueDeviceID"))
            if (
                name == disk.name
                or disk.unique_device_id
                and device == disk.unique_device_id
            ):
                raise HMCError(
                    "Disk is referenced by a VIOS mapping. Reconcile it before deletion."
                )


async def delete_virtual_disk(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    disk_name: str,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Remove one unreferenced disk. Caller must establish provenance and serialize writers."""
    _name(disk_name)
    group = await _group(hmc, vios_name_or_uuid, vg_uuid, system_name_or_uuid)
    etag, node, disks = await _edit(hmc, group)
    disk = next((disk for disk in disks if disk.name == disk_name), None)
    if not disk:
        raise ValueError(f"Missing disk {disk_name!r}. Reconcile the original group.")
    view = await _view(hmc, group.server)
    _reject_references(view.rows, disk)
    collection = _one(node, _UOM + "VirtualDisks")
    [selected] = wire._disks_named(collection, disk_name)
    collection.remove(selected)
    _, response = await wire._post_group(
        hmc, group.server.uuid, group.uuid, node, "delete_virtual_disk", etag
    )
    result = _result(hmc, response, "VolumeGroup", removal=True)
    if result.job is None:
        try:
            _, _, after = await group.read(hmc)
            if any(
                item.name == disk_name
                or disk.unique_device_id
                and item.unique_device_id == disk.unique_device_id
                for item in after
            ):
                raise ValueError("Selected disk is still present")
        except HMCTLSFingerprintError:
            raise
        except (ValueError, HMCError) as exc:
            raise HMCOperationError(
                f"Removal unverified. Reconcile disk {disk_name!r} in group {group.uuid}."
            ) from exc
    return result
