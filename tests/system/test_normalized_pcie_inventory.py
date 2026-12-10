"""Behavior tests for normalized system-scoped PCIe inventories."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from conftest import live_fixture

from hmcpctl.config import HMCConfig
from hmcpctl.operations.virtualization.pcie import (
    SriovLogicalPortCapabilityError,
    list_dedicated_slots,
    list_sriov_adapters,
    list_sriov_logical_ports,
    list_sriov_physical_ports,
)
from hmcpctl.ssh.io_inventory import list_dedicated_pcie_slot_rows
from hmcpctl.ssh.transport import HMCCLIError


def _config() -> HMCConfig:
    return HMCConfig(
        host="hmc",
        user="user",
        password="password",  # pragma: allowlist secret
    )


def _hmc() -> SimpleNamespace:
    return SimpleNamespace(config=_config())


@pytest.mark.asyncio
async def test_dedicated_slot_reader_uses_the_admitted_projection() -> None:
    output = "drc_index,description,lpar_name\n21010003,PCIe slot,lpar1\n"
    with patch(
        "hmcpctl.ssh.io_inventory.run_hmc_command", AsyncMock(return_value=output)
    ) as run:
        rows = await list_dedicated_pcie_slot_rows(_config(), "sys one")

    run.assert_awaited_once_with(
        _config(),
        "lshwres -r io --rsubtype slot -m 'sys one' "
        "-F drc_index,description,lpar_name --header",
    )
    assert rows == [
        {"drc_index": "21010003", "description": "PCIe slot", "lpar_name": "lpar1"}
    ]


@pytest.mark.asyncio
async def test_dedicated_slot_reader_accepts_header_only_output() -> None:
    with patch(
        "hmcpctl.ssh.io_inventory.run_hmc_command",
        AsyncMock(return_value="drc_index,description,lpar_name\n"),
    ):
        assert await list_dedicated_pcie_slot_rows(_config(), "sys1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "wrong,description,lpar_name\n1,slot,lpar1\n",
        "drc_index,description,lpar_name\n1,slot\n",
    ],
)
async def test_dedicated_slot_reader_rejects_schema_drift(output: str) -> None:
    with (
        patch(
            "hmcpctl.ssh.io_inventory.run_hmc_command", AsyncMock(return_value=output)
        ),
        pytest.raises(
            HMCCLIError,
            match="dedicated PCIe slot inventory response did not match the expected "
            "drc_index,description,lpar_name fields: .*(header|columns)",
        ),
    ):
        await list_dedicated_pcie_slot_rows(_config(), "sys1")


@pytest.mark.asyncio
async def test_dedicated_slot_reader_treats_hmc_empty_result_as_no_slots() -> None:
    with patch(
        "hmcpctl.ssh.io_inventory.run_hmc_command",
        AsyncMock(return_value="No results were found.\n"),
    ):
        assert await list_dedicated_pcie_slot_rows(_config(), "sys1") == []


@pytest.mark.asyncio
async def test_dedicated_inventory_normalizes_identity_owner_and_unknowns() -> None:
    rows = [
        {"drc_index": "21010003", "description": "PCIe slot", "lpar_name": "lpar1"},
        {"drc_index": "21010004", "description": "", "lpar_name": ""},
        # `lshwres -F lpar_name` prints `null` for an unowned slot (V10R3 capture, #1195).
        {"drc_index": "21010005", "description": "PCIe slot", "lpar_name": "null"},
    ]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_dedicated_pcie_slot_rows",
            AsyncMock(return_value=rows),
        ),
    ):
        result = await list_dedicated_slots(_hmc(), "system-uuid")

    assert result.capability == "available"
    assert result.unavailable_reason is None
    assert result.system == "sys1"
    assert result.items[0].drc_index == "21010003"
    assert result.items[0].owner_lpar == "lpar1"
    assert result.items[0].availability is None
    assert result.items[1].description is None
    assert result.items[1].owner_lpar is None
    assert result.items[1].availability is None
    assert result.items[2].owner_lpar is None


@pytest.mark.asyncio
async def test_dedicated_inventory_reads_the_captured_slot_listing() -> None:
    capture = live_fixture("cli-io-slots")
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys-R1", None)),
        ),
        patch(
            "hmcpctl.ssh.io_inventory.run_hmc_command",
            AsyncMock(return_value=capture["stdout"]),
        ) as run,
    ):
        result = await list_dedicated_slots(_hmc(), "system-uuid")

    assert run.await_args.args[1] == capture["command"]
    owners = {item.drc_index: item.owner_lpar for item in result.items}
    assert len(owners) == 15
    assert {drc for drc, owner in owners.items() if owner is not None} == {
        "21020013",
        "21040015",
    }
    assert owners["21020013"] == "sys-R1-vios1"
    assert "null" not in owners.values()


@pytest.mark.asyncio
async def test_dedicated_inventory_rejects_blank_identity() -> None:
    rows = [{"drc_index": "", "description": "slot", "lpar_name": ""}]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_dedicated_pcie_slot_rows",
            AsyncMock(return_value=rows),
        ),
        pytest.raises(ValueError, match="drc_index"),
    ):
        await list_dedicated_slots(_hmc(), "sys1")


@pytest.mark.asyncio
async def test_dedicated_inventory_rejects_whitespace_identity_and_normalizes_optionals() -> (
    None
):
    rows = [{"drc_index": "   ", "description": " ", "lpar_name": "\t"}]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_dedicated_pcie_slot_rows",
            AsyncMock(return_value=rows),
        ),
        pytest.raises(ValueError, match="drc_index"),
    ):
        await list_dedicated_slots(_hmc(), "sys1")


@pytest.mark.asyncio
async def test_dedicated_inventory_normalizes_whitespace_optional_fields() -> None:
    rows = [{"drc_index": "21010004", "description": " ", "lpar_name": "\t"}]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_dedicated_pcie_slot_rows",
            AsyncMock(return_value=rows),
        ),
    ):
        result = await list_dedicated_slots(_hmc(), "sys1")

    assert result.items[0].description is None
    assert result.items[0].owner_lpar is None


@pytest.mark.asyncio
async def test_sriov_inventories_use_admitted_read_projections() -> None:
    resolver = AsyncMock(return_value=("sys1", None))
    adapter_rows = [
        {
            "adapter_id": "a1",
            "config_state": "sriov",
            "functional_state": "1",
            "phys_loc": "U1",
        }
    ]
    physical_rows = [
        {
            "adapter_id": "a1",
            "phys_port_id": "p2",
            "state": "1",
            "phys_port_loc": "U1-T2",
            "min_capacity": "1.0",
        }
    ]
    logical_rows = [
        {
            "adapter_id": "a1",
            "phys_port_id": "p2",
            "logical_port_id": "l5",
            "functional_state": "1",
            "lpar_name": "lpar",
            "lpar_id": "2",
            "capacity": "2.0",
            "max_capacity": "100.0",
        }
    ]
    with (
        patch("hmcpctl.operations.virtualization.pcie.resolve_ssh_names", resolver),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_adapter_rows",
            AsyncMock(return_value=adapter_rows),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=physical_rows),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_configured_logical_port_rows",
            AsyncMock(return_value=logical_rows),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_unconfigured_logical_port_rows",
            AsyncMock(
                return_value=[
                    {
                        "adapter_id": "a1",
                        "logical_port_id": "l3",
                        "location_code": "U1-T2-S3",
                    },
                    {
                        "adapter_id": "a1",
                        "logical_port_id": "l4",
                        "location_code": "U1-T2-S4",
                    },
                ]
            ),
        ),
    ):
        adapter = await list_sriov_adapters(_hmc(), "system-uuid", "a1")
        physical = await list_sriov_physical_ports(_hmc(), "system-uuid", "a1", "p2")
        logical = await list_sriov_logical_ports(
            _hmc(), "system-uuid", "a1", "p2", "l3"
        )

    for result in (adapter, physical, logical):
        assert result.capability == "available"
        assert len(result.items) == 1
        assert result.unavailable_reason is None
    assert adapter.selector.adapter_id == "a1"
    assert physical.selector.physical_port_id == "p2"
    assert logical.selector.logical_port_id == "l3"


@pytest.mark.asyncio
async def test_sriov_physical_inventory_normalizes_port_state() -> None:
    rows = [
        {
            "adapter_id": "a1",
            "phys_port_id": "p1",
            "state": "1",
            "phys_port_loc": "U1-T1",
            "min_eth_capacity_granularity": "0.25",
        },
        {
            "adapter_id": "a1",
            "phys_port_id": "p2",
            "state": "0",
            "phys_port_loc": "U1-T2",
        },
    ]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=rows),
        ),
    ):
        result = await list_sriov_physical_ports(_hmc(), "system-uuid", "a1")

    assert [port.availability for port in result.items] == ["up", "down"]
    assert [port.minimum_capacity_granularity_percent for port in result.items] == [
        Decimal("0.25"),
        None,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["", "2"])
async def test_sriov_physical_inventory_rejects_malformed_port_state(
    state: str,
) -> None:
    rows = [
        {
            "adapter_id": "a1",
            "phys_port_id": "p1",
            "state": state,
            "phys_port_loc": "U1-T1",
        }
    ]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=rows),
        ),
        pytest.raises(HMCCLIError, match="physical-port state"),
    ):
        await list_sriov_physical_ports(_hmc(), "system-uuid", "a1")


@pytest.mark.asyncio
async def test_sriov_physical_inventory_validates_unselected_port_state() -> None:
    rows = [
        {
            "adapter_id": "a1",
            "phys_port_id": "p1",
            "state": "1",
            "phys_port_loc": "U1-T1",
        },
        {
            "adapter_id": "a1",
            "phys_port_id": "p2",
            "state": "2",
            "phys_port_loc": "U1-T2",
        },
    ]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=rows),
        ),
        pytest.raises(HMCCLIError, match="physical-port state"),
    ):
        await list_sriov_physical_ports(_hmc(), "system-uuid", "a1", "p1")


@pytest.mark.asyncio
async def test_sriov_physical_inventory_rejects_both_empty_supported_levels() -> None:
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=[]),
        ),
        pytest.raises(SriovLogicalPortCapabilityError),
    ):
        await list_sriov_physical_ports(_hmc(), "system-uuid", "a1")


@pytest.mark.asyncio
async def test_sriov_physical_inventory_checks_environment_before_port_read() -> None:
    physical_rows = AsyncMock()
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(return_value=("V9R1", "8375-42A")),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            physical_rows,
        ),
    ):
        result = await list_sriov_physical_ports(_hmc(), "system-uuid", "a1")

    assert result.capability == "capability-unavailable"
    physical_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_unconfigured_logical_port_requires_unique_physical_parent() -> None:
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.read_sriov_environment",
            AsyncMock(
                return_value=("Version: 10\nRelease: 3\nService Pack: 1060", "8375-42A")
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_configured_logical_port_rows",
            AsyncMock(return_value=[]),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_unconfigured_logical_port_rows",
            AsyncMock(
                return_value=[
                    {
                        "adapter_id": "a1",
                        "logical_port_id": "l3",
                        "location_code": "unknown",
                    }
                ]
            ),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.list_sriov_physical_port_rows",
            AsyncMock(return_value=[]),
        ),
        pytest.raises(
            SriovLogicalPortCapabilityError, match="ambiguous physical-port parent"
        ),
    ):
        await list_sriov_logical_ports(_hmc(), "system-uuid", "a1")


@pytest.mark.asyncio
async def test_sriov_adapter_inventory_reads_a_dedicated_adapter_id_as_absent() -> None:
    # V10R3 prints `null` for a dedicated-mode adapter's adapter_id (#1202).
    output = live_fixture("cli-sriov-adapters")["stdout"]
    with (
        patch(
            "hmcpctl.operations.virtualization.pcie.resolve_ssh_names",
            AsyncMock(return_value=("sys-R1", None)),
        ),
        patch(
            "hmcpctl.operations.virtualization.pcie.require_sriov_read_environment",
            AsyncMock(),
        ),
        patch("hmcpctl.ssh.sriov.run_hmc_command", AsyncMock(return_value=output)),
    ):
        result = await list_sriov_adapters(_hmc(), "sys-R1")

    assert [(item.adapter_id, item.mode) for item in result.items] == [
        ("1", "sriov"),
        (None, "dedicated"),
    ]
