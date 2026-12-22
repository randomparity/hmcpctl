"""Guarded optical media changes with explicit submission and removal evidence."""

from __future__ import annotations

import xml.etree.ElementTree as ET  # nosec B405 -- namespace registration only
from typing import Any

from hmcpctl import _api_storage_mutations as storage
from hmcpctl._api_lifecycle import mutation_target
from hmcpctl._api_storage_mutations import StorageMutationResult
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client import client_storage as wire
from hmcpctl.client import inventory
from hmcpctl.client.client_optical_media import _optical_failure_note
from hmcpctl.client.core import HMCClient, _typed_get_body
from hmcpctl.client.volume_group_inventory import _UOM, _one, _scalar
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.storage import (
    _repositories,
    build_virtual_optical_mapping_document,
    storage_mapping_id,
)
from hmcpctl.errors import HMCError, HMCOperationError, HMCTLSFingerprintError
from hmcpctl.operations.lpar.ownership import (
    MutationTarget,
    authorize_lpar_mutation,
    check_override,
)
from hmcpctl.operations.storage import iso_upload, optical
from hmcpctl.operations.storage.iso_upload import StorageUploadResult
from hmcpctl.operations.storage.resources import selected_group
from hmcpctl.ssh.vios_optical import MEDIA_NAME
from hmcpctl.xmlutil import ATOM_NS, leaf_text


async def upload_iso(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    media_name: str,
    iso_source: str,
    *,
    system_name_or_uuid: str | None = None,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> StorageUploadResult:
    """Transfer an allowlisted ISO and confirm visibility on the selected VIOS."""
    return await iso_upload.upload_iso(
        hmc,
        vios_name_or_uuid,
        vg_uuid,
        media_name,
        iso_source,
        system_name_or_uuid=system_name_or_uuid,
        expected_sha256=expected_sha256,
        expected_size=expected_size,
    )


def _media_name(name: str) -> None:
    if not MEDIA_NAME.fullmatch(name):
        raise ValueError("Supply a media_name matching [A-Za-z0-9_.]{1,79}.")


async def _authorized(
    hmc: HMCClient, vios: str, lpar: str, system: str | None, override: bool
) -> tuple[storage._Server, MutationTarget]:
    check_override(override)
    server = await storage._server(hmc, vios, system)
    owner = await mutation_target(
        hmc, lpar, system, override, resolved_system_uuid=server.system
    )
    await authorize_lpar_mutation(
        hmc, owner.system, owner.name, ownership_override=override
    )
    return storage._Server(
        server.uuid, owner.system_uuid, server.number, None if is_uuid(vios) else vios
    ), owner


async def _require_image(hmc: HMCClient, server: storage._Server, name: str) -> None:
    listing = await hmc.list_volume_groups(server.uuid)
    inventory.group_system(listing, server.system)
    found = 0
    for group in listing:
        response = await hmc._media_response(server.uuid, group["UUID"])
        if not _typed_get_body(response, response.request.url.path):
            raise HMCError("Missing group inventory. Refresh the VIOS before mounting.")
        identity = inventory.upload_identity(response, listing, server.system)
        if identity is not None:
            rows = inventory.media(response, listing, server.system, identity)
            found += sum(optical._optical_media(row).name == name for row in rows)
    if found != 1:
        raise ValueError(
            f"Expected one {name!r} on VIOS {server.uuid}. Check the repository."
        )


async def mount_optical_media(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    media_name: str,
    target_device: str | None = None,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Request one mapping. Confirm the binding separately after submission."""
    _media_name(media_name)
    if target_device is not None:
        storage._name(target_device)
    server, owner = await _authorized(
        hmc,
        vios_name_or_uuid,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
    )
    await _require_image(hmc, server, media_name)
    view = await storage._view(
        hmc,
        server,
        client=owner.uuid,
        number=owner.number,
    )
    mappings = _one(view.node, _UOM + "VirtualSCSIMappings")
    if target_device is not None:
        for device in mappings.findall(
            _UOM + "VirtualSCSIMapping/" + _UOM + "TargetDevice/*"
        ):
            if _scalar(device, _UOM + "TargetName") == target_device:
                raise HMCError(
                    f"Target {target_device!r} is occupied. Choose another target.", 409
                )

    def document(system: str) -> str:
        return build_virtual_optical_mapping_document(
            media_name, hmc.get_lpar_link(system, owner.uuid), target_device
        )

    wire._append_mapping("mount_optical_media", document)(mappings, view.system)
    response = await storage._write_mapping(
        hmc,
        server,
        view,
        "mount_optical_media",
        note=_optical_failure_note(target_device),
    )
    return storage._result(
        hmc,
        response,
        "VirtualIOServer",
        removal=False,
        optical=True,
        lpar=owner.uuid,
        location=owner.location,
    )


def _optical(row: dict[str, Any]) -> dict[str, Any]:
    return (row.get("Storage") or {}).get("VirtualOpticalMedia", {})


def _matches(view: storage._View, client: str, media: str) -> list[dict[str, Any]]:
    return [
        row
        for row in view.rows
        if leaf_text(_optical(row).get("MediaName")) == media
        and (linked := wire.mapping_lpar_uuid(row)) is not None
        and resource_uuid_key(linked) == resource_uuid_key(client)
    ]


async def unmount_optical_media(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    lpar_name_or_uuid: str,
    *,
    system_name_or_uuid: str | None = None,
    media_name: str,
    ownership_override: bool = False,
) -> StorageMutationResult:
    """Remove one exact mapping and retain its backing image."""
    _media_name(media_name)
    server, owner = await _authorized(
        hmc,
        vios_name_or_uuid,
        lpar_name_or_uuid,
        system_name_or_uuid,
        ownership_override,
    )
    view = await storage._view(
        hmc,
        server,
        client=owner.uuid,
        number=owner.number,
    )
    matches = _matches(view, owner.uuid, media_name)
    if len(matches) != 1 or not (identity := storage_mapping_id(matches[0])):
        raise ValueError(
            f"Expected one mapping for {media_name!r}. Check optical mappings."
        )
    wire._detach_mapping(server.uuid, identity, owner.uuid)(
        _one(view.node, _UOM + "VirtualSCSIMappings"), view.system
    )
    response = await storage._write_mapping(hmc, server, view, "unmount_optical_media")
    result = storage._result(
        hmc,
        response,
        "VirtualIOServer",
        removal=True,
        optical=True,
        lpar=owner.uuid,
        location=owner.location,
    )
    if result.job is None:
        try:
            after = await storage._view(
                hmc,
                server,
                client=owner.uuid,
                number=owner.number,
            )
            if _matches(after, owner.uuid, media_name) or any(
                storage_mapping_id(row) == identity for row in after.rows
            ):
                raise ValueError("Optical mapping still present")
        except HMCTLSFingerprintError:
            raise
        except (ValueError, HMCError) as exc:
            raise HMCOperationError(
                f"Unmount unverified. Reconcile {identity} on VIOS {server.uuid}.",
                status_code=exc.status_code if isinstance(exc, HMCError) else None,
            ) from exc
    return result


def _library(node: ET.Element) -> ET.Element:
    return _one(_one(node, _UOM + "MediaRepositories"), _UOM + "VirtualMediaRepository")


def _same_image(image: dict[str, Any], name: str, identifier: str | None) -> bool:
    return leaf_text(image.get("MediaName")) == name or (
        identifier is not None and leaf_text(image.get("MediaUDID")) == identifier
    )


def _check_siblings(
    node: ET.Element, resource: dict[str, Any], listed: dict[str, Any]
) -> None:
    """A deletion replaces the entire volume group under the detail ETag."""
    inventory._disks(node, resource)
    if storage._collection({"Resource": resource}) != storage._collection(listed):
        raise HMCError("Disks changed. Refresh volume group inventory.")
    advertised = listed["Resource"]
    if "MediaRepositories" in advertised and _repositories(
        advertised["MediaRepositories"]
    ) != _repositories(resource["MediaRepositories"]):
        raise HMCError("Media inventory changed. Refresh group inventory.")
    if "PhysicalVolumes" in advertised and advertised[
        "PhysicalVolumes"
    ] != resource.get("PhysicalVolumes"):
        raise HMCError("Physical volumes changed. Refresh group inventory.")


def _remove_image(
    node: ET.Element, rows: list[dict[str, Any]], media_name: str
) -> tuple[str, str | None]:
    library = _library(node)
    repository = _scalar(library, _UOM + "RepositoryName")
    if media_name not in [optical._optical_media(row).name for row in rows]:
        raise ValueError(f"Missing {media_name!r}. Check the selected repository.")
    collection = _one(library, _UOM + "OpticalMedia")
    [image] = [
        item
        for item in collection.findall(_UOM + "VirtualOpticalMedia")
        if _scalar(item, _UOM + "MediaName") == media_name
    ]
    identifier = (
        _scalar(image, _UOM + "MediaUDID")
        if image.find(_UOM + "MediaUDID") is not None
        else None
    )
    collection.remove(image)
    return repository, identifier


def _verify_absence(
    rows: list[dict[str, Any]], name: str, identifier: str | None
) -> None:
    for row in rows:
        optical._optical_media(row)
        if _same_image(row, name, identifier):
            raise ValueError("Image still present")


async def delete_optical_media(
    hmc: HMCClient,
    vios_name_or_uuid: str,
    vg_uuid: str,
    media_name: str,
    *,
    system_name_or_uuid: str | None = None,
) -> StorageMutationResult:
    """Remove one unreferenced image. Caller proves ownership and serializes writers."""
    _media_name(media_name)
    server = await storage._server(hmc, vios_name_or_uuid, system_name_or_uuid)
    uuid, listing, scope = await selected_group(
        hmc, server.uuid, vg_uuid, server.system
    )
    read = await hmc._media_response(server.uuid, uuid)
    known = inventory.upload_identity(read, listing, scope)
    if known is None:
        raise ValueError("Missing repository. Check the selected volume group.")
    node, resource, rows = inventory.media_document(read, listing, scope, known)
    listed = storage._listed_group(listing, uuid)
    _check_siblings(node, resource, listed)
    repository, identifier = _remove_image(node, rows, media_name)
    etag = wire._required_etag(read.headers.get("ETag"))
    server = storage._Server(
        server.uuid,
        known.get("system") or scope,
        server.number,
        None if is_uuid(vios_name_or_uuid) else vios_name_or_uuid,
    )
    view = await storage._view(hmc, server)
    if any(_same_image(_optical(row), media_name, identifier) for row in view.rows):
        raise HMCError(f"Image {media_name!r} is mapped. Unmount before deletion.")
    ET.register_namespace("", UOM_NS)
    ET.register_namespace("atom", ATOM_NS)
    _, response = await wire._post_group(
        hmc, server.uuid, uuid, node, "delete_optical_media", etag
    )
    result = storage._result(hmc, response, "VolumeGroup", removal=True, optical=True)
    if result.job is not None:
        return result
    try:
        after, _, remaining = inventory.media_document(
            await hmc._media_response(server.uuid, uuid),
            listing,
            view.system,
            known,
        )
        if _scalar(_library(after), _UOM + "RepositoryName") != repository:
            raise ValueError("Optical repository changed")
        _verify_absence(remaining, media_name, identifier)
    except HMCTLSFingerprintError:
        raise
    except (ValueError, HMCError) as exc:
        raise HMCOperationError(
            f"Deletion unverified. Reconcile {media_name!r} in group {uuid}.",
            status_code=exc.status_code if isinstance(exc, HMCError) else None,
        ) from exc
    return result
