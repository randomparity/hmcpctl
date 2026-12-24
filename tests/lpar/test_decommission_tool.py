"""Tests for the presentation-neutral LPAR decommission workflow and MCP tool."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from typing import Any, get_type_hints
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, fromstring, tostring

import httpx
import pytest
from conftest import assert_only_these_client_methods_used, live_fixture
from resource_uuid_cases import INVALID_UUIDS, MIXED, VALID_UUIDS

from hmcpctl.audit import sink as audit_sink
from hmcpctl.client.core import HMCClient
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCError, HMCTLSFingerprintError
from hmcpctl.jobs import PollSchedule, job_outcome, power_off_lpar_job
from hmcpctl.operations.lpar.assignments import WorkflowStep
from hmcpctl.operations.lpar.decommission.core import (
    DecommissionAdapterRecord,
    DecommissionBlastRadius,
    DecommissionResult,
    _vscsi_detach_inventory,
    decommission_lpar,
)
from hmcpctl.server_tools.lpar.decommission import decommission_handler
from hmcpctl.tool_catalog import TOOL_SECURITY
from hmcpctl.xmlutil import element_to_dict

# The served handler under a policy that permits and admits everything.
hmc_decommission_lpar = decommission_handler(
    TOOL_SECURITY, lambda _name: True, lambda *_args: None
)
ATOM = "{http://www.w3.org/2005/Atom}"
UOM = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
SYSTEM_UUID = "11111111-1111-1111-1111-111111111111"
LPAR_UUID = "22222222-2222-2222-2222-222222222222"
VIOS_UUID = "33333333-3333-3333-3333-333333333333"
OTHER_LPAR_UUID = "44444444-4444-4444-4444-444444444444"
TARGET_PARTITION_ID = "7"


def test_decommission_blast_radius_schema_is_named_and_complete() -> None:
    assert DecommissionBlastRadius.__required_keys__ == {
        "lpar_uuid",
        "lpar_name",
        "partition_id",
        "state",
        "owner",
        "adapters",
        "storage_mappings",
        "unresolved_storage_mapping_count",
        "unavailable_storage_source_count",
    }
    hints = get_type_hints(DecommissionBlastRadius)
    assert hints["adapters"] == tuple[DecommissionAdapterRecord, ...]
    assert DecommissionAdapterRecord.__required_keys__ == {"type", "uuid"}


def _workflow_steps(*entries: dict[str, Any]) -> tuple[WorkflowStep, ...]:
    return tuple(
        WorkflowStep(
            entry["step"],
            entry["status"],
            entry.get("result"),
            job_outcome(
                "job-uuid",
                {
                    "UUID": "job-uuid",
                    "Resource": {"JobID": "job-uuid", "Status": "COMPLETED_OK"},
                },
            )
            if entry["step"] == "power_off"
            and entry.get("result", {}).get("already_off") is False
            else None,
        )
        for entry in entries
    )


def _lpar(
    uuid: str = LPAR_UUID,
    *,
    name: str = "aix-prod",
    partition_id: str = TARGET_PARTITION_ID,
    state: str = "running",
) -> dict[str, object]:
    return {
        "UUID": uuid,
        "Resource": {
            "PartitionName": name,
            "PartitionID": partition_id,
            "PartitionState": state,
        },
    }


def _adapter(adapter_type: str, uuid: str) -> dict[str, object]:
    return {"UUID": uuid, "AdapterType": adapter_type}


_BACKINGS = {
    "PhysicalVolume": ("VolumeName", "PhysicalVolumeVirtualTargetDevice"),
    "VirtualDisk": ("DiskName", "LogicalVolumeVirtualTargetDevice"),
    "LogicalUnit": ("UnitName", "SharedStoragePoolLogicalUnitVirtualTargetDevice"),
    "VirtualOpticalMedia": ("MediaName", "VirtualOpticalTargetDevice"),
}


def client_link(lpar: str) -> dict[str, str]:
    path = f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition/{lpar}"
    return {"href": path, "rel": "related"}


def vscsi_row(
    lpar: str,
    kind: str = "PhysicalVolume",
    name: str = "hdisk10",
    adapter: str = "vhost0",
    target: str = "vtscsi0",
) -> dict[str, Any]:
    """One complete, agreeing mapping, as the HMC lists it."""
    field, target_kind = _BACKINGS[kind]
    backing = {field: name}
    if kind == "PhysicalVolume":
        backing["UniqueDeviceID"] = f"id-{name}"
    return {
        "AssociatedLogicalPartition": client_link(lpar),
        "ServerAdapter": {"AdapterName": adapter, "BackingDeviceName": name},
        "Storage": {kind: backing},
        "TargetDevice": {target_kind: {"TargetName": target}},
    }


def _storage_detail() -> dict[str, object]:
    return {
        "UUID": VIOS_UUID,
        "Resource": {
            "VirtualSCSIMappings": {
                "VirtualSCSIMapping": [
                    {
                        "UUID": "vscsi-match",
                        "AssociatedLogicalPartition": client_link(LPAR_UUID),
                        "Storage": {
                            "PhysicalVolume": {
                                "VolumeName": "hdisk10",
                                "UniqueDeviceID": "id-hdisk10",
                            }
                        },
                    },
                    {
                        "UUID": "vscsi-sparse",
                        "Storage": {"LogicalUnit": {"UnitName": "lu01"}},
                    },
                    {
                        "UUID": "vscsi-other",
                        "AssociatedLogicalPartition": {
                            "href": "/rest/api/uom/LogicalPartition/not-target"
                        },
                        "Storage": {
                            "PhysicalVolume": {
                                "VolumeName": "hdisk99",
                                "UniqueDeviceID": "id-hdisk99",
                            }
                        },
                    },
                ]
            },
            "VirtualFibreChannelMappings": {
                "VirtualFibreChannelMapping": [
                    {
                        "UUID": "vfc-match",
                        "AssociatedLogicalPartitionID": TARGET_PARTITION_ID,
                        "Port": {"WWPNPair": "C050760AAA C050760BBB"},
                    }
                ]
            },
        },
    }


def _adapter_feed(
    adapter_type: str, adapters: list[dict[str, object]], parent: str = LPAR_UUID
) -> str:
    # Constructed/anonymized from captured collection200 Atom wrappers: metadata,
    # native uom:etag and one typed resource. Empty204 is tested separately.
    atom = "{http://www.w3.org/2005/Atom}"
    uom = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
    root = Element(atom + "feed")
    SubElement(root, atom + "id").text = "urn:uuid:" + LPAR_UUID
    SubElement(root, atom + "updated").text = "2026-10-09T00:00:00Z"
    SubElement(
        root,
        atom + "link",
        rel="SELF",
        href=f"https://hmc.test/rest/api/uom/LogicalPartition/{parent}/{adapter_type}",
    )
    SubElement(root, atom + "generator").text = "synthetic"
    for adapter in adapters:
        entry = SubElement(root, atom + "entry")
        if adapter.get("UUID") is not None:
            SubElement(entry, atom + "id").text = str(adapter["UUID"])
        SubElement(entry, atom + "title").text = adapter_type
        SubElement(entry, atom + "published").text = "2026-10-09T00:00:00Z"
        SubElement(entry, atom + "author")
        SubElement(entry, uom + "etag").text = "synthetic-version"
        content = SubElement(entry, atom + "content")
        resource = SubElement(content, uom + adapter_type)
        SubElement(SubElement(resource, uom + "Metadata"), uom + "Atom")
        SubElement(resource, uom + "VirtualSlotNumber").text = "2"
    return tostring(root, encoding="unicode")


async def partition_response(hmc, path, arguments):
    atom = "{http://www.w3.org/2005/Atom}"
    uom = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
    feed = Element(atom + "feed")
    listing = "system_uuid" in arguments
    rows = (
        await hmc.list_logical_partitions(arguments["system_uuid"])
        if listing
        else [await hmc.get_logical_partition(arguments["lpar_uuid"])]
    )
    for row in rows:
        entry = SubElement(feed, atom + "entry")
        SubElement(entry, atom + "id").text = row.get("UUID")
        resource = SubElement(
            SubElement(entry, atom + "content"), uom + "LogicalPartition"
        )
        for key, value in row["Resource"].items():
            if isinstance(value, dict):
                SubElement(resource, uom + key, value)
            else:
                SubElement(resource, uom + key).text = str(value)
    return httpx.Response(
        200,
        text=tostring(feed if listing else feed[0], encoding="unicode"),
        request=httpx.Request("GET", hmc._rest_base_url + path),
    )


def _render(parent: Element, name: str, value: Any) -> None:
    """Undo ``element_to_dict`` for one field of a mocked resource."""
    if isinstance(value, list):
        for item in value:
            _render(parent, name, item)
        return
    node = SubElement(parent, UOM + name)
    if not isinstance(value, dict):
        node.text = None if value is None else str(value)
        return
    for key, item in value.items():
        if key == "@attrs":
            node.attrib.update(item)
        elif key == "text":
            node.text = item
        elif key in {"href", "rel"} or key.startswith("@"):
            node.set(key.lstrip("@"), item)
        else:
            _render(node, key, item)


async def vios_response(hmc, path, arguments, *, system=SYSTEM_UUID):
    """Serve the mocked VIOS dicts as the Atom documents the checked readers parse."""
    listing = "system_uuid" in arguments
    if listing:
        rows = await hmc.list_vios(arguments["system_uuid"])
    else:
        rows = [await hmc.get_vios_storage_detail(arguments["vios_uuid"])]
    request = httpx.Request("GET", hmc._rest_base_url + path)
    if rows == [None]:
        return httpx.Response(204, request=request)
    feed = Element(ATOM + "feed")
    for row in rows:
        uuid = row.get("UUID", None if listing else arguments["vios_uuid"])
        fields = {
            "Metadata": {"Atom": {"AtomID": uuid}} if uuid else None,
            "PartitionUUID": uuid,
            "PartitionName": "vios1",
            "PartitionType": "Virtual IO Server",
            "AssociatedManagedSystem": {
                "href": f"/rest/api/uom/ManagedSystem/{system}",
                "rel": "related",
            },
            **row.get("Resource", {}),
        }
        entry = SubElement(feed, ATOM + "entry")
        if uuid is not None:
            SubElement(entry, ATOM + "id").text = uuid
        content = SubElement(entry, ATOM + "content")
        _render(
            content,
            "VirtualIOServer",
            {k: v for k, v in fields.items() if v is not None},
        )
    root = feed if listing else feed[0]
    return httpx.Response(200, text=tostring(root, encoding="unicode"), request=request)


async def group_response(hmc, path, arguments, *, media=False):
    """Serve the mocked disks or media as the group document the checked reader parses."""
    vios, uuid = arguments["vios_uuid"], arguments["vg_uuid"]
    if media:
        images = await hmc.list_optical_media(vios, uuid)
        library = {
            "RepositoryName": "library",
            "OpticalMedia": {"VirtualOpticalMedia": images},
        }
        resource = {"MediaRepositories": {"VirtualMediaRepository": library}}
    else:
        resource = (await hmc.get_volume_group(vios, uuid))["Resource"]
    entry = Element(ATOM + "entry")
    SubElement(entry, ATOM + "id").text = uuid
    fields = {"Metadata": {"Atom": {"AtomID": uuid}}, "GroupName": "vg", **resource}
    _render(SubElement(entry, ATOM + "content"), "VolumeGroup", fields)
    for parent in [*entry.iter()]:
        for child in [*parent]:
            if (uuid.lower(), child.findtext("*")) in hmc.deleted_storage:
                parent.remove(child)
    return httpx.Response(
        200,
        text=tostring(entry, encoding="unicode"),
        request=httpx.Request("GET", hmc._rest_base_url + path),
    )


def serve_deletes(hmc, *outcomes: Exception | None) -> None:
    """Answer deletes with *outcomes* in turn, then succeed. A success drops the name."""
    remaining = list(outcomes)
    hmc.deleted_storage = set()

    async def delete(_vios, group, name, *, require_complete):
        assert require_complete
        failure = remaining.pop(0) if remaining else None
        if failure is not None:
            raise failure
        hmc.deleted_storage.add((group.lower(), name))

    hmc.delete_virtual_disk.side_effect = delete
    hmc.delete_optical_media.side_effect = delete
    hmc._media_response = partial(HMCClient._media_response, hmc)


def _client(*, complete: bool = True) -> AsyncMock:
    hmc = AsyncMock()
    hmc.list_logical_partitions.return_value = [_lpar()]
    hmc.get_logical_partition.return_value = _lpar()
    hmc.get_quick_property.return_value = "not activated"

    async def list_adapters(
        _lpar_uuid: str, adapter_type: str
    ) -> list[dict[str, object]]:
        adapters = {
            "ClientNetworkAdapter": [
                _adapter(
                    "ClientNetworkAdapter", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2"
                ),
                _adapter(
                    "ClientNetworkAdapter", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"
                ),
            ],
            "VirtualSCSIClientAdapter": [
                _adapter(
                    "VirtualSCSIClientAdapter", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2"
                ),
                _adapter(
                    "VirtualSCSIClientAdapter", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"
                ),
            ],
            "VirtualFibreChannelClientAdapter": [
                _adapter(
                    "VirtualFibreChannelClientAdapter",
                    "cccccccc-cccc-cccc-cccc-ccccccccccc2",
                )
            ],
            "VirtualNICDedicated": [
                _adapter("VirtualNICDedicated", "dddddddd-dddd-dddd-dddd-ddddddddddd2")
            ],
        }
        return adapters[adapter_type]

    hmc.list_adapters.side_effect = list_adapters
    hmc._rest_base_url = "https://hmc.test"
    hmc._system_summaries.return_value = [
        {"UUID": SYSTEM_UUID, "State": "operating", "SystemName": "system-a"}
    ]
    hmc._uom_headers = Mock(side_effect=lambda kind, **_: {"Accept": kind})

    async def adapter_request(method, path, *, headers, uuid_path_arguments):
        assert method == "GET" and uuid_path_arguments == {
            "parent_uuid": path.split("/")[-2]
        }
        kind = path.rsplit("/", 1)[1]
        assert headers == {"Accept": kind}
        parent = uuid_path_arguments["parent_uuid"]
        entries = await hmc.list_adapters(parent, kind)
        return httpx.Response(200, text=_adapter_feed(kind, entries, parent))

    hmc.adapter_request.side_effect = adapter_request

    async def request(method, path, *, headers, uuid_path_arguments):
        assert method == "GET"
        if headers["Accept"] == "LogicalPartition":
            return await partition_response(hmc, path, uuid_path_arguments)
        if headers["Accept"] == "VirtualIOServer":
            return await vios_response(hmc, path, uuid_path_arguments)
        if headers["Accept"] == "VolumeGroup":
            return await group_response(hmc, path, uuid_path_arguments)
        response = await hmc.adapter_request(
            method, path, headers=headers, uuid_path_arguments=uuid_path_arguments
        )
        response.request = httpx.Request(method, hmc._rest_base_url + path)
        return response

    hmc._request_with_uuid_path_arguments.side_effect = request
    hmc.list_vios.return_value = [
        {"UUID": VIOS_UUID, "Resource": {"PartitionName": "vios1"}}
    ]
    hmc.get_vios_storage_detail.return_value = (
        _complete_storage_detail() if complete else _storage_detail()
    )
    hmc.wait_for_job_entry.return_value = {
        "UUID": "job-uuid",
        "Resource": {"JobID": "job-uuid", "Status": "COMPLETED_OK"},
    }
    hmc.submit_job.return_value = {
        "UUID": "job-uuid",
        "link": "/rest/api/uom/jobs/job-uuid",
    }
    hmc.delete_storage_mapping = AsyncMock()
    hmc.delete_virtual_disk = AsyncMock()
    hmc.delete_logical_unit = AsyncMock()
    serve_deletes(hmc)
    return hmc


def _patch_common(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    from hmcpctl.operations.lpar.decommission import core as ops

    async def resolve_system_uuid(hmc, value: str) -> str:
        calls.append(f"resolve_system_uuid:{value}")
        assert hmc is not None
        return SYSTEM_UUID

    async def authorize(
        hmc, system_name: str, lpar_name: str, *, ownership_override: bool = False
    ) -> None:
        calls.append(f"authorize:{system_name}:{lpar_name}:{ownership_override}")

    monkeypatch.setattr(ops, "resolve_system_uuid", resolve_system_uuid)
    monkeypatch.setattr(
        ops, "authorize_decommission_lpar_ownership_snapshot", authorize
    )


def _tool_result() -> DecommissionResult:
    return DecommissionResult(
        resource_deleted=True,
        workflow_completed=True,
        lpar_uuid=LPAR_UUID,
        dry_run=False,
        steps=_workflow_steps(
            {
                "step": "power_off",
                "status": "ok",
                "result": {"already_off": True, "state": "not activated"},
            },
        ),
        warnings=(),
        blast_radius={
            "lpar_uuid": LPAR_UUID,
            "lpar_name": "aix-prod",
            "partition_id": 7,
            "state": "not activated",
            "owner": None,
            "adapters": (),
            "storage_mappings": (),
            "unresolved_storage_mapping_count": 0,
            "unavailable_storage_source_count": 0,
        },
    )


def test_hmc_decommission_lpar_delegates_with_one_configured_client() -> None:
    expected = _tool_result()
    entered_clients: list[tuple[str | None, object]] = []
    hmc = object()

    @asynccontextmanager
    async def fake_client_context(profile: str | None):
        entered_clients.append((profile, hmc))
        yield hmc

    def fake_client_from_env(profile: str | None = None):
        return fake_client_context(profile)

    with (
        patch("hmcpctl._app.client_from_env", side_effect=fake_client_from_env),
        patch(
            "hmcpctl.server_tools.lpar.decommission.build_config",
            return_value=HMCConfig.from_mapping({"host": "h"}),
        ),
        patch(
            "hmcpctl.operations.lpar.decommission.operation.decommission_lpar",
            new=AsyncMock(return_value=expected),
        ) as decommission_mock,
    ):
        result = hmc_decommission_lpar(
            request_id="r1",
            system_name_or_uuid="system-a",
            lpar_name_or_uuid="aix-prod",
            dry_run=True,
            ownership_override=True,
            immediate=True,
            timeout_seconds=123,
            poll_interval=7,
            profile="ops",
        )

    assert result == expected
    assert entered_clients == [("ops", hmc)]
    decommission_mock.assert_awaited_once_with(
        hmc,
        "aix-prod",
        dry_run=True,
        ownership_override=True,
        immediate=True,
        polling=PollSchedule(123, 7),
        system_name_or_uuid="system-a",
        journal=None,
        strict=False,
    )


@pytest.mark.asyncio
async def test_decommission_rejects_uuid_outside_selected_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hmc = _client()
    hmc.list_logical_partitions.return_value = [_lpar(uuid=VIOS_UUID)]
    authorize = AsyncMock()

    from hmcpctl.operations.lpar.decommission import core as ops

    monkeypatch.setattr(ops, "resolve_system_uuid", AsyncMock(return_value=SYSTEM_UUID))
    monkeypatch.setattr(
        ops, "authorize_decommission_lpar_ownership_snapshot", authorize
    )

    with pytest.raises(ValueError, match="No LPAR .* on managed system"):
        await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")

    hmc.list_logical_partitions.assert_awaited_once_with(SYSTEM_UUID)
    authorize.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("hmc_uuid", VALID_UUIDS)
async def test_decommission_resolves_uuid_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
    hmc_uuid: str,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.list_logical_partitions.return_value = [_lpar(uuid=hmc_uuid)]
    hmc.get_logical_partition.return_value = _lpar(uuid=hmc_uuid.swapcase())
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc,
        hmc_uuid.upper(),
        dry_run=True,
        system_name_or_uuid="system-a",
        expected={
            "lpar_uuid": hmc_uuid.lower(),
            "lpar_name": "aix-prod",
            "partition_id": 7,
        },
    )

    assert result.lpar_uuid == hmc_uuid
    hmc.get_logical_partition.assert_awaited_once_with(hmc_uuid)
    assert [call.args[0] for call in hmc.list_adapters.await_args_list] == [
        hmc_uuid
    ] * 4


@pytest.mark.asyncio
async def test_decommission_refuses_incomplete_adapter_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)

    async def list_adapters(
        _lpar_uuid: str, adapter_type: str
    ) -> list[dict[str, object]]:
        if adapter_type == "ClientNetworkAdapter":
            return [{"AdapterType": adapter_type}]
        return []

    hmc.list_adapters.side_effect = list_adapters

    with pytest.raises(
        ValueError,
        match=("Incomplete ClientNetworkAdapter inventory: missing its UUID"),
    ):
        await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    hmc.submit_job.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.delete_logical_unit.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_warns_when_listed_vios_has_no_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.list_vios.return_value = [{"Resource": {"PartitionName": "vios-missing-id"}}]
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc, "aix-prod", dry_run=True, system_name_or_uuid="system-a"
    )

    assert result.blast_radius["storage_mappings"] == ()
    assert result.blast_radius["unresolved_storage_mapping_count"] == 0
    assert result.blast_radius["unavailable_storage_source_count"] == 1
    assert result.warnings == (
        (
            "Storage blast radius may be incomplete: listed VIOS 'vios-missing-id' "
            "has no UUID, so its storage mappings could not be inventoried."
        ),
    )
    hmc.get_vios_storage_detail.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_warns_when_vios_storage_detail_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = None
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc, "aix-prod", dry_run=True, system_name_or_uuid="system-a"
    )

    assert result.blast_radius["storage_mappings"] == ()
    assert result.blast_radius["unresolved_storage_mapping_count"] == 0
    assert result.blast_radius["unavailable_storage_source_count"] == 1
    assert result.warnings == (
        (
            f"VIOS {VIOS_UUID!r} storage detail unavailable: VIOS {VIOS_UUID} returned "
            "incomplete grouped storage inventory"
        ),
    )
    hmc.get_vios_storage_detail.assert_awaited_once_with(VIOS_UUID)


@pytest.mark.asyncio
async def test_decommission_refuses_when_vios_storage_detail_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = None
    _patch_common(monkeypatch, calls)

    async def list_adapters(
        _lpar_uuid: str, adapter_type: str
    ) -> list[dict[str, object]]:
        if adapter_type == "ClientNetworkAdapter":
            return [_adapter(adapter_type, "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee1")]
        return []

    hmc.list_adapters.side_effect = list_adapters
    hmc.submit_job.side_effect = lambda *args, **kwargs: (
        calls.append("submit_job")
        or {
            "UUID": "job-uuid",
            "link": "/rest/api/uom/jobs/job-uuid",
        }
    )
    hmc.wait_for_job_entry.side_effect = lambda *args, **kwargs: (
        calls.append("wait_for_job_entry")
        or {
            "UUID": "job-uuid",
            "Resource": {"JobID": "job-uuid", "Status": "COMPLETED_OK"},
        }
    )
    hmc.delete_adapter.side_effect = lambda _lpar_uuid, adapter_type, adapter_uuid: (
        calls.append(f"delete_adapter:{adapter_type}:{adapter_uuid}")
    )
    hmc.delete_logical_partition.side_effect = lambda uuid: calls.append(
        f"delete_lpar:{uuid}"
    )

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.resource_deleted is False
    assert result.workflow_completed is False
    assert [step.status for step in result.steps] == [
        "skipped",
        "error",
        "skipped",
        "skipped",
    ]
    assert result.blast_radius["unresolved_storage_mapping_count"] == 0
    assert result.blast_radius["unavailable_storage_source_count"] == 1
    assert result.warnings == (
        (
            f"VIOS {VIOS_UUID!r} storage detail unavailable: VIOS {VIOS_UUID} returned "
            "incomplete grouped storage inventory"
        ),
    )
    assert calls == [
        "resolve_system_uuid:system-a",
        "authorize:system-a:aix-prod:False",
    ]


@pytest.mark.asyncio
async def test_decommission_dry_run_inventories_without_mutating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client(complete=False)
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc, "aix-prod", dry_run=True, system_name_or_uuid="system-a"
    )

    legacy = dict(result.blast_radius)
    assert legacy.pop("mapping_evidence")
    assert replace(result, blast_radius=legacy) == DecommissionResult(
        resource_deleted=False,
        workflow_completed=True,
        lpar_uuid=LPAR_UUID,
        dry_run=True,
        steps=_workflow_steps(
            {"step": "power_off", "status": "dry_run", "result": {"state": "running"}},
            {
                "step": "detach_storage_mappings",
                "status": "dry_run",
                "result": {"mappings": ()},
            },
            {
                "step": "detach_adapters",
                "status": "dry_run",
                "result": {
                    "adapters": (
                        {
                            "type": "ClientNetworkAdapter",
                            "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
                        },
                        {
                            "type": "ClientNetworkAdapter",
                            "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
                        },
                        {
                            "type": "VirtualSCSIClientAdapter",
                            "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
                        },
                        {
                            "type": "VirtualSCSIClientAdapter",
                            "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2",
                        },
                        {
                            "type": "VirtualFibreChannelClientAdapter",
                            "uuid": "cccccccc-cccc-cccc-cccc-ccccccccccc2",
                        },
                        {
                            "type": "VirtualNICDedicated",
                            "uuid": "dddddddd-dddd-dddd-dddd-ddddddddddd2",
                        },
                    )
                },
            },
            {
                "step": "delete_lpar",
                "status": "dry_run",
                "result": {"lpar_uuid": LPAR_UUID},
            },
        ),
        warnings=(
            "Storage blast radius may be incomplete: 1 mapping(s) lacked enough client identity to prove they belong to LPAR 'aix-prod'.",
            f"VIOS {VIOS_UUID} returned incomplete grouped storage inventory",
            f"VIOS {VIOS_UUID!r} has a target mapping without an exact ID.",
            f"VIOS {VIOS_UUID!r} has an unverified vSCSI client UUID.",
            f"VIOS {VIOS_UUID!r} has an unverified vSCSI client UUID.",
        ),
        blast_radius={
            "lpar_uuid": LPAR_UUID,
            "lpar_name": "aix-prod",
            "partition_id": 7,
            "state": "running",
            "owner": None,
            "adapters": (
                {
                    "type": "ClientNetworkAdapter",
                    "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
                },
                {
                    "type": "ClientNetworkAdapter",
                    "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
                },
                {
                    "type": "VirtualSCSIClientAdapter",
                    "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
                },
                {
                    "type": "VirtualSCSIClientAdapter",
                    "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2",
                },
                {
                    "type": "VirtualFibreChannelClientAdapter",
                    "uuid": "cccccccc-cccc-cccc-cccc-ccccccccccc2",
                },
                {
                    "type": "VirtualNICDedicated",
                    "uuid": "dddddddd-dddd-dddd-dddd-ddddddddddd2",
                },
            ),
            "storage_mappings": (
                {
                    "vios_uuid": VIOS_UUID,
                    "type": "VirtualSCSIMapping",
                    "uuid": "vscsi-match",
                    "backing_device": "hdisk10",
                },
                {
                    "vios_uuid": VIOS_UUID,
                    "type": "VirtualFibreChannelMapping",
                    "uuid": "vfc-match",
                    "backing_device": "C050760AAA C050760BBB",
                },
            ),
            "unresolved_storage_mapping_count": 1,
            "unavailable_storage_source_count": 0,
        },
    )
    assert calls == [
        "resolve_system_uuid:system-a",
        "authorize:system-a:aix-prod:False",
    ]
    hmc.submit_job.assert_not_awaited()
    hmc.wait_for_job_entry.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_virtual_disk.assert_not_awaited()
    hmc.delete_logical_unit.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_enforces_ownership_even_for_dry_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hmc = _client()

    from hmcpctl.operations.lpar.decommission import core as ops

    monkeypatch.setattr(ops, "resolve_system_uuid", AsyncMock(return_value=SYSTEM_UUID))
    monkeypatch.setattr(
        ops,
        "authorize_decommission_lpar_ownership_snapshot",
        AsyncMock(side_effect=PermissionError("foreign owner")),
    )
    with pytest.raises(PermissionError, match="foreign owner"):
        await decommission_lpar(
            hmc, "aix-prod", dry_run=True, system_name_or_uuid="system-a"
        )

    hmc.get_quick_property.assert_not_awaited()
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_allows_explicit_ownership_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc,
        "aix-prod",
        dry_run=True,
        ownership_override=True,
        system_name_or_uuid="system-a",
    )

    assert result.workflow_completed is True
    assert "authorize:system-a:aix-prod:True" in calls


@pytest.mark.asyncio
async def test_decommission_override_reads_and_reports_both_ownership_snapshots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hmc = _client()
    hmc.config = HMCConfig(host="hmc.test", user="user", agent_id="alice")

    from hmcpctl.operations.lpar.decommission import core as ops

    monkeypatch.setattr(ops, "resolve_system_uuid", AsyncMock(return_value=SYSTEM_UUID))
    descriptions = AsyncMock(
        side_effect=(
            "[hmcpctl owner:bob created:2026-08-14]",
            "[hmcpctl owner:bob created:2026-08-14]",
            "[hmcpctl owner:bob created:2026-08-14]",
            "[hmcpctl owner:bob created:2026-08-14]",
        )
    )
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.get_lpar_description", descriptions
    )

    result = await decommission_lpar(
        hmc, "aix-prod", ownership_override=True, system_name_or_uuid="system-a"
    )

    assert result.workflow_completed is True
    assert result.blast_radius["owner"] == "bob"
    assert descriptions.await_count == 4


@pytest.mark.asyncio
async def test_decommission_revalidates_changed_owner_before_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hmc = _client()
    hmc.config = HMCConfig(host="hmc.test", user="user", agent_id="alice")

    from hmcpctl.operations.lpar.decommission import core as ops

    monkeypatch.setattr(ops, "resolve_system_uuid", AsyncMock(return_value=SYSTEM_UUID))
    descriptions = AsyncMock(
        side_effect=(
            "[hmcpctl owner:alice created:2026-08-14]",
            "[hmcpctl owner:bob created:2026-08-15]",
        )
    )
    monkeypatch.setattr(
        "hmcpctl.operations.lpar.ownership.get_lpar_description", descriptions
    )

    with pytest.raises(PermissionError, match="owned by 'bob'"):
        await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert descriptions.await_count == 2
    hmc.submit_job.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_runs_power_off_adapter_delete_and_lpar_delete_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)
    hmc.submit_job.side_effect = lambda *args, **kwargs: (
        calls.append("submit_job")
        or {
            "UUID": "job-uuid",
            "link": "/rest/api/uom/jobs/job-uuid",
        }
    )
    hmc.wait_for_job_entry.side_effect = lambda *args, **kwargs: (
        calls.append("wait_for_job_entry")
        or {
            "UUID": "job-uuid",
            "Resource": {"JobID": "job-uuid", "Status": "COMPLETED_OK"},
        }
    )
    hmc.get_quick_property.side_effect = lambda *args, **kwargs: (
        calls.append("get_state") or "not activated"
    )
    hmc.delete_adapter.side_effect = lambda lpar_uuid, adapter_type, adapter_uuid: (
        calls.append(f"delete_adapter:{adapter_type}:{adapter_uuid}")
    )
    hmc.delete_logical_partition.side_effect = lambda uuid: calls.append(
        f"delete_lpar:{uuid}"
    )

    result = await decommission_lpar(
        hmc,
        "aix-prod",
        immediate=True,
        polling=PollSchedule(90, 3),
        system_name_or_uuid="system-a",
    )

    assert result.resource_deleted is True
    assert result.workflow_completed is True
    assert result.steps == _workflow_steps(
        {
            "step": "power_off",
            "status": "ok",
            "result": {
                "already_off": False,
                "job_id": "job-uuid",
                "status": "COMPLETED_OK",
            },
        },
        {
            "step": "detach_storage_mappings",
            "status": "ok",
            "result": {
                "mappings": ({"vios_uuid": VIOS_UUID, "mapping_id": "vhost0/vtscsi0"},)
            },
        },
        {
            "step": "detach_adapters",
            "status": "ok",
            "result": {
                "adapters": (
                    {
                        "type": "ClientNetworkAdapter",
                        "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
                    },
                    {
                        "type": "ClientNetworkAdapter",
                        "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
                    },
                    {
                        "type": "VirtualSCSIClientAdapter",
                        "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
                    },
                    {
                        "type": "VirtualSCSIClientAdapter",
                        "uuid": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2",
                    },
                    {
                        "type": "VirtualFibreChannelClientAdapter",
                        "uuid": "cccccccc-cccc-cccc-cccc-ccccccccccc2",
                    },
                    {
                        "type": "VirtualNICDedicated",
                        "uuid": "dddddddd-dddd-dddd-dddd-ddddddddddd2",
                    },
                )
            },
        },
        {"step": "delete_lpar", "status": "ok", "result": {"lpar_uuid": LPAR_UUID}},
    )
    assert calls == [
        "resolve_system_uuid:system-a",
        "authorize:system-a:aix-prod:False",
        "authorize:system-a:aix-prod:False",
        "submit_job",
        "wait_for_job_entry",
        "authorize:system-a:aix-prod:False",
        "get_state",
        "get_state",
        "authorize:system-a:aix-prod:False",
        "delete_adapter:ClientNetworkAdapter:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
        "delete_adapter:ClientNetworkAdapter:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
        "delete_adapter:VirtualSCSIClientAdapter:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
        "delete_adapter:VirtualSCSIClientAdapter:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2",
        "delete_adapter:VirtualFibreChannelClientAdapter:cccccccc-cccc-cccc-cccc-ccccccccccc2",
        "delete_adapter:VirtualNICDedicated:dddddddd-dddd-dddd-dddd-ddddddddddd2",
        f"delete_lpar:{LPAR_UUID}",
    ]


@pytest.mark.asyncio
async def test_decommission_marks_already_off_lpar_without_power_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_logical_partition.return_value = _lpar(state="not activated")
    _patch_common(monkeypatch, calls)

    async def list_adapters(
        _lpar_uuid: str, adapter_type: str
    ) -> list[dict[str, object]]:
        if adapter_type == "ClientNetworkAdapter":
            return [_adapter(adapter_type, "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee1")]
        return []

    hmc.list_adapters.side_effect = list_adapters
    hmc.get_quick_property.side_effect = lambda *args, **kwargs: (
        calls.append("get_state") or "not activated"
    )
    hmc.delete_adapter.side_effect = lambda _lpar_uuid, adapter_type, adapter_uuid: (
        calls.append(f"delete_adapter:{adapter_type}:{adapter_uuid}")
    )
    hmc.delete_logical_partition.side_effect = lambda uuid: calls.append(
        f"delete_lpar:{uuid}"
    )

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.steps[0] == WorkflowStep(
        "power_off", "ok", {"already_off": True, "state": "not activated"}
    )
    hmc.submit_job.assert_not_awaited()
    hmc.wait_for_job_entry.assert_not_awaited()
    assert calls == [
        "resolve_system_uuid:system-a",
        "authorize:system-a:aix-prod:False",
        "authorize:system-a:aix-prod:False",
        "get_state",
        "get_state",
        "authorize:system-a:aix-prod:False",
        "delete_adapter:ClientNetworkAdapter:eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee1",
        f"delete_lpar:{LPAR_UUID}",
    ]


@pytest.mark.asyncio
async def test_decommission_stops_when_initially_off_lpar_restarts_before_detach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_logical_partition.return_value = _lpar(state="not activated")
    hmc.get_quick_property.return_value = "running"
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.workflow_completed is False
    assert result.steps == _workflow_steps(
        {
            "step": "power_off",
            "status": "ok",
            "result": {"already_off": True, "state": "not activated"},
        },
        {
            "step": "detach_storage_mappings",
            "status": "error",
            "result": (
                "Cannot detach adapters from LPAR 'aix-prod': current state is "
                "'running'; expected 'not activated'."
            ),
        },
        {"step": "detach_adapters", "status": "skipped"},
        {"step": "delete_lpar", "status": "skipped"},
    )
    hmc.get_quick_property.assert_awaited_once_with(
        "LogicalPartition", LPAR_UUID, "PartitionState"
    )
    hmc.submit_job.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_stops_when_lpar_restarts_after_power_off_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_quick_property.return_value = "running"
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.workflow_completed is False
    assert result.steps[0].status == "ok"
    assert result.steps[0].result["already_off"] is False
    assert result.steps[1] == WorkflowStep(
        "detach_storage_mappings",
        "error",
        (
            "Cannot detach adapters from LPAR 'aix-prod': current state is "
            "'running'; expected 'not activated'."
        ),
    )
    assert result.steps[2] == WorkflowStep("detach_adapters", "skipped")
    assert result.steps[3] == WorkflowStep("delete_lpar", "skipped")
    hmc.submit_job.assert_awaited_once()
    hmc.wait_for_job_entry.assert_awaited_once()
    hmc.get_quick_property.assert_awaited_once_with(
        "LogicalPartition", LPAR_UUID, "PartitionState"
    )
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_stops_when_detach_state_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    hmc.get_quick_property.side_effect = HMCError("state read failed")
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.workflow_completed is False
    assert result.steps[1] == WorkflowStep(
        "detach_storage_mappings",
        "error",
        "Could not verify LPAR 'aix-prod' state before detaching adapters: state read failed",
    )
    assert result.steps[2] == WorkflowStep("detach_adapters", "skipped")
    assert result.steps[3] == WorkflowStep("delete_lpar", "skipped")
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job", "fragment"),
    [
        (
            {
                "UUID": "job-uuid",
                "Resource": {
                    "JobID": "job-uuid",
                    "Status": "COMPLETED_WITH_ERROR",
                    "Results": {
                        "JobParameter": {
                            "ParameterName": "result",
                            "ParameterValue": "power failed",
                        }
                    },
                },
            },
            "status 'COMPLETED_WITH_ERROR'",
        ),
        (
            {
                "UUID": "job-uuid",
                "Resource": {"JobID": "job-uuid", "Status": "RUNNING"},
            },
            "timed out",
        ),
    ],
)
async def test_decommission_reports_power_off_failure_and_skips_later_steps(
    monkeypatch: pytest.MonkeyPatch,
    job: dict[str, object],
    fragment: str,
) -> None:
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)
    hmc.wait_for_job_entry.return_value = job

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.resource_deleted is False
    assert result.workflow_completed is False
    assert result.steps[0].status == "error"
    assert fragment in result.steps[0].result
    assert result.steps[0].job == job_outcome("job-uuid", job)
    assert result.steps[1:] == _workflow_steps(
        {"step": "detach_storage_mappings", "status": "skipped"},
        {"step": "detach_adapters", "status": "skipped"},
        {"step": "delete_lpar", "status": "skipped"},
    )
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_stops_after_first_adapter_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)

    async def delete_adapter(
        _lpar_uuid: str, adapter_type: str, adapter_uuid: str
    ) -> None:
        calls.append(f"delete_adapter:{adapter_type}:{adapter_uuid}")
        if adapter_uuid == "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1":
            raise HMCError("adapter delete failed")

    hmc.delete_adapter.side_effect = delete_adapter

    result = await decommission_lpar(hmc, "aix-prod", system_name_or_uuid="system-a")

    assert result.resource_deleted is False
    assert result.workflow_completed is False
    assert result.steps == _workflow_steps(
        {
            "step": "power_off",
            "status": "ok",
            "result": {
                "already_off": False,
                "job_id": "job-uuid",
                "status": "COMPLETED_OK",
            },
        },
        {
            "step": "detach_storage_mappings",
            "status": "ok",
            "result": {
                "mappings": ({"vios_uuid": VIOS_UUID, "mapping_id": "vhost0/vtscsi0"},)
            },
        },
        {
            "step": "detach_adapters",
            "status": "error",
            "result": {
                "adapters": (
                    {
                        "type": "ClientNetworkAdapter",
                        "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
                    },
                    {
                        "type": "ClientNetworkAdapter",
                        "uuid": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
                    },
                ),
                "error": "adapter delete failed",
            },
        },
        {"step": "delete_lpar", "status": "skipped"},
    )
    assert calls == [
        "resolve_system_uuid:system-a",
        "authorize:system-a:aix-prod:False",
        "authorize:system-a:aix-prod:False",
        "authorize:system-a:aix-prod:False",
        "authorize:system-a:aix-prod:False",
        "delete_adapter:ClientNetworkAdapter:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1",
        "delete_adapter:ClientNetworkAdapter:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2",
        "delete_adapter:VirtualSCSIClientAdapter:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1",
    ]
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_dry_run_makes_no_unclassified_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R18: the whole call set on the destructive tool's dry-run path.

    `hmc_decommission_lpar` is the one whose dry-run path a caller is most likely
    to trust, and the one that does the most before deciding: it builds the full
    blast radius — every adapter of four kinds, every VIOS on the system and its
    storage detail — before returning. Every one of those is a read, and pinning
    the set is what makes that a classification rather than an assumption.

    Two things happen on this path that a reader might not expect and that
    ADR 0039 records rather than hides: an SSH `lssyscfg` runs to read the
    ownership stamp, and with `ownership_override=True` a warning-level audit
    line is written locally. Neither is an HMC mutation; both are patched out
    here by `_patch_common`, which is why this test pins the REST surface only.
    """
    calls: list[str] = []
    hmc = _client()
    _patch_common(monkeypatch, calls)

    result = await decommission_lpar(
        hmc, "aix-prod", dry_run=True, system_name_or_uuid="system-a"
    )

    assert result.dry_run is True
    assert result.resource_deleted is False
    used = assert_only_these_client_methods_used(
        hmc,
        frozenset(
            {
                "_system_summaries",  # GET: unique system name for ownership
                "list_logical_partitions",  # read: find the partition on the system
                "get_logical_partition",  # read: its current state and attributes
                "list_adapters",  # synthetic remote adapter service
                "_request_with_uuid_path_arguments",  # GET: complete four-kind inventory
                "adapter_request",
                "_uom_headers",  # pure: typed read headers
                "list_vios",  # read: every VIOS on the system
                "get_vios_storage_detail",  # read: each VIOS's storage mappings
            }
        ),
    )
    assert used, "the handler touched nothing; the dry-run path was not exercised"


def _audited_client() -> AsyncMock:
    hmc = _client()
    hmc.config = HMCConfig.from_mapping(
        {"host": "hmc.test", "user": "u", "password": "p", "agent_id": "agent-7"}
    )
    return hmc


def _audit_records(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == audit_sink.AUDIT_LOGGER_NAME
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("immediate", [False, True])
async def test_decommission_power_off_is_recorded_before_its_submit(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    immediate: bool,
) -> None:
    """#1115, ADR 0180 as amended: the decommission PowerOff writes one record.

    The record is compared with the submitted document, so it cannot describe a
    PowerOff the HMC did not receive, and it is already written when the submit runs.
    """
    hmc = _audited_client()
    _patch_common(monkeypatch, [])
    records_at_submit: list[list[dict[str, Any]]] = []

    async def submit_job(*_args: object) -> dict[str, str]:
        records_at_submit.append(_audit_records(caplog))
        return {"UUID": "job-uuid", "link": "/rest/api/uom/jobs/job-uuid"}

    hmc.submit_job.side_effect = submit_job

    with caplog.at_level(logging.INFO):
        result = await decommission_lpar(
            hmc, "aix-prod", immediate=immediate, system_name_or_uuid="system-a"
        )

    assert result.resource_deleted is True
    records = _audit_records(caplog)
    assert [record["event"] for record in records] == ["lpar-power-off"]
    record = records[0]
    assert records_at_submit == [[record]]
    assert (record["operation"], record["immediate"], record["restart"]) == (
        "shutdown",
        immediate,
        False,
    )
    _, document = hmc.submit_job.await_args.args
    assert document == power_off_lpar_job(
        immediate=record["immediate"],
        restart=record["restart"],
        operation=record["operation"],
    )
    assert (record["lpar"], record["host"]) == (LPAR_UUID, "hmc.test")
    assert record["attribution"] == {
        "claim": "agent-7",
        "source": "config:agent_id",
        "verified": False,
    }


@pytest.mark.asyncio
async def test_decommission_power_off_is_recorded_when_the_submit_raises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A submit that raises may still have reached the HMC, so it is recorded."""
    hmc = _audited_client()
    _patch_common(monkeypatch, [])
    hmc.submit_job.side_effect = HMCError("submit failed")

    with caplog.at_level(logging.INFO):
        result = await decommission_lpar(
            hmc, "aix-prod", system_name_or_uuid="system-a"
        )

    assert result.steps[0] == WorkflowStep("power_off", "error", "submit failed")
    assert [record["event"] for record in _audit_records(caplog)] == ["lpar-power-off"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "dry_run"),
    [("not activated", False), ("running", True)],
    ids=["already-off", "dry-run"],
)
async def test_decommission_without_a_power_off_submit_records_none(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    state: str,
    dry_run: bool,
) -> None:
    """No PowerOff is submitted for an already-off partition or a dry run, so no record."""
    hmc = _audited_client()
    hmc.get_logical_partition.return_value = _lpar(state=state)
    _patch_common(monkeypatch, [])

    with caplog.at_level(logging.INFO):
        await decommission_lpar(
            hmc, "aix-prod", dry_run=dry_run, system_name_or_uuid="system-a"
        )

    hmc.submit_job.assert_not_awaited()
    assert _audit_records(caplog) == []


def _complete_storage_detail() -> dict[str, Any]:
    detail = _storage_detail()
    detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"] = [
        {"UUID": "vscsi-match", **vscsi_row(LPAR_UUID)},
        {
            "UUID": "vscsi-other",
            **vscsi_row(
                OTHER_LPAR_UUID, "PhysicalVolume", "hdisk99", "vhost1", "vtscsi9"
            ),
        },
    ]
    return detail


@pytest.mark.asyncio
async def test_decommission_detaches_exact_mapping_before_adapters(monkeypatch):
    calls = []
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = _complete_storage_detail()
    _patch_common(monkeypatch, calls)
    hmc.delete_storage_mapping.side_effect = lambda *args: calls.append(
        ("mapping", args)
    )
    hmc.delete_adapter.side_effect = lambda *args: calls.append(("adapter", args))
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed
    assert [step.step for step in result.steps] == [
        "power_off",
        "detach_storage_mappings",
        "detach_adapters",
        "delete_lpar",
    ]
    hmc.delete_storage_mapping.assert_awaited_once_with(
        VIOS_UUID, "vhost0/vtscsi0", LPAR_UUID
    )
    assert next(
        i
        for i, item in enumerate(calls)
        if isinstance(item, tuple) and item[0] == "mapping"
    ) < next(
        i
        for i, item in enumerate(calls)
        if isinstance(item, tuple) and item[0] == "adapter"
    )
    hmc.delete_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing",
    [
        "detail",
        "collection",
        "identity",
        "client",
        "duplicate",
        "read",
        "listing",
        "malformed-block",
        "malformed-member",
        "foreign-duplicate",
    ],
)
async def test_decommission_incomplete_vscsi_blocks_first_mutation(
    monkeypatch, missing
):
    hmc = _client()
    detail = _complete_storage_detail()
    mappings = detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    if missing == "detail":
        detail = None
    elif missing == "collection":
        detail["Resource"].pop("VirtualSCSIMappings")
    elif missing == "identity":
        mappings[0].pop("TargetDevice")
    elif missing == "client":
        mappings[0].pop("AssociatedLogicalPartition")
    elif missing == "duplicate":
        mappings.append(dict(mappings[0]))
    elif missing == "malformed-block":
        detail["Resource"]["VirtualSCSIMappings"] = "unparsed"
    elif missing == "malformed-member":
        mappings.append("unparsed")
    elif missing == "foreign-duplicate":
        mappings[1]["ServerAdapter"] = mappings[0]["ServerAdapter"]
        mappings[1]["TargetDevice"] = mappings[0]["TargetDevice"]
    elif missing == "read":
        hmc.get_vios_storage_detail.side_effect = HMCError("read failed")
    elif missing == "listing":
        hmc.list_vios.side_effect = HMCError("listing failed")
    hmc.get_vios_storage_detail.return_value = detail
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert not result.resource_deleted and not result.workflow_completed
    assert [step.status for step in result.steps] == [
        "skipped",
        "error",
        "skipped",
        "skipped",
    ]
    hmc.submit_job.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_mapping_error_retains_failure_and_skips_teardown(
    monkeypatch,
):
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = _complete_storage_detail()
    hmc.delete_storage_mapping.side_effect = HMCError("HSCL2957")
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert [step.status for step in result.steps] == [
        "ok",
        "error",
        "skipped",
        "skipped",
    ]
    assert result.steps[1].result["error"] == "HSCL2957"
    assert result.steps[1].result["mappings"] == ()
    hmc.delete_storage_mapping.assert_awaited_once()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_mapping_detach_reports_success_then_stops(monkeypatch):
    hmc = _client()
    detail = _complete_storage_detail()
    mappings = detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    second = copy.deepcopy(mappings[0])
    second["TargetDevice"]["PhysicalVolumeVirtualTargetDevice"]["TargetName"] = (
        "vtscsi1"
    )
    mappings.append(second)
    hmc.get_vios_storage_detail.return_value = detail
    hmc.delete_storage_mapping.side_effect = [None, HMCError("second refused")]
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.steps[1].result == {
        "mappings": ({"vios_uuid": VIOS_UUID, "mapping_id": "vhost0/vtscsi0"},),
        "error": "second refused",
        "failed_mapping": {"vios_uuid": VIOS_UUID, "mapping_id": "vhost0/vtscsi1"},
    }
    assert hmc.delete_storage_mapping.await_count == 2
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "block", ["", {}, {"@schemaVersion": "V1_0"}, {"VirtualSCSIMapping": []}]
)
async def test_explicit_empty_vscsi_collection_allows_decommission(monkeypatch, block):
    hmc = _client()
    detail = _complete_storage_detail()
    detail["Resource"]["VirtualSCSIMappings"] = block
    hmc.get_vios_storage_detail.return_value = detail
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed
    hmc.delete_storage_mapping.assert_not_awaited()


@pytest.mark.asyncio
async def test_inventory_programming_error_is_not_advisory(monkeypatch):
    hmc = _client()
    hmc.get_vios_storage_detail.side_effect = TypeError("bad decoder")
    _patch_common(monkeypatch, [])
    with pytest.raises(TypeError, match="bad decoder"):
        await decommission_lpar(
            hmc, LPAR_UUID, dry_run=True, system_name_or_uuid="system-a"
        )
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_mapping_client_uuid_is_matched_case_insensitively(monkeypatch):
    target = "ABCDEF12-3456-4789-ABCD-0123456789AB"
    hmc = _client()
    hmc.list_logical_partitions.return_value = [_lpar(target)]
    hmc.get_logical_partition.return_value = _lpar(target)
    detail = _complete_storage_detail()
    own = detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"][0]
    own["AssociatedLogicalPartition"] = client_link(target.lower())
    hmc.get_vios_storage_detail.return_value = detail
    _patch_common(monkeypatch, [])
    await decommission_lpar(hmc, target, system_name_or_uuid="system-a")
    hmc.delete_storage_mapping.assert_awaited_once_with(
        VIOS_UUID, "vhost0/vtscsi0", target
    )


@pytest.mark.asyncio
async def test_changed_ownership_after_power_off_denies_mapping_mutation(monkeypatch):
    from hmcpctl.operations.lpar.decommission import core as ops

    hmc = _client()
    _patch_common(monkeypatch, [])
    authorize = AsyncMock(side_effect=[None, None, HMCError("ownership changed")])
    monkeypatch.setattr(
        ops, "authorize_decommission_lpar_ownership_snapshot", authorize
    )
    with pytest.raises(HMCError, match="ownership changed"):
        await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    hmc.submit_job.assert_awaited_once()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.fixture
def native_vscsi_block():
    mapping = f"""<VirtualSCSIMapping><AssociatedLogicalPartition rel="related"
        href="/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition/{LPAR_UUID}"/>
        <ServerAdapter><AdapterName>vhost3</AdapterName></ServerAdapter>
        <TargetDevice><VirtualOpticalTargetDevice><TargetName>vtscsi2</TargetName>
        </VirtualOpticalTargetDevice></TargetDevice></VirtualSCSIMapping>"""
    xml = '<VirtualSCSIMappings group="ViosSCSIMapping"><Metadata><Atom/></Metadata>'
    return element_to_dict(fromstring(xml + mapping + "</VirtualSCSIMappings>"))


def test_native_metadata_preserves_exact_target_and_foreign_inventory(
    native_vscsi_block,
):
    block = copy.deepcopy(native_vscsi_block)
    foreign = copy.deepcopy(block["VirtualSCSIMapping"])
    foreign["AssociatedLogicalPartition"]["href"] = (
        "/rest/api/uom/LogicalPartition/44444444-4444-4444-4444-444444444444"
    )
    foreign["ServerAdapter"]["AdapterName"] = "vhost4"
    block["VirtualSCSIMapping"] = [block["VirtualSCSIMapping"], foreign]
    original = copy.deepcopy(block)
    assert _vscsi_detach_inventory(
        {"VirtualSCSIMappings": block}, VIOS_UUID, LPAR_UUID
    ) == (({"vios_uuid": VIOS_UUID, "mapping_id": "vhost3/vtscsi2"},), ())
    assert block == original


def test_native_metadata_only_is_complete_empty():
    block = element_to_dict(
        fromstring(
            '<VirtualSCSIMappings group="ViosSCSIMapping"><Metadata><Atom/></Metadata>'
            "</VirtualSCSIMappings>"
        )
    )
    assert _vscsi_detach_inventory(
        {"VirtualSCSIMappings": block}, VIOS_UUID, LPAR_UUID
    ) == ((), ())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "adapter",
        "target",
        "client",
        "client-uuid",
        "duplicate",
        "foreign-duplicate",
        "collection",
        "unknown-child",
        "scalar",
        "nonempty",
        "extra",
        "duplicate-xml",
        "missing-atom",
        "metadata-attribute",
        "atom-attribute",
    ],
)
async def test_native_metadata_invalid_inventory_has_no_first_mutation(
    monkeypatch, native_vscsi_block, bad
):
    block = copy.deepcopy(native_vscsi_block)
    own = block["VirtualSCSIMapping"]
    if bad in {"adapter", "target", "client"}:
        own.pop(
            {
                "adapter": "ServerAdapter",
                "target": "TargetDevice",
                "client": "AssociatedLogicalPartition",
            }[bad]
        )
    elif bad == "client-uuid":
        own["AssociatedLogicalPartition"]["href"] = (
            "/rest/api/uom/LogicalPartition/invalid"
        )
    elif bad in {"duplicate", "foreign-duplicate"}:
        duplicate = copy.deepcopy(own)
        if bad == "foreign-duplicate":
            duplicate["AssociatedLogicalPartition"]["href"] = (
                "/rest/api/uom/LogicalPartition/44444444-4444-4444-4444-444444444444"
            )
        block["VirtualSCSIMapping"] = [own, duplicate]
    elif bad == "unknown-child":
        block["Unknown"] = ""
    elif bad == "duplicate-xml":
        block["Metadata"] = element_to_dict(
            fromstring(
                "<Container><Metadata><Atom/></Metadata><Metadata><Atom/></Metadata></Container>"
            )
        )["Metadata"]
    elif bad != "collection":
        xml = {
            "scalar": "<Metadata/>",
            "nonempty": "<Metadata><Atom>value</Atom></Metadata>",
            "extra": "<Metadata><Atom/><Other/></Metadata>",
            "missing-atom": "<Metadata><Other/></Metadata>",
            "metadata-attribute": '<Metadata a="b"><Atom/></Metadata>',
            "atom-attribute": '<Metadata><Atom a="b"/></Metadata>',
        }[bad]
        block["Metadata"] = element_to_dict(fromstring(xml))
    resource = {} if bad == "collection" else {"VirtualSCSIMappings": block}
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = {"Resource": resource}
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert not result.workflow_completed and not result.resource_deleted
    hmc.submit_job.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_metadata_canonical_detaches_only_exact_own_mapping(
    monkeypatch, native_vscsi_block
):
    hmc = _client()
    hmc.get_vios_storage_detail.return_value = {
        "Resource": {"VirtualSCSIMappings": native_vscsi_block}
    }
    _patch_common(monkeypatch, [])
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed and result.resource_deleted
    hmc.delete_storage_mapping.assert_awaited_once_with(
        VIOS_UUID, "vhost3/vtscsi2", LPAR_UUID
    )
    hmc.delete_virtual_disk.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mapping_removes_client", [True, False])
async def test_decommission_refresh_uses_surviving_original_adapters(
    monkeypatch, mapping_removes_client
):
    hmc = _client()
    _patch_common(monkeypatch, [])
    detached = False
    uuid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"

    async def inventory(_parent, kind):
        return (
            [_adapter(kind, uuid)]
            if kind == "VirtualSCSIClientAdapter"
            and not (detached and mapping_removes_client)
            else []
        )

    async def mapping(*_args):
        nonlocal detached
        detached = True

    async def adapter(_parent, _kind, identity):
        if mapping_removes_client and detached:
            raise HMCError("stale adapter DELETE", 404, "REST000B")
        assert identity == uuid

    hmc.list_adapters.side_effect = inventory
    hmc.delete_storage_mapping.side_effect = mapping
    hmc.delete_adapter.side_effect = adapter
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed and result.resource_deleted
    assert hmc.delete_adapter.await_count == (0 if mapping_removes_client else 1)
    assert hmc.list_adapters.await_count == 8
    assert result.blast_radius["adapters"] == (
        {"type": "VirtualSCSIClientAdapter", "uuid": uuid},
    )
    hmc.delete_logical_partition.assert_awaited_once_with(LPAR_UUID)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "new",
        "duplicate",
        "case-alias",
        "missing",
        "invalid",
        "read",
        "empty200",
        "nonempty204",
        "unknown",
        "wrong-type",
        "pagination",
        "content",
        "owner",
        "state",
        "cancel",
    ],
)
async def test_decommission_refresh_rejects_unverified_inventory(monkeypatch, fault):
    hmc = _client()
    _patch_common(monkeypatch, [])
    detached = False
    original_request = hmc.adapter_request.side_effect

    async def mapping(*_args):
        nonlocal detached
        detached = True

    async def request(method, path, **kwargs):
        response = await original_request(method, path, **kwargs)
        if not detached:
            return response
        if fault == "read":
            raise HMCError("fresh inventory refused", 403, "synthetic")
        if fault == "cancel":
            raise asyncio.CancelledError
        if fault == "empty200":
            return httpx.Response(200)
        if fault == "nonempty204":
            return httpx.Response(204, text=response.text)
        root = fromstring(response.text)
        atom = "{http://www.w3.org/2005/Atom}"
        uom = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
        entry = root.find(atom + "entry")
        if fault == "unknown":
            SubElement(root, uom + "UnknownAdapter")
        elif fault == "pagination":
            SubElement(
                root, atom + "link", rel="next", href="https://hmc.example.test/page2"
            )
        elif entry is not None:
            identity = entry.find(atom + "id")
            if fault == "new" and path.endswith("/ClientNetworkAdapter"):
                identity.text = "ffffffff-ffff-ffff-ffff-ffffffffffff"
            elif fault in ("duplicate", "case-alias"):
                other = copy.deepcopy(entry)
                if fault == "case-alias":
                    other.find(atom + "id").text = identity.text.upper()
                root.append(other)
            elif fault == "missing":
                entry.remove(identity)
            elif fault == "invalid":
                identity.text = "not-a-uuid"
            elif fault == "wrong-type":
                entry.find(atom + "content")[0].tag = uom + "ForeignAdapter"
            elif fault == "content":
                SubElement(entry.find(atom + "content"), uom + "ForeignAdapter")
        return httpx.Response(200, text=tostring(root, encoding="unicode"))

    hmc.delete_storage_mapping.side_effect = mapping
    hmc.adapter_request.side_effect = request
    if fault == "owner":

        async def authorize(*_args, **_kwargs):
            if detached:
                raise PermissionError("ownership changed")

        monkeypatch.setattr(
            "hmcpctl.operations.lpar.decommission.core.authorize_decommission_lpar_ownership_snapshot",
            authorize,
        )
    if fault == "state":
        hmc.get_quick_property.side_effect = lambda *_args: (
            "running" if detached else "not activated"
        )
    if fault == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    else:
        result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
        assert not result.workflow_completed and not result.resource_deleted
        assert (
            result.steps[-2].status == "error" and result.steps[-1].status == "skipped"
        )
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_mapping_failure_does_not_refresh(monkeypatch):
    hmc = _client()
    _patch_common(monkeypatch, [])
    hmc.delete_storage_mapping.side_effect = HMCError(
        "mapping refused", 500, "synthetic"
    )
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert not result.workflow_completed
    assert hmc.list_adapters.await_count == 4
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_decommission_refresh_genuine_partial_delete_error_stays_failed(
    monkeypatch,
):
    hmc = _client()
    _patch_common(monkeypatch, [])
    hmc.delete_adapter.side_effect = [
        None,
        HMCError("genuine DELETE refused", 404, "REST000B"),
    ]
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert not result.workflow_completed and not result.resource_deleted
    assert result.steps[-2].status == "error" and result.steps[-1].status == "skipped"
    assert len(result.steps[-2].result["adapters"]) == 1
    assert "genuine DELETE refused" in result.steps[-2].result["error"]
    assert hmc.delete_adapter.await_count == 2
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["malformed", "entry", "empty200", "nonempty204", "http", "identity", "collection"],
)
async def test_initial_raw_adapter_inventory_fails_before_first_mutation(
    monkeypatch, fault
):
    hmc = _client()
    _patch_common(monkeypatch, [])
    xml = _adapter_feed(
        "ClientNetworkAdapter",
        [_adapter("ClientNetworkAdapter", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1")],
    )
    from xml.etree.ElementTree import fromstring

    root = fromstring(xml)
    if fault == "malformed":
        response = httpx.Response(200, text="<feed")
    elif fault == "entry":
        response = httpx.Response(
            200,
            text=tostring(
                root.find("{http://www.w3.org/2005/Atom}entry"), encoding="unicode"
            ),
        )
    elif fault == "empty200":
        response = httpx.Response(200)
    elif fault == "nonempty204":
        response = httpx.Response(204, text=xml)
    elif fault == "http":
        response = httpx.Response(500, text="synthetic transport failure")
    else:
        atom = "{http://www.w3.org/2005/Atom}"
        if fault == "identity":
            SubElement(
                root.find(atom + "entry"), atom + "id"
            ).text = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"
        else:
            SubElement(root, "{urn:unknown}entry")
        response = httpx.Response(200, text=tostring(root, encoding="unicode"))
    hmc.adapter_request.return_value = response
    hmc.adapter_request.side_effect = None
    with pytest.raises((ValueError, HMCError)):
        await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    hmc.submit_job.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_exact_empty_204_adapter_feed_is_complete(monkeypatch):
    hmc = _client()
    _patch_common(monkeypatch, [])
    hmc.adapter_request.side_effect = None
    hmc.adapter_request.return_value = httpx.Response(204)
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed and result.resource_deleted
    assert hmc.adapter_request.await_count == 8
    hmc.delete_adapter.assert_not_awaited()


_ATOM = "{http://www.w3.org/2005/Atom}"
_UOM = "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}"
_PARENT = f"/rest/api/uom/LogicalPartition/{LPAR_UUID}"
_ADAPTER = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2"
_FOREIGN = "99999999-9999-9999-9999-999999999999"
_NETWORK = f"ClientNetworkAdapter/{_ADAPTER}"


def _link(parent, rel, href):
    return lambda feed: SubElement(
        feed if parent == "feed" else feed.find(_ATOM + "entry"),
        _ATOM + "link",
        rel=rel,
        href=href,
    )


def _content(path, text):
    def add(feed):
        node = feed.find(f"{_ATOM}entry/{_ATOM}content")[0]
        *parents, field = path.split("/")
        for tag in parents:
            node = node.find(_UOM + tag)
        SubElement(node, _UOM + field).text = text

    return add


# Each edits a readable ClientNetworkAdapter feed into one that proves nothing.
ADAPTER_FAULTS = {
    **{
        rel: _link("feed", rel, "/page")
        for rel in (
            "NEXT",
            "prev",
            "Previous",
            "http://www.iana.org/assignments/relation/next",
            "self http://www.iana.org/assignments/relation/previous",
        )
    },
    "entry page": _link("entry", "PREV", "/page"),
    "feed self parent": _link(
        "feed", "self", _PARENT.replace(LPAR_UUID, _FOREIGN) + "/ClientNetworkAdapter"
    ),
    "feed self kind": _link("feed", "self", _PARENT + "/VirtualNICDedicated"),
    "feed other parent": _link("feed", "up", _PARENT.replace(LPAR_UUID, _FOREIGN)),
    "entry self parent": _link(
        "entry", "SELF", f"{_PARENT.replace(LPAR_UUID, _FOREIGN)}/{_NETWORK}"
    ),
    "entry self kind": _link(
        "entry", "SELF", f"{_PARENT}/VirtualNICDedicated/{_ADAPTER}"
    ),
    "entry self uuid": _link(
        "entry", "SELF", f"{_PARENT}/ClientNetworkAdapter/{_FOREIGN}"
    ),
    "entry edit parent": _link(
        "entry", "edit", f"{_PARENT.replace(LPAR_UUID, _FOREIGN)}/{_NETWORK}"
    ),
    "entry edit kind": _link(
        "entry", "edit", f"{_PARENT}/VirtualNICDedicated/{_ADAPTER}"
    ),
    "entry edit uuid": _link(
        "entry", "edit", f"/rest/api/uom/ClientNetwork%41dapter/{_FOREIGN}"
    ),
    "feed scoped parent": _link(
        "feed",
        "up",
        f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/{_FOREIGN}/ClientNetworkAdapter",
    ),
    "entry scoped parent": _link(
        "entry", "edit", f"/rest/api/uom/ManagedSystem/{_ADAPTER.upper()}/{_FOREIGN}"
    ),
    "feed unqualified parent": _link(
        "feed", "up", f"/rest/api/uom/{_FOREIGN}/ClientNetworkAdapter"
    ),
    "entry edit urn": _link("entry", "edit", f"urn:UUID:{_FOREIGN}"),
    "entry edit relative": _link("entry", "edit", f"./{_FOREIGN}"),
    "entry self origin": _link(
        "entry", "SELF", f"https://other.test{_PARENT}/{_NETWORK}"
    ),
    "entry self port": _link("entry", "SELF", "https://hmc.test:sekret/x"),
    "atom id": _content("Metadata/Atom/AtomID", _FOREIGN),
    "adapter uuid": _content("AdapterUUID", _FOREIGN),
    "partition number": _content("LocalPartitionID", "8"),
    "empty resource": lambda feed: feed.find(f"{_ATOM}entry/{_ATOM}content")[0].clear(),
    "resource in title": lambda feed: SubElement(
        feed.find(f"{_ATOM}entry/{_ATOM}title"), _UOM + "VirtualNICDedicated"
    ),
    "resource in generator": lambda feed: SubElement(
        feed.find(_ATOM + "generator"), _UOM + "VirtualNICDedicated"
    ),
}
RESPONSE_FAULTS = {
    "paged 204": httpx.Response(204, headers={"link": '</page>; rel="next"'}),
    "empty 200": httpx.Response(200),
    "204 with body": httpx.Response(204, text="<feed/>"),
}


def edit_adapter_feed(hmc, edit, active=lambda: True):
    """Rewrite the ClientNetworkAdapter feed that *hmc* serves while *active*."""
    original = hmc.adapter_request.side_effect

    async def request(method, path, **kwargs):
        response = await original(method, path, **kwargs)
        if not active() or not path.endswith("/ClientNetworkAdapter"):
            return response
        if edit in RESPONSE_FAULTS:
            return RESPONSE_FAULTS[edit]
        feed = fromstring(response.text)
        (ADAPTER_FAULTS[edit] if isinstance(edit, str) else edit)(feed)
        return httpx.Response(200, text=tostring(feed, encoding="unicode"))

    hmc.adapter_request.side_effect = request


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("fault", [*ADAPTER_FAULTS, *RESPONSE_FAULTS])
async def test_unproven_adapter_feed_stops_before_detach(monkeypatch, refresh, fault):
    hmc = _client()
    _patch_common(monkeypatch, [])
    edit_adapter_feed(
        hmc, fault, lambda: not refresh or hmc.delete_storage_mapping.await_count
    )
    if refresh:
        result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
        assert result.steps[2].status == "error"
        assert "Incomplete ClientNetworkAdapter" in result.steps[2].result["error"]
        assert result.steps[3].status == "skipped"
    else:
        with pytest.raises(
            (ValueError, HMCError), match="Incomplete ClientNetworkAdapter"
        ):
            await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
        hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


def agreeing_adapter_evidence(feed):
    """Add every supplied identity in the opposite case to the first entry's ID."""
    feed.find(f"{_ATOM}entry/{_ATOM}id").text = _ADAPTER.upper()
    for add in (
        _content("Metadata/Atom/AtomID", _ADAPTER),
        _content("AdapterUUID", _ADAPTER.upper()),
        _content("LocalPartitionID", TARGET_PARTITION_ID),
        _link("entry", "SELF", f"{_PARENT}/{_NETWORK}"),
        _link("entry", "edit", f"/rest/api/uom/{_NETWORK.replace('a2', 'A2')}"),
        _link("entry", "up", _PARENT),
        _link("entry", "alternate", f"urn:uuid:{_ADAPTER}"),
        _link(
            "entry",
            "related",
            f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/{LPAR_UUID.upper()}/{_NETWORK}",
        ),
        _link("feed", "MANAGEMENT_CONSOLE", f"/rest/api/uom/ManagementConsole/{MIXED}"),
    ):
        add(feed)


@pytest.mark.asyncio
@pytest.mark.parametrize("hidden", ["entry", "resource"])
async def test_refresh_metadata_cannot_hide_existing_adapter(monkeypatch, hidden):
    from xml.etree.ElementTree import fromstring

    hmc = _client()
    _patch_common(monkeypatch, [])
    detached = False
    identity = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb1"

    async def inventory(_parent, kind):
        return [_adapter(kind, identity)] if kind == "VirtualSCSIClientAdapter" else []

    async def detach(*_args):
        nonlocal detached
        detached = True

    original_request = hmc.adapter_request.side_effect

    async def request(method, path, **kwargs):
        response = await original_request(method, path, **kwargs)
        if detached and path.endswith("/VirtualSCSIClientAdapter"):
            atom = "{http://www.w3.org/2005/Atom}"
            root = fromstring(response.text)
            entry = root.find(atom + "entry")
            root.remove(entry)
            metadata = SubElement(root, atom + "author")
            metadata.append(
                entry if hidden == "entry" else entry.find(atom + "content")[0]
            )
            return httpx.Response(200, text=tostring(root, encoding="unicode"))
        return response

    hmc.list_adapters.side_effect = inventory
    hmc.delete_storage_mapping.side_effect = detach
    hmc.adapter_request.side_effect = request
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert detached  # Actual canonical mapping phase was reached.
    assert not result.workflow_completed and not result.resource_deleted
    assert result.steps[2].status == "error" and result.steps[3].status == "skipped"
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()
    assert await inventory(LPAR_UUID, "VirtualSCSIClientAdapter") == [
        _adapter("VirtualSCSIClientAdapter", identity)
    ]


@pytest.mark.asyncio
async def test_adapter_feed_preserves_native_metadata_and_person_fields(monkeypatch):
    from xml.etree.ElementTree import fromstring

    hmc = _client()
    _patch_common(monkeypatch, [])
    original_request = hmc.adapter_request.side_effect

    async def request(method, path, **kwargs):
        response = await original_request(method, path, **kwargs)
        atom = "{http://www.w3.org/2005/Atom}"
        root = fromstring(response.text)
        SubElement(root, atom + "category", term="synthetic")
        for parent in [root, *root.findall(atom + "entry")]:
            author = parent.find(atom + "author")
            if author is None:
                author = SubElement(parent, atom + "author")
            SubElement(author, atom + "name").text = "synthetic author"
            SubElement(author, atom + "uri").text = "https://hmc.example.test/author"
            SubElement(author, atom + "email").text = "synthetic@example.test"
        return httpx.Response(200, text=tostring(root, encoding="unicode"))

    hmc.adapter_request.side_effect = request
    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")
    assert result.workflow_completed and result.resource_deleted
    assert hmc.delete_adapter.await_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize(
    "case", ["client", "mapping-id", "unavailable", "partial", "casefold"]
)
async def test_mapping_evidence_and_rendering(monkeypatch, capsys, dry_run, case):
    from hmcpctl.cli_commands.lpar.decommission import _render_decommission_result
    from hmcpctl.cli_commands.output import InventoryFormat

    hmc = _client()
    _patch_common(monkeypatch, [])
    detail = _complete_storage_detail()
    mappings = detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    mappings[0].pop("UUID")
    target = LPAR_UUID
    if case == "client":
        mappings[0].pop("AssociatedLogicalPartition")
    elif case == "mapping-id":
        mappings[0].pop("TargetDevice")
    elif case == "unavailable":
        detail = None
    elif case == "partial":
        for index in (1, 2):
            mapping = copy.deepcopy(mappings[0])
            mapping["TargetDevice"]["PhysicalVolumeVirtualTargetDevice"][
                "TargetName"
            ] = f"vtscsi{index}"
            mappings.append(mapping)
        hmc.delete_storage_mapping.side_effect = [None, HMCError("second refused")]
    else:
        target = "abcdefab-abcd-abcd-abcd-abcdefabcdef"
        hmc.list_logical_partitions.return_value = [_lpar(target)]
        hmc.get_logical_partition.return_value = _lpar(target)
        mappings[0]["AssociatedLogicalPartition"] = client_link(target.upper())
    hmc.get_vios_storage_detail.return_value = detail
    result = await decommission_lpar(
        hmc, target, dry_run=dry_run, system_name_or_uuid="system-a"
    )
    evidence = result.blast_radius["mapping_evidence"]
    assert evidence and all(item["vios_uuid"] == VIOS_UUID for item in evidence)
    assert all(item["backing_device"] != "hdisk99" for item in evidence)
    scsi = [item for item in evidence if item["type"] == "VirtualSCSIMapping"]
    assert all(row["uuid"] == "unknown" for row in scsi)
    if case in ("client", "mapping-id"):
        assert scsi[0]["disposition"] == "unproven"
        assert scsi[0]["missing_identity"] != "none"
        assert scsi[0]["backing_device"] == "hdisk10"
        assert scsi[0]["server_adapter"] == "vhost0"
        if case == "mapping-id":
            assert "ServerAdapter.AdapterName" not in scsi[0]["missing_identity"]
        hmc.delete_storage_mapping.assert_not_awaited()
    elif case == "unavailable":
        assert evidence[0]["disposition"] == "unproven"
        assert evidence[0]["vios_name"] == "vios1"
        hmc.delete_storage_mapping.assert_not_awaited()
    elif case == "partial":
        expected = (
            ["planned detach"] * 3 if dry_run else ["detached", "failed", "retained"]
        )
        assert [row["disposition"] for row in scsi] == expected
    else:
        assert scsi[0]["disposition"] == ("planned detach" if dry_run else "detached")
        assert "VirtualSCSIMapping" in {
            row["type"] for row in result.blast_radius["storage_mappings"]
        }
    hmc.delete_virtual_disk.assert_not_awaited()
    _render_decommission_result(result, "aix-prod", InventoryFormat.tsv, "system-a")
    rendered = capsys.readouterr()
    assert rendered.out.startswith("Section\tItem\tField\tValue\n")
    assert VIOS_UUID in rendered.out and "--lpar" not in rendered.out
    assert "{'" not in rendered.out and "…" not in rendered.out
    assert "backing_storage" in rendered.out and "retained" in rendered.out


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_unresolved_duplicate_remains_unproven(monkeypatch, dry_run):
    hmc = _client()
    _patch_common(monkeypatch, [])
    detail = _complete_storage_detail()
    mappings = detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]
    unknown = copy.deepcopy(mappings[0])
    unknown.pop("AssociatedLogicalPartition")
    mappings.append(unknown)
    hmc.get_vios_storage_detail.return_value = detail
    result = await decommission_lpar(
        hmc, LPAR_UUID, dry_run=dry_run, system_name_or_uuid="system-a"
    )
    evidence = result.blast_radius["mapping_evidence"]
    unresolved = [row for row in evidence if row["relationship"] == "unknown"]
    assert len(unresolved) == 1
    assert unresolved[0]["disposition"] == "unproven"
    hmc.delete_storage_mapping.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,field",
    [
        ("PhysicalVolume", "VolumeName"),
        ("VirtualDisk", "DiskName"),
        ("LogicalUnit", "UnitName"),
        ("VirtualOpticalMedia", "MediaName"),
    ],
)
async def test_evidence_preserves_wrapped_backing_text(monkeypatch, kind, field):
    target = _BACKINGS[kind][1]
    hmc = _client()
    _patch_common(monkeypatch, [])
    resource = element_to_dict(
        fromstring(f"""<VirtualIOServer>
      <VirtualSCSIMappings><VirtualSCSIMapping>
        <AssociatedLogicalPartition rel="related"
          href="/rest/api/uom/ManagedSystem/{SYSTEM_UUID}/LogicalPartition/{LPAR_UUID}"/>
        <ServerAdapter><AdapterName ksv="V1_0">vhost0</AdapterName>
          <BackingDeviceName>known-backing</BackingDeviceName></ServerAdapter>
        <TargetDevice><{target}><TargetName ksv="V1_0">vtscsi0</TargetName></{target}></TargetDevice>
        <Storage><{kind}><{field} ksv="V1_0">known-backing</{field}>
          <UniqueDeviceID>id-known</UniqueDeviceID></{kind}></Storage>
      </VirtualSCSIMapping></VirtualSCSIMappings></VirtualIOServer>""")
    )
    hmc.get_vios_storage_detail.return_value = {"Resource": resource}
    result = await decommission_lpar(
        hmc, LPAR_UUID, dry_run=True, system_name_or_uuid="system-a"
    )
    row = result.blast_radius["mapping_evidence"][0]
    assert row["backing_device"] == "known-backing"
    assert row["mapping_id"] == "vhost0/vtscsi0"
    assert "backing_device" not in result.blast_radius["storage_mappings"][0]


@pytest.mark.asyncio
async def test_empty_metadata_collection_has_no_mapping_evidence(monkeypatch):
    hmc = _client()
    _patch_common(monkeypatch, [])
    resource = element_to_dict(
        fromstring("""<VirtualIOServer>
      <VirtualSCSIMappings group="ViosSCSIMapping"><Metadata><Atom/></Metadata></VirtualSCSIMappings>
      <VirtualFibreChannelMappings group="ViosFCMapping"><Metadata><Atom/></Metadata></VirtualFibreChannelMappings>
      </VirtualIOServer>""")
    )
    hmc.get_vios_storage_detail.return_value = {"Resource": resource}
    result = await decommission_lpar(
        hmc, LPAR_UUID, dry_run=True, system_name_or_uuid="system-a"
    )
    assert result.blast_radius["mapping_evidence"] == ()


@pytest.mark.asyncio
async def test_evidence_preserves_wrapped_vios_and_fc_identity(monkeypatch):
    hmc = _client()
    _patch_common(monkeypatch, [])
    resource = element_to_dict(
        fromstring(f"""<VirtualIOServer>
      <PartitionName ksv="V1_0">known-vios</PartitionName>
      <VirtualSCSIMappings/>
      <VirtualFibreChannelMappings><VirtualFibreChannelMapping>
      <UUID ksv="V1_0">aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa</UUID>
      <AssociatedLogicalPartition href="/rest/api/uom/LogicalPartition/{LPAR_UUID}"/>
      <Port><WWPNPair ksv="V1_0">known-port-pair</WWPNPair></Port>
      </VirtualFibreChannelMapping></VirtualFibreChannelMappings></VirtualIOServer>""")
    )
    hmc.list_vios.return_value = [{"UUID": VIOS_UUID, "Resource": resource}]
    hmc.get_vios_storage_detail.return_value = {"Resource": resource}
    result = await decommission_lpar(
        hmc, LPAR_UUID, dry_run=True, system_name_or_uuid="system-a"
    )
    row = result.blast_radius["mapping_evidence"][0]
    assert row["vios_name"] == "known-vios"
    assert row["uuid"] == row["mapping_id"] == "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    assert row["backing_device"] == "known-port-pair"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["list_vios", "get_vios_storage_detail"])
async def test_storage_inventory_preserves_fatal_tls_without_followup_reads(method):
    from hmcpctl.operations.lpar.decommission import core

    hmc = _client()
    hmc.list_vios.return_value = [
        {"UUID": VIOS_UUID},
        {"UUID": "44444444-4444-4444-4444-444444444444"},
    ]
    failure = HMCTLSFingerprintError("private-pin")
    getattr(hmc, method).side_effect = failure
    with pytest.raises(HMCTLSFingerprintError) as caught:
        await core._inventory_storage_mappings(hmc, SYSTEM_UUID, LPAR_UUID, 7)
    assert caught.value is failure
    getattr(hmc, method).assert_awaited_once()
    assert hmc.mock_calls[-1][0] == method


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "name",
        "parent",
        "detail",
        "number",
        "alias",
        "reread",
        "duplicate_id",
        "bad_id",
        "system",
        "after_power",
        "final",
    ],
)
async def test_partition_evidence(monkeypatch, fault):
    hmc = _client()
    _patch_common(monkeypatch, [])
    rows = hmc.list_logical_partitions.return_value = [_lpar(MIXED)]
    detail = hmc.get_logical_partition.return_value = _lpar(MIXED)
    if fault == "duplicate":
        rows.append(_lpar(MIXED.upper(), name="other"))
    elif fault == "alias":
        rows.append(_lpar(LPAR_UUID, partition_id="8"))
    elif fault == "system":
        hmc._system_summaries.return_value[0]["SystemName"] = "System-A"
    elif fault == "duplicate_id":
        rows.append(_lpar(LPAR_UUID, name="other"))
    elif fault == "bad_id":
        rows[0]["Resource"]["PartitionID"] = "+1"
    elif fault == "final":

        async def change_after_detach(*_args):
            hmc.get_logical_partition.return_value = _lpar(MIXED, partition_id="8")

        hmc.delete_adapter.side_effect = change_after_detach
    elif fault == "after_power":
        hmc.get_logical_partition.side_effect = [
            detail,
            detail,
            _lpar(MIXED, partition_id="8"),
        ]
    elif fault == "parent":
        rows[0]["Resource"]["AssociatedManagedSystem"] = {
            "href": f"/rest/api/uom/ManagedSystem/{VIOS_UUID}",
            "rel": "related",
        }
    elif fault == "detail":
        detail["UUID"] = LPAR_UUID
    elif fault == "name":
        detail["Resource"]["PartitionName"] = "AIX-prod"
    elif fault == "number":
        detail["Resource"]["PartitionID"] = "8"
    else:
        hmc.get_logical_partition.side_effect = [detail, _lpar(LPAR_UUID)]
    with pytest.raises((ValueError, HMCError)):
        await decommission_lpar(
            hmc, MIXED.lower(), system_name_or_uuid="system-a", ownership_override=True
        )
    if fault == "final":
        assert hmc.delete_adapter.await_count == 6
    if fault in ("after_power", "final"):
        hmc.submit_job.assert_awaited_once()
    else:
        hmc.submit_job.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", INVALID_UUIDS)
async def test_partition_evidence_invalid_detail_uuid(monkeypatch, invalid):
    calls = []
    hmc = _client()
    _patch_common(monkeypatch, calls)
    hmc.list_logical_partitions.return_value = [_lpar(MIXED)]
    detail = hmc.get_logical_partition.return_value = _lpar(MIXED)
    detail["Resource"]["PartitionUUID"] = invalid
    with pytest.raises(HMCError):
        await decommission_lpar(hmc, MIXED, system_name_or_uuid="system-a")
    assert not any(call.startswith("authorize:") for call in calls)
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, 7.0])
async def test_partition_evidence_preview_id(monkeypatch, value):
    hmc = _client()
    _patch_common(monkeypatch, [])
    row = _lpar(partition_id=str(int(value)))
    hmc.list_logical_partitions.return_value = [row]
    hmc.get_logical_partition.return_value = row
    expected = {"lpar_uuid": LPAR_UUID, "lpar_name": "aix-prod", "partition_id": value}
    with pytest.raises(HMCError, match="authorized inventory"):
        await decommission_lpar(
            hmc, LPAR_UUID, system_name_or_uuid="system-a", expected=expected
        )
    hmc.submit_job.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["listing", "last_listing", "duplicate", "attribute", "last_detail"]
)
async def test_partition_number_evidence(monkeypatch, fault):
    hmc = _client()
    _patch_common(monkeypatch, [])
    request = hmc._request_with_uuid_path_arguments.side_effect

    async def empty_vios(method, path, **kwargs):
        if kwargs["headers"]["Accept"] == "VirtualIOServer":
            return httpx.Response(
                200,
                text='<feed xmlns="http://www.w3.org/2005/Atom"/>',
                request=httpx.Request("GET", hmc._rest_base_url + path),
            )
        return await request(method, path, **kwargs)

    async def listing(_system):
        if fault == "attribute":
            row = _lpar()
            row["Resource"]["PartitionID"] = {"text": TARGET_PARTITION_ID}
            return [row]
        if fault == "listing" and hmc.list_logical_partitions.await_count > 1:
            return [_lpar(partition_id="8")]
        if hmc.delete_adapter.await_count:
            if fault == "last_listing":
                return [_lpar(partition_id="8")]
            if fault == "duplicate":
                return [_lpar(), _lpar(VIOS_UUID, name="other")]
        return [_lpar()]

    async def detail(_uuid):
        row = _lpar()
        if fault == "last_detail" and hmc.delete_adapter.await_count:
            row["Resource"]["PartitionID"] = {"text": TARGET_PARTITION_ID}
        return row

    hmc._request_with_uuid_path_arguments.side_effect = empty_vios
    hmc.list_logical_partitions.side_effect = listing
    hmc.get_logical_partition.side_effect = detail
    with pytest.raises(HMCError):
        await decommission_lpar(
            hmc,
            LPAR_UUID,
            system_name_or_uuid="system-a",
            strict=fault in ("listing", "last_listing", "duplicate"),
            ownership_override=True,
        )
    if fault in ("listing", "attribute"):
        hmc.submit_job.assert_not_awaited()
    else:
        assert hmc.delete_adapter.await_count == 6
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_read", [False, True])
async def test_decommission_requires_unique_system_name(monkeypatch, after_read):
    hmc = _client()
    hmc.config = HMCConfig.from_mapping({"host": "h", "agent_id": "alice"})
    systems = hmc._system_summaries.return_value
    hmc.list_system_summaries.return_value = systems
    duplicate = {**systems[0], "UUID": VIOS_UUID}
    if not after_read:
        systems.append(duplicate)

    async def description(*args, **kwargs):
        if after_read:
            systems.append(duplicate)
        return ""

    read = AsyncMock(side_effect=description)
    monkeypatch.setattr("hmcpctl.operations.lpar.ownership.get_lpar_description", read)
    with pytest.raises(ValueError, match="Ambiguous managed-system name"):
        await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid=SYSTEM_UUID)
    assert read.await_count == int(after_read)
    hmc.submit_job.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


def _rows_of(detail: dict[str, Any]) -> list[dict[str, Any]]:
    return detail["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"]


def _foreign_row() -> dict[str, Any]:
    return vscsi_row(OTHER_LPAR_UUID, "VirtualDisk", "disk0", "vhost5", "vtscsi5")


def _contradict(detail: dict[str, Any], fault: str) -> dict[str, Any]:
    """*detail* after one disagreement in, or missing part of, another client's evidence."""
    row = _foreign_row()
    if fault == "other vios":
        detail["UUID"] = OTHER_LPAR_UUID
    elif fault == "other system":
        detail["Resource"]["AssociatedManagedSystem"] = {
            "href": f"/rest/api/uom/ManagedSystem/{OTHER_LPAR_UUID}",
            "rel": "related",
        }
    elif fault == "duplicate mapping":
        _rows_of(detail).append(row)
    elif fault == "no client":
        del row["AssociatedLogicalPartition"]
    elif fault == "client of another system":
        row["AssociatedLogicalPartition"]["href"] = (
            f"/rest/api/uom/ManagedSystem/{VIOS_UUID}/LogicalPartition/{LPAR_UUID}"
        )
    elif fault == "one adapter two clients":
        row["ServerAdapter"]["AdapterName"] = "vhost0"
    elif fault == "no target name":
        row["TargetDevice"] = {"LogicalVolumeVirtualTargetDevice": {"LUN": "1"}}
    elif fault == "backing name":
        row["ServerAdapter"]["BackingDeviceName"] = "disk1"
    elif fault == "target kind":
        row["TargetDevice"] = {
            "VirtualOpticalTargetDevice": {"TargetName": "vtscsi5"},
        }
    elif fault == "no storage":
        del row["Storage"]
    _rows_of(detail).append(row)
    return detail


CONTRADICTIONS = (
    "other vios",
    "other system",
    "duplicate mapping",
    "no client",
    "client of another system",
    "one adapter two clients",
    "no target name",
    "backing name",
    "target kind",
    "no storage",
)


def assert_no_write(hmc) -> None:
    hmc.submit_job.assert_not_awaited()
    hmc.delete_storage_mapping.assert_not_awaited()
    hmc.delete_adapter.assert_not_awaited()
    hmc.delete_logical_partition.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, *CONTRADICTIONS, "duplicate vios"])
async def test_contradictory_mapping_evidence_stops_a_worker(monkeypatch, fault):
    hmc = _client()
    _patch_common(monkeypatch, [])
    if fault == "duplicate vios":
        hmc.list_vios.return_value *= 2
    hmc.get_vios_storage_detail.return_value = _contradict(
        _complete_storage_detail(), str(fault)
    )

    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")

    assert result.workflow_completed is (fault is None)
    if fault is not None:
        assert_no_write(hmc)
        assert result.steps[1].result["mappings"] == ()
        assert result.warnings


GROUP = "66666666-6666-6666-6666-666666666666"
_DISK_PATH = f"/rest/api/uom/VirtualIOServer/{VIOS_UUID}/VolumeGroup/{GROUP}"
BACKING_LINKS = {
    "typed disk": {"VirtualDisk": {"href": f"{_DISK_PATH}/VirtualDisk/disk0"}},
    "untyped uuid": {"VirtualDisk": {"href": f"/rest/api/uom/{GROUP}"}},
    "urn": {"VirtualDisk": {"href": f"urn:uuid:{GROUP}"}},
    "own href": {"@attrs": {"href": f"{_DISK_PATH}/VirtualDisk/disk0"}},
    "nested": {"Metadata": {"link": {"href": _DISK_PATH, "rel": "related"}}},
    "group of another vios": {
        "VolumeGroup": {
            "href": _DISK_PATH.replace(VIOS_UUID, OTHER_LPAR_UUID),
            "rel": "related",
        }
    },
    "untyped group": {
        "VolumeGroup": {"href": f"/rest/api/uom/{GROUP}", "rel": "related"}
    },
    "group on another origin": {
        "VolumeGroup": {"href": f"https://other.test{_DISK_PATH}", "rel": "related"}
    },
    "two groups": {"VolumeGroup": [{"href": _DISK_PATH, "rel": "related"}] * 2},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
@pytest.mark.parametrize("link", [None, *BACKING_LINKS])
@pytest.mark.parametrize("kind", _BACKINGS)
async def test_a_backing_link_other_than_its_group_stops_a_worker(
    monkeypatch, kind, link, first
):
    hmc = _client()
    _patch_common(monkeypatch, [])
    row = vscsi_row(OTHER_LPAR_UUID, kind, "backing0", "vhost5", "vtscsi5")
    row["Storage"][kind].update(
        BACKING_LINKS[link]
        if link
        else {"VolumeGroup": {"href": _DISK_PATH, "rel": "related"}}
    )
    detail = _complete_storage_detail()
    _rows_of(detail).insert(0 if first else 2, row)
    hmc.get_vios_storage_detail.return_value = detail

    result = await decommission_lpar(hmc, LPAR_UUID, system_name_or_uuid="system-a")

    assert result.workflow_completed is (link is None)
    if link:
        assert_no_write(hmc)
    if link in ("own href", "nested"):
        assert any("vhost5/vtscsi5" in warning for warning in result.warnings)


CAPTURES = {
    "rest-vios-groups-comma": True,
    "rest-vios-groups-comma-v11r2": True,
    "rest-vios-scsi-mapping": False,
    "rest-vios-scsi-mapping-unmapped-adapter": False,
    "rest-vios-scsi-mapping-replace-storage": False,
}


def _captured(name: str) -> tuple[Element, str]:
    """A captured VIOS document and the UUID it was read for."""
    root = fromstring(live_fixture(name)["body"])
    # Redaction gave every adapter one ID. Each real adapter has its own.
    for adapter in root.iter(UOM + "ServerAdapter"):
        identity = adapter.find(UOM + "UniqueDeviceID")
        if identity is not None:
            identity.text = f"id-{adapter.findtext(UOM + 'AdapterName')}"
    vios = next(root.iter(UOM + "VirtualIOServer"))
    return root, str(vios.findtext(UOM + "PartitionUUID"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CAPTURES)
async def test_captured_mappings_are_planned(name):
    from hmcpctl.operations.lpar.decommission import core

    root, vios = _captured(name)
    system = next(root.iter(UOM + "AssociatedManagedSystem")).attrib["href"]
    system = system.rsplit("/", 1)[1]
    rows = [
        row
        for row in root.iter(UOM + "VirtualSCSIMapping")
        if row.find(UOM + "AssociatedLogicalPartition") is not None
    ]
    clients: dict[str, set[str]] = {}
    for row in rows:
        href = row.find(UOM + "AssociatedLogicalPartition").attrib["href"]
        names = (
            row.findtext(f"{UOM}ServerAdapter/{UOM}AdapterName"),
            row.findtext(f"{UOM}TargetDevice/*/{UOM}TargetName"),
        )
        clients.setdefault(href.rsplit("/", 1)[1], set()).add("/".join(names))
    assert clients
    hmc = _client()
    hmc.list_vios.return_value = [{"UUID": vios}]

    async def request(method, path, *, headers, uuid_path_arguments):
        if "system_uuid" in uuid_path_arguments:
            return await vios_response(hmc, path, uuid_path_arguments, system=system)
        # The SCSI-only captures link to the narrower query they were read with.
        url = hmc._rest_base_url + live_fixture(name)["path"]
        return httpx.Response(
            200,
            text=tostring(root, encoding="unicode"),
            request=httpx.Request(method, url),
        )

    hmc._request_with_uuid_path_arguments.side_effect = request
    hosts = {
        urlsplit(link.attrib["href"]).netloc
        for link in root.iter(UOM + "AssociatedLogicalPartition")
    } - {""}
    if hosts:
        [host] = hosts
        hmc._rest_base_url = f"https://{host}"
    for lpar, expected in clients.items():
        for strict in {False, CAPTURES[name]}:
            number = None if not strict else _captured_number(root, lpar)
            found = await core._inventory_storage_mappings(
                hmc, system, lpar, number, strict=strict
            )
            assert found.vscsi_errors == ()
            assert {item["mapping_id"] for item in found.vscsi_detaches} == expected


def _captured_number(root: Element, lpar: str) -> int:
    row = next(
        row
        for row in root.iter(UOM + "VirtualSCSIMapping")
        if (link := row.find(UOM + "AssociatedLogicalPartition")) is not None
        and link.attrib["href"].endswith(lpar)
    )
    return int(str(row.findtext(f"{UOM}ServerAdapter/{UOM}RemoteLogicalPartitionID")))
