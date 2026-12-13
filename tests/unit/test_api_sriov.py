"""Public SR-IOV observations through mocked REST and SSH boundaries."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from conftest import assert_no_mutating_requests, live_fixture, mock_system_summaries
from ssh_streams import bounded_connection

from hmcpctl import api
from hmcpctl.ssh import sriov

pytestmark = pytest.mark.asyncio
SYSTEM = "11111111-1111-4111-8111-111111111111"
EMPTY = "No results were found."


@pytest.fixture
def client(mock_hmc):
    mock_system_summaries(mock_hmc, (SYSTEM, "sys-2", "operating"))
    config = api.HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "test",
            "password": "test",  # pragma: allowlist secret -- offline mock login
            "verify_ssl": True,
        }
    )
    return api.HMCClient(config)


def _capture(name):
    return live_fixture("cli-sriov-" + name + "-v11r2-p9")["stdout"]


def _commands(monkeypatch, *outputs):
    command = AsyncMock(side_effect=list(outputs))
    monkeypatch.setattr(sriov, "run_hmc_command", command)
    return command


def _environment():
    return [live_fixture("cli-lshmc-version-v11r2")["stdout"], "9009-42A"]


@pytest.fixture
def listings():
    return [
        _capture(name)
        for name in (
            "logport-eth",
            "logport-default",
            "physport-roce",
            "physport-ethc",
            "physport-eth",
        )
    ]


async def test_inventory(client, mock_hmc, monkeypatch, listings):
    command = _commands(
        monkeypatch, *_environment(), _capture("adapters"), *_environment(), *listings
    )
    async with client as hmc:
        adapters = await api.list_sriov_adapters(hmc, SYSTEM)
        ports = await api.list_sriov_logical_ports(hmc, "sys-2", "2")
        assert hmc.is_logged_on
    assert [(a.adapter_id, a.mode) for a in adapters.items] == [
        ("2", "sriov"),
        (None, "dedicated"),
    ]
    assert ports.capability == adapters.capability == "available"
    assert ports.selector == api.InventorySelector("2")
    assert len(ports.items) == 48
    assert ports.items[0] == api.SriovLogicalPort(
        "sys-2",
        "2",
        "0",
        "27008001",
        "1",
        "lpar-4",
        "100",
        Decimal(2),
        Decimal(100),
        None,
    )
    assert ports.items[5] == api.SriovLogicalPort(
        "sys-2",
        "2",
        "0",
        "27008005",
        "unconfigured",
        None,
        None,
        None,
        None,
        None,
    )
    assert_no_mutating_requests(mock_hmc)
    assert command.await_count == 10
    for call in command.await_args_list:
        assert call.args[0] is client.config
        assert call.kwargs == {"max_output_bytes": 1048576}
        assert call.args[1] == "lshmc -V" or " -m sys-2" in call.args[1]


async def test_capability_before_required_adapter(client, monkeypatch):
    version, model = _environment()
    _commands(monkeypatch, version, "9824-42A", version, "other", version, model)
    async with client as hmc:
        logical = await api.list_sriov_logical_ports(hmc, SYSTEM)
        adapter = await api.list_sriov_adapters(hmc, SYSTEM)
        for result in (logical, adapter):
            assert result.capability == "capability-unavailable"
            assert result.unavailable_reason and result.items == []
        with pytest.raises(ValueError, match="adapter_id"):
            await api.list_sriov_logical_ports(hmc, SYSTEM)


async def test_v10_filter(client, monkeypatch):
    _commands(
        monkeypatch,
        live_fixture("cli-lshmc-version")["stdout"],
        "8375-42A",
        live_fixture("cli-sriov-adapters")["stdout"],
    )
    async with client as hmc:
        result = await api.list_sriov_adapters(hmc, SYSTEM, "1")
        assert [a.adapter_id for a in result.items] == ["1"]


@pytest.mark.parametrize("index", range(5))
async def test_blank_listing(client, monkeypatch, listings, index):
    listings[index] = "  \n"
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2")


async def test_empty_listings(client, monkeypatch):
    _commands(monkeypatch, *_environment(), EMPTY, *_environment(), *([EMPTY] * 5))
    async with client as hmc:
        adapters = await api.list_sriov_adapters(hmc, SYSTEM)
        ports = await api.list_sriov_logical_ports(hmc, SYSTEM, "2")
    for result in (adapters, ports):
        assert result.capability == "available"
        assert result.items == [] and result.unavailable_reason is None


@pytest.mark.parametrize(
    ("old", "new"),
    [("21010020", "21010021"), ("dev-2", "dev-1")],
)
async def test_conflicting_adapter_modes(client, monkeypatch, old, new):
    data = _capture("adapters").replace(old, new)
    _commands(monkeypatch, *_environment(), data)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_adapters(hmc, SYSTEM, "2")


async def test_unresolved_slots_are_not_duplicates(client, monkeypatch):
    data = _capture("adapters")
    for value in ("21010020", "21010021", "dev-1", "dev-2"):
        data = data.replace(value, "null")
    _commands(monkeypatch, *_environment(), data)
    async with client as hmc:
        result = await api.list_sriov_adapters(hmc, SYSTEM)
    assert [item.adapter_id for item in result.items] == ["2", None]
    assert all(item.location_code is None for item in result.items)


@pytest.mark.parametrize("row", ["0", "02", "null", "2", "x", "２"])
async def test_bad_adapter_before_filter(client, monkeypatch, row):
    data = _capture("adapters").replace(
        "null,21010020,dedicated", f"{row},21010020,sriov"
    )
    _commands(monkeypatch, *_environment(), data)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_adapters(hmc, SYSTEM, "3")


@pytest.mark.parametrize(
    "args",
    [
        ("0",),
        ("2;exit",),
        ("2", "-1"),
        ("2", "1", "x"),
        ("2", None, "00000000"),
        ("2", None, "270080\ufb00"),
    ],
)
async def test_local_selector(client, monkeypatch, args, listings):
    command = _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(ValueError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, *args)
    assert command.await_count == 2


@pytest.mark.parametrize(
    ("index", "old", "new"),
    [
        (0, "Running,2", "Running,1"),
        (0, "27008001", "27008002"),
        (0, "27008001", "27008005"),
        (0, "27008001", "270080\ufb00"),
        (0, ",eth,0", ",eth,9"),
        (0, ",eth,0", ",other,0"),
        (0, ",eth,0,1,", ",eth,0,unconfigured,"),
        (0, ",2.0,100.0", ",2.0,1.0"),
        (0, ",2.0,100.0", ",0,100.0"),
        (0, ",2.0,100.0", ",NaN,100.0"),
        (0, ",2.0,100.0", ",2.0,101.0"),
        (0, "lpar-4,100", "lpar-4,bad"),
        (0, "lpar-4,100", "lpar-9,100"),
        (0, "lpar-4,100", "lpar-4,101"),
        (1, "adapter_id=2", "adapter_id=0"),
        (1, "adapter_id=2", "adapter_id=3"),
        (1, "adapter_id=2", "adapter_id=3,adapter_id=2"),
        (1, "adapter_id=2", "adapter_id=2,bare"),
        (1, "adapter_id=2", '"adapter_id=2'),
        (1, "27008005", "2700800A"),
        (1, "27008005", "missing"),
        (1, "27008005", "00000000"),
        (1, "unconfigured", "unconfigured,config_id=0"),
        (1, "unconfigured", "unconfigured,lpar_state=Running"),
        (1, "unconfigured", "unknown"),
        (1, "unconfigured", "unconfigured,lpar_name=other"),
        (1, "unconfigured", "unconfigured,phys_port_id=1"),
        (1, "unconfigured", "unconfigured,phys_port_id=bad"),
        (1, "-T1-S5", "-T1-S"),
        (1, "-T1-S5", "-T9-S5"),
        (3, "2,0,ethc", "2,1,ethc"),
        (3, "2,0,ethc", "1,0,ethc"),
        (3, "2,0,ethc", "2,0,eth"),
        (3, "2,0,ethc", "2,x,ethc"),
        (3, "-T1,", "-T2,"),
    ],
)
async def test_conflict_before_filter(client, monkeypatch, listings, index, old, new):
    assert old in listings[index]
    listings[index] = listings[index].replace(old, new, 1)
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2", "1", "27008004")


async def test_incomplete_owner_evidence(client, monkeypatch, listings):
    listings[0] = (
        listings[0]
        .replace("lpar-4,100", "lpar-4,null", 1)
        .replace("lpar-4,100", "null,100", 1)
    )
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        result = await api.list_sriov_logical_ports(hmc, SYSTEM, "2")
    assert [(port.owner_lpar, port.owner_lpar_id) for port in result.items[:3]] == [
        ("lpar-4", None),
        (None, "100"),
        ("lpar-4", "100"),
    ]


@pytest.mark.parametrize("source", ["configured", "default", "physical"])
async def test_missing_parent(client, monkeypatch, listings, source):
    if source == "configured":
        listings[0] = (
            listings[0]
            .replace("lpar-4,100", "null,null", 1)
            .replace(",eth,0,1,2.0,100.0", ",eth,null,1,null,", 1)
        )
        logical = "27008001"
    else:
        if source == "default":
            listings[1] = listings[1].split(",location_code=", 1)[0]
        else:
            listings[3] = listings[3].replace("<REDACTED-LOC>-P1-C2-T1", "null", 1)
        logical = "27008005"
    outputs = [*_environment(), *listings]
    _commands(monkeypatch, *(outputs * 3))
    async with client as hmc:
        result = await api.list_sriov_logical_ports(hmc, SYSTEM, "2", None, logical)
        (port,) = result.items
        assert port.physical_port_id is port.owner_lpar is port.owner_lpar_id is None
        assert port.capacity_percent is port.maximum_capacity_percent is None
        with pytest.raises(api.HMCCLIError, match="without physical_port_id"):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2", "1", logical)
        other = await api.list_sriov_logical_ports(hmc, SYSTEM, "2", "1", "27008003")
        assert [p.logical_port_id for p in other.items] == ["27008003"]


@pytest.mark.parametrize(
    ("second_adapter", "second_parent", "second_prefix"),
    [
        ("2", "1", "T1"),
        ("2", "0", "T2"),
        ("3", "0", "T1"),
    ],
)
async def test_conflicting_parent_claims(
    client, monkeypatch, listings, second_adapter, second_parent, second_prefix
):
    for port in ("T1", "T2"):
        listings[3] = listings[3].replace(f"<REDACTED-LOC>-P1-C2-{port}", "null")
    first, second = listings[1].splitlines()[:2]
    second = second.replace("adapter_id=2", f"adapter_id={second_adapter}").replace(
        "-T1-S7", f"-{second_prefix}-S7"
    )
    listings[1] = f"{first},phys_port_id=0\n{second},phys_port_id={second_parent}"
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2", "1", "27008005")


async def test_missing_locations_cannot_explain_multiple_prefixes(
    client, monkeypatch, listings
):
    listings[3] = listings[3].replace("<REDACTED-LOC>-P1-C2-T1", "null")
    listings[1] = listings[1].replace("-T1-S7", "-T9-S7")
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2")


async def test_sibling_claim_does_not_resolve_missing_parent(
    client, monkeypatch, listings
):
    listings[3] = listings[3].replace("<REDACTED-LOC>-P1-C2-T1", "null")
    listings[1] = listings[1].replace("unconfigured", "unconfigured,phys_port_id=0", 1)
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        result = await api.list_sriov_logical_ports(hmc, SYSTEM, "2", None, "27008007")
    (port,) = result.items
    assert port.physical_port_id is None


async def test_other_adapter(client, monkeypatch, listings):
    listings[1] = (
        listings[1]
        .replace("adapter_id=2", "adapter_id=3", 1)
        .replace("-C2-T1-S5", "-C3-T1-S5", 1)
    )
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        result = await api.list_sriov_logical_ports(hmc, SYSTEM, "2")
    assert len(result.items) == 47


async def test_v10_roce(client, monkeypatch):
    fixture = (
        Path(__file__).parents[1]
        / "fixtures/sriov/sriov-physport-granularity-v10r3.json"
    )
    physical = json.loads(fixture.read_text())["selection_cases"][0]["roce"]["stdout"]
    _commands(
        monkeypatch,
        live_fixture("cli-lshmc-version")["stdout"],
        "8375-42A",
        EMPTY,
        EMPTY,
        physical,
        EMPTY,
        EMPTY,
    )
    async with client as hmc:
        result = await api.list_sriov_logical_ports(hmc, SYSTEM, "1")
    assert result.items == [] and result.capability == "available"


async def test_level_conflict(client, monkeypatch, listings):
    listings[2], listings[4] = listings[4], listings[2]
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2")


async def test_duplicate_diagnostic(client, monkeypatch, listings):
    for port in ("0", "1"):
        listings[3] = listings[3].replace(f"2,{port},ethc", "2,marker,ethc")
    _commands(monkeypatch, *_environment(), *listings)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError) as error:
            await api.list_sriov_logical_ports(hmc, SYSTEM, "2")
    assert "marker" not in str(error.value)


@pytest.mark.parametrize(
    "bad", ["", "   ", "2,21010020,dedicated", "null,21010020,other"]
)
async def test_bad_adapter_listing(client, monkeypatch, bad):
    data = (
        _capture("adapters").replace("null,21010020,dedicated", bad)
        if bad.strip()
        else bad
    )
    _commands(monkeypatch, *_environment(), data)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError):
            await api.list_sriov_adapters(hmc, SYSTEM)


async def test_overflow(client, monkeypatch):
    connection, _ = bounded_connection(monkeypatch, b"x" * 524288, b"y" * 524289)
    async with client as hmc:
        with pytest.raises(api.HMCCLIError, match="exceeded 1048576 output bytes"):
            await api.list_sriov_adapters(hmc, SYSTEM)
    connection.abort.assert_called_once()
