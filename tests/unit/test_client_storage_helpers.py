"""Contracts for storage-client response-shape normalization helpers."""

import xml.etree.ElementTree as ET

import pytest
from conftest import make_config, volume_group_with_repository
from defusedxml import ElementTree as DET
from storage.volume_group_fixtures import (
    GROUP,
    GROUP_PATH,
    VIOS,
    VIOS_PATH,
    optical_inventory,
)

from hmcpctl.client.client_storage import StorageMixin
from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError


@pytest.mark.asyncio
@pytest.mark.parametrize("misplaced", ["repository", "image"])
async def test_list_optical_media_requires_documented_nesting(mock_hmc, misplaced):
    """V10R3 requires MediaRepositories/VirtualMediaRepository/OpticalMedia (#1202)."""
    entry = DET.fromstring(volume_group_with_repository())
    route = mock_hmc.get(GROUP_PATH).respond(200, content=ET.tostring(entry))
    async with HMCClient(make_config()) as hmc:
        images = await hmc.list_optical_media(VIOS, GROUP)
        assert [image["MediaName"] for image in images] == ["media-1", "media-2"]

        group = entry.find(".//{*}VolumeGroup")
        repositories = group.find("{*}MediaRepositories")
        repository = repositories.find("{*}VirtualMediaRepository")
        if misplaced == "repository":
            repositories.remove(repository)
            group.append(repository)
        else:
            media = repository.find("{*}OpticalMedia")
            image = media.findall("{*}VirtualOpticalMedia")[1]
            media.remove(image)
            repository.append(image)
        route.respond(200, content=ET.tostring(entry))
        with pytest.raises(HMCError):
            await hmc.list_optical_media(VIOS, GROUP)


@pytest.mark.asyncio
async def test_list_optical_mappings_keeps_only_requested_lpar(mock_hmc):
    first = "00000000-0000-0000-0000-000000000002"
    second = "00000000-0000-0000-0000-000000000003"
    mock_hmc.get(f"{VIOS_PATH}?group=ViosSCSIMapping").respond(
        200, text=optical_inventory(VIOS, first, second)
    )
    async with HMCClient(make_config()) as hmc:
        for client, name in ((first, "aix72.iso"), (second, "rhel8.iso")):
            (row,) = await hmc.list_optical_mappings(VIOS, client)
            assert row["Storage"]["VirtualOpticalMedia"]["MediaName"] == name
            assert row["AssociatedLogicalPartition"]["href"].endswith("/" + client)


@pytest.mark.parametrize(
    "namespace",
    [
        "",
        "{urn:foreign}",
        "{http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/}",
    ],
)
@pytest.mark.parametrize(
    ("names", "position"),
    [
        (
            [
                "Metadata",
                "MaximumLogicalVolumes",
                "Other",
                "PhysicalVolumes",
                "PhysicalVolumes",
            ],
            3,
        ),
        (["Metadata", "MaximumLogicalVolumes", "MaximumLogicalVolumes", "Tail"], 2),
        (["Metadata", "Tail"], 2),
        ([], 0),
    ],
)
def test_media_repositories_insertion_preserves_first_anchor_and_fallback(
    namespace, names, position
):
    group = ET.Element("VolumeGroup")
    original = [ET.SubElement(group, namespace + name) for name in names]
    repositories = ET.Element("MediaRepositories")

    StorageMixin()._insert_mr_at_correct_position(group, repositories)

    assert list(group) == original[:position] + [repositories] + original[position:]
