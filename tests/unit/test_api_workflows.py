"""Caller-driven workflow admission and recovery."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import sqlite3
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from lifecycle_fixtures import (
    FRAME,
    GROUP,
    GROUPS,
    JOB,
    JOB_URL,
    LPAR,
    MAPPING,
    MAPS,
    OTHER,
    PART,
    PARTITION,
    PARTITIONS,
    PROFILE,
    SYSTEM,
    VG,
    VIOS,
    VIOS_PATH,
    client,
    entry,
    feed,
    fleet,
    group,
    vios,
)
from lpar.test_provision_install import BUILT_REQUEST
from lpar.test_provision_install import REQUEST as INSTALL
from lpar.test_provision_tool import CONSOLE_FEED, VLAN_FEED
from resource_uuid_cases import MIXED, NIL
from storage.volume_group_fixtures import PHYSICAL_VOLUMES
from unit import test_api_media as iso
from unit.test_api_media import IMAGE, MOUNT, repository

from hmcpctl import _api_workflows as workflows
from hmcpctl._api_storage_mutations import _disk_snapshot
from hmcpctl.documents.lpar import LparResources
from hmcpctl.documents.lpar_io import LparPhysicalIO
from hmcpctl.operations.logical import engine, store
from hmcpctl.operations.logical.store import OperationRefused
from hmcpctl.operations.lpar.decommission import operation as teardown
from hmcpctl.operations.lpar.decommission import storage as cleanup
from hmcpctl.operations.lpar.decommission.core import unmap_key
from hmcpctl.operations.lpar.provisioning import operation as provision
from hmcpctl.operations.lpar.provisioning.core import (
    ProvisionAdapters,
    ProvisionRequest,
    ProvisionStorage,
)

_REQUEST = engine.OperationRequest(
    "test", "agent", "<default>", "https://hmc.test:443", "id", {}
)


@pytest.mark.asyncio
async def test_cross_port_lookup_and_resume_refused(mock_hmc):
    engine.submit(dataclasses.replace(_REQUEST, tool="hmc_power_lpar"), _done)
    async with client() as original:
        config = original.config.model_copy(update={"port": 8443})
        other = type(original)(config)
        try:
            for mode in ("lookup", "resume"):
                with pytest.raises(OperationRefused, match="connection_mismatch"):
                    await workflows.power_lpar(
                        other, request_id="id", continuation=mode
                    )
        finally:
            await other._http.aclose()


@pytest.mark.asyncio
async def test_bare_host_and_legacy_fallback():
    hmc = client()
    try:
        request = workflows._request(
            hmc,
            "hmc_power_lpar",
            "old",
            "none",
            **{k: v for k, v in _POWER.items() if k != "request_id"},
        )
        legacy = dataclasses.replace(request, host=hmc.config.host)
        engine.submit(legacy, _done)
        with pytest.raises(OperationRefused, match="connection_mismatch"):
            await workflows.power_lpar(hmc, **{**_POWER, "request_id": "old"})
        record = engine.submit(
            dataclasses.replace(
                request,
                request_id="id",
                arguments={
                    **request.arguments,
                    "_execution_origin": "https://hmc.test:12443",
                },
            ),
            _done,
        )
        assert (
            await workflows.power_lpar(hmc, request_id="id", continuation="lookup")
        ).record == record
        with pytest.raises(OperationRefused, match="request_conflict"):
            await workflows.power_lpar(hmc, request_id="id", continuation="resume")
        with pytest.raises(OperationRefused, match="connection_mismatch"):
            engine.submit(dataclasses.replace(legacy, request_id="id"), _done)
    finally:
        await hmc._http.aclose()


@pytest.mark.parametrize(
    "data", ["{", "{}", '{"arguments": {"action": "stop"}, "tool": "hmc_power_lpar"}']
)
@pytest.mark.asyncio
async def test_corrupt_request_refusal(data):
    engine.submit(dataclasses.replace(_REQUEST, tool="hmc_power_lpar"), _done)
    with store.session() as conn:
        conn.execute("UPDATE operations SET request_json = ?", (data,))
    hmc = client()
    try:
        for mode in ("lookup", "resume"):
            with pytest.raises(OperationRefused, match="store_corrupt"):
                await workflows.power_lpar(hmc, request_id="id", continuation=mode)
    finally:
        await hmc._http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        ["bad"],
        {"job_id": 123},
        {"job_id": " .. "},
        {"job_id": None},
        {"job_href": 42},
        {"job_href": JOB_URL + "0"},
        {"job_href": "https://other.test" + JOB_URL},
        {"submitted_path": []},
        {"parameters": ["broken"]},
        {"parameters": None},
        {"parameters": {}},
        {
            "parameters": {
                "operation": "shutdown",
                "restart": "false",
                "immediate": "true",
            }
        },
        {"submitted_path": PART.replace(LPAR, OTHER) + "/do/PowerOff"},
        {"submitted_path": PART + "/do/PowerOn"},
        {"job_id": "J2", "job_href": JOB_URL.replace("J1", "J2")},
    ],
)
async def test_corrupt_job_receipt(mock_hmc, monkeypatch, change):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    async with client() as hmc:
        first = await workflows.power_lpar(hmc, **_POWER)
        assert first.next_action == "poll_jobs"
        identity = first.record.effects[0].identity
        damaged = {**identity, **change} if isinstance(change, dict) else change
        with store.session() as conn:
            conn.execute("UPDATE effects SET identity_json = ?", (json.dumps(damaged),))
        calls = len(mock_hmc.calls)
        with pytest.raises(OperationRefused, match="store_corrupt"):
            await workflows.power_lpar(hmc, **_POWER)
        for mode in ("lookup", "resume", "abandon"):
            with pytest.raises(OperationRefused, match="store_corrupt"):
                await workflows.power_lpar(hmc, request_id="power", continuation=mode)
        assert len(mock_hmc.calls) == calls
        with store.session() as conn:
            conn.execute(
                "UPDATE effects SET identity_json = ?", (json.dumps(identity),)
            )
        assert await workflows.power_lpar(hmc, **_POWER) == first
        assert put.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["install", "caller_token"])
async def test_complete_provision_request(mock_hmc, field):
    original = dataclasses.replace(
        BUILT_REQUEST, boot="immediate", power_on=False, caller_token="tenant"
    )
    changed = dataclasses.replace(original, **{field: None})
    async with client() as hmc:
        args = {"system_name_or_uuid": SYSTEM, "exclusive_writer_window": True}
        for item in (changed, original):
            provision.request_from_arguments({**args, **provision.json_value(item)})
        request = workflows._request(
            hmc,
            "hmc_provision_lpar",
            "id",
            "none",
            **args,
            **provision.json_value(original),
        )

        async def paused(ctx):
            return engine.BodyResult("needs_attention")

        engine.submit(request, paused)
        calls = len(mock_hmc.calls)
        for mode in ("resume", "boot", "abandon"):
            with pytest.raises(OperationRefused, match="request_conflict"):
                await workflows.provision_lpar(
                    hmc,
                    changed,
                    request_id="id",
                    continuation=mode,
                    exclusive_writer_window=True,
                )
        result = await workflows.provision_lpar(
            hmc, original, request_id="id", continuation="abandon"
        )
        assert result.record.outcome == "abandoned"
        assert len(mock_hmc.calls) == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["new", "resume", "decommission", "detail"])
async def test_wrong_workflow_parent(mock_hmc, monkeypatch, stage):
    from hmcpctl import api

    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    mock_hmc.get(JOB_URL).respond(200, text=JOB.replace("RUNNING", "COMPLETED_OK"))
    async with client() as hmc:
        if stage == "resume":
            first = await api.power_lpar(hmc, **_POWER)
            assert first.next_action == "poll_jobs"
        wrong = PARTITION.replace(SYSTEM, OTHER).replace("not activated", "running")
        if stage == "detail":
            mock_hmc.get(PART).respond(200, text=wrong)
        else:
            mock_hmc.get(PARTITIONS).respond(200, text=feed(wrong))
        if stage in ("decommission", "detail"):
            with pytest.raises(api.HMCError, match="parent"):
                await api.decommission_lpar(
                    hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="id"
                )
        elif stage == "resume":
            result = await api.power_lpar(
                hmc, request_id="power", continuation="resume"
            )
            assert result.next_action == "operator"
        else:
            result = await api.power_lpar(hmc, **_POWER)
            assert result.record.outcome == "failed"
        assert put.call_count == int(stage == "resume")


def _installer_root(media, image, fault):
    disk = MAPPING
    if fault == "root_group":
        disk = disk.replace(GROUP, OTHER)
    if fault == "root_device":
        disk = disk.replace("disk-one", "substitute")
    if fault == "missing_device":
        disk = disk.replace("<UniqueDeviceID>disk-one</UniqueDeviceID>", "")
    if fault == "root_kind":
        disk = (
            disk.replace("VirtualDisk", "PhysicalVolume")
            .replace("DiskName", "VolumeName")
            .replace(
                "LogicalVolumeVirtualTargetDevice", "PhysicalVolumeVirtualTargetDevice"
            )
        )
    if fault == "missing_mount":
        media = ""
    if fault == "moved_mount":
        media = media.replace("8100000000000000", "8200000000000000")
    if fault == "root_collision":
        disk = disk.replace(
            "<ServerAdapter>",
            "<ClientAdapter><VirtualSlotNumber>7</VirtualSlotNumber></ClientAdapter><ServerAdapter>",
        ).replace(
            "<TargetName>",
            "<LogicalUnitAddress>0x8100000000000000</LogicalUnitAddress><TargetName>",
        )
    if fault in {"shared_path", "distinct_path", "unknown_path"}:
        other = (
            media.replace(image, "other.iso")
            .replace("vtopt0", "vtopt1")
            .replace("disk-one", "other-image")
        )
        if fault == "distinct_path":
            other = other.replace("8100000000000000", "8200000000000000")
        if fault == "unknown_path":
            other = other.replace(
                "<LogicalUnitAddress>0x8100000000000000</LogicalUnitAddress>", ""
            )
        media += other
    return vios(disk + media)


def _peer_fc(fault):
    server = 2 if fault in {"conflict", "mismatched"} else 3
    client = 3 if fault == "mismatched" else server
    return (
        "<VirtualFibreChannelMappings><VirtualFibreChannelMapping>"
        f'<AssociatedLogicalPartition rel="related" href="{PARTITIONS}/{PROFILE}"/>'
        f"<ServerAdapter><RemoteLogicalPartitionID>{server}</RemoteLogicalPartitionID></ServerAdapter>"
        f"<ClientAdapter><LocalPartitionID>{client}</LocalPartitionID></ClientAdapter>"
        "</VirtualFibreChannelMapping></VirtualFibreChannelMappings>"
    )


def _installer_inventory(router, image, fault):
    group_doc = (
        repository(image)
        .replace("keep", "work")
        .replace("disk-2", "disk-one")
        .replace("<DiskCapacity>2", "<DiskCapacity>1")
    )
    router.get(GROUPS).respond(200, text=feed(group_doc))
    router.get(VG).respond(200, text=group_doc)
    media = (
        MOUNT.replace(IMAGE, image)
        .replace(
            "<ServerAdapter>",
            "<ClientAdapter><VirtualSlotNumber>7</VirtualSlotNumber></ClientAdapter><ServerAdapter>",
        )
        .replace(
            "<TargetName>",
            "<LogicalUnitAddress>0x8100000000000000</LogicalUnitAddress><TargetName>",
        )
    )
    root = vios(MAPPING + media)
    router.get(MAPS).respond(200, text=root)
    peer = vios().replace(VIOS, OTHER)
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed(root, peer))
    suffix = "?group=ViosSCSIMapping,ViosFCMapping"
    fc = "<VirtualFibreChannelMappings/>"
    router.get(VIOS_PATH + suffix).respond(
        200,
        text=_installer_root(media, image, fault).replace(
            "</VirtualIOServer>", fc + "</VirtualIOServer>"
        ),
    )
    if fault in {"conflict", "mismatched", "unrelated"}:
        fc = _peer_fc(fault)
    if fault == "substituted":
        peer = vios()
    if fault == "missing_fc":
        fc = ""
    if fault == "missing_scsi":
        peer = peer.replace("<VirtualSCSIMappings></VirtualSCSIMappings>", "")
    if fault == "wrong_group":
        fc = '<VirtualFibreChannelMappings group="other"/>'
    if fault in ("unidentified", "extra_fc"):
        client_link = (
            f'<AssociatedLogicalPartition rel="related" href="{PARTITIONS}/{LPAR}"/>'
            if fault == "extra_fc"
            else "<ServerAdapter/>"
        )
        fc = (
            "<VirtualFibreChannelMappings><VirtualFibreChannelMapping>"
            f"{client_link}</VirtualFibreChannelMapping></VirtualFibreChannelMappings>"
        )
    router.get(VIOS_PATH.replace(VIOS, OTHER) + suffix).respond(
        200, text=peer.replace("</VirtualIOServer>", fc + "</VirtualIOServer>")
    )


def _installer_adapter(mock_hmc):
    adapter = entry(
        "ClientNetworkAdapter",
        OTHER,
        "<PortVLANID>100</PortVLANID><MACAddress>020000000001</MACAddress>",
    )
    mock_hmc.get(PART + "/ClientNetworkAdapter").respond(200, text=feed(adapter))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "root_group",
        "root_device",
        "missing_device",
        "root_kind",
        "missing_mount",
        "moved_mount",
        "root_collision",
        "shared_path",
        "unknown_path",
        "distinct_path",
        "conflict",
        "mismatched",
        "unrelated",
        "missing_fc",
        "missing_scsi",
        "wrong_group",
        "unidentified",
        "extra_fc",
        "substituted",
        "wrong_parent",
    ],
)
async def test_installer_inventory_before_power(mock_hmc, monkeypatch, fault):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    document = PARTITION.replace(
        "</LogicalPartition>",
        "<BootListInformation><PendingBootString>boot</PendingBootString>"
        "</BootListInformation></LogicalPartition>",
    )
    if fault == "wrong_parent":
        document = document.replace(SYSTEM, OTHER)
    mock_hmc.get(PART).respond(200, text=document, headers={"ETag": "one"})
    mock_hmc.get(PART + "?group=Advanced").respond(200, text=document)
    _installer_adapter(mock_hmc)
    monkeypatch.setattr(provision, "list_lpar_refcodes", AsyncMock(return_value=[]))
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    install = dataclasses.replace(
        INSTALL,
        name="lpar",
        storage=ProvisionStorage(VIOS, "work", vg_uuid=GROUP, capacity_mib=1024),
    )
    async with client() as hmc:

        async def boot(ctx):
            ctx.guard(SYSTEM, LPAR)
            mock_hmc.get(GROUPS).respond(200, text=feed(group()))
            original = _disk_snapshot(await hmc.list_volume_groups(VIOS), GROUP)
            _installer_inventory(
                mock_hmc, provision.media_name_for(ctx.operation_id), fault
            )

            async def add(key, payload):
                async def confirmed():
                    return payload

                await ctx.effect(
                    key, provision.EFFECT_KINDS[key], "lpar:" + LPAR, confirmed
                )

            await add("disk", {"device_id": "disk-one", "disk_inventory": original})
            await add("network", {"mac": "02:00:00:00:00:01", "adapter_uuid": OTHER})
            await add(
                "upload",
                {
                    "vg_uuid": GROUP,
                    "vios_uuid": VIOS,
                    "media_name": provision.media_name_for(ctx.operation_id),
                },
            )
            await add(
                "mount",
                {
                    "device_path": "/vdevice/v-scsi@30000007/disk@8100000000000000",
                    "media_name": provision.media_name_for(ctx.operation_id),
                    "vios_uuid": VIOS,
                    "client_slot": 7,
                },
            )
            await add("boot_order", {"pending_boot_string": "boot"})
            return await provision._Run(ctx, hmc, SYSTEM, install)._boot(
                SYSTEM, LPAR, PROFILE
            )

        result = await workflows._run(hmc, _REQUEST, "none", boot, {})
        valid = fault in (None, "unrelated", "distinct_path")
        assert put.call_count == int(valid), result
        if not valid:
            assert result.outcome == "needs_attention"
            assert all(effect.key != "power_on" for effect in result.effects)
        else:
            assert result.effects[-1].identity["job_id"] == "J1"


@pytest.mark.asyncio
@pytest.mark.parametrize("workflow", ["power", "decommission"])
@pytest.mark.parametrize(
    "fault", [None, "sibling", "parent", "duplicate", "unnamed", "foreign"]
)
async def test_workflow_authorization_binding(mock_hmc, monkeypatch, workflow, fault):
    from hmcpctl import api

    ssh = fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    target = PARTITION.replace("not activated", "running")
    sibling = target.replace(LPAR, OTHER).replace("<PartitionID>2", "<PartitionID>3")
    if fault != "duplicate":
        sibling = sibling.replace(">lpar<", ">different<")
    mock_hmc.get(PARTITIONS).respond(200, text=feed(target, sibling))
    detail = target
    if fault == "sibling":
        detail = target.replace(">lpar<", ">different<")
    elif fault == "parent":
        detail = target.replace(SYSTEM, OTHER)
    elif fault == "unnamed":
        detail = target.replace("<PartitionName>lpar</PartitionName>", "")
    mock_hmc.get(PART).respond(200, text=detail)
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)

    def stamp(_config, system, name):
        assert system == "frame"
        foreign = fault in {"sibling", "foreign"} and name == "lpar"
        owner = "foreign" if foreign else "agent"
        return f"[hmcpctl owner:{owner} created:2026-01-01]"

    ssh.side_effect = stamp
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        if workflow == "power":
            result = await api.power_lpar(hmc, **_POWER)
        else:
            try:
                result = await api.decommission_lpar(
                    hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="id"
                )
            except (api.HMCError, ValueError, PermissionError):
                assert fault is not None and not put.called
                assert all(call.args[2] == "lpar" for call in ssh.await_args_list)
                return
        assert put.call_count == int(fault is None)
        assert all(call.args[2] == "lpar" for call in ssh.await_args_list)
        if not fault:
            assert ssh.await_count and result.next_action == "poll_jobs"
        else:
            assert result.record.outcome == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("swap", ["after_preview", "before_delete"])
async def test_teardown_rechecks_identity(mock_hmc, monkeypatch, swap):
    ssh = fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "not activated")
    _empty_inventory(mock_hmc)
    delete = mock_hmc.delete(PART).respond(204)

    def stamp(*_args):
        if swap == "after_preview" and ssh.await_count == 1:
            changed = PARTITION.replace(">lpar<", ">replacement<")
            mock_hmc.get(PARTITIONS).respond(200, text=feed(changed))
            mock_hmc.get(PART).respond(200, text=changed)
        if swap == "before_delete" and ssh.await_count == 4:
            mock_hmc.get(PART).respond(200, text=PARTITION.replace(SYSTEM, OTHER))
        return "[hmcpctl owner:agent created:2026-01-01]"

    ssh.side_effect = stamp
    async with client() as hmc:
        result = await workflows.decommission_lpar(
            hmc, LPAR, request_id="id", system_name_or_uuid=SYSTEM
        )
        assert result.next_action == "operator"
        assert not delete.called
        assert all(call.args[2] == "lpar" for call in ssh.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["parameters", "kind", "guard"])
async def test_installer_job_receipt(mock_hmc, monkeypatch, change):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:

        async def boot(ctx):
            ctx.guard(SYSTEM, LPAR)

            async def profile():
                return {"profile_uuid": PROFILE}

            await ctx.effect(
                "profile", provision.EFFECT_KINDS["profile"], "lpar:" + LPAR, profile
            )
            run = provision._Run(ctx, hmc, SYSTEM, INSTALL)
            await ctx.effect(
                "power_on",
                provision.EFFECT_KINDS["power_on"],
                "lpar:" + LPAR,
                lambda: run._write_power(LPAR, PROFILE),
            )
            pytest.fail("dependent effect reached")

        request = workflows._request(
            hmc,
            "hmc_provision_lpar",
            "id",
            "none",
            **provision.json_value(INSTALL),
            system_name_or_uuid=SYSTEM,
            exclusive_writer_window=True,
        )
        await workflows._run(hmc, request, "none", boot, {})
        calls = len(mock_hmc.calls)
        pending = await workflows.provision_lpar(
            hmc, request_id="id", continuation="lookup"
        )
        assert pending.next_action == "poll_jobs"
        with store.session() as conn:
            if change == "guard":
                conn.execute("UPDATE operations SET partition_uuid = ?", (OTHER,))
            elif change == "kind":
                conn.execute(
                    "UPDATE effects SET kind = 'lpar.restart' WHERE key = 'power_on'"
                )
            else:
                data = {**pending.record.effects[-1].identity, "parameters": {}}
                conn.execute(
                    "UPDATE effects SET identity_json = ? WHERE key = 'power_on'",
                    (json.dumps(data),),
                )
        for mode in ("lookup", "resume", "abandon"):
            with pytest.raises(OperationRefused, match="store_corrupt"):
                await workflows.provision_lpar(
                    hmc,
                    request_id="id",
                    continuation=mode,
                    exclusive_writer_window=True if mode == "resume" else None,
                )
        assert len(mock_hmc.calls) == calls and put.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["conflict", "mismatched", "unrelated"])
async def test_strict_fc_identity(mock_hmc, monkeypatch, fault):
    from hmcpctl import api

    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    detail = vios().replace(
        "</VirtualIOServer>", _peer_fc(fault) + "</VirtualIOServer>"
    )
    mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=detail
    )
    delete = mock_hmc.delete(PART).respond(204)
    async with client() as hmc:
        inspected = await api.inspect_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, include=("resources",)
        )
        handoff = await api.prepare_host_handoff(
            hmc, LPAR, system_name_or_uuid=SYSTEM, action="prepare"
        )
        valid = fault == "unrelated"
        expected = "ok" if valid else "unavailable"
        result = await api.decommission_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="id"
        )
        if not valid:
            assert result.next_action == "operator"
        assert delete.call_count == int(valid)
        assert inspected.resources.storage_source.status == expected
        assert handoff.document.observed.resources.storage_source.status == expected


def _resumed_target(router, monkeypatch, fault):
    fleet(router, monkeypatch)
    target = PARTITION.replace(
        "</LogicalPartition>",
        "<Description>[hmcpctl owner:agent created:2026-01-01]</Description></LogicalPartition>",
    )
    sibling = target.replace(LPAR, OTHER).replace("<PartitionID>2", "<PartitionID>3")
    if fault == "renamed":
        target = target.replace(">lpar<", ">renamed<")
    doc = feed(target, sibling) if fault in {"renamed", "duplicate"} else feed(target)
    router.get(PARTITIONS).respond(200, text=doc)
    if fault == "changed":
        target = target.replace(">lpar<", ">changed<")
    router.get(PART).respond(200, text=target)
    router.get(PART.replace(LPAR, OTHER)).respond(200, text=sibling)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "renamed", "duplicate", "changed"])
async def test_resumed_affinity_target(mock_hmc, monkeypatch, fault):
    from hmcpctl.operations.affinity import ssh

    _resumed_target(mock_hmc, monkeypatch, fault)
    policy = provision.MinimumAffinityPolicy(90, "fail")
    request = dataclasses.replace(
        _PROVISION, name="lpar", minimum_affinity_policy=policy
    )
    write = AsyncMock(return_value="changed")
    monkeypatch.setattr(ssh, "set_minimum_affinity_policy_cli", write)
    network = mock_hmc.put(PART + "/ClientNetworkAdapter").respond(409)
    prior = dataclasses.replace(
        _REQUEST,
        tool="hmc_provision_lpar",
        arguments={
            **provision.json_value(request),
            "_execution_origin": "https://hmc.test",
            "system_name_or_uuid": SYSTEM,
            "exclusive_writer_window": True,
        },
    )

    async def interrupted(ctx):
        async def created():
            return {"lpar_uuid": LPAR, "name": "lpar"}

        async def stamp():
            raise TimeoutError

        ctx.guard(SYSTEM, LPAR)
        await ctx.effect(
            "create", provision.EFFECT_KINDS["create"], "system:" + SYSTEM, created
        )
        await ctx.effect(
            "stamp", provision.EFFECT_KINDS["stamp"], "lpar:" + LPAR, stamp
        )

    engine.submit(prior, interrupted)
    async with client() as hmc:
        result = await workflows.provision_lpar(
            hmc, request_id="id", continuation="resume", exclusive_writer_window=True
        )
        assert result.next_action == "operator"
        if fault:
            write.assert_not_awaited()
            assert not network.called
        else:
            write.assert_awaited_once_with(hmc.config, "frame", "lpar", policy)
            assert network.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "renamed", "duplicate", "changed", "number"])
async def test_dedicated_target(mock_hmc, monkeypatch, fault):
    from hmcpctl.operations.lpar.assignments import DedicatedPcieAssignment
    from hmcpctl.operations.virtualization import pcie

    _resumed_target(mock_hmc, monkeypatch, fault)
    slot = DedicatedPcieAssignment("default_profile", "21010020")
    assignments = provision.LparPcieAssignments(dedicated=(slot,))
    request = dataclasses.replace(_PROVISION, name="lpar", assignments=assignments)
    write = AsyncMock()
    monkeypatch.setattr(pcie, "assign_profile_io_slot", write)
    monkeypatch.setattr(
        pcie,
        "read_sriov_environment",
        AsyncMock(
            return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
        ),
    )
    state = {
        "state": "Not Activated",
        "name": "lpar",
        "lpar_id": "3" if fault == "number" else "2",
    }
    monkeypatch.setattr(pcie, "read_sriov_lpar_state", AsyncMock(return_value=state))
    before = {"lpar_name": "lpar", "name": "saved", "io_slots": "none"}
    after = {**before, "io_slots": "21010020/none/0"}
    monkeypatch.setattr(
        pcie, "read_profile_io_slot_rows", AsyncMock(side_effect=[[before], [after]])
    )
    async with client() as hmc:

        async def assign(ctx):
            ctx.guard(SYSTEM, LPAR)
            run = provision._Run(ctx, hmc, SYSTEM, request)
            await ctx.effect(
                "dedicated",
                provision.EFFECT_KINDS["dedicated"],
                "lpar:" + LPAR,
                lambda: run._write_dedicated("saved"),
            )
            return engine.BodyResult("completed")

        record = await workflows._run(hmc, _REQUEST, "none", assign, {})
        if fault:
            write.assert_not_awaited()
            assert record.outcome == "needs_attention"
        else:
            write.assert_awaited_once_with(
                hmc.config, "frame", "lpar", "saved", slot.drc_index
            )
            assert record.outcome == "completed"


@pytest.mark.asyncio
async def test_create_without_an_identity_keeps_the_facade_error(mock_hmc, monkeypatch):
    created = (SimpleNamespace(lpar=None), None)
    monkeypatch.setattr(
        provision, "_create_and_stamp_lpar", AsyncMock(return_value=created)
    )
    async with client() as hmc:

        async def create(ctx):
            run = provision._Run(ctx, hmc, SYSTEM, _PROVISION)
            await run._write_create(SYSTEM)

        record = await workflows._run(hmc, _REQUEST, "none", create, {})
        assert record.outcome == "needs_attention"
        assert record.warnings == ("HMCError: HTTP status unavailable",)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [None, "renamed", "duplicate", "changed", "unguarded"]
)
async def test_live_assignment_target(mock_hmc, monkeypatch, fault):
    from decimal import Decimal

    from hmcpctl.documents.lpar_io import SriovLogicalPortAssignment
    from hmcpctl.operations.virtualization import pcie

    _resumed_target(mock_hmc, monkeypatch, fault)
    port = SriovLogicalPortAssignment("default_profile", "1", "2", "3", Decimal(2))
    assignments = provision.LparPcieAssignments(sriov=(port,))
    request = dataclasses.replace(_PROVISION, name="lpar", assignments=assignments)
    environment = AsyncMock(return_value=("unsupported", "unknown"))
    monkeypatch.setattr(pcie, "read_sriov_environment", environment)
    async with client() as hmc:

        async def assign(ctx):
            if fault != "unguarded":
                ctx.guard(SYSTEM, LPAR)
            run = provision._Run(ctx, hmc, SYSTEM, request)
            await ctx.effect(
                "assignments",
                provision.EFFECT_KINDS["assignments"],
                "lpar:" + LPAR,
                run._write_assignments,
            )
            pytest.fail("unsupported hardware")

        record = await workflows._run(hmc, _REQUEST, "none", assign, {})
        assert record.outcome == "needs_attention"
        if fault:
            environment.assert_not_awaited()
        else:
            environment.assert_awaited_once_with(hmc.config, "frame")


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_provision_other_system_vios(mock_hmc, monkeypatch, dry_run):
    from hmcpctl import api

    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(FRAME + "/VirtualNetwork").respond(200, text=VLAN_FEED)
    mock_hmc.get("/rest/api/uom/ManagementConsole").respond(200, text=CONSOLE_FEED)
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed())
    mock_hmc.get(GROUPS).respond(200, text=feed(group().replace(SYSTEM, OTHER)))
    create = mock_hmc.put(PARTITIONS).respond(409)
    async with client() as hmc:
        with pytest.raises((api.HMCError, ValueError)):
            await api.provision_lpar(
                hmc,
                dataclasses.replace(_PROVISION, dry_run=dry_run),
                system_name_or_uuid=SYSTEM,
                request_id="test",
                exclusive_writer_window=True,
            )
        assert not create.called and not store.state_dir().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        None,
        "stale",
        "moved",
        "partial",
        "other_vios",
        "wrong_system",
        "no_id",
        "lost",
        "job_success",
        "job_wrong_group",
        "orphan",
        "missing_etag",
        "job_failed",
        "job_missing",
        "job_running",
        "replaced",
        "wrong_mapping",
        "stale_mapping",
        "missing_mapping",
    ],
)
async def test_disk_ownership_and_mapping(mock_hmc, monkeypatch, fault):
    fleet(mock_hmc, monkeypatch)
    create, listings, full = _disk_create_inventory(mock_hmc, fault)
    attach = _mapping_inventory(mock_hmc, fault)
    await _exercise_disk_legs(fault, create, listings, full, attach)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "matching",
        "created",
        "group",
        "vios",
        "system",
        "disk",
        "size",
        "name",
        "missing",
        "no_body",
        "missing_id",
        "duplicate",
        "wrong_link",
        "location",
        "partial",
        "serial",
        "renamed_group",
        "fresh_name",
        "fresh_serial",
    ],
)
async def test_disk_acknowledgement(mock_hmc, monkeypatch, fault):
    fleet(mock_hmc, monkeypatch)
    create, listings, full = _disk_create_inventory(mock_hmc, None)
    attach = _mapping_inventory(mock_hmc, None)
    serial = "<GroupSerialID>serial-one</GroupSerialID>"
    with_serial = full.replace("<GroupName>", serial + "<GroupName>")
    bodies = {
        "group": full.replace(GROUP, OTHER),
        "vios": full.replace(VIOS, OTHER),
        "system": full.replace(SYSTEM, OTHER),
        "disk": full.replace("disk-one", "another"),
        "size": full.replace("<DiskCapacity>2", "<DiskCapacity>3"),
        "name": full.replace("work", "another"),
        "missing": group(),
        "no_body": "",
        "missing_id": full.replace("<UniqueDeviceID>disk-one</UniqueDeviceID>", ""),
        "duplicate": group(("work", "disk-one"), ("work", "disk-two")),
        "wrong_link": full.replace(
            "<content>",
            f'<link rel="SELF" href="{VG.replace(GROUP, OTHER)}"/><content>',
        ),
        "serial": with_serial,
        "renamed_group": full.replace(">group<", ">another<"),
        "fresh_serial": with_serial,
    }
    response = bodies.get(fault, full)
    if fault == "serial":
        mock_hmc.get(VG).respond(
            200,
            text=group().replace(
                "<GroupName>", serial.replace("one", "two") + "<GroupName>"
            ),
            headers={"ETag": "before"},
        )
    if fault in {"fresh_name", "fresh_serial"}:
        changed = (
            full.replace(">group<", ">new<")
            if fault == "fresh_name"
            else with_serial.replace("serial-one", "serial-two")
        )
        listings.mock(
            side_effect=lambda _r: httpx.Response(
                200, text=feed(changed if create.called else group())
            )
        )
    headers = {
        "location": {"Location": VG.replace(GROUP, OTHER)},
        "created": {"Location": VG},
        "partial": {"Content-Range": "bytes 1-100/200"},
    }
    create.respond(
        201 if fault == "created" else 200,
        text=response,
        headers=headers.get(fault, {}),
    )
    valid = fault in ("matching", "created")
    await _exercise_disk_legs(
        None if valid else "conflict", create, listings, full, attach
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job,fault",
    [
        (job, fault)
        for job in (False, True)
        for fault in (
            "valid",
            "sparse",
            "edit_collision",
            "serial_collision",
            "id_collision",
            "old_device",
            "peer_device",
            "missing_device",
            "reordered",
            "peer_changed",
            "new_serial_conflict",
            "unknown_sibling",
        )
    ]
    + [
        (False, "receipt_only"),
        (False, "receipt_alias"),
        (True, "missing_proof"),
        (True, "altered_proof"),
        (True, "malformed_proof"),
    ],
)
async def test_disk_inventory_history(mock_hmc, monkeypatch, job, fault):
    fleet(mock_hmc, monkeypatch)
    create, listings, _ = _disk_create_inventory(mock_hmc, None)
    attach = _mapping_inventory(mock_hmc, None)

    old = ("existing", "old-disk")
    peer = ("other", "peer-disk")
    new = ("work", "disk-one")
    second = ("another", "extra-disk")
    initial = group(old, second) if fault == "reordered" else group(old)
    previous = group(peer).replace(GROUP, OTHER).replace(">group<", ">peer<")
    current = group(second, new, old) if fault == "reordered" else group(new, old)
    sibling = previous
    field = "UniqueDeviceID" if fault == "id_collision" else "GroupSerialID"

    def marked(xml, value):
        tag = f"<{field}>{value}</{field}>"
        return xml.replace("<GroupName>", tag + "<GroupName>")

    if fault in {"serial_collision", "id_collision", "sparse", "new_serial_conflict"}:
        initial = marked(initial, "selected")
    detail = group(second, old) if fault == "reordered" else initial
    if fault == "edit_collision":
        previous = marked(previous, "collision")
        detail = marked(detail, "collision")
    if fault in {"serial_collision", "id_collision"}:
        sibling = marked(sibling, "selected")
    if fault == "new_serial_conflict":
        current = marked(current, "different")
    if fault == "old_device":
        current = group(("work", "old-disk"))
    if fault == "peer_device":
        sibling = sibling.replace("peer-disk", "different")
        current = group(("work", "peer-disk"), old)
    if fault == "missing_device":
        previous = previous.replace("<UniqueDeviceID>peer-disk</UniqueDeviceID>", "")
    if fault == "unknown_sibling":
        previous = previous.replace("VirtualDisks", "NoDisks")
    if fault == "peer_changed":
        sibling = sibling.replace("peer-disk", "different")
    if fault in {"valid", "reordered", "sparse"}:
        previous = marked(previous, "independent")
        sibling = previous
    receipt = current
    if fault == "receipt_only":
        receipt = marked(current, "new-identity")
        sibling = marked(sibling, "new-identity")
    if fault == "receipt_alias":
        previous = marked(previous, "old-identity")
        receipt = marked(current, "old-identity")

    mock_hmc.get(VG).respond(200, text=detail, headers={"ETag": "original"})
    before = feed(initial, previous)
    after = feed(sibling, current) if fault == "reordered" else feed(current, sibling)
    listings.mock(
        side_effect=lambda _r: httpx.Response(
            200, text=after if create.called else before
        )
    )
    if job:
        create.respond(202, text=JOB)
        mock_hmc.get(JOB_URL).respond(200, text=JOB.replace("RUNNING", "COMPLETED_OK"))
    else:
        create.respond(200, text=receipt)

    case = "history_conflict"
    if fault in {"valid", "reordered", "sparse"}:
        case = "job_success" if job else None
    elif fault in {"edit_collision", "missing_device", "unknown_sibling"}:
        case = "before_conflict"
    elif fault.endswith("_proof"):
        case = fault
    await _exercise_disk_legs(
        case, create, listings, group(new, old), attach, peer=previous
    )


def _disk_create_inventory(mock_hmc, fault):
    server = vios().replace(VIOS, OTHER) if fault == "other_vios" else vios()
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(server))
    empty = group()
    full = group(("work", "disk-one"))
    doc = empty
    if fault == "stale":
        doc = full
    if fault == "moved":
        doc = doc.replace(GROUP, OTHER)
    if fault == "partial":
        doc = doc.replace("<VirtualDisks></VirtualDisks>", "")
    if fault == "wrong_system":
        doc = doc.replace(SYSTEM, OTHER)
    if fault == "no_id":
        full = full.replace("<UniqueDeviceID>disk-one</UniqueDeviceID>", "")
    etag = {} if fault == "missing_etag" else {"ETag": "original"}
    mock_hmc.get(VG).respond(200, text=doc, headers=etag)
    create = mock_hmc.post(VG).respond(200, text=full)
    if fault in ("lost", "orphan"):
        create.respond(500)
    if fault and fault.startswith("job_"):
        create.respond(202, text=JOB)
        statuses = {
            "job_success": "COMPLETED_OK",
            "job_wrong_group": "COMPLETED_OK",
            "job_failed": "FAILED",
            "job_running": "RUNNING",
            "job_missing": "MISSING",
        }
        mock_hmc.get(JOB_URL).respond(
            404 if fault == "job_missing" else 200,
            text=JOB.replace("RUNNING", statuses[fault]),
        )

    def listing(_request):
        if not create.called:
            return httpx.Response(200, text=feed(empty))
        current = full
        if fault == "replaced":
            with store.session() as conn:
                if store.ledger_entries(conn, provision.DISK_LEDGER, SYSTEM):
                    current = full.replace("disk-one", "disk-two")
        return httpx.Response(200, text=feed(current))

    listings = mock_hmc.get(GROUPS).mock(side_effect=listing)
    return create, listings, full


def _mapping_inventory(mock_hmc, fault):
    source = vios()
    if fault == "wrong_mapping":
        source = source.replace(SYSTEM, OTHER)
    if fault == "stale_mapping":
        source = source.replace(VIOS, OTHER)
    if fault == "missing_mapping":
        source = source.replace("<VirtualSCSIMappings></VirtualSCSIMappings>", "")
    mapped = vios(MAPPING)
    attach = mock_hmc.post(MAPS).respond(200, text=mapped)
    mock_hmc.get(MAPS).mock(
        side_effect=lambda _r: httpx.Response(
            200, text=mapped if attach.called else source, headers={"ETag": "original"}
        )
    )
    return attach


def _change_disk_receipt(first, op, fault):
    effect = first.effects[-1]
    identity = dict(effect.identity)
    if fault == "job_wrong_group":
        identity["submitted_path"] = VG.replace(GROUP, OTHER)
    elif fault == "missing_proof":
        identity.pop("disk_inventory")
    elif fault == "malformed_proof":
        identity["disk_inventory"]["selected"] = {"GroupSerialID": []}
    else:
        identity["disk_inventory"]["inventory"] = "0" * 64
    identity["receipt_digest"] = workflows._receipt_digest(
        first.operation_id, op.arguments, (SYSTEM, LPAR), effect, identity
    )
    with store.session() as conn:
        conn.execute(
            "UPDATE effects SET identity_json = ? WHERE key = 'disk'",
            (json.dumps(identity),),
        )


def _disk_legs(hmc):
    request = dataclasses.replace(
        _PROVISION,
        name="lpar",
        storage=ProvisionStorage(VIOS, "work", vg_uuid=GROUP, capacity_mib=2048),
    )
    op = dataclasses.replace(_REQUEST, tool="hmc_provision_lpar")
    checks = provision.provision_classifiers(request, lambda *_: nullcontext(hmc))

    async def write(ctx):
        ctx.guard(SYSTEM, LPAR)
        run = provision._Run(ctx, hmc, SYSTEM, request)

        async def confirmed():
            return {"mac": "02:00:00:00:00:01"}

        await ctx.effect(
            "network", provision.EFFECT_KINDS["network"], "lpar:" + LPAR, confirmed
        )
        completed = await run._legs(SYSTEM, LPAR)
        return engine.BodyResult("completed" if completed else "needs_attention")

    return op, write, checks


def _suppress_disk_write(case):
    if case == "settlement_failure":
        with store.session() as conn:
            conn.execute("""
                CREATE TRIGGER suppress_first BEFORE UPDATE ON effects
                WHEN OLD.key='disk' AND OLD.status!='applied' AND NEW.status='applied'
                BEGIN SELECT RAISE(IGNORE); END
            """)
    if case == "write_failure":
        with store.session() as conn:
            conn.execute("""
                CREATE TRIGGER suppress_update BEFORE UPDATE ON effects
                WHEN OLD.key='disk' AND OLD.status='applied'
                BEGIN SELECT RAISE(IGNORE); END
            """)


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [False, True])
@pytest.mark.parametrize("field", ["GroupSerialID", "UniqueDeviceID"])
@pytest.mark.parametrize(
    "case",
    [
        "before_mapping",
        "readback",
        "sparse",
        "matches",
        "late",
        "write_failure",
        "settlement_failure",
        "both",
        "changed_record",
    ],
)
async def test_accumulated_disk_evidence(mock_hmc, monkeypatch, job, field, case):
    fleet(mock_hmc, monkeypatch)
    create, listings, full = _disk_create_inventory(
        mock_hmc, "job_success" if job else None
    )
    attach = _mapping_inventory(mock_hmc, None)
    sequence = {
        "before_mapping": ["A", "B"],
        "readback": [None, "A", "B"],
        "sparse": ["A", None, None],
        "matches": ["A", "A", "A"],
        "late": [None, None, "A"],
        "write_failure": [None, "A"],
        "settlement_failure": ["A", "A"],
        "both": ["A", "second", None],
        "changed_record": [None, "A"],
    }[case]
    if job:
        sequence.insert(0, None)
    observed = iter(sequence)

    def listing(_request):
        if not create.called:
            return httpx.Response(200, text=feed(group()))
        value = next(observed, sequence[-1])
        if value and case == "changed_record":
            with store.session() as conn:
                conn.execute("UPDATE effects SET target='vios:other' WHERE key='disk'")
        other = "GroupSerialID" if field == "UniqueDeviceID" else "UniqueDeviceID"
        key = other if value == "second" else field
        tag = f"<{key}>{value}</{key}>" if value else ""
        return httpx.Response(
            200, text=feed(full.replace("<GroupName>", tag + "<GroupName>"))
        )

    listings.mock(side_effect=listing)
    _suppress_disk_write(case)
    async with client() as hmc:
        op, write, checks = _disk_legs(hmc)

        async def resume(prior):
            request = dataclasses.replace(op, original_operation_id=prior.operation_id)
            return await workflows._run(hmc, request, "resume", write, checks)

        async def run():
            first = await workflows._run(hmc, op, "none", write, checks)
            return await resume(first) if job else first

        if case in {"write_failure", "changed_record", "settlement_failure"}:
            with pytest.raises(OperationRefused, match="store_corrupt"):
                await run()
            assert not attach.called and create.call_count == 1
            if case == "settlement_failure":
                with store.session() as conn:
                    assert not store.ledger_entries(conn, provision.DISK_LEDGER, SYSTEM)
            return

        result = await run()
        if case in {"before_mapping", "readback"}:
            assert result.outcome == "needs_attention"
            result = await resume(result)
            assert result.outcome == "needs_attention"
        else:
            assert result.outcome == "completed"
        assert create.call_count == 1
        assert attach.call_count == int(case != "before_mapping")
        disk = next(
            effect for effect in engine.lookup(op).effects if effect.key == "disk"
        )
        assert disk.status == "applied" and disk.identity["device_id"] == "disk-one"
        expected = {"GroupSerialID", "UniqueDeviceID"} if case == "both" else {field}
        assert set(disk.identity["disk_inventory"]["selected"]) == expected
        if job:
            assert disk.identity["job_id"] == "J1"
            assert disk.identity["job_href"].endswith(JOB_URL)
            assert disk.identity["job_success"] is True


async def _exercise_disk_legs(fault, create, listings, full, attach, peer=""):
    async with client() as hmc:
        op, write, checks = _disk_legs(hmc)
        first = await workflows._run(hmc, op, "none", write, checks)
        if fault == "conflict":
            assert first.outcome == "needs_attention"
            assert (
                first.effects[-1].key == "disk"
                and first.effects[-1].status == "uncertain"
            )
        if not create.called or fault == "conflict":
            listings.respond(200, text=feed(full))
        if fault in {
            "job_wrong_group",
            "missing_proof",
            "altered_proof",
            "malformed_proof",
        }:
            _change_disk_receipt(first, op, fault)
        if fault == "orphan":
            with store.session() as conn:
                conn.execute(
                    "UPDATE effects SET status = 'intended', identity_json = NULL WHERE key = 'disk'"
                )
        if first.state != "terminal":
            resumed = dataclasses.replace(op, original_operation_id=first.operation_id)
            second = await workflows._run(hmc, resumed, "resume", write, checks)
            if fault in {
                "conflict",
                "before_conflict",
                "history_conflict",
                "missing_proof",
                "altered_proof",
                "malformed_proof",
            }:
                assert second.outcome == "needs_attention"
                listings.respond(200, text=feed(full, peer))
                assert (
                    await workflows._run(hmc, resumed, "resume", write, checks)
                ).outcome == "needs_attention"
        with store.session() as conn:
            ledger = store.ledger_entries(conn, provision.DISK_LEDGER, SYSTEM)
        assert create.call_count == int(
            fault
            not in {
                "stale",
                "moved",
                "partial",
                "other_vios",
                "wrong_system",
                "missing_etag",
                "before_conflict",
            }
        )
        assert attach.call_count == int(fault in (None, "job_success"))
        assert bool(ledger) == (
            fault
            in (
                None,
                "job_success",
                "replaced",
                "wrong_mapping",
                "stale_mapping",
                "missing_mapping",
            )
        )
        if attach.called:
            assert create.calls[0].request.headers["If-Match"] == "original"
            assert attach.calls[0].request.headers["If-Match"] == "original"
            assert PARTITIONS + "/" + LPAR in attach.calls[0].request.content.decode()
            assert engine.lookup(op).outcome == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("physical", [True, False])
@pytest.mark.parametrize("fault", [None, "parent", "missing", "wrong_target"])
async def test_existing_storage_scope(mock_hmc, monkeypatch, physical, fault):
    fleet(mock_hmc, monkeypatch)
    kind = "PhysicalVolume" if physical else "VirtualDisk"
    server = vios().replace(SYSTEM, OTHER) if fault == "parent" else vios()
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(server))
    name = "other" if fault == "missing" else "work"
    groups = group((name, "disk-one"))
    mock_hmc.get(GROUPS).respond(200, text=feed(groups))
    media = (
        f"<PhysicalVolumes><PhysicalVolume><VolumeName>{name}</VolumeName>"
        "<UniqueDeviceID>disk-one</UniqueDeviceID></PhysicalVolume></PhysicalVolumes>"
    )
    mock_hmc.get(MAPS).respond(200, text=vios(), headers={"ETag": "mapping"})
    mock_hmc.get(VIOS_PATH).respond(
        200, text=vios().replace("</VirtualIOServer>", media + "</VirtualIOServer>")
    )
    post = mock_hmc.post(MAPS).respond(202, text=JOB)
    request = dataclasses.replace(
        _PROVISION, name="lpar", storage=ProvisionStorage(VIOS, "work", kind=kind)
    )
    async with client() as hmc:

        async def map_disk(ctx):
            ctx.guard(SYSTEM, LPAR)
            run = provision._Run(ctx, hmc, SYSTEM, request)
            selected = OTHER if fault == "wrong_target" else LPAR
            await run._leg(
                "storage", "lpar:" + selected, lambda: run._write_storage(selected)
            )
            return engine.BodyResult("needs_attention")

        result = await workflows._run(hmc, _REQUEST, "none", map_disk, {})
        assert post.call_count == int(fault is None)
        if fault is None:
            assert result.effects[0].identity["job_id"] == "J1"
            assert kind in post.calls[0].request.content.decode()


async def _done(ctx):
    return engine.BodyResult("completed")


def test_lookup_missing():
    root = store.state_dir()
    with pytest.raises(OperationRefused, match="invalid_request_id"):
        engine.lookup(dataclasses.replace(_REQUEST, request_id="?"))
    with pytest.raises(OperationRefused, match="store_lost"):
        engine.lookup(_REQUEST)
    assert not root.exists()
    root.mkdir(mode=0o700, parents=True)
    (root / store.SENTINEL_NAME).touch(mode=0o600)
    with pytest.raises(OperationRefused, match="store_lost"):
        engine.lookup(_REQUEST)
    assert not (root / store.DB_NAME).exists()


@pytest.mark.parametrize("fault", ["sentinel", "schema", "corrupt", "missing"])
def test_lookup_unusable(fault):
    with store.session() as conn:
        if fault == "schema":
            conn.execute("UPDATE meta SET value='1' WHERE key='schema_version'")
    root = store.state_dir()
    db = root / store.DB_NAME
    sentinel = root / store.SENTINEL_NAME
    if fault == "sentinel":
        sentinel.write_text("wrong")
    if fault == "corrupt":
        db.write_bytes(b"invalid sqlite database")
    if fault == "missing":
        sentinel.rename(root / "saved")
    before = db.read_bytes()
    with pytest.raises(OperationRefused, match="store_corrupt"):
        engine.lookup(_REQUEST)
    assert db.read_bytes() == before
    assert not (root / store.LOCK_NAME).exists()


def test_lookup_binding_and_pruned():
    record = engine.submit(_REQUEST, _done)
    assert engine.lookup(_REQUEST) == record
    for changed, reason in [
        ({"host": "other"}, "connection_mismatch"),
        ({"connection": "other"}, "connection_mismatch"),
        ({"tool": "other"}, "request_conflict"),
        ({"agent_id": "other"}, "not_found"),
    ]:
        with pytest.raises(OperationRefused, match=reason):
            engine.lookup(dataclasses.replace(_REQUEST, **changed))
    with store.session() as conn:
        conn.execute("DELETE FROM operations")
    with pytest.raises(OperationRefused, match="not_found"):
        engine.lookup(_REQUEST)


async def _inline(body, original=None, continuation="none", classifiers=None):
    return await engine.run_inline(
        _REQUEST,
        body,
        classifiers=classifiers or {},
        continuation=continuation,
        admission=engine.Admission(original),
    )


@pytest.mark.asyncio
async def test_inline_cancel_and_exclusion():
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    async def body(ctx):
        await ctx.effect("key", "write", "target", blocked)
        pytest.fail("unreachable")

    caller = asyncio.create_task(_inline(body))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        record = engine.lookup(_REQUEST)
        assert record.state == "running"
        assert engine.submit(_REQUEST, _done, wait_seconds=0) == record
        with pytest.raises(OperationRefused, match="running"):
            await _inline(body, record.operation_id, "resume")
    finally:
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
    stopped = engine.lookup(_REQUEST)
    assert stopped.state == "interrupted"
    assert stopped.effects[0].status == "uncertain"
    assert (
        await _inline(_done, stopped.operation_id, "abandon")
    ).outcome == "abandoned"


@pytest.mark.parametrize("failure", ["set_state", "record_outcome"])
@pytest.mark.asyncio
async def test_inline_store_failure(monkeypatch, failure):
    calls = []

    async def write():
        calls.append(True)
        return {}

    async def body(ctx):
        await ctx.effect("key", "write", "target", write)
        return engine.BodyResult("completed")

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(store, failure, unavailable)
        with pytest.raises(OperationRefused, match="store_unreadable"):
            await _inline(body)
    record = engine.lookup(_REQUEST)
    assert record.state == "running"
    result = await _inline(body, record.operation_id, "resume")
    assert result.outcome == (
        "completed" if failure == "set_state" else "needs_attention"
    )
    assert calls == [True]


@pytest.mark.asyncio
async def test_inline_defect():
    async def broken(ctx):
        raise RuntimeError("defect")

    with pytest.raises(RuntimeError, match="defect"):
        await _inline(broken)


_POWER = {
    "lpar_name_or_uuid": LPAR,
    "system_name_or_uuid": SYSTEM,
    "request_id": "power",
    "action": "restart",
    "mode": "immediate",
}
_PROVISION = ProvisionRequest(
    name="new",
    adapters=ProvisionAdapters(100),
    storage=ProvisionStorage(VIOS, "root", vg_uuid=GROUP, capacity_mib=1024),
    resources=LparResources(min_memory=256, desired_memory=512, max_memory=1024),
)


def _state(router, state):
    entry = PARTITION.replace("not activated", state)
    router.get(PARTITIONS).respond(200, text=feed(entry))
    router.get(PART).respond(200, text=entry)
    router.get(PART + "/quick/PartitionState").respond(200, text=state)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["RUNNING", "COMPLETED_OK", "FAILED", None])
async def test_power_restart(mock_hmc, monkeypatch, status):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    poll = mock_hmc.get(JOB_URL).respond(
        200 if status else 404, text=JOB.replace("RUNNING", status) if status else ""
    )
    async with client() as hmc:
        first = await workflows.power_lpar(hmc, **_POWER)
        assert first.next_action == "poll_jobs"
        assert first.pending_jobs[0].job_href == JOB_URL
        assert await workflows.power_lpar(hmc, **_POWER) == first
        assert not poll.called
    store.release_execution_locks()
    async with client() as hmc:
        args = {"request_id": "power"}
        assert await workflows.power_lpar(hmc, **args, continuation="lookup") == first
        with pytest.raises(OperationRefused, match="request_conflict"):
            await workflows.power_lpar(
                hmc, **args, action="stop", continuation="resume"
            )
        assert not poll.called
        result = await workflows.power_lpar(hmc, **args, continuation="resume")
        assert result.next_action == {
            "RUNNING": "poll_jobs",
            "COMPLETED_OK": "complete",
        }.get(status, "operator")
        assert result.pending_jobs == (
            () if status == "COMPLETED_OK" else first.pending_jobs
        )
        assert await workflows.power_lpar(hmc, **args, continuation="lookup") == result
        assert put.call_count == 1
        assert poll.call_count == (1 if status else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "echo",
    [
        f"<TargetUuid>{OTHER}</TargetUuid>",
        f"<ManagedSystemUUID>{OTHER}</ManagedSystemUUID>",
        "<RequestedOperation><OperationName>PowerOn</OperationName></RequestedOperation>",
        (
            "<JobParameters><JobParameter><ParameterName>restart</ParameterName>"
            "<ParameterValue>false</ParameterValue></JobParameter></JobParameters>"
        ),
        f'<RequestURL href="{PART}/do/PowerOn"/>',
    ],
)
async def test_resume_job_binding(mock_hmc, monkeypatch, echo):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    observed = JOB.replace("RUNNING", "COMPLETED_OK").replace(
        "</JobResponse>", echo + "</JobResponse>"
    )
    mock_hmc.get(JOB_URL).respond(200, text=observed)
    async with client() as hmc:
        first = await workflows.power_lpar(hmc, **_POWER)
    async with client() as hmc:
        second = await workflows.power_lpar(
            hmc, request_id="power", continuation="resume"
        )
        assert second.next_action == "operator" and put.call_count == 1
        assert second.pending_jobs == first.pending_jobs
        assert (
            await workflows.power_lpar(hmc, request_id="power", continuation="lookup")
            == second
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("matching", [False, True])
async def test_grouped_job_projection_survives_restart(mock_hmc, matching):
    def job(group):
        return JOB.replace(
            "</JobResponse>",
            f'<RequestURL href="{VIOS_PATH}?group={group}"/></JobResponse>',
        )

    original = job("ViosSCSIMapping")
    write = mock_hmc.post(MAPS).respond(202, text=original)
    observed = original if matching else job("ViosFCMapping")
    mock_hmc.get(JOB_URL).respond(200, text=observed)
    async with client() as hmc:

        async def body(ctx):
            ctx.guard(SYSTEM, LPAR)

            async def detach():
                await hmc._request("POST", MAPS, content=b"<VirtualIOServer/>")
                pytest.fail("resumed before checking job")

            await ctx.effect(
                "unmap.test",
                "vios.storage_unmap",
                f"vios:{VIOS}/mapping:vhost0/vtscsi0",
                detach,
            )

        first = await workflows._run(hmc, _REQUEST, "none", body, {})
        assert first.effects[0].identity["job_id"] == "J1"
    async with client() as other:
        checks = teardown.decommission_classifiers(lambda *_: nullcontext(other))
        resumed = await workflows._run(
            other,
            dataclasses.replace(_REQUEST, original_operation_id=first.operation_id),
            "resume",
            _done,
            checks,
        )
        assert resumed.effects[0].identity["next_action"] == (
            "poll_jobs" if matching else "operator"
        )
        assert write.call_count == 1


@pytest.mark.asyncio
async def test_power_unidentified(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202)
    async with client() as hmc:
        first = await workflows.power_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="start", action="start"
        )
        assert first.next_action == "operator" and not first.pending_jobs
        _state(mock_hmc, "not activated")
        retry = await workflows.power_lpar(
            hmc, request_id="start", continuation="resume"
        )
        assert retry.next_action == "operator" and put.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["create", "network", "disk", "storage", "upload"])
async def test_provision_absence(mock_hmc, monkeypatch, key):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(PART + "/ClientNetworkAdapter").respond(204)
    mock_hmc.get(GROUPS).respond(200, text=feed(group()))
    mock_hmc.get(MAPS).respond(200, text=feed(vios()))
    request = dataclasses.replace(
        _REQUEST,
        tool="hmc_provision_lpar",
        arguments={
            **provision.json_value(_PROVISION),
            "_execution_origin": "https://hmc.test",
            "system_name_or_uuid": SYSTEM,
            "exclusive_writer_window": True,
        },
    )

    async def crash(ctx):
        async def lost():
            raise TimeoutError

        target = {
            "create": "system:" + SYSTEM,
            "disk": "vios:" + VIOS,
            "upload": "vios:" + VIOS,
        }.get(key, "lpar:" + LPAR)
        await ctx.effect(key, provision.EFFECT_KINDS[key], target, lost)

    record = engine.submit(request, crash)
    async with client() as hmc:
        with pytest.raises(ValueError, match="exclusive_writer_window"):
            await workflows.provision_lpar(hmc, request_id="id", continuation="resume")
        resumed = await workflows.provision_lpar(
            hmc, request_id="id", continuation="resume", exclusive_writer_window=True
        )
        assert resumed.record.operation_id == record.operation_id
        assert (
            resumed.record.effects[0].status == "uncertain"
            and resumed.next_action == "operator"
        )
        assert (
            await workflows.provision_lpar(hmc, request_id="id", continuation="abandon")
        ).record.outcome == "abandoned"


def _installer_request():
    media = INSTALL.install.media
    producer = {
        **media.producer_result,
        "iso_sha256": iso.TEST_SHA256,
        "iso_size": len(iso.TEST_CONTENT),
    }
    prepared = dataclasses.replace(media, url=iso.ISO_URL, producer_result=producer)
    return dataclasses.replace(
        INSTALL,
        name="lpar",
        storage=ProvisionStorage(VIOS, "work", vg_uuid=GROUP, capacity_mib=2048),
        install=dataclasses.replace(INSTALL.install, media=prepared),
    )


async def _upload_only(hmc, router, install, visible):
    op = workflows._request(
        hmc,
        "hmc_provision_lpar",
        "id",
        "none",
        **provision.json_value(install),
        system_name_or_uuid=SYSTEM,
        exclusive_writer_window=True,
    )
    router.get(GROUPS).respond(200, text=feed(group()))
    proof = _disk_snapshot(await hmc.list_volume_groups(VIOS), GROUP)

    async def upload(ctx):
        ctx.guard(SYSTEM, LPAR)

        async def add(key, identity, target="lpar:" + LPAR):
            async def applied():
                return identity

            await ctx.effect(key, provision.EFFECT_KINDS[key], target, applied)

        name = provision.media_name_for(ctx.operation_id)

        def inventory(request):
            doc = repository(name) if visible() else repository()
            doc = doc.replace("keep", "work").replace("disk-2", "disk-one")
            return httpx.Response(
                200, text=feed(doc) if request.url.path == GROUPS else doc
            )

        router.get(GROUPS).mock(side_effect=inventory)
        router.get(VG).mock(side_effect=inventory)

        await add("create", {"lpar_uuid": LPAR, "name": "lpar"}, "system:" + SYSTEM)
        await add("stamp", {"owner": "agent"})
        await add("network", {"mac": install.adapters.mac, "adapter_uuid": OTHER})
        await add(
            "disk",
            {
                "disk_name": "work",
                "device_id": "disk-one",
                "disk_inventory": proof,
                "vios_uuid": VIOS,
                "vg_uuid": GROUP,
            },
            "vios:" + VIOS,
        )
        await add("storage", {"storage_name": "work", "vios_uuid": VIOS})
        run = provision._Run(ctx, hmc, SYSTEM, install)
        binding = provision.bind_prepared(install.install, install.adapters.mac)
        await ctx.effect(
            "upload",
            provision.EFFECT_KINDS["upload"],
            "vios:" + VIOS,
            lambda: run._write_upload(binding, name, SYSTEM),
        )
        return engine.BodyResult("needs_attention")

    checks = provision.provision_classifiers(install, lambda *_: nullcontext(hmc))
    return await workflows._run(hmc, op, "none", upload, checks)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["collision", "lost", "settled"])
async def test_same_name_upload_recovery(mock_hmc, monkeypatch, outcome):
    from hmcpctl import api

    fleet(mock_hmc, monkeypatch)
    _installer_adapter(mock_hmc)
    owned = PARTITION.replace(
        "</LogicalPartition>",
        "<Description>[hmcpctl owner:agent created:2026-01-01]</Description></LogicalPartition>",
    )
    mock_hmc.get(PARTITIONS).respond(200, text=feed(owned))
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    mock_hmc.get(MAPS).respond(200, text=vios(MAPPING), headers={"ETag": "one"})
    mount = mock_hmc.post(MAPS).respond(500)
    boot = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    download = mock_hmc.get(iso.ISO_URL).respond(200, content=iso.TEST_CONTENT)
    create = mock_hmc.put(iso.FILE_PATH).respond(200, text=iso.FILE_RESPONSE)
    contents = mock_hmc.put(iso.CONTENTS_PATH)
    if outcome == "lost":
        contents.mock(side_effect=httpx.ReadTimeout("lost transfer response"))
    else:
        contents.respond(204)
    mock_hmc.delete(iso.DELETE_PATH).respond(204)
    config = api.HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "agent_id": "agent",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- mocked HMC
            "verify_ssl": True,
            "iso_url_allowlist": iso.ISO_HOST,
        }
    )
    async with api.HMCClient(config) as hmc:

        def visible():
            return outcome == "collision" or contents.called

        attempt = _upload_only(hmc, mock_hmc, _installer_request(), visible)
        if outcome == "collision":
            with pytest.raises(FileExistsError):
                await attempt
        else:
            await attempt
    assert visible()
    async with api.HMCClient(config) as restarted:
        old = await workflows.provision_lpar(
            restarted, request_id="id", continuation="lookup"
        )
        status = "applied" if outcome == "settled" else "uncertain"
        assert old.record.effects[-1].status == status
        media = await restarted.list_optical_media(VIOS, GROUP)
        assert [m["MediaName"] for m in media] == [
            provision.media_name_for(old.record.operation_id)
        ]
        resume = {
            "request_id": "id",
            "continuation": "resume",
            "exclusive_writer_window": True,
        }
        result = await api.provision_lpar(restarted, **resume)
        if outcome != "settled":
            assert result.next_action == "operator"
            result = await api.provision_lpar(restarted, **resume)
        assert result.next_action == "operator"
        effects = {e.key: e for e in result.record.effects}
        assert effects["upload"].status == status
        assert ("mount" in effects) == (outcome == "settled")
        assert mount.call_count == int(outcome == "settled")
        assert not boot.called
        assert (
            download.call_count
            == create.call_count
            == contents.call_count
            == int(outcome != "collision")
        )
        with store.session() as conn:
            entries = store.ledger_entries(conn, provision.MEDIA_LEDGER, SYSTEM)
        assert bool(entries) == (outcome == "settled")


def _empty_inventory(router, part=PART):
    for kind in (
        "ClientNetworkAdapter",
        "VirtualSCSIClientAdapter",
        "VirtualFibreChannelClientAdapter",
        "VirtualNICDedicated",
    ):
        router.get(part + "/" + kind).respond(204)
    router.get(FRAME + "/VirtualIOServer").respond(200, text=feed())


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup", ["retain", "delete_owned"])
async def test_cancelled_inventory_keeps_preflight_target(
    mock_hmc, monkeypatch, cleanup
):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    path = PART + "/ClientNetworkAdapter"

    def cancel(_request):
        raise asyncio.CancelledError

    reads = mock_hmc.get(path).mock(side_effect=[httpx.Response(204), cancel])
    args = {
        "system_name_or_uuid": SYSTEM,
        "storage_cleanup": cleanup,
        "exclusive_writer_window": True,
    }
    async with client() as hmc:
        with pytest.raises(asyncio.CancelledError):
            await workflows.decommission_lpar(hmc, "lpar", request_id="id", **args)
        interrupted = await workflows.decommission_lpar(
            hmc, request_id="id", continuation="lookup"
        )
        assert interrupted.record.state == "interrupted"
        assert interrupted.record.partition_uuid == LPAR
        reads.respond(204)
        with pytest.raises(OperationRefused, match="partition_busy"):
            await workflows.decommission_lpar(hmc, "lpar", request_id="other", **args)
        replacement = PARTITION.replace(LPAR, OTHER)
        mock_hmc.get(PARTITIONS).respond(200, text=feed(replacement))
        other = PART.replace(LPAR, OTHER)
        mock_hmc.get(other).respond(200, text=replacement)
        for kind in (
            "ClientNetworkAdapter",
            "VirtualSCSIClientAdapter",
            "VirtualFibreChannelClientAdapter",
            "VirtualNICDedicated",
        ):
            mock_hmc.get(other + "/" + kind).respond(204)
        mock_hmc.get(other + "/quick/PartitionState").respond(200, text="not activated")
        delete = mock_hmc.delete(other).respond(204)
        resumed = await workflows.decommission_lpar(
            hmc, request_id="id", continuation="resume", exclusive_writer_window=True
        )
        assert resumed.record.partition_uuid == LPAR
        assert resumed.next_action == "operator" and not delete.called


@pytest.mark.asyncio
async def test_mixed_case_teardown_receipt(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    uuid = "AbCDE222-2222-4222-8222-222222222222"
    path = PART.replace(LPAR, uuid)
    document = PARTITION.replace(LPAR, uuid).replace("not activated", "running")
    mock_hmc.get(PARTITIONS).respond(200, text=feed(document))
    for part in (path, path.replace(uuid, uuid.lower())):
        _empty_inventory(mock_hmc, part)
        mock_hmc.get(part).respond(200, text=document)
        mock_hmc.get(part + "/quick/PartitionState").respond(200, text="running")
    submitted = path + "/do/PowerOff"
    put = mock_hmc.put(submitted).respond(202, text=JOB)
    mock_hmc.get(JOB_URL).respond(200, text=JOB)
    args = {
        "lpar_name_or_uuid": uuid,
        "system_name_or_uuid": SYSTEM,
        "request_id": "id",
    }
    async with client() as hmc:

        async def advance(mode):
            return await workflows.decommission_lpar(
                hmc, request_id="id", continuation=mode
            )

        first = await workflows.decommission_lpar(hmc, **args)
        assert first.next_action == "poll_jobs"
        assert first.record.partition_uuid == uuid.lower()
        assert await advance("lookup") == first
        assert await workflows.decommission_lpar(hmc, **args) == first
        pending = await advance("resume")
        assert pending.next_action == "poll_jobs"
        effect = next(row for row in pending.record.effects if row.key == "power_off")
        identity = effect.identity
        assert identity["submitted_path"] == submitted

        def replace(data):
            with store.session() as conn:
                conn.execute(
                    "UPDATE effects SET identity_json = ? WHERE key = 'power_off'",
                    (json.dumps(data),),
                )

        with store.session() as conn:
            request = conn.execute("SELECT request_json FROM operations").fetchone()[0]
        for wrong, new in (
            (uuid, OTHER),
            ("PowerOff", "poweroff"),
            (uuid, uuid.lower()),
        ):
            changed = {**identity, "submitted_path": submitted.replace(wrong, new)}
            if new != uuid.lower():
                # An intact digest cannot authorize a different action or partition.
                changed["receipt_digest"] = workflows._receipt_digest(
                    pending.record.operation_id,
                    json.loads(request)["arguments"],
                    (pending.record.system_uuid, pending.record.partition_uuid),
                    effect,
                    changed,
                )
            replace(changed)
            for mode in ("lookup", "resume", "abandon"):
                with pytest.raises(OperationRefused, match="store_corrupt"):
                    await advance(mode)
        replace(identity)
        await advance("abandon")
        assert put.call_count == 1


@pytest.mark.asyncio
async def test_decommission_power_barrier(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    delete = mock_hmc.delete(PART).respond(204)
    args = {
        "lpar_name_or_uuid": LPAR,
        "system_name_or_uuid": SYSTEM,
        "request_id": "teardown",
    }
    async with client() as hmc:
        preview = await workflows.decommission_lpar(hmc, **args, dry_run=True)
        assert preview.record is None and preview.result.blast_radius.lpar_uuid == LPAR
        assert not put.called
        pending = await workflows.decommission_lpar(hmc, **args)
        assert pending.next_action == "poll_jobs" and not delete.called
        _state(mock_hmc, "not activated")
        mock_hmc.get(JOB_URL).respond(200, text=JOB.replace("RUNNING", "COMPLETED_OK"))
        stopped = await workflows.decommission_lpar(
            hmc, request_id="teardown", continuation="resume"
        )
        assert not stopped.result.resource_deleted and stopped.next_action == "operator"
        mock_hmc.get(PARTITIONS).respond(200, text=feed())
        again = await workflows.decommission_lpar(
            hmc, request_id="teardown", continuation="resume"
        )
        assert again.next_action == "operator"
        mock_hmc.get(PART).respond(404)
        done = await workflows.decommission_lpar(
            hmc, request_id="teardown", continuation="resume"
        )
        assert done.result.resource_deleted and done.next_action == "complete"
        assert put.call_count == delete.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["disk", "storage"])
@pytest.mark.parametrize("valid", [True, False, "wrong_kind"])
async def test_provision_storage_proof(mock_hmc, monkeypatch, key, valid):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    storage = dataclasses.replace(_PROVISION.storage, storage_name="work")
    if key == "storage":
        storage = dataclasses.replace(storage, capacity_mib=None)
    request = dataclasses.replace(_PROVISION, storage=storage)
    groups = group(("work", "disk-one"))
    if valid or key == "storage":
        groups = groups.replace("<DiskCapacity>2", "<DiskCapacity>1")
    mock_hmc.get(GROUPS).respond(200, text=feed(groups))
    mock_hmc.get(MAPS).respond(
        200, text=vios(MAPPING if valid else MAPPING.replace(GROUP, OTHER))
    )

    async def lost(ctx):
        ctx.guard(SYSTEM, LPAR)

        async def submitted():
            raise TimeoutError

        target = "vios:" + VIOS if key == "disk" else "lpar:" + LPAR
        if valid == "wrong_kind":
            target = "system:" + target.partition(":")[2]
        await ctx.effect(key, provision.EFFECT_KINDS[key], target, submitted)

    prior = engine.submit(_REQUEST, lost)
    async with client() as hmc:
        checks = provision.provision_classifiers(request, lambda *_: nullcontext(hmc))
        resumed = await workflows._run(
            hmc,
            dataclasses.replace(_REQUEST, original_operation_id=prior.operation_id),
            "resume",
            _done,
            checks,
        )
        assert (resumed.outcome, resumed.effects[0].status) == (
            ("completed", "applied")
            if valid is True and key == "storage"
            else ("needs_attention", "uncertain")
        )


@pytest.mark.asyncio
async def test_wrong_creation_target(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(FRAME + "/VirtualNetwork").respond(200, text=VLAN_FEED)
    mock_hmc.get("/rest/api/uom/ManagementConsole").respond(200, text=CONSOLE_FEED)
    mock_hmc.get(GROUPS).respond(200, text=feed(group()))
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    submitted = mock_hmc.put(PARTITIONS).respond(201, text=PARTITION)
    stamp = AsyncMock(return_value=None)
    monkeypatch.setattr("hmcpctl.operations.lpar.ownership.stamp_lpar_ownership", stamp)
    async with client() as hmc:
        result = await workflows.provision_lpar(
            hmc,
            _PROVISION,
            request_id="create",
            system_name_or_uuid=SYSTEM,
            exclusive_writer_window=True,
        )
        assert submitted.call_count == 1
        stamp.assert_not_awaited()
        assert result.next_action == "operator" and result.record.partition_uuid is None
        assert [e.status for e in result.record.effects] == ["uncertain"]
        retry = await workflows.provision_lpar(
            hmc,
            request_id="create",
            continuation="resume",
            exclusive_writer_window=True,
        )
        assert retry.next_action == "operator" and submitted.call_count == 1


@pytest.mark.asyncio
async def test_provision_preview(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(FRAME + "/VirtualNetwork").respond(200, text=VLAN_FEED)
    mock_hmc.get("/rest/api/uom/ManagementConsole").respond(200, text=CONSOLE_FEED)
    mock_hmc.get(GROUPS).respond(200, text=feed(group()))
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    request = dataclasses.replace(_PROVISION, dry_run=True)
    args = {"request_id": "new", "system_name_or_uuid": SYSTEM}
    async with client() as hmc:
        with pytest.raises(ValueError, match="physical_io"):
            await workflows.provision_lpar(
                hmc,
                dataclasses.replace(
                    request, physical_io=LparPhysicalIO(lpar_io_pool_ids=("1",))
                ),
                **args,
                expected_plan_digest="other",
            )
        with pytest.raises(ValueError, match="dry_run"):
            await workflows.provision_lpar(hmc, request, **args, continuation="resume")
        preview = await workflows.provision_lpar(hmc, request, **args)
        assert (
            preview.next_action == "complete"
            and preview.record is None
            and preview.result.dry_run
        )
        assert not store.state_dir().exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failure", "cancelled", "prior_power"])
async def test_boot_baseline_recovery(mock_hmc, monkeypatch, fault):
    reads = AsyncMock(
        side_effect=[
            asyncio.CancelledError()
            if fault == "cancelled"
            else ValueError("lost baseline"),
            [],
        ]
    )
    monkeypatch.setattr(provision, "list_lpar_refcodes", reads)
    path = PART + "/do/PowerOn"
    put = mock_hmc.put(path).respond(202, text=JOB)
    async with client() as hmc:
        checks = provision.provision_classifiers(INSTALL, lambda *_: nullcontext(hmc))

        async def boot(ctx):
            ctx.guard(SYSTEM, LPAR)
            run = provision._Run(ctx, hmc, SYSTEM, INSTALL)

            async def power():
                await hmc.submit_job(path, "<JobRequest/>")
                pytest.fail("power job not yielded")

            async def recorded():
                return {"job_id": "prior"}

            key = "refcode_baseline"
            target = "lpar:" + LPAR
            if fault == "prior_power":
                await ctx.effect(
                    "power_on", provision.EFFECT_KINDS["power_on"], target, recorded
                )
            try:
                await ctx.effect(
                    key,
                    provision.EFFECT_KINDS[key],
                    target,
                    lambda: run._write_baseline("frame", "lpar"),
                )
            except engine.EffectNotApplied:
                return engine.BodyResult("needs_attention")
            await ctx.effect(
                "power_on", provision.EFFECT_KINDS["power_on"], target, power
            )
            pytest.fail("unexpected progress")

        if fault == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await workflows._run(hmc, _REQUEST, "none", boot, checks)
        else:
            await workflows._run(hmc, _REQUEST, "none", boot, checks)
        prior = engine.lookup(_REQUEST)
        resumed = await workflows._run(
            hmc,
            dataclasses.replace(_REQUEST, original_operation_id=prior.operation_id),
            "resume",
            boot,
            checks,
        )
        if fault == "prior_power":
            assert reads.await_count == 1 and not put.called
            assert resumed.outcome == "needs_attention"
        else:
            assert reads.await_count == 2 and put.call_count == 1
            assert resumed.effects[0].status == "applied"
            assert resumed.effects[1].identity["job_id"] == "J1"


@pytest.mark.asyncio
@pytest.mark.parametrize("boot", ["immediate", "deferred"])
async def test_provision_boot_observation(mock_hmc, monkeypatch, boot):
    fleet(mock_hmc, monkeypatch)
    install = dataclasses.replace(INSTALL, boot=boot)
    args = {
        **provision.json_value(install),
        "_execution_origin": "https://hmc.test",
        "system_name_or_uuid": SYSTEM,
        "exclusive_writer_window": True,
    }
    request = dataclasses.replace(_REQUEST, tool="hmc_provision_lpar", arguments=args)
    old = {"time_stamp": "11/03/2026 10:00:00", "refcode": "OLD"}

    async def paused(ctx):
        ctx.guard(SYSTEM, LPAR)

        async def add(key, payload, target="lpar:" + LPAR):
            async def confirmed():
                return payload

            await ctx.effect(key, provision.EFFECT_KINDS[key], target, confirmed)

        await add(
            "create", {"lpar_uuid": LPAR, "name": install.name}, "system:" + SYSTEM
        )
        await add("stamp", {"owner": "agent"})
        await add(
            "profile",
            {"profile_uuid": PROFILE},
            provision.profile_write.target_by_name(
                LPAR, provision.profile_name_for(ctx.operation_id)
            ),
        )
        await add("refcode_baseline", old)
        await add("power_on", {"job_id": "J1"})
        return engine.BodyResult("needs_attention")

    engine.submit(request, paused)
    partition = PARTITION.replace(
        "<PartitionName>lpar</PartitionName>",
        f"<PartitionName>{install.name}</PartitionName><Description>[hmcpctl owner:agent created:2026-01-01]</Description>",
    )
    mock_hmc.get(PARTITIONS).respond(200, text=feed(partition))
    read = AsyncMock(
        side_effect=[
            [old],
            [{"time_stamp": "11/03/2026 10:01:00", "refcode": "CA00E105"}, old],
        ]
    )
    monkeypatch.setattr(provision, "list_lpar_refcodes", read)
    resume = {
        "request_id": "id",
        "continuation": "resume",
        "exclusive_writer_window": True,
    }
    async with client() as hmc:
        mock_hmc.get(PARTITIONS).respond(
            200, text=feed(partition.replace(SYSTEM, OTHER))
        )
        conflict = await workflows.provision_lpar(hmc, **resume)
        assert conflict.next_action == "operator"
        read.assert_not_awaited()
        mock_hmc.get(PARTITIONS).respond(200, text=feed(partition))
        waiting = await workflows.provision_lpar(hmc, **resume)
        assert waiting.next_action == "observe_boot" and not waiting.pending_jobs
        assert (
            await workflows.provision_lpar(hmc, request_id="id", continuation="lookup")
            == waiting
        )
        finished = await workflows.provision_lpar(hmc, **resume)
        assert finished.record.outcome == "boot_started"
        assert [call.args[-1] for call in read.await_args_list] == [20, 20]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["SaveCurrentConfig", "ChangeDefaultProfileName", "PowerOn"]
)
async def test_provision_write_yields(mock_hmc, action):
    path = PART + "/do/" + action
    put = mock_hmc.put(path).respond(202, text=JOB)
    poll = mock_hmc.get(JOB_URL).respond(200, text=JOB)
    async with client() as hmc, client() as other:

        async def body(ctx):
            async def write():
                await asyncio.create_task(hmc.submit_job(path, "<JobRequest/>"))
                await other.submit_job(path, "<JobRequest/>")
                await hmc.submit_job(path, "<JobRequest/>")
                pytest.fail("dependent work was reached")

            await ctx.effect("write", "profile", LPAR, write)
            pytest.fail("write returned")

        record = await workflows._run(hmc, _REQUEST, "none", body, {})
        assert record.effects[0].identity["job_id"] == "J1"
        await hmc.submit_job(path, "<JobRequest/>")
        assert put.call_count == 4 and not poll.called


@pytest.mark.asyncio
async def test_provision_digest_mismatch(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    async with client() as hmc:
        with pytest.raises(OperationRefused, match="plan_digest_mismatch"):
            await workflows.provision_lpar(
                hmc,
                _PROVISION,
                system_name_or_uuid="missing",
                request_id="new",
                expected_plan_digest="stale",
                exclusive_writer_window=True,
            )
        assert not (store.state_dir() / store.DB_NAME).exists()


@pytest.mark.asyncio
async def test_reappearing_mapping_blocks_teardown(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "not activated")
    _empty_inventory(mock_hmc)
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    detail = vios(MAPPING).replace(
        "</VirtualIOServer>", "<VirtualFibreChannelMappings/></VirtualIOServer>"
    )
    mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=detail
    )
    delete = mock_hmc.delete(PART).respond(204)
    request = dataclasses.replace(
        _REQUEST,
        tool=teardown.TOOL_NAME,
        arguments=teardown.new_arguments(
            {
                "system_name_or_uuid": SYSTEM,
                "lpar_name_or_uuid": LPAR,
                "_execution_origin": "https://hmc.test",
            }
        ),
    )
    mapping = "vhost0/vtscsi0"

    async def paused(ctx):
        ctx.guard(SYSTEM, LPAR)

        async def unmap():
            return {"vios_uuid": VIOS, "mapping_id": mapping}

        await ctx.effect(
            unmap_key(VIOS, mapping),
            "vios.storage_unmap",
            f"vios:{VIOS}/mapping:{mapping}",
            unmap,
        )
        return engine.BodyResult("needs_attention")

    assert engine.submit(request, paused).effects[0].status == "applied"
    async with client() as hmc:
        result = await workflows.decommission_lpar(
            hmc, request_id="id", continuation="resume"
        )
        assert result.next_action == "operator" and not delete.called


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory", ["", feed(vios(), vios())])
async def test_invalid_vios_listing(mock_hmc, monkeypatch, inventory):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=inventory)
    detail = vios().replace(
        "</VirtualIOServer>", "<VirtualFibreChannelMappings/></VirtualIOServer>"
    )
    mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=detail
    )
    delete = mock_hmc.delete(PART).respond(204)
    async with client() as hmc:
        result = await workflows.decommission_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="id"
        )
        assert result.next_action == "operator" and not delete.called


def _newline_parent(document):
    assert f'{FRAME}"' in document
    return document.replace(f'{FRAME}"', f'{FRAME}&#10;"')


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [False, True])
@pytest.mark.parametrize(
    "case", ["gone", "listed", "feed", "no collection", "newline", "system", "key"]
)
async def test_delete_owned_proof(mock_hmc, media, case):
    item = (
        cleanup.OwnedItem(cleanup.MEDIA_LEDGER, VIOS, "seed.iso")
        if media
        else cleanup.OwnedItem(cleanup.DISK_LEDGER, VIOS, "work", GROUP)
    )

    async def lost(ctx):
        ctx.guard(SYSTEM, LPAR)

        async def submitted():
            raise TimeoutError

        await ctx.effect(
            "other.key" if case == "key" else cleanup.delete_key(item),
            cleanup.DELETE_KINDS[item.kind],
            cleanup._target(item, GROUP),
            submitted,
        )

    prior = engine.submit(_REQUEST, lost)
    empty = repository() if media else group()
    listed = repository("seed.iso") if media else group(("work", "disk-one"))
    body = {
        "listed": listed,
        "feed": feed(empty, empty),
        "no collection": empty.replace("OpticalMedia", "Other").replace(
            "VirtualDisks", "Other"
        ),
        "newline": _newline_parent(empty),
    }.get(case, empty)
    mock_hmc.get(VG).respond(200, text=body)
    parent = vios().replace(SYSTEM, OTHER) if case == "system" else vios()
    mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=parent
    )
    async with client() as hmc:
        checks = teardown.decommission_classifiers(lambda *_: nullcontext(hmc))
        resumed = await workflows._run(
            hmc,
            dataclasses.replace(_REQUEST, original_operation_id=prior.operation_id),
            "resume",
            _done,
            checks,
        )
    assert (resumed.outcome, resumed.effects[0].status) == (
        ("completed", "applied") if case == "gone" else ("needs_attention", "uncertain")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("media", [False, True])
@pytest.mark.parametrize(
    ("inline", "mutation"),
    [
        *((True, m) for m in ("partial", "different", "changed", "newline", "success")),
        *((False, m) for m in ("partial", "different", "newline", "success")),
        *((False, m) for m in ("already gone", "still listed", "partial without item")),
        *((False, m) for m in ("no disks", "no volumes", "listed twice")),
    ],
)
async def test_cleanup_checks_actual_group_document(
    mock_hmc, monkeypatch, media, inline, mutation
):
    # A worker's image delete writes nothing when a complete reply lacks the image.
    applied = mutation == "success" or (mutation == "already gone" and media)
    fleet(mock_hmc, monkeypatch)
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    complete = vios().replace(
        "</VirtualIOServer>", "<VirtualFibreChannelMappings/></VirtualIOServer>"
    )
    mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping").respond(
        200, text=complete
    )
    mock_hmc.get(MAPS).respond(200, text=vios())
    target = (
        cleanup.OwnedItem(cleanup.MEDIA_LEDGER, VIOS, "seed.iso")
        if media
        else cleanup.OwnedItem(cleanup.DISK_LEDGER, VIOS, "work", GROUP)
    )
    keep = ("keep", "disk-two")
    source = repository("seed.iso") if media else group(("work", "disk-one"), keep)
    after = repository() if media else group(keep)
    source, after = (
        body.replace("<VirtualDisks>", PHYSICAL_VOLUMES + "<VirtualDisks>")
        for body in (source, after)
    )
    post = mock_hmc.post(VG).respond(200)
    reads = 0

    def listing(_request):
        gone = reads and mutation == "already gone"
        return httpx.Response(200, text=feed(after if gone else source))

    mock_hmc.get(GROUPS).mock(side_effect=listing)

    def detail(_request):
        nonlocal reads
        reads += 1
        headers = {"ETag": "current"}
        body = source
        if post.called:
            body = after
        elif mutation == "newline":
            body = _newline_parent(source)
        elif reads > 1:
            if mutation == "partial":
                headers["Content-Range"] = "items 0-0/2"
            elif mutation == "different":
                body = source.replace(GROUP, OTHER)
            elif mutation == "changed":
                body = source.replace("disk-2" if media else "disk-one", "replacement")
            elif mutation == "no disks":
                body = source.replace("VirtualDisks>", "Other>")
            elif mutation == "no volumes":
                body = source.replace(PHYSICAL_VOLUMES, "")
            elif mutation == "listed twice":
                tag = "VirtualOpticalMedia" if media else "VirtualDisk"
                row = re.search(f"<{tag}>.*?</{tag}>", source)
                assert row
                body = source.replace(row[0], row[0] * 2)
            elif mutation in {"already gone", "still listed", "partial without item"}:
                body = after
                if reads == 2 and mutation == "partial without item":
                    headers["Content-Range"] = "items 0-0/2"
        return httpx.Response(200, text=body, headers=headers)

    mock_hmc.get(VG).mock(side_effect=detail)

    async def body(ctx):
        ctx.guard(SYSTEM, LPAR)
        ctx.inline = inline
        ctx.ledger_add("test", target.kind, SYSTEM, LPAR, target.identity())
        retained, _ = await cleanup.clean_storage(
            hmc, ctx, SYSTEM, LPAR, authorized_vios=frozenset({VIOS})
        )
        reasons = [entry["reason"] for entry in retained]
        assert reasons == ([cleanup.INCOMPLETE] if mutation == "newline" else [])
        return engine.BodyResult("needs_attention" if retained else "completed")

    async with client() as hmc:
        checks = teardown.decommission_classifiers(lambda *_: nullcontext(hmc))
        result = await workflows._run(
            hmc,
            dataclasses.replace(_REQUEST, tool=teardown.TOOL_NAME),
            "none",
            body,
            checks,
        )
        assert reads >= (1 if mutation == "newline" else 2)
        assert result.outcome == ("completed" if applied else "needs_attention")
        if mutation == "success":
            assert post.call_count == 1 and b"keep" in post.calls[0].request.content
            assert target.name.encode() not in post.calls[0].request.content
        else:
            assert not post.called
        assert bool(cleanup.owned_items(SYSTEM, LPAR)[0]) != applied


@pytest.mark.asyncio
async def test_delete_owned_lost_response(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "not activated")
    deletion = mock_hmc.delete(PART).respond(500)
    async with client() as hmc:
        paused = await workflows.decommission_lpar(
            hmc,
            LPAR,
            system_name_or_uuid=SYSTEM,
            request_id="id",
            storage_cleanup="delete_owned",
            exclusive_writer_window=True,
        )
        assert paused.next_action == "operator" and not paused.result.resource_deleted
        mock_hmc.get(PART).respond(404)
        done = await workflows.decommission_lpar(
            hmc, request_id="id", continuation="resume", exclusive_writer_window=True
        )
        assert done.next_action == "complete" and deletion.call_count == 1
        assert done.result.resource_deleted and done.result.workflow_completed
        assert done.result.steps[-1].step == "delete_lpar"
        assert done.result.steps[-1].status == "ok"
        assert done.result.blast_radius.lpar_name == "lpar"
        assert (
            await workflows.decommission_lpar(
                hmc, request_id="id", continuation="lookup"
            )
            == done
        )


@pytest.mark.asyncio
async def test_decommission_incomplete(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    mock_hmc.get(FRAME + "/VirtualIOServer").respond(200, text=feed(vios()))
    path = VIOS_PATH + "?group=ViosSCSIMapping,ViosFCMapping"
    mock_hmc.get(path).respond(200, text=vios(MAPPING))
    delete = mock_hmc.delete(PART).respond(204)
    args = {
        "request_id": "cleanup",
        "storage_cleanup": "delete_owned",
        "lpar_name_or_uuid": LPAR,
        "system_name_or_uuid": SYSTEM,
    }
    async with client() as hmc:
        with pytest.raises(ValueError, match="exclusive_writer_window"):
            await workflows.decommission_lpar(hmc, **args)
        result = await workflows.decommission_lpar(
            hmc, **args, exclusive_writer_window=True
        )
        assert result.next_action == "operator" and not delete.called
        assert result.result.blast_radius.unavailable_storage_source_count == 1
        with pytest.raises(ValueError, match="exclusive_writer_window"):
            await workflows.decommission_lpar(
                hmc, request_id="cleanup", continuation="resume"
            )
        assert (
            await workflows.decommission_lpar(
                hmc, request_id="cleanup", continuation="lookup"
            )
            == result
        )
        assert (
            await workflows.decommission_lpar(
                hmc, request_id="cleanup", continuation="abandon"
            )
        ).record.outcome == "abandoned"


@pytest.mark.asyncio
async def test_power_live_lookup_and_cancellation(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    started = asyncio.Event()

    async def lost(_request):
        started.set()
        await asyncio.Event().wait()

    put = mock_hmc.put(PART + "/do/PowerOn").mock(side_effect=lost)
    async with client() as hmc:
        task = asyncio.create_task(
            workflows.power_lpar(
                hmc, LPAR, system_name_or_uuid=SYSTEM, request_id="on", action="start"
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            before = len(mock_hmc.calls)
            with pytest.raises(ValueError, match="lookup"):
                await workflows.power_lpar(
                    hmc, LPAR, request_id="on", continuation="lookup"
                )
            running = await workflows.power_lpar(
                hmc, request_id="on", continuation="lookup"
            )
            assert (
                running.next_action == "operator" and running.record.state == "running"
            )
            assert len(mock_hmc.calls) == before
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert (
            await workflows.power_lpar(hmc, request_id="on", continuation="lookup")
        ).record.state == "interrupted"
        _state(mock_hmc, "running")
        recovered = await workflows.power_lpar(
            hmc, request_id="on", continuation="resume"
        )
        assert recovered.record.outcome == "completed"
        put.respond(202, text=JOB)
        assert await hmc.submit_job(PART + "/do/PowerOn", "<JobRequest/>")


@pytest.mark.asyncio
async def test_power_ownership(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch, "[hmcpctl owner:foreign created:2026-01-01]")
    put = mock_hmc.put(PART + "/do/PowerOn").respond(202, text=JOB)
    async with client() as hmc:
        monkeypatch.setattr(hmc.config, "authorize_power_operations", True)
        result = await workflows.power_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, action="start", request_id="guarded"
        )
        assert result.record.outcome == "failed" and not put.called


@pytest.mark.asyncio
async def test_power_accepted_journal_failure(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    async with client() as hmc:

        def fail(*_args):
            raise sqlite3.OperationalError("full")

        with monkeypatch.context() as patch:
            patch.setattr(store, "record_outcome", fail)
            with pytest.raises(OperationRefused, match="store_unreadable"):
                await workflows.power_lpar(hmc, **_POWER)
        orphan = await workflows.power_lpar(
            hmc, request_id="power", continuation="lookup"
        )
        assert orphan.record.effects[0].status == "intended"
        resumed = await workflows.power_lpar(
            hmc, request_id="power", continuation="resume"
        )
        assert resumed.next_action == "operator" and put.call_count == 1


@pytest.mark.asyncio
async def test_power_unrelated_uncertainty(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    mock_hmc.get(JOB_URL).respond(200, text=JOB)
    async with client() as hmc:
        first = await workflows.power_lpar(hmc, **_POWER)
        with store.session() as conn, store.write_transaction(conn):
            store.record_intent(
                conn, first.record.operation_id, "other", "unknown", "unverified"
            )
        for mode in ("lookup", "resume"):
            result = await workflows.power_lpar(
                hmc, request_id="power", continuation=mode
            )
            assert (
                result.next_action == "operator"
                and result.pending_jobs == first.pending_jobs
            )
        assert put.call_count == 1


@pytest.mark.asyncio
async def test_provision_ready_snapshot_and_missing_continuation(mock_hmc):
    hmc = client()
    try:
        with pytest.raises(OperationRefused, match="not_found"):
            await workflows.provision_lpar(
                hmc,
                request_id="id",
                continuation="resume",
                exclusive_writer_window=True,
            )

        async def ready(ctx):
            return engine.BodyResult("ready_to_boot")

        args = {
            **provision.json_value(INSTALL),
            "_execution_origin": "https://hmc.test",
            "system_name_or_uuid": SYSTEM,
            "exclusive_writer_window": True,
        }
        record = engine.submit(
            dataclasses.replace(_REQUEST, tool="hmc_provision_lpar", arguments=args),
            ready,
        )
        snapshot = await workflows.provision_lpar(
            hmc, request_id="id", continuation="lookup"
        )
        assert snapshot.next_action == "boot" and snapshot.record == record
        with pytest.raises(OperationRefused, match="continuation_not_accepted"):
            await workflows.provision_lpar(
                hmc,
                request_id="id",
                continuation="resume",
                exclusive_writer_window=True,
            )
        with pytest.raises(ValueError, match="exclusive_writer_window"):
            await workflows.provision_lpar(hmc, request_id="id", continuation="boot")
    finally:
        await hmc.logoff()


@pytest.mark.asyncio
async def test_session_end_to_end(mock_hmc, monkeypatch):
    from hmcpctl import api

    fleet(mock_hmc, monkeypatch)
    _empty_inventory(mock_hmc)
    _state(mock_hmc, "running")
    put = mock_hmc.put(PART + "/do/PowerOff").respond(202, text=JOB)
    mock_hmc.get(JOB_URL).respond(200, text=JOB.replace("RUNNING", "COMPLETED_OK"))
    async with client() as hmc:
        started = await api.power_lpar(hmc, **_POWER)
        (handle,) = started.pending_jobs
        waited = await api.wait_for_job(hmc, handle.job_id, job_href=handle.job_href)
        assert waited.status == "COMPLETED_OK" and hmc.is_logged_on
        done = await api.power_lpar(hmc, request_id="power", continuation="resume")
        assert done.record.outcome == "completed" and done.result.job == handle
        inspected = await api.inspect_lpar(
            hmc, LPAR, system_name_or_uuid=SYSTEM, include=()
        )
        assert inspected.uuid == done.result.lpar_uuid
        assert (
            await api.prepare_host_handoff(
                hmc, LPAR, system_name_or_uuid=SYSTEM, action="prepare"
            )
        ).document.identity.partition_uuid == LPAR
        assert (
            await api.decommission_lpar(
                hmc,
                LPAR,
                system_name_or_uuid=SYSTEM,
                request_id="preview",
                dry_run=True,
            )
        ).record is None
        with pytest.raises(api.OperationRefused, match="request_conflict"):
            await api.provision_lpar(hmc, request_id="power", continuation="lookup")
        assert put.call_count == 1
    logons = [
        request.method
        for request, _ in mock_hmc.calls
        if request.url.path.endswith("/Logon")
    ]
    assert logons == ["PUT", "DELETE"]


def test_power_receipt_uuid_comparison_keeps_historical_digest():
    guard = NIL, MIXED.lower()
    args = {"mode": "graceful", "action": "start"}
    row = SimpleNamespace(
        tool="hmc_power_lpar", system_uuid=NIL, partition_uuid=MIXED.lower()
    )
    effect = workflows.EffectRecord(
        "power", "lpar.power_on", f"lpar:{MIXED.lower()}", "uncertain", None
    )
    data = {
        "job_id": "job-1",
        "job_href": None,
        "submitted_path": f"/rest/api/uom/LogicalPartition/{MIXED}/do/PowerOn",
        "parameters": {"force": "false", "novsi": "true", "bootmode": "norm"},
        "next_action": "poll_jobs",
        "receipt_digest": "6c4097095c4a53ea7249b9a827316753280a2316cb6da881c464debc7d66c0ae",  # pragma: allowlist secret -- synthetic receipt digest
    }
    workflows._check_power_receipt(row, args, effect, data)
    workflows._check_receipt_digest("a" * 32, args, guard, effect, data)
    data["submitted_path"] = data["submitted_path"].replace(MIXED, MIXED.upper())
    with pytest.raises(OperationRefused, match="original receipt"):
        workflows._check_receipt_digest("a" * 32, args, guard, effect, data)

    for changed in (NIL, MIXED + "/extra", MIXED + " "):
        data["submitted_path"] = f"/rest/api/uom/LogicalPartition/{changed}/do/PowerOn"
        with pytest.raises(ValueError):
            workflows._check_power_receipt(row, args, effect, data)
    data["submitted_path"] = f"/rest/api/uom/LogicalPartition/{MIXED}/do/PowerOn"
    for field, value in (("system_uuid", "invalid"), ("partition_uuid", NIL)):
        with pytest.raises(ValueError):
            workflows._check_power_receipt(
                SimpleNamespace(**(vars(row) | {field: value})), args, effect, data
            )


@pytest.mark.asyncio
async def test_mixed_case_power_on_receipt_reopens_and_resumes(mock_hmc, monkeypatch):
    fleet(mock_hmc, monkeypatch)
    observed = PART.replace(LPAR, MIXED)
    entry = PARTITION.replace(LPAR, MIXED)
    mock_hmc.get(PARTITIONS).respond(200, text=feed(entry))
    mock_hmc.get(observed).respond(200, text=entry)
    put = mock_hmc.put(observed + "/do/PowerOn").respond(202, text=JOB)
    mock_hmc.get(JOB_URL).respond(200, text=JOB.replace("RUNNING", "COMPLETED_OK"))
    state = mock_hmc.get(observed + "/quick/PartitionState").respond(
        200, text="running"
    )
    async with client() as hmc:
        first = await workflows.power_lpar(
            hmc,
            MIXED.lower(),
            system_name_or_uuid=SYSTEM,
            action="start",
            request_id="on",
        )
        assert first.next_action == "poll_jobs"
        assert first.record.effects[0].target == f"lpar:{MIXED.lower()}"
    store.release_execution_locks()
    async with client() as hmc:
        assert (
            await workflows.power_lpar(hmc, request_id="on", continuation="lookup")
            == first
        )
        result = await workflows.power_lpar(hmc, request_id="on", continuation="resume")
        assert result.next_action == "complete"
        assert state.called and put.call_count == 1
