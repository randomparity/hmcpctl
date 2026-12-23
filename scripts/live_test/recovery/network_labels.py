"""Independent inventory witnesses for the ST9 label exercise."""

from __future__ import annotations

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
    "hmc_run_command (vSCSI adapters, label owners, ": "serving",
    **{f"{tool} (label owners, ": tool for tool in _PROBES},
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


def _data(row):
    if (
        not row
        or type(row.get("subtask")) is not int
        or row["subtask"] != network.SUBTASK
        or row.get("status") != "PASS"
        or row.get("result") != "observed"
        or row.get("note")
    ):
        return None
    return row.get("data")


def _owners(inputs, entries):
    system, client, lpars, vioses = entries
    name, lpar = inputs.system_name, inputs.lpar_name
    uuid = network_rest.system_identity(system, name)
    owners = network_rest.owners(name, uuid, lpar, lpars, vioses)
    target = network_rest.client_identity(client, name, uuid, lpar, str(owners.number))
    if resource_uuid_key(target) != owners.client:
        raise ValueError("Wrong ST9 client")
    return replace(owners, system=resource_uuid_key(uuid))


def _original(inputs):
    rows = (row for row in inputs.history if isinstance(row, dict))
    saved = {}
    for row in rows:
        name = row.get("tool")
        if name in _ORIGINAL:
            if name in saved:
                raise ValueError("Duplicate ST9 owner")
            saved[name] = _data(row)
    return _owners(inputs, [saved.get(tool) for tool in _ORIGINAL])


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


def _names(text):
    rows = network._csv_rows(text, "name,resource")
    projection = {r["name"]: r for r in rows or [] if r["resource"] == "vfc"}
    # No valid group name contains NUL. Collision proof is separate.
    labels.confirm_groups(projection, rows, "\0")
    return set(projection)


def _inventory(data, owners, mapping, phase, unreadable):
    checks = {
        "ports": lambda: labels.ports(
            data["ports"], mapping["vios"], mapping["server_id"]
        ),
        "groups": lambda: labels.groups(data["groups"], owners),
        "names": lambda: _names(data["names"]),
    }
    result = Inventory()
    for key, check in checks.items():
        try:
            setattr(result, key, check())
        except (TypeError, ValueError):
            unreadable.append(f"Inspect {mapping['vios']!r} {phase} {key}")
    if result.groups is not None and result.names is None:
        result.names = set(result.groups)
    return result


def _saved(inputs, original, mappings, unreadable):
    result = {}
    for phase, rows in inputs.stages.items():
        data = {key: _data(rows.get(key)) for key in _READS.values()}
        try:
            owners = _owners(inputs, [data[k] for k in _PROBES])
            if owners != original:
                raise ValueError("Changed owner")
            clients = _serving(
                _lines(data["serving"]), owners, inputs.lpar_name, mappings[0]
            )
        except ValueError:
            unreadable.append(
                f"Disputed ST9 label owners or mapping slots for "
                f"{mappings[0]['vios']!r} at {phase!r}"
            )
            continue
        if any(not _matches(owners, clients, later) for later in mappings[1:]):
            unreadable.append(
                f"Inspect {mappings[0]['vios']!r} later ST9 mapping slots at {phase!r}"
            )
        data["names"] = _lines(data["names"])
        result[phase] = _inventory(data, owners, mappings[0], phase, unreadable)
    return result


async def _fresh(call, inputs, data, current, mapping):
    system = inputs.system_name
    if current is None or mapping is None or not _selector(system):
        raise ValueError("Missing fresh evidence")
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


def _compare(vios, saved, fresh, findings, unreadable, prefix, *, owners):
    owner_verified = bool(saved) or fresh is not None
    if fresh is None:
        fresh = Inventory()
    baseline = saved.get("baseline", Inventory())
    final = saved.get("final", Inventory())
    if not {"baseline", "final"} <= saved.keys():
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


async def check(call, inputs, owners, mapping, *, mappings, findings, unreadable):
    data, prefix = await _scan(call, inputs)
    if not inputs.stages:
        return _prefix(findings, prefix)
    if not mappings or not mappings[0]:
        unreadable.append("Missing original ST9 label mapping")
        return _prefix(findings, prefix)
    first = mappings[0]
    try:
        original = _original(inputs)
    except ValueError:
        unreadable.append("Disputed original ST9 label owners")
        return _prefix(findings, prefix)
    saved = _saved(inputs, original, [m for m in mappings if m], unreadable)
    fresh = None
    try:
        if (
            owners is None
            or replace(owners, system=resource_uuid_key(owners.system)) != original
        ):
            raise ValueError("Different current owner")
        if not mapping or mapping["server_id"] != first["server_id"]:
            raise ValueError("Different current VIOS")
        await _fresh(call, inputs, data, owners, mapping)
    except ValueError:
        unreadable.append(
            f"Inspect {first['vios']!r} current ST9 label owners and mapping slots"
        )
    else:
        fresh = _inventory(data, owners, mapping, "current", unreadable)
    _compare(first["vios"], saved, fresh, findings, unreadable, prefix, owners=original)
