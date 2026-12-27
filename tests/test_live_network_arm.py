"""The network live arm (ST2 reads, ST9 round trips, #629) against a scripted HMC."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from storage.volume_group_fixtures import VIOS as VIOS_ID

_RUNNER_PATH = Path(__file__).parents[1] / "scripts" / "live_test_runner.py"
sys.path.insert(0, str(_RUNNER_PATH.parent))
from live_test import config as live_config  # noqa: E402
from live_test import network_native, runner  # noqa: E402
from live_test.arms import network  # noqa: E402

SYSTEM = "acmesys9"
SYSTEM_ID = "11111111-1111-4111-8111-111111111111"
LPAR_ID = "22222222-2222-4222-8222-222222222222"
LPAR = "acmesys9-lp3"
VIOS = "vios-A"
EXISTING = {"0000000E-0000-4000-8000-00000000000E": (3100, "existing-net")}
SCSI_TOWARD_LPAR = "vios-A,1,11,server,3,2\nacmesys9-lp3,3,2,client,1,11\n"
SCSI_ANY = "vios-A,1,12,server,any,any\n"
FC_SERVER = {
    "lpar_name": VIOS,
    "lpar_id": "1",
    "slot_num": "31",
    "adapter_type": "server",
    "remote_lpar_id": "3",
    "remote_slot_num": "31",
}
REMOTE_FIELDS = {
    "VirtualSCSIClientAdapter": ("RemoteLogicalPartitionID", "RemoteSlotNumber"),
    "VirtualFibreChannelClientAdapter": (
        "ConnectingPartitionID",
        "ConnectingVirtualSlotNumber",
    ),
}
#: Both ends of a paired client adapter, as the HMC names them in REST.
ENDS = {
    "LocalPartitionID": "3",
    "ConnectingPartition": {
        "href": f"/rest/api/uom/ManagedSystem/{SYSTEM_ID}/VirtualIOServer/{VIOS_ID}"
    },
}
#: What the partition and system hold before the run; the run must leave it intact.
PRE_EXISTING_ADAPTERS = {
    "ClientNetworkAdapter": {
        "0000C0A0-0000-4000-8000-000000000000": {
            "VirtualSlotNumber": "3",
            "PortVLANID": "1",
        }
    },
    "VirtualSCSIClientAdapter": {
        "0000C05C-0000-4000-8000-000000000000": {
            "VirtualSlotNumber": "2",
            "RemoteLogicalPartitionID": "1",
            "RemoteSlotNumber": "11",
            **ENDS,
        }
    },
    "VirtualFibreChannelClientAdapter": {},
    "VirtualNICDedicated": {},
}
PRE_EXISTING_GROUP = "prod-group"


def _pre_existing() -> dict[str, dict[str, dict[str, Any]]]:
    return {
        t: {k: dict(v) for k, v in a.items()} for t, a in PRE_EXISTING_ADAPTERS.items()
    }


MUTATIONS = (
    "hmc_create_virtual_network",
    "hmc_delete_virtual_network",
    "hmc_add_network_adapter",
    "hmc_add_vscsi_adapter",
    "hmc_add_vfc_adapter",
    "hmc_delete_adapter",
    "hmc_set_vios_fc_port_label",
    "hmc_remove_vios_fc_port_label",
    "hmc_create_vios_vfc_group_label",
    "hmc_update_vios_vfc_group_label",
    "hmc_remove_vios_vfc_group_label",
)


#: The client network adapter request the October-passing run sent (before b75c838e).
N1_REQUEST = {
    "lpar_name_or_uuid",
    "port_vlan_id",
    "virtual_switch_id",
    "system_name_or_uuid",
}


@dataclass
class FakeHMC:
    """An HMC answering the arm's calls; each knob injects one behaviour."""

    state: str = "Not Activated"
    scsi: str = SCSI_TOWARD_LPAR
    fc: list[dict[str, str]] = field(default_factory=lambda: [dict(FC_SERVER)])
    networks: dict[str, tuple[int, str]] = field(default_factory=lambda: dict(EXISTING))
    adapters: dict[str, dict[str, dict[str, Any]]] = field(
        default_factory=_pre_existing
    )
    fc_labels: dict[str, str] = field(default_factory=lambda: {"fcs0": ""})
    groups: set[str] = field(default_factory=lambda: {PRE_EXISTING_GROUP})
    servers_change_on_add: bool = False
    mappings_change_on_add: bool = False
    reidentify_on_add: bool = False
    collision_updates_in_place: bool = False
    collision_fails_but_applies: bool = False
    unknown_delete_fails_but_applies: bool = False
    create_status: str = "PASS"
    create_takes_effect: bool = True
    duplicate_vlan_accepted: bool = False
    network_delete_fails: bool = False
    adapter_delete_fails: bool = False
    adapter_add_status: str = "PASS"
    adapter_add_takes_effect: bool = True
    switches: list[str] = field(default_factory=lambda: ["0"])
    trunk_switches: list[object] = field(default_factory=lambda: ["0"])
    vios_status: str = "PASS"
    absent_port_accepted: bool = False
    labels_refused: bool = False
    group_remove_fails: bool = False
    adds_twice: bool = False
    collision_accepted: bool = False
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    counter: int = 0
    mapped: bool = True
    mapping_server: str | None = VIOS_ID
    other_groups: tuple[str, ...] = ()
    #: Adapter UUID -> the native client row of an adapter that the run added.
    native: dict[str, dict[str, str]] = field(default_factory=dict)

    def _new_uuid(self) -> str:
        self.counter += 1
        return f"0000{self.counter:04d}-0000-4000-8000-000000000000"

    def answer(self, tool: str, kwargs: dict[str, Any]) -> tuple[str, Any]:
        self.calls.append((tool, kwargs))
        handler = getattr(self, f"_{tool}", None)
        if handler is None:
            return "PASS", []
        return handler(kwargs)

    def _hmc_get_system(self, kwargs):
        assert kwargs == {"system_name_or_uuid": SYSTEM}
        return "PASS", {"UUID": SYSTEM_ID}

    def _hmc_get_lpar(self, kwargs):
        assert kwargs == {"system_name_or_uuid": SYSTEM, "lpar_name_or_uuid": LPAR}
        return "PASS", {"UUID": LPAR_ID}

    def pair(self, kind: str, slot: str, server: str, ports: str = "") -> None:
        """List one more adapter over REST, for a native row that a test supplies."""
        number, remote = REMOTE_FIELDS[kind]
        self.adapters[kind][self._new_uuid()] = {
            "VirtualSlotNumber": slot,
            number: "1",
            remote: server,
            **ENDS,
            **({"WWPNs": ports} if ports else {}),
        }

    def show(self, kind: str, identity: str, resource: dict[str, Any]) -> None:
        """Record the native row of one added client adapter."""
        partition, slot = REMOTE_FIELDS[kind]
        self.native[identity] = {
            "lpar_name": LPAR,
            "lpar_id": "3",
            "slot_num": resource["VirtualSlotNumber"],
            "adapter_type": "client",
            "remote_lpar_id": resource[partition],
            "remote_slot_num": resource[slot],
        }
        if "WWPNs" in resource:
            ports = resource["WWPNs"].casefold().replace(" ", ",")
            self.native[identity]["wwpns"] = ports

    def shown(self, kind: str) -> list[dict[str, str]]:
        """The native rows of the added adapters that are still listed."""
        listed = {key.casefold() for key in self.adapters[kind]}
        return [row for key, row in self.native.items() if key.casefold() in listed]

    def _hmc_run_command(self, kwargs):
        cmd = kwargs["cmd"]
        if cmd.startswith("lssyscfg"):
            return "PASS", f"{LPAR},3,{self.state},1\n"
        if cmd == f"lslabelvios -r group -m {SYSTEM} -F name,resource":
            rows = [f"{name},vfc" for name in self.groups] + list(self.other_groups)
            return "PASS", "\n".join(rows) if rows else "No results were found."
        if "--rsubtype scsi" in cmd:
            added = self.shown("VirtualSCSIClientAdapter")
            text = self.scsi + "".join(",".join(row.values()) + "\n" for row in added)
            return "PASS", text or "No results were found.\n"
        return "FAIL", f"unscripted command {cmd}"

    def _hmc_list_fc_ports(self, _kwargs):
        added = self.shown("VirtualFibreChannelClientAdapter")
        return "PASS", [dict(row) for row in (*self.fc, *added)]

    def _hmc_list_virtual_switches(self, _kwargs):
        return "PASS", [
            {"UUID": f"sw-{switch}", "Resource": {"SwitchID": switch}}
            for switch in self.switches
        ]

    def _hmc_list_lpars(self, _kwargs):
        resource = {"PartitionName": LPAR, "PartitionID": "3"}
        return "PASS", {
            "entries": [{"UUID": LPAR_ID, "Resource": resource}],
            "unreadable_systems": [],
        }

    def _hmc_list_vios(self, _kwargs):
        if self.vios_status != "PASS":
            return self.vios_status, "HTTP 500"
        trunks = [{"VirtualSwitchID": switch} for switch in self.trunk_switches]
        # A lone trunk adapter parses as a mapping, several as a list.
        group = {"TrunkAdapter": trunks[0] if len(trunks) == 1 else trunks}
        resource = {"TrunkAdapters": group} if trunks else {}
        resource.update(PartitionName=VIOS, PartitionID="1")
        return "PASS", {
            "entries": [{"UUID": VIOS_ID, "Resource": resource}],
            "unreadable_systems": [],
        }

    def _hmc_list_virtual_networks(self, _kwargs):
        return "PASS", [
            {"UUID": key, "Resource": {"NetworkVLANID": str(vlan), "NetworkName": name}}
            for key, (vlan, name) in self.networks.items()
        ]

    def _hmc_create_virtual_network(self, kwargs):
        vlan = kwargs["vlan_id"]
        taken = any(v == vlan for v, _ in self.networks.values())
        if taken and not self.duplicate_vlan_accepted:
            return "FAIL", _device_refusal(
                "ToolError: Error calling tool 'hmc_create_virtual_network': "
                f"PUT /rest/api/uom/ManagedSystem/{SYSTEM_ID}/VirtualNetwork failed (HTTP 409): "
                f"HSCL1234 VLAN {kwargs['vlan_id']} already in use"
            )
        if self.create_takes_effect:
            self.networks[self._new_uuid()] = (vlan, kwargs["name"])
        return self.create_status, {} if self.create_status == "PASS" else "timed out"

    def _hmc_delete_virtual_network(self, kwargs):
        if self.network_delete_fails:
            return "FAIL", "refused"
        self.networks.pop(kwargs["network_uuid"], None)
        return "PASS", kwargs["network_uuid"]

    def _hmc_list_adapters(self, kwargs):
        return "PASS", [
            {"UUID": key, "Resource": dict(resource)}
            for key, resource in self.adapters[kwargs["adapter_type"]].items()
        ]

    def _hmc_add_network_adapter(self, kwargs):
        if not self.adapter_add_takes_effect:
            return self.adapter_add_status, "HTTP 500 HSCLB021"
        identity = self._new_uuid()
        resource = {
            "PortVLANID": str(kwargs["port_vlan_id"]),
            "VirtualSwitchID": str(kwargs["virtual_switch_id"]),
        }
        self.adapters["ClientNetworkAdapter"][identity] = resource
        return self.adapter_add_status, {"UUID": identity, "Resource": dict(resource)}

    def _add_client(self, adapter_type, kwargs):
        partition, slot = REMOTE_FIELDS[adapter_type]
        if kwargs.get("slot_number") is not None and self.collision_updates_in_place:
            existing = self.adapters["VirtualSCSIClientAdapter"]
            for resource in existing.values():
                if resource["VirtualSlotNumber"] == str(kwargs["slot_number"]):
                    resource["RemoteSlotNumber"] = str(kwargs["vios_slot"])
            return "PASS", {}
        used = {"2"} | {
            str(r.get("VirtualSlotNumber"))
            for r in self.adapters[adapter_type].values()
        }
        if str(kwargs.get("slot_number")) in used and not self.collision_accepted:
            if self.collision_fails_but_applies:
                self.adapters[adapter_type][self._new_uuid()] = {partition: "1"}
            return "FAIL", _device_refusal(
                f"ToolError: Error calling tool '{ADD_TOOL[adapter_type]}': "
                f"PUT /rest/api/uom/LogicalPartition/{LPAR_ID}/{adapter_type} failed (HTTP 400): "
                f"HSCL1234 slot {kwargs['slot_number']} in use"
            )
        if self.servers_change_on_add:
            self.scsi += "vios-A,1,99,server,any,any\n"
            self.fc.append({**FC_SERVER, "slot_num": "99"})
        if self.mappings_change_on_add:
            self.mapped = False
        if self.reidentify_on_add:
            listed = self.adapters["VirtualSCSIClientAdapter"]
            for key in list(listed):
                listed[f"F{key[1:]}"] = listed.pop(key)
        for _ in range(2 if self.adds_twice else 1):
            identity = self._new_uuid()
            resource = {
                "VirtualSlotNumber": str(
                    kwargs.get("slot_number") or 20 + self.counter
                ),
                partition: str(kwargs["vios_partition_id"]),
                slot: str(kwargs["vios_slot"]),
                **ENDS,
            }
            if adapter_type == "VirtualFibreChannelClientAdapter":
                ports = 2 * self.counter
                resource["WWPNs"] = f"C05076{ports:010X} C05076{ports + 1:010X}"
            self.adapters[adapter_type][identity] = resource
            self.show(adapter_type, identity, resource)
        return "PASS", {
            "UUID": identity,
            "ResourceType": adapter_type,
            "Resource": dict(resource),
        }

    def _hmc_add_vscsi_adapter(self, kwargs):
        return self._add_client("VirtualSCSIClientAdapter", kwargs)

    def _hmc_add_vfc_adapter(self, kwargs):
        return self._add_client("VirtualFibreChannelClientAdapter", kwargs)

    def _hmc_delete_adapter(self, kwargs):
        listed = self.adapters[kwargs["adapter_type"]]
        if kwargs["adapter_uuid"] not in listed:
            if self.unknown_delete_fails_but_applies:
                listed[self._new_uuid()] = {"PortVLANID": "9"}
            return "FAIL", _device_refusal(
                "ToolError: Error calling tool 'hmc_delete_adapter': "
                f"DELETE /rest/api/uom/LogicalPartition/{LPAR_ID}/ClientNetworkAdapter/"
                f"{kwargs['adapter_uuid']} failed (HTTP 404)"
            )
        if self.adapter_delete_fails:
            return "FAIL", "refused"
        del listed[kwargs["adapter_uuid"]]
        return "PASS", "deleted"

    def _hmc_list_vios_fc_port_labels(self, _kwargs):
        if self.labels_refused:
            return "FAIL", "HSCL label administration is not supported"
        return "PASS", [
            {"name": VIOS, "lpar_id": "1", "port_name": port, "port_label": label}
            for port, label in self.fc_labels.items()
        ]

    def _hmc_set_vios_fc_port_label(self, kwargs):
        port = kwargs["port_name"]
        if port not in self.fc_labels and not self.absent_port_accepted:
            return "FAIL", _label_refusal(
                "hmc_set_vios_fc_port_label",
                _port_command(kwargs),
                f"port {port} not found",
            )
        if port in self.fc_labels:
            self.fc_labels[port] = kwargs["label"]
        return "PASS", {}

    def _hmc_remove_vios_fc_port_label(self, kwargs):
        if kwargs["port_name"] in self.fc_labels:
            self.fc_labels[kwargs["port_name"]] = ""
        return "PASS", {}

    def _hmc_list_vios_vfc_group_labels(self, _kwargs):
        if self.labels_refused:
            return "FAIL", "HSCL label administration is not supported"
        return "PASS", [
            {"name": name, "resource": "vfc", "type": "include", "vios": f"{VIOS}/1"}
            for name in self.groups
        ]

    def _hmc_create_vios_vfc_group_label(self, kwargs):
        if len(kwargs["label"]) > 16:
            return "FAIL", "HSCLC3A4 The VIOS group label is too long"
        if kwargs["label"] in self.groups:
            return "FAIL", _label_refusal(
                "hmc_create_vios_vfc_group_label",
                _group_command(kwargs),
                f"label {kwargs['label']} exists",
            )
        self.groups.add(kwargs["label"])
        return "PASS", {}

    def _hmc_update_vios_vfc_group_label(self, kwargs):
        if len(kwargs["new_name"]) > 16:
            return "FAIL", "HSCLC3A4 The VIOS group label is too long"
        self.groups.discard(kwargs["label"])
        self.groups.add(kwargs["new_name"])
        return "PASS", {}

    def _hmc_remove_vios_vfc_group_label(self, kwargs):
        if self.group_remove_fails:
            return "FAIL", "refused"
        self.groups.discard(kwargs["label"])
        return "PASS", {}

    def mutations(self) -> list[str]:
        return [tool for tool, _ in self.calls if tool in MUTATIONS]


def _state(monkeypatch, hmc: FakeHMC, group: str | None = "network", *, http=False):
    async def mapping_read(system, client, client_id, vios, server_id):
        target = {
            "kind": "VirtualDisk",
            "name": "lv0",
            "address": None,
            "client_slot": "2",
            "server_slot": "11",
        }
        return {
            "system": system,
            "client": client,
            "client_id": client_id,
            "vios": vios,
            "server": hmc.mapping_server,
            "server_id": server_id,
            "mappings": {"vhost0/vtd0": target} if hmc.mapped else {},
        }

    if not http:
        monkeypatch.setattr(network.network_mappings, "read", mapping_read)

    async def scripted(_state, _client, tool, **kwargs):
        return hmc.answer(tool, kwargs)

    monkeypatch.setattr(runner.RunState, "call", scripted)
    config = live_config.LiveTestConfig(system_name=SYSTEM, lp3_name=LPAR)
    return runner.RunState(config=config, group=group)


async def _run(monkeypatch, hmc: FakeHMC, group: str | None = "network"):
    state = _state(monkeypatch, hmc, group)
    await network.mutate_virtual_networking(object(), state)
    return state


def _results(state) -> dict[str, str]:
    """Each operation's result; one failed observation of several makes it "failed"."""
    results: dict[str, str] = {}
    for entry in state.observations:
        if results.get(entry["operation"]) != "failed":
            results[entry["operation"]] = entry["observation"]["result"]
    return results


def _observation(state, operation: str, which: int = 0) -> dict[str, Any]:
    return [
        entry["observation"]
        for entry in state.observations
        if entry["operation"] == operation
    ][which]


def _manual(state) -> list[str]:
    return [
        str(row["data"])
        for row in state.results
        if "MANUAL RECOVERY REQUIRED" in str(row["data"])
    ]


STORAGE = ("VirtualSCSIClientAdapter", "VirtualFibreChannelClientAdapter")
ADD_TOOL = dict(zip(STORAGE, ("hmc_add_vscsi_adapter", "hmc_add_vfc_adapter")))
FOREIGN = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"


def _storage_deletes(hmc: FakeHMC, adapter_type: str) -> list[str]:
    return [
        kwargs["adapter_uuid"]
        for tool, kwargs in hmc.calls
        if tool == "hmc_delete_adapter" and kwargs["adapter_type"] == adapter_type
    ]


def _paired_added(hmc: FakeHMC, adapter_type: str) -> bool:
    return any(
        tool == ADD_TOOL[adapter_type] and kwargs["slot_number"] is None
        for tool, kwargs in hmc.calls
    )


def _on_post_add_read(hmc: FakeHMC, adapter_type: str, change) -> None:
    """Apply `change` to the fake's listing just before the first read after the paired add."""
    original = hmc._hmc_list_adapters
    done = False

    def read(kwargs):
        nonlocal done
        if (
            not done
            and kwargs["adapter_type"] == adapter_type
            and _paired_added(hmc, adapter_type)
        ):
            done = True
            change(hmc.adapters[adapter_type])
        return original(kwargs)

    hmc._hmc_list_adapters = read


def _port_command(kwargs):
    return (
        f"labelvios -m {kwargs['system_name_or_uuid']} -o s -l {kwargs['label']} "
        f"-i resource=fcport,port_name={kwargs['port_name']},vios_names={kwargs['vios_name']}"
    )


def _group_command(kwargs):
    (vios,) = kwargs["vios_names"]
    return (
        f"labelvios -m {kwargs['system_name_or_uuid']} -o a -l {kwargs['label']} "
        f"-i resource=vfc,vios_names={vios}"
    )


def _label_refusal(tool, command, response):
    return _device_refusal(
        f"ToolError: Error calling tool '{tool}': SSH command {command!r} "
        f"failed with exit status 1: HSCL1234 {response}"
    )


def _device_refusal(message):
    from fastmcp.exceptions import ToolError
    from live_test.observation import classify_failure

    return classify_failure(ToolError(message.removeprefix("ToolError: ")))


ST9_OPERATIONS = {
    "network.create_network",
    "network.delete_network",
    "adapter.add_network",
    "adapter.delete",
    "adapter.add_vscsi",
    "adapter.add_vfc",
    "vios_label.set_fc_port",
    "vios_label.remove_fc_port",
    "vios_label.create_vfc_group",
    "vios_label.update_vfc_group",
    "vios_label.remove_vfc_group",
}


@pytest.mark.asyncio
async def test_other_groups_skip_without_any_call(monkeypatch):
    hmc = FakeHMC()

    state = await _run(monkeypatch, hmc, group="round2")

    assert hmc.calls == []
    assert not state.results


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "row",
    [
        None,
        "",
        "3,Not Activated",
        "3,Not Activated,0",
        "3,Not Activated,01",
        "3,Not Activated,1 ",
        "3,Not Activated,1,0",
        "0,Not Activated,1",
        ",Not Activated,1",
        "x,Not Activated,1",
        "3,Running,1",
        f"3,Not Activated,1\n{LPAR},4,Not Activated,0",
    ],
)
async def test_st9_requires_one_applied_partition(monkeypatch, row):
    hmc = FakeHMC()
    reply = f"{LPAR},{row}" if row is not None else "other,3,Not Activated,1"
    monkeypatch.setattr(hmc, "_hmc_run_command", lambda kwargs: ("PASS", reply))
    state = await _run(monkeypatch, hmc)
    assert not state.observations
    assert len(hmc.calls) == 1
    assert hmc.calls[0][1]["cmd"] == (
        f"lssyscfg -r lpar -m {SYSTEM} --filter lpar_names={LPAR} "
        "-F name,lpar_id,state,resource_config"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        None,
        {},
        {"PartitionID": "4"},
        {"PartitionID": None},
        {"PartitionName": "other"},
        {"PartitionName": {"text": LPAR, "value": "other"}},
        {"PartitionState": {"text": "not activated", "value": "running"}},
        {"PartitionState": {"text": "not activated"}},
        {"PartitionState": "running"},
        {"PartitionState": ""},  # live-vocabulary: allow malformed state must stop ST9
    ],
)
async def test_st9_rest_must_agree_with_cli(monkeypatch, change):
    hmc = FakeHMC()
    resource = {
        "PartitionName": LPAR,
        "PartitionID": "3",
        "PartitionState": "not activated",
    }
    if change is None:
        resource = {
            key: {"@attrs": {"ksv": "V1_2_0"}, "text": value}
            for key, value in resource.items()
        }
    else:
        resource.update(change)
    monkeypatch.setattr(
        hmc,
        "_hmc_get_lpar",
        lambda kwargs: ("PASS", {"UUID": LPAR_ID, "Resource": resource}),
    )
    state = await _run(monkeypatch, hmc)
    if change:
        assert not hmc.mutations()
        assert any(row["status"] == "FAIL" for row in state.results)
    else:
        assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")


@pytest.mark.asyncio
async def test_an_activated_partition_changes_nothing(monkeypatch):
    hmc = FakeHMC(state="Running")

    state = await _run(monkeypatch, hmc)

    assert hmc.mutations() == []
    assert state.observations == []


@pytest.mark.asyncio
async def test_round_trips_promote_every_st9_operation_and_restore_the_baseline(
    monkeypatch,
):
    hmc = FakeHMC(fc_labels={"fcs0": "prod-a", "fcs1": ""})

    state = await _run(monkeypatch, hmc)

    assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")
    assert all(row["status"] == "PASS" for row in state.results)
    assert hmc.networks == EXISTING
    assert hmc.adapters == _pre_existing()
    assert hmc.fc_labels == {"fcs0": "prod-a", "fcs1": ""}
    assert hmc.groups == {PRE_EXISTING_GROUP}
    # Nothing that existed before the run is ever a delete or remove target.
    pre_existing = {k for listed in PRE_EXISTING_ADAPTERS.values() for k in listed}
    deleted_adapters = {
        k["adapter_uuid"] for t, k in hmc.calls if t == "hmc_delete_adapter"
    }
    assert deleted_adapters.isdisjoint(pre_existing)
    removed_groups = {
        k["label"] for t, k in hmc.calls if t == "hmc_remove_vios_vfc_group_label"
    }
    assert PRE_EXISTING_GROUP not in removed_groups
    compares = [r for r in state.results if r["tool"].startswith("network baseline")]
    assert compares and all(r["status"] == "PASS" for r in compares)
    # The existing network is never a delete target.
    deleted = [
        k["network_uuid"] for t, k in hmc.calls if t == "hmc_delete_virtual_network"
    ]
    assert set(deleted).isdisjoint(EXISTING)
    create = next(k for t, k in hmc.calls if t == "hmc_create_virtual_network")
    assert create["vlan_id"] == 3101
    assert _manual(state) == []


@pytest.mark.asyncio
async def test_a_refused_vlan_create_is_a_failure_not_a_skip(monkeypatch):
    """The 406 declaration is gone: the live run settles it."""
    hmc = FakeHMC(create_status="FAIL", create_takes_effect=False)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "network.create_network")
    assert observation["result"] == "failed"
    assert "create-accepted" not in observation["assertions"]
    assert "network.delete_network" not in _results(state)
    assert "hmc_add_network_adapter" not in hmc.mutations()
    # The other round trips still run.
    assert _results(state)["adapter.add_vscsi"] == "passed"


@pytest.mark.asyncio
async def test_a_create_that_failed_but_took_effect_is_reconciled_away(monkeypatch):
    hmc = FakeHMC(create_status="FAIL")

    state = await _run(monkeypatch, hmc)

    assert hmc.networks == EXISTING
    observation = _observation(state, "network.create_network")
    assert observation["result"] == "failed"
    assert observation["cleanup"] == "passed"
    assert _results(state)["network.delete_network"] == "passed"


@pytest.mark.asyncio
async def test_an_accepted_duplicate_vlan_fails_its_assertion_and_is_deleted(
    monkeypatch,
):
    hmc = FakeHMC(duplicate_vlan_accepted=True)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "network.create_network", -1)
    assert "duplicate-vlan-refused" not in observation["assertions"]
    assert observation["result"] == "failed"
    assert hmc.networks == EXISTING


@pytest.mark.asyncio
async def test_a_failed_adapter_reversal_stops_every_later_mutation(monkeypatch):
    hmc = FakeHMC(adapter_delete_fails=True)

    state = await _run(monkeypatch, hmc)

    mutations = hmc.mutations()
    assert "hmc_add_vscsi_adapter" not in mutations
    assert "hmc_set_vios_fc_port_label" not in mutations
    assert "hmc_delete_virtual_network" not in mutations
    assert len(_manual(state)) == 2
    assert any(row["tool"] == "remaining round trips" for row in state.results)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["failed", "drift", "missing"])
async def test_st9_duplicate_delete_requires_unchanged_remainder(monkeypatch, fault):
    hmc = FakeHMC(duplicate_vlan_accepted=True)
    delete = hmc._hmc_delete_virtual_network

    def changed(kwargs):
        result = delete(kwargs)
        remaining = hmc.networks.keys() - EXISTING.keys()
        if remaining:
            if fault == "failed":
                return "FAIL", "failed after applying"
            key = next(iter(remaining))
            if fault == "missing":
                del hmc.networks[key]
            else:
                hmc.networks[key] = 3102, "other"
        return result

    monkeypatch.setattr(hmc, "_hmc_delete_virtual_network", changed)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    # The round trip's own delete, then the first of the test's two.
    assert hmc.mutations().count("hmc_delete_virtual_network") == 2


@pytest.mark.asyncio
async def test_a_failed_network_delete_records_manual_recovery_and_stops(monkeypatch):
    hmc = FakeHMC(network_delete_fails=True)

    state = await _run(monkeypatch, hmc)

    assert _results(state)["network.delete_network"] == "failed"
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    assert any("hmcpctl-live-vlan3101-" in text for text in _manual(state))


@pytest.mark.asyncio
async def test_a_slot_open_to_any_partition_is_never_used(monkeypatch):
    hmc = FakeHMC(scsi=SCSI_TOWARD_LPAR + SCSI_ANY)

    await _run(monkeypatch, hmc)

    adds = [k for t, k in hmc.calls if t == "hmc_add_vscsi_adapter"]
    assert adds and all(k["vios_slot"] == 11 for k in adds)


def _owned(hmc, state):
    """An arm that has read the REST owner inventory, as each run does first."""
    arm = network._Arm(None, state)
    lpars, vioses = hmc._hmc_list_lpars({})[1], hmc._hmc_list_vios({})[1]
    arm.owners = network.network_rest.owners(SYSTEM, SYSTEM_ID, LPAR, lpars, vioses)
    return arm


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_type", "tool"),
    [
        ("VirtualSCSIClientAdapter", "hmc_add_vscsi_adapter"),
        ("VirtualFibreChannelClientAdapter", "hmc_add_vfc_adapter"),
    ],
)
async def test_no_assigned_server_slot_names_the_unattempted_add(
    monkeypatch, adapter_type, tool
):
    hmc = FakeHMC(scsi=SCSI_ANY, fc=[{**FC_SERVER, "remote_lpar_id": "7"}])
    hmc.adapters["VirtualSCSIClientAdapter"].clear()
    state = _state(monkeypatch, hmc)
    await _owned(hmc, state).client_round_trip(
        adapter_type, network._Boundary("3", VIOS, "1")
    )

    assert not hmc.mutations()
    assert not state.observations
    (skip,) = [row for row in state.results if row["status"] == "SKIP"]
    assert skip["tool"] == f"{tool} ({adapter_type} round trip)"
    assert "no server slot" in skip["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lpar_id", "vios_id", "name"),
    [
        ("03", "1", VIOS),
        ("4", "1", VIOS),
        ("3", "01", VIOS),
        ("3", "2", VIOS),
        ("3", "1", "other"),
    ],
)
async def test_slot_absence_requires_a_consistent_boundary(
    monkeypatch, lpar_id, vios_id, name
):
    hmc = FakeHMC(fc=[{**FC_SERVER, "remote_lpar_id": "7"}])
    state = _state(monkeypatch, hmc)
    with pytest.raises(network._Stop, match="the partition names or numbers differ"):
        await _owned(hmc, state).client_round_trip(
            "VirtualFibreChannelClientAdapter",
            network._Boundary(lpar_id, name, vios_id),
        )
    assert not hmc.mutations()
    assert "SKIP" not in {row["status"] for row in state.results}


@pytest.mark.asyncio
async def test_serving_id_drift_cannot_excuse_both_adapter_adds(monkeypatch):
    hmc = FakeHMC(scsi="vios-A,01,11,server,3,2\n")
    state = await _run(monkeypatch, hmc)
    assert not hmc.mutations()
    assert "row 1: lpar_id '01'" in _manual(state)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_type", "field"),
    [(kind, field) for kind, fields in REMOTE_FIELDS.items() for field in fields],
)
async def test_slot_absence_requires_readable_client_pairing(
    monkeypatch, adapter_type, field
):
    hmc = FakeHMC(scsi=SCSI_ANY, fc=[])
    hmc.adapters[adapter_type] = {LPAR_ID: {"VirtualSlotNumber": "7", field: "bad"}}
    state = _state(monkeypatch, hmc)
    await network._Arm(None, state).client_round_trip(
        adapter_type, network._Boundary("3", VIOS, "1")
    )
    assert not hmc.mutations()
    assert state.results[-1]["note"] == "the baseline could not be read"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter_type", "index", "result"),
    [
        ("VirtualSCSIClientAdapter", 0, ("FAIL", "read failed")),
        ("VirtualFibreChannelClientAdapter", 0, ("FAIL", "read failed")),
        ("VirtualFibreChannelClientAdapter", 1, ("PASS", [{"UUID": "invalid"}])),
        ("VirtualFibreChannelClientAdapter", 1, ("PASS", [{"UUID": LPAR_ID}])),
        (
            "VirtualFibreChannelClientAdapter",
            1,
            ("PASS", [{"UUID": LPAR_ID, "Resource": {"VirtualSlotNumber": "-1"}}]),
        ),
    ],
)
async def test_unusable_baseline_cannot_establish_a_missing_slot(
    monkeypatch, adapter_type, index, result
):
    from unittest.mock import AsyncMock

    state = _state(monkeypatch, FakeHMC())
    reads = [("PASS", []), ("PASS", [])]
    reads[index] = result
    state.call = AsyncMock(side_effect=reads)
    await network._Arm(None, state).client_round_trip(
        adapter_type, network._Boundary("3", VIOS, "1")
    )

    assert not state.observations
    skip = state.results[-1]
    assert skip["status"] == "SKIP"
    assert skip["tool"] == f"{adapter_type} round trip"
    assert "baseline could not be read" in skip["note"]


@pytest.mark.asyncio
async def test_a_vfc_slot_open_to_any_partition_skips_the_vfc_round_trip(monkeypatch):
    hmc = FakeHMC(fc=[{**FC_SERVER, "remote_lpar_id": "any"}])

    state = await _run(monkeypatch, hmc)

    assert "hmc_add_vfc_adapter" not in hmc.mutations()
    assert "adapter.add_vfc" not in _results(state)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "",
        "partition",
        "slot",
        "status",
        "code",
        "tool",
        "extra",
        "drift",
        "vfc",
        "foreign",
        "missing",
        "empty",
    ],
)
async def test_st9_native_slot_collision(monkeypatch, fault):
    hmc = FakeHMC()
    kind = STORAGE[1] if fault == "vfc" else STORAGE[0]
    tool = ADD_TOOL[kind]
    original = getattr(hmc, "_" + tool)
    adapter = next(iter(hmc.adapters[STORAGE[0]].values()))
    if fault != "empty":
        adapter["LocalPartitionID"] = "3"
    adapter["VirtualSlotNumber"] = {"@attrs": {"ksv": "V1_2_0"}, "text": "2"}

    def collide(kwargs):
        if kwargs.get("slot_number") is None:
            return original(kwargs)
        if fault == "drift":
            hmc.adapters[kind][FOREIGN] = {}
        elif fault in {"foreign", "empty"}:
            adapter["LocalPartitionID"] = "4" if fault == "foreign" else ""
        elif fault == "missing":
            del adapter["LocalPartitionID"]
        message = (
            f"ToolError: Error calling tool '{tool}': "
            f"PUT /rest/api/uom/LogicalPartition/{LPAR_ID}/{kind} failed (HTTP 500): "
            "REST0126 Please find error details below\n"
            "[More than one virtual adapter has been specified for virtual slot number 2.  "
            "Please correct the configuration data and retry the command.\n]"
        )
        altered = {
            "partition": message.replace(LPAR_ID, FOREIGN),
            "slot": message.replace("number 2", "number 12"),
            "status": message.replace("500", "409"),
            "code": message.replace("REST0126", "REST019E"),
            "tool": message.replace(tool, ADD_TOOL[STORAGE[1]]),
            "extra": message + " more",
        }
        return "FAIL", _device_refusal(altered.get(fault, message))

    monkeypatch.setattr(hmc, "_" + tool, collide)
    state = await _run(monkeypatch, hmc)
    if fault:
        assert _manual(state)
        assert hmc.mutations()[-1] == tool
        assert not _paired_added(hmc, kind)
    else:
        assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["", "command", "label", "exit", "code", "extra", "drift", "short"]
)
async def test_st9_native_label_collision(monkeypatch, fault):
    hmc = FakeHMC()
    original = hmc._hmc_create_vios_vfc_group_label

    def collide(kwargs):
        label = kwargs["label"]
        if label not in hmc.groups:
            return original(kwargs)
        if fault == "drift":
            hmc.groups.add("other")
        command = _group_command(kwargs)
        message = (
            "ToolError: Error calling tool 'hmc_create_vios_vfc_group_label': "
            f"SSH command {command!r} failed with exit status 1: "
            f"HSCLC3A2 A VIOS group label with the name {label} "
            "already exists on the managed system."
        )
        altered = {
            "command": message.replace(VIOS, "other"),
            "label": message.replace(f"name {label}", "name other"),
            "short": message.split("status 1:")[0]
            + f"status 2: HSCLC3A2 label {label} exists",
            "exit": message.replace("status 1", "status 2"),
            "code": message.replace("HSCLC3A2", "HSCLC3A4"),
            "extra": message + "\nmore",
        }
        return "FAIL", _device_refusal(altered.get(fault, message))

    monkeypatch.setattr(hmc, "_hmc_create_vios_vfc_group_label", collide)
    state = await _run(monkeypatch, hmc)
    if fault == "drift":
        assert _manual(state)
        assert hmc.mutations()[-1] == "hmc_create_vios_vfc_group_label"
    result = _observation(state, "vios_label.create_vfc_group")
    assert ("duplicate-refused" in result["assertions"]) == (not fault)
    assert result["result"] == ("failed" if fault else "passed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "fault"),
    [
        (2, "member"),
        (2, "missing"),
        (3, "baseline"),
        (3, "duplicate"),
        (3, "rename"),
        (3, "failed"),
        (4, "member"),
        (5, "member"),
    ],
)
async def test_st9_group_custody(monkeypatch, phase, fault):
    hmc = FakeHMC()
    read = hmc._hmc_list_vios_vfc_group_labels
    reads = 1

    def inventory(kwargs):
        nonlocal reads
        if hmc.groups == {PRE_EXISTING_GROUP}:
            return read(kwargs)
        reads += 1
        status, rows = read(kwargs)
        if reads != phase:
            return status, rows
        group = next(row for row in rows if row["name"] != PRE_EXISTING_GROUP)
        if fault == "failed":
            return "FAIL", "unreadable"
        if fault == "duplicate":
            rows.append(dict(group))
        elif fault == "rename":
            group["name"] += "-r"
        elif fault == "missing":
            del group["vios"]
        elif fault == "baseline":
            next(row for row in rows if row["name"] == PRE_EXISTING_GROUP)["vios"] = (
                "other/2"
            )
        else:
            group["vios"] = "other/2"
        return status, rows

    monkeypatch.setattr(hmc, "_hmc_list_vios_vfc_group_labels", inventory)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_remove_vios_vfc_group_label" not in hmc.mutations()
    assert ("hmc_update_vios_vfc_group_label" in hmc.mutations()) == (phase >= 4)


@pytest.mark.asyncio
async def test_st9_group_custody_with_vios_names(monkeypatch):
    hmc = FakeHMC()

    def inventory(kwargs):
        return "PASS", [{"name": name, "vios_names": VIOS} for name in hmc.groups]

    monkeypatch.setattr(hmc, "_hmc_list_vios_vfc_group_labels", inventory)
    state = await _run(monkeypatch, hmc)
    assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["VirtualSlotNumber", "LocalPartitionID"])
async def test_st9_native_slot_must_still_be_occupied(monkeypatch, field):
    hmc = FakeHMC()
    next(iter(hmc.adapters[STORAGE[0]].values()))[field] = "9"
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_a_client_slot_collision_is_refused_and_asserted(monkeypatch):
    hmc = FakeHMC()

    state = await _run(monkeypatch, hmc)

    for operation in ("adapter.add_vscsi", "adapter.add_vfc"):
        assert "slot-collision-refused" in _observation(state, operation)["assertions"]
    collisions = [
        k for t, k in hmc.calls if t == "hmc_add_vscsi_adapter" and k["slot_number"]
    ]
    assert [k["slot_number"] for k in collisions] == [2]


@pytest.mark.asyncio
async def test_an_accepted_slot_collision_fails_and_stops_without_deleting(
    monkeypatch,
):
    hmc = FakeHMC(collision_accepted=True)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "adapter.add_vscsi")
    assert observation["result"] == "failed"
    assert "slot-collision-refused" not in observation["assertions"]
    assert _storage_deletes(hmc, "VirtualSCSIClientAdapter") == []
    assert _manual(state)
    assert "hmc_add_vfc_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_two_new_adapters_fail_the_add_and_stop_without_deleting(monkeypatch):
    hmc = FakeHMC(adds_twice=True)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "adapter.add_vscsi")
    assert observation["result"] == "failed"
    assert "adapter-added" not in observation["assertions"]
    assert observation["cleanup"] == "failed"
    assert _storage_deletes(hmc, "VirtualSCSIClientAdapter") == []
    assert _manual(state)


@pytest.mark.asyncio
async def test_a_vfc_server_toward_another_partition_is_not_used(monkeypatch):
    hmc = FakeHMC(fc=[{**FC_SERVER, "remote_lpar_id": "7"}])

    state = await _run(monkeypatch, hmc)

    assert "hmc_add_vfc_adapter" not in hmc.mutations()
    assert "adapter.add_vfc" not in _results(state)
    assert _results(state)["adapter.add_vscsi"] == "passed"


@pytest.mark.asyncio
async def test_two_serving_vioses_leave_only_the_vlan_round_trip(monkeypatch):
    hmc = FakeHMC(scsi=SCSI_TOWARD_LPAR + "vios-B,2,11,server,3,4\n")

    state = await _run(monkeypatch, hmc)

    assert set(_results(state)) == {
        "network.create_network",
        "network.delete_network",
        "adapter.add_network",
        "adapter.delete",
    }


@pytest.mark.asyncio
async def test_an_empty_original_label_is_restored_by_removal(monkeypatch):
    hmc = FakeHMC()

    await _run(monkeypatch, hmc)

    sets = [k["label"] for t, k in hmc.calls if t == "hmc_set_vios_fc_port_label"]
    assert all(label.startswith(network.LABEL_PREFIX) for label in sets)
    assert hmc.fc_labels == {"fcs0": ""}


@pytest.mark.asyncio
async def test_an_unrestorable_original_label_skips_the_label_round_trip(monkeypatch):
    hmc = FakeHMC(fc_labels={"fcs0": "   "})

    state = await _run(monkeypatch, hmc)

    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()
    assert "vios_label.set_fc_port" not in _results(state)


@pytest.mark.asyncio
async def test_unexpected_probe_stops_writes(
    monkeypatch,
):
    hmc = FakeHMC(absent_port_accepted=True)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "vios_label.set_fc_port")
    assert "unknown-port-refused" not in observation["assertions"]
    assert observation["cleanup"] == "failed"
    assert hmc.mutations()[-1] == "hmc_set_vios_fc_port_label"
    assert _manual(state)


@pytest.mark.asyncio
async def test_refused_label_reads_skip_only_the_label_round_trips(monkeypatch):
    hmc = FakeHMC(labels_refused=True)

    state = await _run(monkeypatch, hmc)

    assert not any(op.startswith("vios_label.") for op in _results(state))
    assert _results(state)["adapter.add_vfc"] == "passed"


@pytest.mark.asyncio
async def test_a_group_label_that_will_not_go_away_is_manual_recovery(monkeypatch):
    hmc = FakeHMC(group_remove_fails=True)

    state = await _run(monkeypatch, hmc)

    assert _results(state)["vios_label.remove_vfc_group"] == "failed"
    assert any("vFC group labels" in text for text in _manual(state))


# ---------------------------------------------------------------------------
# ST2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_inventory_verifies_non_empty_reads_and_never_promotes_empty_ones(
    monkeypatch,
):
    hmc = FakeHMC(fc=[], groups=set(), adapters={t: {} for t in network._ADAPTER_TYPES})
    state = _state(monkeypatch, hmc, group="round2")

    await network.inventory_network(object(), state)

    results = _results(state)
    assert results["network.list_switches"] == "passed"
    assert results["network.list_networks"] == "passed"
    assert results["vios_label.list_fc_ports"] == "passed"
    assert "network.list_fc_ports" not in results
    assert "vios_label.list_vfc_groups" not in results
    assert "adapter.list" not in results
    empty = [r["tool"] for r in state.results if r["tool"].endswith("(empty)")]
    assert "hmc_list_fc_ports (empty)" in empty
    assert all(r["result"] == "observed" for r in state.results if r["tool"] in empty)
    assert hmc.mutations() == []


@pytest.mark.asyncio
async def test_inventory_reads_all_four_adapter_types(monkeypatch):
    hmc = FakeHMC()
    hmc.adapters["VirtualSCSIClientAdapter"][
        "0000000A-0000-4000-8000-000000000000"
    ] = {}
    state = _state(monkeypatch, hmc, group="round2")

    await network.inventory_network(object(), state)

    listed = [k["adapter_type"] for t, k in hmc.calls if t == "hmc_list_adapters"]
    assert listed == list(network._ADAPTER_TYPES)
    assert _results(state)["adapter.list"] == "passed"


@pytest.mark.asyncio
async def test_a_failed_read_is_a_failed_observation(monkeypatch):
    hmc = FakeHMC(labels_refused=True)
    state = _state(monkeypatch, hmc, group="round2")

    await network.inventory_network(object(), state)

    observation = _observation(state, "vios_label.list_fc_ports")
    assert observation["result"] == "failed"
    assert observation["assertions"] == []


@pytest.mark.asyncio
async def test_an_out_of_range_vlan_fails_the_network_read(monkeypatch):
    hmc = FakeHMC(networks={"0000000E-0000-4000-8000-00000000000E": (4095, "bad")})
    state = _state(monkeypatch, hmc, group="round2")

    await network.inventory_network(object(), state)

    assert _results(state)["network.list_networks"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["servers_change_on_add", "mappings_change_on_add"])
async def test_a_changed_vios_side_fails_and_stops_later_mutations(monkeypatch, fault):
    hmc = FakeHMC(**{fault: True})

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "adapter.add_vscsi")
    assert "vios-side-unchanged" not in observation["assertions"]
    assert observation["cleanup"] == "failed"
    assert "hmc_add_vfc_adapter" not in hmc.mutations()
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()
    assert any("server adapters" in text for text in _manual(state))


@pytest.mark.asyncio
async def test_an_unparsable_baseline_vlan_creates_nothing(monkeypatch):
    hmc = FakeHMC()
    hmc.networks["0000000F-0000-4000-8000-00000000000F"] = ("trunk", "odd")  # type: ignore[assignment]

    await _run(monkeypatch, hmc)

    assert "hmc_create_virtual_network" not in hmc.mutations()


@pytest.mark.asyncio
async def test_a_server_adapter_toward_another_partition_does_not_change_the_vios(
    monkeypatch,
):
    hmc = FakeHMC(scsi=SCSI_TOWARD_LPAR + "vios-B,2,11,server,7,4\n")

    state = await _run(monkeypatch, hmc)

    add = next(k for t, k in hmc.calls if t == "hmc_add_vscsi_adapter")
    assert add["vios_partition_id"] == 1
    assert _results(state)["adapter.add_vscsi"] == "passed"


@pytest.mark.asyncio
async def test_a_reidentified_adapter_is_never_deleted_as_the_runs_own(monkeypatch):
    hmc = FakeHMC(reidentify_on_add=True)

    state = await _run(monkeypatch, hmc)

    deleted = {k["adapter_uuid"] for t, k in hmc.calls if t == "hmc_delete_adapter"}
    assert not any(key.startswith("F") for key in deleted)
    assert _observation(state, "adapter.add_vscsi")["cleanup"] == "failed"
    assert _manual(state)


@pytest.mark.asyncio
async def test_a_collision_that_repairs_the_existing_adapter_is_caught(monkeypatch):
    hmc = FakeHMC(
        collision_updates_in_place=True,
        scsi=SCSI_TOWARD_LPAR + "vios-A,1,10,server,3,5\n",
    )

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "adapter.add_vscsi")
    assert "slot-collision-refused" not in observation["assertions"]
    assert observation["result"] == "failed"
    (text,) = _manual(state)
    assert "slot collision was not cleanly refused" in text
    assert "no automatic deletion" in text
    assert _storage_deletes(hmc, "VirtualSCSIClientAdapter") == []


@pytest.mark.asyncio
async def test_a_refused_collision_that_still_applied_fails_its_assertion(monkeypatch):
    hmc = FakeHMC(collision_fails_but_applies=True)

    state = await _run(monkeypatch, hmc)

    observation = _observation(state, "adapter.add_vscsi")
    assert "slot-collision-refused" not in observation["assertions"]
    assert _storage_deletes(hmc, "VirtualSCSIClientAdapter") == []
    assert _manual(state)


@pytest.mark.asyncio
async def test_a_refused_unknown_delete_that_still_applied_fails_its_assertion(
    monkeypatch,
):
    hmc = FakeHMC(unknown_delete_fails_but_applies=True)

    state = await _run(monkeypatch, hmc)

    assert _manual(state)
    new = set(hmc.adapters["ClientNetworkAdapter"]) - set(
        PRE_EXISTING_ADAPTERS["ClientNetworkAdapter"]
    )
    assert len(new) == 1
    targets = {
        kwargs["adapter_uuid"]
        for tool, kwargs in hmc.calls
        if tool == "hmc_delete_adapter"
    }
    assert not new & targets
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_another_network_on_the_run_vlan_is_reported_not_deleted(monkeypatch):
    """A network the run did not name is never a delete target, even on its VLAN."""
    hmc = FakeHMC()
    stranger = "0000000D-0000-4000-8000-00000000000D"
    original = hmc._hmc_create_virtual_network

    def create(kwargs):
        hmc.networks.setdefault(stranger, (kwargs["vlan_id"], "someone-else"))
        return original(kwargs)

    hmc._hmc_create_virtual_network = create  # type: ignore[method-assign]

    state = await _run(monkeypatch, hmc)

    deleted = {
        k["network_uuid"] for t, k in hmc.calls if t == "hmc_delete_virtual_network"
    }
    assert stranger not in deleted
    assert stranger in hmc.networks
    assert _results(state)["network.create_network"] == "failed"
    assert any("remain" in text for text in _manual(state))


@pytest.mark.asyncio
async def test_a_group_label_someone_else_adds_is_never_removed(monkeypatch):
    hmc = FakeHMC()
    original = hmc._hmc_create_vios_vfc_group_label

    def create(kwargs):
        hmc.groups.add("someone-else")
        return original(kwargs)

    hmc._hmc_create_vios_vfc_group_label = create  # type: ignore[method-assign]

    await _run(monkeypatch, hmc)

    removed = {
        k["label"] for t, k in hmc.calls if t == "hmc_remove_vios_vfc_group_label"
    }
    assert "someone-else" not in removed
    assert "someone-else" in hmc.groups


@pytest.mark.asyncio
async def test_unformattable_port_is_not_a_label_target(monkeypatch):
    hmc = FakeHMC(fc_labels={"fcs0,x": "prod-a"})
    await _run(monkeypatch, hmc)
    assert not set(MUTATIONS[-5:]).intersection(hmc.mutations())


@pytest.mark.asyncio
async def test_n1_sends_only_the_minimal_request(monkeypatch):
    hmc = FakeHMC()
    state = await _run(monkeypatch, hmc)
    calls = [kwargs for tool, kwargs in hmc.calls if tool == "hmc_add_network_adapter"]
    assert len(calls) == 1
    assert set(calls[0]) == N1_REQUEST
    observation = _observation(state, "adapter.add_network")
    assert set(observation["assertions"]) == {"adapter-added", "pvid-matches"}
    assert observation["result"] == "passed"
    assert hmc.adapters == _pre_existing()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ClientNetworkAdapter", *STORAGE])
@pytest.mark.parametrize(
    ("response", "listed"), [("3", "3"), ("4", "3"), ("3", "4"), ("4", "4"), ("3", "")]
)
async def test_st9_fixture_partition(monkeypatch, kind, response, listed):
    hmc = FakeHMC()
    tool = ADD_TOOL.get(kind, "hmc_add_network_adapter")
    original = getattr(hmc, "_" + tool)

    def add(kwargs):
        status, data = original(kwargs)
        if status == "PASS":
            data["Resource"]["LocalPartitionID"] = response
            hmc.adapters[kind][data["UUID"]]["LocalPartitionID"] = listed
        return status, data

    monkeypatch.setattr(hmc, "_" + tool, add)
    state = await _run(monkeypatch, hmc)
    if response == listed == "3":
        assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")
    else:
        assert _manual(state)
        assert not _storage_deletes(hmc, kind)
        assert hmc.mutations()[-1] == tool


@pytest.mark.asyncio
async def test_n1_foreign_uuid_arriving_before_cleanup_is_never_deleted(monkeypatch):
    hmc = FakeHMC()
    original = hmc._hmc_list_adapters
    reads_after_create = 0
    foreign = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    def read(kwargs):
        nonlocal reads_after_create
        if kwargs["adapter_type"] == "ClientNetworkAdapter" and any(
            tool == "hmc_add_network_adapter" for tool, _ in hmc.calls
        ):
            reads_after_create += 1
            if reads_after_create == 3:
                hmc.adapters["ClientNetworkAdapter"][foreign] = {
                    "VirtualSlotNumber": "99",
                    "PortVLANID": "99",
                }
        return original(kwargs)

    hmc._hmc_list_adapters = read
    state = await _run(monkeypatch, hmc)
    assert foreign in hmc.adapters["ClientNetworkAdapter"]
    assert _manual(state)
    assert not any(
        tool == "hmc_delete_adapter" and kwargs["adapter_uuid"] == foreign
        for tool, kwargs in hmc.calls
    )
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_n1_foreign_uuid_arriving_during_delete_is_not_a_second_target(
    monkeypatch,
):
    hmc = FakeHMC()
    original = hmc._hmc_delete_adapter
    foreign = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    def delete(kwargs):
        if (
            kwargs["adapter_type"] == "ClientNetworkAdapter"
            and kwargs["adapter_uuid"] in hmc.adapters["ClientNetworkAdapter"]
        ):
            hmc.adapters["ClientNetworkAdapter"][foreign] = {
                "VirtualSlotNumber": "99",
                "PortVLANID": "99",
            }
        return original(kwargs)

    hmc._hmc_delete_adapter = delete
    state = await _run(monkeypatch, hmc)
    assert foreign in hmc.adapters["ClientNetworkAdapter"]
    assert _manual(state)
    assert not any(
        tool == "hmc_delete_adapter" and kwargs["adapter_uuid"] == foreign
        for tool, kwargs in hmc.calls
    )
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, value",
    [
        ("PortVLANID", {"text": "3101"}),
        ("PortVLANID", {"@attrs": {}, "text": "3101", "Nested": "0"}),
        ("PortVLANID", ["3101", "3101"]),
        ("PortVLANID", "--3101"),
        ("VirtualSwitchID", None),
        ("VirtualSwitchID", "²"),
    ],
)
async def test_n1_malformed_pvid_or_switch_leaf_stops_before_cleanup(
    monkeypatch, field, value
):
    hmc = FakeHMC()
    original = hmc._hmc_add_network_adapter

    def create(kwargs):
        status, data = original(kwargs)
        hmc.adapters["ClientNetworkAdapter"][data["UUID"]][field] = value
        return status, data

    hmc._hmc_add_network_adapter = create
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_n1_create_identity_case_uses_independent_server_spelling_for_cleanup(
    monkeypatch,
):
    hmc = FakeHMC()
    original = hmc._hmc_add_network_adapter

    def create(kwargs):
        status, data = original(kwargs)
        identity = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
        hmc.adapters["ClientNetworkAdapter"][identity] = hmc.adapters[
            "ClientNetworkAdapter"
        ].pop(data["UUID"])
        data["UUID"] = identity.lower()
        return status, data

    hmc._hmc_add_network_adapter = create
    state = await _run(monkeypatch, hmc)
    assert not _manual(state)
    assert _observation(state, "adapter.add_network")["result"] == "passed"
    assert hmc.adapters == _pre_existing()


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", [None, "2"])
async def test_n1_initial_switch_must_be_readable_and_match(monkeypatch, switch):
    hmc = FakeHMC()
    original = hmc._hmc_add_network_adapter

    def create(kwargs):
        status, data = original(kwargs)
        hmc.adapters["ClientNetworkAdapter"][data["UUID"]]["VirtualSwitchID"] = switch
        return status, data

    hmc._hmc_add_network_adapter = create
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_adapter" not in hmc.mutations()
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_n1_switch_only_drift_before_cleanup_refuses_delete(monkeypatch):
    hmc = FakeHMC()
    original = hmc._hmc_list_adapters
    reads = 0

    def read(kwargs):
        nonlocal reads
        if kwargs["adapter_type"] == "ClientNetworkAdapter" and any(
            tool == "hmc_add_network_adapter" for tool, _ in hmc.calls
        ):
            reads += 1
            if reads == 2:
                next(reversed(hmc.adapters["ClientNetworkAdapter"].values()))[
                    "VirtualSwitchID"
                ] = "2"
        return original(kwargs)

    hmc._hmc_list_adapters = read
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_adapter" not in hmc.mutations()
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,headers,unavailable",
    [
        (204, "", {}, True),
        (200, "", {}, True),
        (200, '<feed xmlns="http://www.w3.org/2005/Atom"/>', {}, False),
        (
            200,
            '<feed xmlns="http://www.w3.org/2005/Atom"/>',
            {"Link": '</more>; rel="next"'},
            True,
        ),
        (
            200,
            '<feed xmlns="http://www.w3.org/2005/Atom"/>',
            {"Content-Range": "items 0-0/2"},
            True,
        ),
        (
            200,
            '<feed xmlns="http://www.w3.org/2005/Atom"><link rel="NEXT" href="/more"/></feed>',
            {},
            True,
        ),
    ],
)
async def test_n1_empty_restoration_requires_positive_http_inventory(
    monkeypatch, mock_hmc, status, body, headers, unavailable
):
    import httpx
    from conftest import make_config

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    identity = "11111111-1111-4111-8111-111111111111"
    route = mock_hmc.get(
        f"/rest/api/uom/LogicalPartition/{identity}/ClientNetworkAdapter"
    ).mock(return_value=httpx.Response(status, text=body, headers=headers))
    hmc = FakeHMC()
    hmc.adapters["ClientNetworkAdapter"] = {}
    state = _state(monkeypatch, hmc)
    async with HMCClient(make_config()) as client:

        async def scripted(_state, _client, tool, **kwargs):
            if (
                tool == "hmc_list_adapters"
                and kwargs["adapter_type"] == "ClientNetworkAdapter"
                and any(name == "hmc_add_network_adapter" for name, _ in hmc.calls)
                and not hmc.adapters["ClientNetworkAdapter"]
            ):
                hmc.calls.append((tool, kwargs))
                try:
                    return "PASS", await client.list_adapters(
                        identity, "ClientNetworkAdapter"
                    )
                except HMCError:
                    return "FAIL", "inventory unavailable"
            return hmc.answer(tool, kwargs)

        monkeypatch.setattr(runner.RunState, "call", scripted)
        await network.mutate_virtual_networking(object(), state)
    assert route.call_count >= 1
    assert bool(_manual(state)) is unavailable
    if unavailable:
        assert "hmc_delete_virtual_network" not in hmc.mutations()
        assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    else:
        assert "hmc_delete_virtual_network" in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
async def test_a_foreign_storage_adapter_is_never_deleted(monkeypatch, adapter_type):
    hmc = FakeHMC()
    foreign = {
        "VirtualSlotNumber": "77",
        **dict.fromkeys(REMOTE_FIELDS[adapter_type], "1"),
    }
    _on_post_add_read(
        hmc, adapter_type, lambda listed: listed.update({FOREIGN: foreign})
    )

    state = await _run(monkeypatch, hmc)

    assert FOREIGN in hmc.adapters[adapter_type]
    assert FOREIGN not in _storage_deletes(hmc, adapter_type)
    assert _manual(state)
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()


def _reidentify_new(listed: dict[str, dict[str, Any]]) -> None:
    (key,) = set(listed) - set().union(*PRE_EXISTING_ADAPTERS.values())
    listed["eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"] = listed.pop(key)


def _vanish_new(listed: dict[str, dict[str, Any]]) -> None:
    (key,) = set(listed) - set().union(*PRE_EXISTING_ADAPTERS.values())
    del listed[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
@pytest.mark.parametrize("change", [_vanish_new, _reidentify_new])
async def test_a_storage_fixture_changed_after_create_is_never_deleted(
    monkeypatch, adapter_type, change
):
    hmc = FakeHMC()
    _on_post_add_read(hmc, adapter_type, change)

    state = await _run(monkeypatch, hmc)

    assert _storage_deletes(hmc, adapter_type) == []
    assert _manual(state)
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()


def _unproven(fault: str):
    def corrupt(status: str, data: dict[str, Any]) -> tuple[str, Any]:
        if fault == "add-fail-applied":
            return "FAIL", "timed out"
        if fault == "no-uuid":
            del data["UUID"]
        elif fault == "not-a-uuid":
            data["UUID"] = "adapter-1"
        elif fault == "wrong-type":
            data["ResourceType"] = "ClientNetworkAdapter"
        elif fault == "slot-mismatch":
            data["Resource"]["VirtualSlotNumber"] = "99"
        elif fault == "no-resource":
            del data["Resource"]
        return status, data

    return corrupt


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
@pytest.mark.parametrize(
    "fault",
    [
        "add-fail-applied",
        "no-uuid",
        "not-a-uuid",
        "wrong-type",
        "slot-mismatch",
        "no-resource",
    ],
)
async def test_an_unproven_storage_create_is_never_cleaned_up(
    monkeypatch, adapter_type, fault
):
    hmc = FakeHMC()
    original = getattr(hmc, f"_{ADD_TOOL[adapter_type]}")
    corrupt = _unproven(fault)

    def add(kwargs):
        status, data = original(kwargs)
        return (
            corrupt(status, data) if kwargs["slot_number"] is None else (status, data)
        )

    setattr(hmc, f"_{ADD_TOOL[adapter_type]}", add)

    state = await _run(monkeypatch, hmc)

    assert _storage_deletes(hmc, adapter_type) == []
    assert (
        len(hmc.adapters[adapter_type]) == len(PRE_EXISTING_ADAPTERS[adapter_type]) + 1
    )
    (text,) = _manual(state)
    assert "ownership not proven" in text
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
async def test_an_unreadable_storage_listing_after_create_deletes_nothing(
    monkeypatch, adapter_type
):
    hmc = FakeHMC()
    original = hmc._hmc_list_adapters

    def read(kwargs):
        if kwargs["adapter_type"] == adapter_type and _paired_added(hmc, adapter_type):
            return "FAIL", "HTTP 500"
        return original(kwargs)

    hmc._hmc_list_adapters = read

    state = await _run(monkeypatch, hmc)

    assert _storage_deletes(hmc, adapter_type) == []
    assert _manual(state)
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()


def test_placement_drift_never_names_new_uuids_as_removable():
    baseline = {"0000C05C-0000-4000-8000-000000000000": ("2", "", "1", "11", "", "")}
    after = {**baseline, FOREIGN: ("77", "", "1", "11", "", "")}

    text = network.placement_drift(baseline, after)

    assert FOREIGN in text
    assert "remove only" not in text
    assert "not proven to be the run's" in text
    assert "unconfirmed deletion" in text
    assert "ownership not proven" in text


@pytest.mark.asyncio
async def test_a_moved_baseline_adapter_stops_storage_cleanup(monkeypatch):
    adapter_type = "VirtualSCSIClientAdapter"
    hmc = FakeHMC()

    def move(listed):
        listed[next(iter(PRE_EXISTING_ADAPTERS[adapter_type]))]["VirtualSlotNumber"] = (
            "9"
        )

    _on_post_add_read(hmc, adapter_type, move)

    state = await _run(monkeypatch, hmc)

    assert _storage_deletes(hmc, adapter_type) == []
    (text,) = _manual(state)
    assert "ownership not proven" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
async def test_a_fixture_paired_elsewhere_than_requested_is_never_deleted(
    monkeypatch, adapter_type
):
    hmc = FakeHMC()
    original = getattr(hmc, f"_{ADD_TOOL[adapter_type]}")
    slot_field = REMOTE_FIELDS[adapter_type][1]

    def add(kwargs):
        status, data = original(kwargs)
        if kwargs["slot_number"] is None:
            data["Resource"][slot_field] = "99"
            hmc.adapters[adapter_type][data["UUID"]][slot_field] = "99"
        return status, data

    setattr(hmc, f"_{ADD_TOOL[adapter_type]}", add)

    state = await _run(monkeypatch, hmc)

    assert _storage_deletes(hmc, adapter_type) == []
    assert _manual(state)


@pytest.mark.asyncio
async def test_a_baseline_with_an_unusable_identity_creates_no_storage_adapter(
    monkeypatch,
):
    hmc = FakeHMC()
    hmc.adapters["VirtualSCSIClientAdapter"]["not-a-uuid"] = {
        "VirtualSlotNumber": "5",
        "RemoteLogicalPartitionID": "1",
        "RemoteSlotNumber": "11",
    }

    state = await _run(monkeypatch, hmc)

    assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    assert any("baseline identity is unavailable" in text for text in _manual(state))


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter_type", STORAGE)
async def test_a_refused_storage_fixture_delete_stops_st9(monkeypatch, adapter_type):
    hmc = FakeHMC()
    original = hmc._hmc_delete_adapter

    def delete(kwargs):
        if kwargs["adapter_type"] == adapter_type:
            return "FAIL", "refused"
        return original(kwargs)

    hmc._hmc_delete_adapter = delete

    state = await _run(monkeypatch, hmc)

    (fixture,) = _storage_deletes(hmc, adapter_type)
    (text,) = _manual(state)
    assert f"verified fixture {fixture}: deletion or restoration is unconfirmed" in text
    assert "hmc_set_vios_fc_port_label" not in hmc.mutations()


def _created_on(hmc: FakeHMC) -> list[object]:
    return [
        kwargs["virtual_switch_id"]
        for tool, kwargs in hmc.calls
        if tool in ("hmc_create_virtual_network", "hmc_add_network_adapter")
    ]


@pytest.mark.asyncio
async def test_the_lowest_trunked_switch_is_selected(monkeypatch):
    hmc = FakeHMC(switches=["2", "1", "0"], trunk_switches=["2", "0"])

    state = await _run(monkeypatch, hmc)

    assert set(_created_on(hmc)) == {0}
    assert _results(state)["adapter.add_network"] == "passed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("knobs", "reason"),
    [
        ({"trunk_switches": []}, "no virtual switch carries a VIOS trunk adapter"),
        ({"trunk_switches": ["5"]}, "no virtual switch carries a VIOS trunk adapter"),
        ({"vios_status": "FAIL"}, "VIOS trunk adapters could not be read"),
        ({"trunk_switches": ["0", "x"]}, "VIOS trunk adapters could not be read"),
    ],
)
async def test_no_trunked_switch_skips_the_vlan_round_trip(monkeypatch, knobs, reason):
    hmc = FakeHMC(switches=["1", "0"], **knobs)

    state = await _run(monkeypatch, hmc)

    assert _created_on(hmc) == []
    assert any(
        row["status"] == "SKIP"
        and row["tool"] == "hmc_create_virtual_network"
        and row["note"] == reason
        for row in state.results
    )
    if hmc.vios_status != "PASS":
        assert not set(ADD_TOOL.values()).intersection(hmc.mutations())
    else:
        assert _results(state)["adapter.add_vscsi"] == "passed"


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory", ["unchanged", "case", "empty"])
async def test_a_failed_adapter_add_deletes_the_runs_network(monkeypatch, inventory):
    hmc = FakeHMC(adapter_add_status="FAIL", adapter_add_takes_effect=False)
    if inventory == "empty":
        hmc.adapters["ClientNetworkAdapter"] = {}
    elif inventory == "case":
        original = hmc._hmc_add_network_adapter

        def add(kwargs):
            hmc.adapters["ClientNetworkAdapter"] = {
                key.lower(): value
                for key, value in hmc.adapters["ClientNetworkAdapter"].items()
            }
            return original(kwargs)

        hmc._hmc_add_network_adapter = add

    state = await _run(monkeypatch, hmc)

    assert hmc.networks == EXISTING
    assert _results(state)["network.delete_network"] == "passed"
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    assert not _manual(state)
    mutations = hmc.mutations()
    assert mutations[mutations.index("hmc_add_network_adapter") + 1 :] == [
        "hmc_delete_virtual_network"
    ]
    assert any(
        row["tool"] == "hmc_add_network_adapter (test VLAN)" and row["status"] == "FAIL"
        for row in state.results
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inventory", ["unreadable", "malformed", "duplicate", "missing"]
)
async def test_a_failed_adapter_add_with_unknown_inventory_keeps_manual(
    monkeypatch, inventory
):
    hmc = FakeHMC(adapter_add_status="FAIL", adapter_add_takes_effect=False)
    original = hmc._hmc_list_adapters

    def read(kwargs):
        result = original(kwargs)
        if kwargs["adapter_type"] != "ClientNetworkAdapter" or not any(
            tool == "hmc_add_network_adapter" for tool, _ in hmc.calls
        ):
            return result
        if inventory == "unreadable":
            return "FAIL", "inventory unavailable"
        if inventory == "missing":
            return "PASS", []
        if inventory == "malformed":
            return "PASS", [{"UUID": "invalid", "Resource": {}}]
        entry = result[1][0]
        return "PASS", [entry, {**entry, "UUID": entry["UUID"].lower()}]

    hmc._hmc_list_adapters = read
    state = await _run(monkeypatch, hmc)
    assert any("N1 creation identity is unverified" in text for text in _manual(state))
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    assert "hmc_delete_adapter" not in hmc.mutations()


@pytest.mark.asyncio
async def test_a_pass_without_an_adapter_fixture_keeps_manual(monkeypatch):
    hmc = FakeHMC(adapter_add_takes_effect=False)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("restored", [False, True])
async def test_failed_add_preserves_vlan_cleanup_recovery(monkeypatch, restored):
    hmc = FakeHMC(
        adapter_add_status="FAIL",
        adapter_add_takes_effect=False,
        network_delete_fails=True,
    )
    if restored:

        def delete(kwargs):
            hmc.networks.pop(kwargs["network_uuid"])
            return "FAIL", "failed after applying"

        hmc._hmc_delete_virtual_network = delete
    state = await _run(monkeypatch, hmc)
    assert _results(state)["network.delete_network"] == "failed"
    assert bool(_manual(state)) is not restored
    assert not any("N1 creation identity" in text for text in _manual(state))
    assert "hmc_add_vscsi_adapter" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("partition", ["4", "bad"])
@pytest.mark.parametrize("phase", ["baseline", "after stop"])
async def test_st9_client_partition_blocks_network_changes(
    monkeypatch, partition, phase
):
    hmc = FakeHMC(adapter_add_status="FAIL", adapter_add_takes_effect=False)
    read = hmc._hmc_list_adapters
    calls = 0

    def inventory(kwargs):
        nonlocal calls
        status, rows = read(kwargs)
        if kwargs["adapter_type"] == "ClientNetworkAdapter":
            calls += 1
            if calls == (1 if phase == "baseline" else 3):
                rows[0]["Resource"]["LocalPartitionID"] = partition
        return status, rows

    monkeypatch.setattr(hmc, "_hmc_list_adapters", inventory)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    if phase == "baseline":
        assert not hmc.mutations()
    else:
        assert hmc.mutations()[-1] == "hmc_add_network_adapter"
        assert hmc.networks != EXISTING


@pytest.mark.asyncio
async def test_an_adapter_on_the_vlan_keeps_the_network(monkeypatch):
    hmc = FakeHMC(adapter_add_status="FAIL")

    state = await _run(monkeypatch, hmc)

    assert "hmc_delete_virtual_network" not in hmc.mutations()
    assert any("networks named" in text for text in _manual(state))
    assert all("*" not in text for text in _manual(state))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields", [{"PortVLANID": "x"}, {"TaggedVLANIDs": "1 x"}, {"TaggedVLANIDs": {}}]
)
async def test_an_unparsable_adapter_vlan_keeps_the_network(monkeypatch, fields):
    hmc = FakeHMC(adapter_add_status="FAIL", adapter_add_takes_effect=False)
    original = hmc._hmc_add_network_adapter

    def add(kwargs):
        (existing,) = hmc.adapters["ClientNetworkAdapter"].values()
        existing.update(fields)
        return original(kwargs)

    hmc._hmc_add_network_adapter = add
    state = await _run(monkeypatch, hmc)

    assert "hmc_delete_virtual_network" not in hmc.mutations()
    assert any("networks named" in text for text in _manual(state))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["hmc_get_lpar", "hmc_get_system"])
async def test_missing_rest_identity_blocks_mutations(monkeypatch, tool):
    hmc = FakeHMC()
    monkeypatch.setattr(hmc, "_" + tool, lambda kwargs: ("PASS", {"UUID": "bad"}))
    state = await _run(monkeypatch, hmc)
    assert not hmc.mutations()
    assert any(row["status"] == "FAIL" and tool in row["tool"] for row in state.results)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "old", "new"),
    [
        ("hmc_create_virtual_network", "PUT ", "GET "),
        ("hmc_create_virtual_network", "VirtualNetwork", "VirtualSwitch"),
        ("hmc_create_virtual_network", SYSTEM_ID, FOREIGN),
        ("hmc_create_virtual_network", "409", "403"),
        ("hmc_create_virtual_network", "409", "500"),
        ("hmc_create_virtual_network", "HSCL", "partial reply: HSCL"),
        ("hmc_create_virtual_network", "HSCL1234", "HSCL3685"),
        ("hmc_add_vscsi_adapter", LPAR_ID, FOREIGN),
        (
            "hmc_add_vfc_adapter",
            "VirtualFibreChannelClientAdapter",
            "VirtualSCSIClientAdapter",
        ),
        ("hmc_delete_adapter", LPAR_ID, FOREIGN),
        ("hmc_delete_adapter", "DELETE ", "GET "),
    ],
)
async def test_rest_refusal_requires_exact_mutation(monkeypatch, tool, old, new):
    hmc = FakeHMC()
    original = getattr(hmc, "_" + tool)

    def altered(kwargs):
        status, data = original(kwargs)
        if status == "FAIL":
            assert old in data.message
            data = _device_refusal(data.message.replace(old, new))
        return status, data

    monkeypatch.setattr(hmc, "_" + tool, altered)
    state = await _run(monkeypatch, hmc)
    assert any(
        row["status"] == "FAIL" and row["tool"].startswith(tool + " (")
        for row in state.results
    )


@pytest.fixture
def observed_network(monkeypatch):
    hmc = FakeHMC()
    create = hmc._hmc_create_virtual_network
    delete = hmc._hmc_delete_adapter

    def put(kwargs):
        if not kwargs["name"].endswith("-dup"):
            return create(kwargs)
        return "FAIL", _device_refusal(
            "ToolError: Error calling tool 'hmc_create_virtual_network': "
            f"PUT /rest/api/uom/ManagedSystem/{SYSTEM_ID}/VirtualNetwork "
            "failed (HTTP 500): REST019E Please find error details below\n"
            "[HSCL3685 A virtual network already exists for virtual switch "
            "ETHERNET0 and VLAN ID 3101.\n]"
        )

    def remove(kwargs):
        if kwargs["adapter_uuid"] in hmc.adapters[kwargs["adapter_type"]]:
            return delete(kwargs)
        return "FAIL", _device_refusal(
            "ToolError: Error calling tool 'hmc_delete_adapter': "
            f"DELETE /rest/api/uom/LogicalPartition/{LPAR_ID}/ClientNetworkAdapter/"
            f"{kwargs['adapter_uuid']} failed (HTTP 404): REST000B The URL presented "
            "to the Management Console REST Web Services is not valid."
        )

    monkeypatch.setattr(hmc, "_hmc_create_virtual_network", put)
    monkeypatch.setattr(hmc, "_hmc_delete_adapter", remove)
    monkeypatch.setattr(
        hmc,
        "_hmc_list_virtual_switches",
        lambda kwargs: (
            "PASS",
            [{"SwitchID": "0", "SwitchName": "ETHERNET0(Default)"}],
        ),
    )
    return hmc


@pytest.mark.asyncio
async def test_st9_observed_refusals_require_restoration(monkeypatch, observed_network):
    state = await _run(monkeypatch, observed_network)
    assert _results(state) == dict.fromkeys(ST9_OPERATIONS, "passed")
    assert observed_network.networks == EXISTING
    assert observed_network.adapters == _pre_existing()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "switches",
    [
        [{"SwitchID": "0"}],
        [{"SwitchID": "0", "SwitchName": "ETHERNET1"}],
        [{"SwitchID": "0", "SwitchName": "ETHERNET0"}] * 2,
        [
            {"SwitchID": "0", "SwitchName": "ETHERNET0(Default)"},
            {"SwitchID": "1", "SwitchName": "ETHERNET0"},
        ],
    ],
)
async def test_st9_duplicate_needs_unique_switch(
    monkeypatch, observed_network, switches
):
    hmc = observed_network
    monkeypatch.setattr(
        hmc, "_hmc_list_virtual_switches", lambda kwargs: ("PASS", switches)
    )
    state = await _run(monkeypatch, hmc)
    assert _results(state)["network.create_network"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,old,new",
    [
        ("create_virtual_network", "hmc_create_virtual_network", "hmc_delete_adapter"),
        ("create_virtual_network", SYSTEM_ID, FOREIGN),
        ("create_virtual_network", "PUT ", "POST "),
        ("create_virtual_network", "500", "409"),
        ("create_virtual_network", "REST019E", "REST000B"),
        ("create_virtual_network", "HSCL3685", "HSCL3686"),
        ("create_virtual_network", "3101", "3100"),
        ("create_virtual_network", "]", "HSCL3685]"),
        ("delete_adapter", "hmc_delete_adapter", "hmc_add_network_adapter"),
        ("delete_adapter", LPAR_ID, FOREIGN),
        ("delete_adapter", "DELETE ", "GET "),
        ("delete_adapter", "404", "500"),
        ("delete_adapter", "REST000B", "REST000C"),
        ("delete_adapter", "not valid.", "not valid.\nextra"),
        ("delete_adapter", "ClientNetworkAdapter/", f"ClientNetworkAdapter/{FOREIGN}/"),
    ],
)
async def test_st9_rejects_near_misses(monkeypatch, observed_network, tool, old, new):
    hmc = observed_network
    method = "_hmc_" + tool
    original = getattr(hmc, method)

    def altered(kwargs):
        status, data = original(kwargs)
        if status == "FAIL":
            assert old in data.message
            data = _device_refusal(data.message.replace(old, new))
        return status, data

    monkeypatch.setattr(hmc, method, altered)
    state = await _run(monkeypatch, hmc)
    assert any(row["status"] == "FAIL" and tool in row["tool"] for row in state.results)
    if tool == "delete_adapter":
        assert _manual(state)
        assert hmc.mutations()[-1] == "hmc_delete_adapter"
        assert hmc.mutations().count("hmc_delete_adapter") == 2
    else:
        assert _results(state)["network.create_network"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [{"denied": True}, {"exception_type": "TimeoutError"}, {"http_status": 403}],
)
async def test_st9_failure_metadata_must_agree(monkeypatch, observed_network, override):
    from dataclasses import replace

    hmc = observed_network
    original = hmc._hmc_delete_adapter

    def altered(kwargs):
        status, reply = original(kwargs)
        return status, replace(reply, **override) if status == "FAIL" else reply

    monkeypatch.setattr(hmc, "_hmc_delete_adapter", altered)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert hmc.mutations()[-1] == "hmc_delete_adapter"
    assert hmc.mutations().count("hmc_delete_adapter") == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("probe", ["duplicate", "unknown"])
async def test_st9_drift_stops_cleanup(monkeypatch, observed_network, probe):
    hmc = observed_network
    method = (
        "_hmc_create_virtual_network" if probe == "duplicate" else "_hmc_delete_adapter"
    )
    original = getattr(hmc, method)

    def drift(kwargs):
        result = original(kwargs)
        if result[0] == "FAIL":
            if probe == "duplicate":
                hmc.networks.clear()
            else:
                next(iter(hmc.adapters["ClientNetworkAdapter"].values()))[
                    "TaggedVLANIDs"
                ] = "5"
        return result

    monkeypatch.setattr(hmc, method, drift)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert hmc.mutations()[-1] == method[1:]
    assert hmc.mutations().count("hmc_delete_adapter") == 1 + (probe == "unknown")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["after create", "before delete"])
async def test_st9_never_deletes_a_baseline_uuid_alias(monkeypatch, phase):
    hmc = FakeHMC()
    read = hmc._hmc_list_virtual_networks

    def alias(kwargs):
        before_delete = "hmc_delete_adapter" in hmc.mutations()
        if len(hmc.networks) == 2 and before_delete == (phase == "before delete"):
            original = next(iter(EXISTING))
            run = hmc.networks.pop(next(reversed(hmc.networks)))
            hmc.networks.pop(original)
            hmc.networks[original.lower()] = run
        return read(kwargs)

    monkeypatch.setattr(hmc, "_hmc_list_virtual_networks", alias)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_virtual_network" not in hmc.mutations()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["replace", "suffix"])
async def test_st9_cleanup_refuses_new_network_ids(
    monkeypatch, observed_network, change
):
    hmc = observed_network
    read = hmc._hmc_list_virtual_networks

    def changed(kwargs):
        if "hmc_delete_adapter" in hmc.mutations() and FOREIGN not in hmc.networks:
            fixture = next(reversed(hmc.networks))
            vlan, name = hmc.networks[fixture]
            if change == "replace":
                del hmc.networks[fixture]
            else:
                name += "-archive"
            hmc.networks[FOREIGN] = vlan, name
        return read(kwargs)

    monkeypatch.setattr(hmc, "_hmc_list_virtual_networks", changed)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_virtual_network" not in hmc.mutations()


@pytest.mark.asyncio
async def test_st9_cleanup_rechecks_tagged_vlans(monkeypatch, observed_network):
    hmc = observed_network
    read = hmc._hmc_list_adapters
    after_add = 0

    def changed(kwargs):
        nonlocal after_add
        if "hmc_add_network_adapter" in hmc.mutations():
            after_add += 1
            if after_add == 2:
                next(iter(hmc.adapters["ClientNetworkAdapter"].values()))[
                    "TaggedVLANIDs"
                ] = "5"
        return read(kwargs)

    monkeypatch.setattr(hmc, "_hmc_list_adapters", changed)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert "hmc_delete_adapter" not in hmc.mutations()
    assert "hmc_delete_virtual_network" not in hmc.mutations()


@pytest.mark.asyncio
async def test_st9_cleanup_stops_on_transient_drift(monkeypatch):
    hmc = FakeHMC()
    original = hmc._hmc_list_virtual_networks

    def changed(kwargs):
        status, rows = original(kwargs)
        if len(rows) == 2:
            rows.pop(0)
            hmc.networks = dict(EXISTING)
        return status, rows

    monkeypatch.setattr(hmc, "_hmc_list_virtual_networks", changed)
    state = await _run(monkeypatch, hmc)
    assert _manual(state)
    assert hmc.mutations() == ["hmc_create_virtual_network"]


@pytest.mark.asyncio
async def test_duplicate_vlan_transport_error_cannot_pass(monkeypatch):
    hmc = FakeHMC()
    original = hmc._hmc_create_virtual_network

    def create(kwargs):
        if kwargs["name"].endswith("-dup"):
            return "FAIL", _device_refusal("transport timed out")
        return original(kwargs)

    hmc._hmc_create_virtual_network = create
    state = await _run(monkeypatch, hmc)
    assert any(
        row["status"] == "FAIL" and "(duplicate VLAN)" in row["tool"]
        for row in state.results
    )
    assert _results(state)["network.create_network"] == "failed"


@pytest.mark.asyncio
async def test_lookup_404_is_not_an_adapter_refusal(monkeypatch):
    hmc = FakeHMC()
    delete = hmc._hmc_delete_adapter
    refusal = _device_refusal(
        "GET /rest/api/uom/LogicalPartition/unknown failed (HTTP 404)"
    )
    hmc._hmc_delete_adapter = lambda kwargs: (
        delete(kwargs)
        if kwargs["adapter_uuid"] in hmc.adapters[kwargs["adapter_type"]]
        else ("FAIL", refusal)
    )
    state = await _run(monkeypatch, hmc)
    assert any(
        row["status"] == "FAIL" and "(unknown UUID)" in row["tool"]
        for row in state.results
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("port", [None, "fcs9999"])
async def test_label_probe_matches_quoted_product_command(monkeypatch, port):
    from unittest.mock import AsyncMock

    from hmcpctl.config import HMCConfig
    from hmcpctl.ssh import vios_labels

    run = AsyncMock(return_value="")
    monkeypatch.setattr(vios_labels, "run_hmc_command", run)
    system, vios, label = "system A", "vios A", "hmcl-fixture"
    config = HMCConfig.from_mapping({})
    if port is None:
        await vios_labels.create_vios_vfc_group_label(
            config, system, label, vios_names=[vios]
        )
    else:
        await vios_labels.set_vios_fc_port_label(
            config, system, label, port, vios_name=vios
        )
    command, _ = network._label_probe(system, vios, label, port)
    run.assert_awaited_once_with(config, command)
    assert network._label_probe(system, "bad=name", label, port) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "operation"),
    [
        ("hmc_set_vios_fc_port_label", "vios_label.set_fc_port"),
        ("hmc_create_vios_vfc_group_label", "vios_label.create_vfc_group"),
    ],
)
@pytest.mark.parametrize("wrong", [SYSTEM, VIOS, "-o ", "-l "])
async def test_ssh_refusal_requires_complete_probe_command(
    monkeypatch, tool, operation, wrong
):
    hmc = FakeHMC()
    original = getattr(hmc, "_" + tool)

    def mutate_echo(kwargs):
        status, data = original(kwargs)
        if status == "FAIL":
            assert wrong in data.message
            data = _device_refusal(data.message.replace(wrong, wrong + "other", 1))
        return status, data

    monkeypatch.setattr(hmc, "_" + tool, mutate_echo)
    state = await _run(monkeypatch, hmc)
    assert _results(state)[operation] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "detail",
    [
        "signal TERM: HSCL1234",
        "signal TERM: 'interrupted' failed with exit status 1: HSCL1234",
        "return code 1: HSCL1234",
        "exit status 0: HSCL1234",
        "exit status 1: HSCL",
        "exit status 1: partial reply\nHSCL1234",
        "exit status 1: HSCL1234 port fcs9999 not found\nHSCL0000",
    ],
)
async def test_interrupted_or_ambiguous_port_refusal_fails(monkeypatch, detail):
    hmc = FakeHMC()
    original = hmc._hmc_set_vios_fc_port_label

    def set_label(kwargs):
        if kwargs["port_name"] == "fcs9999":
            return "FAIL", _device_refusal(
                "ToolError: Error calling tool 'hmc_set_vios_fc_port_label': "
                f"SSH command {_port_command(kwargs)!r} "
                f"failed with {detail} port fcs9999 not found"
            )
        return original(kwargs)

    hmc._hmc_set_vios_fc_port_label = set_label
    state = await _run(monkeypatch, hmc)
    assert _results(state)["vios_label.set_fc_port"] == "failed"
    assert any(
        row["status"] == "FAIL" and "(absent port)" in row["tool"]
        for row in state.results
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_negative_group_message_cannot_prove_a_duplicate(
    monkeypatch, interrupted
):
    hmc = FakeHMC()
    original = hmc._hmc_create_vios_vfc_group_label

    def create(kwargs):
        if kwargs["label"] in hmc.groups:
            if interrupted:
                return "FAIL", _device_refusal(
                    "ToolError: Error calling tool 'hmc_create_vios_vfc_group_label': "
                    f"SSH command {_group_command(kwargs)!r} failed with signal TERM: "
                    f"HSCL1234 label {kwargs['label']} exists"
                )
            return "FAIL", _label_refusal(
                "hmc_create_vios_vfc_group_label",
                _group_command(kwargs),
                f"label {kwargs['label']} no longer exists",
            )
        return original(kwargs)

    hmc._hmc_create_vios_vfc_group_label = create
    state = await _run(monkeypatch, hmc)
    assert any(
        row["status"] == "FAIL" and "(duplicate)" in row["tool"]
        for row in state.results
    )


def _mapping_body(fault, *, physical=False):
    from defusedxml import ElementTree as DET
    from storage.volume_group_fixtures import SYSTEM as SOURCE_SYSTEM
    from storage.volume_group_fixtures import VIOS as SERVER
    from storage.volume_group_fixtures import optical_inventory, serialized

    body = optical_inventory(SERVER, FOREIGN, LPAR_ID)
    entry = DET.fromstring(
        body.replace(SOURCE_SYSTEM, SYSTEM_ID).replace("sys-R1-vios1", VIOS)
    )
    node = entry.find("{*}content/{*}VirtualIOServer")
    node.find("{*}PartitionID").text = "1"
    group = node.find("{*}VirtualSCSIMappings")
    disk, other, selected = group.findall("{*}VirtualSCSIMapping")
    for row in (disk, other, selected):
        row.find("{*}ClientAdapter/{*}RemoteLogicalPartitionID").text = "1"
        row.find("{*}ServerAdapter/{*}LocalPartitionID").text = "1"
    link = selected.find("{*}AssociatedLogicalPartition")
    disk.find("{*}AssociatedLogicalPartition").set("href", link.get("href"))
    disk.find("{*}ClientAdapter/{*}LocalPartitionID").text = "3"
    disk.find("{*}ServerAdapter/{*}RemoteLogicalPartitionID").text = "3"
    disk.find("{*}ClientAdapter/{*}VirtualSlotNumber").text = "8"
    disk.find("{*}ServerAdapter/{*}RemoteSlotNumber").text = "8"
    if physical or fault == "multi":
        volume = disk.find("{*}Storage/{*}VirtualDisk")
        namespace = volume.tag.rpartition("}")[0] + "}"
        name = volume.find("{*}DiskName")
        volume.tag = namespace + "PhysicalVolume"
        name.tag = namespace + "VolumeName"
        volume[:] = [name, volume.find("{*}UniqueDeviceID")]
        disk.find("{*}TargetDevice/*").tag = (
            namespace + "PhysicalVolumeVirtualTargetDevice"
        )
    _configure_mapping_reply(fault, entry, node, group)
    return serialized(entry)


def _configure_mapping_reply(fault, entry, node, group):
    if fault == "multi":
        from copy import deepcopy

        spare = deepcopy(group.findall("{*}VirtualSCSIMapping")[-1])
        spare.find("{*}TargetDevice/*/{*}TargetName").text = "spare"
        spare.remove(spare.find("{*}Storage"))
        server = spare.find("{*}ServerAdapter")
        server.remove(server.find("{*}BackingDeviceName"))
        group.append(spare)
    elif fault == "padded name":
        node.find("{*}PartitionName").text = f" {VIOS} "
    elif fault == "number":
        group.clear()
        node.remove(node.find("{*}PartitionID"))
    elif fault == "missing":
        node.remove(group)
    elif fault == "duplicate":
        node.append(group)
    elif fault in DRIFT + UNCHANGED or not fault:
        _vary_mappings(group, fault)
    else:
        _break_mapping_evidence(entry, group, fault)


def _vary_mappings(group, fault):
    disk, other, selected = group.findall("{*}VirtualSCSIMapping")
    if fault == "foreign":
        group[:] = [other]
    elif fault == "address":
        disk.find("{*}TargetDevice/*/{*}LogicalUnitAddress").text = "0x8200000000000000"
    elif fault == "backing":
        selected.find("{*}Storage/*/{*}MediaName").text = "new.iso"
        selected.find("{*}ServerAdapter/{*}BackingDeviceName").text = "new.iso"
    elif fault == "slot":
        disk.find("{*}ClientAdapter/{*}VirtualSlotNumber").text = "9"
        disk.find("{*}ServerAdapter/{*}RemoteSlotNumber").text = "9"
    elif fault == "changed":
        group.remove(selected)
    elif fault == "empty":
        group.clear()
    elif fault == "reverse":
        group[:] = list(reversed(group[:]))


def _break_mapping_evidence(entry, group, fault):
    disk, other, selected = group.findall("{*}VirtualSCSIMapping")
    link = selected.find("{*}AssociatedLogicalPartition")
    if fault == "misplaced":
        entry.append(link)
    elif fault in ("conflict", "zero", "oversized"):
        group[:] = [other]
        number = {"conflict": "1", "zero": "0", "oversized": "100000"}[fault]
        other.find("{*}ClientAdapter/{*}LocalPartitionID").text = number
        other.find("{*}ServerAdapter/{*}RemoteLogicalPartitionID").text = number
    elif fault == "linked":
        disk.find("{*}Storage/*").set("href", "/elsewhere")
    elif fault == "no link":
        other.remove(other.find("{*}AssociatedLogicalPartition"))
    elif fault == "adapter only":
        server = other.find("{*}ServerAdapter")
        server.remove(server.find("{*}BackingDeviceName"))
        other[:] = [server]
    elif fault == "two links":
        selected.append(link)
    elif fault == "wrong system":
        link.set("href", link.get("href").replace(SYSTEM_ID, FOREIGN))


def _check_mapping_cutoff(state, hmc, observed, index, fault):
    unreadable = fault not in UNCHANGED + DRIFT
    stop = fault not in UNCHANGED and index < 4
    assert bool(_manual(state)) == stop
    assert ("hmc_set_vios_fc_port_label" in hmc.mutations()) != stop
    if stop and index <= 2:
        assert "hmc_add_vfc_adapter" not in hmc.mutations()
    if stop and index != 2 and not (index == 0 and unreadable):
        operation = "adapter.add_vfc" if index == 3 else "adapter.add_vscsi"
        assert _observation(state, operation)["cleanup"] == "failed"
    if unreadable and index == 0:
        assert "hmc_add_vscsi_adapter" not in hmc.mutations()
    # Drift in the initial snapshot can only be seen at the following read.
    first_comparison = 2 if fault in DRIFT else 1
    expected = max(first_comparison, index + 1) if stop else 4
    assert observed.call_count == expected


def _mapping_routes(monkeypatch, mock_hmc, index, fault, *, physical=False):
    import httpx
    from live_connection import offline_hmc_config
    from storage.volume_group_fixtures import VIOS as SERVER
    from storage.volume_group_fixtures import feed

    peers = f"/rest/api/uom/ManagedSystem/{SYSTEM_ID}/VirtualIOServer"
    detail = f"/rest/api/uom/VirtualIOServer/{SERVER}?group=ViosSCSIMapping"
    base = _mapping_body(
        fault if fault in ("empty", "foreign", "multi") else "", physical=physical
    )
    listing = base.replace("?group=ViosSCSIMapping", "")
    mock_hmc.get(peers).respond(200, text=feed(peers, listing))
    replies = [base] * 5
    replies[index] = _mapping_body(fault, physical=physical)
    if fault == "backing" and index == 1:
        replies[index + 1] = _mapping_body("missing")
    observed = mock_hmc.get(detail).mock(
        side_effect=[httpx.Response(200, text=r) for r in replies]
    )
    monkeypatch.setattr(
        "hmcpctl.client.client_factory.build_config",
        lambda **kwargs: offline_hmc_config(verify_ssl=True),
    )
    return observed


UNCHANGED = ("empty", "reverse", "foreign", "multi")
DRIFT = ("changed", "address", "backing", "slot")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        *UNCHANGED,
        *DRIFT,
        "padded name",
        "zero",
        "oversized",
        "linked",
        "missing",
        "duplicate",
        "misplaced",
        "no link",
        "adapter only",
        "two links",
        "wrong system",
        "number",
        "conflict",
    ],
)
@pytest.mark.parametrize(
    "index",
    range(5),
    ids=["scsi-before", "scsi-after", "fc-before", "fc-after", "recovery"],
)
async def test_st9_mapping_reads(monkeypatch, mock_hmc, index, fault):
    import json

    from conftest import assert_no_mutating_requests
    from live_test.recovery import network as recovery

    hmc = FakeHMC(
        scsi="vios-A,1,3,server,3,8\nacmesys9-lp3,3,8,client,1,3\n"
        "vios-A,1,5,server,3,2\nacmesys9-lp3,3,2,client,1,5\n"
    )
    hmc.adapters["VirtualSCSIClientAdapter"].clear()
    hmc.pair("VirtualSCSIClientAdapter", "8", "3")
    hmc.pair("VirtualSCSIClientAdapter", "2", "5")
    state = _state(monkeypatch, hmc, http=True)
    observed = _mapping_routes(monkeypatch, mock_hmc, index, fault)
    await network.mutate_virtual_networking(object(), state)
    unreadable = fault not in UNCHANGED + DRIFT
    _check_mapping_cutoff(state, hmc, observed, index, fault)
    before = observed.call_count
    document = {
        "config": {"system_name": SYSTEM, "lp3_name": LPAR},
        "artifacts": {},
        "results": json.loads(json.dumps(state.results)),
    }
    inputs = recovery.network_inputs_from_document(document, [9])

    async def call(tool, **kwargs):
        return hmc.answer(tool, kwargs)

    if fault in UNCHANGED:
        expected = {"multi": 3, "reverse": 2}.get(fault, 0)
        assert len(inputs.mapping_reads[0]["data"]["mappings"]) == expected
    if fault == "address" and index == 1:

        async def unavailable(tool, **kwargs):
            return "FAIL", None

        # An approved system that cannot be read hides no saved drift either.
        for system in ("", SYSTEM_ID):
            with pytest.raises(recovery.StateUnreadable) as exc:
                await recovery.check_network(
                    unavailable, replace(inputs, system_uuid=system)
                )
            assert [item.what for item in exc.value.findings] == [
                "vSCSI mappings off baseline"
            ]
    elif (
        unreadable
        or (fault == "backing" and index == 1)
        or (fault == "slot" and index == 4)
    ):
        with pytest.raises(recovery.StateUnreadable, match="mapping") as exc:
            await recovery.check_network(call, inputs)
        assert [item.what for item in exc.value.findings] == (
            [] if unreadable else ["vSCSI mappings off baseline"]
        )
    else:
        findings = await recovery.check_network(call, inputs)
        assert [item.what for item in findings] == (
            ["vSCSI mappings off baseline"] if fault in DRIFT else []
        )
    assert observed.call_count == before + int(not (unreadable and index == 0))
    assert_no_mutating_requests(mock_hmc)


@pytest.mark.parametrize("field", ["config", "artifacts", "subtask", "dispatch"])
def test_st9_mapping_failure_in_bad_result(monkeypatch, tmp_path, field, capsys):
    import json

    import live_test_recovery as recovery

    async def call(tool, **kwargs):
        return "PASS", []

    async def checks(checks, *, users=False):
        return await recovery.check_network(call, dict(checks)[recovery.check_network])

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", checks)
    document = {
        "run": {"group": "network", "subtasks": [2, 9], "partial": False},
        "config": {},
        "artifacts": {},
        "results": [
            {"subtask": 9, "tool": "ST9 vSCSI mappings (baseline)", "status": "FAIL"}
        ],
    }
    if field == "dispatch":
        document["run"]["subtasks"] = [2]
    elif field == "subtask":
        del document["results"][0]["subtask"]
    else:
        document[field] = None
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert recovery.main(["--results", str(path)]) == 2
    assert "mapping" in capsys.readouterr().out


def _damage_mapping(mappings, fault):
    (first, source), (second, target) = mappings.items()
    adapter, device = first.split("/")
    keys = {
        "blank adapter": f" /{device}",
        "blank target": f"{adapter}/ ",
        "padded adapter": f"{adapter} /{device}",
        "padded target": f"{adapter}/ {device}",
        "duplicate target": f"{second.split('/')[0]}/{device}",
        "bad separator": f"{adapter}/other/{device}",
    }
    action, field = fault.split()
    if fault in keys:
        if fault == "duplicate target":
            mappings[keys[fault]] = target.copy()
        else:
            mappings[keys[fault]] = mappings.pop(first)
    elif action == "reuse":
        target[field] = source[field]
    elif action == "split":
        spare = mappings[f"{adapter}/spare"] = source.copy()
        spare[field] = "99" if field != "adapter" else "other"
    elif action == "missing":
        del source[field]
    elif action == "bad":
        target[field] = False
    else:
        target[field] = action


@pytest.mark.parametrize("fresh", ["reverse", "changed"])
@pytest.mark.parametrize("index", [0, 1], ids=["baseline", "after"])
@pytest.mark.parametrize(
    "fault",
    [
        "result",
        "missing scope",
        "server",
        "client_id",
        "null target",
        "missing kind",
        "missing UniqueDeviceID",
        "bad server_slot",
        "blank adapter",
        "blank target",
        "padded adapter",
        "padded target",
        "duplicate target",
        "bad separator",
        "invalid group",
        "01 client_slot",
        "extra field",
        *(
            f"{fault} {field}"
            for field in ("adapter", "server_slot", "client_slot")
            for fault in ("split", "reuse")
        ),
    ],
)
def test_st9_mapping_unreadable_saved_row(
    monkeypatch, mock_hmc, tmp_path, capsys, index, fault, fresh
):
    import asyncio
    import json

    import live_test_recovery as recovery
    from conftest import assert_no_mutating_requests

    hmc = FakeHMC()
    state = _state(monkeypatch, hmc, http=True)
    observed = _mapping_routes(
        monkeypatch, mock_hmc, 4, fresh, physical=fault == "missing UniqueDeviceID"
    )
    asyncio.run(network.mutate_virtual_networking(object(), state))
    reads = [r for r in state.results if r["tool"].startswith("ST9 vSCSI mappings")]
    data = reads[index]["data"]
    if fault == "result":
        reads[index]["result"] = "failed"
    elif fault == "missing scope":
        reads[index]["data"] = {"mappings": {}}
    elif fault in ("server", "client_id"):
        data[fault] = None
    elif fault == "null target":
        data["mappings"]["vhost0/vtd0"] = None
    else:
        _damage_mapping(data["mappings"], fault)
    document = {
        "run": {"group": "network", "subtasks": [2, 9], "partial": False},
        "config": {"system_name": SYSTEM, "lp3_name": LPAR},
        "artifacts": {},
        "results": state.results,
    }

    async def call(tool, **kwargs):
        return hmc.answer(tool, kwargs)

    async def checks(checks, *, users=False):
        return await recovery.check_network(call, dict(checks)[recovery.check_network])

    monkeypatch.setattr(recovery.runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(recovery, "_run_checks", checks)
    path = tmp_path / "results.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    assert recovery.main(["--results", str(path)]) == 2
    assert ("vSCSI mappings off baseline" in capsys.readouterr().out) == (
        index == 1 and fresh == "changed"
    )
    assert observed.call_count == 4 + index
    assert_no_mutating_requests(mock_hmc)


_OTHER_PAIR = "vios-A,1,18,server,3,9\nacmesys9-lp3,3,9,client,1,18\n"
_PORTS = "hmc_list_vios_fc_port_labels"
_GROUPS = "hmc_list_vios_vfc_group_labels"
#: ST9's network rows in a round trip that sends no duplicate.
_ROUND_TRIP = [
    "hmc_list_virtual_networks (baseline)",
    "hmc_create_virtual_network (create)",
    "hmc_list_virtual_networks (after create)",
    "hmc_list_virtual_networks (before delete)",
    "hmc_delete_virtual_network (delete)",
    "hmc_list_virtual_networks (after delete)",
]
_LABEL_OWNERS = ["hmc_get_system", "hmc_get_lpar", "hmc_list_lpars", "hmc_list_vios"]


def _network_rows(rows):
    """ST9's own reads and writes of the networks, in order; ST2's row has no phase."""
    phased = "_virtual_network (", "_virtual_networks ("
    return [row for row in rows if any(title in row["tool"] for title in phased)]


def _before_2506(rows):
    """Leave the rows of a file from before #2506: one round trip, with the duplicate."""
    first = _network_rows(rows)[: len(_ROUND_TRIP)]
    assert [row["tool"] for row in first] == _ROUND_TRIP
    rows[:] = [row for row in rows if not any(row is gone for gone in first)]


@pytest.fixture(params=[[9], [2, 9]])
def label_run(request, tmp_path, monkeypatch, capsys):
    import asyncio
    import json
    from contextlib import asynccontextmanager
    from dataclasses import asdict

    import live_test_recovery as recovery

    @asynccontextmanager
    async def served():
        yield object()

    monkeypatch.setattr(runner, "_bootstrap_config", lambda: True)
    monkeypatch.setattr(runner, "served_client", served)

    def produce(hmc):
        state = _state(monkeypatch, hmc)
        if 2 in request.param:
            asyncio.run(network.inventory_network(object(), state))
        asyncio.run(network.mutate_virtual_networking(object(), state))
        rows = state.results
        by_tool = {row["tool"]: row for row in rows}

        def recover(code, *targets):
            path = tmp_path / "private.json"
            doc = {
                "run": {
                    "group": "network",
                    "subtasks": request.param,
                    "partial": False,
                },
                "artifacts": asdict(state.artifacts),
                "config": asdict(state.config),
                "results": rows,
            }
            runner.evidence.write_results(path, json.dumps(doc, default=str))
            hmc.calls.clear()
            capsys.readouterr()
            assert recovery.main(["--results", str(path)]) == code
            output = capsys.readouterr().out
            assert not hmc.mutations()
            assert "labelvios -m" not in output and "hmc_set_vios_" not in output
            assert "hmc_remove_vios_" not in output and "ERROR:" not in output
            for target in targets:
                assert target in output
            assert recovery.network_inputs_from_document(
                json.loads(path.read_text()), request.param
            ).history == tuple(rows)
            return output

        return rows, by_tool, recover

    return produce


def _failed(row):
    row.update(status="FAIL", result="failed", data="unavailable")


@pytest.mark.parametrize("fault", ["port", "group", "names", "details"])
def test_label_sibling(label_run, monkeypatch, fault):
    hmc = FakeHMC(absent_port_accepted=fault == "port")
    if fault != "port":
        hmc.fc_labels.clear()
    _, saved, recover = label_run(hmc)
    missing = _GROUPS
    if fault == "port":
        _failed(saved[f"{_GROUPS} (vFC group labels, final)"])
        missing = _PORTS
    elif fault == "group":
        _failed(saved[f"{_PORTS} (FC-port labels, final)"])
        saved[f"{_GROUPS} (vFC group labels, final)"]["data"] = []
        saved["hmc_run_command (group names, final)"]["data"] = [
            "No results were found."
        ]
    else:
        hmc.groups.clear()
        if fault == "details":
            for phase in ("baseline", "final"):
                _failed(saved[f"{_GROUPS} (vFC group labels, {phase})"])
            call = hmc._hmc_run_command
            hmc._hmc_run_command = lambda args: (
                ("FAIL", None) if args["cmd"].startswith("lslabelvios") else call(args)
            )
    if fault != "details":
        monkeypatch.setattr(hmc, "_" + missing, lambda args: ("FAIL", None))
    recover(2, VIOS, "fcs0" if fault == "port" else PRE_EXISTING_GROUP)


def _omit_slot(monkeypatch, rows, fault):
    """Omit one slot of the mapping. The other slot then has nothing to match."""
    read = network.network_mappings.read
    slots = {"client_slot": "77", "server_slot": "77", fault: None}

    async def optional(*args):
        reply = await read(*args)
        reply["mappings"]["vhost0/vtd0"].update(slots)
        return reply

    monkeypatch.setattr(network.network_mappings, "read", optional)
    for row in rows:
        if row["tool"].startswith("ST9 vSCSI mappings"):
            row["data"]["mappings"]["vhost0/vtd0"].update(slots)


@pytest.mark.parametrize(
    "fault", ["saved", "fresh", "extra", "server_slot", "client_slot"]
)
def test_label_slots(label_run, monkeypatch, fault):
    hmc = FakeHMC()
    if fault == "extra":
        hmc.scsi += _OTHER_PAIR
        hmc.pair("VirtualSCSIClientAdapter", "9", "18")
    rows, saved, recover = label_run(hmc)
    assert "hmc_run_command (vSCSI adapters, label owners, final)" in saved
    if fault == "saved":
        saved["hmc_run_command (vSCSI adapters, label owners, baseline)"]["data"] = (
            _OTHER_PAIR.splitlines(keepends=True)
        )
    elif fault == "fresh":
        hmc.scsi = _OTHER_PAIR
    elif fault != "extra":
        _omit_slot(monkeypatch, rows, fault)
    if fault in ("saved", "fresh"):
        recover(2, "mapping slots")
    else:
        recover(0, "CLEAN")
        assert any("scsi" in args.get("cmd", "") for _, args in hmc.calls)


@pytest.mark.parametrize("tool", _LABEL_OWNERS)
@pytest.mark.parametrize("order", [0, 1])
@pytest.mark.parametrize(
    "fault", ["foreign", "missing", "duplicate", "mistag", "failed", "wrong", "tag"]
)
def test_label_owners(label_run, tool, order, fault):
    from copy import deepcopy

    hmc = FakeHMC()
    rows, saved, recover = label_run(hmc)
    owner = saved[f"{tool} (label owners, final)"]
    damaged = deepcopy(owner)
    if fault in ("mistag", "tag"):
        damaged["subtask"] = 2
    elif fault == "failed":
        _failed(damaged)
    elif fault in ("foreign", "wrong"):
        record = damaged["data"]
        record.get("entries", [record])[0]["UUID"] = FOREIGN
    if fault == "missing":
        rows.remove(owner)
    elif fault in ("wrong", "tag"):
        rows[rows.index(owner)] = damaged
    else:
        rows.insert(rows.index(owner) + order, damaged)
    hmc.groups.add("hmcl-independent")
    recover(2, "label owners", "hmcl-independent")


@pytest.mark.parametrize("kind", ["ports", "groups", "names"])
@pytest.mark.parametrize("fault", ["null", "missing", "malformed", "duplicate"])
def test_label_invalid(label_run, kind, fault):
    hmc = FakeHMC()
    rows, saved, recover = label_run(hmc)
    title = {
        "ports": f"{_PORTS} (FC-port labels, final)",
        "groups": f"{_GROUPS} (vFC group labels, final)",
        "names": "hmc_run_command (group names, final)",
    }[kind]
    row = saved[title]
    if fault == "missing":
        rows.remove(row)
    elif fault == "duplicate":
        rows.append(row)
    else:
        row["data"] = None if fault == "null" else [{}]
    hmc.networks[FOREIGN] = (3101, "other")
    recover(2, kind, "network left on the test VLAN")


@pytest.mark.parametrize(
    "fault",
    ["clean", "empty", "large", "port", "group", "new-port", "new-group", "saved"],
)
def test_label_changes(label_run, fault):
    hmc = (
        FakeHMC(fc_labels={}, groups=set())
        if fault.startswith(("new", "empty"))
        else FakeHMC()
    )
    if fault == "large":
        hmc.groups = {f"g-{n}" for n in range(400)}
    _, saved, recover = label_run(hmc)
    if fault.startswith("new"):
        if fault == "new-port":
            hmc.fc_labels["fcs1"] = "added"
        else:
            hmc.groups.add("new-group")
        recover(1, VIOS, "fcs1" if fault == "new-port" else "new-group")
    elif fault == "saved":
        saved[f"{_PORTS} (FC-port labels, final)"]["data"][0]["port_label"] = "changed"
        assert "STRANDED" not in recover(2, VIOS, "fcs0")
    elif fault == "port":
        hmc.fc_labels["fcs0"] = "manual"
        recover(1, VIOS, "fcs0", "FC-port label off its original")
    elif fault == "group":
        hmc.groups.clear()
        recover(1, VIOS, PRE_EXISTING_GROUP)
    else:
        recover(0, "CLEAN")


def test_label_foreign_with_failed_read(label_run):
    hmc = FakeHMC()
    _, saved, recover = label_run(hmc)
    _failed(saved[f"{_GROUPS} (vFC group labels, baseline)"])
    saved["hmc_get_system (label owners, baseline)"]["data"]["UUID"] = FOREIGN
    recover(2, "Disputed ST9 label owners")


@pytest.mark.parametrize(
    "owner", ["hmc_get_system", "hmc_get_lpar (label owners, final)"]
)
def test_label_independent_scan(label_run, monkeypatch, owner):
    hmc = FakeHMC()
    _, saved, recover = label_run(hmc)
    _failed(saved[owner])
    hmc.groups.add("hmcl-orphan")
    monkeypatch.setattr(hmc, "_" + _GROUPS, lambda args: ("FAIL", None))
    recover(2, "hmcl-orphan", "vFC group label left")


def test_label_no_replay(label_run):
    hmc = FakeHMC()
    _, saved, recover = label_run(hmc)
    saved["hmc_run_command (group names, baseline)"]["data"] = ["unreadable"]
    recover(2, "names")
    assert [args["cmd"] for tool, args in hmc.calls if tool == "hmc_run_command"] == [
        f"lslabelvios -r group -m {SYSTEM} -F name,resource",
        f"lshwres -r virtualio --rsubtype scsi --level lpar -m {SYSTEM} -F {network._SCSI_FIELDS}",
    ]


def test_label_current_port_unreadable(label_run, monkeypatch):
    hmc = FakeHMC()
    _, _, recover = label_run(hmc)
    monkeypatch.setattr(hmc, "_" + _PORTS, lambda args: ("PASS", None))
    hmc.groups.clear()
    recover(2, VIOS, PRE_EXISTING_GROUP, "ports")


@pytest.fixture
def two_vios():
    hmc = FakeHMC()
    feed = hmc._hmc_list_vios

    def both(args):
        status, data = feed(args)
        member = {"PartitionID": "2", "PartitionName": "vios-B"}
        data["entries"].append({"UUID": FOREIGN, "Resource": member})
        return status, data

    hmc._hmc_list_vios = both
    return hmc


def test_label_unverified_prefix_owner(label_run, two_vios):
    rows, _, recover = label_run(two_vios)
    baseline = next(
        row for row in rows if row["tool"] == network.network_mappings.BASELINE
    )
    assert baseline["data"]["server_id"] == "1"
    baseline["data"]["vios"] = "vios-B"
    two_vios.groups.add("hmcl-orphan")
    output = recover(
        2, "hmcl-orphan", "vFC group label left", "Disputed ST9 label owners"
    )
    assert "serving VIOS '" not in output


@pytest.mark.parametrize("case", ["loss", "disputed", "prefix"])
def test_label_group_clues(label_run, two_vios, case):
    name = "hmcl-existing" if case == "prefix" else PRE_EXISTING_GROUP
    two_vios.groups = {name}
    read = two_vios._hmc_list_vios_vfc_group_labels

    def details(args):
        status, rows = read(args)
        for row in rows:
            if row["name"] == name:
                row["vios"] = "vios-B/2"
        return status, rows

    two_vios._hmc_list_vios_vfc_group_labels = details
    _, _, recover = label_run(two_vios)
    if case != "prefix":
        two_vios.groups.clear()
    if case == "disputed":
        two_vios.other_groups = (f"{name},vfc",)
        assert "STRANDED" not in recover(2, VIOS, "vios-B", name)
    else:
        recover(1, VIOS, "vios-B", name, "STRANDED")
    assert sum(tool == _GROUPS for tool, _ in two_vios.calls) == 1


@pytest.mark.parametrize("saved_only", [True, False, None])
def test_label_member(label_run, saved_only, two_vios):
    rows, _, recover = label_run(two_vios)
    if saved_only is None:
        recover(0, "CLEAN")
        return
    title = f"{_GROUPS} (vFC group labels, "
    for row in rows:
        if row["tool"].startswith(title + "final" if saved_only else title):
            for group in row["data"]:
                if group["name"] == PRE_EXISTING_GROUP:
                    group["vios"] += ",vios-B/2"
    recover(2 if saved_only else 1, VIOS, "vios-B", PRE_EXISTING_GROUP)


@pytest.mark.parametrize("fault", ["failed", "conflict", "noted", "noted-port"])
def test_label_later_failure(label_run, fault):
    import live_test_recovery as recovery

    hmc = FakeHMC(absent_port_accepted=fault == "failed")
    rows, saved, recover = label_run(hmc)
    later = saved[network.network_mappings.AFTER]
    if fault == "failed":
        _failed(later)
        recover(2, "fcs0", VIOS)
    else:
        later["data"]["mappings"]["vhost0/vtd0"]["server_slot"] = "19"
        if fault.startswith("noted"):
            later["note"] = "warning"
        if fault == "noted":
            recover(2, VIOS, "mapping slots")
        else:
            hmc.fc_labels["fcs0"] = "manual"
            recover(2, VIOS, "mapping slots", "fcs0")
    history = [
        r
        for r in rows
        if r["tool"].startswith(
            (
                "hmc_set_vios_fc_port_label",
                "network round trip",
                "network baseline compare",
            )
        )
    ]
    history.append({})
    doc = {
        "config": {"system_name": SYSTEM, "lp3_name": LPAR},
        "results": history,
        "artifacts": {},
    }
    assert recovery.network_inputs_from_document(doc, [9]).history == tuple(history)


@pytest.mark.parametrize(
    "data",
    [
        None,
        ["vios-A,1,11,server,3,2\n"],
        ["vios-B,2,11,server,3,2\n", "acmesys9-lp3,3,2,client,2,11\n"],
    ],
)
def test_label_serving_rows(label_run, data):
    _, saved, recover = label_run(FakeHMC())
    saved["hmc_run_command (vSCSI adapters, label owners, final)"]["data"] = data
    recover(2, VIOS, "mapping slots")


@pytest.mark.parametrize("fault", ["duplicate", "missing", "foreign", "disagree"])
def test_label_original_evidence(label_run, fault):
    rows, saved, recover = label_run(FakeHMC())
    baseline = next(
        row for row in rows if row["tool"] == network.network_mappings.BASELINE
    )
    if fault == "duplicate":
        rows.append(saved["hmc_get_system"])
        recover(2, "original ST9 label owners")
    elif fault == "missing":
        rows.remove(baseline)
        recover(2, "original ST9 label mapping")
    elif fault == "foreign":
        baseline["data"]["server"] = FOREIGN
        recover(2, VIOS, "mapping slots")
    else:
        saved["hmc_run_command (group names, baseline)"]["data"] = ["other,vfc"]
        assert "STRANDED" not in recover(2, PRE_EXISTING_GROUP, "other", VIOS)


@pytest.mark.parametrize("fault", ["owner", "mapping", "serving"])
def test_label_current_unavailable(label_run, monkeypatch, fault):
    hmc = FakeHMC(absent_port_accepted=True)
    _, _, recover = label_run(hmc)
    if fault == "owner":
        hmc.vios_status = "FAIL"
    elif fault == "mapping":

        async def unavailable(*args):
            raise OSError

        monkeypatch.setattr(network.network_mappings, "read", unavailable)
    else:
        monkeypatch.setattr(hmc, "_hmc_run_command", lambda args: ("FAIL", None))
    recover(2, "current ST9 label owners", VIOS, "fcs0")


def test_label_unsupported_selector(label_run, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "SYSTEM", "-test")
    hmc = FakeHMC()
    _, _, recover = label_run(hmc)
    recover(2, "current ST9 label owners", VIOS)
    assert all(tool != "hmc_run_command" for tool, _ in hmc.calls)


def test_label_current_name_dispute(label_run):
    hmc = FakeHMC()
    _, _, recover = label_run(hmc)
    hmc.other_groups = ("other,vfc",)
    hmc.groups.clear()
    output = recover(2, VIOS, PRE_EXISTING_GROUP, "other")
    assert output.count("STRANDED") == 1
    findings, _, clues = output.partition("NOT READ")
    assert PRE_EXISTING_GROUP in findings and "other" in clues
    assert "groups 'other'" not in findings


_SET_LABEL = "hmc_set_vios_fc_port_label"
_UNAVAILABLE = "unverified label inventories or owners"
_UNSAFE = "unsafe or unavailable label baseline"
_GROUP_CHECK = "network baseline compare (vFC group labels)"
_NAMES = "hmc_run_command (group names, baseline)"
_LABEL_TAG = "ab12cd34"
_LABEL_NAME = "hmcl-" + _LABEL_TAG


@pytest.mark.parametrize(
    "fault", ["reason", "position", "missing", "duplicate", "truncated"]
)
def test_label_skip_sequence(label_run, fault):
    hmc = FakeHMC(fc_labels={})
    rows, saved, recover = label_run(hmc)
    skip = saved[_SET_LABEL]
    assert skip["note"] == _UNSAFE
    i = rows.index(skip)
    if fault == "reason":
        skip["note"] = _UNAVAILABLE
    elif fault == "position":
        rows.insert(i - 1, rows.pop(i))
    elif fault == "missing":
        rows.remove(skip)
    elif fault == "duplicate":
        rows.insert(i, skip.copy())
    else:
        del rows[rows.index(saved[_GROUP_CHECK]) :]
    hmc.fc_labels["fcs1"] = "independent"
    recover(2, "fcs1", VIOS)


@pytest.mark.parametrize("other", [f"{_LABEL_NAME},msp", f"{_LABEL_NAME}-r,vnic"])
def test_label_skip_non_vfc_collision(label_run, monkeypatch, other):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(other_groups=(other,), groups={f"g{i}" for i in range(400)})
    _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    assert len(saved[_NAMES]["data"]) == 401 and _GROUP_CHECK not in saved
    recover(0, "CLEAN")
    saved[_NAMES]["data"][-1] = other.replace(_LABEL_TAG, "11111111")
    recover(2)


@pytest.mark.parametrize("which", ["lpar", "vios"])
def test_label_skip_exact_comparisons(label_run, monkeypatch, which):
    hmc = FakeHMC(fc_labels={})
    original = LPAR if which == "lpar" else VIOS
    name = "labels-lp3" if which == "lpar" else "labels-vios"
    hmc.scsi = hmc.scsi.replace(original, name)
    if which == "vios":
        hmc.fc[0]["lpar_name"] = name
    monkeypatch.setattr(sys.modules[__name__], which.upper(), name)
    _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNSAFE
    recover(0)
    saved[_GROUP_CHECK].update(
        status="FAIL",
        result="failed",
        data="inspect the baseline and final label inventories",
    )
    recover(2)


@pytest.mark.parametrize("fault", ["single", "mistag", "write", "summary", "readback"])
def test_label_skip_surviving_rows(label_run, fault):
    attempted, changes, _ = label_run(FakeHMC())
    hmc = FakeHMC(fc_labels={})
    rows, saved, recover = label_run(hmc)
    if fault == "single":
        rows[:] = [saved[_GROUP_CHECK]]
    elif fault == "mistag":
        saved[_SET_LABEL]["subtask"] = 2
    elif fault == "readback":
        rows.append(changes["hmc_run_command (group names, after set)"])
    elif fault == "summary":
        rows.append(changes["hmc_create_vios_vfc_group_label"])
    else:
        write = next(r for r in attempted if r["tool"].startswith(f"{_SET_LABEL} ("))
        rows.insert(0, write | {"subtask": 2})
    hmc.groups.add("hmcl-independent")
    recover(2, "hmcl-independent")


@pytest.mark.parametrize(
    "fault", ["absent", "note", "subtask", "result", "data", "comparison"]
)
def test_label_skip_disputed_proof(label_run, fault):
    rows, saved, recover = label_run(FakeHMC(fc_labels={}))
    if fault == "absent":
        rows.remove(saved[f"{_PORTS} (FC-port labels, baseline)"])
    elif fault == "comparison":
        saved[_GROUP_CHECK]["tool"] += " extra"
    else:
        del saved[_SET_LABEL][fault]
    recover(2)


@pytest.mark.parametrize(
    "stage", ["baseline", "after create", "after duplicate", "before delete"]
)
@pytest.mark.parametrize("fault", ["duplicate", "mistag", "wrong network", "missing"])
def test_label_skip_corroborates_network(label_run, monkeypatch, stage, fault):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    rows, saved, recover = label_run(FakeHMC(fc_labels={"fcs0": _LABEL_NAME}))
    _before_2506(rows)
    assert saved[_SET_LABEL]["note"] == _UNSAFE
    witness = saved[f"hmc_list_virtual_networks ({stage})"]
    if fault == "duplicate":
        rows.append(witness.copy())
    elif fault == "mistag":
        witness["subtask"] = 2
    elif fault == "wrong network":
        witness["data"][-1]["Resource"]["NetworkName"] = (
            "hmcpctl-live-vlan3101-00000000"
        )
    else:
        rows.remove(witness)
    recover(2)


@pytest.mark.parametrize(
    "case", ["empty", "probe", "long", "name", "group", "renamed", "false"]
)
def test_label_skip_unsafe_causes(label_run, monkeypatch, case):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    ports = {
        "empty": {},
        "probe": {network.ABSENT_PORT: ""},
        "long": {"fcs" + "1" * 200: ""},
        "name": {"fcs0": _LABEL_NAME},
        "false": {"fcs0": _LABEL_NAME},
    }
    groups = {"group": {_LABEL_NAME}, "renamed": {_LABEL_NAME + "-r"}}
    hmc = FakeHMC(
        fc_labels=ports.get(case, {"fcs0": ""}), groups=groups.get(case, set())
    )
    _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNSAFE
    if case == "false":
        for phase in ("baseline", "final"):
            saved[f"{_PORTS} (FC-port labels, {phase})"]["data"][0]["port_label"] = ""
        hmc.fc_labels["fcs0"] = ""
        recover(2)
    elif case in groups:
        recover(1, _LABEL_NAME, VIOS)
    else:
        recover(0)


def _unavailable_label_read(hmc, missing):
    answer = hmc.answer
    reached = False

    def reply(tool, kwargs):
        nonlocal reached
        if tool == _PORTS and "vios_name" in kwargs:
            reached = True
        if reached:
            key = tool
            if tool == "hmc_run_command":
                key = "names" if "lslabelvios" in kwargs["cmd"] else "serving"
            if key == missing:
                hmc.calls.append((tool, kwargs))
                return "FAIL", "read failed"
        return answer(tool, kwargs)

    return reply


@pytest.mark.parametrize(
    "missing", [_PORTS, _GROUPS, "names", *_LABEL_OWNERS, "serving"]
)
def test_label_skip_failed_baseline(label_run, monkeypatch, missing):
    hmc = FakeHMC()
    with monkeypatch.context() as offline:
        offline.setattr(hmc, "answer", _unavailable_label_read(hmc, missing))
        _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    assert _GROUP_CHECK not in saved
    serving = "hmc_run_command (vSCSI adapters, label owners, baseline)"
    assert (serving in saved) == (missing not in _LABEL_OWNERS)
    recover(0)
    hmc.groups.add("hmcl-unrelated")
    recover(1, "hmcl-unrelated")
    if missing == "hmc_get_system":
        saved["hmc_get_lpar (label owners, baseline)"]["data"]["UUID"] = FOREIGN
    else:
        saved["hmc_get_system (label owners, baseline)"]["data"]["UUID"] = FOREIGN
    recover(2, "hmcl-unrelated")


@pytest.mark.parametrize(
    "fault", ["clean", "wrong-tag", "duplicate", "truncated", "late-read", "null"]
)
def test_label_skip_failed_listings(label_run, fault):
    hmc = FakeHMC(labels_refused=True)
    rows, saved, recover = label_run(hmc)
    hmc.labels_refused = False
    row = saved[f"{_GROUPS} (vFC group labels, baseline)"]
    if fault == "wrong-tag":
        row["subtask"] = "9"
    elif fault == "duplicate":
        rows.insert(0, row)
    elif fault == "truncated":
        rows.remove(row)
    elif fault == "late-read":
        rows.append(row | {"tool": f"{_GROUPS} (vFC group labels, final)"})
    elif fault == "null":
        row.update(status="PASS", result="observed", data=None)
    recover(0 if fault == "clean" else 2)


@pytest.mark.parametrize("missing", ["hmc_get_system", "serving"])
@pytest.mark.parametrize("which", ["first", "last"])
def test_label_skip_remaining_mapping_owner(label_run, monkeypatch, missing, which):
    hmc = FakeHMC()
    with monkeypatch.context() as offline:
        offline.setattr(hmc, "answer", _unavailable_label_read(hmc, missing))
        rows, saved, recover = label_run(hmc)
    first = next(
        row for row in rows if row["tool"] == network.network_mappings.BASELINE
    )
    mapping = first if which == "first" else saved[network.network_mappings.AFTER]
    mapping["data"]["server"] = FOREIGN
    hmc.groups.add("hmcl-independent")
    recover(2, "vSCSI mappings off baseline", "hmcl-independent")


def test_label_skip_cannot_hide_failed_port_owner(label_run, monkeypatch):
    hmc = FakeHMC()
    with monkeypatch.context() as offline:
        offline.setattr(hmc, "answer", _unavailable_label_read(hmc, _GROUPS))
        _, saved, recover = label_run(hmc)
    saved[f"{_PORTS} (FC-port labels, baseline)"]["data"][0]["name"] = "other"
    hmc.groups.clear()
    recover(2, PRE_EXISTING_GROUP)


def test_label_skip_mistagged_inventory(label_run):
    rows, saved, recover = label_run(FakeHMC(fc_labels={}))
    title = f"{_PORTS} (empty)"
    if title in saved:
        saved[title]["subtask"] = 9
    else:
        rows.append(saved[f"{_PORTS} (FC-port labels, baseline)"] | {"tool": title})
    recover(2)


@pytest.mark.parametrize("refused", [True, False])
def test_label_skip_st2_outcomes(label_run, refused):
    hmc = FakeHMC(fc_labels={}, labels_refused=refused)
    rows, saved, recover = label_run(hmc)
    hmc.labels_refused = False
    if _GROUPS not in saved:
        rows.insert(0, saved[_NAMES] | {"tool": _GROUPS, "subtask": 2})
    elif refused:
        assert saved[_GROUPS]["note"] == "unmet: read-failed"
        saved[_GROUPS]["note"] = _UNSAFE
    else:
        assert saved[_GROUPS]["result"] == "passed"
        saved[_GROUPS]["data"] = [None]
    recover(2)


@pytest.mark.parametrize("label_run", [[2, 9]], indirect=True)
@pytest.mark.parametrize("tool", [_PORTS, _GROUPS])
@pytest.mark.parametrize("scalar", [None, False, 1, 1.5])
def test_label_skip_failed_st2_data(label_run, monkeypatch, tool, scalar):
    hmc = FakeHMC(fc_labels={})
    listing = getattr(hmc, "_" + tool)

    def malformed_st2(kwargs):
        monkeypatch.setattr(hmc, "_" + tool, listing)
        return "PASS", [{"name": ""}]

    monkeypatch.setattr(hmc, "_" + tool, malformed_st2)
    _, saved, recover = label_run(hmc)
    assert saved[tool]["result"] == "failed"
    recover(0)
    saved[tool]["data"] = scalar
    recover(2)


def test_label_skip_and_complete_attempt(label_run):
    _, skip, _ = label_run(FakeHMC(fc_labels={}))
    rows, saved, recover = label_run(FakeHMC())
    first = next(
        i for i, row in enumerate(rows) if row["tool"].startswith(f"{_SET_LABEL} (")
    )
    rows.insert(first, skip[_SET_LABEL])
    assert saved[_SET_LABEL]["result"] == "passed"
    recover(2)


@pytest.mark.parametrize(
    "fault", ["early", "late", "warning", "late-listing", "between", "during", "before"]
)
def test_label_skip_stage_position(label_run, fault):
    rows, saved, recover = label_run(FakeHMC(fc_labels={}))
    first = saved[f"{_PORTS} (FC-port labels, baseline)"]
    start, end = rows.index(first), rows.index(saved[_GROUP_CHECK]) + 1
    if fault not in ("warning", "late-listing"):
        block = rows[start:end]
        del rows[start:end]
        position = {
            "early": 0,
            "late": len(rows),
            "between": rows.index(saved["hmc_add_vscsi_adapter"]) + 1,
            "before": rows.index(saved["hmc_add_vfc_adapter"]),
            "during": rows.index(saved["hmc_list_virtual_networks (final)"]) + 1,
        }[fault]
        rows[position:position] = block
    elif fault == "warning":
        rows.insert(end, first | {"tool": "network round trip", "status": "FAIL"})
    else:
        st2 = [
            r
            for r in rows
            if r["subtask"] == 2 and r["tool"].startswith((_PORTS, _GROUPS))
        ]
        for row in st2:
            rows.remove(row)
        if not st2:
            st2 = [first | {"tool": f"{_PORTS} (empty)", "subtask": 2}]
        offset = rows.index(first)
        rows[offset:offset] = st2
    recover(2)


@pytest.mark.parametrize("fault", ["after", "moved", "mistagged", "invalid", "extra"])
def test_label_skip_network_identity(label_run, monkeypatch, fault):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    rows, saved, recover = label_run(FakeHMC(fc_labels={"fcs0": _LABEL_NAME}))
    _before_2506(rows)
    created = saved["hmc_create_virtual_network (create)"]
    after = saved["hmc_list_virtual_networks (after create)"]
    if fault == "after":
        saved["hmc_run_command (group names, final)"]["data"].insert(
            0, f"{_LABEL_NAME},msp\n"
        )
    elif fault == "moved":
        rows.remove(created)
        rows.append(created)
    elif fault == "mistagged":
        created["subtask"] = 9.0
    elif fault == "invalid":
        after["data"][-1]["UUID"] = []
    else:
        rows.insert(rows.index(created), created.copy())
    recover(2)


@pytest.mark.parametrize(
    "fault",
    ["late", "duplicate", "missing", "mistagged", "twice", "refused", "invalid", "tag"],
)
def test_label_skip_network_order(label_run, monkeypatch, fault):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(
        other_groups=(f"{_LABEL_NAME},msp",),
        duplicate_vlan_accepted=fault in ("twice", "refused"),
    )
    rows, saved, recover = label_run(hmc)
    _before_2506(rows)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    before = saved["hmc_list_virtual_networks (before delete)"]
    duplicate = saved["hmc_create_virtual_network (duplicate VLAN)"]
    deletion = saved["hmc_delete_virtual_network (delete)"]
    if fault == "late":
        rows.remove(before)
        rows.insert(
            rows.index(saved["hmc_list_virtual_networks (after delete)"]) + 1, before
        )
    elif fault == "duplicate":
        rows.remove(duplicate)
        rows.insert(rows.index(before), duplicate)
    elif fault == "missing":
        rows.remove(deletion)
    elif fault == "twice":
        recover(0)
        return
    elif fault == "refused":
        duplicate["note"] = "device refused probe"
    elif fault == "invalid":
        duplicate["note"] = _UNSAFE
    elif fault == "tag":
        saved["hmc_list_virtual_networks (after delete)"]["subtask"] = 2
    else:
        deletion["subtask"] = 2
    recover(2)


@pytest.mark.parametrize(
    "action",
    [
        "hmc_create_virtual_network (create)",
        "hmc_create_virtual_network (duplicate VLAN)",
        "hmc_delete_virtual_network (delete)",
    ],
)
@pytest.mark.parametrize("scalar", [None, False, 1, 1.5])
def test_label_skip_action_data(label_run, monkeypatch, action, scalar):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(other_groups=(f"{_LABEL_NAME},msp",))
    rows, saved, recover = label_run(hmc)
    _before_2506(rows)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    saved[action]["data"] = scalar
    recover(2)


@pytest.mark.parametrize("fault", ["mistag", "interruption", "title", "status"])
def test_label_skip_predecessor(label_run, fault):
    hmc = FakeHMC(fc_labels={})
    rows, saved, recover = label_run(hmc)
    start = rows.index(saved[f"{_PORTS} (FC-port labels, baseline)"])
    assert rows[start - 1] is saved["hmc_add_vfc_adapter"]
    recover(0)
    if fault == "mistag":
        rows[start - 1]["subtask"] = 2
    elif fault == "title":
        rows[start - 1]["tool"] = "VirtualFibreChannelClientAdapter round trip"
    elif fault == "status":
        del rows[start - 1]["status"]
    else:
        rows.insert(start, None)
    recover(2)
    hmc.groups.add("hmcl-independent")
    recover(2, "hmcl-independent")


@pytest.mark.parametrize("unreadable", [False, True])
def test_label_skip_after_vfc_skip(label_run, monkeypatch, unreadable):
    hmc = FakeHMC(fc=[], fc_labels={})
    if unreadable:
        monkeypatch.setattr(
            hmc, "_hmc_list_fc_ports", lambda args: ("FAIL", "unavailable")
        )
    rows, saved, recover = label_run(hmc)
    previous = rows[rows.index(saved[f"{_PORTS} (FC-port labels, baseline)"]) - 1]
    assert previous["status"] == "SKIP"
    recover(0)
    previous["note"] = _UNSAFE
    recover(2)


@pytest.mark.parametrize("fault", ["missing", "repeated", "moved", "subtask", "data"])
@pytest.mark.parametrize("step", range(len(_ROUND_TRIP)))
def test_label_skip_reads_the_leading_round_trip(label_run, monkeypatch, step, fault):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    rows, saved, recover = label_run(FakeHMC(other_groups=(f"{_LABEL_NAME},msp",)))
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    first = _network_rows(rows)[: len(_ROUND_TRIP)]
    assert [row["tool"] for row in first] == _ROUND_TRIP
    row = first[step]
    at = next(index for index, other in enumerate(rows) if other is row)
    if fault == "missing":
        del rows[at]
    elif fault == "repeated":
        rows.insert(at, row.copy())
    elif fault == "moved":
        rows.append(rows.pop(at))
    elif fault == "subtask":
        row["subtask"] = 2
    else:
        row["data"] = 1
    recover(2)


@pytest.mark.parametrize("kept", ["both", "round trip", "skipped tests"])
def test_label_skip_needs_no_duplicate_test(label_run, monkeypatch, kept):
    """The round trip proves the run's name if the file says the tests did not run."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(
        other_groups=(f"{_LABEL_NAME},msp",),
        create_status="FAIL" if kept == "skipped tests" else "PASS",
    )
    rows, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    if kept == "round trip":
        second = _network_rows(rows)[len(_ROUND_TRIP) :]
        rows[:] = [row for row in rows if not any(row is gone for gone in second)]
    ran = "hmc_create_virtual_network (duplicate VLAN)" in {r["tool"] for r in rows}
    assert ran is (kept == "both")
    recover(2 if kept == "round trip" else 0)
    if kept == "skipped tests":
        saved["refusal tests"]["subtask"] = 2
        recover(2)


@pytest.mark.parametrize("fault", ["tag", "survivor", "first", "last"])
def test_label_skip_surviving_network(label_run, monkeypatch, fault):
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(other_groups=(f"{_LABEL_NAME},msp",), duplicate_vlan_accepted=True)
    rows, saved, recover = label_run(hmc)
    _before_2506(rows)
    assert saved[_SET_LABEL]["note"] == _UNAVAILABLE
    recover(0)
    saved["hmc_list_virtual_networks (before delete)"]["data"].reverse()
    recover(0)
    first, _ = [
        r for r in rows if r["tool"] == "hmc_list_virtual_networks (after delete)"
    ]
    if fault == "survivor":
        first["data"] = saved["hmc_list_virtual_networks (after create)"]["data"]
    elif fault == "tag":
        survivor = first["data"][-1]["Resource"]
        survivor["NetworkName"] = survivor["NetworkName"].replace(
            _LABEL_TAG, "cafefeed"
        )
    else:
        actions = [
            r for r in rows if r["tool"] == "hmc_delete_virtual_network (delete)"
        ]
        _failed(actions[0 if fault == "first" else 1])
        if fault == "last":
            recover(0)
            return
    recover(2)
    hmc.groups.add("hmcl-independent")
    recover(2, "hmcl-independent")


def test_label_skip_unrepresentable_probe(label_run, monkeypatch):
    name = "bad=name"
    hmc = FakeHMC(scsi=SCSI_TOWARD_LPAR.replace(VIOS, name))
    hmc.fc[0]["lpar_name"] = name
    monkeypatch.setattr(sys.modules[__name__], "VIOS", name)
    _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNSAFE
    recover(0)


@pytest.mark.parametrize(
    "fault", [{"subtask": 2}, {"status": "PASS"}, {"data": None}, {"data": "manual"}]
)
@pytest.mark.parametrize("case", ["normal", "no-vlan", "oversize"])
def test_label_skip_changed_final(label_run, monkeypatch, fault, case):
    hmc = FakeHMC(fc_labels={})
    if case == "no-vlan":
        hmc.trunk_switches = []
    elif case == "oversize":
        hmc.fc_labels["fcs" + "1" * 200] = ""
    original = hmc._hmc_list_vios_fc_port_labels
    first = True

    def read(kwargs):
        nonlocal first
        if "vios_name" in kwargs:
            if not first:
                hmc.fc_labels["fcs1"] = "prod"
            first = False
        return original(kwargs)

    monkeypatch.setattr(hmc, "_" + _PORTS, read)
    _, saved, recover = label_run(hmc)
    assert saved[_SET_LABEL]["note"] == _UNSAFE
    assert saved["network round trip"]["status"] == "FAIL"
    recover(1, VIOS, "fcs1")
    saved["network round trip"].update(fault)
    recover(2, VIOS, "fcs1")


_REMOVE_LABEL = "hmc_remove_vios_fc_port_label"
_CREATE_GROUP = "hmc_create_vios_vfc_group_label"
_UPDATE_GROUP = "hmc_update_vios_vfc_group_label"
_REMOVE_GROUP = "hmc_remove_vios_vfc_group_label"
_LABEL_WRITES = (_SET_LABEL, _REMOVE_LABEL, _CREATE_GROUP, _UPDATE_GROUP, _REMOVE_GROUP)
_PROBE_NOTE = "device refused probe"


def _label_fault(hmc, at, fault):
    """Give the run's *at*-th label write one outcome. A named original has a restore."""
    from live_test.observation import CallFailure

    answer = hmc.answer
    writes = 0

    def reply(tool, kwargs):
        nonlocal writes
        writes += tool in _LABEL_WRITES
        if tool not in _LABEL_WRITES or writes != at:
            return answer(tool, kwargs)
        hmc.calls.append((tool, kwargs))
        if fault == "ineffective":
            return "PASS", {}
        if fault == "rejected":
            problem = f"{tool}: unknown argument port"
            return "FAIL", CallFailure("InvalidDispatch", problem, "", None, False)
        if fault == "lost":
            getattr(hmc, "_" + tool)(kwargs)
        return "FAIL", _device_refusal(f"ToolError: HSCL9999 {fault}")

    hmc.answer = reply


def _attempt_rows(rows, saved):
    """The baseline reads to the last comparison."""
    first = rows.index(saved[f"{_PORTS} (FC-port labels, baseline)"])
    return range(first, rows.index(saved[_GROUP_CHECK]) + 1)


_ROW_DAMAGE = {
    "missing": lambda row: [],
    "repeated": lambda row: [row, row],
    "title": lambda row: [row | {"tool": row["tool"] + " extra"}],
    "subtask": lambda row: [row | {"subtask": 2}],
    "status": lambda row: [
        row | {"status": "FAIL" if row["status"] == "PASS" else "PASS"}
    ],
    "result": lambda row: [
        row | {"result": "failed" if row["result"] != "failed" else "observed"}
    ],
    "flipped": lambda row: [
        row
        | (
            {"status": "PASS", "result": "observed"}
            if row["status"] == "FAIL"
            else {"status": "FAIL", "result": "failed", "data": "lost"}
        )
    ],
    "note": lambda row: [row | {"note": "" if row["note"] else _PROBE_NOTE}],
}


@pytest.mark.parametrize("original", ["", "prod A"])
@pytest.mark.parametrize("damage", _ROW_DAMAGE)
def test_label_row_damage(label_run, monkeypatch, original, damage):
    """No single damaged row of a clean run passes, or hides what the run wrote."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    rows, saved, recover = label_run(FakeHMC(fc_labels={"fcs0": original}))
    out = recover(0, "CLEAN")
    assert "fcs0" not in out and _LABEL_NAME not in out
    assert ("hmc_set_vios_fc_port_label (restore)" in saved) == bool(original)
    assert {_CREATE_GROUP, _UPDATE_GROUP, _REMOVE_GROUP} <= saved.keys()
    for index in _attempt_rows(rows, saved):
        row = rows[index]
        rows[index : index + 1] = _ROW_DAMAGE[damage](row)
        recover(2, "'fcs0'", f"'{_LABEL_NAME}'", f"'{_LABEL_NAME}-r'")
        rows[index : index + len(_ROW_DAMAGE[damage](row))] = [row]
    recover(0)


def test_label_port_listed_in_another_order(label_run):
    """The baseline picks the port. The order of a later listing means nothing."""
    hmc = FakeHMC(fc_labels={"fcs0": "", "fcs1": "keep"})
    rows, _, recover = label_run(hmc)
    for row in rows:
        if row["tool"].startswith(f"{_PORTS} (FC-port labels, after"):
            row["data"].reverse()
    recover(0)


_PORT_PHASES = ("after set", "after absent port", "after remove", "after restore")
_GROUP_PHASES = (
    "after create",
    "after duplicate",
    "after rename",
    "before remove",
    "after group remove",
)


@pytest.mark.parametrize("original", ["", "prod A"])
@pytest.mark.parametrize("damage", ["port_label", "type", "vios"])
def test_label_readback_damage(label_run, original, damage):
    """A readback that does not show its step stops the arm, so the later rows are extra."""
    rows, _, recover = label_run(FakeHMC(fc_labels={"fcs0": original, "fcs1": "keep"}))
    prefix = f"{_PORTS} (FC-" if damage == "port_label" else f"{_GROUPS} (vFC"
    phases = tuple(f"{phase})" for phase in _PORT_PHASES + _GROUP_PHASES)
    reads = [
        row
        for row in rows
        if row["tool"].startswith(prefix) and row["tool"].endswith(phases)
    ]
    assert len(reads) == 8 + bool(original)
    for row in reads:
        saved = row["data"]
        for entry in range(len(saved)):
            changed = [dict(item) for item in saved]
            if damage == "port_label":
                changed[entry][damage] = "drift"
            else:
                del changed[entry][damage]
            row["data"] = changed
            recover(2)
        row["data"] = saved
    recover(0)


@pytest.mark.parametrize(
    ("at", "fault", "left"),
    [
        (1, "refused", False),
        (1, "ineffective", False),
        (1, "lost", True),
        (2, "refused", True),
        (2, "ineffective", True),
        (3, "refused", True),
        (3, "ineffective", True),
        (3, "lost", True),
        (4, "refused", True),
        (4, "ineffective", True),
        (4, "lost", False),
        (5, "refused", False),
        (5, "ineffective", False),
        (5, "lost", True),
        (6, "refused", True),
        (6, "ineffective", True),
        (7, "refused", True),
        (7, "ineffective", True),
        (7, "lost", True),
        (8, "refused", True),
        (8, "ineffective", True),
        (8, "lost", False),
    ],
)
def test_label_stop(label_run, at, fault, left):
    hmc = FakeHMC(fc_labels={"fcs0": "prod A", "fcs1": "keep"})
    _label_fault(hmc, at, fault)
    rows, saved, recover = label_run(hmc)
    grouped = at > 4
    assert saved[_CREATE_GROUP if grouped else _SET_LABEL]["result"] == "failed"
    assert (
        (f"{_REMOVE_GROUP} (remove)" in saved) == (_REMOVE_GROUP in saved) == (at == 8)
    )
    what = "hmcl-" if grouped else "fcs0"
    recover(1 if left else 2, VIOS, what)
    if not left:
        return
    phase = (*_PORT_PHASES, *_GROUP_PHASES[:3], _GROUP_PHASES[4])[at - 1]
    for title in (phase, "final"):
        data = saved[f"{_PORTS} (FC-port labels, {title})"]["data"]
        data[1]["port_label"] = "drift"
        recover(2, VIOS, what)
        data[1]["port_label"] = "keep"
    for index in _attempt_rows(rows, saved):
        row = rows.pop(index)
        recover(2, VIOS)
        rows.insert(index, row)
    for title in ("network round trip", "remaining round trips"):
        index = rows.index(saved[title])
        row = rows[index]
        for damaged in [damage(row) for damage in _ROW_DAMAGE.values()] + [
            [row | {"data": "other"}]
        ]:
            rows[index : index + 1] = damaged
            recover(2, VIOS, what)
            rows[index : index + len(damaged)] = [row]
    hmc.fc_labels["fcs0"] = "manual"
    recover(2, VIOS, "fcs0")
    hmc.fc_labels["fcs0"] = "prod A"
    hmc.groups = {PRE_EXISTING_GROUP}
    assert "STRANDED" not in recover(2, VIOS)


@pytest.mark.parametrize("fault, code", [(None, 0), ("refused", 1), ("rejected", 2)])
def test_label_port_with_an_approved_target(label_run, monkeypatch, fault, code):
    """The rows of the approved target check change no exit code."""
    import sys

    import test_live_network_target as approved

    monkeypatch.setattr(sys.modules[__name__], "_state", approved._approved_state)
    hmc = approved.ApprovedHMC(fc_labels={"fcs0": "prod A"})
    if fault:
        _label_fault(hmc, 3, fault)
    _, saved, recover = label_run(hmc)
    assert "hmc_get_console_info (approved target)" in saved
    recover(code)


def test_label_port_lost_removal_of_an_empty_original(label_run):
    """Nothing is left, but the arm did not prove the restoration."""
    hmc = FakeHMC()
    _label_fault(hmc, 3, "lost")
    _, _, recover = label_run(hmc)
    assert "STRANDED" not in recover(2, VIOS, "fcs0")


@pytest.mark.parametrize("at", range(1, 9))
def test_label_rejected_write(label_run, at):
    """A write the runner never sent holds, whatever the reads agree on."""
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, at, "rejected")
    _, _, recover = label_run(hmc)
    assert ("STRANDED" in recover(2, VIOS)) == (at not in (1, 5))


@pytest.mark.parametrize(
    "title", [f"{_SET_LABEL} (absent port)", f"{_CREATE_GROUP} (duplicate)"]
)
@pytest.mark.parametrize("data", [{}, "ToolError: refused", None])
def test_label_unproven_refusal(label_run, title, data):
    _, saved, recover = label_run(FakeHMC())
    probe = saved[title]
    assert probe["note"] == _PROBE_NOTE
    probe["data"] = data
    recover(2, VIOS)


@pytest.mark.parametrize(
    "title, old, new",
    [
        ("set_vios_fc_port_label (absent port)", "fcs9999", "fcs0"),
        ("set_vios_fc_port_label (absent port)", "-o s", "-o a"),
        ("set_vios_fc_port_label (absent port)", "port fcs9999 not found", "busy"),
        ("create_vios_vfc_group_label (duplicate)", "-o a", "-o s"),
        ("create_vios_vfc_group_label (duplicate)", " exists", " busy"),
        ("create_vios_vfc_group_label (duplicate)", "label hmcl-", "label other-"),
    ],
)
def test_label_refusal_of_another_command(label_run, title, old, new):
    _, saved, recover = label_run(FakeHMC())
    probe = saved[f"hmc_{title}"]
    assert old in probe["data"]
    probe["data"] = probe["data"].replace(old, new)
    recover(2, VIOS)


@pytest.mark.parametrize(
    "title",
    [
        f"{_CREATE_GROUP} (create)",
        f"{_UPDATE_GROUP} (rename)",
        f"{_REMOVE_GROUP} (remove)",
    ],
)
def test_label_group_false_refusal(label_run, title):
    """The probe's own note and text prove nothing about another write."""
    _, saved, recover = label_run(FakeHMC())
    probe = saved[f"{_CREATE_GROUP} (duplicate)"]
    saved[title].update(note=probe["note"], data=probe["data"])
    recover(2, VIOS)


def test_label_group_native_refusal(label_run):
    hmc = FakeHMC()
    create = hmc._hmc_create_vios_vfc_group_label

    def native(kwargs):
        status, data = create(kwargs)
        if status == "FAIL":
            prefix = data.message.partition(" failed with exit status ")[0]
            data = _device_refusal(
                f"{prefix} failed with exit status 1: HSCLC3A2 A VIOS group label with the "
                f"name {kwargs['label']} already exists on the managed system."
            )
        return status, data

    hmc._hmc_create_vios_vfc_group_label = native
    _, saved, recover = label_run(hmc)
    assert "HSCLC3A2" in saved[f"{_CREATE_GROUP} (duplicate)"]["data"]
    recover(0, "CLEAN")


def _at_label_read(monkeypatch, phase, change):
    """Run *change* just before the arm takes the readbacks of *phase*."""
    inventory = network._Arm.label_inventory

    async def changed(arm, boundary, label):
        if label == phase:
            change()
        return await inventory(arm, boundary, label)

    monkeypatch.setattr(network._Arm, "label_inventory", changed)


def _without_type(hmc):
    read = hmc._hmc_list_vios_vfc_group_labels
    hmc._hmc_list_vios_vfc_group_labels = lambda kwargs: (
        "PASS",
        [{k: v for k, v in row.items() if k != "type"} for row in read(kwargs)[1]],
    )


@pytest.mark.parametrize("phase", [None, *_GROUP_PHASES])
def test_label_group_type(label_run, monkeypatch, phase):
    """The record may omit its type from the start. It may not lose it later."""
    hmc = FakeHMC(groups=set())
    if phase:
        _at_label_read(monkeypatch, phase, lambda: _without_type(hmc))
    else:
        _without_type(hmc)
    _, saved, recover = label_run(hmc)
    if phase in (None, "after create", "after group remove"):
        recover(0, "CLEAN")
        return
    assert f"{_REMOVE_GROUP} (remove)" not in saved
    assert (_UPDATE_GROUP in saved) == (phase != "after duplicate")
    recover(1, VIOS, "hmcl-")


@pytest.mark.parametrize("fault", ["member", "foreign"])
def test_label_group_created_wrongly(label_run, monkeypatch, two_vios, fault):
    """The create took effect, but not as the arm asked, so the arm goes no further."""
    read = two_vios._hmc_list_vios_vfc_group_labels

    def listed(kwargs):
        status, rows = read(kwargs)
        for row in rows:
            if row["name"].startswith("hmcl-"):
                row["vios"] += ",vios-B/2"
        return status, rows

    if fault == "member":
        two_vios._hmc_list_vios_vfc_group_labels = listed
    else:
        _at_label_read(
            monkeypatch, "after create", lambda: two_vios.groups.add("other")
        )
    _, saved, recover = label_run(two_vios)
    assert f"{_CREATE_GROUP} (create)" in saved
    assert f"{_CREATE_GROUP} (duplicate)" not in saved
    recover(1, VIOS, "hmcl-")


@pytest.mark.parametrize("fault", ["changed", "failed", "vanished"])
def test_label_group_stop_before_removal(label_run, monkeypatch, fault):
    """The rename held, but the arm did not try to remove the group."""
    clean = label_run(FakeHMC())[1]
    hmc = FakeHMC()
    read = hmc._hmc_list_vios_vfc_group_labels
    replies = iter([("FAIL", "lost")])
    change = {
        "changed": lambda: hmc.groups.add("other"),
        "failed": lambda: setattr(
            hmc,
            "_hmc_list_vios_vfc_group_labels",
            lambda kwargs: next(replies, None) or read(kwargs),
        ),
        "vanished": lambda: hmc.groups.intersection_update({PRE_EXISTING_GROUP}),
    }[fault]
    _at_label_read(monkeypatch, "before remove", change)
    rows, saved, recover = label_run(hmc)
    assert saved[_UPDATE_GROUP]["note"] == "unmet: cleanup failed"
    assert _REMOVE_GROUP not in saved
    recover(1 if fault == "changed" else 2, VIOS)
    if fault != "changed":
        return
    for title in (f"{_REMOVE_GROUP} (remove)", _REMOVE_GROUP):
        last = "hmc_run_command (vSCSI adapters, label owners, before remove)"
        index = rows.index(saved[last if "(" in title else _UPDATE_GROUP]) + 1
        rows.insert(index, clean[title])
        recover(2, VIOS, "hmcl-")
        del rows[index]
    recover(1)


@pytest.mark.parametrize("passed", [True, False])
def test_label_group_extra_removal_after_refused_rename(label_run, passed):
    clean = label_run(FakeHMC())[1]
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, 7, "refused")
    rows, saved, recover = label_run(hmc)
    recover(1, "hmcl-")
    summary = dict(clean[_REMOVE_GROUP])
    if not passed:
        note = "unmet: group-removed, groups-equal-baseline, cleanup failed"
        summary.update(status="FAIL", result="failed", note=note)
    rows.insert(rows.index(saved[_UPDATE_GROUP]) + 1, summary)
    recover(2, "hmcl-")


@pytest.mark.parametrize("phase", ["after create", "final"])
def test_label_group_unreadable(label_run, monkeypatch, phase):
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, 7, "refused")
    read = hmc._hmc_list_vios_vfc_group_labels
    replies = iter([("FAIL", "lost")])

    def fail_once():
        hmc._hmc_list_vios_vfc_group_labels = lambda kwargs: (
            next(replies, None) or read(kwargs)
        )

    _at_label_read(monkeypatch, phase, fail_once)
    _, _, recover = label_run(hmc)
    out = recover(2, VIOS, "STRANDED", f"{phase} groups")
    assert "misplaced row" not in out


def test_label_port_group_change_after_failed_cleanup(label_run):
    _, clean, _ = label_run(FakeHMC())
    hmc = FakeHMC(absent_port_accepted=True)
    rows, saved, recover = label_run(hmc)
    recover(1, "fcs0")
    rows.insert(
        rows.index(saved[_SET_LABEL]) + 1,
        clean["hmc_create_vios_vfc_group_label (create)"],
    )
    hmc.groups.add("hmcl-independent")
    recover(2, "fcs0", "hmcl-independent")


@pytest.mark.parametrize("suffix", ["", "-r"])
@pytest.mark.parametrize("shown", ["after remove", "final", "current", "all"])
def test_label_port_own_group_after_failed_cleanup(
    label_run, monkeypatch, suffix, shown
):
    """The arm stops before its groups, so its own group cannot be there."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, 3, "refused")
    group = f"{_LABEL_NAME}{suffix}"
    inventory = network._Arm.label_inventory

    async def listed(arm, boundary, label):
        hmc.groups.discard(group)
        if label == shown or (shown == "all" and label in ("after remove", "final")):
            hmc.groups.add(group)
        return await inventory(arm, boundary, label)

    monkeypatch.setattr(network._Arm, "label_inventory", listed)
    _, _, recover = label_run(hmc)
    hmc.groups.discard(group)
    if shown in ("current", "all"):
        hmc.groups.add(group)
    recover(2, f"{VIOS!r}", "'fcs0'", f"'{group}'", "before it created a group")


def _lost_write(label_run, monkeypatch, at, reads):
    """A write that took effect without a reply, then label reads that fail."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, at, "lost")
    name = "_" + (_PORTS if at == 1 else _GROUPS)
    read = getattr(hmc, name)

    def fail():
        setattr(hmc, name, lambda args: ("FAIL", "lost"))

    if reads != "current":
        _at_label_read(monkeypatch, "final", fail)
    run = label_run(hmc)
    setattr(hmc, name, read)
    if reads != "final":
        fail()
    return run


_LEFT = {1: ("'fcs0'",), 5: (f"'{_LABEL_NAME}'", f"'{_LABEL_NAME}-r'")}


@pytest.mark.parametrize("reads", ["final", "current", "both"])
@pytest.mark.parametrize("at", _LEFT)
def test_label_names_after_lost_write(label_run, monkeypatch, at, reads):
    _, _, recover = _lost_write(label_run, monkeypatch, at, reads)
    out = recover(2, VIOS, *_LEFT[at])
    assert out.count("'fcs0'") == 1
    assert "fcs9999" not in out
    if at == 1:
        assert f"'{_LABEL_NAME}-r'" not in out


@pytest.mark.parametrize(
    "lost", ["baseline", "warning", "both", "call", "owner", "mapping"]
)
@pytest.mark.parametrize("at", _LEFT)
def test_label_names_survive_lost_rows(label_run, monkeypatch, at, lost):
    reads = "current" if lost == "both" else "both"
    rows, _, recover = _lost_write(label_run, monkeypatch, at, reads)
    call = f"{_SET_LABEL} (test label)" if at == 1 else f"{_CREATE_GROUP} (create)"
    baseline = f"{_PORTS} (FC-port labels, baseline)"
    titles = {
        "baseline": [baseline],
        "warning": ["network round trip"],
        "both": [baseline, "network round trip"],
        "call": [call],
        "owner": ["hmc_get_system"],
        "mapping": [network.network_mappings.BASELINE],
    }[lost]
    for title in titles:
        rows.remove(next(row for row in rows if row["tool"] == title))
    out = recover(2, "'fcs0'", *_LEFT[at])
    assert ("VIOS is not verified" in out) == (lost in ("owner", "mapping"))


def test_label_names_known_only_from_a_port_read(label_run, monkeypatch):
    """The group reads, the baseline ports and the warning are lost. Port reads hold N."""
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    _label_fault(hmc, 5, "lost")
    run = hmc._hmc_run_command

    def fail():
        setattr(hmc, "_" + _GROUPS, lambda args: ("FAIL", "lost"))
        hmc._hmc_run_command = lambda args: (
            ("FAIL", "lost") if args["cmd"].startswith("lslabelvios") else run(args)
        )

    _at_label_read(monkeypatch, "after create", fail)
    rows, saved, recover = label_run(hmc)
    fail()
    rows.remove(saved[f"{_PORTS} (FC-port labels, baseline)"])
    rows.remove(saved["network round trip"])
    out = recover(2, "'fcs0'", f"'{_LABEL_NAME}'", f"'{_LABEL_NAME}-r'")
    assert "fcs9999" not in out


@pytest.mark.parametrize("at", _LEFT)
def test_label_names_without_a_system(label_run, monkeypatch, at):
    """A file that lost its system name still names what the warning holds."""
    import asyncio

    import live_test_recovery as recovery
    from live_test.recovery import network as recovery_network

    rows, _, _ = _lost_write(label_run, monkeypatch, at, "both")
    document = {"config": {}, "artifacts": {}, "results": rows}
    inputs = recovery.network_inputs_from_document(document, [9])
    with pytest.raises(recovery.StateUnreadable) as caught:
        asyncio.run(recovery_network.check_network(None, inputs))
    assert all(name in str(caught.value) for name in ("'fcs0'", *_LEFT[at]))


def test_label_names_accepted_probe(label_run):
    """The probe's port is on no list, so only the rows say that it was written."""
    rows, saved, recover = label_run(FakeHMC(absent_port_accepted=True))
    recover(1, "'fcs0'", "'fcs9999'")
    rows.remove(saved[f"{_SET_LABEL} (absent port)"])
    recover(2, "'fcs0'", "'fcs9999'")


def test_label_names_nothing_after_a_skip(label_run, monkeypatch):
    """A run that wrote nothing claims no label, not even an older run's."""
    labels = {"fcs0": "hmcl-00000000", network.ABSENT_PORT: "spare"}
    hmc = FakeHMC(fc_labels=labels)
    _, _, recover = label_run(hmc)
    recover(0, "CLEAN")
    monkeypatch.setattr(hmc, "_" + _PORTS, lambda args: ("FAIL", None))
    out = recover(2, VIOS, "current ports")
    assert "fcs" not in out and "may have changed" not in out


_EARLIER = "hmcl-0000beef"


def _changed_by_st9(out):
    """What the line of names lists."""
    return re.search(
        r"Inspect 'vios-A' ((?:ports|vFC groups) \[[^;]*): ST9 may have changed them",
        out,
    )[1]


def _lose(rows, *titles, network_rows=True):
    """Drop every row with one of these titles and, if asked, ST9's network rows."""
    gone = _network_rows(rows) if network_rows else []
    assert set(titles) <= {row["tool"] for row in rows}
    rows[:] = [r for r in rows if r["tool"] not in titles and r not in gone]


@pytest.mark.parametrize("suffix", ["", "-r"])
def test_label_current_group_of_another_kind(label_run, monkeypatch, suffix):
    """Another kind of group took the run's name after ST9 ended."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(other_groups=("spare,msp",))
    _, _, recover = label_run(hmc)
    recover(0, "CLEAN")
    hmc.other_groups += (f"{_LABEL_NAME}{suffix},msp",)
    recover(2, VIOS, f"another kind holds '{_LABEL_NAME}'")


@pytest.mark.parametrize("last", ["test label", "after set", "after create"])
def test_label_names_of_a_run_cut_off(label_run, monkeypatch, last):
    """An interrupted run has no summary, final read or warning."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    hmc = FakeHMC(fc_labels={"fcs0": "prod A", "fcs1": _EARLIER})
    rows, _, recover = label_run(hmc)
    end = max(i for i, row in enumerate(rows) if row["tool"].endswith(f"{last})"))
    del rows[end + 1 :]
    names = _changed_by_st9(recover(2))
    groups = f" and vFC groups ['{_LABEL_NAME}', '{_LABEL_NAME}-r']"
    assert names == "ports ['fcs0']" + (groups if last == "after create" else "")


def test_label_names_the_written_port_after_another_is_added(label_run, monkeypatch):
    """The first write was refused, a new port is listed first, and the run was cut off."""
    hmc = FakeHMC(fc_labels={"fcs1": "prod A"})
    _label_fault(hmc, 1, "refused")

    def add():
        hmc.fc_labels = {"fcs0": "", **hmc.fc_labels}

    _at_label_read(monkeypatch, "after set", add)
    rows, _, recover = label_run(hmc)
    del rows[
        1 + max(i for i, r in enumerate(rows) if r["tool"].endswith("after set)")) :
    ]
    assert _changed_by_st9(recover(2)) == "ports ['fcs1']"


@pytest.mark.parametrize("readback", [True, False])
@pytest.mark.parametrize("at", _LEFT)
def test_label_names_without_the_rows_of_a_write(label_run, monkeypatch, at, readback):
    """Every row of the last kind of write is lost. A readback or the warning is left."""
    rows, _, recover = _lost_write(label_run, monkeypatch, at, "both")
    listed = _changed_by_st9(recover(2, "'fcs0'", *_LEFT[at]))
    writes = _LABEL_WRITES if at == 1 else _LABEL_WRITES[2:]
    phase = "after set" if at == 1 else "after create"
    gone = {r["tool"] for r in rows if r["tool"].startswith(writes)}
    if readback:
        gone.add("network round trip")
    else:
        gone |= {r["tool"] for r in rows if r["tool"].endswith(f"{phase})")}
    _lose(rows, *gone, network_rows=False)
    out = recover(2, "'fcs0'", *_LEFT[at])
    assert not readback or _changed_by_st9(out) == listed


@pytest.mark.parametrize("phase", ["after set", "after absent port"])
def test_label_names_from_any_port_read(label_run, monkeypatch, phase):
    """Only one port read is left to hold the run's label."""
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    _label_fault(hmc, 5, "lost")
    run = hmc._hmc_run_command

    def fail():
        setattr(hmc, "_" + _GROUPS, lambda args: ("FAIL", "lost"))
        hmc._hmc_run_command = lambda args: (
            ("FAIL", "lost") if args["cmd"].startswith("lslabelvios") else run(args)
        )

    _at_label_read(monkeypatch, "after create", fail)
    rows, _, recover = label_run(hmc)
    fail()
    listed = _changed_by_st9(recover(2))
    assert (
        listed == f"ports ['fcs0'] and vFC groups ['{_LABEL_NAME}', '{_LABEL_NAME}-r']"
    )
    other = {"after set", "after absent port"} - {phase}
    lost = f"{_PORTS} (FC-port labels, {other.pop()})"
    _lose(rows, "network round trip", lost)
    assert _changed_by_st9(recover(2)) == listed


@pytest.mark.parametrize("lost", ["", "network round trip", "network rows"])
@pytest.mark.parametrize("at", _LEFT)
def test_label_names_without_a_partition(label_run, monkeypatch, at, lost):
    """The network rows or the warning hold the label when no VIOS is verified."""
    import asyncio

    import live_test_recovery as recovery
    from live_test.recovery import network as recovery_network

    older = "0000000F-0000-4000-8000-00000000000F"
    name = f"{network.NAME_PREFIX}vlan3200-0000beef"
    monkeypatch.setitem(EXISTING, older, (3200, name))
    rows, _, _ = _lost_write(label_run, monkeypatch, at, "both")
    if lost:
        titles = [lost] if lost == "network round trip" else []
        _lose(rows, *titles, network_rows=not titles)
    document = {"config": {"system_name": SYSTEM}, "artifacts": {}, "results": rows}
    inputs = recovery.network_inputs_from_document(document, [9])
    with pytest.raises(recovery.StateUnreadable) as caught:
        asyncio.run(recovery_network.check_network(None, inputs))
    assert f"Inspect FC-port label '{_LABEL_NAME}'" in str(caught.value)
    assert (f"'{_LABEL_NAME}-r'" in str(caught.value)) == (at == 5)


@pytest.mark.parametrize("verified", [True, False])
def test_label_names_a_long_port_in_short(label_run, monkeypatch, verified):
    """A damaged port number cannot flood the report."""
    rows, saved, recover = _lost_write(label_run, monkeypatch, 1, "both")
    warning = saved["network round trip"]
    warning["data"] = warning["data"].replace("'fcs0'", f"'fcs{'1' * 100}'")
    _lose(rows, f"{_PORTS} (FC-port labels, baseline)")
    if not verified:
        _lose(rows, "hmc_get_system", network_rows=False)
    out = recover(2, "'fcs1111")
    assert "1" * 40 not in out


@pytest.mark.parametrize("group", [False, True])
def test_label_names_no_earlier_label_without_a_warning(label_run, monkeypatch, group):
    """The first write was refused, so the port still shows an earlier run's label."""
    labels = {"fcs0": _EARLIER, "fcs1": _EARLIER}
    hmc = FakeHMC(fc_labels=labels, groups={_EARLIER} if group else set())
    _label_fault(hmc, 1, "refused")
    rows, _, recover = label_run(hmc)
    assert _changed_by_st9(recover(2)) == "ports ['fcs0']"
    _lose(rows, "network round trip")
    assert _changed_by_st9(recover(2)) == "ports ['fcs0']"


@pytest.mark.parametrize("lost", ["row", "entry", "refused", "refused, no group"])
def test_label_names_no_earlier_label_without_a_baseline(label_run, monkeypatch, lost):
    """The baseline of the ports is lost. Other reads still show an earlier label."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    refused = lost.startswith("refused")
    labels = {"fcs0": _EARLIER if refused else "", "fcs1": _EARLIER}
    # Without the group, only the final port read shows that the label is older.
    groups = set() if lost.endswith("no group") else {_EARLIER}
    hmc = FakeHMC(fc_labels=labels, groups=groups)
    if refused:
        _label_fault(hmc, 1, "refused")
    rows, saved, recover = label_run(hmc)
    recover(2 if refused else 1)
    title = f"{_PORTS} (FC-port labels, baseline)"
    if lost == "entry":
        # The baseline then starts with the other port.
        del saved[title]["data"][0]
        _lose(rows)
    elif lost == "row":
        _lose(rows, title)
    else:
        _lose(rows, title, "network round trip")
    out = recover(2, "'fcs0'")
    names = _changed_by_st9(out)
    assert "'fcs1'" not in names and _EARLIER not in names
    assert (_LABEL_NAME in names) != refused


def test_label_names_nothing_after_a_skip_with_a_warning(label_run, monkeypatch):
    """Another change before the final read gives a run that wrote nothing a warning."""
    hmc = FakeHMC(fc_labels={"fcs0": "keep", network.ABSENT_PORT: "spare"})
    change = lambda: hmc.fc_labels.update(fcs0="other")  # noqa: E731
    _at_label_read(monkeypatch, "final", change)
    _, saved, recover = label_run(hmc)
    assert "vFC group labels" in saved["network round trip"]["data"]
    recover(1, "'fcs0'")
    monkeypatch.setattr(hmc, "_" + _PORTS, lambda args: ("FAIL", None))
    assert "may have changed" not in recover(2, "current ports")


def test_label_port_foreign_group_after_failed_cleanup(label_run):
    """Another group's change does not dispute the port that was left."""
    hmc = FakeHMC(fc_labels={"fcs0": "prod A"})
    _label_fault(hmc, 3, "refused")
    _, _, recover = label_run(hmc)
    hmc.groups.add("other")
    recover(1, "fcs0", "other")


def test_label_port_nested_warning_is_not_searched():
    """A repr of deep nesting raises, which would lose the recovery report."""
    from live_test.recovery import network_labels as recovery_labels

    data = []
    for _ in range(100_000):
        data = [data]
    assert recovery_labels._warned_name({"data": data}) is None


@pytest.mark.parametrize(
    "extra", ["step", "write", "read", "blank", "none", "no create"]
)
def test_label_port_rows_among_group_steps(label_run, extra):
    """A restored port is followed by the group steps alone."""
    hmc = FakeHMC()
    rows, saved, recover = label_run(hmc)
    start = rows.index(saved["hmc_create_vios_vfc_group_label (create)"])
    if extra == "none":
        del rows[start : rows.index(saved[f"{_PORTS} (FC-port labels, final)"])]
    elif extra == "no create":
        del rows[start]
    else:
        restore = {"tool": f"{_SET_LABEL} (restore)"}
        row = {
            "step": saved[f"{_REMOVE_LABEL} (remove)"],
            "write": saved[f"{_REMOVE_LABEL} (remove)"] | restore,
            "read": saved[f"{_PORTS} (FC-port labels, after remove)"]
            | {"tool": f"{_PORTS} (FC-port labels, after restore)"},
            "blank": {},
        }[extra]
        rows.insert(start + 1, row)
    hmc.groups.add("hmcl-independent")
    recover(2, "hmcl-independent")


def test_label_unexplained_warning(label_run):
    """A clean run has no warning."""
    hmc = FakeHMC(group_remove_fails=True)
    failed = label_run(hmc)[1]
    rows, saved, recover = label_run(FakeHMC())
    index = rows.index(saved[_GROUP_CHECK]) + 1
    rows[index:index] = [failed["network round trip"], failed["remaining round trips"]]
    recover(2)


@pytest.mark.parametrize("case", ["probe port", "tag"])
def test_label_port_impossible_start(label_run, case):
    """The arm would not have written over this baseline, or used this label."""
    hmc = FakeHMC()
    rows, saved, recover = label_run(hmc)
    if case == "probe port":
        hmc.fc_labels[network.ABSENT_PORT] = "spare"
        for row in rows:
            if row["tool"].startswith(f"{_PORTS} (FC-"):
                row["data"].append(
                    row["data"][0]
                    | {"port_name": network.ABSENT_PORT, "port_label": "spare"}
                )
    else:
        import json

        name = saved[f"{_PORTS} (FC-port labels, after set)"]["data"][0]["port_label"]
        start = rows.index(saved[f"{_PORTS} (FC-port labels, baseline)"])
        for row in rows[start:]:
            text = json.dumps(row["data"]).replace(name, "hmcl-00000000")
            row["data"] = json.loads(text)
    recover(2, VIOS)


@pytest.mark.parametrize(
    "phase", ["baseline", "after set", "after absent port", "after remove", "final"]
)
def test_label_port_occupied_name(label_run, monkeypatch, phase):
    """The arm stops when a group of another kind holds one of its names."""
    monkeypatch.setattr(network.secrets, "token_hex", lambda n: _LABEL_TAG)
    _, saved, recover = label_run(FakeHMC())
    names = saved[f"hmc_run_command (group names, {phase})"]["data"]
    names.insert(0, f"{_LABEL_NAME}-r,msp\n")
    recover(2, VIOS)


def test_label_port_stage_position(label_run):
    """Port steps follow the vFC adapter stage directly."""
    rows, saved, recover = label_run(FakeHMC())
    previous = rows[rows.index(saved[f"{_PORTS} (FC-port labels, baseline)"]) - 1]
    assert previous["tool"] == "hmc_add_vfc_adapter"
    previous["subtask"] = 2
    recover(2)


@pytest.mark.parametrize("accepted", [False, True])
def test_label_port_redacted_vios_name(label_run, monkeypatch, accepted):
    """The recorder takes a dotted VIOS name for a host name in failure text."""
    name = "vios.prod"
    hmc = FakeHMC(
        scsi=SCSI_TOWARD_LPAR.replace(VIOS, name), absent_port_accepted=accepted
    )
    hmc.fc[0]["lpar_name"] = name
    monkeypatch.setattr(sys.modules[__name__], "VIOS", name)
    _, saved, recover = label_run(hmc)
    row = "network round trip" if accepted else f"{_SET_LABEL} (absent port)"
    assert name not in saved[row]["data"]
    recover(1 if accepted else 0)


_SCSI_KIND, _FC_KIND = STORAGE
_SERVER = "vios-A,1,11,server,3,2"
_CLIENT = "acmesys9-lp3,3,2,client,1,11"


def _native_rows(*lines):
    names = network._SCSI_FIELDS.split(",")
    return [dict(zip(names, line.split(","), strict=True)) for line in lines]


@pytest.mark.parametrize(
    "lines",
    [
        (_SERVER, "vios-A,1,65535,server,7,4"),
        (_SERVER, "vios-A,65535,12,server,7,4"),
        (_SERVER, "vios-A,0,12,server,7,4"),
        (_SERVER, "vios-A,1,12,server,0,4"),
        (_SERVER, "vios-A,1,12,server,7,100000"),
        (_SERVER, "vios-A,1,any,server,7,4"),
        (_SERVER, "vios-A,1,12,server,,4"),
        (_SERVER, "vios-A,1,12,server,7,-4"),
        (_SERVER, "vios-A,1,12,server,7,\u0664"),
        (_SERVER, "vios-A,1,12,other,7,4"),
        (_SERVER, " ,1,12,server,7,4"),
        (_SERVER, "vios-B,1,12,server,7,4"),
        (_SERVER, "vios-A,1,11,server,7,4"),
        # Two servers name one client slot, unlisted or listed.
        (_SERVER, "vios-A,1,12,server,3,2"),
        (_SERVER, _CLIENT, "vios-B,2,12,server,3,2"),
        (_SERVER, "vios-A,1,12,server,3,2", "acmesys9-lp3,3,2,client,1,any"),
        (_SERVER, "vios-B,2,11,server,3,2", "acmesys9-lp3,3,2,client,any,any"),
        # Two clients name one server slot, listed or unlisted.
        (_SERVER, _CLIENT, "lp7,7,4,client,1,11"),
        (_CLIENT, "lp7,7,4,client,1,11"),
        # Two ends that disagree, and a server that names a server.
        (_SERVER, "acmesys9-lp3,3,2,client,1,12"),
        ("vios-A,1,11,server,2,12", "vios-B,2,12,server,1,11"),
    ],
)
def test_native_listing_rules(lines):
    rows = _native_rows(*lines)
    for order in (rows, rows[::-1]):
        with pytest.raises(network_native.BadListing, match=r"^row [123]\b"):
            network_native.checked(order)


@pytest.mark.parametrize("rows", [None, [None], [{}], "text"])
def test_native_listing_shape(rows):
    with pytest.raises(network_native.BadListing):
        network_native.checked(rows)


def _captured_scsi():
    """The captured vSCSI pairs, with the columns their commands left out."""
    from conftest import live_fixture

    rows = []
    for side, owner, kind, peer in (
        ("vios", "sys-R1-vios1,100", "server", "3"),
        ("lpar", "sys-R1-lp3,3", "client", "100"),
    ):
        text = live_fixture(f"cli-{side}-scsi-adapters-before-collision")["stdout"]
        for line in text.splitlines():
            slot, _, remote = line.split(",")
            rows += _native_rows(f"{owner},{slot},{kind},{peer},{remote}")
    return rows


def _captured_fc():
    from conftest import live_fixture

    from hmcpctl.ssh.io_inventory import _fc_record

    text = live_fixture("cli-vio-fc-default-v11r2")["stdout"]
    return [_fc_record(line) for line in text.splitlines()]


def _open_rows():
    return _native_rows(
        "vios-A,1,12,server,any,any",
        "vios-A,1,13,server,65535,65535",
        "vios-A,1,14,server,any,4",
        "vios-A,1,15,server,3,any",
        "lp7,7,4,client,1,12",
        "lp8,8,4,client,1,12",
        "acmesys9-lp3,3,9,client,1,15",
        "vios-A,1,65534,server,65534,0",
    )


@pytest.mark.parametrize("listing", [list, _captured_scsi, _captured_fc, _open_rows])
def test_native_rows_accepted(listing):
    rows = listing()
    assert network_native.checked(rows) == listing()
    assert network_native.checked(rows[::-1]) == listing()[::-1]


@pytest.fixture
def native_ssh(monkeypatch, mock_hmc):
    """Run ST9 with native listings, and *tools*, served by the registered tools."""
    from unittest.mock import AsyncMock

    from live_connection import offline_hmc_config

    real = runner.RunState.call

    async def run(hmc, fc, tools=()):
        async def ssh(_config, cmd, **_kwargs):
            if "--rsubtype fc" not in cmd:
                return hmc._hmc_run_command({"cmd": cmd})[1]
            return fc + "".join(map(_fc_text, hmc.shown(_FC_KIND)))

        for module in ("server_tools.command", "ssh.io_inventory"):
            monkeypatch.setattr(
                f"hmcpctl.{module}.run_hmc_command", getattr(hmc, "ssh", ssh)
            )
        monkeypatch.setattr(
            "hmcpctl.client.client_factory.build_config",
            lambda **kwargs: offline_hmc_config(verify_ssl=True),
        )
        monkeypatch.setattr(
            "hmcpctl.operations.virtualization.vnic.resolve_ssh_names",
            AsyncMock(return_value=(SYSTEM, None)),
        )
        if "adapter_type=client" in fc:
            hmc.pair(_FC_KIND, "31", "31", "C050760000000000 C050760000000001")
        state = _state(monkeypatch, hmc)
        scripted = runner.RunState.call

        async def call(self, client, tool, **kwargs):
            served = tool in tools and kwargs.get("adapter_type", STORAGE[0]) in STORAGE
            native = tool == "hmc_list_fc_ports" or "scsi" in kwargs.get("cmd", "")
            if not (served or native):
                return await scripted(self, client, tool, **kwargs)
            hmc.calls.append((tool, kwargs))
            return await real(self, client, tool, **kwargs)

        monkeypatch.setattr(runner.RunState, "call", call)
        async with runner.served_client() as client:
            await network.mutate_virtual_networking(client, state)
        return state

    return run


def _fc_text(row):
    return (
        ",".join(
            f'"{name}={value}"' if "," in value else f"{name}={value}"
            for name, value in row.items()
        )
        + "\n"
    )


def _fc_line(slot, partition, peer):
    return (
        f"lpar_name=vios-A,lpar_id=1,slot_num={slot},adapter_type=server,state=0,"
        f"is_required=0,remote_lpar_id={partition},remote_slot_num={peer}\n"
    )


_FC_PAIR = _fc_line(31, 3, 31) + (
    "lpar_name=acmesys9-lp3,lpar_id=3,slot_num=31,adapter_type=client,state=0,"
    "is_required=0,remote_lpar_id=1,remote_slot_num=31,"
    '"wwpns=c050760000000000,c050760000000001"\n'
)


def _mutations_after(hmc, tool):
    """The mutations that followed the last call to *tool*."""
    last = max(i for i, (name, _) in enumerate(hmc.calls) if name == tool)
    return [name for name, _ in hmc.calls[last:] if name in MUTATIONS]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", STORAGE)
@pytest.mark.parametrize(
    ("slot", "sound"),
    [("9", True), ("65534", True), ("65535", False), ("100000", False)]
    + [pytest.param("1" * 4301, False, id="4301-digits")],
)
@pytest.mark.parametrize("remote", [("3", "2"), ("7", "4"), ("any", "any")])
async def test_native_rows_over_ssh(native_ssh, kind, slot, sound, remote):
    chosen = remote[0] == "3"
    scsi, fc = SCSI_TOWARD_LPAR, _FC_PAIR
    if kind == _SCSI_KIND:
        client = f"acmesys9-lp3,3,2,client,1,{slot}\n" if chosen else scsi
        scsi = f"vios-A,1,{slot},server,{','.join(remote)}\n" + client
    else:
        fc = _fc_line(slot, *remote) + fc * (not chosen)
    hmc = FakeHMC(scsi=scsi)
    if chosen and kind == _SCSI_KIND:
        hmc.adapters[kind].clear()
        hmc.pair(kind, "2", slot)
    state = await native_ssh(hmc, fc)

    adds = {args["vios_slot"] for tool, args in hmc.calls if tool == ADD_TOOL[kind]}
    if sound:
        paired = 11 if kind == _SCSI_KIND else 31
        assert adds == {int(slot) if chosen else paired}
        assert "bad native" not in str(_manual(state))
        return
    assert not adds
    (stop,) = _manual(state)
    assert f"row 1: slot_num '{slot[:20]}'" in stop
    if kind == _SCSI_KIND:
        assert not hmc.mutations()
    else:
        assert _mutations_after(hmc, "hmc_list_fc_ports") == []


@pytest.mark.asyncio
async def test_native_port_pair_is_saved_whole(native_ssh):
    state = await native_ssh(FakeHMC(), _FC_PAIR)
    saved = next(
        row["data"] for row in state.results if "vFC adapters, baseline" in row["tool"]
    )
    assert saved[1]["wwpns"] == "c050760000000000,c050760000000001"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fc",
    [
        '"' + _FC_PAIR,
        _fc_line(31, 3, "31,slot_num=31"),
        "",
        _fc_line("x", 3, 31),
        _fc_line(31, 3, 31) + _fc_line(31, 7, 4),
    ],
    ids=["csv", "repeated-field", "blank", "malformed", "repeated-slot"],
)
async def test_native_reader_refusal(native_ssh, fc):
    hmc = FakeHMC()
    state = await native_ssh(hmc, fc)
    assert "Fibre Channel" in _manual(state)[0]
    assert _mutations_after(hmc, "hmc_list_fc_ports") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "vios-A,1,200000,server,7,4\n"])
async def test_native_bad_row_past_the_text_limit_is_saved(monkeypatch, bad):
    spare = "".join(f"vios-A,1,{n},server,any,any\n" for n in range(100, 200))
    hmc = FakeHMC(scsi=SCSI_TOWARD_LPAR + spare + bad)
    state = await _run(monkeypatch, hmc)
    saved = next(row["data"] for row in state.results if "serving VIOS" in row["tool"])
    if bad:
        assert "".join(saved) == hmc.scsi
        assert "row 103: slot_num" in _manual(state)[0]
    else:
        assert saved == hmc.scsi[:2000]


async def _run_with_bad_read(monkeypatch, bad):
    """A run whose *bad*-th vSCSI listing alone holds an unrelated repeated claim."""
    hmc = FakeHMC()
    answer = hmc._hmc_run_command
    reads = 0

    def reply(kwargs):
        nonlocal reads
        status, text = answer(kwargs)
        if "--rsubtype scsi" in kwargs["cmd"]:
            reads += 1
            if reads == bad:
                hmc.calls.append(("bad listing", {}))
                text += "lp7,7,4,client,2,9\nlp8,8,4,client,2,9\n"
        return status, text

    monkeypatch.setattr(hmc, "_hmc_run_command", reply)
    state = await _run(monkeypatch, hmc)
    return hmc, state, reads


@pytest.mark.asyncio
async def test_native_later_read(monkeypatch):
    _, clean, total = await _run_with_bad_read(monkeypatch, 0)
    assert not _manual(clean) and total > 5
    for bad in range(3, total + 1):
        hmc, state, _ = await _run_with_bad_read(monkeypatch, bad)
        following = _mutations_after(hmc, "bad listing")
        assert not [t for t in following if "adapter" in t or "network" in t]
        if bad == 5:  # The label baseline, which skips the label exercises.
            assert following == []
            assert "unverified label" in str([row["note"] for row in state.results])
        else:
            assert "FAIL" in {row["status"] for row in state.results}
