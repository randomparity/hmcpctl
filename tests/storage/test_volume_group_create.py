"""Volume-group create refuses in-use disks before its PUT (#2117, ADR 0405).

Each case serves the checked-in VIOS, group and mapping envelopes through respx and
drives the public client method, so the guard reads the shapes the HMC returned.
"""

from __future__ import annotations

import copy

import httpx
import pytest
from conftest import make_config
from defusedxml import ElementTree as DET
from resource_uuid_cases import MIXED
from storage.volume_group_fixtures import (
    DISK,
    GROUP,
    GROUPS,
    SYSTEM,
    VIOS,
    VIOS_PATH,
    capture,
    change,
    eligible_vios,
    feed,
    pv_element,
    release_virtual_disk_mapping,
    respond,
    serialized,
)

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError

GROUPED = "dev-299"
OTHER_GROUP = "00000051-abcd-4ef0-8abc-000000000051"
UNAVAILABLE = "dev-310"


def _physical_mapping(vios, disk, *, alias=None):
    """Project the captured virtual-disk mapping onto a physical-volume backing.

    With *alias*, the backing names the same device ID under another disk name.
    """
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    row = mapping.find(".//{*}VirtualSCSIMapping")
    storage = row.find("{*}Storage")
    storage.remove(storage.find("{*}VirtualDisk"))
    physical = copy.deepcopy(pv_element(vios, disk))
    if alias:
        change(physical, "VolumeName", alias)
    storage.append(physical)
    change(row.find("{*}ServerAdapter"), "BackingDeviceName", alias or disk)
    target = row.find("{*}TargetDevice")[0]
    target.tag = target.tag.rpartition("}")[0] + "}PhysicalVolumeVirtualTargetDevice"
    return mapping


def _serve(mock_hmc, vios, mapping=None):
    if mapping is None:
        mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
        release_virtual_disk_mapping(mapping)
    respond(mock_hmc, VIOS_PATH, serialized(vios))
    respond(mock_hmc, VIOS_PATH + "?group=ViosSCSIMapping", serialized(mapping))
    respond(mock_hmc, GROUPS, feed(GROUPS, capture("rest-volume-group")))
    return mock_hmc.put(GROUPS).mock(
        return_value=httpx.Response(
            200, text=feed(GROUPS, capture("rest-volume-group"))
        )
    )


async def _create(disks):
    async with HMCClient(make_config()) as hmc:
        return await hmc.create_volume_group(VIOS, "vg-R2", disks)


@pytest.mark.asyncio
async def test_create_puts_free_disk(mock_hmc):
    put = _serve(mock_hmc, eligible_vios())

    await _create([DISK])

    body = put.calls.last.request.content.decode()
    assert f">{DISK}</VolumeName>" in body
    assert ">vg-R2</GroupName>" in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "disk", "error"),
    [
        (
            "unavailable",
            UNAVAILABLE,
            f"Refusing to create: .*'{UNAVAILABLE}' available",
        ),
        ("grouped as captured", GROUPED, f"does not report '{GROUPED}' available"),
        (
            "grouped",
            GROUPED,
            f"Refusing to create: another volume group holds '{GROUPED}'",
        ),
        (
            "mapped",
            DISK,
            f"Refusing to create: '{DISK}' backs a virtual SCSI mapping on adapter 'dev-369'",
        ),
        (
            "mapped by device ID",
            DISK,
            f"Refusing to create: '{DISK}' backs a virtual SCSI mapping on adapter 'dev-369'",
        ),
        ("unlisted", "dev-absent", "VIOS inventory does not list 'dev-absent'"),
    ],
)
async def test_create_refuses_in_use_disk(mock_hmc, case, disk, error):
    vios = eligible_vios()
    mapping = None
    if case == "grouped":
        change(pv_element(vios, GROUPED), "AvailableForUsage", "true")
    if case == "mapped":
        mapping = _physical_mapping(vios, DISK)
    if case == "mapped by device ID":
        mapping = _physical_mapping(vios, DISK, alias="dev-alias")
    put = _serve(mock_hmc, vios, mapping)

    with pytest.raises(ValueError, match=error):
        await _create([disk])

    assert not put.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["mapping view unreadable", "shared flag missing", "unlisted group link"]
)
async def test_create_fails_closed_without_writing(mock_hmc, case):
    vios = eligible_vios()
    if case == "shared flag missing":
        disk = pv_element(vios, DISK)
        disk.remove(disk.find("{*}IsISCSIBacked"))
    if case == "unlisted group link":
        pools = vios.find(".//{*}StoragePools")
        link = copy.deepcopy(pools.find("{*}link"))
        link.set("href", link.get("href").replace(GROUP, OTHER_GROUP))
        pools.append(link)
    put = _serve(mock_hmc, vios)
    if case == "mapping view unreadable":
        mock_hmc.get(VIOS_PATH + "?group=ViosSCSIMapping").mock(
            return_value=httpx.Response(500, text="")
        )

    with pytest.raises(HMCError):
        await _create([DISK])

    assert not put.called


def _groups_with_parents(system, vios=None):
    link = f'<AssociatedManagedSystem rel="related" href="/rest/api/uom/ManagedSystem/{system}"/>'
    if vios is not None:
        link += f'<AssociatedVirtualIOServer rel="related" href="/rest/api/uom/VirtualIOServer/{vios}"/>'
    return feed(
        GROUPS,
        capture("rest-volume-group").replace("<FreeSpace ", link + "<FreeSpace "),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("system", "vios", "error"),
    [
        (OTHER_GROUP, None, "Conflicting VolumeGroup parent"),
        (SYSTEM, MIXED, "Conflicting AssociatedVirtualIOServer parent"),
        (SYSTEM, f"urn:uuid:{VIOS}", "Conflicting AssociatedVirtualIOServer parent"),
    ],
)
async def test_create_rejects_conflicting_group_parent_in_put_response(
    mock_hmc, system, vios, error
):
    put = _serve(mock_hmc, eligible_vios())
    put.respond(200, text=_groups_with_parents(system, vios))

    with pytest.raises(
        HMCError, match=rf"may have been applied.*{error}.*Do not retry"
    ):
        await _create([DISK])

    assert put.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rel", "SELF"),
        ("href", f"/rest/api/uom/ManagedSystem/{SYSTEM}?group=detail"),
    ],
)
async def test_create_checks_returned_system_link(mock_hmc, field, value):
    put = _serve(mock_hmc, eligible_vios())
    groups = DET.fromstring(_groups_with_parents(SYSTEM, VIOS))
    groups.find(".//{*}AssociatedManagedSystem").set(field, value)
    put.respond(200, text=serialized(groups))

    with pytest.raises(HMCError, match="may have been applied.*Do not retry"):
        await _create([DISK])

    assert put.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "resource"),
    [
        (204, "", None),
        (202, "<JobResponse><JobID>job-1</JobID></JobResponse>", "JobResponse"),
        (200, _groups_with_parents(SYSTEM.upper()), "VolumeGroup"),
        (200, _groups_with_parents(SYSTEM, VIOS.upper()), "VolumeGroup"),
    ],
)
async def test_create_accepts_put_acknowledgements(mock_hmc, status, body, resource):
    put = _serve(mock_hmc, eligible_vios())
    put.respond(status, text=body)

    result = await _create([DISK])

    assert put.call_count == 1
    assert (result["ResourceType"] if result else None) == resource


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", [False, True])
async def test_create_checks_group_system_before_and_after_put(mock_hmc, readback):
    put = _serve(mock_hmc, eligible_vios())
    groups = feed(GROUPS, capture("rest-volume-group"))
    conflict = _groups_with_parents(OTHER_GROUP)
    responses = [httpx.Response(200, text=conflict)]
    if readback:
        put.respond(503)
        responses.insert(0, httpx.Response(200, text=groups))
    mock_hmc.get(GROUPS).mock(side_effect=responses)

    with pytest.raises(HMCError, match="Conflicting VolumeGroup parent") as caught:
        await _create([DISK])

    assert put.call_count == int(readback)
    if readback:
        assert caught.value.status_code == 503
        assert "readback failed" in str(caught.value)


@pytest.mark.asyncio
async def test_paginated_readback_cannot_hide_uncertain_put(mock_hmc):
    put = _serve(mock_hmc, eligible_vios())
    put.respond(503)
    groups = feed(GROUPS, capture("rest-volume-group"))
    mock_hmc.get(GROUPS).mock(
        side_effect=[
            httpx.Response(200, text=groups),
            httpx.Response(200, text=groups, headers={"Link": '<?page=2>; rel="next"'}),
        ]
    )
    with pytest.raises(HMCError, match="Do not retry.*readback failed") as caught:
        await _create([DISK])
    assert caught.value.status_code == 503
    assert put.call_count == 1
