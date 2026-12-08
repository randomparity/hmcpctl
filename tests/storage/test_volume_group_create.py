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
from storage.volume_group_fixtures import (
    DISK,
    GROUPS,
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

GROUPED = "dev-299"
UNAVAILABLE = "dev-310"


def _physical_mapping(vios, disk):
    """Project the captured virtual-disk mapping onto a physical-volume backing."""
    mapping = DET.fromstring(capture("rest-vios-scsi-mapping"))
    row = mapping.find(".//{*}VirtualSCSIMapping")
    storage = row.find("{*}Storage")
    storage.remove(storage.find("{*}VirtualDisk"))
    storage.append(copy.deepcopy(pv_element(vios, disk)))
    change(row.find("{*}ServerAdapter"), "BackingDeviceName", disk)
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
    put = _serve(mock_hmc, vios, mapping)

    with pytest.raises(ValueError, match=error):
        await _create([disk])

    assert not put.called
