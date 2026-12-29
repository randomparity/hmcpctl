"""Check an unused LPAR name or an approved inactive guest. Read docs/live-testing.md first."""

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
from pathlib import Path
from typing import Never

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import api  # noqa: E402 - install the executable's warning filter first
from hmcpctl._api_xml import _entry, _feed, _payload, _root, scalar  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.client import _network_response as net  # noqa: E402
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
from hmcpctl.operations.lpar.ownership import (  # noqa: E402
    _STAMP_PREFIX,
    parse_lpar_ownership_owner,
)
from hmcpctl.ssh.install import validate_hmc_name  # noqa: E402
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
    for flag in ("profile", "hmc-host", "system", "system-uuid"):
        parser.add_argument("--" + flag, required=True, action=StoreOnce)
    for flag in ("lpar", "control-lpar", "control-uuid"):
        parser.add_argument("--" + flag, action=StoreOnce)
    parser.add_argument("--approve-read", action="store_true", required=True)
    args = parser.parse_args(argv)
    for key, value in vars(args).items():
        if isinstance(value, str):
            validate_hmc_name(value, key)
            require(value.isprintable() and value.strip() == value)
    resource_uuid_key(args.system_uuid)
    require((args.lpar is None) == (args.control_lpar is not None))
    require((args.control_lpar is None) == (args.control_uuid is None))
    require(not is_uuid(args.system) and not is_uuid(args.lpar or args.control_lpar))
    if args.control_uuid is not None:
        resource_uuid_key(args.control_uuid)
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


class ControlClient(api.HMCClient):
    """Check the original bounded replies before the facade flattens XML."""

    def __init__(self, config, args):
        super().__init__(config)
        self.memory_limits: list[int] = []
        self.system_name = args.system
        self.system = args.system_uuid
        self.guest = args.control_uuid
        self.profile_paths: set[str] = set()

    async def bind(self, args, frame, guests):
        self.key = resource_uuid_key(self.guest)
        self.inventory = {
            resource_uuid_key(uid): (name, number, role)
            for uid, name, number, role in guests
        }
        name, number, role = self.inventory[self.key]
        require((name, role) == (args.control_lpar, "aixlinux"))
        [detail] = await rows(
            self.config,
            f"lssyscfg -r lpar -m {frame} --filter lpar_ids={number}",
            "uuid,name,lpar_id,lpar_env,state,default_profile,description",
        )
        uid, *fields, default, stamp = detail
        require(resource_uuid_key(uid) == self.key)
        require(fields == [name, number, role, "Not Activated"])
        require(_STAMP_PREFIX.fullmatch(stamp))
        require(
            parse_lpar_ownership_owner(stamp) == (self.config.agent_id or "hmcpctl")
        )
        self.expected = {
            "PartitionName": name,
            "PartitionID": number,
            "PartitionType": "AIX/Linux",
            "PartitionState": "not activated",
            "DefaultProfileName": default,
            "Description": stamp,
        }

    async def _request(self, method, path, **kwargs):
        if path.rpartition("/")[0] == "/rest/api/uom/ManagedSystem":
            require(_path(path) == _path("/rest/api/uom/ManagedSystem/" + self.system))
        response = await super()._request(method, path, **kwargs)
        if (
            method == "GET"
            and path.startswith("/rest/api/uom/")
            and "/quick/" not in path
        ):
            self.inspect(response, path)
        return response

    def inspect(self, response, path):
        parts = path.split("/")
        kind = parts[-2] if is_uuid(parts[-1]) else parts[-1]
        if not self.guest and kind != "ManagedSystem":
            return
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
            [(_, node)] = pairs
            self.profile(node, root.tag == _ATOM + "feed")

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
        expected = {self.key}
        if collection:
            expected = {
                key
                for key, (_, _, role) in self.inventory.items()
                if (kind == "VirtualIOServer") == (role == "vioserver")
            }
        observed = {_entry_key(entry): node for entry, node in pairs}
        require(len(observed) == len(pairs) and observed.keys() == expected)
        for key, node in observed.items():
            if key == self.key:
                self.partition(node, origin)
            else:
                name, number, _ = self.inventory[key]
                check_field(node, "PartitionName", name, required=True)
                check_field(node, "PartitionID", number)
                check_field(node, "PartitionUUID", key)

    def profile(self, node, listing):
        check_field(node, "PartitionUUID", self.guest)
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
        identity = profile_identity(node)
        if listing:
            self.profile_identity = identity
        else:
            require(self.profile_identity == identity)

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
            self.profile_paths.add(_reference(child.get("href"), origin, ""))

    async def confirm(self, profiles, adapters):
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
        suffix = f"/LogicalPartition/{self.key}/LogicalPartitionProfile/{profile}"
        system = resource_uuid_key(self.system)
        require(
            self.profile_paths
            <= {
                "/rest/api/uom" + suffix,
                f"/rest/api/uom/ManagedSystem/{system}" + suffix,
            }
        )
        require(not await self.list_adapters(self.guest, "ClientNetworkAdapter"))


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


def checked_root(response, path):
    require(response.status_code == 200)
    require(not {"location", "content-location"}.intersection(response.headers))
    payload = _payload(response, path)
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


async def check(args: argparse.Namespace, config: HMCConfig) -> None:
    system = resource_uuid_key(args.system_uuid)
    async with ControlClient(config, args) as client:
        for count in (1, 2):
            target = await api.get_system(client, args.system)
            require(
                target
                and target.name == args.system
                and target.state == "operating"
                and resource_uuid_key(target.uuid) == system
            )
            require(len(client.memory_limits) == count)
        require(client.memory_limits[0] == client.memory_limits[1])
        systems = await rows(config, "lssyscfg -r sys", "uuid,name")
        require(len({resource_uuid_key(row[0]) for row in systems}) == len(systems))
        [selected] = [uid for uid, name in systems if name == args.system]
        require(resource_uuid_key(selected) == system)

        frame = shlex.quote(args.system)
        guests = await rows(
            config, f"lssyscfg -r lpar -m {frame}", "uuid,name,lpar_id,lpar_env"
        )
        require(len({resource_uuid_key(row[0]) for row in guests}) == len(guests))
        for column in (1, 2):
            require(len({row[column] for row in guests}) == len(guests))
        logical: set[tuple[str, str]] = set()
        vios: set[tuple[str, str]] = set()
        for uid, name, number, role in guests:
            require(name != args.lpar and re.fullmatch("[1-9][0-9]*", number))
            require(role in {"aixlinux", "os400", "vioserver"})
            population = vios if role == "vioserver" else logical
            population.add((resource_uuid_key(uid), name))
        if args.control_uuid:
            await client.bind(args, frame, guests)
        compare(await api.list_lpars(client, args.system_uuid), system, logical)
        compare(await api.list_vios(client, args.system_uuid), system, vios)
        profiles, adapters = await check_controls(
            config, frame, {(row[1], row[2]) for row in guests}
        )
        if args.control_uuid:
            await client.confirm(profiles, adapters)


def main(argv: list[str] | None = None) -> int:
    commit, outcome, code = "unavailable", "FAIL", 2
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
            code = 1
            asyncio.run(check(args, config))
        outcome, code = "PASS", 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        outcome, code = "INTERRUPTED", 130
    except Exception:  # noqa: BLE001 - private errors become a failing safe result.
        outcome = "FAIL"
    finally:
        logging.disable(previous)
    print(f"lpar-lifecycle baseline commit={commit} {outcome} cleanup=not-needed")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
