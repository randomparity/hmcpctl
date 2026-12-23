"""HMCClient adapters mixin.

The full client is assembled in :mod:`hmcpctl.client` by inheriting every
domain mixin; this module only defines methods for adapters.
"""

from __future__ import annotations

from typing import Any

from hmcpctl.client.client_parse import parse_hmc_feed

from ..documents.adapters import (
    ClientNetworkAdapterSpec,
    build_client_network_adapter_document,
    build_vfc_adapter_document,
    build_vscsi_adapter_document,
)
from .client_contracts import (
    AdaptersClient,
    AdapterType,
    StorageAdapterType,
    _reject_non_uuid_path_argument,
    validate_adapter_type,
    validate_storage_adapter_type,
)


class AdaptersMixin:
    async def list_adapters(
        self: AdaptersClient,
        lpar_uuid: str,
        adapter_type: AdapterType,
        *,
        allow_empty_network: bool = False,
    ) -> list[dict[str, Any]]:
        """List one adapter kind, requiring complete network-adapter inventory.

        ClientNetworkAdapter returns [] for a complete, empty Atom feed.
        allow_empty_network also accepts HTTP 204 when explicitly proving absence;
        it does not change other adapter kinds. The default remains strict.
        Unaccepted HTTP 204, blank responses, pagination and ambiguous entries raise
        HMCError. Other adapter kinds return [] for an empty successful response.

        Raises:
            ValueError: If adapter_type is unsupported or lpar_uuid is invalid.
            HMCError: If the request fails, the response is malformed, or network
                inventory is unavailable or incomplete.
        """
        validate_adapter_type(adapter_type)
        if adapter_type == "ClientNetworkAdapter":
            return await _complete_network_adapter_feed(
                self, lpar_uuid, allow_empty=allow_empty_network
            )
        return await self.list_child("LogicalPartition", lpar_uuid, adapter_type)

    async def delete_adapter(
        self: AdaptersClient,
        lpar_uuid: str,
        adapter_type: AdapterType,
        adapter_uuid: str,
    ) -> None:
        """Delete one adapter from a logical partition.

        Raises:
            ValueError: If adapter_type is unsupported, or lpar_uuid or
                adapter_uuid is invalid.
            HMCError: If the HMC request fails.
        """
        validate_adapter_type(adapter_type)
        await self.delete_child(
            "LogicalPartition", lpar_uuid, adapter_type, adapter_uuid
        )

    async def get_storage_adapter(
        self: AdaptersClient,
        lpar_uuid: str,
        adapter_type: StorageAdapterType,
        adapter_uuid: str,
    ) -> dict[str, Any] | None:
        """GET one client storage adapter instance; None on an empty response.

        Raises:
            ValueError: If adapter_type is not a client storage type, or a UUID is
                invalid.
            HMCError: If the HMC answers outside 200/204 (404 included).
        """
        validate_storage_adapter_type(adapter_type)
        # One literal path per type, so the live-vocabulary gate checks each endpoint.
        if adapter_type == "VirtualSCSIClientAdapter":
            template = "/rest/api/uom/LogicalPartition/{}/VirtualSCSIClientAdapter/{}"
        else:
            template = (
                "/rest/api/uom/LogicalPartition/{}/VirtualFibreChannelClientAdapter/{}"
            )
        path = template.format(lpar_uuid, adapter_uuid)
        xml = await self._get(
            path,
            adapter_type,
            uuid_path_arguments={"lpar_uuid": lpar_uuid, "adapter_uuid": adapter_uuid},
        )
        entries = parse_hmc_feed(xml, path) if xml else []
        return entries[0] if entries else None

    async def add_vscsi_adapter(
        self: AdaptersClient,
        lpar_uuid: str,
        vios_partition_id: int,
        vios_slot: int,
        slot_number: int | None = None,
    ) -> dict[str, Any] | None:
        """Add a Virtual SCSI client adapter, paired to a VIOS server adapter."""

        xml = build_vscsi_adapter_document(vios_partition_id, vios_slot, slot_number)
        return await self.create_child(
            "LogicalPartition", lpar_uuid, "VirtualSCSIClientAdapter", xml
        )

    async def add_vfc_adapter(
        self: AdaptersClient,
        lpar_uuid: str,
        vios_partition_id: int,
        vios_slot: int,
        slot_number: int | None = None,
    ) -> dict[str, Any] | None:
        """Add a Virtual Fibre Channel (NPIV) client adapter, paired to a VIOS."""

        xml = build_vfc_adapter_document(vios_partition_id, vios_slot, slot_number)
        return await self.create_child(
            "LogicalPartition", lpar_uuid, "VirtualFibreChannelClientAdapter", xml
        )

    async def add_network_adapter(
        self: AdaptersClient, lpar_uuid: str, spec: ClientNetworkAdapterSpec
    ) -> dict[str, Any] | None:
        """Add a Virtual Ethernet client network adapter to an LPAR."""

        row, _ = await _add_network_adapter(self, lpar_uuid, spec)
        return row


async def _add_network_adapter(
    self: AdaptersClient, lpar_uuid: str, spec: ClientNetworkAdapterSpec
) -> tuple[dict[str, Any] | None, str | None]:
    """Return this PUT's projected row and member UUID independently."""
    from hmcpctl.client._network_response import creation

    _reject_non_uuid_path_argument("lpar_uuid", lpar_uuid)
    path = f"/rest/api/uom/LogicalPartition/{lpar_uuid}/ClientNetworkAdapter"
    xml = build_client_network_adapter_document(spec)
    response = await self._write_uom_response(
        "PUT",
        path,
        xml,
        resource_type="ClientNetworkAdapter",
        include_schema_version=False,
        uuid_path_arguments={"lpar_uuid": lpar_uuid},
        success_codes=(200, 201, 202, 204),
    )
    return creation(
        response,
        "ClientNetworkAdapter",
        lpar_uuid,
        switch_number=spec.virtual_switch_id,
    )


async def _complete_network_adapter_feed(
    self: AdaptersClient, lpar_uuid: str, *, allow_empty: bool = False
) -> list[dict[str, Any]]:
    """Read complete inventory for network listing and creation identity proof.

    An empty collection (HTTP 204) is refused as unavailable unless *allow_empty*:
    a caller proving an adapter absent reads it as no adapters (ADR 0325).
    """
    path = f"/rest/api/uom/LogicalPartition/{lpar_uuid}/ClientNetworkAdapter"
    response = await self._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"lpar_uuid": lpar_uuid},
        headers=self._uom_headers("ClientNetworkAdapter"),
    )
    from hmcpctl.client._network_response import rows

    return rows(response, "ClientNetworkAdapter", lpar_uuid, allow_empty=allow_empty)
