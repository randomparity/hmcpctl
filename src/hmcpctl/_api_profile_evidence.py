"""Independent saved/current observations for a single coordinated writer window."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from xml.etree.ElementTree import Element  # nosec B405 -- annotations only

from hmcpctl import _api_inventory as inventory
from hmcpctl._api_adapter_evidence import prove_empty
from hmcpctl._api_network import check_adapter_owner, network_identities
from hmcpctl._api_storage_mutations import _mapping_evidence, scoped_mappings
from hmcpctl._api_xml import observed_feed, scalar
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_storage import mapping_lpar_uuid
from hmcpctl.client.core import HMCClient
from hmcpctl.client.inventory import number
from hmcpctl.client.volume_group_inventory import _check_links
from hmcpctl.client.volume_group_inventory import _path as normalize_path
from hmcpctl.documents.adapters import _MAC_ADDRESS
from hmcpctl.documents.lpar import _REST_SHARING_MODES
from hmcpctl.documents.partition_profile import N, one
from hmcpctl.documents.storage import storage_mapping_id
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.ownership import MutationTarget
from hmcpctl.xmlutil import leaf_text, localname, require_element_content

_Fields = dict[str, object]
_Scsi = tuple[str, int, int]


@dataclass
class Comparison:
    checked: list[str] = field(default_factory=list)
    mismatch: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def check(self, key: str, left: object, right: object) -> None:
        if left is None or right is None:
            self.missing.append(key)
            return
        self.checked.append(key)
        if left != right:
            self.mismatch.append(key)


def _quantity(node: Element, path: str) -> Decimal | None:
    text = scalar(node, path) or ""
    pattern = r"[0-9]+(?:\.[0-9]+)?" if path.endswith("ProcessingUnits") else r"[0-9]+"
    if len(text) > 32 or not re.fullmatch(pattern, text):
        return None
    value = Decimal(text)
    if path.endswith("UncappedWeight"):
        return value if value <= 255 else None
    if not value and not path.endswith("PoolID"):
        return None
    return value


def _resource_range(node: Element, name: str, active: bool) -> _Fields:
    """Compare current allocations with the corresponding saved desired values."""
    keys = ("Minimum" + name, "Desired" + name, "Maximum" + name)
    if not active:
        return {key: _quantity(node, key) for key in keys}
    current = (
        "AllocatedVirtualProcessors"
        if name == "VirtualProcessors"
        else "Current" + name
    )
    paths = ("CurrentMinimum" + name, current, "CurrentMaximum" + name)
    return {key: _quantity(node, path) for key, path in zip(keys, paths, strict=True)}


def _resources(cpu: Element, memory: Element, *, active: bool) -> _Fields:
    prefix = "Current" if active else ""
    mode = scalar(cpu, prefix + "HasDedicatedProcessors")
    sharing = scalar(cpu, prefix + "SharingMode")
    shared = {"capped", "uncapped"}
    allowed = shared if mode == "false" else set(_REST_SHARING_MODES.values()) - shared
    if mode not in ("true", "false") or sharing not in allowed:
        raise ValueError("Unverified processor mode")
    fields: _Fields = {"HasDedicatedProcessors": mode, "SharingMode": sharing}
    dedicated = prefix + "DedicatedProcessorConfiguration"
    pooled = prefix + "SharedProcessorConfiguration"
    if sum(localname(item.tag) in {dedicated, pooled} for item in cpu) != 1:
        raise ValueError("Ambiguous processor configuration")
    selected = one(cpu, dedicated if mode == "true" else pooled)
    fields.update(_resource_range(memory, "Memory", active))
    if mode == "true":
        fields.update(_resource_range(selected, "Processors", active))
    else:
        fields.update(_resource_range(selected, "ProcessingUnits", active))
        fields.update(_resource_range(selected, "VirtualProcessors", active))
        fields["SharedProcessorPoolID"] = _quantity(
            selected, prefix + "SharedProcessorPoolID"
        )
    if sharing == "uncapped":
        fields["UncappedWeight"] = _quantity(selected, prefix + "UncappedWeight")
    return fields


def _ethernet(
    fields: _Fields, slot: int, mac: str | None, vlan: int | None, switch: int | None
) -> None:
    prefix = f"ethernet[{slot}]."
    fields[prefix + "mac"] = (
        mac.upper() if mac and _MAC_ADDRESS.fullmatch(mac) else None
    )
    fields[prefix + "vlan"] = vlan if vlan and 1 <= vlan <= 4094 else None
    fields[prefix + "switch"] = switch


def _saved(target: MutationTarget, profile: Element) -> _Fields:
    if scalar(profile, "ProfileType") != "REG_LPAR_PROFILE_TYPE":
        raise ValueError("Unsupported profile type")
    fields = _resources(
        one(profile, "ProcessorAttributes"), one(profile, "ProfileMemory"), active=False
    )
    devices = one(profile, "IOConfigurationInstance/ProfileVirtualIOAdapters")
    require_element_content(devices)
    slots = {}
    for wrapper in devices:
        if wrapper.tag == N + "Metadata":
            continue
        if wrapper.tag != N + "ProfileVirtualIOAdapterSubclass" or len(wrapper) != 1:
            raise ValueError("Ambiguous saved adapter")
        node = wrapper[0]
        check_adapter_owner(node, target)
        slot = number(node, "VirtualSlotNumber")
        if not slot or slot in slots:
            raise ValueError("Ambiguous saved slot")
        if node.tag == N + "ProfileClientNetworkAdapter":
            slots[slot] = "ethernet"
            _ethernet(
                fields,
                slot,
                scalar(node, "MaCAddressValue"),
                number(node, "PortVLANID"),
                number(node, "VirtualSwitchID"),
            )
        elif node.tag == N + "ProfileVirtualSCSIClientAdapter":
            slots[slot] = "scsi"
            fields[f"scsi[{slot}].vios"] = number(node, "RemotePartitionID")
            fields[f"scsi[{slot}].server_slot"] = number(node, "RemoteSlotNumber")
        else:
            raise ValueError("Unsupported client adapter")
    fields["adapter_slots"] = slots
    return fields


async def _scsi(
    hmc: HMCClient, target: MutationTarget, *, corroborate: bool = False
) -> dict[int, _Scsi]:
    kind = "VirtualSCSIClientAdapter"
    path = f"/rest/api/uom/LogicalPartition/{target.uuid}/{kind}"
    response = await hmc._request_with_uuid_path_arguments(
        "GET",
        path,
        uuid_path_arguments={"lpar_uuid": target.uuid},
        headers=hmc._uom_headers(kind),
    )
    rows = observed_feed(response, path, N + kind, require_body=not corroborate)
    if response.status_code == 204:
        await prove_empty(hmc, target, response, "scsi")
    clients = {}
    identities = set()
    for entry, node in rows:
        row = inventory._inventory_entry(entry, node, "AdapterUUID")
        uuid = row["UUID"]
        key = resource_uuid_key(uuid)
        if key in identities:
            raise ValueError("Missing or duplicate storage adapter identity")
        identities.add(key)
        inventory._check_identity(row["Resource"], uuid, "AdapterUUID")
        _check_links(
            entry,
            {
                normalize_path(path + "/" + uuid),
                f"/rest/api/uom/{kind}/{key}",
            },
            str(response.request.url),
        )
        check_adapter_owner(node, target)
        slot = number(node, "VirtualSlotNumber")
        server = number(node, "RemoteLogicalPartitionID")
        remote = number(node, "RemoteSlotNumber")
        if not all((slot, server, remote)) or slot in clients:
            raise ValueError("Ambiguous storage adapter")
        clients[slot] = (key, server, remote)
    return clients


def _slot(value: object) -> int:
    text = leaf_text(value)
    if not isinstance(text, str) or not text.isascii() or not text.isdecimal():
        raise ValueError("Missing VIOS slot or partition relationship")
    return int(text)


async def _backings(
    hmc: HMCClient, target: MutationTarget, clients: dict[int, _Scsi]
) -> _Fields:
    if not clients:
        return {}
    if target.number is None:
        raise ValueError("Missing client partition number")
    servers = {}
    for row, node in await inventory._partitions(
        hmc, target.system_uuid, "VirtualIOServer"
    ):
        key = number(node, "PartitionID")
        if not row.uuid or key in servers:
            raise ValueError("Ambiguous VIOS identity")
        servers[key] = row.uuid
    fields: _Fields = {}
    mapped = set()
    partition = resource_uuid_key(target.uuid)
    for key in {item[1] for item in clients.values()}:
        if key not in servers:
            raise ValueError("Storage adapter references an unknown VIOS")
        uuid = servers[key]
        rows = await scoped_mappings(hmc, uuid, system=target.system_uuid, number=key)
        for mapping in rows:
            client = mapping_lpar_uuid(mapping)
            if client is None or resource_uuid_key(client) != partition:
                continue
            server = mapping["ServerAdapter"]
            slot = _slot(server.get("RemoteSlotNumber"))
            local = _slot(server.get("VirtualSlotNumber"))
            owner = _slot(server.get("RemoteLogicalPartitionID"))
            if (
                owner != target.number
                or slot not in clients
                or clients[slot][1:] != (key, local)
            ):
                raise ValueError("Conflicting client and server slots")
            storage = mapping.get("Storage")
            if not storage or set(storage) not in (
                {"VirtualDisk"},
                {"VirtualOpticalMedia"},
            ):
                raise ValueError("No identified disk or optical media")
            fields[f"scsi[{slot}].backing[{storage_mapping_id(mapping)}]"] = (
                resource_uuid_key(uuid),
                _mapping_evidence(mapping)["Storage"],
            )
            mapped.add(slot)
    if mapped != clients.keys():
        raise ValueError("Missing mapping for a client adapter")
    return fields


async def _current(hmc: HMCClient, target: MutationTarget) -> tuple[_Fields, _Fields]:
    detail = await inventory._detail(
        hmc, (target.uuid, target.name), target.system_uuid
    )
    if not detail or number(detail[1], "PartitionID") != target.number:
        raise HMCError("Current partition identity is unavailable.")
    node = detail[1]
    state = scalar(node, "PartitionState")
    if state not in {"running", "not activated"}:
        raise ValueError("Partition state does not support a profile comparison.")
    fields = _resources(
        one(node, "PartitionProcessorConfiguration"),
        one(node, "PartitionMemoryConfiguration"),
        active=state == "running",
    )
    slots = {}
    identities: _Fields = {"PartitionState": state}
    inactive = state == "not activated"
    for row in await network_identities(hmc, target, corroborate=inactive):
        if not row.slot_number or row.slot_number in slots:
            raise ValueError("Missing or duplicate Ethernet slot")
        slot = row.slot_number
        slots[slot] = "ethernet"
        identities[f"ethernet[{slot}].uuid"] = row.uuid
        _ethernet(fields, slot, row.mac, row.port_vlan_id, row.virtual_switch_id)
    clients = await _scsi(hmc, target, corroborate=inactive)
    for slot, (uuid, server, remote) in clients.items():
        identities[f"scsi[{slot}].uuid"] = uuid
        if slot in slots:
            raise ValueError("Duplicate adapter slot")
        slots[slot] = "scsi"
        fields[f"scsi[{slot}].vios"] = server
        fields[f"scsi[{slot}].server_slot"] = remote
    fields["adapter_slots"] = slots
    identities.update(await _backings(hmc, target, clients))
    return fields, identities


async def compare(
    hmc: HMCClient, target: MutationTarget, profile: Element
) -> Comparison:
    """Compare saved values and require the independently read identities to stay stable."""
    saved = _saved(target, profile)
    current, evidence = await _current(hmc, target)
    repeated, again = await _current(hmc, target)
    proof = Comparison()
    proof.check(
        "authorization.PartitionState", target.state, evidence["PartitionState"]
    )
    for key in sorted(saved.keys() | current.keys()):
        proof.check(key, saved.get(key), current.get(key))
    first = {**current, **evidence}
    second = {**repeated, **again}
    for key in sorted(first.keys() | second.keys()):
        proof.check("stable." + key, first.get(key), second.get(key))
    return proof
