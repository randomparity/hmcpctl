"""Tests for hmc_modify_system: template builder, client method, and MCP tool."""

import httpx
import pytest
from conftest import make_config

from hmcpctl.client.core import HMCClient
from hmcpctl.documents.system import ManagedSystemPatch, build_managed_system_document

SYSTEM_UUID = "00000000-0000-0000-0000-000000000001"

SYSTEM_ENTRY = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<entry xmlns="http://www.w3.org/2005/Atom">
  <id>urn:uuid:{SYSTEM_UUID}</id>
  <title>ManagedSystem:newsysname</title>
  <content type="application/vnd.ibm.powervm.uom+xml">
    <ManagedSystem xmlns="http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/">
      <SystemName>newsysname</SystemName>
      <PowerOffPolicy>1</PowerOffPolicy>
    </ManagedSystem>
  </content>
</entry>
"""


# ------------------------------------------------------------------ #
# Template builder tests
# ------------------------------------------------------------------ #


def test_build_managed_system_document_rename():
    xml = build_managed_system_document(ManagedSystemPatch(new_name="prod-p9-01"))
    assert "<ManagedSystem" in xml
    assert "prod-p9-01" in xml
    assert "<SystemName" in xml


def test_build_managed_system_document_power_off_policy():
    xml = build_managed_system_document(ManagedSystemPatch(power_off_policy=1))
    assert '<PowerOffPolicy kb="CUD" kxe="false">1</PowerOffPolicy>' in xml


def test_build_managed_system_document_invalid_power_off_policy():
    with pytest.raises(ValueError, match="power_off_policy"):
        build_managed_system_document(ManagedSystemPatch(power_off_policy=2))


def test_build_managed_system_document_lpar_start_policy():
    xml = build_managed_system_document(
        ManagedSystemPatch(power_on_lpar_start_policy="autostart")
    )
    assert "<PowerOnLparStartPolicy" in xml
    assert "autostart" in xml


def test_build_managed_system_document_invalid_lpar_start_policy():
    with pytest.raises(ValueError, match="power_on_lpar_start_policy"):
        build_managed_system_document(
            ManagedSystemPatch(power_on_lpar_start_policy="always")
        )


def test_build_managed_system_document_mem_fields():
    xml = build_managed_system_document(
        ManagedSystemPatch(
            pend_mem_region_size=256,
            requested_num_sys_huge_pages=4,
            mem_mirroring_mode="sys_firmware_only",
        )
    )
    assert "<SystemMemoryConfiguration" in xml
    assert "256" in xml
    assert "4" in xml
    assert "sys_firmware_only" in xml


def test_build_managed_system_document_invalid_mem_mirroring_mode():
    with pytest.raises(ValueError, match="mem_mirroring_mode"):
        build_managed_system_document(ManagedSystemPatch(mem_mirroring_mode="weird"))


def test_build_managed_system_document_all_none_emits_metadata_only():
    xml = build_managed_system_document(ManagedSystemPatch())
    assert "<ManagedSystem" in xml
    assert "<Metadata>" in xml
    # No optional fields should appear
    assert "<SystemName" not in xml
    assert "<PowerOffPolicy" not in xml
    assert "<SystemMemoryConfiguration" not in xml


def test_build_managed_system_document_namespace():
    xml = build_managed_system_document(ManagedSystemPatch(new_name="x"))
    assert "http://www.ibm.com/xmlns/systems/power/firmware/uom/mc/2012_10/" in xml


# ------------------------------------------------------------------ #
# Client method test
# ------------------------------------------------------------------ #


@pytest.mark.asyncio
async def test_modify_managed_system(mock_hmc):
    route = mock_hmc.post(f"/rest/api/uom/ManagedSystem/{SYSTEM_UUID}").mock(
        return_value=httpx.Response(200, text=SYSTEM_ENTRY)
    )
    xml = build_managed_system_document(
        ManagedSystemPatch(new_name="newsysname", power_off_policy=1)
    )
    async with HMCClient(make_config()) as hmc:
        result = await hmc.modify_managed_system(SYSTEM_UUID, xml)
    assert route.called
    body = route.calls.last.request.content.decode()
    assert "newsysname" in body
    assert '<PowerOffPolicy kb="CUD" kxe="false">1</PowerOffPolicy>' in body
    assert result is not None
    assert result["Resource"]["SystemName"] == "newsysname"
