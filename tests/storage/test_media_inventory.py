"""Tests for VIOS media repository and optical media inventory operations."""

import httpx
import pytest
from conftest import live_fixture, make_config, volume_group_with_repository
from storage.volume_group_fixtures import GROUP, GROUP_PATH, VIOS

from hmcpctl.client.core import HMCClient
from hmcpctl.errors import HMCError

VG_ENTRY_WITH_REPO = volume_group_with_repository()
VG_ENTRY_EMPTY_REPO = volume_group_with_repository(media=False)
# The captured clientvg1 entry: a volume group with no media repository.
VG_ENTRY_WITHOUT_REPO = live_fixture("rest-volume-group")["body"]


@pytest.mark.asyncio
async def test_get_media_repository(mock_hmc):
    """get_media_repository returns a VolumeGroup entry containing capacity and media."""
    route = mock_hmc.get(
        "/rest/api/uom/VirtualIOServer/11111111-1111-1111-1111-111111111111/VolumeGroup/22222222-2222-2222-2222-222222220001"
    ).mock(return_value=httpx.Response(200, text=VG_ENTRY_WITH_REPO))

    async with HMCClient(make_config()) as hmc:
        result = await hmc.get_media_repository(
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222220001",
        )

    assert route.called
    assert result is not None
    repo = result["Resource"]["MediaRepositories"]["VirtualMediaRepository"]
    assert repo["RepositoryName"] == "VMLibrary"
    # RepositorySize is GiB (#963).
    assert repo["RepositorySize"] == "15"
    media = repo["OpticalMedia"]["VirtualOpticalMedia"]
    assert [item["MediaName"] for item in media] == ["media-1", "media-2"]


@pytest.mark.asyncio
async def test_get_media_repository_empty(mock_hmc):
    """get_media_repository handles a repository with no optical media."""
    route = mock_hmc.get(
        "/rest/api/uom/VirtualIOServer/11111111-1111-1111-1111-111111111111/VolumeGroup/22222222-2222-2222-2222-222222220002"
    ).mock(return_value=httpx.Response(200, text=VG_ENTRY_EMPTY_REPO))

    async with HMCClient(make_config()) as hmc:
        result = await hmc.get_media_repository(
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222220002",
        )

    assert route.called
    assert result is not None
    repo = result["Resource"]["MediaRepositories"]["VirtualMediaRepository"]
    assert repo["RepositoryName"] == "VMLibrary"
    assert repo["RepositorySize"] == "15"
    assert "VirtualOpticalMedia" not in repo["OpticalMedia"]


@pytest.mark.asyncio
async def test_get_media_repository_not_found(mock_hmc):
    """get_media_repository returns None when repository doesn't exist."""
    route = mock_hmc.get(
        "/rest/api/uom/VirtualIOServer/11111111-1111-1111-1111-111111111111/VolumeGroup/99999999-9999-9999-9999-999999999999"
    ).mock(return_value=httpx.Response(404, text=""))

    async with HMCClient(make_config()) as hmc:
        result = await hmc.get_media_repository(
            "11111111-1111-1111-1111-111111111111",
            "99999999-9999-9999-9999-999999999999",
        )

    assert route.called
    assert result is None


@pytest.mark.asyncio
async def test_get_media_repository_absent_from_existing_volume_group(mock_hmc):
    """An existing volume group without a repository is not a repository."""
    route = mock_hmc.get(
        "/rest/api/uom/VirtualIOServer/11111111-1111-1111-1111-111111111111/VolumeGroup/22222222-2222-2222-2222-222222220003"
    ).mock(return_value=httpx.Response(200, text=VG_ENTRY_WITHOUT_REPO))

    async with HMCClient(make_config()) as hmc:
        result = await hmc.get_media_repository(
            "11111111-1111-1111-1111-111111111111",
            "22222222-2222-2222-2222-222222220003",
        )

    assert route.called
    assert result is None


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [True, False])
async def test_list_optical_media(mock_hmc, present):
    xml = VG_ENTRY_WITH_REPO if present else VG_ENTRY_EMPTY_REPO
    route = mock_hmc.get(GROUP_PATH).respond(200, text=xml)
    async with HMCClient(make_config()) as hmc:
        media_list = await hmc.list_optical_media(VIOS, GROUP)
    assert route.called
    expected = [("media-1", "0.9063"), ("media-2", "0.9648")] if present else []
    assert [(m["MediaName"], m["Size"]) for m in media_list] == expected
    assert all("MediaType" not in m for m in media_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "xml"),
    [
        (200, VG_ENTRY_WITH_REPO.replace(">media-2<", "><")),
        (200, VG_ENTRY_WITHOUT_REPO),
        (204, ""),
        (404, ""),
    ],
)
async def test_list_optical_media_requires_complete_repository(mock_hmc, status, xml):
    mock_hmc.get(GROUP_PATH).respond(status, text=xml)
    async with HMCClient(make_config()) as hmc:
        with pytest.raises(HMCError):
            await hmc.list_optical_media(VIOS, GROUP)
