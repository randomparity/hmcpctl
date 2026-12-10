"""Optical media and web File Broker operations for the composed HMC client."""

from __future__ import annotations

# ElementTree builds and serializes documents; defusedxml parses HMC responses.
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import AsyncIterator
from typing import Any

import httpx
from defusedxml import ElementTree as DET
from defusedxml.common import DefusedXmlException

from hmcpctl.client.client_contracts import (
    StorageClient,
    _reject_non_uuid_path_argument,
)
from hmcpctl.client.client_parse import parse_hmc_feed
from hmcpctl.client.client_storage import (
    _ADAPTER_SIDE_EFFECT,
    _UOM_NS,
    _UUID_PATTERN,
    _append_mapping,
    _mapping_targets_lpar,
    _required_etag,
    _rmw_vios_mapping,
    _whole_gib,
    lpar_uuid_from_href,
)
from hmcpctl.documents.storage import (
    build_virtual_optical_mapping_document,
    build_web_file_document,
)
from hmcpctl.errors import HMCError, HMCTransportError
from hmcpctl.xmlutil import WEB_NS, localname

_WEB_FILE_PATH = "/rest/api/web/File"
_WEB_FILE_TYPE = "application/vnd.ibm.powervm.web+xml; type=File"


def _extract_optical_media(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return media entries from the repository nesting V10R3 sends.

    ``MediaRepositories/VirtualMediaRepository/OpticalMedia/VirtualOpticalMedia``
    is the only nesting captured (#1202) or documented
    (docs/refs/hmc-rest-api-p10/virtual-storage-management/215-virtual-media-repository.md).
    """
    optical_media: list[dict[str, Any]] = []
    for entry in entries:
        resource = entry.get("Resource")
        if not isinstance(resource, dict):
            continue
        repositories = resource.get("MediaRepositories")
        if not isinstance(repositories, dict):
            continue
        repository = repositories.get("VirtualMediaRepository")
        if not isinstance(repository, dict):
            continue
        media_container = repository.get("OpticalMedia")
        if not isinstance(media_container, dict):
            continue
        media = media_container.get("VirtualOpticalMedia", [])
        if isinstance(media, list):
            optical_media.extend(item for item in media if isinstance(item, dict))
        elif isinstance(media, dict):
            optical_media.append(media)
    return optical_media


def _filter_optical_mappings(
    mappings: list[dict[str, Any]], lpar_uuid: str | None
) -> list[dict[str, Any]]:
    """Keep optical-backed mappings, optionally scoped to one client LPAR."""
    optical = [
        mapping
        for mapping in mappings
        if isinstance(mapping.get("Storage"), dict)
        and "VirtualOpticalMedia" in mapping["Storage"]
    ]
    if lpar_uuid is None:
        return optical
    return [mapping for mapping in optical if _mapping_targets_lpar(mapping, lpar_uuid)]


# The HMC's 500 body when a mapping create names a VTD another mapping holds,
# captured on V10R3 (#1284, fixture rest-vios-optical-mapping-vtd-in-use).
_VTD_NAME_IN_USE = "name is already used in another mapping"


def _optical_target_in_use(
    target_device: str | None,
    media_name: str | None = None,
    lpar_uuid: str | None = None,
) -> str:
    device = (
        f"Target device {target_device!r}" if target_device else "The target device"
    )
    lpar = f" to LPAR {lpar_uuid}" if lpar_uuid else ""
    media = f" with media {media_name!r}" if media_name else ""
    return (
        f"{device} is already mapped on the VIOS{lpar}{media}. "
        "Name a different target_device, "
        "or, if media is mapped to it, unmount that media first (unmount-optical-media); "
        "loading media into an existing device is not supported yet."
    )


def _refuse_mapped_optical_target(mappings: ET.Element, target_device: str) -> None:
    """Refuse, before any POST, a target device an optical mapping already names (#1283)."""
    for mapping in mappings.findall(f"{{{_UOM_NS}}}VirtualSCSIMapping"):
        name = mapping.find(
            f"{{{_UOM_NS}}}TargetDevice/{{{_UOM_NS}}}VirtualOpticalTargetDevice"
            f"/{{{_UOM_NS}}}TargetName"
        )
        if name is not None and name.text == target_device:
            media = mapping.findtext(
                f"{{{_UOM_NS}}}Storage/{{{_UOM_NS}}}VirtualOpticalMedia"
                f"/{{{_UOM_NS}}}MediaName"
            )
            partition = mapping.find(f"{{{_UOM_NS}}}AssociatedLogicalPartition")
            lpar = lpar_uuid_from_href(
                partition.get("href") if partition is not None else None
            )
            raise HMCError(_optical_target_in_use(target_device, media, lpar), 409)


class OpticalMediaMixin:
    async def _web_file_create(
        self: StorageClient, vios_uuid: str, filename: str, size_bytes: int
    ) -> str:
        """Create the web File an ISO upload streams into; return its FileUUID (ADR 0177)."""
        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        response = await self._request(
            "PUT",
            _WEB_FILE_PATH,
            content=build_web_file_document(
                filename=filename, size_bytes=size_bytes, vios_uuid=vios_uuid
            ),
            headers=self._web_headers(
                {"Content-Type": _WEB_FILE_TYPE, "Accept": "*/*"}
            ),
        )
        if response.status_code not in (200, 201):
            raise HMCError(
                f"Web File create failed for {filename}",
                response.status_code,
                response.text,
            )
        try:
            identities = DET.fromstring(response.text).findall(
                f".//{{{WEB_NS}}}FileUUID"
            )
        except (ET.ParseError, DefusedXmlException) as exc:
            raise HMCError(
                "Web File create response is not XML",
                response.status_code,
                response.text,
            ) from exc
        file_uuid = (identities[0].text or "").strip() if len(identities) == 1 else ""
        if not _UUID_PATTERN.match(file_uuid):
            raise HMCError(
                "Web File create response must carry exactly one UUID FileUUID",
                response.status_code,
                response.text,
            )
        return file_uuid

    async def _web_file_upload(
        self: StorageClient,
        file_uuid: str,
        content: AsyncIterator[bytes],
        content_length: int,
    ) -> None:
        """Stream bounded ISO content into a web File; never buffer it (ADR 0052).

        The HMC answers only once it has taken the whole file, later the larger
        the ISO, so the read wait is ``max(timeout, upload_timeout)`` (ADR 0177, #1055).
        """
        read = max(self.config.timeout, self.config.upload_timeout)
        path = f"{_WEB_FILE_PATH}/contents/{file_uuid}"
        try:
            response = await self._request_with_uuid_path_arguments(
                "PUT",
                path,
                uuid_path_arguments={"file_uuid": file_uuid},
                content=content,
                headers=self._web_headers(
                    {
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(content_length),
                        "Accept": "*/*",
                    }
                ),
                timeout=httpx.Timeout(self.config.timeout, read=read),
            )
        except HMCTransportError as exc:
            if not isinstance(exc.__cause__, httpx.ReadTimeout):
                raise
            raise HMCTransportError(
                f"PUT {path} got no complete response within {read:g}s after streaming "
                "the ISO. The HMC may still import it; check list-optical-media before "
                f"retrying. Increase HMC_UPLOAD_TIMEOUT above {read:g} for a slower HMC."
            ) from exc
        if response.status_code not in (200, 201, 202, 204):
            raise HMCError(
                f"Web File upload failed for {file_uuid}",
                response.status_code,
                response.text,
            )

    async def _web_file_delete(self: StorageClient, file_uuid: str) -> None:
        """Release a web File after an ISO upload; an absent File is already released."""
        response = await self._request_with_uuid_path_arguments(
            "DELETE",
            f"{_WEB_FILE_PATH}/{file_uuid}",
            uuid_path_arguments={"file_uuid": file_uuid},
            headers=self._web_headers({"Accept": "*/*"}),
        )
        if response.status_code not in (200, 202, 204, 404):
            raise HMCError(
                f"Web File delete failed for {file_uuid}",
                response.status_code,
                response.text,
            )

    async def create_optical_media(
        self: StorageClient,
        vios_uuid: str,
        vg_uuid: str,
        media_name: str,
        size_mib: int,
    ) -> dict[str, Any] | None:
        """Create a blank VirtualOpticalMedia (ISO container) in the repository.

        Uses a read-modify-write pattern: GET the full VolumeGroup XML, inject a
        VirtualOpticalMedia node into the OpticalMedia container inside the
        VirtualMediaRepository, then POST the modified XML back with If-Match set to
        the GET's ETag (ADR 0171).

        The HMC XSD structure inside VirtualMediaRepository is:
          Metadata, OpticalMedia (container for VirtualOpticalMedia entries),
          RepositoryName, RepositorySize.

        ``size_mib`` is MiB; the medium's Size is GiB, so it is sent as
        ``size_mib / 1024`` and must be a whole number of GiB.

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.
        """
        size_gib = _whole_gib(size_mib)
        etag, vg_elem, _raw = await self._get_vg_raw_xml(vios_uuid, vg_uuid)

        vmlib = self._find_vmlib(vg_elem)
        if vmlib is None:
            raise HMCError(
                "No VirtualMediaRepository found in VolumeGroup — "
                "call create_media_repository first",
                404,
                "",
            )

        opt_media_tag = f"{{{_UOM_NS}}}OpticalMedia"
        opt_media = vmlib.find(opt_media_tag)
        if opt_media is None:
            repo_name_idx = next(
                (
                    i
                    for i, c in enumerate(list(vmlib))
                    if localname(c.tag) == "RepositoryName"
                ),
                None,
            )
            opt_media = ET.Element(
                opt_media_tag,
                attrib={"kb": "CUD", "kxe": "false", "schemaVersion": "V1_0"},
            )
            ET.SubElement(
                ET.SubElement(opt_media, f"{{{_UOM_NS}}}Metadata"),
                f"{{{_UOM_NS}}}Atom",
            )
            if repo_name_idx is not None:
                vmlib.insert(repo_name_idx, opt_media)
            else:
                vmlib.append(opt_media)

        vom_tag = f"{{{_UOM_NS}}}VirtualOpticalMedia"
        vom = ET.SubElement(opt_media, vom_tag, attrib={"schemaVersion": "V1_0"})
        meta = ET.SubElement(vom, f"{{{_UOM_NS}}}Metadata")
        ET.SubElement(meta, f"{{{_UOM_NS}}}Atom")
        # The captured V10R3 child order and attributes (#1385), less the server-set
        # MediaUDID that the capture places between MediaName and MountType.
        # The HMC XSD names the size field Size, not MediaSize, and measures it in GiB.
        for tag, kb, text in (
            ("MediaName", "CUR", media_name),
            ("MountType", "CUD", "rw"),
            ("Size", "CUR", str(size_gib)),
        ):
            child = ET.SubElement(
                vom, f"{{{_UOM_NS}}}{tag}", attrib={"kb": kb, "kxe": "false"}
            )
            child.text = text

        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, etag=_required_etag(etag)
        )

    async def delete_optical_media(
        self: StorageClient, vios_uuid: str, vg_uuid: str, media_name: str
    ) -> dict[str, Any] | None:
        """Delete a VirtualOpticalMedia (ISO image) from the media repository.

        Uses a read-modify-write pattern: GET the full VolumeGroup XML, remove the
        named VirtualOpticalMedia node from the OpticalMedia container, then POST back
        with If-Match set to the GET's ETag (ADR 0171).

        The HMC may ignore If-Match (observed on V10R3 M1060, ADR 0328), so this
        whole-group write can silently lose a concurrent change. Callers must
        serialize writers to the same VolumeGroup.
        """
        etag, vg_elem, _raw = await self._get_vg_raw_xml(vios_uuid, vg_uuid)

        vmlib = self._find_vmlib(vg_elem)
        if vmlib is None:
            return None  # Nothing to remove.

        opt_media_tag = f"{{{_UOM_NS}}}OpticalMedia"
        vom_tag = f"{{{_UOM_NS}}}VirtualOpticalMedia"
        name_tag = f"{{{_UOM_NS}}}MediaName"

        opt_media = vmlib.find(opt_media_tag)
        if opt_media is None:
            return None  # Nothing to remove.

        to_remove: ET.Element | None = None
        for vom in list(opt_media.findall(vom_tag)):
            n = vom.find(name_tag)
            if n is not None and n.text == media_name:
                to_remove = vom
                break
        if to_remove is None:
            return None
        opt_media.remove(to_remove)

        return await self._post_vg_xml(
            vios_uuid, vg_uuid, vg_elem, etag=_required_etag(etag)
        )

    async def list_optical_media(
        self: StorageClient, vios_uuid: str, vg_uuid: str
    ) -> list[dict[str, Any]]:
        """List Virtual Optical Media in the Virtual Media Repository.

        Returns a list of optical media entries (ISO containers) as the HMC sends
        them: V10R3 gives MediaName, MediaUDID, MountType and Size (GiB), with no
        MediaType. Returns empty list if the
        Volume Group does not exist or has no media repository.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}/VolumeGroup/{vg_uuid}"
        try:
            xml = await self._get(
                path,
                "VolumeGroup",
                include_schema_version=False,
                uuid_path_arguments={"vios_uuid": vios_uuid, "vg_uuid": vg_uuid},
            )
        except HMCError as exc:
            if exc.status_code == 404:
                return []
            raise
        if not xml:
            return []

        entries = parse_hmc_feed(xml, path)
        if not entries:
            return []

        return _extract_optical_media(entries)

    async def list_optical_mappings(
        self: StorageClient,
        vios_uuid: str,
        lpar_uuid: str | None = None,
    ) -> list[dict[str, Any]]:
        """List VirtualSCSIMappings for optical media on a VIOS, optionally filtered by LPAR.

        Returns only mappings that reference VirtualOpticalMedia backing, with media
        details and client LPAR information. Use lpar_uuid to scope mappings to a single LPAR.
        """
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping"
        xml = await self._get(
            path,
            "VirtualIOServer",
            uuid_path_arguments={"vios_uuid": vios_uuid},
        )
        if not xml:
            return []

        entries = parse_hmc_feed(xml, path)
        if not entries:
            return []

        detail = entries[0]
        mappings = detail.get("Resource", {}).get("VirtualSCSIMappings", {})
        if not isinstance(mappings, dict):
            return []
        mappings = mappings.get("VirtualSCSIMapping", [])
        if not isinstance(mappings, list):
            mappings = [mappings] if mappings else []

        return _filter_optical_mappings(
            [mapping for mapping in mappings if isinstance(mapping, dict)], lpar_uuid
        )

    async def create_optical_mapping(
        self: StorageClient,
        vios_uuid: str,
        media_name: str,
        lpar_uuid: str,
        target_device: str | None = None,
    ) -> dict[str, Any] | None:
        """Create an optical-media mapping and return its response entry, if any.

        The mapping document is built system-scoped from the managed-system UUID
        observed on the grouped VIOS GET this read-modify-write performs (ADR 0179),
        so lpar_uuid is validated here, before that GET.
        """
        _reject_non_uuid_path_argument("lpar_uuid", lpar_uuid)

        def _document(system_uuid: str) -> str:
            lpar_link = self.get_lpar_link(system_uuid, lpar_uuid)
            return build_virtual_optical_mapping_document(
                media_name,
                lpar_link,
                target_device=target_device,
            )

        append = _append_mapping("create_optical_mapping", _document)

        def _mutate(mappings: ET.Element, system_uuid: str | None) -> None:
            if target_device:
                _refuse_mapped_optical_target(mappings, target_device)
            append(mappings, system_uuid)

        def _note(failure: HMCError) -> str:
            if _VTD_NAME_IN_USE not in (failure.body or ""):
                return _ADAPTER_SIDE_EFFECT
            return f"{_optical_target_in_use(target_device)} {_ADAPTER_SIDE_EFFECT}"

        _reject_non_uuid_path_argument("vios_uuid", vios_uuid)
        path = f"/rest/api/uom/VirtualIOServer/{vios_uuid}?group=ViosSCSIMapping"
        response = await _rmw_vios_mapping(
            self,
            "create_optical_mapping",
            path,
            {"vios_uuid": vios_uuid},
            _mutate,
            _note,
        )
        entries = parse_hmc_feed(response, path) if response else []
        return entries[0] if entries else None
