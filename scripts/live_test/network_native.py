"""The check ST9 makes on a native vSCSI or vFC listing before it uses a row."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Mapping

from hmcpctl.ssh.io_inventory import _virtual_slots_consistent

#: A remote end open to any partition or slot. 65535 is never taken for a real one.
_OPEN = ("any", "65535")
#: Each numeric field and its lowest value.
_FIELDS = {"lpar_id": 1, "slot_num": 0, "remote_lpar_id": 1, "remote_slot_num": 0}
#: How `hmc_list_fc_ports` refuses a listing whose rows it cannot return.
_REFUSALS = (
    "Malformed Fibre Channel inventory CSV",
    "Missing or repeated Fibre Channel inventory field",
    "Blank Fibre Channel inventory, expected records or no-results message",
    "Invalid or contradictory Fibre Channel slot inventory",
)


class BadListing(ValueError):
    """A native listing has a malformed row, or rows that contradict each other."""


def refused(message: str) -> bool:
    """Whether a failed vFC read means a bad listing, not an unavailable one."""
    return message.endswith(_REFUSALS)


def _bounded(field: str, value: object) -> bool:
    if field.startswith("remote_") and value in _OPEN:
        return True
    return (
        isinstance(value, str)
        and re.fullmatch(r"0|[1-9][0-9]{0,4}", value) is not None
        and _FIELDS[field] <= int(value) < 65535
    )


def _competes(
    row: Mapping[str, str],
    local: Mapping[tuple[str, str], Mapping[str, str]],
    claimed: set[tuple[str, str]],
) -> bool:
    """Whether the endpoint a row names belongs to another row."""
    endpoint = row["remote_lpar_id"], row["remote_slot_num"]
    if set(endpoint) & set(_OPEN):
        return False
    peer = local.get(endpoint)
    repeated = endpoint in claimed
    claimed.add(endpoint)
    # Only an open server slot is shared: several clients may name it.
    if repeated and (peer is None or row["adapter_type"] == "server"):
        return True
    if peer is None:
        return False
    return peer["adapter_type"] == row["adapter_type"] or any(
        peer[f"remote_{field}"] not in (row[field], *_OPEN)
        for field in ("lpar_id", "slot_num")
    )


def checked(rows: object, added: tuple[str, str] | None = None) -> list[dict[str, str]]:
    """Return a whole listing unchanged, or raise BadListing naming its first bad row.

    *added* is the partition name and slot of the client adapter that the run itself
    just added. That one may name a server slot which already has its own client.
    """
    if not isinstance(rows, list):
        raise BadListing("blank, or a line without the requested columns")
    for number, row in enumerate(rows, 1):
        if not isinstance(row, Mapping):
            raise BadListing(f"row {number} is not a record")
        for field in _FIELDS:
            value = row.get(field)
            if not _bounded(field, value):
                raise BadListing(f"row {number}: {field} {str(value)[:20]!r}")
    if not _virtual_slots_consistent(rows):
        number = bisect_left(
            range(len(rows)),
            True,
            key=lambda last: not _virtual_slots_consistent(rows[: last + 1]),
        )
        raise BadListing(f"row {number + 1} is malformed or contradicts an earlier row")
    local = {(row["lpar_id"], row["slot_num"]): row for row in rows}
    claimed: set[tuple[str, str]] = set()
    for number, row in enumerate(rows, 1):
        own = (row["lpar_name"], row["slot_num"]) == added
        if not (own and row["adapter_type"] == "client") and _competes(
            row, local, claimed
        ):
            raise BadListing(f"row {number} competes for the endpoint it names")
    return rows
