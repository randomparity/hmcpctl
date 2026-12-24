"""Unused VIOS server adapters that accept any client, through each caller of the check.

No capture shows such an adapter. These rows assume REST sends 65535 for "any"
until #2466 captures one.
"""

import sys
from copy import deepcopy
from pathlib import Path

import pytest
from conftest import assert_no_mutating_requests, make_config
from defusedxml import ElementTree as DET
from live_connection import offline_hmc_config
from storage.volume_group_fixtures import (
    SYSTEM,
    VIOS,
    change,
    optical_inventory,
    serialized,
)

from hmcpctl._api_storage_mutations import scoped_mappings
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.decommission.core import checked_storage_detail

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
from live_test import network_mappings

CLIENT = "00000006-abcd-4ef0-8abc-000000000006"
OTHER = "00000007-abcd-4ef0-8abc-000000000007"
ANY = "65535"
OPEN = (ANY, ANY)


async def optical_listing():
    async with HMCClient(make_config()) as hmc:
        return len(await hmc.list_optical_mappings(VIOS))


async def guarded_view():
    async with HMCClient(make_config()) as hmc:
        return len(await scoped_mappings(hmc, VIOS, system=SYSTEM, number=100))


async def decommission():
    async with HMCClient(make_config()) as hmc:
        entry = await checked_storage_detail(
            hmc, SYSTEM, VIOS, CLIENT, 2, fibre_channel=False
        )
    return len(entry["Resource"]["VirtualSCSIMappings"]["VirtualSCSIMapping"])


async def live_test_reader():
    result = await network_mappings.read_all(SYSTEM, VIOS, 100)
    return len(result["mappings"]) + len(result["unmapped"])


# Each caller, and how many of the five rows it reports. Three rows are mapped.
CALLERS = {optical_listing: 2, guarded_view: 5, decommission: 5, live_test_reader: 5}


def inventory(*, pairs, slots=("8", "9"), mapped=None):
    """Two mapped optical rows, a mapped disk, and two adapters without a client."""
    root = DET.fromstring(optical_inventory(VIOS, CLIENT, OTHER))
    group = root.find(".//{*}VirtualSCSIMappings")
    row = group.findall("{*}VirtualSCSIMapping")[-1]
    for index, (pair, slot) in enumerate(zip(pairs, slots, strict=True)):
        unused = deepcopy(row)
        for child in list(unused):
            if not child.tag.endswith(("}Metadata", "}ServerAdapter")):
                unused.remove(child)
        server = unused.find("{*}ServerAdapter")
        server.remove(server.find("{*}BackingDeviceName"))
        change(server, "AdapterName", f"vhost{index + 8}")
        change(server, "UniqueDeviceID", f"server-{index + 8}")
        change(server, "VirtualSlotNumber", slot)
        change(server, "RemoteLogicalPartitionID", pair[0])
        change(server, "RemoteSlotNumber", pair[1])
        group.append(unused)
    if mapped:
        for adapter, partition, slot in (
            ("ServerAdapter", "RemoteLogicalPartitionID", "RemoteSlotNumber"),
            ("ClientAdapter", "LocalPartitionID", "VirtualSlotNumber"),
        ):
            change(row, f"{adapter}/{{*}}{partition}", mapped[0])
            change(row, f"{adapter}/{{*}}{slot}", mapped[1])
    return root


async def run(monkeypatch, mock_hmc, caller, root, *, backwards):
    group = root.find(".//{*}VirtualSCSIMappings")
    if backwards:
        rows = group.findall("{*}VirtualSCSIMapping")
        for row in rows:
            group.remove(row)
        group.extend(reversed(rows))
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    body = serialized(root)
    if caller is decommission:
        groups = "?group=ViosSCSIMapping"
        body = body.replace(f'{groups}"', f'{groups},ViosFCMapping"')
    route = mock_hmc.get(path=f"/rest/api/uom/VirtualIOServer/{VIOS}").respond(
        200, text=body
    )
    try:
        return await caller()
    finally:
        assert route.call_count == 1
        assert_no_mutating_requests(mock_hmc)


OPEN_PAIR = {"pairs": [OPEN, OPEN]}
# Each refusal beside an accepted twin that differs only in the conflicting value.
CONFLICTS = {
    "same real pair": (
        {"pairs": [("7", "9"), ("7", "9")]},
        {"pairs": [("7", "9"), ("7", "12")]},
    ),
    "any partition with one slot": (
        {"pairs": [(ANY, "9"), (ANY, "9")]},
        {"pairs": [(ANY, "9"), OPEN]},
    ),
    "one partition with any slot": (
        {"pairs": [("7", ANY), ("7", ANY)]},
        {"pairs": [("7", ANY), OPEN]},
    ),
    "same server slot": ({**OPEN_PAIR, "slots": ("8", "8")}, OPEN_PAIR),
    "mapped adapter with the open pair": (
        {"pairs": [OPEN, ("7", "9")], "mapped": OPEN},
        {"pairs": [(ANY, "9"), ("7", "9")], "mapped": OPEN},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("backwards", [False, True])
@pytest.mark.parametrize("caller", CALLERS)
@pytest.mark.parametrize("case", CONFLICTS)
async def test_only_adapters_open_to_any_client_may_share_a_remote_pair(
    monkeypatch, mock_hmc, caller, case, backwards
):
    refused, accepted = (inventory(**options) for options in CONFLICTS[case])
    with pytest.raises(HMCError) as error:
        await run(monkeypatch, mock_hmc, caller, refused, backwards=backwards)
    assert str(error.value.__cause__) == "Contradictory mapping ownership"
    mock_hmc.reset()
    count = await run(monkeypatch, mock_hmc, caller, accepted, backwards=backwards)
    assert count == CALLERS[caller]
