"""Independent inventory witnesses for the ST9 label exercise."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent
from live_test import network_labels as labels
from live_test import network_rest
from live_test.arms import network
from live_test.recovery.common import Finding

_PORTS = "hmc_list_vios_fc_port_labels"
_GROUPS = "hmc_list_vios_vfc_group_labels"
_SET = "hmc_set_vios_fc_port_label"
_SAVED_TYPES = (str, dict, list)
_UNAVAILABLE = "unverified label inventories or owners"
_UNSAFE = "unsafe or unavailable label baseline"
_GROUP_CHECK = "network baseline compare (vFC group labels)"
_PROBES = ("hmc_get_system", "hmc_get_lpar", "hmc_list_lpars", "hmc_list_vios")
_ORIGINAL = (
    *_PROBES[:2],
    "hmc_list_lpars (paired owners)",
    "hmc_list_vios (trunk adapters)",
)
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
        return None, set()
    if not inputs.stages:
        raise ValueError("Missing ST9 label inventory")
    reason = _skip_reason(records)
    if reason is None:
        return None, set()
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
    return reason, failed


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
        raise ValueError("ST9 label skip outside the post-adapter stage")
    before = [
        row.get("tool") for row in inputs.history[:start] if isinstance(row, dict)
    ]
    if any(tool not in before for tool in _ORIGINAL) or any(
        isinstance(row, dict)
        and row.get("tool")
        in (network.network_mappings.BASELINE, network.network_mappings.AFTER)
        for row in inputs.history[start:]
    ):
        raise ValueError("ST9 label skip precedes ownership checks")
    if any(
        isinstance(tool, str)
        and (
            tool.startswith("network baseline compare (")
            or tool.endswith((" (final)", ", final)"))
        )
        for tool in before
    ):
        raise ValueError("ST9 label skip follows final comparisons")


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
    if not (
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
    except (TypeError, ValueError):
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


def _warning(row, mapping, ports, name):
    if not _record(row, "FAIL", "failed") or not isinstance(row["data"], str):
        return False
    port = next(iter(ports), "")
    if not name:
        # Without a VLAN witness only the shape is checkable, never a collision.
        match = re.search(r"vFC group labels '(hmcl-[0-9a-f]{8})'", row["data"])
        name = match[1] if match else network.LABEL_PREFIX + "0" * 8
    expected = _guidance(mapping, port, name)
    if len(expected) > 300:
        expected = (
            f"MANUAL RECOVERY REQUIRED: inspect VIOS partition {mapping['server_id']} "
            "label inventories (read full identifiers from the private baseline and final rows)"
        )
    return row["data"] == expected


def _comparison(row, same):
    if same:
        return _data(row) == "None"
    return (
        _record(row, "FAIL", "failed")
        and row["data"] == "inspect the baseline and final label inventories"
    )


def _occupied(stage, name):
    if not name:
        return False
    lines = _lines(_data(stage.get("names")))
    rows = network._csv_rows(lines, "name,resource")
    return any(
        row["resource"] != "vfc" and row["name"] in (name, name + "-r")
        for row in rows or []
    )


def _proven_skip(inputs, saved, mapping, reason, failed):
    warnings = [
        i
        for i, row in enumerate(inputs.history)
        if isinstance(row, dict) and row.get("tool") == "network round trip"
    ]
    if reason == _UNAVAILABLE and warnings:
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
    return _confirm_final(inputs, baseline, saved.get("final"), mapping, name, warnings)


def _confirm_final(inputs, baseline, final, mapping, name, warnings):
    if not final or _occupied(inputs.stages["final"], name):
        return False
    index = inputs.history.index(inputs.stages["final"]["serving"])
    if warnings != ([] if final == baseline else [index + 3]):
        return False
    if warnings and not _warning(
        inputs.history[warnings[0]], mapping, baseline.ports, name
    ):
        return False
    return _comparison(
        inputs.history[index + 1], baseline.ports == final.ports
    ) and _comparison(inputs.history[index + 2], baseline.groups == final.groups)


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


def _compare(vios, saved, fresh, findings, unreadable, prefix, *, owners, early):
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
        detail = f"serving VIOS {vios!r} {kind} {key!r}"
        return f"{detail} observed members {sorted(members)}" if members else detail

    _prefix(findings, prefix, describe if owner_verified else None)
    for phase, stage in (*saved.items(), ("current", fresh)):
        for key in sorted(stage.disputed_names()):
            unreadable.append(f"Inspect {phase} {describe('groups', key)}")
    current = _differences(baseline, fresh)
    for kind, key in sorted(current):
        findings.append(
            Finding(
                "FC-port label off its original"
                if kind == "ports"
                else "vFC group off baseline",
                describe(kind, key),
                "Inspect the private baseline and current inventory.",
            )
        )
    saved_only = _differences(baseline, final) | _differences(final, fresh)
    for kind, key in sorted(saved_only - current):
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
        return None, set()


async def check(call, inputs, owners, mapping, *, mappings, findings, unreadable):
    data, prefix = await _scan(call, inputs)
    first = mappings[0] if mappings else None
    reason, failed = _skip_evidence(inputs, first, unreadable)
    if not inputs.stages:
        return _prefix(findings, prefix)
    if not first:
        unreadable.append("Missing original ST9 label mapping")
        return _prefix(findings, prefix)
    try:
        original = _owners(inputs, _original_reads(inputs))
    except ValueError:
        unreadable.append("Disputed original ST9 label owners")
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
    _compare(
        first["vios"],
        saved,
        fresh,
        findings,
        unreadable,
        prefix,
        owners=original,
        early=reason == _UNAVAILABLE,
    )
