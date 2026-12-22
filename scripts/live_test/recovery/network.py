"""Independent network baseline and residue witnesses."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.errors import HMCError
from live_test import network_mappings, network_rest
from live_test.arms import network

from .common import Finding, StateUnreadable


@dataclass(frozen=True)
class NetworkInputs:
    """What the network arm (ST9) read before changing anything."""

    system_name: str
    lpar_name: str
    #: The run's test VLAN, when its VLAN round trip reached the create.
    vlan: int | None
    #: Adapter type -> its baseline listing on the test partition.
    adapters: dict[str, Any]
    #: The serving VIOS's FC-port label rows, when that round trip read them.
    fc_labels: list[Any] | None
    #: Whether the vFC group-label round trip read its baseline.
    groups_read: bool = False
    mapping_reads: tuple[dict, ...] = ()
    rest_reads: tuple[dict, ...] = ()


_SYSTEM = "hmc_get_system"
_CLIENT = "hmc_get_lpar"
_VIOS = "hmc_list_vios (trunk adapters)"
_LPARS = "hmc_list_lpars (paired owners)"
_OWNERS = (_SYSTEM, _CLIENT, _VIOS, _LPARS)
_ADDS = {
    "hmc_add_vscsi_adapter (paired)": network_rest.SCSI,
    "hmc_add_vfc_adapter (paired)": network_rest.FC,
    "hmc_add_vscsi_adapter (slot collision)": network_rest.SCSI,
    "hmc_add_vfc_adapter (slot collision)": network_rest.FC,
}


def _storage_kind(tool: str) -> str | None:
    for kind in network_rest.REMOTE_FIELDS:
        if tool.startswith(f"hmc_list_adapters ({kind}, "):
            return kind
    return None


def _rest_observation(row: Any) -> bool:
    if not isinstance(row, dict) or row.get("subtask") != network.SUBTASK:
        return False
    tool = row.get("tool")
    if not isinstance(tool, str):
        return False
    if tool in _OWNERS:
        return True
    if (
        tool.endswith("(slot collision)")
        and row.get("note") == "device refused probe"
        and isinstance(row.get("data"), str)
    ):
        return False
    return row.get("status") == "PASS" and (
        tool in _ADDS or _storage_kind(tool) is not None
    )


def _baseline_row(rows: list[Any], tool: str) -> Any:
    """The data of the ST9 row recording *tool* (``<tool> (<label>)``), or None."""
    for row in rows:
        if (
            isinstance(row, dict)
            and row.get("subtask") == network.SUBTASK
            and row.get("tool") == tool
            and row.get("status") == "PASS"
        ):
            return row.get("data")
    return None


def _named_scope(config: dict) -> bool:
    return all(
        isinstance(value, str) and value.strip() and value == value.strip()
        for value in (config.get("system_name"), config.get("lp3_name"))
    )


def network_inputs_from_document(
    document: Any, subtasks: list[int]
) -> NetworkInputs | None:
    """Collect ST9 baselines and supplied ownership rows for independent checks."""
    if not isinstance(document, dict):
        return None
    config, artifacts = document.get("config"), document.get("artifacts")
    rows = document.get("results")
    if not isinstance(rows, list):
        return None
    mapping_reads = tuple(
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("tool") in (network_mappings.BASELINE, network_mappings.AFTER)
    )
    rest_reads = tuple(row for row in rows if _rest_observation(row))
    if (
        network.SUBTASK not in subtasks
        or not isinstance(config, dict)
        or not isinstance(artifacts, dict)
        or (rest_reads and not _named_scope(config))
    ):
        if mapping_reads or rest_reads:
            return NetworkInputs(
                "",
                "",
                None,
                {},
                None,
                mapping_reads=mapping_reads,
                rest_reads=rest_reads,
            )
        return None
    adapters = {
        kind: data
        for kind in network.ROUND_TRIP_ADAPTER_TYPES
        if (data := _baseline_row(rows, f"hmc_list_adapters ({kind}, baseline)"))
        is not None
    }
    # Any create row, whatever its status: a refused create can still have applied.
    created = any(
        isinstance(row, dict)
        and row.get("subtask") == network.SUBTASK
        and row.get("tool") == "hmc_create_virtual_network (create)"
        for row in rows
    )
    fc_labels = _baseline_row(
        rows, "hmc_list_vios_fc_port_labels (FC-port labels, baseline)"
    )
    vlan = artifacts.get("test_vlan_id") if created else None
    groups_read = (
        _baseline_row(
            rows, "hmc_list_vios_vfc_group_labels (vFC group labels, baseline)"
        )
        is not None
    )
    if (
        not mapping_reads
        and not rest_reads
        and not adapters
        and vlan is None
        and fc_labels is None
        and not groups_read
    ):
        return None
    return NetworkInputs(
        str(config.get("system_name")),
        str(config.get("lp3_name")),
        vlan if isinstance(vlan, int) else None,
        adapters,
        fc_labels if isinstance(fc_labels, list) else None,
        groups_read,
        mapping_reads,
        rest_reads,
    )


async def check_network(call, inputs: NetworkInputs) -> list[Finding]:
    """A network on the test VLAN, adapters and labels off ST9's baselines."""
    if inputs.mapping_reads and not inputs.system_name:
        raise StateUnreadable("Invalid ST9 mapping result envelope")
    if inputs.rest_reads and not inputs.system_name:
        raise StateUnreadable("Invalid ST9 REST result envelope")
    unreadable = []
    try:
        findings = await _network_inventory(call, inputs, unreadable)
    except StateUnreadable as error:
        # A failed network check must not hide independent storage drift.
        findings = error.findings
        unreadable.append(str(error))
    try:
        await _check_mappings(inputs.mapping_reads, findings)
    except StateUnreadable as error:
        unreadable.append(str(error))
    if unreadable:
        raise StateUnreadable("; ".join(unreadable), findings)
    return findings


def _saved_owners(inputs: NetworkInputs, system: str, lpars: object, vioses: object):
    """Bind the saved probe and owner feeds, including sparse probe-only results."""
    saved = {}
    for row in inputs.rest_reads:
        tool = row["tool"]
        if tool in _OWNERS:
            if tool in saved or row.get("status") != "PASS":
                raise ValueError("Ambiguous saved REST owner inventory")
            saved[tool] = row.get("data")
    if _SYSTEM in saved:
        system = network_rest.system_identity(saved[_SYSTEM], inputs.system_name)
    before = network_rest.owners(
        inputs.system_name,
        system,
        inputs.lpar_name,
        saved.get(_LPARS, lpars),
        saved.get(_VIOS, vioses),
    )
    if _CLIENT in saved:
        identity = network_rest.client_identity(
            saved[_CLIENT],
            inputs.system_name,
            system,
            inputs.lpar_name,
            str(before.number),
        )
        if resource_uuid_key(identity) != before.client:
            raise ValueError("Wrong saved REST client")
    return before


async def _rest_owners(call, inputs: NetworkInputs):
    async def read(tool):
        status, data = await call(tool, system_name_or_uuid=inputs.system_name)
        if status != "PASS":
            raise ValueError("REST owner inventory unavailable")
        return data

    system = network_rest.system_identity(await read(_SYSTEM), inputs.system_name)
    lpars = await read("hmc_list_lpars")
    vioses = await read("hmc_list_vios")
    current = network_rest.owners(
        inputs.system_name, system, inputs.lpar_name, lpars, vioses
    )
    return _saved_owners(inputs, system, lpars, vioses), current


def _check_saved_adapters(
    inputs: NetworkInputs, before: network_rest.Owners, unreadable: list[str]
) -> None:
    invalid = False
    for row in inputs.rest_reads:
        tool = row["tool"]
        try:
            if kind := _storage_kind(tool):
                network_rest.adapters(row.get("data"), kind, before)
            elif tool in _ADDS:
                network_rest.created(row.get("data"), _ADDS[tool], before)
        except ValueError:
            invalid = True
    if invalid:
        unreadable.append("Could not verify saved paired REST ownership")


async def _compare_adapter(
    call,
    inputs: NetworkInputs,
    kind: str,
    findings: list[Finding],
    *,
    owners: tuple[network_rest.Owners, network_rest.Owners] | None = None,
) -> None:
    baseline = inputs.adapters[kind]
    status, data = await call(
        "hmc_list_adapters",
        lpar_name_or_uuid=inputs.lpar_name,
        adapter_type=kind,
        system_name_or_uuid=inputs.system_name,
    )
    if owners is not None:
        before_owners, now_owners = owners
        if status != "PASS":
            raise ValueError("REST adapter listing unavailable")
        before = network.storage_placements(
            network_rest.adapters(baseline, kind, before_owners)
        )
        now = network.storage_placements(network_rest.adapters(data, kind, now_owners))
    else:
        before = network.adapter_placements(baseline)
        now = network.adapter_placements(data) if status == "PASS" else None
    if before is None or now is None:
        raise StateUnreadable(
            f"could not compare {inputs.lpar_name}'s {kind} adapters", findings
        )
    if now != before:
        findings.append(
            Finding(
                f"{kind} off its baseline",
                f"{inputs.lpar_name}'s {kind} adapters differ from the run's baseline",
                network.placement_drift(before, now),
            )
        )


async def _compare_adapters(
    call, inputs: NetworkInputs, findings: list[Finding], unreadable: list[str]
) -> None:
    paired = []
    for kind in inputs.adapters:
        if kind in network_rest.REMOTE_FIELDS:
            paired.append(kind)
        else:
            try:
                await _compare_adapter(call, inputs, kind, findings)
            except StateUnreadable as error:
                unreadable.append(str(error))
    if not paired and not inputs.rest_reads:
        return
    try:
        owners = await _rest_owners(call, inputs)
    except ValueError:
        unreadable.append("Could not verify paired REST ownership")
        return
    _check_saved_adapters(inputs, owners[0], unreadable)
    for kind in paired:
        try:
            await _compare_adapter(call, inputs, kind, findings, owners=owners)
        except ValueError:
            unreadable.append(f"Could not verify {kind} REST ownership")


async def _network_inventory(
    call, inputs: NetworkInputs, unreadable: list[str]
) -> list[Finding]:
    findings: list[Finding] = []
    system = inputs.system_name
    status, data = await call("hmc_list_virtual_networks", system_name_or_uuid=system)
    if status != "PASS" or not isinstance(data, list):
        raise StateUnreadable(f"could not list the virtual networks ({status})")
    if inputs.vlan is not None:
        for entry in data:
            resource = entry.get("Resource", entry) if isinstance(entry, dict) else {}
            if network.as_int(resource.get("NetworkVLANID")) == inputs.vlan:
                findings.append(
                    Finding(
                        "network left on the test VLAN",
                        f"{resource.get('NetworkName')!r} ({entry.get('UUID')}) is on "
                        f"VLAN {inputs.vlan}, which was unused before the run",
                        "hmc_delete_virtual_network with that network_uuid, after "
                        "confirming it is the run's (its name starts "
                        f"{network.NAME_PREFIX})",
                    )
                )
    await _compare_adapters(call, inputs, findings, unreadable)
    findings += await _network_labels(call, inputs, findings)
    return findings


def _recorded_mapping(row: dict) -> dict | None:
    if (
        type(row.get("subtask")) is not int
        or row["subtask"] != network.SUBTASK
        or row.get("status") != "PASS"
        or row.get("result") != "observed"
    ):
        return None
    return network_mappings.recorded(row.get("data"))


async def _check_mappings(rows: tuple[dict, ...], found: list[Finding]) -> None:
    if not rows:
        return
    saved = [_recorded_mapping(row) for row in rows]
    before = saved[0]
    if rows[0]["tool"] != network_mappings.BASELINE or before is None:
        raise StateUnreadable("ST9 mapping baseline unavailable", found)
    drift = Finding(
        "vSCSI mappings off baseline",
        "The current or recorded ST9 mapping inventory differs from its baseline.",
        "Inspect the serving VIOS and client mappings before retrying.",
    )
    if any(item is not None and item != before for item in saved):
        found.append(drift)
    try:
        current = await network_mappings.read(
            before["system"],
            before["client"],
            before["client_id"],
            before["vios"],
            before["server_id"],
        )
    except (ValueError, KeyError, HMCError, OSError) as error:
        raise StateUnreadable("Cannot verify ST9 mapping inventory", found) from error
    if current != before and drift not in found:
        found.append(drift)
    if None in saved:
        raise StateUnreadable("ST9 mapping observation failed", found)


async def _network_labels(
    call, inputs: NetworkInputs, found: list[Finding]
) -> list[Finding]:
    findings: list[Finding] = []
    status, groups = await call(
        "hmc_list_vios_vfc_group_labels", system_name_or_uuid=inputs.system_name
    )
    if status == "PASS" and isinstance(groups, list):
        left = sorted(
            str(network.group_name(row))
            for row in groups
            if isinstance(row, dict)
            and str(network.group_name(row)).startswith(network.LABEL_PREFIX)
        )
        if left:
            findings.append(
                Finding(
                    "vFC group label left",
                    f"{left} carry the run's prefix",
                    f"labelvios -m {shlex.quote(inputs.system_name)} -o r -l <label>",
                )
            )
    elif inputs.groups_read:
        raise StateUnreadable("could not list the vFC group labels", found + findings)
    if inputs.fc_labels is None:
        return findings
    before = {
        (str(row.get("name")), str(row.get("port_name"))): str(
            row.get("port_label") or ""
        )
        for row in inputs.fc_labels
        if isinstance(row, dict)
    }
    for vios in sorted({name for name, _ in before}):
        status, rows = await call(
            "hmc_list_vios_fc_port_labels",
            system_name_or_uuid=inputs.system_name,
            vios_name=vios,
        )
        if status != "PASS" or not isinstance(rows, list):
            raise StateUnreadable(
                f"could not list {vios}'s FC-port labels", found + findings
            )
        now = {
            (str(row.get("name")), str(row.get("port_name"))): str(
                row.get("port_label") or ""
            )
            for row in rows
            if isinstance(row, dict)
        }
        for key, label in before.items():
            if key[0] == vios and now.get(key) != label:
                findings.append(
                    Finding(
                        "FC-port label off its original",
                        f"{vios} {key[1]} reads {now.get(key)!r}, was {label!r}",
                        "hmc_set_vios_fc_port_label with the original label"
                        if label
                        else "hmc_remove_vios_fc_port_label",
                    )
                )
    return findings
