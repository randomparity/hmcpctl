"""The approved network target, and the check that fresh readings show it."""

from __future__ import annotations

import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated

from capability_evidence.schema import unique_pairs
from pydantic import BaseModel, ConfigDict, Field

from hmcpctl._resource_uuid import ResourceUUID, resource_uuid_key
from live_test import network_rest
from live_test.network_rest import (
    NETWORK,
    SWITCH,
    SYSTEM,
    _mapping,
    _number,
    _path,
    _text,
)

from .results import entries, resource

SETTING = "LIVE_TEST_NETWORK_TARGET_JSON"


class Refused(ValueError):
    """The readings do not show the approved target."""


class Target(BaseModel):
    """What the operator approved for one run."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    hmc_uuid: ResourceUUID
    system_name: Annotated[str, Field(min_length=1)]
    system_uuid: ResourceUUID
    partition_name: Annotated[str, Field(min_length=1)]
    partition_uuid: ResourceUUID
    switch_id: Annotated[int, Field(ge=0)]
    vlan_id: Annotated[int, Field(ge=1, le=4094)]


@dataclass(frozen=True)
class Readings:
    """The data of each read as its tool returned it; None for one that failed."""

    #: `hmc_get_console_info`
    console: object
    #: `hmc_get_system`
    system: object
    #: `lssyscfg -r lpar` rows: name, lpar_id, state, resource_config
    rows: object
    #: `hmc_get_lpar`
    client: object
    #: `hmc_list_lpars`, `hmc_list_vios`, `hmc_list_virtual_switches`
    #: and `hmc_list_virtual_networks`
    lpars: object
    vioses: object
    switches: object
    networks: object


def configured(text: str) -> Target | None:
    """The approved target; None when the setting is empty."""
    if not text:
        return None
    try:
        return Target.model_validate(json.loads(text, object_pairs_hook=unique_pairs))
    except ValueError:
        raise ValueError(
            f"{SETTING} must be one JSON object with exactly these keys, each once "
            f"and valid: {', '.join(Target.model_fields)}"
        ) from None


@contextmanager
def _reading(name: str) -> Generator[None]:
    """Turn a bad value in one reading into a refusal that names the reading."""
    try:
        yield
    except ValueError as error:
        raise Refused(f"{name}: {error}") from None


def _expect(what: str, found: object, approved: object) -> None:
    if found != approved:
        raise ValueError(f"{what} is {found!r}, approved {approved!r}")


def _expect_uuid(found: object, approved: str) -> None:
    _expect("UUID", resource_uuid_key(found), resource_uuid_key(approved))


def _inactive_row(rows: object, name: str) -> str:
    """The partition ID of the one applied, inactive `lssyscfg` row."""
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("not exactly one row")
    row = _mapping(rows[0])
    _expect("name", row.get("name"), name)
    _expect("state", row.get("state"), "Not Activated")
    _expect("resource_config", row.get("resource_config"), "1")
    return str(_number(row.get("lpar_id")))


def _listed(data: object, kind: str, system: str, field: str) -> dict[str, int]:
    """UUID -> the numeric *field* of each entry, from a whole listing."""
    if not isinstance(data, list):
        raise ValueError("not a complete listing")  # noqa: TRY004 - bad HMC data
    listed: dict[str, int] = {}
    for entry in map(_mapping, data):
        identity = resource_uuid_key(entry.get("UUID"))
        if identity in listed:
            raise ValueError(f"UUID {identity} is listed twice")
        if entry.get("link") is not None:
            _expect_uuid(_path(entry["link"], kind, ((SYSTEM, system),)), identity)
        listed[identity] = _number(resource(entry).get(field), slot=True)
    return listed


def _switches(data: object, target: Target) -> dict[int, str]:
    """Switch ID -> UUID, once the approved ID is known to exist once."""
    switches: dict[int, str] = {}
    for identity, number in _listed(
        data, SWITCH, target.system_uuid, "SwitchID"
    ).items():
        if number in switches:
            raise ValueError(f"switch {number} is listed twice")
        switches[number] = identity
    if target.switch_id not in switches:
        raise ValueError(f"approved switch {target.switch_id} is not listed")
    return switches


def _trunks(fields: Mapping[str, object]) -> list[object]:
    group = _mapping(fields.get("TrunkAdapters"))
    # A lone child element parses as a mapping, several as a list, none as no key.
    trunks = group.get("TrunkAdapter", [])
    return trunks if isinstance(trunks, list) else [trunks]


def _trunked(
    vios: Mapping[str, object], switches: dict[int, str], system: str
) -> set[int]:
    """The switch IDs of one VIOS's trunk adapters, each checked against its owner."""
    owner = _number(vios.get("PartitionID"))
    slots: set[int] = set()
    found: set[int] = set()
    for trunk in map(_mapping, _trunks(vios)):
        slot = _number(trunk.get("VirtualSlotNumber"), slot=True)
        if slot in slots:
            raise ValueError(f"slot {slot} is listed twice")
        slots.add(slot)
        _expect(f"slot {slot} owner", _number(trunk.get("LocalPartitionID")), owner)
        switch, linked = network_rest.switch_of(trunk, "TrunkAdapter", system)
        if switches.get(switch) != linked:
            raise ValueError(f"slot {slot} names switch {switch} but links another")
        found.add(switch)
    return found


def check_system(name: str, system: str, data: object) -> None:
    """Raise Refused unless a fresh `hmc_get_system` reply shows this name and UUID."""
    with _reading("system"):
        fields = resource(_mapping(data))
        _expect("name", _text(fields.get("SystemName")), name)
        _expect_uuid(network_rest.system_identity(data, name), system)


def check_switch(target: Target, listing: object, verified: str) -> None:
    """Raise Refused unless the approved switch ID still names the verified switch."""
    with _reading("switch listing"):
        found = _switches(listing, target)[target.switch_id]
        _expect(f"switch {target.switch_id} UUID", found, verified)


def check_partition(
    rows: object,
    data: object,
    *,
    system: tuple[str, str],
    partition: tuple[str, str, str],
) -> None:
    """Raise Refused unless fresh reads show this partition inactive and applied.

    *system* is its name and UUID, *partition* its name, UUID and partition ID.
    """
    name, identity, number = partition
    with _reading("partition state"):
        _expect("partition ID", _inactive_row(rows, name), number)
    with _reading("partition"):
        _expect_uuid(
            network_rest.client_identity(data, *system, name, number), identity
        )


def check(target: Target, seen: Readings) -> str:
    """Raise Refused at the first reading that does not show the approved target.

    Returns the UUID of the approved switch, for `check_switch`.
    """
    name, system = target.system_name, target.system_uuid
    with _reading("HMC console"):
        _expect_uuid(_mapping(seen.console).get("UUID"), target.hmc_uuid)
    check_system(name, system, seen.system)
    client = target.partition_name
    with _reading("partition state"):
        number = _inactive_row(seen.rows, client)
    with _reading("partition listing"):
        none = {"entries": [], "unreadable_systems": []}
        owners = network_rest.owners(name, system, client, seen.lpars, none)
        _expect_uuid(owners.client, target.partition_uuid)
        _expect("partition ID", str(owners.number), number)
    with _reading("partition"):
        _expect_uuid(
            network_rest.client_identity(seen.client, name, system, client, number),
            target.partition_uuid,
        )
    with _reading("VIOS listing"):
        network_rest.owners(name, system, client, seen.lpars, seen.vioses)
    with _reading("switch listing"):
        switches = _switches(seen.switches, target)
    trunked: set[int] = set()
    for vios in map(resource, entries(seen.vioses)):
        with _reading(f"trunk adapters of VIOS {vios.get('PartitionName')}"):
            trunked |= _trunked(vios, switches, system)
    with _reading("trunk adapters"):
        if target.switch_id not in trunked:
            raise ValueError(f"none is on approved switch {target.switch_id}")
    with _reading("network listing"):
        networks = _listed(seen.networks, NETWORK, system, "NetworkVLANID")
        for identity, vlan in networks.items():
            if vlan == target.vlan_id:
                raise ValueError(f"network {identity} uses approved VLAN {vlan}")
    return switches[target.switch_id]
