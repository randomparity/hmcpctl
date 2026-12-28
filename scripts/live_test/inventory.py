"""Read-only inventory scenarios for the live HMC test harness."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Any, cast

from fastmcp import Client

from hmcpctl.config import HMCConfig
from hmcpctl.documents.native_records import build_filter
from hmcpctl.resource_identity import is_uuid
from hmcpctl.tool_catalog import TOOL_SECURITY

from .results import entries, same_resource
from .results import resource as get_resource

if TYPE_CHECKING:
    from live_test.runner import RunState


ROUND2_CORE = "round2-core"
ROUND2_TASKS = (0, 1, 4, 8, 10, 12)
ROUND2_RESULT = f"test-results-{ROUND2_CORE}.json"


class ReadOnlyClient:
    """The served client, limited to read tools and one exact HMC listing command.

    A check that must not change the system calls through this, so a later edit of
    the shared code it runs cannot write to the HMC.
    """

    def __init__(self, client: Client, listing: str) -> None:
        self._client = client
        self._listing = listing

    async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
        listing = ("hmc_run_command", {"cmd": self._listing})
        if TOOL_SECURITY[tool].effect != "read" and (tool, arguments) != listing:
            raise PermissionError(f"a read-only check may not call {tool}")
        return await self._client.call_tool(tool, arguments)


def core_partition_uuid(entry: object, name: str) -> str | None:
    if not isinstance(entry, dict) or get_resource(entry).get("PartitionName") != name:
        return None
    identity = entry.get("UUID") or entry.get("uuid")
    return identity if isinstance(identity, str) and is_uuid(identity) else None


def core_partitions_match(
    listing: object,
    name: str,
    identity: str | None,
    scratch: str,
    *,
    scratch_present: bool,
) -> bool:
    """Confirm the original partition and expected scratch presence on one system."""
    if not identity:
        return False
    if not isinstance(listing, dict) or listing.get("unreadable_systems") != []:
        return False
    entries = listing.get("entries")
    if not isinstance(entries, list):
        return False
    matches = []
    scratch_count = 0
    for entry in entries:
        resource = entry.get("Resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict) or not isinstance(
            resource.get("PartitionName"), str
        ):
            return False
        if resource["PartitionName"] == scratch:
            scratch_count += 1
        if resource["PartitionName"] == name:
            matches.append(core_partition_uuid(entry, name))
    return (
        len(matches) == 1
        and same_resource(matches[0], identity)
        and scratch_count == int(scratch_present)
    )


async def _capture_lpar_properties(client: Client, state: RunState) -> None:
    from .arms.vmedia import record_partition  # The media arm imports this module.

    config = state.config
    artifacts = state.artifacts
    # 1. Basic LPAR info
    # A restored entry can be that of a partition on another system.
    artifacts.lp3_baseline.pop("lpars", None)
    st, data = await state.call(
        client,
        "hmc_get_lpar",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
    )
    state.record(0, "hmc_get_lpar (baseline)", st, data)
    found = None
    if st == "PASS" and isinstance(data, dict):
        found = (
            core_partition_uuid(data, config.lp3_name)
            if state.group == ROUND2_CORE
            else data.get("uuid") or data.get("UUID")
        )
        artifacts.lp3_baseline["lpars"] = data
    record_partition(state, found)

    if state.group != ROUND2_CORE:
        # 2. Composite summary
        st, data = await state.call(
            client,
            "hmc_lpar_summary",
            lpar_name_or_uuid=config.lp3_name,
            system_name_or_uuid=config.system_name,
        )
        state.record(0, "hmc_lpar_summary (baseline)", st, data)
        if st == "PASS":
            artifacts.lp3_baseline["summary"] = data

    # 3. Description
    st, data = await state.call(
        client,
        "hmc_get_lpar_description",
        system_name_or_uuid=config.system_name,
        lpar_name_or_uuid=config.lp3_name,
    )
    state.record(0, "hmc_get_lpar_description (baseline)", st, data)
    if st == "PASS" and (state.group != ROUND2_CORE or isinstance(data, str)):
        # Store the plain string value, not the raw result dict, so ST10/ST15
        # restore guards don't have to unwrap a nested dict at restore time.
        desc_val = data
        if isinstance(desc_val, dict):
            desc_val = desc_val.get("description") or desc_val.get("value") or ""
        # The CLI read ends in a line terminator that is not part of the value;
        # kept, it makes the restore refuse the description as non-printable.
        text = str(desc_val) if desc_val else ""
        artifacts.lp3_baseline["description"] = text.removesuffix("\n").removesuffix(
            "\r"
        )

    if state.group != ROUND2_CORE:
        # 4. MSP flag
        st, data = await state.call(
            client,
            "hmc_get_lpar_msp",
            system_name_or_uuid=config.system_name,
            lpar_name_or_uuid=config.lp3_name,
        )
        state.record(0, "hmc_get_lpar_msp (baseline)", st, data)
        if st == "PASS":
            artifacts.lp3_baseline["msp"] = data

    # 5. Proc compat
    st, data = await state.call(
        client,
        "hmc_get_lpar_proc_compat",
        system_name_or_uuid=config.system_name,
        lpar_name_or_uuid=config.lp3_name,
    )
    state.record(0, "hmc_get_lpar_proc_compat (baseline)", st, data)
    if st == "PASS":
        artifacts.lp3_baseline["proc_compat"] = data


async def _capture_adapter_topology(client: Client, state: RunState) -> None:
    config = state.config
    artifacts = state.artifacts
    # 6. CNA adapters — capture PVID and vswitch ID for ST14
    st, data = await state.call(
        client,
        "hmc_list_adapters",
        lpar_name_or_uuid=config.lp3_name,
        adapter_type="ClientNetworkAdapter",
        system_name_or_uuid=config.system_name,
    )
    state.record(0, "hmc_list_adapters CNA (baseline)", st, data)
    if st == "PASS":
        artifacts.lp3_baseline["cna_adapters"] = data
        _capture_cna_identifiers(data, artifacts.lp3_baseline)

    # 7. vSCSI adapters — baseline topology
    st, data = await state.call(
        client,
        "hmc_list_adapters",
        lpar_name_or_uuid=config.lp3_name,
        adapter_type="VirtualSCSIClientAdapter",
        system_name_or_uuid=config.system_name,
    )
    state.record(0, "hmc_list_adapters vSCSI (baseline)", st, data)
    if st == "PASS":
        artifacts.lp3_baseline["vscsi_adapters"] = data


def _capture_cna_identifiers(data: object, baseline: dict[str, object]) -> None:
    """Store the first CNA's PVID and virtual-switch identity, when present."""
    for entry in entries(data):
        resource = get_resource(entry)
        pvid = resource.get("PortVLANID") or resource.get("port_vlan_id")
        if pvid:
            baseline["pvid"] = int(cast(str | int, pvid))
            baseline["vswitch_id"] = int(
                cast(
                    str | int,
                    resource.get("VirtualSwitchID")
                    or resource.get("virtual_switch_id")
                    or 0,
                )
            )
            return


async def _capture_vios_identity(client: Client, state: RunState) -> None:
    from .arms.vmedia import record_vios  # The media arm imports this module.

    # 8. VIOS — capture UUID and numeric PartitionID scoped to our managed system
    st, data = await state.call(
        client, "hmc_list_vios", system_name_or_uuid=state.config.system_name
    )
    why = await record_vios(client, state, st, data)
    state.record(0, "hmc_list_vios (baseline)", st, data, why or "")


async def _capture_lpar_cli_dump(client: Client, state: RunState) -> None:
    config = state.config
    artifacts = state.artifacts
    # 9. Full CLI dump
    st, data = await state.call(
        client,
        "hmc_run_command",
        cmd=f"lssyscfg -r lpar -m {shlex.quote(config.system_name)}"
        f" --filter {shlex.quote(build_filter([('lpar_names', config.lp3_name)]))}",
    )
    state.record(0, "hmc_run_command lssyscfg (baseline)", st, data)
    if st == "PASS":
        artifacts.lp3_baseline["lssyscfg"] = data


async def read_sync_state(
    client: Client, state: RunState, subtask: int
) -> tuple[str, str] | None:
    """Read the test partition's ``sync_curr_profile`` value and partition state.

    Returns ``None`` when the read fails or does not print exactly two fields.
    """
    config = state.config
    st, data = await state.call(
        client,
        "hmc_run_command",
        cmd=f"lssyscfg -r lpar -m {shlex.quote(config.system_name)}"
        f" --filter {shlex.quote(build_filter([('lpar_names', config.lp3_name)]))}"
        " -F sync_curr_profile,state",
    )
    state.record(subtask, "hmc_run_command lssyscfg sync_curr_profile", st, data)
    if st != "PASS" or not isinstance(data, str):
        return None
    parts = data.strip().split(",")
    if len(parts) != 2:
        return None
    return parts[0], parts[1]


async def _capture_sync_state(client: Client, state: RunState) -> None:
    # 10. Profile-sync setting and partition state, restored by ST10 (ADR 0201)
    sync_state = await read_sync_state(client, state, 0)
    if sync_state is not None:
        baseline = state.artifacts.lp3_baseline
        baseline["sync_curr_profile"], baseline["state"] = sync_state


def _print_baseline_summary(state: RunState) -> None:
    artifacts = state.artifacts
    print(f"  lp3 UUID: {artifacts.lp3_uuid}")
    print(
        f"  VIOS UUID: {artifacts.vios_uuid}  PartitionID: {artifacts.vios_partition_id}"
    )
    print(f"  lp3 PVID: {artifacts.lp3_baseline.get('pvid')}")
    print(f"  Baseline keys: {list(artifacts.lp3_baseline.keys())}")


def _storage_entry(entry: Any) -> Any:
    """Keep identity fields without copying unrelated partition or system details."""
    from live_test.network_rest import _OWNER_FIELDS

    resource = entry.get("Resource") if isinstance(entry, dict) else None
    if not isinstance(resource, dict):
        return entry
    keep = _OWNER_FIELDS | {"@attrs", "ManagedSystem"}
    return entry | {
        "Resource": {key: value for key, value in resource.items() if key in keep}
    }


async def _capture_storage_targets(client: Client, state: RunState) -> None:
    """Only successful scoped reads supply proof. Leave ST42 history's row set unchanged."""
    baseline = state.artifacts.lp3_baseline
    baseline.update(storage_groups=[], storage_system=None, storage_lpars=None)
    state.artifacts.system_uuid = None
    system = state.config.system_name
    status, managed = await state.call(
        client, "hmc_get_system", system_name_or_uuid=system
    )
    if status == "PASS" and isinstance(managed, dict):
        baseline["storage_system"] = _storage_entry(managed)
        state.artifacts.system_uuid = managed.get("UUID")
    status, listing = await state.call(
        client, "hmc_list_lpars", system_name_or_uuid=system
    )
    if (
        status == "PASS"
        and isinstance(listing, dict)
        and isinstance(listing.get("entries"), list)
    ):
        baseline["storage_lpars"] = listing | {
            "entries": [_storage_entry(row) for row in listing["entries"]]
        }


async def capture_lpar_baseline(client: Client, state: RunState) -> None:
    from live_test.arms.storage_lifecycle import ROUTES

    print("\n=== ST0: Capture baseline LPAR ===")
    if state.group in ROUTES:
        await _capture_storage_targets(client, state)
    await _capture_lpar_properties(client, state)
    if state.group != ROUND2_CORE:
        await _capture_adapter_topology(client, state)
    await _capture_vios_identity(client, state)
    if state.group != ROUND2_CORE:
        await _capture_lpar_cli_dump(client, state)
        await _capture_sync_state(client, state)
    if state.group in {"round2", ROUND2_CORE}:
        from live_test import baseline

        captured = state.artifacts.lp3_baseline
        vios_id = state.artifacts.vios_partition_id
        compatibility = captured.get("proc_compat")
        if state.group == ROUND2_CORE and (
            not state.artifacts.lp3_uuid
            or not isinstance(compatibility, dict)
            or not compatibility.get("profile")
            or not compatibility.get("profile_mode")
            or not isinstance(captured.get("description"), str)
        ):
            state.record(
                0,
                "round2 baseline",
                "FAIL",
                "Missing partition identity, description or compatibility. Check ST0.",
            )
            return
        if (
            type(vios_id) is not int
            or vios_id <= 0
            or not isinstance(captured.get("description"), str)
            or not isinstance(captured.get("proc_compat"), dict)
            or any(
                row["status"] == "FAIL" for row in state.results if row["subtask"] == 0
            )
        ):
            raise ValueError("round2 baseline incomplete; refusing mutations")
        captured["round2_snapshot"] = await baseline.capture(
            state.hmc_config or HMCConfig(), state.config.system_name, [vios_id]
        )
    _print_baseline_summary(state)
