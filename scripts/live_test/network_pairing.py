"""What ST9 requires of a storage adapter's REST and native listings together.

Its inputs have passed `network_rest` and `network_native`. It keeps no arm state.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client.client_contracts import validate_storage_adapter_type
from hmcpctl.operations.virtualization.adapters import paired_identity
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent
from live_test.network_rest import FC, SCSI, Owners

#: What the captured replies always hold (ADR 0374). The REST reader checks the values.
_REQUIRED = {"LocalPartitionID", "ConnectingPartition"}
Rows = Sequence[Mapping[str, str]]


class Disagreement(ValueError):
    """The two listings do not show the same owners, slots or ports."""


@dataclass(frozen=True)
class Adapter:
    """One client adapter as both listings show it."""

    slot: str
    server: tuple[str, str]  # VIOS number, server slot
    ports: frozenset[str]  # the REST pair, or nothing
    native_ports: frozenset[str]  # fewer than two prove no pair
    uuid: str = field(compare=False)  # as REST spells it, for requests


@dataclass(frozen=True)
class Agreed:
    """What both listings show for the client partition and its serving VIOS."""

    adapters: dict[str, Adapter]  # by UUID key
    server_slots: dict[str, str]  # assigned to the client -> the client slot named

    @property
    def slot(self) -> str | None:
        """The lowest server slot assigned to the client, never one open to any."""
        return min(self.server_slots, key=int, default=None)


def _native_ports(value: str | None) -> frozenset[str]:
    if value is None:
        return frozenset()
    tokens = value.casefold().split(",")
    ports = frozenset(tokens)
    if len(ports) != len(tokens) or len(ports) > 2:
        raise Disagreement("native ports are not one pair")
    if not all(re.fullmatch(r"[0-9a-f]{16}", port) for port in ports):
        raise Disagreement("native ports are malformed")
    return ports


def _adapter(kind: str, uuid: str, fields: Mapping, row: Mapping[str, str]) -> Adapter:
    slot = row["slot_num"]
    if not _REQUIRED <= fields.keys():
        raise Disagreement(f"client slot {slot}: REST does not name both partitions")
    shown = paired_identity(fields, validate_storage_adapter_type(kind))
    rest = str(shown["remote_partition_id"]), str(shown["remote_slot"])
    native = row["remote_lpar_id"], row["remote_slot_num"]
    if rest != native:
        raise Disagreement(
            f"client slot {slot}: server end {'/'.join(rest)} in REST, "
            f"{'/'.join(native)} in the native listing"
        )
    ports = frozenset(shown.get("wwpns") or ())
    listed = _native_ports(row.get("wwpns")) if kind == FC else frozenset()
    if (ports or len(listed) == 2) and not listed <= ports:
        raise Disagreement(f"client slot {slot}: the two listings show other ports")
    return Adapter(slot, rest, ports, listed, uuid)


def _server_slots(
    kind: str, owners: Owners, client: str, vios: str, rows: Rows
) -> dict[str, str]:
    allowed = {vios} if kind == SCSI else {str(number) for number in owners.servers}
    slots = {}
    for row in rows:
        if row["adapter_type"] != "server" or row["remote_lpar_id"] != client:
            continue
        if row["lpar_id"] not in allowed:
            raise Disagreement(f"partition {row['lpar_id']} also serves the client")
        if row["lpar_id"] == vios:
            slots[row["slot_num"]] = row["remote_slot_num"]
    return slots


def _ports_unshared(adapters: Mapping[str, Adapter], client: str, rows: Rows) -> None:
    """No port of the client's pairs may be in another adapter's complete pair."""
    ours = [port for adapter in adapters.values() for port in adapter.ports]
    foreign = {
        port
        for row in rows
        if row["lpar_id"] != client
        if len(pair := (row.get("wwpns") or "").casefold().split(",")) == 2
        for port in pair
    }
    if len(set(ours)) != len(ours) or foreign.intersection(ours):
        raise Disagreement("two adapters show the same port")


def compare(
    kind: str,
    owners: Owners,
    client: tuple[str, str],
    vios: tuple[str, str],
    rows: Rows,
    listed: Mapping[str, Mapping],
) -> Agreed:
    """Return what the native *rows* and the REST adapters *listed* agree on.

    *client* and *vios* are the native number and exact name of the test partition and
    of its serving VIOS. Raises Disagreement.
    """
    known = [(str(number), name) for number, name in owners.server_names.items()]
    if (
        client[0] != str(owners.number)
        or vios not in known
        or not _virtual_slots_consistent(rows, known_partitions=[*known, client])
    ):
        raise Disagreement("the partition names or numbers differ")
    server_slots = _server_slots(kind, owners, client[0], vios[0], rows)
    native = {
        row["slot_num"]: row
        for row in rows
        if row["adapter_type"] == "client" and row["lpar_id"] == client[0]
    }
    rest = {str(item[1]["VirtualSlotNumber"]): item for item in listed.items()}
    if alone := native.keys() ^ rest.keys():
        slots = ", ".join(sorted(alone, key=int))
        raise Disagreement(f"client slots in one listing only: {slots}")
    adapters = {
        resource_uuid_key(uuid): _adapter(kind, uuid, fields, native[slot])
        for slot, (uuid, fields) in rest.items()
    }
    _ports_unshared(adapters, client[0], rows)
    return Agreed(adapters, server_slots)


def added(
    kind: str,
    before: Agreed,
    after: Agreed,
    created: Mapping,
    server: tuple[str, str],
) -> str:
    """Return the listed UUID of the run's own adapter, or raise Disagreement.

    *created* is the checked creation reply and *server* the requested server end.
    """
    key = resource_uuid_key(created["UUID"])
    found = after.adapters.get(key)
    others = {other: value for other, value in after.adapters.items() if other != key}
    if found is None or others != before.adapters:
        raise Disagreement(
            "the listings do not show the new adapter as the only change"
        )
    if after.server_slots != before.server_slots:
        raise Disagreement("the server slots assigned to the client changed")
    fields = created["Resource"]
    reply = paired_identity(fields, validate_storage_adapter_type(kind))
    claimed = str(reply["remote_partition_id"]), str(reply["remote_slot"])
    if (fields["VirtualSlotNumber"], claimed) != (found.slot, server) or (
        found.server != server
    ):
        raise Disagreement("the creation reply shows another slot or server end")
    if kind == FC and not (
        len(found.native_ports) == 2 and found.ports == frozenset(reply["wwpns"] or ())
    ):
        raise Disagreement("the new adapter's port pair is incomplete or differs")
    return found.uuid
