"""Independent inventory witnesses for the ST9 label exercise."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace
from itertools import combinations

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent
from live_test import network_labels as labels
from live_test import network_rest
from live_test.arms import network
from live_test.observation import Assertion, grade_assertions
from live_test.recovery.common import Finding
from live_test.redaction import redact_failure_text

_PORTS = "hmc_list_vios_fc_port_labels"
_GROUPS = "hmc_list_vios_vfc_group_labels"
_SET = "hmc_set_vios_fc_port_label"
_REMOVE = "hmc_remove_vios_fc_port_label"
_CREATE = "hmc_create_vios_vfc_group_label"
_UPDATE = "hmc_update_vios_vfc_group_label"
_REMOVE_GROUP = "hmc_remove_vios_vfc_group_label"
_GROUP_WRITES = (_CREATE, _UPDATE, _REMOVE_GROUP)
_WRITES = (_SET, _REMOVE, *_GROUP_WRITES)
_GROUP_PHASES = {
    "after create",
    "after duplicate",
    "after rename",
    "before remove",
    "after group remove",
}
_PORT_PHASES = {"after set", "after absent port", "after remove", "after restore"}
_RUN_LABEL = re.compile(re.escape(network.LABEL_PREFIX) + "[0-9a-f]{8}")
_RUN_NETWORK = re.compile(
    re.escape(network.NAME_PREFIX) + "vlan([0-9]{1,4})-([0-9a-f]{8})"
)
_SAVED_TYPES = (str, dict, list)
_REFUSED = "device refused probe"
_UNAVAILABLE = "unverified label inventories or owners"
_UNSAFE = "unsafe or unavailable label baseline"
_GROUP_CHECK = "network baseline compare (vFC group labels)"
_PROBES = ("hmc_get_system", "hmc_get_lpar", "hmc_list_lpars", "hmc_list_vios")
_ORIGINAL = (
    *_PROBES[:2],
    "hmc_list_lpars (paired owners)",
    "hmc_list_vios (trunk adapters)",
)
_TESTS = "refusal tests"
_NETWORK = "hmc_create_virtual_network"
_READS = {
    f"{_PORTS} (FC-port labels, ": "ports",
    f"{_GROUPS} (vFC group labels, ": "groups",
    "hmc_run_command (group names, ": "names",
    **{f"{tool} (label owners, ": tool for tool in _PROBES},
    "hmc_run_command (vSCSI adapters, label owners, ": "serving",
}


def group_listing(system: str) -> str:
    return f"lslabelvios -r group -m {shlex.quote(system)} -F name,resource"


def permitted_listing(arguments: dict) -> bool:
    command = arguments.get("cmd")
    if not isinstance(command, str) or not command.startswith("lslabelvios "):
        return False
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    return (
        len(words) == 7
        and _selector(words[4])
        and arguments == {"cmd": group_listing(words[4])}
    )


def _selector(value: str) -> bool:
    return (
        bool(value)
        and value.strip() == value
        and value.isprintable()
        and not value.startswith("-")
        and not set(";|&$`<>()").intersection(value)
    )


def stages(rows: tuple) -> dict[str, dict]:
    """Keep original rows until a duplicate makes that one column ambiguous."""
    result = {}
    for row in rows:
        title = row.get("tool") if isinstance(row, dict) else None
        if not isinstance(title, str):
            continue
        for prefix, key in _READS.items():
            if title.startswith(prefix):
                phase = title[len(prefix) : -1] if title.endswith(")") else ""
                series = result.setdefault(phase, {})
                series[key] = None if key in series else row
    return result


def _record(row, status, result, note=""):
    return (
        bool(row)
        and type(row.get("subtask")) is int
        and row["subtask"] == network.SUBTASK
        and row.get("status") == status
        and row.get("result") == result
        and row.get("note") == note
        and isinstance(row.get("data"), _SAVED_TYPES)
    )


def _data(row):
    return row["data"] if _record(row, "PASS", "observed") else None


def _st2(row, tool):
    if (
        type(row.get("subtask")) is not int
        or row["subtask"] != network.INVENTORY_SUBTASK
    ):
        return False
    data = row.get("data")
    outcome = row.get("status"), row.get("result")
    if row["tool"] == f"{tool} (empty)":
        return outcome == ("PASS", "observed") and data == [] and row.get("note") == ""
    if row["tool"] != tool or not isinstance(data, _SAVED_TYPES) or data == []:
        return False
    if row.get("note") == "unmet: read-failed":
        return outcome == ("FAIL", "failed") and isinstance(data, str)
    rows = network.entries(data)
    if tool == _PORTS:
        parsed = network._all(rows, network._fc_port_label_row)
        assertion = "fc-port-rows-parsed"
    else:
        parsed = network._all(rows, lambda entry: bool(network.group_name(entry)))
        assertion = "group-rows-parsed"
    if outcome == ("FAIL", "failed"):
        return not parsed and row.get("note") == f"unmet: {assertion}"
    return outcome == ("PASS", "passed") and row.get("note") == "" and parsed


def _label_row(title):
    return (
        title.startswith((*_READS, _PORTS, _GROUPS))
        or title.partition(" ")[0].endswith(("_fc_port_label", "_vfc_group_label"))
        or title == _GROUP_CHECK
        or (
            title.startswith("network baseline compare (")
            and title.endswith(" FC-port labels)")
        )
    )


def exercised(inputs):
    """Whether ST9 rows of the label exercise are saved."""
    return any(
        isinstance(row, dict)
        and row.get("subtask") != network.INVENTORY_SUBTASK
        and _label_row(str(row.get("tool")))
        for row in inputs.history
    )


def _label_rows(history):
    """Exclude only the producer's separate, preceding ST2 inventories."""
    listings = []
    records = []
    started = False
    for i, row in enumerate(history):
        title = row.get("tool") if isinstance(row, dict) else None
        if isinstance(row, dict) and row.get("subtask") == network.SUBTASK:
            started = True
        if not isinstance(title, str) or not _label_row(title):
            continue
        tool = title.partition(" ")[0]
        if tool in (_PORTS, _GROUPS) and _st2(row, tool):
            if started:
                raise ValueError("Misplaced ST2 listing")
            listings.append(tool)
        else:
            records.append((i, row))
    if listings and listings != [_PORTS, _GROUPS]:
        raise ValueError("Incomplete ST2 listings")
    return records


def _skip_reason(records):
    skips = [
        row
        for _, row in records
        if row.get("status") == "SKIP"
        or row.get("result") == "skipped"
        or row.get("note") in (_UNAVAILABLE, _UNSAFE)
    ]
    if not skips and any(row["tool"].startswith(_SET + " (") for _, row in records):
        return None
    if len(skips) != 1:
        raise ValueError("Expected a single label skip")
    skip = skips[0]
    reason = skip.get("note")
    if (
        reason not in (_UNAVAILABLE, _UNSAFE)
        or not _record(skip, "SKIP", "skipped", reason)
        or skip["data"] != "None"
    ):
        raise ValueError("Invalid ST9 label skip record")
    return reason


def _skip_sequence(inputs, vios):
    records = _label_rows(inputs.history)
    if not records:
        return None, set(), []
    if not inputs.stages:
        raise ValueError("Missing ST9 label inventory")
    reason = _skip_reason(records)
    if reason is None:
        return None, set(), records
    failed = {
        key
        for key, row in inputs.stages.get("baseline", {}).items()
        if _record(row, "FAIL", "failed") and isinstance(row["data"], str)
    }
    expected = [f"{prefix}baseline)" for prefix in _READS]
    if failed.intersection(_PROBES):
        expected.pop()  # A failed owner check stops before serving rows.
    expected.append(_SET)
    if reason == _UNSAFE:
        expected.extend(f"{prefix}final)" for prefix in _READS)
        expected.extend(
            [f"network baseline compare ({vios} FC-port labels)", _GROUP_CHECK]
        )
        failed.clear()
    start = records[0][0]
    if [(i, row["tool"]) for i, row in records] != list(enumerate(expected, start)):
        raise ValueError("Invalid ST9 label sequence")
    _check_position(inputs, start, vios)
    return reason, failed, []


def _vfc_predecessor(row, vios, lpar):
    if not isinstance(row, dict) or row.get("data") != "None":
        return False
    match row.get("tool"):
        case "hmc_add_vfc_adapter":
            return _record(row, "PASS", "passed")
        case "VirtualFibreChannelClientAdapter round trip":
            note = "the baseline could not be read"
        case "hmc_add_vfc_adapter (VirtualFibreChannelClientAdapter round trip)":
            note = (
                f"{vios} has no server slot of this kind assigned to "
                f"{lpar} (gap: slots open to any partition are not used)"
            )
        case _:
            return False
    return _record(row, "SKIP", "skipped", note)


def _check_position(inputs, start, vios):
    previous = inputs.history[start - 1] if start else None
    if not _vfc_predecessor(previous, vios, inputs.lpar_name):
        raise ValueError("ST9 label rows outside the post-adapter stage")
    before = [
        row.get("tool") for row in inputs.history[:start] if isinstance(row, dict)
    ]
    if any(tool not in before for tool in _ORIGINAL) or any(
        isinstance(row, dict)
        and row.get("tool")
        in (network.network_mappings.BASELINE, network.network_mappings.AFTER)
        for row in inputs.history[start:]
    ):
        raise ValueError("ST9 label rows precede ownership checks")
    if any(
        isinstance(tool, str)
        and (
            tool.startswith("network baseline compare (")
            or tool.endswith((" (final)", ", final)"))
        )
        for tool in before
    ):
        raise ValueError("ST9 label rows follow final comparisons")


def _owners(inputs, entries):
    system, client, lpars, vioses = entries
    name, lpar = inputs.system_name, inputs.lpar_name
    uuid = network_rest.system_identity(system, name)
    owners = network_rest.owners(name, uuid, lpar, lpars, vioses)
    target = network_rest.client_identity(client, name, uuid, lpar, str(owners.number))
    if resource_uuid_key(target) != owners.client:
        raise ValueError("Wrong ST9 client")
    return replace(owners, system=resource_uuid_key(uuid))


def _original_reads(inputs):
    rows = (row for row in inputs.history if isinstance(row, dict))
    saved = {}
    for row in rows:
        name = row.get("tool")
        if name in _ORIGINAL:
            if name in saved:
                raise ValueError("Duplicate ST9 owner")
            saved[name] = _data(row)
    return [saved.get(tool) for tool in _ORIGINAL]


def _serving(data, owners, lpar, mapping):
    known = [(str(n), name) for n, name in owners.server_names.items()]
    known.append((str(owners.number), lpar))
    rows = network._csv_rows(data, network._SCSI_FIELDS)
    if not rows or not _virtual_slots_consistent(rows, known_partitions=known):
        raise ValueError("Invalid ST9 serving rows")
    clients = {
        (r["remote_lpar_id"], r["slot_num"], r["remote_slot_num"])
        for r in rows
        if r["adapter_type"] == "client" and r["lpar_id"] == str(owners.number)
    }
    servers = {
        (r["lpar_id"], r["remote_slot_num"], r["slot_num"])
        for r in rows
        if r["adapter_type"] == "server" and r["remote_lpar_id"] == str(owners.number)
    }
    if clients != servers or not _matches(owners, clients, mapping):
        raise ValueError("No matching reciprocal rows")
    return clients


def _matches(owners, clients, mapping):
    number = mapping["server_id"]
    if {n for n, _, _ in clients} != {number} or not labels.serving_owner(
        owners, mapping, mapping["vios"], number
    ):
        return False
    for target in mapping["mappings"].values():
        pair = (number, target["client_slot"], target["server_slot"])
        if None not in pair and pair not in clients:
            return False
    return True


@dataclass
class Inventory:
    ports: labels.Rows | None = None
    groups: labels.Rows | None = None
    names: set[str] | None = None

    def disputed_names(self) -> set[str]:
        if self.groups is None or self.names is None:
            return set()
        return self.names ^ self.groups.keys()


def _lines(data):
    if not isinstance(data, list) or not all(isinstance(s, str) for s in data):
        return ""
    text = "".join(data)
    return text if text.splitlines(keepends=True) == data else ""


def _networks(row):
    listed = network._by_uuid(_data(row))
    if listed is None or network._network_keys(listed) is None:
        raise ValueError("Unreadable network identities")
    networks = {}
    for identity, entry in listed.items():
        vlan = network.as_int(entry.get("NetworkVLANID"))
        name = entry.get("NetworkName")
        if vlan is None or not isinstance(name, str):
            raise ValueError("Invalid network inventory")
        networks[resource_uuid_key(identity)] = vlan, name
    return networks


def _network_action(row):
    return _record(row, "PASS", "observed") or _record(row, "FAIL", "failed")


def _network_witnesses(inputs):
    titles = [
        "hmc_list_virtual_networks (baseline)",
        "hmc_create_virtual_network (create)",
        "hmc_list_virtual_networks (after create)",
        "hmc_create_virtual_network (duplicate VLAN)",
        "hmc_list_virtual_networks (after duplicate)",
        "hmc_list_virtual_networks (before delete)",
    ]
    deletion = [
        "hmc_delete_virtual_network (delete)",
        "hmc_list_virtual_networks (after delete)",
    ]
    reads = [
        row
        for row in inputs.history
        if isinstance(row, dict) and row.get("tool") in titles + deletion
    ]
    round_trip = [*titles[:3], titles[-1], *deletion]
    leading = [r["tool"] for r in reads[: len(round_trip) + 1]]
    followed = leading == [*round_trip, titles[0]]
    skipped = _titled(inputs, _TESTS) and not refusal_skip_problem(inputs)
    if followed or (leading == round_trip and skipped):
        # Since #2506 the round trip sends no duplicate and proves the name by itself.
        # The duplicate test's own baseline follows it, or the row that skips the tests.
        before, action, created, deleting, *cleanup = reads[: len(round_trip)]
        probe, duplicate = None, created
    else:
        evidence, cleanup = reads[: len(titles)], reads[len(titles) :]
        if [r["tool"] for r in evidence] != titles:
            raise ValueError("Ambiguous ST9 network observation order")
        before, action, created, probe, duplicate, deleting = evidence
    snapshots = [_networks(row) for row in (before, created, duplicate, deleting)]
    count = len(snapshots[-1]) - len(snapshots[0])
    if count not in (1, 2) or [r["tool"] for r in cleanup] != deletion * count:
        raise ValueError("Invalid ST9 deletion order")
    if inputs.history.index(reads[-1]) >= inputs.history.index(
        inputs.stages["baseline"]["ports"]
    ):
        raise ValueError("Late ST9 network evidence")
    if not all(_network_action(row) for row in [action, *cleanup[::2]]):
        raise ValueError("Invalid ST9 network action record")
    if probe is not None and not (
        _network_action(probe)
        or _record(probe, "PASS", "observed", "device refused probe")
    ):
        raise ValueError("Invalid ST9 duplicate action record")
    if count == 2 and not _record(probe, "PASS", "observed"):
        raise ValueError("Contradicted ST9 duplicate creation")
    # The producer deletes in the order of the listing that established the additions.
    expected = snapshots[1] if count == 1 else snapshots[2]
    _check_survivors(snapshots[0], expected, cleanup)
    return snapshots


def _check_survivors(baseline, expected, cleanup):
    remaining = expected.copy()
    additions = (key for key in expected if key not in baseline)
    for key, action, read in zip(additions, cleanup[::2], cleanup[1::2], strict=True):
        del remaining[key]
        if _networks(read) != remaining:
            raise ValueError("Invalid ST9 deletion readback")
        if action["status"] != "PASS" and remaining != baseline:
            raise ValueError("ST9 stopped before the last deletion")


def _generated_name(inputs):
    """Use the producer's unique VLAN addition, never the collision itself."""
    vlan = inputs.vlan
    if type(vlan) is not int:
        return None
    try:
        before, created, duplicate, deleting = _network_witnesses(inputs)
    except (KeyError, TypeError, ValueError):
        return None
    if any(number == vlan for number, _ in before.values()):
        return None
    new = created.keys() - before.keys()
    if len(new) != 1:
        return None
    _, name = created[next(iter(new))]
    prefix = f"{network.NAME_PREFIX}vlan{vlan}-"
    tag = name.removeprefix(prefix)
    if not name.startswith(prefix) or not re.fullmatch("[0-9a-f]{8}", tag):
        return None
    if not network._added_network(before, created, vlan, name) or duplicate != deleting:
        return None
    if duplicate != created and not network._added_network(
        created, duplicate, vlan, name + "-dup"
    ):
        return None
    return network.LABEL_PREFIX + tag


def _guidance(mapping, port, name):
    affected = (
        f"inspect VIOS partition {mapping['server_id']} ports {port!r}, {network.ABSENT_PORT!r} "
        f"and vFC group labels {name!r}, {name + '-r'!r}"
    )
    guidance = f"compare private owner and label baselines for {mapping['vios']!r}"
    return f"MANUAL RECOVERY REQUIRED: {affected} ({guidance})"


def _unsafe(inputs, mapping, baseline, name):
    ports = baseline.ports
    port = next(iter(ports), "")
    probe = network.ABSENT_PORT
    if not port or probe in ports:
        return True
    if name and (
        {name, name + "-r"}.intersection(baseline.groups)
        or any(row["port_label"] == name for row in ports.values())
    ):
        return True
    # The run tag has fixed width. Only its length matters for the display bound.
    name = network.LABEL_PREFIX + "0" * 8
    return (
        len(_guidance(mapping, port, name)) > 300
        or network._label_probe(inputs.system_name, mapping["vios"], name, probe)
        is None
    )


def _warned_name(row):
    data = row.get("data")
    if not isinstance(data, str):
        return None
    match = re.search(r"vFC group labels '(hmcl-[0-9a-f]{8})'", data)
    return match[1] if match else None


def _warning(row, mapping, ports, name):
    if not _record(row, "FAIL", "failed") or not isinstance(row["data"], str):
        return False
    port = next(iter(ports), "")
    # Without a VLAN witness only the shape is checkable, never a collision.
    name = name or _warned_name(row) or network.LABEL_PREFIX + "0" * 8
    expected = _guidance(mapping, port, name)
    if len(expected) > 300:
        expected = (
            f"MANUAL RECOVERY REQUIRED: inspect VIOS partition {mapping['server_id']} "
            "label inventories (read full identifiers from the private baseline and final rows)"
        )
    return row["data"] == redact_failure_text(expected)


def _stopped(row):
    note = "stopped after a reversal was not confirmed"
    return _record(row, "SKIP", "skipped", note) and row["data"] == "None"


def _summary(row, assertions, restored=True):
    """Whether *row* is the arm's verdict on these assertions and the cleanup."""
    status, note = grade_assertions(
        [Assertion(*item) for item in assertions.items()],
        "passed" if restored else "failed",
    )
    result = "passed" if status == "PASS" else "failed"
    return _record(row, status, result, note) and row["data"] == "None"


def _left_nothing(reply, created, deleted):
    """Whether these rows show a create that failed or had no effect, and nothing left."""
    if [row.get("tool") for row in (created, deleted)] != [
        _NETWORK,
        "hmc_delete_virtual_network",
    ]:
        return False
    nothing = "no proven run network to delete"
    listed = not _record(deleted, "SKIP", "skipped", nothing)
    if listed and not any(
        _summary(deleted, {"delete-accepted": replied, "networks-equal-baseline": True})
        for replied in (True, False)
    ):
        return False
    accepted = _record(reply, "PASS", "observed")
    checks = {"create-accepted": accepted, "network-listed": listed}
    return (
        _network_action(reply)
        and not (accepted and listed)
        and _summary(created, checks)
    )


def _skip_row_lost(inputs):
    """Whether a failed create went on without a stop and without the row it needs.

    Before #2506 the round trip sent the duplicate itself, and no such row followed.
    """
    for index in _titled(inputs, _NETWORK):
        row, later = inputs.history[index], inputs.history[index + 2 :]
        older = "duplicate-vlan-refused" in str(row.get("note")) or _titled(
            inputs, f"{_NETWORK} (duplicate VLAN)"
        )
        stops = ("network round trip", "remaining round trips")
        if row.get("status") == "FAIL" and later and not older:
            return not isinstance(later[0], dict) or later[0].get("tool") not in stops
    return False


def refusal_skip_problem(inputs):
    """Why the row that skips the refusal tests does not fit the round trip, or None."""
    rows = inputs.history
    marks = _titled(inputs, _TESTS)
    if not marks:
        lost = _skip_row_lost(inputs)
        return f"Missing ST9 {_TESTS!r} row after a failed create" if lost else None
    at = marks[0]
    note = "the Ethernet round trip did not complete"
    if (
        len(marks) > 1
        or not _record(rows[at], "SKIP", "skipped", note)
        or rows[at]["data"] != "None"
    ):
        return f"Altered or repeated ST9 {_TESTS!r} row"
    before = [row for row in rows[max(at - 2, 0) : at] if isinstance(row, dict)]
    replies = [rows[i] for i in _titled(inputs, f"{_NETWORK} (create)")]
    if before and before[-1].get("tool") == _NETWORK:
        fits = before[-1].get("status") == "SKIP" and not replies
    else:
        fits = len(before) == 2 == len(replies) + 1 and _left_nothing(*replies, *before)
    return None if fits else f"ST9 {_TESTS!r} row contradicts the round trip before it"


def _comparison(row, same):
    if same:
        return _data(row) == "None"
    return (
        _record(row, "FAIL", "failed")
        and row["data"] == "inspect the baseline and final label inventories"
    )


def _occupied(stage, name):
    return bool(name) and _held(_lines(_data(stage.get("names"))), name)


def _held(text, name):
    """Whether a group of another kind has one of the run's two names."""
    rows = network._csv_rows(text, "name,resource")
    return any(
        row["resource"] != "vfc" and row["name"] in (name, name + "-r")
        for row in rows or []
    )


def _titled(inputs, title):
    return [
        i
        for i, row in enumerate(inputs.history)
        if isinstance(row, dict) and row.get("tool") == title
    ]


def _proven_skip(inputs, saved, mapping, reason, failed):
    if reason == _UNAVAILABLE and _titled(inputs, "network round trip"):
        return False
    if failed:
        return reason == _UNAVAILABLE
    baseline = saved.get("baseline")
    if not baseline or baseline.ports is None or baseline.groups is None:
        return False
    name = _generated_name(inputs)
    occupied = _occupied(inputs.stages["baseline"], name)
    if reason == _UNAVAILABLE:
        return occupied
    if occupied or not _unsafe(inputs, mapping, baseline, name):
        return False
    return _confirm_final(inputs, baseline, saved.get("final"), mapping, name)


def _confirm_final(inputs, baseline, final, mapping, name, *, failed=False):
    """The comparisons after the final reads, and a warning only when one is due."""
    if not final or _occupied(inputs.stages["final"], name):
        return False
    index = inputs.history.index(inputs.stages["final"]["serving"])
    warnings = _titled(inputs, "network round trip")
    due = failed or final != baseline
    if warnings != ([index + 3] if due else []):
        return False
    stops = _titled(inputs, "remaining round trips")
    if stops != ([index + 4] if due else []):
        return False
    if stops and not _stopped(inputs.history[stops[0]]):
        return False
    if warnings and not _warning(
        inputs.history[warnings[0]], mapping, baseline.ports, name
    ):
        return False
    return _comparison(
        inputs.history[index + 1], baseline.ports == final.ports
    ) and _comparison(inputs.history[index + 2], baseline.groups == final.groups)


@dataclass(frozen=True)
class _Step:
    """One label write, or a read alone, and the inventory that shows it was reached."""

    tool: str
    label: str
    phase: str
    ports: labels.Rows
    groups: labels.Rows | None
    probe: tuple[str, str] | None = None


def _port_steps(baseline, name, probe):
    """The order of `fc_port_label_round_trip` in the arm."""
    port, before = next(iter(baseline.ports.items()))
    original = before["port_label"]
    steps = [
        _Step(
            tool,
            label,
            phase,
            baseline.ports | {port: before | {"port_label": value}},
            baseline.groups,
            refusal,
        )
        for tool, label, phase, value, refusal in (
            (_SET, "test label", "after set", name, None),
            (_SET, "absent port", "after absent port", name, probe),
            (_REMOVE, "remove", "after remove", "", None),
            (_SET, "restore", "after restore", original, None),
        )
    ]
    return steps if original else steps[:3]


def _group_steps(baseline, name, mapping, created, probe):
    """The order of `group_label_round_trip` in the arm.

    *created* is the readback of the first step. Its complete row for *name* is the
    record that each later step must show again.
    """
    group = (created.groups or {}).get(name)
    boundary = network._Boundary("", mapping["vios"], mapping["server_id"])
    first = renamed = None
    if group and network._group_member(group, boundary):
        first = baseline.groups | {name: group}
        renamed = baseline.groups | {f"{name}-r": group | {"name": f"{name}-r"}}
    return [
        _Step(_CREATE, "create", "after create", baseline.ports, first),
        _Step(_CREATE, "duplicate", "after duplicate", baseline.ports, first, probe),
        _Step(_UPDATE, "rename", "after rename", baseline.ports, renamed),
        _Step("", "", "before remove", baseline.ports, renamed),
        _Step(
            _REMOVE_GROUP,
            "remove",
            "after group remove",
            baseline.ports,
            baseline.groups,
        ),
    ]


def _take(rows, title, where):
    if not rows or rows[0]["tool"] != title:
        raise ValueError(f"missing, extra or misplaced row at {where!r}")
    return rows.pop(0)


def _take_reads(rows, phase):
    for prefix in _READS:
        _take(rows, f"{prefix}{phase})", phase)


def _take_summary(rows, tool, assertions, restored):
    if not _summary(_take(rows, tool, "summary"), assertions, restored):
        raise ValueError("a summary contradicts the steps reached")


def _refusal(text, step):
    """The arm's own refusal check, on text that the recorder has redacted."""
    if not step.probe or not isinstance(text, str):
        return False
    prefix = f"ToolError: Error calling tool '{step.tool}': "
    marker = " failed with exit status "
    reply = text.rpartition(marker)[2]
    message = f"{prefix}SSH command {step.probe[0]!r}{marker}{reply}"
    return (
        network._label_refused(step.tool, prefix, message, step.probe)
        and redact_failure_text(message) == text
    )


def _succeeded(row, step):
    """Whether the arm took this reply as success."""
    data = row.get("data")
    if _refusal(data, step):
        if _record(row, "PASS", "observed", _REFUSED):
            return True
    elif _record(row, "PASS", "observed"):
        return step.probe is None
    elif (
        _record(row, "FAIL", "failed")
        and isinstance(data, str)
        # The runner's dispatch check names the tool first. Nothing was sent.
        and not data.startswith(step.tool)
    ):
        return False
    raise ValueError(f"unusable reply at {step.label!r}")


def _test_label(inputs, saved, port):
    """The run's label, from its warning or else its first readback."""
    warnings = _titled(inputs, "network round trip")
    name = _warned_name(inputs.history[warnings[0]]) if warnings else None
    if not name:
        ports = saved.get("after set", Inventory()).ports or {}
        name = ports.get(port, {}).get("port_label", "")
    proven = _generated_name(inputs)
    if not _RUN_LABEL.fullmatch(name) or proven not in (None, name):
        raise ValueError("no verified test label")
    return name


def _writable(inputs, saved, mapping):
    """The baseline and the test label, when ST9 would have written it there."""
    baseline = saved.get("baseline")
    if baseline and baseline.ports and baseline.groups is not None:
        name = _test_label(inputs, saved, next(iter(baseline.ports)))
        if not _occupied(inputs.stages["baseline"], name) and not _unsafe(
            inputs, mapping, baseline, name
        ):
            return baseline, name
    raise ValueError("a baseline that ST9 would not write to")


def _take_steps(rows, inputs, saved, steps, name):
    """Take each step's rows up to the first step not reached, and its last reply."""
    reached = []
    accepted = False
    for step in steps:
        if step.tool:
            row = _take(rows, f"{step.tool} ({step.label})", step.label)
            accepted = _succeeded(row, step)
        _take_reads(rows, step.phase)
        stage = saved.get(step.phase, Inventory())
        reached.append(
            accepted
            and step.groups is not None
            and (stage.ports, stage.groups) == (step.ports, step.groups)
            and not _occupied(inputs.stages[step.phase], name)
        )
        if not reached[-1]:
            break
    return reached, accepted


def _take_port_summaries(rows, reached, restored):
    marked, refused, removed = [*reached, False, False][:3]
    checks = {"label-set": marked, "unknown-port-refused": refused}
    same = {"labels-equal-baseline": restored}
    _take_summary(rows, _SET, checks | same, restored)
    if refused:
        _take_summary(rows, _REMOVE, {"label-removed": removed} | same, restored)


def _take_group_summaries(rows, reached, accepted):
    created, refused, renamed, confirmed, restored = [*reached, *[False] * 4][:5]
    checks = {"group-created": created, "duplicate-refused": refused}
    _take_summary(rows, _CREATE, checks, restored)
    if refused:
        _take_summary(rows, _UPDATE, {"group-renamed": renamed}, restored)
    if confirmed:
        # The arm records the reply here, not what the readback shows.
        checks = {"group-removed": accepted, "groups-equal-baseline": restored}
        _take_summary(rows, _REMOVE_GROUP, checks, restored)


@dataclass(frozen=True)
class _Stop:
    """Where an attempt ended before it had restored everything."""

    name: str
    phase: str
    grouped: bool


def _replay(inputs, saved, mapping, records):
    """Match an attempt to the arm's steps. Return where it stopped, if it did."""
    vios = mapping["vios"]
    start = records[0][0]
    if [i for i, _ in records] != list(range(start, start + len(records))):
        raise ValueError("another row among the label rows")
    _check_position(inputs, start, vios)
    rows = [row for _, row in records]
    _take_reads(rows, "baseline")
    baseline, name = _writable(inputs, saved, mapping)
    system = inputs.system_name
    probe = network._label_probe(system, vios, name, network.ABSENT_PORT)
    steps = _port_steps(baseline, name, probe)
    reached, _ = _take_steps(rows, inputs, saved, steps, name)
    grouped = all(reached)
    _take_port_summaries(rows, reached, grouped)
    if grouped:
        probe = network._label_probe(system, vios, name)
        created = saved.get("after create", Inventory())
        steps = _group_steps(baseline, name, mapping, created, probe)
        reached, accepted = _take_steps(rows, inputs, saved, steps, name)
        _take_group_summaries(rows, reached, accepted)
    failed = not all(reached)
    _take_reads(rows, "final")
    comparisons = [f"network baseline compare ({vios} FC-port labels)", _GROUP_CHECK]
    if [row["tool"] for row in rows] != comparisons:
        raise ValueError("missing, extra or misplaced row at 'final'")
    if not _confirm_final(
        inputs, baseline, saved.get("final"), mapping, name, failed=failed
    ):
        raise ValueError("the comparisons or the warning contradict the final reads")
    return _Stop(name, steps[len(reached) - 1].phase, grouped) if failed else None


def _check_stop(stop, saved, fresh):
    """Why the last, final and current reads do not prove what is left, if so."""
    port, before = next(iter(saved["baseline"].ports.items()))
    reads = [saved.get(stop.phase), saved["final"], fresh]
    seen = [(read.ports, read.groups) if read else (None, None) for read in reads]
    own = {stop.name, f"{stop.name}-r"}
    shown = any(own & (groups or {}).keys() for _, groups in seen)
    if stop.grouped:
        agree = None not in seen[0] and seen[0] == seen[1] == seen[2]
        if agree and shown:
            return None
        what = "ST9 did not prove its group removed"
    elif shown:
        return "a group of this run is shown, but ST9 stopped before it created a group"
    else:
        ports = [p for p, _ in seen]
        if (
            ports[0]
            and ports[0] == ports[1] == ports[2]
            and ports[0].get(port) != before
        ):
            return None
        what = "ST9 did not prove its port label restored"
    return f"{what}, and the reads do not agree that it is left"


def _check_attempt(inputs, saved, mapping, records, *, fresh, unreadable):
    try:
        stop = _replay(inputs, saved, mapping, records)
        problem = stop and _check_stop(stop, saved, fresh)
    except ValueError as error:
        problem = str(error)
    if problem:
        unreadable.append(f"Inspect {mapping['vios']!r} ST9 label rows: {problem}")


def _wrote(inputs, *tools):
    """The surviving rows of these writes: calls and summaries, but not a skip."""
    return [
        row
        for row in inputs.history
        if isinstance(row, dict)
        and isinstance(row.get("tool"), str)
        and row["tool"].partition(" ")[0] in tools
        and row.get("status") != "SKIP"
    ]


def _warned_labels(inputs):
    rows = (inputs.history[i] for i in _titled(inputs, "network round trip"))
    return {name for row in rows if (name := _warned_name(row))}


def _attempted(inputs):
    """Whether a write row, a readback after one, or an unskipped warning is left."""
    if _wrote(inputs, *_WRITES) or inputs.stages.keys() & (
        _PORT_PHASES | _GROUP_PHASES
    ):
        return True
    skips = _titled(inputs, _SET)
    skipped = any(inputs.history[i].get("status") == "SKIP" for i in skips)
    return not skipped and bool(_warned_labels(inputs))


def _grouped(inputs):
    """Whether ST9 may have written a group. After a failed port summary it did not."""
    if _wrote(inputs, *_GROUP_WRITES) or inputs.stages.keys() & _GROUP_PHASES:
        return True
    summaries = _titled(inputs, _SET)
    stopped = any(inputs.history[i].get("status") == "FAIL" for i in summaries)
    return not stopped and bool(_warned_labels(inputs))


def _network_names(inputs, *phases):
    """The names in each readable network listing of these phases."""
    for phase in phases:
        for index in _titled(inputs, f"hmc_list_virtual_networks ({phase})"):
            try:
                networks = _networks(inputs.history[index])
            except (KeyError, TypeError, ValueError):
                continue
            yield {name for _, name in networks.values()}


def _proven_labels(inputs):
    """The run's label in its warning, and by the network that it alone added."""
    before = [*_network_names(inputs, "baseline")]
    phases = "after create", "after duplicate", "before delete"
    later = set().union(*_network_names(inputs, *phases))
    added = map(_RUN_NETWORK.fullmatch, later.difference(*before))
    tags = {m[2] for m in added if m and inputs.vlan in (None, int(m[1]))}
    proven = tags if before and len(tags) == 1 else set()
    return _warned_labels(inputs) | {network.LABEL_PREFIX + tag for tag in proven}


def _earlier_labels(inputs, saved, vios):
    """Port labels and group names that were there before the run."""
    baseline, final = (saved.get(key, Inventory()) for key in ("baseline", "final"))

    def reads(title):
        same = any(_comparison(inputs.history[i], True) for i in _titled(inputs, title))
        return (baseline, final) if same else (baseline,)

    ports = reads(f"network baseline compare ({vios} FC-port labels)")
    labelled = {row["port_label"] for p in ports for row in (p.ports or {}).values()}
    names = set().union(*(g.names or () for g in reads(_GROUP_CHECK)))
    return {name.removesuffix("-r") for name in labelled | names}


def _run_labels(inputs, saved, fresh, vios):
    """The proven label, or else the first of its form that a later read adds."""
    if proven := _proven_labels(inputs):
        return proven
    earlier = _earlier_labels(inputs, saved, vios)
    later = [stage for phase, stage in saved.items() if phase != "baseline"]
    later = [s for s in later if s.ports is not None or s.names is not None]
    for stage in later or [fresh or Inventory()]:
        labelled = [row["port_label"] for row in (stage.ports or {}).values()]
        for shown in (*labelled, *sorted(stage.names or ())):
            name = shown.removesuffix("-r")
            if _RUN_LABEL.fullmatch(name) and name not in earlier:
                return {name}
    return set()


def _warned_port(inputs, mapping=None):
    """The port in the run's warning. With a mapping, the whole warning must fit it."""
    for index in _titled(inputs, "network round trip")[:1]:
        row = inputs.history[index]
        data = row.get("data")
        match = isinstance(data, str) and re.search(r"ports '(fcs[0-9]+)', ", data)
        if match and (not mapping or _warning(row, mapping, {match[1]: {}}, None)):
            return match[1]
    return None


def _probed(inputs, vios, name):
    """Whether the absent port was written, unless this VIOS provably refused it."""
    probe = name and network._label_probe(
        inputs.system_name, vios, name, network.ABSENT_PORT
    )
    step = _Step(_SET, "absent port", "after absent port", {}, None, probe or None)
    title = f"{_SET} ({step.label})"
    calls = [row for row in _wrote(inputs, _SET) if row["tool"] == title]
    return bool(calls or step.phase in inputs.stages) and not any(
        _refusal(row.get("data"), step) for row in calls
    )


def _targets(inputs, saved, fresh, mapping, run_labels):
    """Each port and group the run wrote, or that a verified read shows its label on."""
    if not _attempted(inputs):
        return set()
    current = fresh or Inventory()
    stages = (*saved.values(), current)
    ports = {
        key
        for stage in stages
        for key, row in (stage.ports or {}).items()
        if row["port_label"] in run_labels
    }
    baseline = saved.get("baseline", Inventory()).ports
    lists = [baseline, *(stage.ports for stage in saved.values())]
    longest = max(filter(None, lists), key=len, default=current.ports or {})
    warned = _warned_port(inputs, mapping)
    if warned:
        ports.add(warned)
    # A longer later list means a baseline that lost a port, or a port added since.
    firsts = [longest] if longest is baseline or not warned else []
    if not ports:
        firsts.append(baseline)
    ports |= {next(iter(rows)) for rows in firsts if rows}
    if all(_probed(inputs, mapping["vios"], name) for name in run_labels or {None}):
        ports.add(network.ABSENT_PORT)
    names = {each for name in run_labels for each in (name, f"{name}-r")}
    groups = names if _grouped(inputs) else set()
    for stage in stages:
        groups = groups | (names & (stage.names or set()))
    return {("ports", key) for key in ports} | {("groups", key) for key in groups}


def _printed(kind, key):
    """A damaged file can hold a port number of any length."""
    return key[:32] if kind == "ports" else key


def _listed(targets):
    parts = []
    for kind, title in (("ports", "ports"), ("groups", "vFC groups")):
        if keys := sorted(_printed(*each) for each in targets if each[0] == kind):
            parts.append(f"{title} {keys}")
    return " and ".join(parts)


def unverified(inputs, unreadable):
    """Name what the run's own rows say it wrote, when no VIOS can be verified."""
    if not _attempted(inputs):
        return
    names = sorted(_proven_labels(inputs))
    targets = {("ports", port)} if (port := _warned_port(inputs)) else set()
    if _probed(inputs, None, None):
        targets.add(("ports", network.ABSENT_PORT))
    if _grouped(inputs):
        targets |= {("groups", each) for n in names for each in (n, f"{n}-r")}
    labels_left = [f"FC-port label {name!r}" for name in names]
    if what := " and ".join(filter(None, (*labels_left, _listed(targets)))):
        unreadable.append(
            f"Inspect {what}: ST9 may have changed them, but its VIOS is not verified"
        )


def _names(text):
    rows = network._csv_rows(text, "name,resource")
    projection = {r["name"]: r for r in rows or [] if r["resource"] == "vfc"}
    # No valid group name contains NUL. Collision proof is separate.
    labels.confirm_groups(projection, rows, "\0")
    return set(projection)


def _inventory(data, owners, mapping, phase, unreadable, *, failed=()):
    checks = {
        "ports": lambda: labels.ports(
            data["ports"], mapping["vios"], mapping["server_id"]
        ),
        "groups": lambda: labels.groups(data["groups"], owners),
        "names": lambda: _names(data["names"]),
    }
    result = Inventory()
    for key, check in checks.items():
        if key in failed:
            continue
        try:
            setattr(result, key, check())
        except (TypeError, ValueError):
            unreadable.append(f"Inspect {mapping['vios']!r} {phase} {key}")
    if result.groups is not None and result.names is None:
        result.names = set(result.groups)
    return result


def _saved(inputs, original, mappings, unreadable, *, failed):
    result = {}
    for phase, rows in inputs.stages.items():
        unavailable = failed if phase == "baseline" else set()
        data = {key: _data(rows.get(key)) for key in _READS.values()}
        try:
            owners = _saved_owners(inputs, data, unavailable)
            if owners != original:
                raise ValueError("Changed owner")
            clients = None
            if not unavailable.intersection((*_PROBES, "serving")):
                clients = _serving(
                    _lines(data["serving"]), owners, inputs.lpar_name, mappings[0]
                )
        except ValueError:
            unreadable.append(
                f"Disputed ST9 label owners or mapping slots for "
                f"{mappings[0]['vios']!r} at {phase!r}"
            )
            continue
        if not _saved_mappings(owners, clients, mappings):
            unreadable.append(
                f"Inspect {mappings[0]['vios']!r} ST9 mapping slots or owners at {phase!r}"
            )
        data["names"] = _lines(data["names"])
        result[phase] = _inventory(
            data, owners, mappings[0], phase, unreadable, failed=unavailable
        )
    return result


def _saved_mappings(owners, clients, mappings):
    if clients is not None:
        return all(_matches(owners, clients, later) for later in mappings[1:])
    first = mappings[0]
    return all(
        labels.serving_owner(owners, mapping, first["vios"], first["server_id"])
        for mapping in mappings
    )


def _saved_owners(inputs, data, failed):
    # Check surviving probes against the original owner feeds even if a sibling failed.
    if failed.intersection(_PROBES):
        for key, original in zip(_PROBES, _original_reads(inputs), strict=True):
            if key in failed:
                data[key] = original
    return _owners(inputs, [data[k] for k in _PROBES])


async def _fresh(call, inputs, data, current, mapping, *, original, first):
    system = inputs.system_name
    if not _selector(system):
        raise ValueError("Missing fresh evidence")
    if (
        current is None
        or replace(current, system=resource_uuid_key(current.system)) != original
    ):
        raise ValueError("Different current owner")
    if not mapping or mapping["server_id"] != first["server_id"]:
        raise ValueError("Different current VIOS")
    status, serving = await call(
        "hmc_run_command",
        cmd=f"lshwres -r virtualio --rsubtype scsi --level lpar "
        f"-m {shlex.quote(system)} -F {network._SCSI_FIELDS}",
    )
    if status != "PASS" or not isinstance(serving, str):
        raise ValueError("No serving read")
    _serving(serving, current, inputs.lpar_name, mapping)
    status, ports = await call(
        _PORTS, system_name_or_uuid=system, vios_name=mapping["vios"]
    )
    data["ports"] = ports if status == "PASS" else None


def _differences(before: Inventory, after: Inventory):
    changed = set()
    for kind in ("ports", "groups"):
        left, right = getattr(before, kind), getattr(after, kind)
        if left is not None and right is not None:
            # Compare memberships only where both detailed lists identify the group.
            keys = (
                left.keys() & right.keys()
                if kind == "groups"
                else left.keys() | right.keys()
            )
            changed.update(
                (kind, key) for key in keys if left.get(key) != right.get(key)
            )
    if before.names is not None and after.names is not None:
        names = before.names ^ after.names
        names -= before.disputed_names() | after.disputed_names()
        changed.update(("groups", key) for key in names)
    return changed


def _compare(
    vios, saved, fresh, findings, unreadable, prefix, *, owners, early, own, start
):
    owner_verified = bool(saved) or fresh is not None
    if fresh is None:
        fresh = Inventory()
    baseline = saved.get("baseline", Inventory())
    final = saved.get("final", Inventory())
    if "baseline" not in saved or ("final" not in saved and not early):
        unreadable.append(f"Inspect {vios!r} incomplete ST9 label inventories")

    def describe(kind, key):
        known = {name: str(n) for n, name in owners.server_names.items()}
        members = {
            name
            for stage in (*saved.values(), fresh)
            if kind == "groups" and stage.groups and key in stage.groups
            for name in labels._members(stage.groups[key], known)
        }
        detail = f"serving VIOS {vios!r} {kind} {_printed(kind, key)!r}"
        return f"{detail} observed members {sorted(members)}" if members else detail

    _prefix(findings, prefix, describe if owner_verified else None)
    for phase, stage in (*saved.items(), ("current", fresh)):
        for key in sorted(stage.disputed_names()):
            unreadable.append(f"Inspect {phase} {describe('groups', key)}")
    current = _differences(baseline, fresh)
    saved_only = _differences(baseline, final) | _differences(final, fresh)
    probe = ""
    if len(unreadable) > start or saved_only - current:
        # Something else has already made this exit 2. Leave out no name.
        for pair in combinations((*saved.values(), fresh), 2):
            saved_only |= _differences(*pair)
        if left := _listed(own - current):
            unreadable.append(f"Inspect {vios!r} {left}: ST9 may have changed them")
    elif ("ports", network.ABSENT_PORT) in own:
        probe = f" ST9 also tried to label port {network.ABSENT_PORT!r}."
    for kind, key in sorted(current):
        findings.append(
            Finding(
                "FC-port label off its original"
                if kind == "ports"
                else "vFC group off baseline",
                describe(kind, key),
                "Inspect the private baseline and current inventory."
                + (probe if kind == "ports" else ""),
            )
        )
    for kind, key in sorted(saved_only - current - own):
        unreadable.append(f"Inspect {describe(kind, key)} against saved observations")


async def _scan(call, inputs):
    system = inputs.system_name
    status, rows = await call(_GROUPS, system_name_or_uuid=system)
    groups = rows if status == "PASS" and isinstance(rows, list) else None
    names = {
        str(network.group_name(row)) for row in groups or [] if isinstance(row, dict)
    }
    text = ""
    if inputs.stages and _selector(system):
        status, reply = await call("hmc_run_command", cmd=group_listing(system))
        if status == "PASS" and isinstance(reply, str):
            text = reply
            names.update(
                row["name"]
                for row in network._csv_rows(text, "name,resource") or []
                if row["resource"] == "vfc"
            )
    left = sorted(n for n in names if n.startswith(network.LABEL_PREFIX))
    return {"groups": groups, "names": text}, left


def _prefix(findings, left, describe=None):
    if left:
        detail = (
            ", ".join(describe("groups", n) for n in left) if describe else str(left)
        )
        findings.append(
            Finding(
                "vFC group label left",
                f"Run prefix on {detail}",
                "Inspect group names and membership on the managed system.",
            )
        )


def _skip_evidence(inputs, first, unreadable):
    try:
        return _skip_sequence(inputs, first["vios"] if first else None)
    except ValueError as error:
        unreadable.append(str(error))
        return None, set(), []


async def check(call, inputs, owners, mapping, *, mappings, findings, unreadable):
    start = len(unreadable)
    data, prefix = await _scan(call, inputs)
    first = mappings[0] if mappings else None
    reason, failed, attempt = _skip_evidence(inputs, first, unreadable)
    if not inputs.stages:
        unverified(inputs, unreadable)
        return _prefix(findings, prefix)
    if not first:
        unreadable.append("Missing original ST9 label mapping")
        unverified(inputs, unreadable)
        return _prefix(findings, prefix)
    try:
        original = _owners(inputs, _original_reads(inputs))
    except ValueError:
        unreadable.append("Disputed original ST9 label owners")
        unverified(inputs, unreadable)
        return _prefix(findings, prefix)
    saved = _saved(
        inputs, original, [m for m in mappings if m], unreadable, failed=failed
    )
    if reason and not _proven_skip(inputs, saved, first, reason, failed):
        unreadable.append(f"Inspect {first['vios']!r} disputed ST9 label skip")
    fresh = None
    try:
        await _fresh(
            call, inputs, data, owners, mapping, original=original, first=first
        )
    except ValueError:
        unreadable.append(
            f"Inspect {first['vios']!r} current ST9 label owners and mapping slots"
        )
    else:
        fresh = _inventory(data, owners, mapping, "current", unreadable)
    if attempt:
        _check_attempt(
            inputs, saved, first, attempt, fresh=fresh, unreadable=unreadable
        )
    own = set()
    if saved or fresh:
        run_labels = _run_labels(inputs, saved, fresh, first["vios"])
        own = _targets(inputs, saved, fresh, first, run_labels)
        for name in sorted(run_labels) if fresh and own else ():
            if _held(data["names"], name):
                unreadable.append(
                    f"Inspect {first['vios']!r} current group names: "
                    f"a group of another kind holds {name!r} or '{name}-r'"
                )
    else:
        unverified(inputs, unreadable)
    _compare(
        first["vios"],
        saved,
        fresh,
        findings,
        unreadable,
        prefix,
        owners=original,
        early=reason == _UNAVAILABLE,
        own=own,
        start=start,
    )
