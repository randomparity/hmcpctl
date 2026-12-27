"""Virtual-network, client-adapter and VIOS-label scenarios for the live harness (#629).

ST2 reads the virtual-network inventory, the test partition's client adapters and
the VIOS Fibre Channel labels, and records each non-empty read through
`record_verified`. With an approved target set, it also records whether fresh reads
show that target. ST9 runs only in the `network` and `network-core` arms. On the
test partition, while it is Not Activated, it round-trips a test VLAN with a client network adapter, a
vSCSI and a vFC client adapter paired to the VIOS serving the partition, and that
VIOS's FC-port and vFC group labels. `network-core` stops after the VLAN and the
client network adapter, and needs the approved target.

Every ST9 scenario reads its own baseline and re-reads after each mutation.
The client-network scenario deletes only its independently verified fixture UUID;
storage scenarios delete only the UUID their own create returned, after the same
proof. Uncertain verification or cleanup records a manual-recovery row and stops
ST9: no later mutation runs.
"""

from __future__ import annotations

import csv
import re
import secrets
import shlex
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NoReturn

from fastmcp import Client

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.documents.native_records import build_attribute_record, build_filter
from hmcpctl.errors import HMCError
from hmcpctl.resource_identity import is_uuid
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent
from hmcpctl.xmlutil import leaf_text
from live_test import (
    network_labels,
    network_mappings,
    network_native,
    network_pairing,
    network_rest,
    network_target,
)
from live_test.network_rest import REMOTE_FIELDS as _REMOTE_FIELDS

from ..observation import Assertion, CallFailure
from ..results import entries
from ..results import resource as get_resource

if TYPE_CHECKING:
    from live_test.runner import RunState

INVENTORY_SUBTASK = 2
SUBTASK = 9
GROUP = "network"
#: The Ethernet round trip alone (#2541): no refusal test, storage adapter or label.
CORE_GROUP = "network-core"
CORE_TASKS = (INVENTORY_SUBTASK, SUBTASK)
CORE_RESULT = "test-results-network-core.json"
INVENTORY_SCENARIO = "st2-network-inventory"
NAME_PREFIX = "hmcpctl-live-"
#: The prefix of the run's VIOS labels. The HMC refuses a group label longer than
#: 16 characters (HSCLC3A4, V10R3 live run 2026-10-06), and the renamed label adds
#: "-r" to the prefix and 8 hex characters.
LABEL_PREFIX = "hmcl-"
#: Only probe this name after verifying its absence on the serving VIOS.
ABSENT_PORT = "fcs9999"
_READ_FAILED = Assertion("read-failed", False)
#: The client adapter types ST9 adds and removes on the test partition.
ROUND_TRIP_ADAPTER_TYPES = (
    "ClientNetworkAdapter",
    "VirtualSCSIClientAdapter",
    "VirtualFibreChannelClientAdapter",
)
_ADAPTER_TYPES = (
    "ClientNetworkAdapter",
    "VirtualSCSIClientAdapter",
    "VirtualFibreChannelClientAdapter",
    "VirtualNICDedicated",
)
_SCSI_FIELDS = "lpar_name,lpar_id,slot_num,adapter_type,remote_lpar_id,remote_slot_num"


def as_int(value: object) -> int | None:
    """An HMC integer field's value, or None when it is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def listed_vlans(data: Any) -> tuple[set[int], list[object]]:
    """Return the VLAN IDs a virtual-network listing names, and any it cannot parse."""
    vlans: set[int] = set()
    malformed: list[object] = []
    for entry in entries(data):
        resource = get_resource(entry)
        vlan = (
            resource.get("NetworkVLANID")
            or resource.get("VLANId")
            or resource.get("vlan_id")
        )
        if vlan is not None:
            parsed = as_int(vlan)
            if parsed is None:
                malformed.append(vlan)
            else:
                vlans.add(parsed)
    return vlans, malformed


def unused_vlan(used: set[int], start: int, end: int) -> int | None:
    """The first VLAN id in the configured range that no network uses."""
    return next((vlan for vlan in range(start, end + 1) if vlan not in used), None)


def _all(rows: list[Mapping[str, object]], check: Callable[[Mapping], bool]) -> bool:
    return bool(rows) and all(check(row) for row in rows)


def _vlan_in_range(entry: Mapping[str, object]) -> bool:
    vlan = as_int(get_resource(entry).get("NetworkVLANID"))
    return vlan is not None and 1 <= vlan <= 4094


def group_name(row: Mapping[str, object]) -> object:
    """A vFC group label row's name: its `name` column, else its first column."""
    if "name" in row:
        return row["name"]
    return next(iter(row.values()), None)


def _switch_id(entry: Mapping[str, object]) -> bool:
    return as_int(get_resource(entry).get("SwitchID")) is not None


def _identified(entry: Mapping[str, object]) -> bool:
    return bool(entry.get("UUID") or entry.get("uuid"))


def _eth_row(row: Mapping[str, object]) -> bool:
    return bool(row.get("lpar_name")) and as_int(row.get("port_vlan_id")) is not None


def _fc_row(row: Mapping[str, object]) -> bool:
    return all(row.get(key) for key in ("lpar_name", "adapter_type", "slot_num"))


def _fc_port_label_row(row: Mapping[str, object]) -> bool:
    return bool(row.get("name")) and bool(row.get("port_name"))


# ---------------------------------------------------------------------------
# ST2 — Network inventory
# ---------------------------------------------------------------------------


def _empty(state: RunState, tool: str, status: str, data: Any) -> bool:
    """Record an empty listing as non-promoting: it proves no row shape."""
    if status == "PASS" and isinstance(data, list) and not data:
        state.record(INVENTORY_SUBTASK, f"{tool} (empty)", status, data)
        return True
    return False


async def _inventory_network_resources(client: Client, state: RunState) -> None:
    system = state.config.system_name
    st, data = await state.call(
        client, "hmc_list_virtual_switches", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_virtual_switches", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_virtual_switches",
            operation="network.list_switches",
            scenario=INVENTORY_SCENARIO,
            assertions=[
                Assertion("switch-ids-integral", _all(entries(data), _switch_id))
            ]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )
    st, data = await state.call(
        client, "hmc_list_virtual_networks", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_virtual_networks", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_virtual_networks",
            operation="network.list_networks",
            scenario=INVENTORY_SCENARIO,
            assertions=[
                Assertion("vlan-ids-in-range", _all(entries(data), _vlan_in_range))
            ]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )
    st, data = await state.call(
        client, "hmc_list_network_bridges", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_network_bridges", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_network_bridges",
            operation="network.list_bridges",
            scenario=INVENTORY_SCENARIO,
            assertions=[
                Assertion("bridge-entries-identified", _all(entries(data), _identified))
            ]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )


async def _inventory_virtual_io(client: Client, state: RunState) -> None:
    system = state.config.system_name
    st, data = await state.call(
        client, "hmc_list_sea_adapters", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_sea_adapters", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_sea_adapters",
            operation="network.list_sea",
            scenario=INVENTORY_SCENARIO,
            assertions=[Assertion("eth-rows-parsed", _all(entries(data), _eth_row))]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )
    st, data = await state.call(client, "hmc_list_fc_ports", system_name_or_uuid=system)
    if not _empty(state, "hmc_list_fc_ports", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_fc_ports",
            operation="network.list_fc_ports",
            scenario=INVENTORY_SCENARIO,
            assertions=[Assertion("fc-rows-parsed", _all(entries(data), _fc_row))]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )


async def _inventory_labels(client: Client, state: RunState) -> None:
    system = state.config.system_name
    st, data = await state.call(
        client, "hmc_list_vios_fc_port_labels", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_vios_fc_port_labels", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_vios_fc_port_labels",
            operation="vios_label.list_fc_ports",
            scenario=INVENTORY_SCENARIO,
            assertions=[
                Assertion(
                    "fc-port-rows-parsed", _all(entries(data), _fc_port_label_row)
                )
            ]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )
    st, data = await state.call(
        client, "hmc_list_vios_vfc_group_labels", system_name_or_uuid=system
    )
    if not _empty(state, "hmc_list_vios_vfc_group_labels", st, data):
        state.record_verified(
            INVENTORY_SUBTASK,
            "hmc_list_vios_vfc_group_labels",
            operation="vios_label.list_vfc_groups",
            scenario=INVENTORY_SCENARIO,
            assertions=[
                Assertion(
                    "group-rows-parsed",
                    _all(entries(data), lambda row: bool(group_name(row))),
                )
            ]
            if st == "PASS"
            else [_READ_FAILED],
            cleanup="not-required",
            data=data,
        )


async def _inventory_adapters(client: Client, state: RunState) -> None:
    listed: list[Mapping[str, object]] = []
    readable = True
    for adapter_type in _ADAPTER_TYPES:
        st, data = await state.call(
            client,
            "hmc_list_adapters",
            lpar_name_or_uuid=state.config.lp3_name,
            adapter_type=adapter_type,
            system_name_or_uuid=state.config.system_name,
        )
        state.record(INVENTORY_SUBTASK, f"hmc_list_adapters ({adapter_type})", st, data)
        readable = readable and st == "PASS" and isinstance(data, list)
        listed.extend(entries(data))
    tool = "hmc_list_adapters (test partition, every type)"
    if readable and not listed:
        state.record(INVENTORY_SUBTASK, f"{tool} (empty)", "PASS", listed)
        return
    state.record_verified(
        INVENTORY_SUBTASK,
        tool,
        operation="adapter.list",
        scenario=INVENTORY_SCENARIO,
        assertions=[Assertion("adapter-entries-identified", _all(listed, _identified))]
        if readable
        else [_READ_FAILED],
        cleanup="not-required",
        data=listed,
    )


#: Ends the row label of each ST2 read for the approved target.
_TARGET_READ = " (approved target)"
#: The columns that show the test partition is applied and inactive.
_PARTITION_COLUMNS = "name,lpar_id,state,resource_config"


def partition_listing(system: str, lpar: str) -> str:
    """The command that lists the test partition's one row of those columns."""
    return (
        f"lssyscfg -r lpar -m {shlex.quote(system)} "
        f"--filter {shlex.quote(build_filter([('lpar_names', lpar)]))} "
        f"-F {_PARTITION_COLUMNS}"
    )


def core_target(
    text: object, system: object, partition: object
) -> network_target.Target:
    """The approved target of a `network-core` run on this system and partition."""
    target = network_target.configured(text) if isinstance(text, str) else None
    if target is None:
        raise ValueError(
            f"{CORE_GROUP} needs the approved target in {network_target.SETTING}"
        )
    if (target.system_name, target.partition_name) != (system, partition):
        raise ValueError(
            f"{network_target.SETTING} names another system or partition than the run"
        )
    return target


def _readings(
    console: object,
    system: object,
    listing: object,
    client: object,
    *listings: object,
) -> network_target.Readings:
    """The reads of the approved-target check, in the order `read_target` makes them."""
    lpars, vioses, switches, networks = listings
    return network_target.Readings(
        console=console,
        system=system,
        rows=_csv_rows(listing, _PARTITION_COLUMNS)
        if isinstance(listing, str)
        else None,
        client=client,
        lpars=lpars,
        vioses=vioses,
        switches=switches,
        networks=networks,
    )


def saved_target(document: Mapping[str, Any]) -> network_target.Target:
    """The target in a `network-core` results file, once its ST2 rows show it.

    Raises ValueError otherwise, with a text that can name private values.
    """
    config = document["config"]
    target = core_target(
        config["network_target_json"], config["system_name"], config["lp3_name"]
    )
    saved = [
        row["data"]
        for row in document["results"]
        if row["subtask"] == INVENTORY_SUBTASK and row["tool"].endswith(_TARGET_READ)
    ]
    network_target.check(target, _readings(*saved))
    return target


async def read_target(
    client: Client, state: RunState, keep: Callable[[str, tuple[str, Any]], Any]
) -> network_target.Readings:
    """Read what the approved-target check needs, with the tools ST9 uses.

    *keep* gets each tool's name and result and returns its data, or None for a
    failed read. It may raise `network_target.Refused` to end the reads.
    """
    system, lpar = state.config.system_name, state.config.lp3_name
    result = await state.call(client, "hmc_get_console_info")
    console = keep("hmc_get_console_info", result)
    result = await state.call(client, "hmc_get_system", system_name_or_uuid=system)
    managed = keep("hmc_get_system", result)
    command = partition_listing(system, lpar)
    result = await state.call(client, "hmc_run_command", cmd=command)
    listing = keep("hmc_run_command", result)
    result = await state.call(
        client, "hmc_get_lpar", system_name_or_uuid=system, lpar_name_or_uuid=lpar
    )
    partition = keep("hmc_get_lpar", result)
    result = await state.call(client, "hmc_list_lpars", system_name_or_uuid=system)
    lpars = keep("hmc_list_lpars", result)
    result = await state.call(client, "hmc_list_vios", system_name_or_uuid=system)
    vioses = keep("hmc_list_vios", result)
    result = await state.call(
        client, "hmc_list_virtual_switches", system_name_or_uuid=system
    )
    switches = keep("hmc_list_virtual_switches", result)
    result = await state.call(
        client, "hmc_list_virtual_networks", system_name_or_uuid=system
    )
    networks = keep("hmc_list_virtual_networks", result)
    return _readings(
        console, managed, listing, partition, lpars, vioses, switches, networks
    )


async def _inventory_target(client: Client, state: RunState) -> None:
    """Record whether fresh reads show the approved target, when one is set."""
    target = network_target.configured(state.config.network_target_json)
    if target is None:
        return

    def keep(tool: str, result: tuple[str, Any]) -> Any:
        status, data = result
        state.record(INVENTORY_SUBTASK, f"{tool}{_TARGET_READ}", status, data)
        return data if status == "PASS" else None

    status, verdict = "PASS", "fresh reads show the approved target"
    try:
        network_target.check(target, await read_target(client, state, keep))
    except (network_target.Refused, HMCError) as error:
        status, verdict = "FAIL", f"not the approved target: {error}"
    state.record(INVENTORY_SUBTASK, "network target", status, verdict)


async def inventory_network(client: Client, state: RunState) -> None:
    print("\n=== ST2: Network Inventory ===")
    await _inventory_network_resources(client, state)
    await _inventory_virtual_io(client, state)
    await _inventory_labels(client, state)
    await _inventory_adapters(client, state)
    await _inventory_target(client, state)


# ---------------------------------------------------------------------------
# ST9 — Round trips on the test partition and the VIOS serving it
# ---------------------------------------------------------------------------


class _Stop(Exception):
    """No further ST9 round trip may run; `reason` completes the SKIP row's note."""

    def __init__(self, what: str, reason: str = "a reversal was not confirmed"):
        super().__init__(what)
        self.reason = reason


class _SwitchMoved(_Stop):
    """The approved switch ID names another switch now, so a create was not sent."""


class _AdapterLeft(_Stop):
    """The run's own adapter, named by the text, stays in place, so its network must."""


@dataclass(frozen=True)
class _Boundary:
    """The test partition's id and the one VIOS serving it ("" when not one)."""

    lpar_id: str
    vios: str
    vios_id: str
    #: A virtual slot the test partition's own vSCSI client already uses ("" if none).
    used_slot: str = ""


Listing = dict[str, Mapping[str, object]]
#: UUID -> (VLAN, name), and with an approved target the switch reading.
Networks = dict[str, tuple[Any, ...]]


def _group_member(row: dict[str, str], boundary: _Boundary) -> bool:
    """Confirm the run's single serving VIOS in the HMC's header-driven listing."""
    expected = {
        "vios": f"{boundary.vios}/{boundary.vios_id}",
        "vios_names": boundary.vios,
        "vios_ids": boundary.vios_id,
        "resource": "vfc",
        "type": "include",
    }
    return bool({"vios", "vios_names"} & row.keys()) and all(
        row[key] == expected[key] for key in row.keys() & expected.keys()
    )


def _uuid(entry: Mapping[str, object]) -> str | None:
    value = entry.get("UUID") or entry.get("uuid")
    return value if isinstance(value, str) and value else None


def _by_uuid(data: Any) -> Listing | None:
    """A listing keyed by UUID; None when it is not a list of identified entries."""
    if not isinstance(data, list):
        return None
    keyed = {_uuid(entry): get_resource(entry) for entry in entries(data)}
    if None in keyed or len(keyed) != len(data):
        return None
    return {key: value for key, value in keyed.items() if key is not None}


def _csv_rows(text: str, fields: str) -> list[dict[str, str]] | None:
    """`-F` output as rows; None when a line does not have the requested columns."""
    names = fields.split(",")
    if text.strip() == "No results were found.":
        return []
    try:
        rows = [
            next(csv.reader([line], strict=True)) for line in text.splitlines() if line
        ]
    except csv.Error:
        return None
    if not rows or any(len(row) != len(names) for row in rows):
        return None
    return [dict(zip(names, row, strict=True)) for row in rows]


def _switch_reading(resource: Mapping, kind: str, system: str) -> tuple[Any, ...]:
    """The switch's checked (ID, UUID), or the listed ID and link when they are not one.

    Listed values keep a change visible, and never equal a checked pair.
    """
    try:
        return network_rest.switch_of(resource, kind, system)
    except ValueError:
        return tuple(
            repr(resource.get(field))
            for field in (
                "VswitchID",
                "AssociatedSwitch",
                "VirtualSwitchID",
                "AssociatedVirtualSwitch",
            )
        )


def _added_network(
    before: Networks, after: Networks, vlan: int, name: str, *switch: object
) -> str | None:
    """Return the single new UUID only if every earlier network is unchanged."""
    added = after.keys() - before.keys()
    if len(added) != 1 or not before.items() <= after.items():
        return None
    identity = next(iter(added))
    return identity if after[identity] == (vlan, name, *switch) else None


def _server_rows(
    rows: Sequence[Mapping[str, str]], vios_id: str
) -> frozenset[tuple[str, ...]]:
    return frozenset(
        tuple(str(row.get(key, "")) for key in _SCSI_FIELDS.split(","))
        for row in rows
        if str(row.get("lpar_id")) == vios_id and row.get("adapter_type") == "server"
    )


#: The fields that place a client adapter on a partition, slot, VLAN and server.
_PLACEMENT_FIELDS = (
    "VirtualSlotNumber",
    "PortVLANID",
    "RemoteLogicalPartitionID",
    "RemoteSlotNumber",
    "ConnectingPartitionID",
    "ConnectingVirtualSlotNumber",
    "LocalPartitionID",
)

_ETHERNET = "ClientNetworkAdapter"

#: A partition's adapters of one type: UUID -> placement.
Adapters = dict[str, tuple[Any, ...]]


def _placements(listed: Listing, system: str = "") -> Adapters:
    """Each adapter's placement, and its switch reading when `system` is given."""
    return {
        key: (
            *(str(resource.get(field, "")) for field in _PLACEMENT_FIELDS),
            *([_switch_reading(resource, _ETHERNET, system)] if system else []),
        )
        for key, resource in listed.items()
    }


def storage_placements(listed: Listing) -> Adapters:
    """Compare paired placements independently of UUID spelling."""
    return {resource_uuid_key(key): value for key, value in _placements(listed).items()}


def placement_drift(baseline: Adapters, after: Adapters | None) -> str:
    """What differs from the baseline.

    A new UUID is never named as the run's: ownership comes only from the run's own
    results, which name a storage fixture or a client network adapter left in place.
    """
    if after is None:
        return "the adapters could not be read; compare by hand with the baseline"
    fields = ", ".join(_PLACEMENT_FIELDS)
    new = sorted(k for k in after if k not in baseline)
    off = sorted(k for k in baseline if after.get(k) != baseline[k])
    return (
        f"new UUIDs {new} are not proven to be the run's: delete by hand only an "
        "adapter the run's results prove is its own (only a MANUAL RECOVERY REQUIRED row "
        "reporting an unconfirmed deletion, or a client network adapter that was not "
        "deleted, does; a row that says 'ownership not proven' may name an adapter left "
        "in place, but only by the UUID its creation reply claimed: leave that adapter "
        "alone unless REST shows this UUID now and not at the baseline, and both listings "
        "show the slot and server end of that reply); "
        f"restore each of {off} to its "
        f"baseline placement ({fields}) {[baseline[k] for k in off]}"
    )


def adapter_placements(data: Any) -> Adapters | None:
    """A `hmc_list_adapters` result as UUID -> placement; None when not a listing."""
    listed = _by_uuid(data)
    if listed is None or not _local_adapters(listed, lpar_id=None):
        return None
    return _placements(listed)


def _client_number(value: object) -> str | None:
    text = _network_text(value)
    return str(int(text)) if text and re.fullmatch(r"[0-9]{1,5}", text) else None


def _local_partition_matches(
    resource: Mapping[str, object], lpar_id: str | None
) -> bool:
    """Check the reported partition ID even if only the snapshot is available."""
    if "LocalPartitionID" not in resource:
        return True
    reported = _client_number(resource["LocalPartitionID"])
    return reported not in {None, "0"} and (lpar_id is None or reported == lpar_id)


def _network_keys(snapshot: Mapping[str, object] | None) -> dict[str, str] | None:
    if snapshot is None:
        return None
    keys: dict[str, str] = {}
    for value in snapshot:
        if not isinstance(value, str) or not is_uuid(value) or value.casefold() in keys:
            return None
        keys[value.casefold()] = value
    return keys


def _network_leaf(value: object) -> str | None:
    if isinstance(value, dict) and (
        set(value) != {"@attrs", "text"} or not isinstance(value.get("@attrs"), dict)
    ):
        return None
    text = leaf_text(value)
    return text if isinstance(text, str) else None


def _network_text(value: object) -> str | None:
    text = _network_leaf(value)
    return text.strip() if text is not None else None


def _trunked_switches(vioses: Iterable[Mapping[str, object]]) -> frozenset[int] | None:
    """The SwitchIDs a VIOS trunk adapter is on; None when a trunk adapter is unparsable."""
    found: set[int] = set()
    for vios in vioses:
        group = get_resource(vios).get("TrunkAdapters")
        if group in (None, ""):
            continue
        adapters = group.get("TrunkAdapter", []) if isinstance(group, Mapping) else None
        # A lone child element parses as a mapping, several as a list.
        if isinstance(adapters, Mapping):
            adapters = [adapters]
        if not isinstance(adapters, list):
            return None
        for adapter in adapters:
            if not isinstance(adapter, Mapping):
                return None
            switch = as_int(_network_text(adapter.get("VirtualSwitchID")))
            if switch is None:
                return None
            found.add(switch)
    return frozenset(found)


def _local_adapters(listed: Listing, lpar_id: str | None) -> bool:
    return all(
        isinstance(resource, Mapping) and _local_partition_matches(resource, lpar_id)
        for resource in listed.values()
    )


def _vlan_free(listed: Listing | None, vlan: int, lpar_id: str | None) -> bool:
    """Whether a client-adapter read proves no adapter is on `vlan`.

    An unparsable PortVLANID or TaggedVLANIDs proves nothing, so it reads as occupied.
    """
    if listed is None or not _local_adapters(listed, lpar_id):
        return False
    for resource in listed.values():
        port = as_int(_network_text(resource.get("PortVLANID")))
        tagged = _network_text(resource.get("TaggedVLANIDs", ""))
        if port is None or tagged is None:
            return False
        ids = [as_int(token) for token in tagged.replace(",", " ").split()]
        if port == vlan or vlan in ids or None in ids:
            return False
    return True


def _network_fixture(
    listed: Listing | None,
    baseline: Adapters,
    identity: object,
    vlan: int,
    switch: int,
    *,
    lpar_id: str,
    system: str = "",
    verified: tuple[int, str] | None = None,
) -> str | None:
    keys, original = _network_keys(listed), _network_keys(baseline)
    if (
        keys is None
        or original is None
        or not isinstance(identity, str)
        or not is_uuid(identity)
    ):
        return None
    wanted = identity.casefold()
    if wanted in original or set(keys) != set(original) | {wanted} or listed is None:
        return None
    if not _local_adapters(listed, lpar_id):
        return None
    placed = _placements(listed, system)
    if verified is not None and placed[keys[wanted]][-1] != verified:
        return None
    if any(placed[keys[key]] != baseline[original[key]] for key in original):
        return None
    resource = listed[keys[wanted]]
    if (
        as_int(_network_text(resource.get("PortVLANID"))) != vlan
        or as_int(_network_text(resource.get("VirtualSwitchID"))) != switch
    ):
        return None
    return keys[wanted]


def _client_assertions(
    added: str,
    new: list[Mapping[str, object]] | None,
    fields: tuple[str, str],
    pairing: tuple[str, str],
    collision_refused: bool | None,
    restored: bool,
    vios_side: bool,
) -> list[Assertion]:
    one = new is not None and len(new) == 1
    paired = (
        one
        and new is not None
        and tuple(str(as_int(new[0].get(field))) for field in fields) == pairing
    )
    collision = (
        []
        if collision_refused is None
        else [Assertion("slot-collision-refused", collision_refused)]
    )
    return [
        Assertion("adapter-added", one and added == "PASS"),
        Assertion("pairing-matches", paired),
        *collision,
        Assertion("adapters-equal-baseline", restored),
        Assertion("vios-side-unchanged", vios_side),
    ]


def _label_probe(
    system: str, vios: str, label: str, port: str | None = None
) -> tuple[str, str] | None:
    """Return the exact SSH command and the port or label named in its diagnostic."""
    try:
        if port is not None:
            operation = "s"
            record = build_attribute_record(
                [("resource", "fcport"), ("port_name", port), ("vios_names", vios)]
            )
            subject = port
        else:
            operation = "a"
            record = build_attribute_record(
                [("resource", "vfc"), ("vios_names", vios)], quoted={"vios_names"}
            )
            subject = label
    except HMCError:
        # An unrepresentable selector cannot prove a device refusal.
        return None
    command = (
        f"labelvios -m {shlex.quote(system)} -o {operation} -l {shlex.quote(label)} "
        f"-i {shlex.quote(record)}"
    )
    return command, subject


def _switch_name(switches: object, selected: int) -> str | None:
    """Bind a diagnostic to one switch, including the HMC's default display suffix."""
    if not isinstance(switches, list):
        return None
    names: dict[int, str] = {}
    for entry in switches:
        if not isinstance(entry, Mapping):
            return None
        resource = get_resource(entry)
        number = as_int(resource.get("SwitchID"))
        raw = _network_text(resource.get("SwitchName"))
        if number is None or number < 0 or number in names or not raw:
            return None
        name = raw.removesuffix("(Default)")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return None
        names[number] = name
    if len({value.casefold() for value in names.values()}) != len(names):
        return None
    return names.get(selected)


@dataclass(frozen=True)
class _DuplicateVlan:
    vlan: int
    switch_name: str | None


_Probe = str | int | tuple[str, str] | _DuplicateVlan
_LEGACY_CODE = r"HSCL(?!C3A2|3685)[A-Z0-9]{4} "


def _label_refused(
    tool: str, prefix: str, message: str, probe: tuple[str, str]
) -> bool:
    command, subject = probe
    prefix += f"SSH command {command!r} failed with exit status "
    if tool == "hmc_create_vios_vfc_group_label":
        if message == prefix + (
            f"1: HSCLC3A2 A VIOS group label with the name {subject} "
            "already exists on the managed system."
        ):
            return True
        response = f"label {subject} exists"
    elif tool == "hmc_set_vios_fc_port_label":
        response = f"port {subject} not found"
    else:
        return False
    refusal = r"[1-9][0-9]*: " + _LEGACY_CODE + re.escape(response) + r"\.?"
    return re.fullmatch(re.escape(prefix) + refusal, message) is not None


def _expected_refusal(
    tool: str,
    data: object,
    expected: _Probe,
    system_uuid: str,
    lpar_uuid: str,
) -> bool:
    if (
        not isinstance(data, CallFailure)
        or data.denied
        or data.exception_type != "ToolError"
    ):
        return False
    prefix = f"ToolError: Error calling tool '{tool}': "
    if tool == "hmc_delete_adapter":
        request = prefix + (
            f"DELETE /rest/api/uom/LogicalPartition/{lpar_uuid}/ClientNetworkAdapter/"
            f"{expected} failed (HTTP 404)"
        )
        return data.http_status == 404 and data.message in {
            request,
            request + ": REST000B The URL presented to the Management Console "
            "REST Web Services is not valid.",
        }
    if isinstance(expected, tuple):
        return _label_refused(tool, prefix, data.message, expected)
    return _put_refused(tool, data, expected, system_uuid, lpar_uuid)


def _put_refused(
    tool: str,
    data: CallFailure,
    expected: str | int | _DuplicateVlan,
    system_uuid: str,
    lpar_uuid: str,
) -> bool:
    resources = {
        "hmc_create_virtual_network": f"ManagedSystem/{system_uuid}/VirtualNetwork",
        "hmc_add_vscsi_adapter": f"LogicalPartition/{lpar_uuid}/VirtualSCSIClientAdapter",
        "hmc_add_vfc_adapter": f"LogicalPartition/{lpar_uuid}/VirtualFibreChannelClientAdapter",
    }
    if tool not in resources:
        return False
    prefix = (
        f"ToolError: Error calling tool '{tool}': "
        f"PUT /rest/api/uom/{resources[tool]} failed (HTTP {data.http_status}): "
    )
    if isinstance(expected, _DuplicateVlan) and tool == "hmc_create_virtual_network":
        if data.http_status == 500:
            return expected.switch_name is not None and data.message == prefix + (
                "REST019E Please find error details below\n"
                "[HSCL3685 A virtual network already exists for virtual switch "
                f"{expected.switch_name} and VLAN ID {expected.vlan}.\n]"
            )
        response = f"VLAN {expected.vlan} already in use"
    elif isinstance(expected, int) and tool in {
        "hmc_add_vscsi_adapter",
        "hmc_add_vfc_adapter",
    }:
        if data.http_status == 500:
            return tool == "hmc_add_vscsi_adapter" and data.message == prefix + (
                "REST0126 Please find error details below\n"
                "[More than one virtual adapter has been specified for virtual slot "
                f"number {expected}.  Please correct the configuration data and retry "
                "the command.\n]"
            )
        response = f"slot {expected} in use"
    else:
        return False
    refusal = _LEGACY_CODE + re.escape(response) + r"\.?"
    return (
        data.http_status in {400, 409}
        and re.fullmatch(re.escape(prefix) + refusal, data.message) is not None
    )


class _Arm:
    """One ST9 run: its calls, and the baselines it read for the final compare."""

    def __init__(self, client: Client, state: RunState) -> None:
        self.client = client
        self.state = state
        self.system = state.config.system_name
        self.lpar = state.config.lp3_name
        self.system_uuid = ""
        self.lpar_uuid = ""
        self.lpar_id = ""
        self.target = network_target.configured(state.config.network_target_json)
        #: The approved switch's ID and UUID, once the approved-target check passed.
        self.switch: tuple[int, str] | None = None
        self.vioses: object = None
        self.owners: network_rest.Owners | None = None
        #: Tool data the approved-target check reads, by its reading name.
        self.seen: dict[str, object] = {}
        self.switch_name: str | None = None
        self.tag = secrets.token_hex(4)
        self.mapping_baseline: dict[str, Any] | None = None
        self.baselines: dict[str, tuple[Callable[[], Any], object]] = {}

    @property
    def bound(self) -> str:
        """The system whose switch links are checked; "" without an approved target."""
        return self.system_uuid if self.target else ""

    @property
    def verified(self) -> tuple[tuple[int, str], ...]:
        """The switch pair a new network must show; empty without an approved target."""
        return () if self.switch is None else (self.switch,)

    @property
    def frame(self) -> str:
        """The system as Ethernet calls name it: a UUID with an approved target."""
        return self.bound or self.system

    @property
    def guest(self) -> str:
        """The partition as Ethernet calls name it: a UUID with an approved target."""
        return self.lpar_uuid if self.target else self.lpar

    def hint(self, what: str) -> str:
        """The verified target to inspect *what* on; a name may mean another by now."""
        if self.switch is None:
            return ""
        return (
            f"; on system {self.frame}, partition {self.guest}, compare the "
            f"switch link of {what} with {self.switch}"
        )

    def skip(self, tool: str, reason: str) -> None:
        self.state.skip(SUBTASK, tool, reason)

    def note(
        self,
        label: str,
        tool: str,
        result: tuple[str, Any],
        *,
        probe: _Probe | None = None,
    ) -> str:
        """Record one call's row and return its status."""
        status, data = result
        if (
            probe is not None
            and status == "FAIL"
            and _expected_refusal(tool, data, probe, self.system_uuid, self.lpar_uuid)
        ):
            # This records only the device refusal. The verified scenario separately
            # requires an unchanged independent readback before it can pass.
            self.state.record(
                SUBTASK, f"{tool} ({label})", "PASS", data, "device refused probe"
            )
            return "REFUSED"
        self.state.record(SUBTASK, f"{tool} ({label})", status, data)
        return status

    def data(self, label: str, tool: str, result: tuple[str, Any]) -> Any:
        """Record one read's row and return its data, or None when it failed."""
        return result[1] if self.note(label, tool, result) == "PASS" else None

    def manual(self, what: str, command: str) -> NoReturn:
        self.state.record(
            SUBTASK,
            "network round trip",
            "FAIL",
            f"MANUAL RECOVERY REQUIRED: {what} ({command})",
        )
        raise _Stop(what)

    def baseline(self, label: str, reread: Callable[[], Any], value: object) -> None:
        self.baselines[label] = (reread, value)

    async def compare_baselines(self) -> None:
        for label, (reread, value) in self.baselines.items():
            now = await reread()
            same = now == value
            self.state.record(
                SUBTASK,
                f"network baseline compare ({label})",
                "PASS" if same else "FAIL",
                None if same else {"baseline": repr(value), "now": repr(now)},
            )

    # -- reads ---------------------------------------------------------------

    async def command(
        self, label: str, cmd: str, *, keep_lines: bool = False
    ) -> str | None:
        result = await self.state.call(self.client, "hmc_run_command", cmd=cmd)
        status, data = result
        if keep_lines and status == "PASS" and isinstance(data, str):
            # RunState truncates scalar text. Keep the complete label evidence.
            self.note(
                label, "hmc_run_command", (status, data.splitlines(keepends=True))
            )
            return data
        text = self.data(label, "hmc_run_command", result)
        return text if isinstance(text, str) else None

    async def networks(self, label: str) -> Networks | None:
        """The system's virtual networks by UUID; None if unreadable."""
        result = await self.state.call(
            self.client, "hmc_list_virtual_networks", system_name_or_uuid=self.frame
        )
        data = self.seen["networks"] = self.data(
            label, "hmc_list_virtual_networks", result
        )
        keyed = _by_uuid(data)
        if keyed is None or _network_keys(keyed) is None:
            return None
        networks = {}
        for key, resource in keyed.items():
            vlan = as_int(resource.get("NetworkVLANID"))
            if vlan is None:
                return None
            networks[key] = (vlan, str(resource.get("NetworkName", "")))
            if self.bound:
                kind = network_rest.NETWORK
                networks[key] += (_switch_reading(resource, kind, self.bound),)
        return networks

    async def adapter_data(self, adapter_type: str, label: str) -> Any:
        ethernet = adapter_type == _ETHERNET
        result = await self.state.call(
            self.client,
            "hmc_list_adapters",
            lpar_name_or_uuid=self.guest if ethernet else self.lpar,
            adapter_type=adapter_type,
            system_name_or_uuid=self.frame if ethernet else self.system,
        )
        return self.data(f"{adapter_type}, {label}", "hmc_list_adapters", result)

    def storage_listing(self, adapter_type: str, data: object) -> Listing:
        """The checked REST listing. Raises ValueError with what is wrong."""
        if data is None:
            raise ValueError("the REST listing failed")
        return network_rest.adapters(data, adapter_type, self.owners)

    async def adapters(self, adapter_type: str, label: str) -> Listing | None:
        data = await self.adapter_data(adapter_type, label)
        if adapter_type not in _REMOTE_FIELDS:
            return _by_uuid(data)
        try:
            return self.storage_listing(adapter_type, data)
        except ValueError:
            return None

    async def placements(self, adapter_type: str, label: str) -> Adapters | None:
        """The partition's adapters of a type, each with its slot and pairing."""
        listed = await self.adapters(adapter_type, label)
        if listed is None or not _local_adapters(listed, self.lpar_id):
            return None
        if adapter_type in _REMOTE_FIELDS:
            return storage_placements(listed)
        return _placements(listed, self.bound)

    def fixture(
        self,
        listed: Listing | None,
        baseline: Adapters,
        identity: object,
        vlan: int,
        switch: int,
    ) -> str | None:
        """The UUID of the run's own adapter when `listed` proves it, else None."""
        return _network_fixture(
            listed,
            baseline,
            identity,
            vlan,
            switch,
            lpar_id=self.lpar_id,
            system=self.bound,
            verified=self.switch,
        )

    async def confirm_switch(self, label: str) -> None:
        """Stop before a write if the approved switch ID now names another switch."""
        if self.target is None or self.switch is None:
            return
        result = await self.state.call(
            self.client, "hmc_list_virtual_switches", system_name_or_uuid=self.frame
        )
        listing = self.data(f"before {label}", "hmc_list_virtual_switches", result)
        try:
            network_target.check_switch(self.target, listing, self.switch[1])
        except network_target.Refused as error:
            self.refused(error)
            reason = "the approved switch moved"
            raise _SwitchMoved(reason, reason) from None

    async def partition_unchanged(self, label: str) -> bool:
        """Whether fresh reads show the same test partition, inactive and applied."""
        listing = await self.command(
            f"partition state, {label}", partition_listing(self.system, self.lpar)
        )
        result = await self.state.call(
            self.client,
            "hmc_get_lpar",
            system_name_or_uuid=self.frame,
            lpar_name_or_uuid=self.guest,
        )
        data = self.data(label, "hmc_get_lpar", result)
        try:
            network_target.check_partition(
                _csv_rows(listing or "", _PARTITION_COLUMNS),
                data,
                system=(self.system, self.system_uuid),
                partition=(self.lpar, self.lpar_uuid, self.lpar_id),
            )
        except network_target.Refused as error:
            self.state.record(
                SUBTASK, f"network partition ({label})", "FAIL", str(error)
            )
            return False
        return True

    def refused(self, error: network_target.Refused) -> None:
        self.state.record(
            SUBTASK, "network target", "FAIL", f"not the approved target: {error}"
        )

    async def scsi_rows(
        self,
        label: str,
        *,
        keep_lines: bool = False,
        added: tuple[str, str] | None = None,
    ) -> list[dict[str, str]] | None:
        """The vSCSI listing; None when its read failed. Raises BadListing."""
        status, data = await self.state.call(
            self.client,
            "hmc_run_command",
            cmd="lshwres -r virtualio --rsubtype scsi --level lpar "
            f"-m {shlex.quote(self.system)} -F {_SCSI_FIELDS}",
        )
        rows, bad = None, None
        if status == "PASS" and isinstance(data, str):
            try:
                rows = network_native.checked(_csv_rows(data, _SCSI_FIELDS), added)
            except network_native.BadListing as error:
                bad = error
            if keep_lines or bad:
                # RunState truncates scalar text. Keep the complete evidence.
                data = data.splitlines(keepends=True)
        self.note(f"vSCSI adapters, {label}", "hmc_run_command", (status, data))
        if bad:
            raise bad
        return rows

    async def slot_inventory(
        self, adapter_type: str, label: str, added: tuple[str, str] | None = None
    ) -> list[dict[str, str]] | None:
        """One kind's native listing; None when its read failed. Raises BadListing."""
        if adapter_type == "VirtualSCSIClientAdapter":
            # Recovery finds no other copy of the listing after an add.
            return await self.scsi_rows(label, keep_lines=bool(added), added=added)
        status, data = await self.state.call(
            self.client, "hmc_list_fc_ports", system_name_or_uuid=self.system
        )
        self.note(f"vFC adapters, {label}", "hmc_list_fc_ports", (status, data))
        if status == "PASS":
            return network_native.checked(data, added)
        if isinstance(data, CallFailure) and network_native.refused(data.message):
            raise network_native.BadListing(data.message)
        return None

    async def selectable(
        self, reading: Awaitable[list[dict[str, str]] | None]
    ) -> list[dict[str, str]] | None:
        """Stop ST9 at a bad native listing, before anything is taken from it."""
        try:
            return await reading
        except network_native.BadListing as error:
            self.manual(
                f"bad native adapter listing: {error}",
                "inspect the adapter slots on the HMC; ST9 took no slot from it",
            )

    async def server_rows(
        self, adapter_type: str, vios_id: str, label: str
    ) -> frozenset[tuple[str, ...]] | None:
        """The VIOS's server adapters of the client type's kind, as comparable rows."""
        try:
            rows = await self.slot_inventory(adapter_type, label)
        except network_native.BadListing:
            return None
        return None if rows is None else _server_rows(rows, vios_id)

    def compare(
        self,
        adapter_type: str,
        boundary: _Boundary,
        rows: list[dict[str, str]],
        listed: Listing,
    ) -> network_pairing.Agreed:
        """What the native and the REST listing agree on. Raises Disagreement."""
        if self.owners is None:
            raise network_pairing.Disagreement("no REST owner inventory")
        return network_pairing.compare(
            adapter_type,
            self.owners,
            (boundary.lpar_id, self.lpar),
            (boundary.vios_id, boundary.vios),
            rows,
            listed,
        )

    async def mappings(self, boundary: _Boundary, tool: str) -> bool:
        try:
            current = await network_mappings.read(
                self.system_uuid,
                self.lpar_uuid,
                boundary.lpar_id,
                boundary.vios,
                boundary.vios_id,
            )
        except (ValueError, HMCError, OSError):
            self.state.record(SUBTASK, tool, "FAIL", "Unreadable ST9 mapping inventory")
            return False
        self.state.record(SUBTASK, tool, "PASS", current)
        if self.mapping_baseline is None:
            self.mapping_baseline = current
        return self.mapping_baseline == current

    async def label_owner(self, boundary: _Boundary, label: str) -> bool:
        """Reconcile the saved owner, fresh inventories and serving vSCSI rows."""
        phase = f"label owners, {label}"
        system = await self.state.call(
            self.client, "hmc_get_system", system_name_or_uuid=self.system
        )
        client = await self.state.call(
            self.client,
            "hmc_get_lpar",
            system_name_or_uuid=self.system,
            lpar_name_or_uuid=self.lpar,
        )
        lpars = await self.state.call(
            self.client, "hmc_list_lpars", system_name_or_uuid=self.system
        )
        vioses = await self.state.call(
            self.client, "hmc_list_vios", system_name_or_uuid=self.system
        )
        system_data = self.data(phase, "hmc_get_system", system)
        client_data = self.data(phase, "hmc_get_lpar", client)
        lpar_data = self.data(phase, "hmc_list_lpars", lpars)
        vios_data = self.data(phase, "hmc_list_vios", vioses)
        owners = self.owners
        if owners is None or self.mapping_baseline is None:
            return False
        try:
            parent = network_rest.system_identity(system_data, self.system)
            identity = network_rest.client_identity(
                client_data, self.system, self.system_uuid, self.lpar, boundary.lpar_id
            )
            current = network_rest.owners(
                self.system, self.system_uuid, self.lpar, lpar_data, vios_data
            )
            if resource_uuid_key(parent) != resource_uuid_key(self.system_uuid):
                return False
            if owners != current or resource_uuid_key(identity) != owners.client:
                return False
            if not network_labels.serving_owner(
                owners, self.mapping_baseline, boundary.vios, boundary.vios_id
            ):
                return False
        except ValueError:
            return False
        return await self.serving_vios_matches(boundary, phase, owners)

    async def serving_vios_matches(
        self, boundary: _Boundary, phase: str, owners: network_rest.Owners
    ) -> bool:
        """Both ends of each serving connection must identify the selected VIOS."""
        try:
            rows = await self.scsi_rows(phase, keep_lines=True)
        except network_native.BadListing:
            return False
        known = [(str(number), name) for number, name in owners.server_names.items()]
        known.append((boundary.lpar_id, self.lpar))
        if not rows or not _virtual_slots_consistent(rows, known_partitions=known):
            return False
        servers = {
            (row["lpar_id"], row["slot_num"], row["remote_slot_num"])
            for row in rows
            if row["adapter_type"] == "server"
            and row["remote_lpar_id"] == boundary.lpar_id
        }
        clients = {
            (row["remote_lpar_id"], row["remote_slot_num"], row["slot_num"])
            for row in rows
            if row["adapter_type"] == "client" and row["lpar_id"] == boundary.lpar_id
        }
        return servers == clients and {number for number, _, _ in servers} == {
            boundary.vios_id
        }

    async def label_inventory(
        self, boundary: _Boundary, label: str
    ) -> network_labels.Inventory | None:
        ports = await self.state.call(
            self.client,
            "hmc_list_vios_fc_port_labels",
            system_name_or_uuid=self.system,
            vios_name=boundary.vios,
        )
        port_data = self.data(
            f"FC-port labels, {label}", "hmc_list_vios_fc_port_labels", ports
        )
        groups = await self.state.call(
            self.client,
            "hmc_list_vios_vfc_group_labels",
            system_name_or_uuid=self.system,
        )
        group_data = self.data(
            f"vFC group labels, {label}", "hmc_list_vios_vfc_group_labels", groups
        )
        names = await self.command(
            f"group names, {label}",
            f"lslabelvios -r group -m {shlex.quote(self.system)} -F name,resource",
            keep_lines=True,
        )
        if not await self.label_owner(boundary, label) or self.owners is None:
            return None
        try:
            rows = network_labels.groups(group_data, self.owners)
            network_labels.confirm_groups(
                rows,
                _csv_rows(names or "", "name,resource"),
                f"{LABEL_PREFIX}{self.tag}",
            )
            return network_labels.ports(
                port_data, boundary.vios, boundary.vios_id
            ), rows
        except (ValueError, TypeError):
            return None

    # -- preconditions -------------------------------------------------------

    async def resolve_rest_targets(self, boundary: _Boundary) -> bool:
        """Resolve the parent of each negative REST probe before any mutation."""
        system = await self.state.call(
            self.client, "hmc_get_system", system_name_or_uuid=self.system
        )
        self.seen["system"] = system[1]
        self.system_uuid = self.probe_target("hmc_get_system", system)
        if not self.system_uuid:
            return False
        partition = await self.state.call(
            self.client,
            "hmc_get_lpar",
            system_name_or_uuid=self.system,
            lpar_name_or_uuid=self.lpar,
        )
        self.seen["client"] = partition[1]
        self.lpar_id = boundary.lpar_id
        self.lpar_uuid = self.probe_target("hmc_get_lpar", partition)
        return bool(self.lpar_uuid)

    def probe_target(self, tool: str, result: tuple[str, Any]) -> str:
        status, data = result
        try:
            if status != "PASS":
                raise ValueError("Unavailable REST probe")
            if tool == "hmc_get_system":
                identity = network_rest.system_identity(data, self.system)
            else:
                identity = network_rest.client_identity(
                    data, self.system, self.system_uuid, self.lpar, self.lpar_id
                )
        except ValueError:
            self.state.record(
                SUBTASK, tool, "FAIL", data, "cannot identify REST probe target"
            )
            return ""
        self.state.record(SUBTASK, tool, "PASS", data)
        return identity

    async def storage_owners(self) -> None:
        """Admit the paired exercises only with readable scoped REST owners."""
        result = await self.state.call(
            self.client, "hmc_list_lpars", system_name_or_uuid=self.system
        )
        lpars = self.data("paired owners", "hmc_list_lpars", result)
        try:
            owners = network_rest.owners(
                self.system, self.system_uuid, self.lpar, lpars, self.vioses
            )
            if (
                owners.client != resource_uuid_key(self.lpar_uuid)
                or str(owners.number) != self.lpar_id
            ):
                raise ValueError("REST client differs from the selected partition")
        except ValueError:
            self.manual(
                "inconsistent REST partition inventory",
                "inspect the system, partition and VIOS owners before pairing",
            )
        self.owners = owners

    async def find_boundary(self, *, serving: bool = True) -> _Boundary | None:
        """Require one inactive, applied target before looking up its serving VIOS."""
        listing = await self.command(
            "test partition", partition_listing(self.system, self.lpar)
        )
        rows = self.seen["rows"] = _csv_rows(listing or "", _PARTITION_COLUMNS)
        if (
            not rows
            or len(rows) != 1
            or rows[0]["name"] != self.lpar
            or not re.fullmatch(r"[1-9][0-9]{0,4}", rows[0]["lpar_id"])
            or rows[0]["state"] != "Not Activated"
            or rows[0]["resource_config"] != "1"
        ):
            self.skip(
                "network preconditions",
                f"{self.lpar} needs one Not Activated row with resource_config=1",
            )
            return None
        lpar_id = rows[0]["lpar_id"]
        if not serving:
            return _Boundary(lpar_id, "", "")
        rows = await self.selectable(self.scsi_rows("serving VIOS"))
        servers = {
            (row["lpar_name"], row["lpar_id"])
            for row in rows or []
            if row["adapter_type"] == "server" and row["remote_lpar_id"] == lpar_id
        }
        if len(servers) != 1:
            self.skip(
                "network preconditions",
                f"{self.lpar} needs exactly one VIOS with a vSCSI server adapter "
                "toward it; only the VLAN round trip and the refusal tests run",
            )
            return _Boundary(lpar_id, "", "")
        ((vios, vios_id),) = servers
        used = sorted(
            (
                row["slot_num"]
                for row in rows or []
                if row["adapter_type"] == "client" and row["lpar_id"] == lpar_id
            ),
            key=lambda slot: as_int(slot) or 0,
        )
        return _Boundary(lpar_id, vios, vios_id, used[0] if used else "")

    # -- (a) VLAN and client network adapter --------------------------------

    async def vlan_baseline(self) -> tuple[Networks, int, int, Adapters] | None:
        """The network set, the test VLAN and trunked switch, and the partition's CNAs."""
        baseline = await self.networks("baseline")
        result = await self.state.call(
            self.client, "hmc_list_virtual_switches", system_name_or_uuid=self.frame
        )
        switches = self.data("baseline", "hmc_list_virtual_switches", result)
        result = await self.state.call(
            self.client, "hmc_list_vios", system_name_or_uuid=self.system
        )
        vioses = self.data("trunk adapters", "hmc_list_vios", result)
        self.vioses = vioses
        clients = await self.adapters("ClientNetworkAdapter", "baseline")
        if clients is not None and not _local_adapters(clients, self.lpar_id):
            self.manual(
                "client network inventory contradicts the target partition",
                "verify the partition and its adapters before any mutation",
            )
        target = await self.approved_target(switches, vioses)
        if baseline is None or switches is None or clients is None:
            self.skip("hmc_create_virtual_network", "the baseline could not be read")
            return None
        chosen = (
            (target.vlan_id, target.switch_id)
            if target
            else self.search_target(baseline, switches, vioses)
        )
        if chosen is None:
            return None
        vlan, switch = chosen
        cna = _placements(clients, self.bound)
        self.switch_name = _switch_name(switches, switch)
        self.state.artifacts.test_vlan_id = vlan
        self.state.artifacts.test_vswitch_id = switch
        self.baseline("networks", lambda: self.networks("final"), baseline)
        self.baseline(
            f"{self.lpar} ClientNetworkAdapter",
            lambda: self.placements("ClientNetworkAdapter", "final"),
            cna,
        )
        return baseline, vlan, switch, cna

    async def approved_target(
        self, switches: object, vioses: object
    ) -> network_target.Target | None:
        """The approved target once every reading shows it, or None when none is set.

        Raises `network_target.Refused` before ST9's first write.
        """
        target = self.target
        if target is None:
            return None
        phase = "approved target"
        result = await self.state.call(self.client, "hmc_get_console_info")
        console = self.data(phase, "hmc_get_console_info", result)
        result = await self.state.call(
            self.client, "hmc_list_lpars", system_name_or_uuid=self.system
        )
        lpars = self.data(phase, "hmc_list_lpars", result)
        switch_uuid = network_target.check(
            target,
            network_target.Readings(
                console=console,
                lpars=lpars,
                vioses=vioses,
                switches=switches,
                **self.seen,
            ),
        )
        self.switch = target.switch_id, switch_uuid
        return target

    def search_target(
        self, baseline: Networks, switches: object, vioses: object
    ) -> tuple[int, int] | None:
        """The first unused VLAN of the range and the lowest switch with a VIOS trunk."""
        config = self.state.config
        vlan = unused_vlan(
            {vlan for vlan, _ in baseline.values()},
            config.vlan_range_start,
            config.vlan_range_end,
        )
        if vlan is None:
            self.skip("hmc_create_virtual_network", "no unused VLAN in the range")
            return None
        trunked = None if vioses is None else _trunked_switches(entries(vioses))
        if trunked is None:
            self.skip(
                "hmc_create_virtual_network", "VIOS trunk adapters could not be read"
            )
            return None
        ids = {as_int(get_resource(e).get("SwitchID")) for e in entries(switches)}
        switch = min(trunked & ids, default=None)
        if switch is None:
            self.skip(
                "hmc_create_virtual_network",
                "no virtual switch carries a VIOS trunk adapter",
            )
            return None
        return vlan, switch

    async def create_network(
        self, label: str, name: str, vlan: int, switch: int
    ) -> str:
        await self.confirm_switch(label)
        result = await self.state.call(
            self.client,
            "hmc_create_virtual_network",
            system_name_or_uuid=self.frame,
            name=name,
            vlan_id=vlan,
            virtual_switch_id=switch,
            tagged=False,
        )
        probe = (
            _DuplicateVlan(vlan, self.switch_name)
            if label == "duplicate VLAN"
            else None
        )
        return self.note(label, "hmc_create_virtual_network", result, probe=probe)

    async def add_run_network(
        self, baseline: Networks, name: str, vlan: int, switch: int
    ) -> tuple[str, Networks | None]:
        """Create the run's network. Return the reply's status and the proven inventory."""
        created = await self.create_network("create", name, vlan, switch)
        current = await self.networks("after create")
        if current == baseline:
            return created, baseline
        if current is None:
            self.manual(
                "unreadable network inventory",
                f"inspect networks before cleanup{self.hint(name)}",
            )
        identity = _added_network(baseline, current, vlan, name, *self.verified)
        if identity is None:
            return created, None
        self.state.artifacts.test_network_uuid = identity
        return created, current

    async def vlan_round_trip(self) -> tuple[int, int] | None:
        """Add and remove a network and a client adapter on it, without a refusal test.

        Returns the VLAN and switch once both are shown removed again, or None when the
        round trip was skipped or its create refused.
        """
        found = await self.vlan_baseline()
        if found is None:
            return None
        baseline, vlan, switch, cna = found
        name = f"{NAME_PREFIX}vlan{vlan}-{self.tag}"
        created, expected = await self.add_run_network(baseline, name, vlan, switch)
        listed = expected is not None and expected != baseline
        stopped = None
        if created == "PASS" and listed:
            try:
                await self.client_network_adapter(vlan, switch, cna)
            except _AdapterLeft as left:
                self.manual(
                    f"the run's client network adapter {left} and networks named {name} "
                    "were not deleted: the partition is not shown inactive and applied",
                    f"inspect the partition, then the adapter, then compare {name} with "
                    f"the recorded UUID and baseline on {self.system}{self.hint(name)}",
                )
            except _Stop as stop:
                residue = await self.adapters("ClientNetworkAdapter", "after stop")
                if not _vlan_free(residue, vlan, self.lpar_id):
                    self.manual(
                        f"networks named {name} were not deleted: cannot confirm "
                        f"that VLAN {vlan} is free on the target partition",
                        f"inspect the adapter first, then compare {name} with the "
                        f"recorded UUID and baseline on {self.system}"
                        f"{self.hint(name)}",
                    )
                stopped = stop
        deleted, restored = await self.delete_run_networks(baseline, expected)
        self.state.record_verified(
            SUBTASK,
            "hmc_create_virtual_network",
            operation="network.create_network",
            scenario="st9-virtual-network-round-trip",
            assertions=[
                Assertion("create-accepted", created == "PASS"),
                Assertion("network-listed", listed),
            ],
            cleanup="passed" if restored else "failed",
            data=None,
        )
        if deleted is None:
            self.skip("hmc_delete_virtual_network", "no proven run network to delete")
        else:
            self.state.record_verified(
                SUBTASK,
                "hmc_delete_virtual_network",
                operation="network.delete_network",
                scenario="st9-virtual-network-round-trip",
                assertions=[
                    Assertion("delete-accepted", deleted),
                    Assertion("networks-equal-baseline", restored),
                ],
                cleanup="passed" if restored else "failed",
                data=None,
            )
        self.require_networks_removed(restored, name, vlan)
        if stopped is not None:
            raise stopped
        return (vlan, switch) if created == "PASS" and listed else None

    def require_networks_removed(self, restored: bool, name: str, vlan: int) -> None:
        if not restored:
            self.manual(
                f"virtual networks on test VLAN {vlan} remain",
                f"inspect {name}, the recorded UUID and baseline on {self.system}"
                f"{self.hint(name)}",
            )

    async def duplicate_vlan_test(self, vlan: int, switch: int) -> None:
        """Expect a second network on one VLAN to be refused, on this test's own network."""
        baseline = await self.networks("baseline")
        if baseline is None:
            self.skip("duplicate_vlan_test", "the networks could not be read")
            return
        if any(used == vlan for used, *_ in baseline.values()):
            self.skip("duplicate_vlan_test", f"VLAN {vlan} is in use again")
            return
        name = f"{NAME_PREFIX}vlan{vlan}-{self.tag}"
        _, expected = await self.add_run_network(baseline, name, vlan, switch)
        refused, stopped = False, None
        if expected is not None and expected != baseline:
            try:
                refused, expected = await self.try_duplicate(
                    expected, f"{name}-dup", vlan, switch
                )
            except _SwitchMoved as stop:
                stopped = stop
        _, restored = await self.delete_run_networks(baseline, expected)
        self.state.record_verified(
            SUBTASK,
            "duplicate_vlan_test",
            operation="network.create_network",
            scenario="st9-virtual-network-round-trip",
            assertions=[Assertion("duplicate-vlan-refused", refused)],
            cleanup="passed" if restored else "failed",
            data=None,
        )
        self.require_networks_removed(restored, name, vlan)
        if stopped is not None:
            raise stopped

    async def try_duplicate(
        self, current: Networks, name: str, vlan: int, switch: int
    ) -> tuple[bool, Networks]:
        """Send the duplicate. Return whether it was refused and the networks to clean up."""
        status = await self.create_network("duplicate VLAN", name, vlan, switch)
        again = await self.networks("after duplicate")
        if again == current:
            return status == "REFUSED", current
        if (
            status == "PASS"
            and again is not None
            and _added_network(current, again, vlan, name, *self.verified)
        ):
            return False, again
        self.manual(
            "network drift after duplicate",
            f"inspect networks before cleanup{self.hint(f'{name} and its original')}",
        )

    async def delete_run_networks(
        self, baseline: Networks, expected: Networks | None
    ) -> tuple[bool | None, bool]:
        """Delete only proven additions when the fresh inventory still agrees."""
        current = await self.networks("before delete")
        if expected is None:
            return None, False
        if current != expected:
            return False, False
        accepted: bool | None = None
        remaining = expected.copy()
        for network_uuid in expected:
            if network_uuid in baseline:
                continue
            result = await self.state.call(
                self.client,
                "hmc_delete_virtual_network",
                system_name_or_uuid=self.frame,
                network_uuid=network_uuid,
            )
            status = self.note("delete", "hmc_delete_virtual_network", result)
            accepted = status == "PASS"
            del remaining[network_uuid]
            current = await self.networks("after delete")
            if current != remaining:
                return accepted, False
            if not accepted:
                break
        restored = current == baseline
        if restored:
            self.state.artifacts.test_network_uuid = None
        return accepted, restored

    async def client_network_adapter(
        self, vlan: int, switch: int, baseline: Adapters
    ) -> None:
        kind = "ClientNetworkAdapter"
        baseline_keys = _network_keys(baseline)
        if baseline_keys is None:
            self.manual(
                "client adapter baseline identity is unavailable",
                "inspect the baseline; no adapter was created",
            )
        await self.confirm_switch("adapter add")
        result = await self.state.call(
            self.client,
            "hmc_add_network_adapter",
            lpar_name_or_uuid=self.guest,
            port_vlan_id=vlan,
            virtual_switch_id=switch,
            system_name_or_uuid=self.frame,
        )
        added = self.note("test VLAN", "hmc_add_network_adapter", result)
        after = await self.adapters(kind, "after add")
        response = result[1]
        identity = None
        if isinstance(response, Mapping):
            created = response.get("Resource", response)
            if (
                isinstance(created, Mapping)
                and _local_partition_matches(created, self.lpar_id)
                and self.reply_on_switch(created)
            ):
                identity = response.get("UUID")
        fixture = self.fixture(after, baseline, identity, vlan, switch)
        after_keys = _network_keys(after)
        if (
            added == "FAIL"
            and after_keys is not None
            and after_keys.keys() == baseline_keys.keys()
        ):
            raise _Stop(
                "N1 add failed with unchanged adapter identities",
                "the adapter add failed and added nothing",
            )
        if added != "PASS" or after is None or fixture is None:
            self.manual(
                "N1 creation identity is unverified",
                "inspect adapter residue; no automatic cleanup or retry"
                f"{self.hint('each new adapter')}",
            )
        if not await self.partition_unchanged("after add"):
            raise _AdapterLeft(fixture)
        deleted, restored = await self.delete_network_fixture(
            baseline, fixture, vlan, switch, after
        )
        if not await self.partition_unchanged("after removal"):
            reason = "the partition was not shown inactive and applied"
            raise _Stop(reason, reason)
        self.state.record_verified(
            SUBTASK,
            "hmc_add_network_adapter",
            operation="adapter.add_network",
            scenario="st9-client-network-adapter",
            assertions=[
                Assertion("adapter-added", added == "PASS"),
                Assertion("pvid-matches", fixture is not None),
            ],
            cleanup="passed" if restored else "failed",
            data=None,
        )
        self.state.record_verified(
            SUBTASK,
            "hmc_delete_adapter",
            operation="adapter.delete",
            scenario="st9-client-network-adapter",
            assertions=[
                Assertion("delete-accepted", deleted),
                Assertion("adapters-equal-baseline", restored),
            ],
            cleanup="passed" if restored else "failed",
            data=None,
        )

    async def unknown_uuid_test(self) -> None:
        """Expect the delete of an adapter UUID that does not exist to be refused."""
        before = await self.adapters(_ETHERNET, "before unknown delete")
        keys = _network_keys(before)
        if before is None or keys is None:
            self.skip("unknown_uuid_test", "the client adapters could not be read")
            return
        if not _local_adapters(before, self.lpar_id):
            self.manual(
                "client network inventory contradicts the target partition",
                "verify the partition and its adapters; no negative delete attempted",
            )
        unknown = str(uuid.uuid4())
        if unknown in keys:
            self.manual(
                "negative delete target is not absent",
                "inspect the adapters; no negative delete attempted",
            )
        result = await self.state.call(
            self.client,
            "hmc_delete_adapter",
            lpar_name_or_uuid=self.guest,
            adapter_type=_ETHERNET,
            adapter_uuid=unknown,
            system_name_or_uuid=self.frame,
        )
        status = self.note("unknown UUID", "hmc_delete_adapter", result, probe=unknown)
        after = await self.adapters(_ETHERNET, "after unknown delete")
        refused = status == "REFUSED" and after == before
        self.state.record_verified(
            SUBTASK,
            "unknown_uuid_test",
            operation="adapter.delete",
            scenario="st9-client-network-adapter",
            assertions=[Assertion("unknown-uuid-refused", refused)],
            cleanup="not-required" if after == before else "failed",
            data=None,
        )
        if not refused:
            self.manual(
                "unknown delete changed or obscured the adapter baseline",
                "inspect the client adapters against the listing before it; no automatic "
                f"cleanup or retry{self.hint('each changed adapter')}",
            )

    def reply_on_switch(self, created: Mapping[str, object]) -> bool:
        """Whether a switch link the add's reply gives names the verified switch."""
        if self.switch is None or "AssociatedVirtualSwitch" not in created:
            return True
        fields = {"VirtualSwitchID": str(self.switch[0]), **created}
        return _switch_reading(fields, _ETHERNET, self.bound) == self.switch

    async def delete_network_fixture(
        self,
        baseline: Adapters,
        fixture: str,
        vlan: int,
        switch: int,
        verified: Listing,
    ) -> tuple[bool, bool]:
        """Delete only the independently proven network fixture, never a delta."""
        current = await self.adapters(
            "ClientNetworkAdapter", "before verified fixture delete"
        )
        target = self.fixture(current, baseline, fixture, vlan, switch)
        if current != verified or target is None:
            self.manual(
                "adapter drift before fixture cleanup",
                f"inspect residue; no automatic deletion{self.hint(fixture)}",
            )
        result = await self.state.call(
            self.client,
            "hmc_delete_adapter",
            lpar_name_or_uuid=self.guest,
            adapter_type="ClientNetworkAdapter",
            adapter_uuid=target,
            system_name_or_uuid=self.frame,
        )
        accepted = (
            self.note("verified fixture delete", "hmc_delete_adapter", result) == "PASS"
        )
        after = await self.placements(
            "ClientNetworkAdapter", "after verified fixture delete"
        )
        restored = (
            after is not None
            and _network_keys(after) is not None
            and {key.casefold(): value for key, value in after.items()}
            == {key.casefold(): value for key, value in baseline.items()}
        )
        if not accepted or not restored:
            self.manual(
                "fixture deletion or restoration is unconfirmed",
                f"inspect residue; no retry or later mutation{self.hint(fixture)}",
            )
        return accepted, restored

    # -- (b, c) vSCSI and vFC clients ----------------------------------------

    async def client_baseline(
        self, adapter_type: str, boundary: _Boundary
    ) -> tuple[frozenset[tuple[str, ...]], Adapters, network_pairing.Agreed] | None:
        """Require a stable mapping inventory and two listings that agree."""
        rows = await self.selectable(self.slot_inventory(adapter_type, "baseline"))
        listed = await self.adapters(adapter_type, "baseline")
        if not await self.mappings(boundary, network_mappings.BASELINE):
            self.manual(
                "unverified mapping baseline", "inspect the serving VIOS before retry"
            )
        if listed is None and self.owners is not None:
            self.manual(
                f"{adapter_type} baseline identity is unavailable",
                "inspect the REST adapter inventory before pairing",
            )
        if rows is None or listed is None:
            self.skip(f"{adapter_type} round trip", "the baseline could not be read")
            return None
        try:
            before = self.compare(adapter_type, boundary, rows, listed)
        except network_pairing.Disagreement as error:
            self.manual(
                f"{self.lpar}'s {adapter_type} listings disagree: {error}",
                "compare the REST and native adapters; no adapter was created",
            )
        servers = _server_rows(rows, boundary.vios_id)
        if before.slot is None:
            tool = (
                "hmc_add_vscsi_adapter"
                if adapter_type == "VirtualSCSIClientAdapter"
                else "hmc_add_vfc_adapter"
            )
            self.skip(
                f"{tool} ({adapter_type} round trip)",
                f"{boundary.vios} has no server slot of this kind assigned to "
                f"{self.lpar} (gap: slots open to any partition are not used)",
            )
            return None
        occupied = _client_number(boundary.used_slot)
        if (
            adapter_type == "VirtualSCSIClientAdapter"
            and boundary.used_slot
            and not any(
                _client_number(client["VirtualSlotNumber"]) == occupied
                for client in listed.values()
            )
        ):
            self.manual(
                "occupied vSCSI slot not found", "check the client's slot inventory"
            )
        clients = storage_placements(listed)
        self.baseline(
            f"{boundary.vios} {adapter_type} servers",
            lambda: self.server_rows(adapter_type, boundary.vios_id, "final"),
            servers,
        )
        self.baseline(
            f"{self.lpar} {adapter_type}",
            lambda: self.placements(adapter_type, "final"),
            clients,
        )
        return servers, clients, before

    async def add_client(
        self,
        label: str,
        adapter_type: str,
        boundary: _Boundary,
        slot: str,
        slot_number: int | None = None,
    ) -> tuple[str, Any]:
        """Add one client adapter; return the call's status and the created resource."""
        if adapter_type == "VirtualSCSIClientAdapter":
            result = await self.state.call(
                self.client,
                "hmc_add_vscsi_adapter",
                lpar_name_or_uuid=self.lpar,
                vios_partition_id=int(boundary.vios_id),
                vios_slot=int(slot),
                slot_number=slot_number,
                system_name_or_uuid=self.system,
            )
            return self.note(
                label,
                "hmc_add_vscsi_adapter",
                result,
                probe=slot_number if label == "slot collision" else None,
            ), result[1]
        result = await self.state.call(
            self.client,
            "hmc_add_vfc_adapter",
            lpar_name_or_uuid=self.lpar,
            vios_partition_id=int(boundary.vios_id),
            vios_slot=int(slot),
            slot_number=slot_number,
            system_name_or_uuid=self.system,
        )
        return self.note(
            label,
            "hmc_add_vfc_adapter",
            result,
            probe=slot_number if label == "slot collision" else None,
        ), result[1]

    async def slot_collision(
        self, adapter_type: str, boundary: _Boundary, slot: str, clients: Adapters
    ) -> bool | None:
        """Whether an add on a client slot already in use is refused and changes nothing.

        None when the test partition has no client slot to collide with. Anything
        else stops ST9: nothing an accepted collision added is the run's to delete.
        """
        if not boundary.used_slot:
            return None
        occupied = _client_number(boundary.used_slot)
        if occupied is None:
            return False
        status, _ = await self.add_client(
            "slot collision", adapter_type, boundary, slot, int(occupied)
        )
        after = await self.placements(adapter_type, "after slot collision")
        return status == "REFUSED" and after == clients

    async def paired_fixture(
        self,
        adapter_type: str,
        boundary: _Boundary,
        before: network_pairing.Agreed,
        baseline: Adapters,
    ) -> tuple[str, list[Mapping[str, object]] | None, Listing | None, str | None]:
        """Add the paired client, then delete only that verified fixture, once.

        Returns the add status, the fixture as listed after the add, the last listing if
        it equals the baseline, and why custody stopped (None if it did not).
        Nothing in the round trip mutates between the post-add reads and the delete.
        """
        slot = before.slot or ""
        added, response = await self.add_client("paired", adapter_type, boundary, slot)
        identity = response.get("UUID") if isinstance(response, Mapping) else None
        unproven = (
            f"{adapter_type} create (its response claimed UUID {identity or 'none'}; "
            "ownership not proven)"
        )
        data = await self.adapter_data(adapter_type, "after add")
        try:
            if added != "PASS" or self.owners is None:
                raise ValueError("the add failed")
            after = self.storage_listing(adapter_type, data)
            created = network_rest.created(response, adapter_type, self.owners)
            new = self.lpar, created["Resource"]["VirtualSlotNumber"]
            rows = await self.slot_inventory(adapter_type, "after add", new)
            if rows is None:
                raise ValueError("the native listing after the add failed")
            agreed = self.compare(adapter_type, boundary, rows, after)
            server = boundary.vios_id, slot
            fixture = network_pairing.added(
                adapter_type, before, agreed, created, server
            )
        except ValueError as error:
            return added, None, None, f"{unproven}: {error}"
        result = await self.state.call(
            self.client,
            "hmc_delete_adapter",
            lpar_name_or_uuid=self.lpar,
            adapter_type=adapter_type,
            adapter_uuid=fixture,
            system_name_or_uuid=self.system,
        )
        accepted = (
            self.note("verified fixture delete", "hmc_delete_adapter", result) == "PASS"
        )
        data = await self.adapter_data(adapter_type, "after verified fixture delete")
        final, problem = None, "the delete failed"
        try:
            listed = self.storage_listing(adapter_type, data)
            if storage_placements(listed) != baseline:
                raise ValueError("the REST adapters differ from the baseline")
            final = listed
        except ValueError as error:
            problem = str(error)
        if accepted and final is not None:
            return added, [after[fixture]], final, None
        unconfirmed = (
            f"{adapter_type} verified fixture {fixture}: deletion or restoration "
            f"is unconfirmed: {problem}"
        )
        return added, [after[fixture]], final, unconfirmed

    async def native_side_change(
        self,
        adapter_type: str,
        boundary: _Boundary,
        found: tuple[frozenset[tuple[str, ...]], Adapters, network_pairing.Agreed],
        final: Listing | None,
    ) -> str | None:
        """How the VIOS's rows, or any restored listing, differ from the baseline."""
        servers, _, before = found
        try:
            rows = await self.slot_inventory(adapter_type, "after delete")
            if rows is None:
                raise ValueError("the native listing failed")
            if _server_rows(rows, boundary.vios_id) != servers:
                raise ValueError("the server adapters differ from the baseline")
            if (
                final is not None
                and self.compare(adapter_type, boundary, rows, final) != before
            ):
                raise ValueError("the client adapters differ from the baseline")
        except ValueError as error:
            return str(error)
        return None

    async def client_round_trip(self, adapter_type: str, boundary: _Boundary) -> None:
        found = await self.client_baseline(adapter_type, boundary)
        if found is None:
            return
        _, clients, before = found
        slot = before.slot or ""
        collision_refused = await self.slot_collision(
            adapter_type, boundary, slot, clients
        )
        added, new, final = "SKIP", None, None
        stop = f"{adapter_type} slot collision was not cleanly refused"
        if collision_refused is not False:
            added, new, final, stop = await self.paired_fixture(
                adapter_type, boundary, before, clients
            )
        restored = final is not None
        change = await self.native_side_change(adapter_type, boundary, found, final)
        if change is None and not await self.mappings(boundary, network_mappings.AFTER):
            change = "the mappings failed to read or differ from the baseline"
        vios_side = change is None
        cleanup = "passed" if restored and vios_side else "failed"
        fields = _REMOTE_FIELDS[adapter_type]
        pairing = (boundary.vios_id, slot)
        if adapter_type == "VirtualSCSIClientAdapter":
            self.state.record_verified(
                SUBTASK,
                "hmc_add_vscsi_adapter",
                operation="adapter.add_vscsi",
                scenario="st9-vscsi-client-adapter",
                assertions=_client_assertions(
                    added, new, fields, pairing, collision_refused, restored, vios_side
                ),
                cleanup=cleanup,
                data=None,
            )
        else:
            self.state.record_verified(
                SUBTASK,
                "hmc_add_vfc_adapter",
                operation="adapter.add_vfc",
                scenario="st9-vfc-client-adapter",
                assertions=_client_assertions(
                    added, new, fields, pairing, collision_refused, restored, vios_side
                ),
                cleanup=cleanup,
                data=None,
            )
        if stop is not None:
            self.manual(
                f"{self.lpar}'s {stop}",
                "reconcile by hand against the baseline in the results document; "
                "no automatic deletion",
            )
        if not vios_side:
            self.manual(
                f"{boundary.vios}'s server adapters, or {self.lpar}'s native client "
                f"adapters or mappings, changed: {change}",
                f"compare lshwres -r virtualio --level lpar on {boundary.vios} "
                "with the baseline rows in the results document",
            )

    # -- (d) FC-port label ---------------------------------------------------

    async def set_port_label(
        self, label: str, boundary: _Boundary, value: str, port: str
    ) -> str:
        result = await self.state.call(
            self.client,
            "hmc_set_vios_fc_port_label",
            system_name_or_uuid=self.system,
            label=value,
            port_name=port,
            vios_name=boundary.vios,
        )
        probe = (
            _label_probe(self.system, boundary.vios, value, port)
            if label == "absent port"
            else None
        )
        return self.note(label, "hmc_set_vios_fc_port_label", result, probe=probe)

    async def remove_port_label(
        self, label: str, boundary: _Boundary, port: str
    ) -> str:
        result = await self.state.call(
            self.client,
            "hmc_remove_vios_fc_port_label",
            system_name_or_uuid=self.system,
            port_name=port,
            vios_name=boundary.vios,
        )
        return self.note(label, "hmc_remove_vios_fc_port_label", result)

    async def label_round_trips(self, boundary: _Boundary) -> None:
        baseline = await self.label_inventory(boundary, "baseline")
        name = f"{LABEL_PREFIX}{self.tag}"
        renamed = f"{name}-r"
        if baseline is None:
            self.skip(
                "hmc_set_vios_fc_port_label", "unverified label inventories or owners"
            )
            return
        port = next(iter(baseline[0]), "")
        affected = (
            f"inspect VIOS partition {boundary.vios_id} ports {port!r}, {ABSENT_PORT!r} "
            f"and vFC group labels {name!r}, {renamed!r}"
        )
        guidance = f"compare private owner and label baselines for {boundary.vios!r}"
        # RunState.record displays only the first 300 characters on failure.
        if len(f"MANUAL RECOVERY REQUIRED: {affected} ({guidance})") > 300:
            port = ""
            affected = f"inspect VIOS partition {boundary.vios_id} label inventories"
            guidance = "read full identifiers from the private baseline and final rows"
        restored = True
        if (
            not port
            or ABSENT_PORT in baseline[0]
            or {name, renamed} & baseline[1].keys()
            or any(row["port_label"] == name for row in baseline[0].values())
            or _label_probe(self.system, boundary.vios, name, ABSENT_PORT) is None
        ):
            self.skip(
                "hmc_set_vios_fc_port_label", "unsafe or unavailable label baseline"
            )
        else:
            restored = await self.fc_port_label_round_trip(
                boundary, baseline, port, name
            )
            if restored:
                restored = await self.group_label_round_trip(
                    boundary, baseline, name, renamed
                )
        final = await self.label_inventory(boundary, "final")
        for index, title in enumerate(
            (f"{boundary.vios} FC-port labels", "vFC group labels")
        ):
            same = final is not None and final[index] == baseline[index]
            self.state.record(
                SUBTASK,
                f"network baseline compare ({title})",
                "PASS" if same else "FAIL",
                None if same else "inspect the baseline and final label inventories",
            )
        if not restored or final != baseline:
            self.manual(affected, guidance)

    async def fc_port_label_round_trip(
        self,
        boundary: _Boundary,
        baseline: network_labels.Inventory,
        port: str,
        test: str,
    ) -> bool:
        ports, groups = baseline
        original = ports[port]["port_label"]
        marked = ports | {port: ports[port] | {"port_label": test}}, groups
        empty = ports | {port: ports[port] | {"port_label": ""}}, groups
        status = await self.set_port_label("test label", boundary, test, port)
        current = await self.label_inventory(boundary, "after set")
        label_set = status == "PASS" and current == marked
        refused = label_removed = False
        if label_set:
            status = await self.set_port_label(
                "absent port", boundary, test, ABSENT_PORT
            )
            current = await self.label_inventory(boundary, "after absent port")
            refused = status == "REFUSED" and current == marked
        if refused:
            status = await self.remove_port_label("remove", boundary, port)
            current = await self.label_inventory(boundary, "after remove")
            label_removed = status == "PASS" and current == empty
        restored = label_removed
        if label_removed and original:
            status = await self.set_port_label("restore", boundary, original, port)
            current = await self.label_inventory(boundary, "after restore")
            restored = status == "PASS" and current == baseline
        cleanup = "passed" if restored else "failed"
        self.state.record_verified(
            SUBTASK,
            "hmc_set_vios_fc_port_label",
            operation="vios_label.set_fc_port",
            scenario="st9-fc-port-label",
            assertions=[
                Assertion("label-set", label_set),
                Assertion("unknown-port-refused", refused),
                Assertion("labels-equal-baseline", restored),
            ],
            cleanup=cleanup,
            data=None,
        )
        if refused:
            self.state.record_verified(
                SUBTASK,
                "hmc_remove_vios_fc_port_label",
                operation="vios_label.remove_fc_port",
                scenario="st9-fc-port-label",
                assertions=[
                    Assertion("label-removed", label_removed),
                    Assertion("labels-equal-baseline", restored),
                ],
                cleanup=cleanup,
                data=None,
            )
        return restored

    # -- (e) vFC group label -------------------------------------------------

    async def create_group(self, label: str, boundary: _Boundary, name: str) -> str:
        result = await self.state.call(
            self.client,
            "hmc_create_vios_vfc_group_label",
            system_name_or_uuid=self.system,
            label=name,
            vios_names=[boundary.vios],
        )
        probe = (
            _label_probe(self.system, boundary.vios, name)
            if label == "duplicate"
            else None
        )
        return self.note(label, "hmc_create_vios_vfc_group_label", result, probe=probe)

    async def rename_group(self, name: str, renamed: str) -> str:
        result = await self.state.call(
            self.client,
            "hmc_update_vios_vfc_group_label",
            system_name_or_uuid=self.system,
            label=name,
            action="rename",
            new_name=renamed,
        )
        return self.note("rename", "hmc_update_vios_vfc_group_label", result)

    async def rename_and_remove_group(
        self,
        boundary: _Boundary,
        baseline: network_labels.Inventory,
        group: dict[str, str],
        renamed: str,
    ) -> tuple[bool, bool | None]:
        expected = baseline[0], baseline[1] | {renamed: group | {"name": renamed}}
        status = await self.rename_group(group["name"], renamed)
        current = await self.label_inventory(boundary, "after rename")
        if status != "PASS" or current != expected:
            return False, None
        if await self.label_inventory(boundary, "before remove") != expected:
            return True, None
        result = await self.state.call(
            self.client,
            "hmc_remove_vios_vfc_group_label",
            system_name_or_uuid=self.system,
            label=renamed,
        )
        return True, self.note(
            "remove", "hmc_remove_vios_vfc_group_label", result
        ) == "PASS"

    async def group_label_round_trip(
        self,
        boundary: _Boundary,
        baseline: network_labels.Inventory,
        name: str,
        renamed: str,
    ) -> bool:
        created = await self.create_group("create", boundary, name)
        after_create = await self.label_inventory(boundary, "after create")
        group = after_create[1].get(name) if after_create is not None else None
        listed = duplicate_refused = restored = False
        renamed_ok = removed = None
        if (
            created == "PASS"
            and group is not None
            and _group_member(group, boundary)
            and after_create == (baseline[0], baseline[1] | {name: group})
        ):
            listed = True
            duplicate = await self.create_group("duplicate", boundary, name)
            current = await self.label_inventory(boundary, "after duplicate")
            duplicate_refused = duplicate == "REFUSED" and current == after_create
            if duplicate_refused:
                renamed_ok, removed = await self.rename_and_remove_group(
                    boundary, baseline, group, renamed
                )
        if removed is not None:
            current = await self.label_inventory(boundary, "after group remove")
            restored = removed and current == baseline
        cleanup = "passed" if restored else "failed"
        self.state.record_verified(
            SUBTASK,
            "hmc_create_vios_vfc_group_label",
            operation="vios_label.create_vfc_group",
            scenario="st9-vfc-group-label",
            assertions=[
                Assertion("group-created", listed),
                Assertion("duplicate-refused", duplicate_refused),
            ],
            cleanup=cleanup,
            data=None,
        )
        if renamed_ok is not None:
            self.state.record_verified(
                SUBTASK,
                "hmc_update_vios_vfc_group_label",
                operation="vios_label.update_vfc_group",
                scenario="st9-vfc-group-label",
                assertions=[Assertion("group-renamed", renamed_ok)],
                cleanup=cleanup,
                data=None,
            )
        if removed is not None:
            self.state.record_verified(
                SUBTASK,
                "hmc_remove_vios_vfc_group_label",
                operation="vios_label.remove_vfc_group",
                scenario="st9-vfc-group-label",
                assertions=[
                    Assertion("group-removed", removed),
                    Assertion("groups-equal-baseline", restored),
                ],
                cleanup=cleanup,
                data=None,
            )
        return restored

    async def other_exercises(
        self, used: tuple[int, int] | None, boundary: _Boundary
    ) -> None:
        """All that the full arm runs after the Ethernet round trip on *used*."""
        if used is None:
            self.skip("refusal tests", "the Ethernet round trip did not complete")
        else:
            await self.duplicate_vlan_test(*used)
            await self.unknown_uuid_test()
        if boundary.vios:
            await self.storage_owners()
            await self.client_round_trip("VirtualSCSIClientAdapter", boundary)
            await self.client_round_trip("VirtualFibreChannelClientAdapter", boundary)
            await self.label_round_trips(boundary)


async def mutate_virtual_networking(client: Client, state: RunState) -> None:
    print("\n=== ST9: Virtual network and adapter round trips ===")
    if state.group not in (GROUP, CORE_GROUP):
        print("ST9 runs only in the named network arms")
        return
    core = state.group == CORE_GROUP
    if core:
        config = state.config
        try:
            core_target(config.network_target_json, config.system_name, config.lp3_name)
        except ValueError as error:
            state.record(SUBTASK, "network target", "FAIL", str(error))
            return
    arm = _Arm(client, state)
    try:
        boundary = await arm.find_boundary(serving=not core)
        if boundary is None or not await arm.resolve_rest_targets(boundary):
            return
        used = await arm.vlan_round_trip()
        if not core:
            await arm.other_exercises(used, boundary)
    except _Stop as stop:
        arm.skip("remaining round trips", f"stopped after {stop.reason}")
    except network_target.Refused as error:
        arm.refused(error)
    await arm.compare_baselines()
