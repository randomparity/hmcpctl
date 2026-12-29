"""Create and delete one approved disposable LPAR. Read docs/live-testing.md first."""

from __future__ import annotations

import argparse
import asyncio
import csv
import logging
import math
import os
import re
import shlex
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import api  # noqa: E402 - install the executable's warning filter first
from hmcpctl._api_xml import _entry, _feed, _payload, _root, scalar  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.client import _network_response as net  # noqa: E402
from hmcpctl.client._response_text import observed_payload  # noqa: E402
from hmcpctl.client.discovery import _href  # noqa: E402 - install the warning filter first
from hmcpctl.client.discovery import _one as optional_element  # noqa: E402
from hmcpctl.client.volume_group_inventory import (  # noqa: E402
    _ATOM,
    _UOM,
    _entry_key,
    _parent,
    _path,
    _reference,
)
from hmcpctl.config import HMCConfig, _resolved_profile_fields, load_config_document  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.documents.native_records import build_attribute_record  # noqa: E402
from hmcpctl.errors import HMCError, HMCTransportError  # noqa: E402
from hmcpctl.operations.lpar.ownership import (  # noqa: E402
    _STAMP_PREFIX,
    _observe_mutation_owner,
    _OwnerWitness,
    parse_lpar_ownership_owner,
)
from hmcpctl.ssh.description_validation import validate_lpar_description  # noqa: E402
from hmcpctl.ssh.install import validate_hmc_name  # noqa: E402
from hmcpctl.ssh.lpar import _compose_lpar_ownership_description  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.xmlutil import localname, require_element_content  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "SSLKEYLOGFILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
}


TYPES = {"aixlinux": "AIX/Linux", "os400": "OS400", "vioserver": "Virtual IO Server"}


class Precondition(ValueError):
    """Local approval, configuration or attribution is insufficient."""


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise Precondition("Check the documented required arguments")


class StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise Precondition("Supply each resource argument exactly once")
        setattr(namespace, self.dest, values)


def tested_commit() -> str:
    if any(name.upper().startswith("GIT_") for name in os.environ):
        raise Precondition("Remove Git environment overrides before attribution")
    if Path(api.__file__).resolve() != ROOT / "src/hmcpctl/api.py":
        raise Precondition("Install this checkout with just setup")

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout

    if git("status", "--porcelain", "--untracked-files=all"):
        raise Precondition("Use a clean committed checkout")
    commit = git("rev-parse", "--verify", "HEAD").strip()
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise Precondition("Cannot attribute the tested commit")
    return commit


def require(condition: object) -> None:
    if not condition:
        raise ValueError("Reconcile the approved targets and observations privately")


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = SafeParser(description=__doc__, allow_abbrev=False)
    for flag in (
        "profile",
        "hmc-host",
        "system",
        "system-uuid",
        "lpar",
        "caller",
        "cpus",
        "memory-mib",
    ):
        parser.add_argument("--" + flag, required=True, action=StoreOnce)
    parser.add_argument("--approve-write", required=True, action="count")
    args = parser.parse_args(argv)
    for key, value in vars(args).items():
        if isinstance(value, str):
            validate_hmc_name(value, key)
            require(value.isprintable() and value.strip() == value)
    resource_uuid_key(args.system_uuid)
    require(
        not is_uuid(args.system) and not is_uuid(args.lpar) and args.approve_write == 1
    )
    for field in ("cpus", "memory_mib"):
        value = getattr(args, field)
        require(re.fullmatch("[1-9][0-9]*", value))
        setattr(args, field, int(value))
    return args


def configuration(args: argparse.Namespace) -> HMCConfig:
    require(
        not any(
            key.upper().startswith("HMC_") or key.upper() in OVERRIDES
            for key in os.environ
        )
    )
    document = load_config_document()
    fields = _resolved_profile_fields(document.data, document.path, args.profile)
    # Boolean true would otherwise become port 1 or a one-second timeout.
    for key in ("port", "timeout", "ssh_timeout"):
        require(not isinstance(fields.get(key), bool))
    config = HMCConfig.from_mapping(fields)
    for timeout in (config.timeout, config.ssh_timeout):
        require(math.isfinite(timeout) and timeout > 0)
    require(
        config.host == args.hmc_host
        and "port" in config.model_fields_set
        and config.verify_ssl
        and config.ssh_verify_host_key
    )
    require(1 <= config.port <= 65535)
    config.validate_credentials()
    return config


async def rows(config: HMCConfig, command: str, fields: str) -> list[list[str]]:
    text = await run_hmc_command(
        config, f"{command} -F {fields}", include_stderr=True, max_output_bytes=1 << 20
    )
    lines = text.replace("\r\n", "\n").removesuffix("\n").split("\n")
    # Strict CSV decoding still allows bare quotes inside unquoted fields.
    field = r'(?:[^",]*|"(?:[^"]|"")*")'
    record = re.compile(",".join([field] * len(fields.split(","))))
    data = []
    for line in lines:
        require(line.isprintable() and record.fullmatch(line))
        row = next(csv.reader([line], strict=True))
        require(all(item and item == item.strip() for item in row))
        data.append(row)
    return data


def compare(
    items: api.ResourceListing, system: str, expected: set[tuple[str, str]]
) -> None:
    require(not items.unreadable_systems)
    require(all(resource_uuid_key(row.system_uuid) == system for row in items.entries))
    observed = {(resource_uuid_key(row.uuid), row.name) for row in items.entries}
    require(len(observed) == len(items.entries) and observed == expected)


def check_parents(
    rows_by_parent: list[list[str]], parents: set[tuple[str, str]]
) -> None:
    seen: set[tuple[str, str]] = set()
    for name, number, key, *_ in rows_by_parent:
        require((name, number) in parents and (number, key) not in seen)
        seen.add((number, key))


async def check_controls(
    config: HMCConfig, frame: str, parents: set[tuple[str, str]]
) -> tuple[list[list[str]], list[list[str]]]:
    profiles = await rows(
        config, f"lssyscfg -r prof -m {frame}", "lpar_name,lpar_id,name"
    )
    check_parents(profiles, parents)
    adapters = await rows(
        config,
        f"lshwres -r virtualio --rsubtype eth --level lpar -m {frame}",
        "lpar_name,lpar_id,slot_num,mac_addr,port_vlan_id,vswitch",
    )
    check_parents(adapters, parents)
    for _, _, slot, mac, vlan, _ in adapters:
        require(re.fullmatch("[1-9][0-9]*", slot) and int(slot) <= 65535)
        require(re.fullmatch("[1-9][0-9]*", vlan) and int(vlan) <= 4094)
        require(re.fullmatch("[0-9A-Fa-f]{12}", mac))
        require(int(mac, 16) != 0 and int(mac[:2], 16) & 1 == 0)
    return profiles, adapters


@dataclass
class Result:
    create: str = "FAIL"
    delete: str = "SKIP"
    cleanup: str = "not-needed"


class ControlClient(api.HMCClient):
    """Check the original bounded replies before the facade flattens XML."""

    def __init__(self, config, args, stamp: str, result: Result):
        super().__init__(config)
        self.memory_limits: list[int] = []
        self.system_name = args.system
        self.system = args.system_uuid
        self.name = args.lpar
        self.memory_mib = args.memory_mib
        self.stamp = stamp
        self.result = result
        self.guest: str | None = None
        self.expected: dict[str, str] = {}
        self.inventory: dict[str, tuple[str, str, str]] = {}
        self.profile_identity = None
        self.authorized = False
        self.deleting = False
        self.profile_key: str | None = None

    async def bind(self, args, frame):
        self.key = resource_uuid_key(self.guest)
        name, number, role = self.inventory[self.key]
        require((name, role) == (args.lpar, "aixlinux"))
        [detail] = await rows(
            self.config,
            f"lssyscfg -r lpar -m {frame} --filter lpar_ids={number}",
            "uuid,name,lpar_id,lpar_env,state,default_profile,description",
        )
        uid, *fields, default, stamp = detail
        require(resource_uuid_key(uid) == self.key)
        require(fields == [name, number, role, "Not Activated"])
        require(_STAMP_PREFIX.fullmatch(stamp) and stamp == self.stamp)
        require(
            parse_lpar_ownership_owner(stamp) == (self.config.agent_id or "hmcpctl")
        )
        expected = {
            "PartitionName": name,
            "PartitionID": number,
            "PartitionType": TYPES[role],
            "PartitionState": "not activated",
            "DefaultProfileName": default,
            "Description": stamp,
        }

        require(not self.expected or self.expected == expected)
        self.expected = expected

    async def _system_summaries(self, *, require_complete):
        try:
            summaries = await super()._system_summaries(require_complete=True)
        except HMCError as exc:
            # A name lookup failure can otherwise select an SSH fallback.
            raise ValueError("Cannot confirm the approved system") from exc
        key = resource_uuid_key(self.system)
        by_id = {resource_uuid_key(row["UUID"]): row for row in summaries}
        require(len(by_id) == len(summaries) and key in by_id)
        require(sum(row["SystemName"] == self.system_name for row in summaries) == 1)
        require(
            by_id[key]["SystemName"] == self.system_name
            and by_id[key]["State"] == "operating"
        )
        return summaries

    async def exchange(self, method, path, **kwargs):
        response = await super()._request(method, path, **kwargs)
        net._framing(response)
        require(not {"location", "content-location"}.intersection(response.headers))
        return response

    async def submit(self, path, kwargs):
        require(path == f"/rest/api/uom/ManagedSystem/{self.system}/LogicalPartition")
        require(self.result.cleanup == "not-needed")
        require(len(self.memory_limits) == 3)
        require(
            len(set(self.memory_limits)) == 1
            and self.memory_limits[0] >= self.memory_mib
        )
        self.result.cleanup = "required"
        try:
            response = await self.exchange("PUT", path, **kwargs)
            require(response.status_code in {200, 201})
            await self.receipt(response, path)
        except HMCTransportError:
            await native_inventory(self.config, shlex.quote(self.system_name))
            raise
        except HMCError as exc:
            # Even a rejected response body can carry a fallback-triggering status.
            raise ValueError("Reconcile the REST creation privately") from exc
        return response

    async def receipt(self, response, path):
        root = checked_root(response, path, created=True)
        [(entry, node)] = checked_entries(root, response, "LogicalPartition", path)
        check_placement(node, "LogicalPartition")
        origin = str(response.request.url)
        self.check_system(node, origin)
        self.guest = scalar(node, "PartitionUUID")
        self.key = resource_uuid_key(self.guest)
        require(self.key == _entry_key(entry) and self.key not in self.inventory)
        check_field(node, "Metadata/Atom/AtomID", self.guest)
        current = await native_inventory(self.config, shlex.quote(self.system_name))
        name, number, role = current[self.key]
        require((name, role) == (self.name, "aixlinux"))
        require(current == self.inventory | {self.key: (name, number, role)})
        self.inventory = current
        default = scalar(node, "DefaultProfileName")
        if not default or default != default.strip():
            raise ValueError("Missing or ambiguous default profile")
        require(optional_element(node, UOM_NS, "Description") is None)
        self.expected = {
            "PartitionName": name,
            "PartitionID": number,
            "PartitionType": TYPES[role],
            "PartitionState": "not activated",
            "DefaultProfileName": default,
        }
        self.partition(node, origin)
        self.expected["Description"] = self.stamp

    async def _request(self, method, path, **kwargs):
        if path == "/rest/api/web/Logon":
            return await self.exchange(method, path, **kwargs)
        if method == "PUT":
            return await self.submit(path, kwargs)
        if method == "DELETE":
            require(self.authorized and not self.deleting)
            require(path == f"/rest/api/uom/LogicalPartition/{self.guest}")
            self.deleting = True
            response = await self.exchange(method, path, **kwargs)
            require(response.status_code in {200, 204} and not response.content)
            return response
        require(method == "GET")
        if path.rpartition("/")[0] == "/rest/api/uom/ManagedSystem":
            require(_path(path) == _path("/rest/api/uom/ManagedSystem/" + self.system))
        response = await self.exchange(method, path, **kwargs)
        if "/quick/" not in path:
            self.inspect(response, path)
        return response

    def inspect(self, response, path):
        parts = path.split("/")
        kind = parts[-2] if is_uuid(parts[-1]) else parts[-1]
        root = checked_root(response, path)
        origin = str(response.request.url)
        if kind == "ClientNetworkAdapter":
            # list_adapters validates the network envelope and inventory.
            for link in root.findall(_ATOM + "link"):
                check_link(link, origin, path)
            return
        pairs = checked_entries(root, response, kind, path)
        if kind == "ManagedSystem":
            [(entry, node)] = pairs
            require(_entry_key(entry) == resource_uuid_key(self.system))
            identifier = entry.find(_ATOM + "id").text
            require(identifier == identifier.strip())
            check_field(node, "State", "operating", required=True)
            check_field(node, "Metadata/Atom/AtomID", self.system)
            check_related(node, origin, _path(path))
            self.memory_limits.append(system_memory(node))
        for _, node in pairs:
            check_placement(node, kind)
            self.check_system(node, origin)
        if kind in {"LogicalPartition", "VirtualIOServer"}:
            self.partitions(pairs, kind, origin, collection=parts[-1] == kind)
        if kind == "LogicalPartitionProfile":
            [(entry, node)] = pairs
            self.profile(node, _entry_key(entry))

    def check_system(self, node, origin):
        metadata = optional_element(node, UOM_NS, "Metadata")
        if metadata is not None:
            net._metadata(metadata)
        check_field(
            node,
            "SystemName",
            self.system_name,
            required=node.tag == _UOM + "ManagedSystem",
        )
        check_field(node, "SystemUUID", self.system)
        check_field(node, "IsOperationInProgress", "false")
        if optional_element(node, UOM_NS, "AssociatedManagedSystem") is not None:
            _parent(
                node,
                "AssociatedManagedSystem",
                origin,
                _path("/rest/api/uom/ManagedSystem/" + self.system),
            )

    def partitions(self, pairs, kind, origin, *, collection):
        # A single guest detail may itself use a feed envelope.
        if collection:
            expected = {
                key
                for key, (_, _, role) in self.inventory.items()
                if (kind == "VirtualIOServer") == (role == "vioserver")
            }
        else:
            expected = {self.key}
        observed = {_entry_key(entry): node for entry, node in pairs}
        require(len(observed) == len(pairs) and observed.keys() == expected)
        for key, node in observed.items():
            check_field(node, "Metadata/Atom/AtomID", key)
            if self.guest and key == self.key:
                self.partition(node, origin)
            else:
                name, number, role = self.inventory[key]
                check_field(node, "PartitionType", TYPES[role])
                check_field(node, "PartitionName", name, required=True)
                check_field(node, "PartitionID", number)
                check_field(node, "PartitionUUID", key)

    def profile(self, node, profile):
        check_field(node, "Metadata/Atom/AtomID", profile)
        check_field(node, "PartitionUUID", self.guest)
        self.check_profile_key(profile)
        for field in ("PartitionName", "PartitionID"):
            check_field(node, field, self.expected[field])
        check_field(
            node, "ProfileName", self.expected["DefaultProfileName"], required=True
        )
        association = optional_element(node, UOM_NS, "AssociatedPartition")
        if association is None:
            raise ValueError("Missing profile parent")
        require(association.get("rel", "related") == "related")
        net._leaf(association, net._METADATA | {"href", "rel"})
        require_no_network(node)
        identity = (profile, profile_identity(node))
        require(self.profile_identity is None or self.profile_identity == identity)
        self.profile_identity = identity

    def partition(self, node, origin):
        require(optional_element(node, UOM_NS, "AssociatedManagedSystem") is not None)
        check_field(node, "PartitionUUID", self.guest, required=True)
        for field, value in self.expected.items():
            check_field(node, field, value, required=True)
        require_no_network(node)
        self.profile_links(node, origin)

    def profile_links(self, node, origin):
        for field in ("PartitionProfiles", "AssociatedPartitionProfile"):
            child = optional_element(node, UOM_NS, field)
            if child is None:
                continue
            if field == "PartitionProfiles":
                net._attributes(child, net._METADATA)
                require_element_content(child)
                [child] = list(child)
                require(child.tag == _UOM + "link")
            net._link(child, net._METADATA | net._LINK_ATTRS)
            require(child.get("rel") == "related")
            path = checked_reference(child, origin)
            profile = resource_uuid_key(path.rsplit("/", 1)[-1])
            self.check_profile_key(profile)
            suffix = f"/LogicalPartition/{self.key}/LogicalPartitionProfile/{profile}"
            system = resource_uuid_key(self.system)
            require(
                path
                in {
                    "/rest/api/uom" + suffix,
                    f"/rest/api/uom/ManagedSystem/{system}" + suffix,
                }
            )

    async def confirm(self, profiles, adapters):
        if not self.guest:
            raise ValueError("Missing guest UUID")
        target = self.expected["PartitionName"]
        default = self.expected["DefaultProfileName"]
        require([r[2] for r in profiles if r[0] == target] == [default])
        require(not any(r[0] == target for r in adapters))
        detail = await api.get_lpar(self, self.guest, system_name_or_uuid=self.system)
        if detail is None or detail.default_profile is None:
            raise ValueError("Missing default profile")
        require(
            detail.profile_source == "ok" and detail.default_profile.name == default
        )
        profile = resource_uuid_key(detail.default_profile.uuid)
        require(self.profile_identity is not None and self.profile_key == profile)
        require(not await self.list_adapters(self.guest, "ClientNetworkAdapter"))

    def check_profile_key(self, profile):
        require(self.profile_key is None or self.profile_key == profile)
        self.profile_key = profile

    def authorize(self, raw):
        require(raw in {self.stamp, self.stamp + "\n", self.stamp + "\r\n"})
        self.authorized = True

    async def restored(self, args, baseline):
        path = f"/rest/api/uom/LogicalPartition/{self.guest}"
        response = await self.exchange(
            "GET", path, headers=self._uom_headers("LogicalPartition")
        )
        require(response.status_code == 404)
        self.guest = None
        require(await observe(self, args) == baseline)
        self.result.cleanup = "restored"


SYSTEM = {
    "SystemName",
    "SystemUUID",
    "IsOperationInProgress",
    "AssociatedManagedSystem",
}
GUEST = {"PartitionUUID", "PartitionID", "PartitionName"}
LPAR = (
    SYSTEM
    | GUEST
    | {
        "PartitionState",
        "PartitionType",
        "Description",
        "DefaultProfileName",
        "PartitionProfiles",
        "AssociatedPartitionProfile",
    }
)
PROFILE = (
    SYSTEM | GUEST | {"ProfileName", "SettingID", "ProfileType", "AssociatedPartition"}
)
PLACEMENT = {
    "ManagedSystem": SYSTEM - {"AssociatedManagedSystem"},
    "LogicalPartition": LPAR,
    "VirtualIOServer": LPAR,
    "LogicalPartitionProfile": PROFILE,
}
RESERVED = LPAR | PROFILE | set(PLACEMENT) | {"AtomID", "AtomCreated", "UUID"}
MEMORY = "AssociatedSystemMemoryConfiguration"
LIMIT = "ConfigurableSystemMemory"


def check_related(node, origin, path):
    for child in node.iter():
        if localname(child.tag) == "link" or {"href", "rel"} & child.attrib.keys():
            require(child.tag == _UOM + "link")
            net._link(child, net._METADATA | net._LINK_ATTRS)
            require(child.get("rel") == "related")
            target = checked_reference(child, origin)
            require(target.startswith("/rest/api/uom/"))
            parts = target.split("/")[4:]
            require(len(parts) % 2 == 0 and all(is_uuid(uid) for uid in parts[1::2]))
            require(all(re.fullmatch("[A-Z][A-Za-z0-9]*", kind) for kind in parts[::2]))
            require("ManagedSystem" not in parts[2::2])
            if parts[0] == "ManagedSystem":
                require(target.startswith(path + "/"))


def system_memory(node):
    net._attributes(node, net._METADATA)
    memory = optional_element(node, UOM_NS, MEMORY)
    if memory is None:
        raise ValueError("Missing system memory configuration")
    net._attributes(memory, net._METADATA)
    limit = optional_element(memory, UOM_NS, LIMIT)
    if limit is None or limit.text is None:
        raise ValueError("Missing configurable system memory")
    net._leaf(limit, net._METADATA)
    require(re.fullmatch("[0-9]+", limit.text))
    value = int(limit.text)
    require(value > 0)
    return value


def check_placement(node, kind):
    direct = {optional_element(node, UOM_NS, name) for name in PLACEMENT[kind]}
    for field in ("AtomID", "AtomCreated"):
        direct.add(optional_element(node, UOM_NS, "Metadata/Atom/" + field))
    reserved = RESERVED
    if kind == "ManagedSystem":
        direct.update(
            optional_element(node, UOM_NS, field)
            for field in ("State", MEMORY, MEMORY + "/" + LIMIT)
        )
        reserved = (
            SYSTEM
            | set(PLACEMENT)
            | {"State", MEMORY, LIMIT, "AtomID", "AtomCreated", "UUID"}
        )
    for child in node.iter():
        require(not child.tag.startswith(_ATOM))
        require(
            all(
                localname(key) not in reserved and not key.startswith(_ATOM)
                for key in child.attrib
            )
        )
        if child is not node and localname(child.tag) in reserved:
            require(child in direct)


def profile_identity(node):
    values = []
    for field in ("SettingID", "Metadata/Atom/AtomCreated", "ProfileType"):
        element = optional_element(node, UOM_NS, field)
        if element is None and field == "ProfileType":
            values.append(None)
            continue
        if element is None:
            raise ValueError("Missing profile field")
        net._leaf(element, net._METADATA)
        value = scalar(node, field)
        require(value and value.strip() == value)
        values.append(value)
    return tuple(values)


def check_field(node, field, expected, *, required=False):
    element = optional_element(node, UOM_NS, field)
    if element is None:
        require(not required)
        return
    net._leaf(element, net._METADATA)
    value = scalar(node, field)
    if field.endswith("UUID") or field == "Metadata/Atom/AtomID":
        require(resource_uuid_key(value) == resource_uuid_key(expected))
    else:
        require(value == expected)


NETWORK_DEVICES = {
    "ClientNetworkAdapter",
    "TrunkAdapter",
    "VirtualNICDedicated",
    "VirtualNICShared",
    "HostEthernetAdapterLogicalPort",
    "SRIOVEthernetLogicalPort",
    "SRIOVRoCELogicalPort",
}


def network_kind(field):
    return localname(field).removeprefix("Associated").removeprefix("Profile")


def require_no_network(node):
    # Saved devices can be nested inside ProfileVirtualIOAdapterSubclass.
    for child in node.iter():
        for key in child.attrib:
            require(network_kind(key).removesuffix("s") not in NETWORK_DEVICES)
        name = network_kind(child.tag)
        require(name not in NETWORK_DEVICES)
        if name.removesuffix("s") in NETWORK_DEVICES:
            require(optional_element(node, UOM_NS, localname(child.tag)) is child)
            net._leaf(child, net._METADATA)
            require_element_content(child)


def checked_root(response, path, *, created=False):
    require(created or response.status_code == 200)
    payload = observed_payload(response, path) if created else _payload(response, path)
    if not payload:
        raise ValueError("Missing XML observation")
    root = _root(payload)
    for child in root.iter():
        if localname(child.tag) in {"startIndex", "itemsPerPage", "totalResults"}:
            require(child in root and root.tag == _ATOM + "feed")
    return root


def checked_entries(root, response, kind, path):
    origin = str(response.request.url)
    net._headers(response, root, kind)
    tags = {_UOM + kind}
    if root.tag == _ATOM + "feed":
        pairs = _feed(root, tags, origin, path)
        net._envelope(root, kind, len(pairs))
    else:
        pairs = [(root, _entry(root, tags))]
    links = root.findall(_ATOM + "link")
    for entry, _ in pairs:
        net._envelope(entry, kind, None)
        links.extend(entry.findall(_ATOM + "link"))
    require(set(root.iter(_ATOM + "link")) == set(links))
    for link in links:
        check_link(link, origin, path)
    return pairs


def checked_reference(link, origin):
    target = _reference(link.get("href"), origin, "")
    require(target == _path(_href(link)))
    return target


def check_link(link, origin, path):
    target = checked_reference(link, origin)
    relation = link.attrib["rel"].lower()
    if relation == "management_console":
        prefix, _, key = target.rpartition("/")
        require(prefix == "/rest/api/uom/ManagementConsole" and is_uuid(key))
    else:
        require(relation == "self")
        if (
            path.endswith("/ClientNetworkAdapter")
            or path.split("/")[-2] == "ManagedSystem"
        ):
            require(target == _path(path))


async def native_inventory(config, frame):
    guests = await rows(
        config, f"lssyscfg -r lpar -m {frame}", "uuid,name,lpar_id,lpar_env"
    )
    inventory = {}
    for uid, name, number, role in guests:
        require(re.fullmatch("[1-9][0-9]*", number))
        require(role in TYPES)
        inventory[resource_uuid_key(uid)] = name, number, role
    require(len(inventory) == len(guests))
    for column in (1, 2):
        require(len({row[column] for row in guests}) == len(guests))
    return inventory


async def observe(client, args):
    system = resource_uuid_key(args.system_uuid)
    config = client.config
    start = len(client.memory_limits)
    for count in (1, 2):
        target = await api.get_system(client, args.system)
        require(
            target
            and target.name == args.system
            and target.state == "operating"
            and resource_uuid_key(target.uuid) == system
        )
        require(len(client.memory_limits) == start + count)
    require(len(set(client.memory_limits)) == 1)
    systems = await rows(config, "lssyscfg -r sys", "uuid,name")
    require(len({resource_uuid_key(row[0]) for row in systems}) == len(systems))
    [selected] = [uid for uid, name in systems if name == args.system]
    require(resource_uuid_key(selected) == system)

    frame = shlex.quote(args.system)
    inventory = await native_inventory(config, frame)
    client.inventory = inventory
    if client.guest:
        await client.bind(args, frame)
    else:
        require(all(name != args.lpar for name, _, _ in inventory.values()))
    logical, vios = set(), set()
    for key, (name, _, role) in inventory.items():
        population = vios if role == "vioserver" else logical
        population.add((key, name))
    compare(await api.list_lpars(client, args.system_uuid), system, logical)
    compare(await api.list_vios(client, args.system_uuid), system, vios)
    profiles, adapters = await check_controls(
        config, frame, {(name, number) for name, number, _ in inventory.values()}
    )
    controls = inventory.copy()
    if client.guest:
        await client.confirm(profiles, adapters)
        del controls[client.key]
        profiles = [r for r in profiles if r[0] != args.lpar]
    return controls, sorted(profiles), sorted(adapters)


def preparation(args, config):
    stamp = _compose_lpar_ownership_description(
        agent_id=config.agent_id, caller_token=args.caller
    )
    validate_lpar_description(stamp)
    build_attribute_record([("name", args.lpar), ("description", stamp)])
    resources = api.LparResources(
        min_memory=args.memory_mib,
        desired_memory=args.memory_mib,
        max_memory=args.memory_mib,
        dedicated=True,
        min_procs=args.cpus,
        desired_procs=args.cpus,
        max_procs=args.cpus,
    )
    creation = api.LparCreation(
        args.lpar,
        "AIX/Linux",
        resources,
        caller_token=args.caller,
        stamp_policy="required",
    )
    return stamp, creation


async def check(args, config, stamp, creation, result):
    async with ControlClient(config, args, stamp, result) as client:
        baseline = await observe(client, args)
        created = await api.create_lpar(
            client, args.system_uuid, creation, api.LparPcieAssignments()
        )
        require(
            created.resource_created
            and created.workflow_completed
            and created.ownership_stamped
        )
        require(
            not created.warnings and resource_uuid_key(created.lpar_uuid) == client.key
        )
        if not client.guest or created.default_profile is None:
            raise ValueError("Missing original guest or profile")
        require(created.profile_source == "ok" and client.profile_identity is not None)
        require(resource_uuid_key(created.default_profile.uuid) == client.profile_key)
        require(await observe(client, args) == baseline)
        result.create, result.delete = "PASS", "FAIL"
        witness = _OwnerWitness(
            args.system_uuid, args.system, client.guest, args.lpar, client.authorize
        )
        with _observe_mutation_owner(witness):
            try:
                deleted = await api.delete_lpar(
                    client, client.guest, system_name_or_uuid=args.system_uuid
                )
            except HMCTransportError:
                if client.deleting:
                    await client.restored(args, baseline)
                raise
        require(client.deleting and resource_uuid_key(deleted.lpar_uuid) == client.key)
        await client.restored(args, baseline)
    result.delete = "PASS"


def main(argv: list[str] | None = None) -> int:
    commit, result, started = "unavailable", Result(), False
    previous = logging.root.manager.disable
    try:
        args = arguments(argv)
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as quiet,
            redirect_stdout(quiet),
            redirect_stderr(quiet),
        ):
            commit = tested_commit()
            config = configuration(args)
            stamp, creation = preparation(args, config)
            started = True
            asyncio.run(check(args, config, stamp, creation, result))
        code = 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        code = 130
        if result.create == "PASS":
            result.delete = "INTERRUPTED"
        else:
            result.create = "INTERRUPTED"
    except Exception:  # noqa: BLE001 - private errors become a failing safe result.
        code = 1 if started else 2
    finally:
        logging.disable(previous)
    for operation in ("create", "delete"):
        outcome = getattr(result, operation)
        print(
            f"lpar-lifecycle lpar.{operation} commit={commit} {outcome} cleanup={result.cleanup}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
