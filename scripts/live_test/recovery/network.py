"""Independent network baseline and residue witnesses."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
from typing import Any

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.errors import HMCError
from live_test import (
    network_mappings,
    network_native,
    network_pairing,
    network_rest,
    network_target,
)
from live_test.arms import network
from live_test.observation import CallFailure
from live_test.results import field

from . import network_labels
from .common import Finding, StateUnreadable, recorded_calls, saved_name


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
    #: The Ethernet-only group ran, so rows of the other steps are not missing.
    core: bool = False
    #: Why this file does not show what an Ethernet-only run did.
    problems: tuple[str, ...] = ()
    #: The approved system's UUID; empty for a run without a target.
    system_uuid: str = ""
    #: Why the file of a run with a target does not say which system that was.
    lost_system: str = ""
    #: What the file lost that every read needs; set when the names are empty.
    lost: str = ""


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
#: What a REST and a native title call each moment that ST9 reads both listings at.
#: Recovery files its own two reads under "now".
_MOMENTS = {
    "at the baseline": ("baseline", "baseline"),
    "after the add": ("after add", "after add"),
    "after the delete": ("after verified fixture delete", "after delete"),
    "at the end": ("final", "final"),
    "now": ("now", "now"),
}
_REST_TITLE = "hmc_list_adapters ({}, {})"
_NATIVE_TITLE = {
    network_rest.SCSI: "hmc_run_command (vSCSI adapters, {})",
    network_rest.FC: "hmc_list_fc_ports (vFC adapters, {})",
}
#: ST9 makes these REST reads only after it tried to add an adapter.
_AFTER_ADDS = ("after slot collision", "after add", "after verified fixture delete")
#: Each checked listing and creation reply by its title.
Read = dict[str, Any]
Owners = tuple[network_rest.Owners, network_rest.Owners]  # saved, current


class _Part(list):
    """The whole rows that a cut listing still holds."""


def _pairs(kind: str) -> dict[str, tuple[str, str]]:
    """The REST and the native title of each moment."""
    return {
        moment: (_REST_TITLE.format(kind, rest), _NATIVE_TITLE[kind].format(native))
        for moment, (rest, native) in _MOMENTS.items()
    }


def _paired_add(kind: str) -> str:
    return next(
        title
        for title, added in _ADDS.items()
        if added == kind and title.endswith("(paired)")
    )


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


def _adapter_baselines(rows: list[Any]) -> dict[str, Any]:
    return {
        kind: data
        for kind in network.ROUND_TRIP_ADAPTER_TYPES
        if (data := _baseline_row(rows, f"hmc_list_adapters ({kind}, baseline)"))
        is not None
    }


def _lost_names(document: dict) -> list[str]:
    """What the file lost of the names that every read needs."""
    if not isinstance(document.get("config"), dict):
        return ["config"]
    names = {key: saved_name(document, key) for key in ("system_name", "lp3_name")}
    return [f"config.{k}" for k, v in names.items() if not v or v != v.strip()]


#: A write of the VLAN round trip: ST9 saves the test VLAN and its create row first.
_NETWORK_WRITES = frozenset(
    {
        "hmc_create_virtual_network",
        "hmc_delete_virtual_network",
        "hmc_add_network_adapter",
    }
)
_NO_BASELINE = "ST9 wrote without a saved client-adapter baseline"
_CREATE_ROW = "hmc_create_virtual_network (create)"
#: How the manual recoveries that ST9 can ask for before its first write end.
_EARLY_MANUAL = ("before any mutation)", "ST9 took no slot from it)")


def _stopped(rows: list[dict]) -> bool:
    """Whether a row of subtask 9 shows that the arm never created its network."""

    def stop(row: dict) -> bool:
        tool, status = row.get("tool"), row.get("status")
        if status == "SKIP":
            # A partition without one serving VIOS gets the same title, and goes on.
            return tool == "network preconditions" and (
                "Not Activated row" in str(row.get("note"))
            )
        return status == "FAIL" and (
            tool in (_SYSTEM, _CLIENT, "network target")
            or (
                tool == "network round trip"
                and str(row.get("data")).endswith(_EARLY_MANUAL)
            )
        )

    if any(
        (row.get("tool"), row.get("status")) == ("hmc_create_virtual_network", "SKIP")
        for row in rows
    ):
        return True  # The other steps follow, with reads titled "after".
    late = any(re.search(r"[( ]after ", str(row.get("tool"))) for row in rows)
    return not late and any(map(stop, rows))


def _lost_rows(run: Any, rows: list, target: bool) -> list[str]:
    """Why a finished file of the full group does not show what ST9 did."""
    if field(run, "group") != network.GROUP or field(run, "partial") is not False:
        return []
    own = [r for r in rows if field(r, "subtask") == network.SUBTASK]
    titles = [row.get("tool") for row in own]
    if not own:
        lost = "The file lost every row of subtask 9"
    elif (
        # ST9 registers this comparison just before the create.
        (target or "network baseline compare (networks)" in titles)
        and not _stopped(own)
        and _CREATE_ROW not in titles
    ):
        lost = "The file shows no network create, nor why ST9 stopped before it"
    else:
        return []
    return [f"{lost}, so what it left was not fully checked: check by hand"]


_ETHERNET_BASELINE = f"hmc_list_adapters ({network._ETHERNET}, baseline)"
#: The rows an Ethernet-only run can record. Subtask 2 only reads.
_CORE_STEPS = {
    network.INVENTORY_SUBTASK: re.compile(
        r"hmc_(?:list|get)_.*|hmc_run_command \(.*|network target"
    ),
    network.SUBTASK: re.compile(
        r"hmc_(?:get_(?:console_info|system|lpar)|list_(?:virtual_networks|lpars|vios"
        r"|virtual_switches)|(?:create|delete)_virtual_network|add_network_adapter"
        r"|delete_adapter)(?: \((?!.*(?:duplicate|owners|unknown)).*\))?"
        r"|hmc_run_command \((?:test partition|partition state, .*)\)"
        rf"|hmc_list_adapters \({network._ETHERNET}, .*\)"
        r"|network (?:target|preconditions|round trip|partition \(.*\))"
        rf"|network baseline compare \((?:networks|.* {network._ETHERNET})\)"
        r"|remaining round trips"
    ),
}
_CORE_WRITES = (
    "hmc_create_virtual_network (",
    "hmc_delete_virtual_network (",
    "hmc_add_network_adapter",
    "hmc_delete_adapter",
)


def _core_route(run: Any, subtasks: list[int]) -> bool:
    """Whether this is an Ethernet-only run's file, also when it names no such group."""
    if not isinstance(run, dict) or run.get("group") == network.GROUP:
        return False
    alone = sorted(subtasks) == [*network.CORE_TASKS]
    return alone or run.get("group") == network.CORE_GROUP


def _core_problems(run: dict, subtasks: list[int], rows: list, wrote: bool):
    """What the run block and the rows of an Ethernet-only file do not show."""
    if (run.get("group"), sorted(subtasks)) != (
        network.CORE_GROUP,
        [*network.CORE_TASKS],
    ):
        yield "The saved group and subtasks do not belong together"
    seen = [field(row, "subtask") for row in rows]
    if run.get("partial") is False and any(n not in seen for n in network.CORE_TASKS):
        yield "A finished run has no rows of both subtasks"
    for number, row in enumerate(rows, 1):
        subtask, tool = (field(row, key) for key in ("subtask", "tool"))
        if type(subtask) is not int or not isinstance(tool, str):
            yield f"Saved result {number} does not name its subtask and step"
        elif run.get("group") == network.CORE_GROUP and not (
            subtask in _CORE_STEPS and _CORE_STEPS[subtask].fullmatch(tool)
        ):
            yield f"Saved result {number} is a step this group leaves out: {tool[:80]!r}"
    if wrote and _baseline_row(rows, _ETHERNET_BASELINE) is None:
        yield _NO_BASELINE


def _approved_system(config: dict, rows: list, core: bool) -> tuple[str, str]:
    """The `system_uuid` and `lost_system` of a file, both empty without a target."""
    text = config.get("network_target_json", "")
    titles = [str(field(row, "tool")) for row in rows]
    if not (
        core
        or text != ""
        or any(t == "network target" or t.endswith("(approved target)") for t in titles)
    ):
        return "", ""
    try:
        target = network_target.configured(text) if isinstance(text, str) else None
    except ValueError as error:
        return "", str(error)
    if target is None:
        return "", f"the file lost {network_target.SETTING}"
    named = saved_name({"config": config}, "system_name")
    if named and target.system_name != named:
        return "", f"{network_target.SETTING} names another system than the run"
    return target.system_uuid, ""


def _lost_text(lost: list[str]) -> str:
    return f"the file has no readable {' and '.join(lost)}" if lost else ""


def _core_inputs(document: dict, subtasks: list[int]) -> NetworkInputs:
    """The approved VLAN and adapter baseline, and any row of a step left out.

    A full run's file that lost its group is read here too, so without a target the
    saved VLAN counts, and so does every saved adapter baseline.
    """
    config, rows = document.get("config"), document.get("results")
    config = config if isinstance(config, dict) else {}
    rows = rows if isinstance(rows, list) else []
    wrote = any(str(field(row, "tool")).startswith(_CORE_WRITES) for row in rows)
    problems = [*_core_problems(document["run"], subtasks, rows, wrote)]
    system, lpar = config.get("system_name"), config.get("lp3_name")
    saved = field(document.get("artifacts"), "test_vlan_id")
    vlan = saved if type(saved) is int else None
    try:
        text = config.get("network_target_json")
        vlan = network.core_target(text, system, lpar).vlan_id
    except ValueError as error:
        problems.append(str(error))
    if saved not in (None, vlan):
        text = f"The saved test VLAN {str(saved)[:80]!r} is not the target's {vlan}"
        problems.append(f"{text}: check both")
    mappings = (network_mappings.BASELINE, network_mappings.AFTER)
    rest_reads = tuple(row for row in rows if _rest_observation(row))
    core = document["run"].get("group") == network.CORE_GROUP
    system_uuid, lost_system = _approved_system(config, rows, core)
    lost = _lost_names(document)
    return NetworkInputs(
        "" if lost else str(system),
        str(lpar),
        vlan,
        _adapter_baselines(rows),
        tuple(rows),
        network_labels.stages(tuple(rows)),
        tuple(row for row in rows if field(row, "tool") in mappings),
        # The round trip alone also reads the owners, but pairs no adapter with them.
        rest_reads if any(row["tool"] not in _OWNERS for row in rest_reads) else (),
        tuple(row for row in rows if _native_observation(row)),
        core=True,
        problems=tuple(problems),
        system_uuid=system_uuid,
        lost_system=lost_system,
        lost=_lost_text(lost),
    )


def network_inputs_from_document(
    document: Any, subtasks: list[int]
) -> NetworkInputs | None:
    """Collect ST9 baselines and supplied ownership rows for independent checks."""
    if not isinstance(document, dict):
        return None
    if _core_route(document.get("run"), subtasks):
        return _core_inputs(document, subtasks)
    run, config = document.get("run"), document.get("config")
    artifacts, rows = document.get("artifacts"), document.get("results")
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
    system_uuid, lost_system = _approved_system(
        config if isinstance(config, dict) else {}, rows, core=False
    )
    problems = _lost_rows(run, rows, bool(system_uuid or lost_system))
    adapters = _adapter_baselines(rows)
    full = field(run, "group") == network.GROUP
    # Before that group existed, ST9 gave its rows other titles.
    wrote = full and recorded_calls(document, {network.SUBTASK}, _NETWORK_WRITES)
    # Any create row, whatever its status: a refused create can still have applied.
    created = any(
        isinstance(row, dict)
        and row.get("subtask") == network.SUBTASK
        and row.get("tool") == _CREATE_ROW
        for row in rows
    )
    ran = network.SUBTASK in subtasks
    lost = _lost_names(document)
    if not isinstance(artifacts, dict):
        lost.append("artifacts")
    if not ran:
        lost.append("subtask 9 in run.subtasks")
    if lost:
        own = ran and (adapters or full or created)
        if mapping_reads or rest_reads or evidence or problems or own:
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
                problems=tuple(problems),
                system_uuid=system_uuid,
                lost_system=lost_system,
                lost=_lost_text(lost),
            )
        return None
    saved = artifacts.get("test_vlan_id")
    vlan = saved if type(saved) is int and (created or wrote or problems) else None
    if wrote and not problems and not (created and vlan is not None):
        what = "test VLAN" if created else "create row"
        problems.append(
            f"ST9 wrote, but the file lost its {what}, so the run's network may not "
            "have been looked for: check by hand"
        )
    if wrote and network._ETHERNET not in adapters:
        problems.append(_NO_BASELINE)
    if not any((mapping_reads, rest_reads, adapters, evidence, created, problems)):
        return None
    return NetworkInputs(
        str(config.get("system_name")),
        str(config.get("lp3_name")),
        vlan,
        adapters,
        history,
        stages,
        mapping_reads,
        rest_reads,
        native_reads,
        problems=tuple(problems),
        system_uuid=system_uuid,
        lost_system=lost_system,
    )


async def _wrong_system(call, inputs: NetworkInputs) -> str:
    """Why the approved system cannot be read; empty when it can or none was set."""
    if inputs.lost_system or not inputs.system_uuid:
        return inputs.lost_system
    status, data = await call("hmc_get_system", system_name_or_uuid=inputs.system_uuid)
    if status != "PASS":
        return f"could not read system {inputs.system_uuid}"
    try:
        network_target.check_system(inputs.system_name, inputs.system_uuid, data)
    except network_target.Refused as error:
        return f"{inputs.system_uuid} is not the run's system: {error}"
    return ""


async def _unchecked(call, inputs: NetworkInputs) -> list[str]:
    """Why nothing of this arm can be read on the HMC; empty when it can."""
    if not inputs.system_name:
        problems = [*inputs.problems]
        wrong = " and ".join(filter(None, (inputs.lost, inputs.lost_system)))
    else:
        problems, wrong = [*inputs.problems], await _wrong_system(call, inputs)
        if not wrong:
            return []
    text = "The virtual networks and the rest of the network arm were not checked"
    return [*problems, f"{text}: {wrong}"]


async def check_network(call, inputs: NetworkInputs) -> list[Finding]:
    """A network on the test VLAN, adapters and labels off ST9's baselines."""
    saved = [_recorded_mapping(row) for row in inputs.mapping_reads]
    if saved and inputs.mapping_reads[0]["tool"] != network_mappings.BASELINE:
        saved[0] = None
    if problems := await _unchecked(call, inputs):
        problems.extend(_saved_native(inputs, {}))
        network_labels.unverified(inputs, problems)
        drift = [_MAPPING_DRIFT] if inputs.system_name and _drifted(saved) else []
        raise StateUnreadable("; ".join(problems), drift)
    listing = _scsi_listing(inputs.system_name)
    scsi_replies: list[tuple[str, Any]] = []

    async def keep_scsi_reply(tool, **arguments):
        reply = await call(tool, **arguments)
        if arguments.get("cmd") == listing:
            scsi_replies.append(reply)
        return reply

    unreadable = [*inputs.problems]
    try:
        findings = await _network_inventory(call, inputs)
    except StateUnreadable as error:
        # A failed network check must not hide independent storage drift.
        findings = error.findings
        unreadable.append(str(error))
    problem = network_labels.refusal_skip_problem(inputs)
    if problem and not inputs.core:
        unreadable.append(problem)
    read: Read = {}
    owners = await _compare_adapters(call, inputs, findings, unreadable, read)
    mapping = None
    try:
        mapping = await _check_mappings(saved, findings, unreadable)
    except StateUnreadable as error:
        unreadable.append(str(error))
    if not inputs.core or network_labels.exercised(inputs):
        await network_labels.check(
            keep_scsi_reply,
            inputs,
            owners and owners[1],
            mapping,
            mappings=saved,
            findings=findings,
            unreadable=unreadable,
        )
    await _check_native(call, inputs, unreadable, scsi_replies, read)
    _compare_pairs(inputs, owners, saved[0] if saved else None, read, unreadable)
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
) -> list[dict[str, str]] | None:
    """A native listing, or None when it was not read. Raises BadListing."""
    if status == "FAIL" and isinstance(data, str):
        if network_native.refused(data):
            raise network_native.BadListing(repr(data[-80:]))
        if _holds_native_rows(data):
            raise network_native.BadListing("a failed read that holds rows")
        return None
    if status != "PASS":
        raise network_native.BadListing(f"unusable status {str(status)[:20]!r}")
    if kind == network_rest.SCSI:
        text = _joined(data) if isinstance(data, list) else data
        data = (
            network._csv_rows(text, network._SCSI_FIELDS)
            if isinstance(text, str)
            else None
        )
    rows = network_native.checked(data, added)
    for number, row in enumerate(rows, 1):
        if not isinstance(row.get("wwpns", ""), str | None):
            raise network_native.BadListing(f"row {number}: wwpns is not text")
    return rows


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


def _saved_native(inputs: NetworkInputs, read: Read, *fresh: str) -> list[str]:
    """What is wrong with each saved native row, by the check the arm makes."""
    whole = [
        text
        for row in inputs.native_reads
        if _native_kind(row) == network_rest.SCSI
        and isinstance(row.get("data"), list)
        and not _after_add(row)
        if (text := _joined(row["data"])) is not None
    ]
    problems = []
    for row in inputs.native_reads:
        kind, status, data = _native_kind(row), row.get("status"), row.get("data")
        cut = None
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
                copies = [] if _after_add(row) else [*whole, *fresh]
                text = next((text for text in copies if text.startswith(data)), None)
                if text not in whole:
                    # The rest of the fresh text may have changed since the run.
                    cut = data[: data.rfind("\n") + 1]
                data = text
                if data is None:
                    raise network_native.BadListing(
                        "cut by the recorder, no matching whole copy"
                    )
            own = _added(inputs, kind) if _after_add(row) else None
            rows = _listing_read(kind, status, data, own)
            if rows is not None:
                read[row["tool"]] = (
                    rows if cut is None else _Part(rows[: cut.count("\n")])
                )
        except network_native.BadListing as error:
            number = inputs.history.index(row) + 1
            title = str(row.get("tool"))[:80]
            problems.append(f"Inspect saved result {number} {title!r}: {error}")
    return problems


def _never_listed(inputs: NetworkInputs, kind: str) -> bool:
    """ST9 could not list this kind either, and REST covers the partition's own."""
    statuses = [
        row.get("status") for row in inputs.native_reads if _native_kind(row) == kind
    ]
    return bool(statuses) and set(statuses) == {"FAIL"} and kind in inputs.adapters


async def _check_native(
    call,
    inputs: NetworkInputs,
    unreadable: list[str],
    scsi_replies: list[tuple[str, Any]],
    read: Read,
) -> None:
    """Check every saved native row and one fresh listing of each kind."""
    if not inputs.native_reads:
        return
    system = inputs.system_name
    if not network_labels._selector(system):
        unreadable.extend(_saved_native(inputs, read))
        unreadable.append("Cannot list native adapters: unusable system name")
        return
    if not scsi_replies:
        scsi_replies = [await call("hmc_run_command", cmd=_scsi_listing(system))]
    status, text = scsi_replies[-1]
    whole = [text] if status == "PASS" and isinstance(text, str) else []
    unreadable.extend(_saved_native(inputs, read, *whole))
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
            rows = _listing_read(kind, status, data)
            if rows is None:
                unavailable.append((kind, name))
            else:
                read[_NATIVE_TITLE[kind].format("now")] = rows
        except network_native.BadListing as error:
            unreadable.append(
                f"Inspect the native adapter slots on the HMC: {name}: {error}"
            )
    for kind, name in unavailable:
        if unreadable or not _never_listed(inputs, kind):
            unreadable.append(f"Could not read the {name}")


def _lost_ports(before: network_pairing.Agreed, after: network_pairing.Agreed) -> bool:
    """Whether an adapter no longer shows the REST port pair that it had."""
    return any(
        old.ports and old.ports != after.adapters[key].ports
        for key, old in before.adapters.items()
        if key in after.adapters
    )


def _shown(
    listed: dict[str, Any], rows: list[dict[str, str]], client: str
) -> dict[str, Any]:
    """The REST adapters to compare: a cut native listing proves no slot absent."""
    if not isinstance(rows, _Part):
        return listed
    slots = {row["slot_num"] for row in rows if row["lpar_id"] == client}
    # Entries pass through as listed; `compare` reads the UUIDs.
    return dict(
        item for item in listed.items() if item[1]["VirtualSlotNumber"] in slots
    )


def _before_add(
    baseline: network_pairing.Agreed,
    listed: dict[str, Any],
    seen: set[str],
    after: network_pairing.Agreed,
) -> network_pairing.Agreed:
    """The baseline whose native listing was cut, with what the listing lost.

    The REST listing names every adapter that was there. The rest that it lost is as
    after the add. The VIOS slots that it still shows are *seen*, whoever has them.
    """
    gone = network_pairing.Adapter("", ("", ""), frozenset(), frozenset(), "")
    keys = {resource_uuid_key(uuid) for uuid in listed}
    adapters = {key: after.adapters.get(key, gone) for key in keys}
    lost = {n: end for n, end in after.server_slots.items() if n not in seen}
    server_slots = {**lost, **baseline.server_slots}
    return network_pairing.Agreed({**adapters, **baseline.adapters}, server_slots)


def _scope(
    inputs: NetworkInputs, owners: Owners, moment: str, rows: list[dict[str, str]]
) -> network_rest.Owners:
    """The owners at one moment. An older file has the VIOS names only in *rows*."""
    if moment == "now":
        return owners[1]
    if any(row["tool"] == _VIOS for row in inputs.rest_reads):
        return owners[0]
    saved = {int(row["lpar_id"]): row["lpar_name"] for row in rows}
    names = {n: saved.get(n, name) for n, name in owners[0].server_names.items()}
    return replace(owners[0], server_names=names)


def _compare_kind(
    inputs: NetworkInputs,
    kind: str,
    owners: Owners,
    mapping: dict | None,
    read: Read,
) -> list[str]:
    """Name each pair of one kind that disagrees."""
    problems = []
    baseline = whole = None
    there: dict[str, Any] = {}
    seen: set[str] = set()
    created = read.get(_paired_add(kind))
    for moment, pair in _pairs(kind).items():
        listed, rows = map(read.get, pair)
        if listed is None or rows is None:
            continue
        scope = _scope(inputs, owners, moment, rows)
        known = [(str(number), name) for number, name in scope.server_names.items()]
        # Only the server slots that `added` uses depend on the choice of VIOS.
        vios = next(iter(known), ("", ""))
        if mapping is not None:
            vios = mapping["server_id"], mapping["vios"]
        client = str(scope.number), inputs.lpar_name
        shown = _shown(listed, rows, client[0])
        try:
            agreed = network_pairing.compare(kind, scope, client, vios, rows, shown)
            if moment == "at the baseline":
                baseline = agreed
                whole = None if isinstance(rows, _Part) else baseline
                there = listed
                seen = {row["slot_num"] for row in rows if row["lpar_id"] == vios[0]}
            elif baseline and moment == "after the add" and created:
                before = whole or _before_add(baseline, there, seen, agreed)
                end = vios[0], before.slot or ""
                network_pairing.added(kind, before, agreed, created, end)
            elif baseline and _lost_ports(baseline, agreed):
                raise network_pairing.Disagreement("ports differ from the baseline")
        except network_pairing.Disagreement as error:
            problems.append(
                f"Inspect both listings of {inputs.lpar_name!r}, {kind}, before "
                f"any repair: they disagree {moment}: {error}"
            )
    return problems


def _missing_evidence(kind: str, titles: list[str], read: Read) -> list[str]:
    """What a file that shows an add must hold to prove what was there before it."""
    pairs = _pairs(kind)
    paired = _paired_add(kind)
    adds = {title for title, added in _ADDS.items() if added == kind}
    adds.update(_REST_TITLE.format(kind, label) for label in _AFTER_ADDS)
    missing = []
    if adds.intersection(titles) and not read.keys() >= {*pairs["at the baseline"]}:
        missing.append("the baseline of an add")
    listed, rows = pairs["after the add"]
    if rows in read and not read.keys() >= {listed, paired}:
        missing.append("the added adapter")
    return missing


def _compare_pairs(
    inputs: NetworkInputs,
    owners: Owners | None,
    mapping: dict | None,
    read: Read,
    unreadable: list[str],
) -> None:
    """Apply ST9's rule for two listings to each saved pair and to the current one."""
    titles = [
        str(row.get("tool"))
        for row in inputs.history
        if isinstance(row, dict) and row.get("subtask") == network.SUBTASK
    ]
    missing = []
    for kind in _NATIVE_TITLE:
        unique = {_paired_add(kind)}.union(*_pairs(kind).values())
        unreadable.extend(
            f"Inspect the results: {title!r} is saved more than once"
            for title in sorted(unique)
            if titles.count(title) > 1
        )
        if owners is not None:
            unreadable.extend(_compare_kind(inputs, kind, owners, mapping, read))
        missing += [
            f"Inspect {inputs.lpar_name!r}, {kind}: cannot verify {what}"
            for what in _missing_evidence(kind, titles, read)
        ]
    unreadable.extend(missing)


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
    inputs: NetworkInputs,
    before: network_rest.Owners,
    unreadable: list[str],
    read: Read,
) -> None:
    invalid = False
    for row in inputs.rest_reads:
        tool = row["tool"]
        try:
            if kind := _storage_kind(tool):
                read[tool] = network_rest.adapters(row.get("data"), kind, before)
            elif tool in _ADDS:
                read[tool] = network_rest.created(row.get("data"), _ADDS[tool], before)
        except ValueError:
            invalid = True
    if invalid:
        unreadable.append("Could not verify saved paired REST ownership")


async def _compare_adapter(
    call,
    inputs: NetworkInputs,
    kind: str,
    findings: list[Finding],
    read: Read,
    owners: Owners | None = None,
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
        listed = network_rest.adapters(data, kind, now_owners)
        now = network.storage_placements(listed)
        read[_REST_TITLE.format(kind, "now")] = listed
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
    call,
    inputs: NetworkInputs,
    findings: list[Finding],
    unreadable: list[str],
    read: Read,
) -> Owners | None:
    paired = []
    for kind in inputs.adapters:
        if kind in network_rest.REMOTE_FIELDS:
            paired.append(kind)
        else:
            try:
                await _compare_adapter(call, inputs, kind, findings, read)
            except StateUnreadable as error:
                unreadable.append(str(error))
    if (
        inputs.core
        and network._ETHERNET not in inputs.adapters
        and inputs.vlan is not None
    ):
        await _check_vlan_free(call, inputs, inputs.vlan, findings, unreadable)
    if not paired and not inputs.rest_reads:
        return None
    try:
        owners = await _rest_owners(call, inputs)
    except ValueError:
        unreadable.append("Could not verify paired REST ownership")
        return None
    _check_saved_adapters(inputs, owners[0], unreadable, read)
    for kind in paired:
        try:
            await _compare_adapter(
                call, inputs, kind, findings, owners=owners, read=read
            )
        except ValueError:
            unreadable.append(f"Could not verify {kind} REST ownership")
    return owners


async def _check_vlan_free(
    call,
    inputs: NetworkInputs,
    vlan: int,
    findings: list[Finding],
    unreadable: list[str],
) -> None:
    """Without a baseline, require that no client adapter is on the approved VLAN."""
    status, data = await call(
        "hmc_list_adapters",
        lpar_name_or_uuid=inputs.lpar_name,
        adapter_type=network._ETHERNET,
        system_name_or_uuid=inputs.system_name,
    )
    listed = network._by_uuid(data) if status == "PASS" else None
    if listed is None:
        unreadable.append(f"could not list {inputs.lpar_name}'s client adapters")
    elif not network._vlan_free(listed, vlan, None):
        findings.append(
            Finding(
                "client adapter on the approved VLAN",
                f"{inputs.lpar_name}'s client adapters are not shown off VLAN {vlan}",
                "Inspect that partition's client network adapters.",
            )
        )


async def _network_inventory(call, inputs: NetworkInputs) -> list[Finding]:
    findings: list[Finding] = []
    system = inputs.system_uuid or inputs.system_name
    status, data = await call("hmc_list_virtual_networks", system_name_or_uuid=system)
    if status != "PASS" or not isinstance(data, list):
        raise StateUnreadable(f"could not list the virtual networks ({status})")
    if inputs.vlan is not None:
        prefix = f"{network.NAME_PREFIX}vlan{inputs.vlan}-"
        known = (
            ""
            if inputs.core or inputs.problems
            else ", which was unused before the run"
        )
        unknown = []
        for entry in data:
            resource = entry.get("Resource", entry) if isinstance(entry, dict) else {}
            vlan = resource.get("NetworkVLANID")
            name = resource.get("NetworkName")
            named = str(name).startswith(prefix)
            if network.as_int(vlan) == inputs.vlan or (inputs.core and named):
                findings.append(
                    Finding(
                        "network left on the test VLAN",
                        f"{resource.get('NetworkName')!r} ({entry.get('UUID')}) is on "
                        f"VLAN {vlan}{known}",
                        "hmc_delete_virtual_network with that network_uuid and "
                        f"system_name_or_uuid {system!r}, after confirming it is the "
                        f"run's (its name starts {network.NAME_PREFIX})",
                    )
                )
            elif network.as_int(vlan) is None and (
                named or not isinstance(name, str) or not name.strip()
            ):
                unknown.append(repr(field(entry, "UUID")))
        if unknown:
            raise StateUnreadable(
                f"could not read the VLAN of virtual network {', '.join(unknown)}, which "
                f"may be the run's on VLAN {inputs.vlan}: check it by hand",
                findings,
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


_MAPPING_DRIFT = Finding(
    "vSCSI mappings off baseline",
    "The current or recorded ST9 mapping inventory differs from its baseline.",
    "Inspect the serving VIOS and client mappings before retrying.",
)


def _drifted(saved: list[dict | None]) -> bool:
    """Whether a saved mapping inventory differs from the saved baseline."""
    before, *later = saved or [None]
    return before is not None and any(item not in (None, before) for item in later)


async def _check_mappings(
    saved: list[dict | None], found: list[Finding], unreadable: list[str]
) -> dict | None:
    if not saved:
        return None
    before = saved[0]
    if before is None:
        raise StateUnreadable("ST9 mapping baseline unavailable", found)
    if _drifted(saved):
        found.append(_MAPPING_DRIFT)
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
    if current != before and _MAPPING_DRIFT not in found:
        found.append(_MAPPING_DRIFT)
    if None in saved:
        unreadable.append("ST9 mapping observation failed")
    return current
