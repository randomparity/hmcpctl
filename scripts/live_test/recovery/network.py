"""Independent network baseline and residue witnesses."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Any

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.errors import HMCError
from live_test import network_mappings, network_native, network_rest
from live_test.arms import network
from live_test.observation import CallFailure
from live_test.results import field

from . import network_labels
from .common import Finding, StateUnreadable


@dataclass(frozen=True)
class NetworkInputs:
    """Private results and baselines for the network arm (ST9)."""

    system_name: str
    lpar_name: str
    #: The run's test VLAN, when its VLAN round trip reached the create.
    vlan: int | None
    #: Adapter type -> its baseline listing on the test partition.
    adapters: dict[str, Any]
    history: tuple
    stages: dict[str, dict]
    mapping_reads: tuple[dict, ...] = ()
    rest_reads: tuple[dict, ...] = ()
    #: The rows that hold, or name, one of the run's native slot listings.
    native_reads: tuple[dict, ...] = ()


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


_READS = "baseline|after add|after delete|final"
_LABEL_READS = (
    "baseline|before remove|final|after "
    "(?:set|absent port|remove|restore|create|duplicate|rename|group remove)"
)
#: The titles ST9 records its native listings under.
_NATIVE_TITLES = {
    network_rest.SCSI: re.compile(
        r"hmc_run_command \(vSCSI adapters, "
        rf"(?:serving VIOS|{_READS}|label owners, (?:{_LABEL_READS}))\)"
    ),
    network_rest.FC: re.compile(rf"hmc_list_fc_ports \(vFC adapters, (?:{_READS})\)"),
}
#: One line of a native vSCSI listing, whatever its numbers hold.
_SCSI_LINE = re.compile(
    r"^[^,\n]*,[^,\n]*,[^,\n]*,(?:client|server),[^,\n]*,[^,\n]*$", re.MULTILINE
)
#: RunState.record cuts text at this length.
_TEXT_LIMIT = 2000


def _native_kind(row: dict) -> str | None:
    """The adapter type a native row lists, or None when its label is malformed."""
    title = row.get("tool")
    if type(row.get("subtask")) is not int or row["subtask"] != network.SUBTASK:
        return None
    for kind, titles in _NATIVE_TITLES.items():
        if isinstance(title, str) and titles.fullmatch(title):
            return kind
    return None


def _holds_native_rows(data: Any) -> bool:
    return any(
        "remote_slot_num" in item
        if isinstance(item, dict)
        else isinstance(item, str) and _SCSI_LINE.search(item) is not None
        for item in (data if isinstance(data, list) else [data])
    )


def _native_observation(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    title = str(row.get("tool"))
    if "(vSCSI adapter" in title or "(vFC adapter" in title:
        return True
    subtask = row.get("subtask")
    if type(subtask) is int and subtask != network.SUBTASK:
        return False
    # A title that lost its bracket still names the listing.
    named = ("hmc_list_fc_ports", "vSCSI adapter", "vFC adapter")
    return any(name in title for name in named) or _holds_native_rows(row.get("data"))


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
    history = tuple(rows)
    stages = network_labels.stages(history)
    evidence = stages or any(
        isinstance(row, dict)
        and isinstance(name := row.get("tool"), str)
        and (
            name.startswith(("network round trip", "network baseline compare ("))
            or name.partition(" ")[0].endswith(("_fc_port_label", "_vfc_group_label"))
        )
        for row in rows
    )
    mapping_reads = tuple(
        row
        for row in rows
        if isinstance(row, dict)
        and row.get("tool") in (network_mappings.BASELINE, network_mappings.AFTER)
    )
    rest_reads = tuple(row for row in rows if _rest_observation(row))
    native_reads = tuple(row for row in rows if _native_observation(row))
    evidence = evidence or native_reads
    if (
        network.SUBTASK not in subtasks
        or not isinstance(config, dict)
        or not isinstance(artifacts, dict)
        or ((rest_reads or evidence) and not _named_scope(config))
    ):
        if mapping_reads or rest_reads or evidence:
            return NetworkInputs(
                "",
                "",
                None,
                {},
                history,
                stages,
                mapping_reads=mapping_reads,
                rest_reads=rest_reads,
                native_reads=native_reads,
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
    vlan = artifacts.get("test_vlan_id") if created else None
    if not (mapping_reads or rest_reads or adapters or evidence or vlan is not None):
        return None
    return NetworkInputs(
        str(config.get("system_name")),
        str(config.get("lp3_name")),
        vlan if isinstance(vlan, int) else None,
        adapters,
        history,
        stages,
        mapping_reads,
        rest_reads,
        native_reads,
    )


async def check_network(call, inputs: NetworkInputs) -> list[Finding]:
    """A network on the test VLAN, adapters and labels off ST9's baselines."""
    if not inputs.system_name:
        kind = "mapping" if inputs.mapping_reads else "REST"
        if not (inputs.mapping_reads or inputs.rest_reads):
            kind = "label" if inputs.stages or not inputs.native_reads else "native"
        problems = [f"Invalid ST9 {kind} result envelope", *_saved_native(inputs)]
        network_labels.unverified(inputs, problems)
        raise StateUnreadable("; ".join(problems))
    listing = _scsi_listing(inputs.system_name)
    scsi_replies: list[tuple[str, Any]] = []

    async def keep_scsi_reply(tool, **arguments):
        reply = await call(tool, **arguments)
        if arguments.get("cmd") == listing:
            scsi_replies.append(reply)
        return reply

    unreadable: list[str] = []
    try:
        findings = await _network_inventory(call, inputs)
    except StateUnreadable as error:
        # A failed network check must not hide independent storage drift.
        findings = error.findings
        unreadable.append(str(error))
    owners = await _compare_adapters(call, inputs, findings, unreadable)
    saved = [_recorded_mapping(row) for row in inputs.mapping_reads]
    if saved and inputs.mapping_reads[0]["tool"] != network_mappings.BASELINE:
        saved[0] = None
    mapping = None
    try:
        mapping = await _check_mappings(saved, findings, unreadable)
    except StateUnreadable as error:
        unreadable.append(str(error))
    await network_labels.check(
        keep_scsi_reply,
        inputs,
        owners,
        mapping,
        mappings=saved,
        findings=findings,
        unreadable=unreadable,
    )
    await _check_native(call, inputs, unreadable, scsi_replies)
    if unreadable:
        raise StateUnreadable("; ".join(unreadable), findings)
    return findings


def _scsi_listing(system: str) -> str:
    return (
        "lshwres -r virtualio --rsubtype scsi --level lpar "
        f"-m {shlex.quote(system)} -F {network._SCSI_FIELDS}"
    )


def _listing_read(
    kind: str, status: object, data: object, added: tuple[str, str] | None = None
) -> bool:
    """Whether a native listing was read. Raises BadListing when it is bad."""
    if status == "FAIL" and isinstance(data, str):
        if network_native.refused(data):
            raise network_native.BadListing(repr(data[-80:]))
        if _holds_native_rows(data):
            raise network_native.BadListing("a failed read that holds rows")
        return False
    if status != "PASS":
        raise network_native.BadListing(f"unusable status {str(status)[:20]!r}")
    if kind == network_rest.SCSI:
        text = _joined(data) if isinstance(data, list) else data
        data = (
            network._csv_rows(text, network._SCSI_FIELDS)
            if isinstance(text, str)
            else None
        )
    network_native.checked(data, added)
    return True


def _joined(lines: list) -> str | None:
    return "".join(lines) if all(isinstance(line, str) for line in lines) else None


def _after_add(row: dict) -> bool:
    return str(row.get("tool")).endswith(", after add)")


def _added(inputs: NetworkInputs, kind: str | None) -> tuple[str, str] | None:
    """The partition and slot of the adapter that ST9's saved creation reply names."""
    for row in inputs.rest_reads:
        if row["tool"].endswith("(paired)") and _ADDS.get(row["tool"]) == kind:
            fields = field(row.get("data"), "Resource") or row.get("data")
            slot = network._client_number(field(fields, "VirtualSlotNumber"))
            return inputs.lpar_name, slot or ""
    return None


def _saved_native(inputs: NetworkInputs, *fresh: str) -> list[str]:
    """What is wrong with each saved native row, by the check the arm makes."""
    whole = [
        text
        for row in inputs.native_reads
        if _native_kind(row) == network_rest.SCSI
        and isinstance(row.get("data"), list)
        and not _after_add(row)
        if (text := _joined(row["data"])) is not None
    ]
    whole.extend(fresh)
    problems = []
    for row in inputs.native_reads:
        kind, status, data = _native_kind(row), row.get("status"), row.get("data")
        try:
            if kind is None:
                raise network_native.BadListing("malformed tool label or subtask")
            if (
                kind == network_rest.SCSI
                and status == "PASS"
                and isinstance(data, str)
                and len(data) >= _TEXT_LIMIT
            ):
                # The arm saves the listing after an add whole. No other copy shows it.
                copies = [] if _after_add(row) else whole
                data = next((text for text in copies if text.startswith(data)), None)
                if data is None:
                    raise network_native.BadListing(
                        "cut by the recorder, no matching whole copy"
                    )
            own = _added(inputs, kind) if _after_add(row) else None
            _listing_read(kind, status, data, own)
        except network_native.BadListing as error:
            number = inputs.history.index(row) + 1
            title = str(row.get("tool"))[:80]
            problems.append(f"Inspect saved result {number} {title!r}: {error}")
    return problems


def _never_listed(inputs: NetworkInputs, kind: str) -> bool:
    """ST9 could not list this kind either, and REST covers the partition's own."""
    # A read after an add follows a baseline read that passed, so it adds nothing.
    statuses = [
        row.get("status")
        for row in inputs.native_reads
        if _native_kind(row) == kind and not _after_add(row)
    ]
    return bool(statuses) and set(statuses) == {"FAIL"} and kind in inputs.adapters


async def _check_native(
    call,
    inputs: NetworkInputs,
    unreadable: list[str],
    scsi_replies: list[tuple[str, Any]],
) -> None:
    """Check every saved native row and one fresh listing of each kind."""
    if not inputs.native_reads:
        return
    system = inputs.system_name
    if not network_labels._selector(system):
        unreadable.extend(_saved_native(inputs))
        unreadable.append("Cannot list native adapters: unusable system name")
        return
    if not scsi_replies:
        scsi_replies = [await call("hmc_run_command", cmd=_scsi_listing(system))]
    status, text = scsi_replies[-1]
    whole = [text] if status == "PASS" and isinstance(text, str) else []
    unreadable.extend(_saved_native(inputs, *whole))
    replies = {
        network_rest.SCSI: ("fresh vSCSI listing", scsi_replies[-1]),
        network_rest.FC: (
            "fresh vFC listing",
            await call("hmc_list_fc_ports", system_name_or_uuid=system),
        ),
    }
    unavailable = []
    for kind, (name, (status, data)) in replies.items():
        if status == "FAIL":
            data = data.message if isinstance(data, CallFailure) else str(data)
        try:
            if not _listing_read(kind, status, data):
                unavailable.append((kind, name))
        except network_native.BadListing as error:
            unreadable.append(
                f"Inspect the native adapter slots on the HMC: {name}: {error}"
            )
    for kind, name in unavailable:
        if unreadable or not _never_listed(inputs, kind):
            unreadable.append(f"Could not read the {name}")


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
) -> network_rest.Owners | None:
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
        return None
    try:
        owners = await _rest_owners(call, inputs)
    except ValueError:
        unreadable.append("Could not verify paired REST ownership")
        return None
    _check_saved_adapters(inputs, owners[0], unreadable)
    for kind in paired:
        try:
            await _compare_adapter(call, inputs, kind, findings, owners=owners)
        except ValueError:
            unreadable.append(f"Could not verify {kind} REST ownership")
    return owners[1]


async def _network_inventory(call, inputs: NetworkInputs) -> list[Finding]:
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


async def _check_mappings(
    saved: list[dict | None], found: list[Finding], unreadable: list[str]
) -> dict | None:
    if not saved:
        return None
    before = saved[0]
    if before is None:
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
        unreadable.append("ST9 mapping observation failed")
    return current
