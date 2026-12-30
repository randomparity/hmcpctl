"""Create, attach, save and delete one approved disposable LPAR. Read docs/live-testing.md first."""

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
from decimal import Decimal
from pathlib import Path
from typing import Never, TypeVar

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import _api_profiles, api  # noqa: E402 - install the executable's warning filter first
from hmcpctl._api_profile_evidence import _resources  # noqa: E402
from hmcpctl._api_submission import _JOB_TAGS  # noqa: E402
from hmcpctl._api_xml import (  # noqa: E402
    _entry,
    _feed,
    _inline_type,
    _payload,
    _root,
    created_document,
    observed_document,
    scalar,
)
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.client import _network_response as net  # noqa: E402
from hmcpctl.client._network_uri import _parts  # noqa: E402
from hmcpctl.client._response_text import observed_payload  # noqa: E402
from hmcpctl.client.core import MEDIA_UOM, MEDIA_WEB, _job_request_path  # noqa: E402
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
from hmcpctl.documents.partition_profile import (  # noqa: E402
    ADAPTERS,
    CAPTURED_BEHAVIOR,
    one,
    profile_name,
)
from hmcpctl.errors import HMCError, HMCTransportError  # noqa: E402
from hmcpctl.jobs import canonical_job_path  # noqa: E402
from hmcpctl.operations.lpar.ownership import (  # noqa: E402
    _STAMP_PREFIX,
    _observe_mutation_owner,
    _OwnerWitness,
    parse_lpar_ownership_owner,
)
from hmcpctl.operations.lpar.profiles.core import (  # noqa: E402
    _check_save_progress,
    _check_save_request_url,
    _prior_result_parameters,
    _save_fields,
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


T = TypeVar("T")


def observed(value: T | None) -> T:
    if value is None:
        raise ValueError("Missing evidence for this operation")
    return value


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
        "slot",
        "vlan",
        "switch",
        "switch-id",
        "fresh",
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
    profile_name(args.fresh)
    require(len(args.fresh) <= 31)
    for field in ("cpus", "memory_mib", "slot", "vlan", "switch_id"):
        value = getattr(args, field)
        require(
            (field == "switch_id" and value == "0")
            or re.fullmatch("[1-9][0-9]*", value)
        )
        setattr(args, field, int(value))
    require(args.slot <= 65535 and args.vlan <= 4094 and args.switch_id <= 65535)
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


def checked_mac(mac):
    require(mac and re.fullmatch("[0-9A-Fa-f]{12}", mac))
    require(int(mac, 16) != 0 and int(mac[:2], 16) & 1 == 0)
    return mac.upper()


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
        checked_mac(mac)
    return profiles, adapters


@dataclass
class Result:
    create: str = "FAIL"
    attach: str = "SKIP"
    save: str = "SKIP"
    delete: str = "SKIP"
    cleanup: str = "not-needed"


class ControlClient(api.HMCClient):
    """Check the original bounded replies before the facade flattens XML."""

    def __init__(self, config, args, stamp: str, result: Result):
        super().__init__(config)
        self.args = args
        self.switch = None
        self.switches_seen: set[str] = set()
        self.adapter: tuple[str, str] | None = None
        self.attached = False
        self.saved = False
        self.submission: api.ProfileSaveResult | None = None
        self.job_stage = -1
        self.job_times: dict[str, int] = {}
        self.fresh_identity = None
        self.console = None
        self.references: set[tuple[str, str]] = set()
        self.sharing = None
        self.fresh_key = None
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
        self.check_members()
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
        root = checked_root(response, path, "LogicalPartition", created=True)
        [(entry, node)] = self.entries(
            root, response, "LogicalPartition", path, receipt=True
        )
        check_placement(node, "LogicalPartition")
        origin = str(response.request.url)
        self.check_system(node, origin)
        self.guest = scalar(node, "PartitionUUID")
        self.key = resource_uuid_key(self.guest)
        require(self.key == _entry_key(entry) and self.key not in self.inventory)
        check_field(node, "Metadata/Atom/AtomID", self.guest)
        default = scalar(node, "DefaultProfileName")
        if not default or default != default.strip():
            raise ValueError("Missing or ambiguous default profile")
        require(default != self.args.fresh)
        current = await native_inventory(self.config, shlex.quote(self.system_name))
        name, number, role = current[self.key]
        require((name, role) == (self.name, "aixlinux"))
        require(current == self.inventory | {self.key: (name, number, role)})
        self.inventory = current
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
        # Optional facade lookups may catch ValueError or HMCError. A conflict in
        # an original reply must terminate the cycle even at those boundaries.
        try:
            return await self.checked_request(method, path, kwargs)
        except HMCTransportError:
            raise
        except (ValueError, HMCError) as exc:
            if self.result.cleanup == "not-needed":
                raise
            raise RuntimeError("Reconcile the original response privately") from exc

    async def checked_request(self, method, path, kwargs):
        if path == "/rest/api/web/Logon":
            return await self.exchange(method, path, **kwargs)
        if method == "PUT":
            if self.guest:
                return await self.write_child(path, kwargs)
            return await self.submit(path, kwargs)
        if method == "DELETE":
            require(
                self.authorized and not self.deleting and self.result.save == "PASS"
            )
            require(path == f"/rest/api/uom/LogicalPartition/{self.guest}")
            self.deleting = True
            response = await self.exchange(method, path, **kwargs)
            require(response.status_code in {200, 204} and not response.content)
            return response
        require(method == "GET")
        return await self.read_resource(path, kwargs)

    async def read_resource(self, path, kwargs):
        if "/jobs/" in path:
            job = observed(observed(self.submission).job)
            require(path == _job_request_path(job.job_id, job.job_href))
        if path.rpartition("/")[0] == "/rest/api/uom/ManagedSystem":
            require(_path(path) == _path("/rest/api/uom/ManagedSystem/" + self.system))
        response = await self.exchange("GET", path, **kwargs)
        if "/quick/" not in path:
            self.inspect(response, path)
        return response

    async def write_child(self, path, kwargs):
        require(self.authorized and not self.saved)
        self.authorized = False
        action = "do/SaveCurrentConfig" if self.attached else NIC
        require(_path(path) == f"/rest/api/uom/LogicalPartition/{self.key}/{action}")
        try:
            response = await self.exchange("PUT", path, **kwargs)
        except HMCTransportError:
            await self.sample_children()
            raise
        if self.attached:
            require(response.status_code in {200, 201, 202})
            self.check_job(response, path, submitted=True)
            self.saved = True
        else:
            require(response.status_code in {200, 201, 204})
            self.attached = True
            if response.content:
                checked_root(response, path, NIC, created=True)
                self.network(response)
        return response

    async def sample_children(self):
        frame = shlex.quote(self.system_name)
        require(await native_inventory(self.config, frame) == self.inventory)
        await self.bind(self.args, frame)
        profiles, adapters = await check_controls(
            self.config, frame, {(n, i) for n, i, _ in self.inventory.values()}
        )
        if self.attached:
            names = sorted(row[2] for row in profiles if row[0] == self.name)
            require(
                names == sorted([self.expected["DefaultProfileName"], self.args.fresh])
            )
            self.native_adapter(adapters)
        else:
            [row] = [r for r in adapters if r[0] == self.name]
            self.native_adapter(adapters, observed_mac=row[3].upper())

    def check_job(self, response, path, *, submitted=False):
        def inspect(root):
            job = clean_job(root)
            header = response.headers.get("content-type", "")
            if header.partition(";")[0].strip().lower() in {MEDIA_WEB, MEDIA_UOM}:
                _inline_type(header, job.tag)
            else:
                net._headers(response, root, localname(job.tag))
            self.job_links(root, job, str(response.request.url))

        if submitted:
            document = created_document(response, _JOB_TAGS, inspect_root=inspect)
        else:
            require(response.status_code == 200)
            document = observed_document(
                response, path, _JOB_TAGS, inspect_root=inspect
            )
        if document is None:
            raise ValueError("Missing original job observation")
        entry, node = document
        ns = node.tag[1:].partition("}")[0]
        # The facade checks submission binding after flattening. Inspect it first here.
        expected = (
            api.ProfileSaveResult(
                self.system,
                observed(self.guest),
                self.args.fresh,
                None,
                None,
                "unknown",
                "not_checked",
                (),
                (),
                (),
            )
            if submitted
            else observed(self.submission)
        )
        check_job_shape(entry, node, ns)
        _api_profiles._check_binding(self, expected, entry, node)
        status = scalar(node, "Status", ns)
        stage = ("NOT_STARTED", "RUNNING", "COMPLETED_OK").index(status)
        require(stage >= self.job_stage)
        self.job_stage = stage
        self.check_job_times(node, ns, status)
        results = _prior_result_parameters(optional_element(node, ns, "Results"), ns)
        for item in results:
            if scalar(item, "ParameterName", ns) == "result":
                require(not scalar(item, "ParameterValue", ns))
        if status == "COMPLETED_OK":
            self.completed_job(node, ns, results)
        else:
            require(not results)

    def check_job_times(self, node, ns, status):
        for field in ("TimeStarted", "TimeCompleted"):
            if optional_element(node, ns, field) is None:
                continue
            value = observed(scalar(node, field, ns))
            require(value.isascii() and value.isdecimal())
            instant = int(value)
            expected = (
                status != "NOT_STARTED"
                if field == "TimeStarted"
                else status == "COMPLETED_OK"
            )
            require(bool(instant) == expected)
            if instant:
                require(self.job_times.setdefault(field, instant) == instant)
        if "TimeCompleted" in self.job_times:
            require(
                self.job_times["TimeCompleted"] >= self.job_times.get("TimeStarted", 0)
            )

    def completed_job(self, node, ns, results):
        require(results)
        require(resource_uuid_key(scalar(node, "TargetUuid", ns)) == self.key)
        request = observed(optional_element(node, ns, "JobRequestInstance"))
        require(
            scalar(request, "RequestedOperation/OperationName", ns)
            == "SaveCurrentConfig"
        )
        require(
            scalar(request, "RequestedOperation/GroupName", ns) == "LogicalPartition"
        )
        require(
            scalar(request, "JobParameters/JobParameter/ParameterValue", ns)
            == self.args.fresh
        )

    def job_links(self, root, job, origin):
        ns = job.tag[1:].partition("}")[0]
        ident = observed(scalar(job, "JobID", ns))
        url = optional_element(job, ns, "RequestURL")
        relative = {
            link
            for entry in envelopes(root)
            if entry.tag == _ATOM + "entry"
            for link in entry.findall(_ATOM + "link")
            if link.get("href") == "nulljobs/" + ident
        }
        if url is not None:
            relative.add(url)
        check_spellings(root, relative)
        path = _job_request_path(ident, None)
        approved = set()
        for source in envelopes(root):
            for link in source.findall(_ATOM + "link"):
                approved.add(link)
                role = relation(link)
                if role == "management_console":
                    self.console_link(link, origin)
                else:
                    require(role == "self")
                    job_self(source, link, origin, ident, path)
        if url is not None:
            approved.add(url)
            net._link(url, LINK_ATTRIBUTES)
            require(url.get("rel", "via") == "via")
            _check_save_request_url(url, observed(self.guest))
        require(links(root) == approved)

    def console_link(self, link, origin):
        target = checked_reference(link, origin)
        base = "/rest/api/uom/ManagementConsole"
        require(target in {base, base + "/" + observed(self.console)[0]})

    def network(self, response):
        args = self.args
        pairs, links = net._checked(
            response,
            NIC,
            observed(self.guest),
            switch_number=args.switch_id,
            switch_uuid=self.switch,
        )
        origin = str(response.request.url)
        path = _path(response.request.url.path)
        for source, _, target in links:
            link = source.node
            role = relation(link)
            if role == "management_console":
                require(source.placement in {"feed", "entry"})
                self.console_link(link, origin)
            elif role == "related":
                require(source.placement in {"entry", "switch"})
                require(observed(target).kind == "VirtualSwitch")
                switch = "/VirtualSwitch/" + observed(self.switch)
                require(checked_reference(link, origin) in self.system_paths(switch))
            else:
                require(role == "self" and source.placement in {"feed", "entry"})
                expected = path
                if source.placement == "entry":
                    [(entry, node)] = pairs
                    expected += "/" + resource_uuid_key(net._field_member(entry, node))
                require(checked_reference(link, origin) == expected)
        if not self.attached:
            require(not pairs)
            return
        [(entry, node)] = pairs
        identifier = resource_uuid_key(net._field_member(entry, node))
        mac = self.placement(node, "MACAddress", "TaggedVLANSupported")
        require(self.adapter is None or self.adapter == (identifier, mac))
        self.adapter = identifier, mac

    def placement(self, node, address, tagged):
        args = self.args
        check_field(node, "LocalPartitionID", self.expected["PartitionID"])
        check_field(node, "VirtualSlotNumber", str(args.slot), required=True)
        check_field(node, "VirtualSwitchID", str(args.switch_id), required=True)
        check_field(node, "VirtualSwitchName", args.switch)
        check_field(node, "PortVLANID", str(args.vlan), required=True)
        require(scalar(node, tagged) in {"false", "0"})
        require(not scalar(node, "TaggedVLANIDs"))
        return checked_mac(scalar(node, address))

    def inspect(self, response, path):
        if "/jobs/" in path:
            self.check_job(response, path)
            return
        parts = path.split("/")
        kind = parts[-2] if is_uuid(parts[-1]) else parts[-1]
        root = checked_root(response, path, kind)
        origin = str(response.request.url)
        if kind == NIC:
            self.network(response)
            return
        if kind == "VirtualSwitch":
            self.switches(response, root, path)
            return
        if kind == "ManagementConsole":
            self.entries(root, response, kind, path)
            return
        pairs = self.entries(root, response, kind, path)
        self.check_inventory(pairs, kind, origin, path)

    def entries(self, root, response, kind, path, *, receipt=False):
        origin = str(response.request.url)
        pairs = checked_entries(root, response, kind, path)
        if kind == "ManagementConsole":
            [(entry, node)] = pairs
            identity = console_observation(root, entry, node)
            require(self.console is None or self.console == identity)
            self.console = identity
        approved = set()
        if root.tag == _ATOM + "feed":
            approved.update(self.atom_links(root, origin, {_path(path)}))
        for entry, node in pairs:
            uid = _entry_key(entry)
            paths = self.member_paths(kind, uid)
            approved.update(self.atom_links(entry, origin, paths))
            guest = receipt or (
                self.guest is not None and uid == resource_uuid_key(self.guest)
            )
            approved.update(self.associations(node, origin, kind, uid, guest=guest))
        require(links(root) == approved)
        return pairs

    def atom_links(self, source, origin, paths):
        for link in source.findall(_ATOM + "link"):
            role = relation(link)
            if role == "management_console":
                self.console_link(link, origin)
            else:
                require(role == "self")
                require(checked_reference(link, origin) in paths)
            yield link

    def system_paths(self, suffix):
        return {
            BASE + suffix,
            BASE + "/ManagedSystem/" + resource_uuid_key(self.system) + suffix,
        }

    def member_paths(self, kind, uid):
        suffix = f"/{kind}/{uid}"
        if kind in {"ManagementConsole", "ManagedSystem"}:
            return {BASE + suffix}
        if kind == PROFILE_KIND:
            suffix = f"/LogicalPartition/{self.key}" + suffix
        return self.system_paths(suffix)

    def associations(self, node, origin, kind, uid, *, guest):
        # These direct relationships are checked against the actual guest,
        # system and child identities by the inventory and receipt checks.
        if "AssociatedManagedSystem" in PLACEMENT.get(kind, set()):
            for parent in node.findall(_UOM + "AssociatedManagedSystem"):
                require(
                    checked_reference(parent, origin)
                    == BASE + "/ManagedSystem/" + resource_uuid_key(self.system)
                )
                yield parent
        if kind == PROFILE_KIND:
            for parent in node.findall(_UOM + "AssociatedPartition"):
                require(_parts(observed(parent.get("href"))).scheme == "https")
                require(
                    checked_reference(parent, origin)
                    in self.system_paths("/LogicalPartition/" + self.key)
                )
                yield parent
        if kind == "LogicalPartition" and guest:
            yield from node.findall(_UOM + "AssociatedPartitionProfile")
            for group in ("PartitionProfiles", "ClientNetworkAdapters"):
                yield from node.findall(_UOM + group + "/" + _UOM + "link")
        else:
            yield from control_links(node, origin, kind, uid)
        yield from self.system_links(node, origin, kind)

    def system_links(self, node, origin, kind):
        parent = BASE + "/ManagedSystem/" + resource_uuid_key(self.system)
        for field, child in SYSTEM_LINKS.get(kind, {}).items():
            for link in node.findall(_UOM + field.replace("/", "/" + _UOM)):
                uid = related_member(link, origin, parent, child)
                if child == "VirtualSwitch":
                    require(uid in self.switches_seen)
                if child in {"LogicalPartition", "VirtualIOServer"}:
                    self.references.add((child, uid))
                yield link
        if kind == "ManagedSystem":
            for link in node.findall(_UOM + PORTS.replace("/", "/" + _UOM)):
                path = checked_reference(link, origin)
                parent_path = path.rpartition("/")[0].rpartition("/")[0]
                owner = resource_uuid_key(parent_path.rpartition("/")[2])
                related_member(
                    link,
                    origin,
                    BASE + "/VirtualIOServer/" + owner,
                    "SRIOVEthernetLogicalPort",
                )
                self.references.add(("VirtualIOServer", owner))
                yield link

    def check_members(self):
        for kind, uid in self.references:
            require(uid in self.inventory)
            require(
                (kind == "VirtualIOServer") == (self.inventory[uid][2] == "vioserver")
            )
        self.references.clear()

    def check_inventory(self, pairs, kind, origin, path):
        collection = path.endswith("/" + kind)
        if kind == "VirtualSCSIClientAdapter":
            require(not pairs)
            return
        if kind == "ManagedSystem":
            [(entry, node)] = pairs
            require(_entry_key(entry) == resource_uuid_key(self.system))
            identifier = entry.find(_ATOM + "id").text
            require(identifier == identifier.strip())
            check_field(node, "State", "operating", required=True)
            check_field(node, "Metadata/Atom/AtomID", self.system)
            self.memory_limits.append(system_memory(node))
        for _, node in pairs:
            check_placement(node, kind)
            self.check_system(node, origin)
        if kind in {"LogicalPartition", "VirtualIOServer"}:
            self.partitions(pairs, kind, origin, collection=collection)
        if kind == PROFILE_KIND:
            names = [declared_profile_name(entry, node) for entry, node in pairs]
            if collection:
                require(sorted(names) == self.profile_names())
            for entry, node in pairs:
                self.profile(node, _entry_key(entry))

    def switches(self, response, root, path):
        for entry, node in self.entries(root, response, "VirtualSwitch", path):
            check_placement(node, "VirtualSwitch")
            self.check_system(node, str(response.request.url))
            check_field(node, "Metadata/Atom/AtomID", _entry_key(entry), required=True)
            for field in ("SwitchName", "SwitchID"):
                net._leaf(one(node, field), net._METADATA)

    async def check_switch(self):
        args = self.args
        switches = await api.list_virtual_switches(self, self.system)
        self.switches_seen = {resource_uuid_key(s.uuid) for s in switches}
        [switch] = [
            s
            for s in switches
            if s.switch_id == args.switch_id or s.name == args.switch
        ]
        require((switch.name, switch.switch_id) == (args.switch, args.switch_id))
        uid = resource_uuid_key(switch.uuid)
        require(self.switch is None or self.switch == uid)
        self.switch = uid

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
        for field in ("PartitionName", "PartitionID"):
            check_field(node, field, self.expected[field])
        name = scalar(node, "ProfileName")
        require(name in self.profile_names())
        check_field(node, "ProfileName", name, required=True)
        association = optional_element(node, UOM_NS, "AssociatedPartition")
        if association is None:
            raise ValueError("Missing profile parent")
        require(association.get("rel", "related") == "related")
        net._leaf(association, LINK_ATTRIBUTES)
        identity = (profile, profile_identity(node))
        if name == self.args.fresh:
            self.check_fresh_key(profile)
            require(self.fresh_identity is None or self.fresh_identity == identity)
            self.fresh_identity = identity
            self.saved_configuration(node)
        else:
            self.default_profile(node, profile, identity)

    def default_profile(self, node, profile, identity):
        self.check_profile_key(profile)
        if self.result.cleanup == "required":
            if optional_element(node, UOM_NS, "ProcessorAttributes") is not None:
                self.resources(node, "ProcessorAttributes", "ProfileMemory")
            else:
                resource_placement(node, set())
        check_devices(node)
        require(self.profile_identity is None or self.profile_identity == identity)
        self.profile_identity = identity

    def saved_configuration(self, node):
        check_slots(node, "IOConfigurationInstance", self.args.slot)
        check_field(node, "ProfileType", "REG_LPAR_PROFILE_TYPE", required=True)
        self.resources(node, "ProcessorAttributes", "ProfileMemory")
        devices = one(node, "IOConfigurationInstance/ProfileVirtualIOAdapters")
        [wrapper] = [c for c in devices if c.tag != _UOM + "Metadata"]
        require(wrapper.tag == _UOM + "ProfileVirtualIOAdapterSubclass")
        [card] = list(wrapper)
        require(card.tag == _UOM + "ProfileClientNetworkAdapter")
        fields = CAPTURED_BEHAVIOR["ProfileClientNetworkAdapter"].keys() | {
            "AdapterUUID"
        }
        net._leaves(card, {_UOM + key for key in fields}, net._METADATA)
        containers = {
            "IOConfigurationInstance",
            "ProfileVirtualIOAdapters",
            "ProfileVirtualIOAdapterSubclass",
        }
        names = ADAPTERS | containers | fields | {"MACAddress", "TaggedVLANSupported"}
        layout = {one(node, "IOConfigurationInstance"), devices, wrapper, card, *card}
        for item in node.iter():
            if localname(item.tag) in names:
                require(item in layout)
            require(all(localname(key) not in names for key in item.attrib))
        check_devices(node, allowed=card)
        mac = self.placement(card, "MaCAddressValue", "IsTaggedVLANSupported")
        uuid, original = observed(self.adapter)
        require(mac == original)
        check_field(card, "AdapterUUID", uuid)
        check_field(card, "AdapterType", "Client")

    def resources(self, node, processor, memory):
        cpu = one(node, processor)
        ram = one(node, memory)
        values = _resources(cpu, ram, active=False)
        require(values["HasDedicatedProcessors"] == "true")
        dedicated = one(cpu, "DedicatedProcessorConfiguration")
        paths = {
            processor: node,
            memory: node,
            "DedicatedProcessorConfiguration": cpu,
            "HasDedicatedProcessors": cpu,
            "SharingMode": cpu,
        }
        for prefix in ("Minimum", "Desired", "Maximum"):
            paths[prefix + "Processors"] = dedicated
            paths[prefix + "Memory"] = ram
            require(values[prefix + "Processors"] == self.args.cpus)
            require(values[prefix + "Memory"] == self.args.memory_mib)
        approved = {one(parent, key) for key, parent in paths.items()}
        resource_placement(node, approved)
        for parent in (cpu, dedicated, ram):
            net._unique_children(parent)
            for child in parent:
                if child.tag == _UOM + "Metadata":
                    net._metadata(child)
                else:
                    require(child in approved)
        sharing = values["SharingMode"]
        require(self.sharing is None or self.sharing == sharing)
        self.sharing = sharing

    def partition(self, node, origin):
        check_slots(node, "PartitionIOConfiguration", self.args.slot)
        require(optional_element(node, UOM_NS, "AssociatedManagedSystem") is not None)
        check_field(node, "PartitionUUID", self.guest, required=True)
        for field, value in self.expected.items():
            check_field(node, field, value, required=True)
        if self.guest and self.result.cleanup == "required":
            self.resources(
                node, "PartitionProcessorConfiguration", "PartitionMemoryConfiguration"
            )
        if self.attached:
            links = one(node, "ClientNetworkAdapters")
            check_devices(node, allowed=links)
            net._attributes(links, net._METADATA)
            require_element_content(links)
            [child] = list(links)
            require(child.tag == _UOM + "link")
            target = self.guest_link(child, origin, NIC)
            require(target == observed(self.adapter)[0])
        else:
            check_devices(node)
        self.profile_links(node, origin)

    def guest_link(self, child, origin, kind):
        net._link(child, LINK_ATTRIBUTES)
        require(child.get("rel") == "related")
        path = checked_reference(child, origin)
        member = resource_uuid_key(path.rsplit("/", 1)[-1])
        suffix = f"/LogicalPartition/{self.key}/{kind}/{member}"
        require(path in self.system_paths(suffix))
        return member

    def profile_links(self, node, origin):
        current = optional_element(node, UOM_NS, "AssociatedPartitionProfile")
        if current is not None:
            self.check_profile_key(self.guest_link(current, origin, PROFILE_KIND))
        group = optional_element(node, UOM_NS, "PartitionProfiles")
        if group is None:
            return
        net._attributes(group, net._METADATA)
        require_element_content(group)
        require(all(child.tag == _UOM + "link" for child in group))
        members = [self.guest_link(child, origin, PROFILE_KIND) for child in group]
        if self.saved:
            require(
                len(members) == len(set(members)) == 2 and self.profile_key in members
            )
            [fresh] = set(members) - {self.profile_key}
            self.check_fresh_key(fresh)
        else:
            [profile] = members
            self.check_profile_key(profile)

    def check_fresh_key(self, profile):
        require(profile != self.profile_key)
        require(self.fresh_key is None or self.fresh_key == profile)
        self.fresh_key = profile

    def profile_names(self):
        names = [self.expected["DefaultProfileName"]]
        if self.saved:
            names.append(self.args.fresh)
        return sorted(names)

    def native_adapter(self, adapters, *, observed_mac=None):
        mac = observed_mac or observed(self.adapter)[1]
        [row] = [r for r in adapters if r[0] == self.name or r[3].upper() == mac]
        name, number, slot, address, vlan, switch = row
        require(name == self.name and number == self.expected["PartitionID"])
        require(
            (int(slot), address.upper(), int(vlan), switch)
            == (self.args.slot, mac, self.args.vlan, self.args.switch)
        )

    async def confirm(self, profiles, adapters):
        if not self.guest:
            raise ValueError("Missing guest UUID")
        default = self.expected["DefaultProfileName"]
        require(
            sorted(r[2] for r in profiles if r[0] == self.name) == self.profile_names()
        )
        if self.attached:
            self.native_adapter(adapters)
        else:
            require(not any(r[0] == self.name for r in adapters))
        detail = await api.get_lpar(self, self.guest, system_name_or_uuid=self.system)
        if detail is None or detail.default_profile is None:
            raise ValueError("Missing default profile")
        require(
            detail.profile_source == "ok" and detail.default_profile.name == default
        )
        profile = resource_uuid_key(detail.default_profile.uuid)
        require(self.profile_identity is not None and self.profile_key == profile)
        rows = await self.list_adapters(self.guest, NIC)
        require(len(rows) == int(self.attached))

    async def snapshot(self):
        await self.check_switch()
        return await observe(self, self.args)

    def check_profile_key(self, profile):
        require(self.profile_key is None or self.profile_key == profile)
        self.profile_key = profile

    def authorize(self, raw):
        require(raw in {self.stamp, self.stamp + "\n", self.stamp + "\r\n"})
        self.authorized = True

    async def restored(self, baseline):
        path = f"/rest/api/uom/LogicalPartition/{self.guest}"
        response = await self.exchange(
            "GET", path, headers=self._uom_headers("LogicalPartition")
        )
        require(response.status_code == 404)
        self.guest = None
        require(await self.snapshot() == baseline)
        self.result.cleanup = "restored"


LINK_ATTRIBUTES = net._METADATA | {"href", "rel"}
NIC = "ClientNetworkAdapter"
PROFILE_KIND = "LogicalPartitionProfile"


def resource_placement(node, approved):
    for child in node.iter():
        for key in (child.tag, *child.attrib):
            name = localname(key)
            if (
                ("Processor" in name and name != "DesiredProcessorCompatibilityMode")
                or "ProcessingUnits" in name
                or name == "CurrentMemory"
                or name.removeprefix("Current")
                in {
                    "UncappedWeight",
                    "SharingMode",
                    "ProfileMemory",
                    "PartitionMemoryConfiguration",
                    "DesiredMemory",
                    "MaximumMemory",
                    "MinimumMemory",
                }
            ):
                require(key == child.tag and child in approved)
        if child in approved:
            net._attributes(child, net._METADATA)


def error_field(name):
    return name in {"httpstatus", "reasoncode", "message"} or "error" in name


ATOM_DECLARATIONS = {_ATOM + name for name in ("title", "category", "content")}
PARTITION_REPORTING = {_UOM + "IsRedundantErrorPathReportingEnabled"}
REPORTING_OPTIONS = {
    _UOM + PROFILE_KIND: {
        _UOM + "ElectronicErrorReportingEnabled",
        _UOM + "RedundantErrorPathReportingEnabled",
    },
    _UOM + "LogicalPartition": PARTITION_REPORTING,
    _UOM + "VirtualIOServer": PARTITION_REPORTING,
    _UOM + "PartitionMemoryConfiguration": {
        _UOM + "RedundantErrorPathReportingEnabled"
    },
    _UOM + "AssociatedSystemCapabilities": {
        _UOM + "ElectronicErrorReportingCapable",
        _UOM + "RedundantErrorPathReportingCapable",
    },
}


CONSOLE_LEVEL = ("Version", "Release", "ServicePackName")
VERSION_FIELDS = {*CONSOLE_LEVEL, "BuildLevel", "Maintenance", "Minor"}


def version_fields(info):
    net._attributes(info, net._METADATA)
    net._unique_children(info)
    for child in info:
        if child.tag == _UOM + "Metadata":
            net._metadata(child)
        else:
            require(
                child.tag == _UOM + localname(child.tag)
                and localname(child.tag) in VERSION_FIELDS
            )
            net._leaf(child, net._METADATA)
            require(re.fullmatch("[0-9]+", observed(child.text)))
    return tuple(observed(scalar(info, name)) for name in CONSOLE_LEVEL)


def console_observation(root, entry, node):
    uid = _entry_key(entry)
    net._attributes(node, net._METADATA)
    require_element_content(node)
    info = observed(optional_element(node, UOM_NS, "VersionInfo"))
    level = version_fields(info)
    metadata = optional_element(node, UOM_NS, "Metadata")
    if metadata is not None:
        net._metadata(metadata)
        check_field(node, "Metadata/Atom/AtomID", uid)
    base = optional_element(node, UOM_NS, "BaseVersion")
    if base is not None:
        net._leaf(base, net._METADATA)
        require(base.text == f"V{level[0]}R{level[1]}")
    current = optional_element(node, UOM_NS, "ManagementConsoleCurrentLevel")
    if current is not None:
        net._leaf(current, net._METADATA)
        pattern = rf"V{level[0]} R{level[1]} SP{level[2]} / MF[0-9]+"
        require(re.fullmatch(pattern, observed(current.text)))
    direct = {node, info, base, current, *info}
    direct.update(source.find(_ATOM + "id") for source in envelopes(root))
    direct.update(
        optional_element(node, UOM_NS, "Metadata/Atom/" + name)
        for name in ("AtomID", "AtomCreated")
    )
    reserved = {
        "id",
        "uuid",
        "atomid",
        "atomcreated",
        "managementconsole",
        "managementconsoleuuid",
        "managementconsoleid",
        "consoleuuid",
        "consoleid",
        "versioninfo",
        "baseversion",
        "managementconsolecurrentlevel",
    }
    reserved.update(name.casefold() for name in VERSION_FIELDS)
    for item in root.iter():
        require(all(localname(key).casefold() not in reserved for key in item.attrib))
        if localname(item.tag).casefold() in reserved:
            require(item in direct)
    return uid, level


def declared_profile_name(entry, node):
    name = observed(scalar(node, "ProfileName"))
    title = entry.find(_ATOM + "title")
    if title is not None:
        require(title.text in {PROFILE_KIND, f"{PROFILE_KIND}:{name}"})
    return name


def check_atom_declaration(item, parent, resource):
    kind = localname(resource)
    if item.tag == _ATOM + "category":
        require(item.get("term") == item.get("label", kind) == kind)
        require_element_content(item)
        scheme = item.get("scheme")
        require(scheme is None or resource == f"{{{scheme}}}{kind}")
    # A profile entry's title needs its paired ProfileName from check_inventory.
    profile_entry = kind == PROFILE_KIND and parent.tag == _ATOM + "entry"
    if item.tag == _ATOM + "title" and not profile_entry:
        require(item.text == kind)


def check_attributes(item, direct):
    for key in item.attrib:
        name = localname(key).casefold()
        require(name != "nil" and not error_field(name))
        if name == "type":
            require(key == "type" and item in direct)
            # The envelope and entry readers check the values at these positions.
            require(
                item.tag == _ATOM + "title"
                or item.tag == _ATOM + "content"
                and direct[item].tag == _ATOM + "entry"
            )


JOB_ECHO = {"RequestedOperation", "JobParameters"}
JOB_FIELDS = JOB_ECHO | {
    "JobID",
    "Status",
    "TargetUuid",
    "TargetUUID",
    "RequestURL",
    "JobRequestInstance",
    "Results",
    "Progress",
    "TimeStarted",
    "TimeCompleted",
}
# Volume groups and SR-IOV status records are outside this procedure.
JOB_ONLY = {field.casefold() for field in JOB_FIELDS} | {
    "operationname",
    "groupname",
    "parametername",
    "parametervalue",
    "partitionprofilename",
    "returncode",
    "result",
    "detailedstatus",
    "completedtasks",
    "linearprogress",
    "nlsmessage",
    "untranslatedmessage",
    "messagekey",
}


def job_claim(key):
    name = localname(key).casefold()
    return name.startswith("job") or name in JOB_ONLY


def check_declarations(root, resource):
    direct = {child: parent for parent in envelopes(root) for child in parent}
    job = resource in _JOB_TAGS
    options = set()
    for item in root.iter():
        if not job:
            require(not any(job_claim(key) for key in (item.tag, *item.attrib)))
            allowed = REPORTING_OPTIONS.get(item.tag, ())
            if allowed:
                options.update(child for child in item if child.tag in allowed)
        if item.tag in ATOM_DECLARATIONS:
            require(item in direct)
            check_atom_declaration(item, direct[item], resource)
        check_attributes(item, direct)
        if error_field(localname(item.tag).casefold()):
            require(item in options)
            net._leaf(item, net._METADATA)
            require(item.text in {"true", "false", "1", "0"})


def clean_job(root):
    # The facade projects the selected job, leaving feed-level evidence behind.
    [job] = [node for node in root.iter() if node.tag in _JOB_TAGS]
    check_declarations(root, job.tag)
    kind = localname(job.tag)
    for source in envelopes(root):
        net._envelope(source, kind, 1 if source.tag == _ATOM + "feed" else None)
        for child in source:
            require(
                localname(child.tag)
                in {
                    "entry",
                    "id",
                    "title",
                    "category",
                    "link",
                    "published",
                    "updated",
                    "author",
                    "content",
                    "totalResults",
                    "startIndex",
                    "itemsPerPage",
                }
            )
    return job


def check_job_shape(entry, job, ns):
    prefix = "{" + ns + "}"
    for item in job.iter():
        require(item.tag.startswith(prefix))
        if item.tag != prefix + "RequestURL":
            net._attributes(item, {"kb", "kxe", "ksv", "schemaVersion"})
    net._unique_children(job)
    fields = {localname(item.tag): item for item in job}
    require({"JobID", "Status"} <= fields.keys())
    require(
        fields.keys()
        <= JOB_FIELDS | {"SystemUUID", "ManagedSystemUUID", "PartitionUUID", "Metadata"}
    )
    if "Metadata" in fields:
        check_job_metadata(entry, fields["Metadata"], ns)
    if "Results" in fields:
        require_element_content(fields["Results"])
    if "Progress" in fields:
        check_progress(fields["Progress"], ns)
    check_echo(fields)


def check_job_metadata(entry, metadata, ns):
    [atom] = metadata
    require_element_content(metadata)
    require(atom.tag == f"{{{ns}}}Atom")
    net._unique_children(atom)
    for field in atom:
        net._leaf(field, net._METADATA)
        if localname(field.tag) == "AtomID":
            require(resource_uuid_key(field.text) == _entry_key(observed(entry)))
        else:
            require(
                localname(field.tag) == "AtomCreated" and observed(field.text).strip()
            )


def check_progress(progress, ns):
    if optional_element(progress, ns, "CompletedTasks") is None:
        _save_fields(progress)
        return
    _check_save_progress(progress)
    # The shared check only tests metadata multiplicity for Web jobs.
    optional_element(progress, ns, "CompletedTasks/Metadata")
    value = observed(scalar(progress, "LinearProgress", ns))
    require(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value) and Decimal(value) <= 100)


def check_echo(fields):
    if "JobRequestInstance" in fields:
        require(not JOB_ECHO.intersection(fields))
        fields = _save_fields(fields["JobRequestInstance"], *JOB_ECHO)
    if "RequestedOperation" in fields:
        _save_fields(fields["RequestedOperation"], "OperationName", "GroupName")
    if "JobParameters" in fields:
        parameter = _save_fields(fields["JobParameters"], "JobParameter")[
            "JobParameter"
        ]
        _save_fields(parameter, "ParameterName", "ParameterValue")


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
    "VirtualSwitch": SYSTEM | {"SwitchID", "SwitchName", "SwitchMode"},
}
RESERVED = set(PLACEMENT) | {"AtomID", "AtomCreated", "UUID", "ManagedSystemUUID"}
MEMORY = "AssociatedSystemMemoryConfiguration"
LIMIT = "ConfigurableSystemMemory"


BASE = "/rest/api/uom"
NETWORKS = "AssociatedSystemIOConfiguration/AssociatedSystemVirtualNetwork/"
PORTS = (
    "AssociatedSystemIOConfiguration/SRIOVAdapters/IOAdapterChoice/"
    "SRIOVAdapter/EthernetLogicalPorts/link"
)
SYSTEM_LINKS = {
    "ManagedSystem": {
        "AssociatedLogicalPartitions/link": "LogicalPartition",
        "AssociatedVirtualIOServers/link": "VirtualIOServer",
        "AssociatedSystemProcessorConfiguration/SharedProcessorPool/link": "SharedProcessorPool",
        NETWORKS + "NetworkBridges/link": "NetworkBridge",
        NETWORKS + "VirtualNetworks/link": "VirtualNetwork",
        NETWORKS + "VirtualSwitches/link": "VirtualSwitch",
    },
    "VirtualSwitch": {"VirtualNetworks/link": "VirtualNetwork"},
    "LogicalPartition": {"ProcessorPool": "SharedProcessorPool"},
}


def related_member(link, origin, parent, kind):
    require(relation(link) == "related")
    path = checked_reference(link, origin)
    prefix, _, uid = path.rpartition("/")
    require(prefix == f"{parent}/{kind}")
    return resource_uuid_key(uid)


def control_links(node, origin, kind, uid):
    if kind not in {"LogicalPartition", "VirtualIOServer"}:
        return
    parent = f"{BASE}/{kind}/{uid}"
    fields = {
        "AssociatedPartitionProfile": PROFILE_KIND,
        "PartitionProfiles/link": PROFILE_KIND,
        "ClientNetworkAdapters/link": NIC,
        "VirtualSCSIClientAdapters/link": "VirtualSCSIClientAdapter",
    }
    if kind == "VirtualIOServer":
        fields["StoragePools/link"] = "VolumeGroup"
    for field, child in fields.items():
        for link in node.findall(_UOM + field.replace("/", "/" + _UOM)):
            related_member(link, origin, parent, child)
            yield link


def check_slots(node, container, slot):
    for field in ("MaximumVirtualIOSlots", "CurrentMaximumVirtualIOSlots"):
        check_slot_field(node, container, field, slot)


def check_slot_field(node, container, field, slot):
    path = container + "/" + field
    limit = optional_element(node, UOM_NS, path)
    for item in node.iter():
        require(all(localname(key) != field for key in item.attrib))
        if localname(item.tag) == field:
            require(item is limit)
    if limit is not None:
        require(
            container == "PartitionIOConfiguration" or field == "MaximumVirtualIOSlots"
        )
        net._leaf(limit, net._METADATA)
        value = observed(scalar(node, path))
        require(re.fullmatch("[1-9][0-9]*", value))
        require(slot < int(value))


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
    reserved = RESERVED | LPAR | PROFILE
    if kind == "VirtualSwitch":
        reserved.update(PLACEMENT[kind], {"SwitchUUID", "VirtualSwitchUUID"})
    if kind == "ManagedSystem":
        direct.update(
            optional_element(node, UOM_NS, field)
            for field in ("State", MEMORY, MEMORY + "/" + LIMIT)
        )
        reserved = RESERVED | SYSTEM | {"State", MEMORY, LIMIT}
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


CLIENT_DEVICES = {
    "ClientNetworkAdapter",
    "VirtualSCSIClientAdapter",
    "TrunkAdapter",
    "VirtualNICDedicated",
    "VirtualNICShared",
    "HostEthernetAdapterLogicalPort",
    "SRIOVEthernetLogicalPort",
    "SRIOVRoCELogicalPort",
}


def device_kind(field):
    return localname(field).removeprefix("Associated").removeprefix("Profile")


def check_devices(node, *, allowed=None):
    # Saved devices can be nested inside ProfileVirtualIOAdapterSubclass.
    for child in node.iter():
        for key in child.attrib:
            require(device_kind(key).removesuffix("s") not in CLIENT_DEVICES)
        if child is allowed:
            continue
        name = device_kind(child.tag)
        require(name not in CLIENT_DEVICES)
        if name.removesuffix("s") in CLIENT_DEVICES:
            require(optional_element(node, UOM_NS, localname(child.tag)) is child)
            net._leaf(child, net._METADATA)
            require_element_content(child)


def checked_root(response, path, kind, *, created=False):
    require(created or response.status_code == 200)
    payload = observed_payload(response, path) if created else _payload(response, path)
    if not payload:
        raise ValueError("Missing XML observation")
    root = _root(payload)
    check_declarations(root, _UOM + kind)
    check_spellings(root)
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
    for entry, _ in pairs:
        net._envelope(entry, kind, None)
    return pairs


def checked_reference(link, origin):
    target = _reference(link.get("href"), origin, "")
    require(target == _path(_href(link)))
    return target


def links(root):
    return {
        item
        for item in root.iter()
        if localname(item.tag) == "link" or {"href", "rel"} & item.attrib.keys()
    }


def check_spellings(root, relative=()):
    # Only the job reader can identify the two relative forms. Its role
    # checks still bind the exact companion and save echo to the original job.
    for link in links(root):
        require(link.get("rel", "").isascii())
        href = observed(link.get("href"))
        parts = _parts(href)
        require(parts.query is None and parts.fragment is None)
        require("%" not in href)
        if link in relative:
            require(not parts.scheme and parts.authority is None)
            require(not parts.path.startswith("/"))
        else:
            check_rooted(parts)


def check_rooted(parts):
    if parts.scheme:
        require(parts.scheme == "https" and parts.authority)
    else:
        require(parts.authority is None)
    require(parts.path.startswith("/rest/api/uom/"))
    require(not {"", ".", ".."}.intersection(parts.path.split("/")[1:]))


def relation(link):
    net._link(link, LINK_ATTRIBUTES)
    return observed(link.get("rel")).casefold()


def envelopes(root):
    if root.tag == _ATOM + "feed":
        yield root
        yield from root.findall(_ATOM + "entry")
    elif root.tag == _ATOM + "entry":
        yield root


def job_self(source, link, origin, ident, path):
    # The facade binds SELF and its optional V10R3 companion to the handle.
    if link.get("href") == "nulljobs/" + ident:
        require(source.tag == _ATOM + "entry")
        return
    checked_reference(link, origin)
    # The request parser drops final semicolon parameters. Preserve the original ID too.
    require(canonical_job_path(_href(link)) == path)
    require(_job_request_path(ident, link.get("href")) == path)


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
    if client.references:
        client.check_members()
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
        adapters = [r for r in adapters if r[0] != args.lpar]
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


async def attach(client, args):
    spec = api.ClientNetworkAdapterSpec(args.vlan, args.slot, args.switch_id)
    added = await api.add_network_adapter(
        client, client.guest, spec, system_name_or_uuid=args.system_uuid
    )
    require(resource_uuid_key(added.lpar_uuid) == client.key)
    nic = added.adapter
    if not client.attached or nic is None:
        raise ValueError("Missing adapter evidence")
    require((resource_uuid_key(nic.uuid), nic.mac) == client.adapter)
    require(
        (nic.slot_number, nic.port_vlan_id, nic.virtual_switch_id)
        == (args.slot, args.vlan, args.switch_id)
    )


def check_save_target(client, result):
    require(resource_uuid_key(result.lpar_uuid) == client.key)
    require(resource_uuid_key(result.system_uuid) == resource_uuid_key(client.system))
    require(result.profile_name == client.args.fresh)


async def save(client, args):
    submit = await api.save_current_partition_profile(
        client,
        client.guest,
        args.fresh,
        system_name_or_uuid=args.system_uuid,
        exclusive_writer_window=True,
    )
    require(client.saved and submit.execution == "submitted" and not submit.diagnostics)
    job = submit.job
    if job is None:
        raise ValueError("Missing original save job")
    check_save_target(client, submit)
    _api_profiles._validate_handle(client, job)
    client.submission = submit
    outcome = await api.wait_for_job(client, job.job_id, job_href=job.job_href)
    require(outcome.found and not outcome.timed_out and not outcome.error)
    require(outcome.job_id == job.job_id and outcome.status == "COMPLETED_OK")
    proof = await api.save_current_partition_profile(
        client,
        client.guest,
        args.fresh,
        phase="verify",
        job=job,
        system_name_or_uuid=args.system_uuid,
        exclusive_writer_window=True,
    )
    require(proof.job == job and not proof.diagnostics)
    check_save_target(client, proof)
    require(proof.execution == "completed" and proof.return_code == "0")
    require(
        proof.verification == "verified"
        and not proof.unavailable_fields
        and not proof.mismatched_fields
    )
    required = {"DesiredProcessors", "DesiredMemory", "adapter_slots"}
    required.update(
        f"ethernet[{args.slot}].{field}" for field in ("mac", "switch", "vlan")
    )
    require(required.issubset(proof.checked_fields))
    if proof.profile is None:
        raise ValueError("Missing saved profile evidence")
    require(proof.profile.name == args.fresh)
    require(resource_uuid_key(proof.profile.lpar_uuid) == client.key)
    require(resource_uuid_key(proof.profile.uuid) == client.fresh_key)


async def check(args, config, stamp, creation, result):
    async with ControlClient(config, args, stamp, result) as client:
        await _api_profiles._version(client)
        baseline = await client.snapshot()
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
        require(await client.snapshot() == baseline)
        result.create, result.attach = "PASS", "FAIL"
        witness = _OwnerWitness(
            args.system_uuid, args.system, client.guest, args.lpar, client.authorize
        )
        with _observe_mutation_owner(witness):
            await attach(client, args)
            require(await client.snapshot() == baseline)
            result.attach, result.save = "PASS", "FAIL"
            await save(client, args)
            require(await client.snapshot() == baseline)
            result.save, result.delete = "PASS", "FAIL"
            client.authorized = False
            try:
                deleted = await api.delete_lpar(
                    client, client.guest, system_name_or_uuid=args.system_uuid
                )
            except HMCTransportError:
                if client.deleting:
                    await client.restored(baseline)
                raise
        require(client.deleting and resource_uuid_key(deleted.lpar_uuid) == client.key)
        await client.restored(baseline)
    result.delete = "PASS"


OPERATIONS = {
    "create": "lpar.create",
    "attach": "adapter.add_network",
    "save": "lpar_profile.save_current",
    "delete": "lpar.delete",
}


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
        for key in OPERATIONS:
            if getattr(result, key) == "FAIL":
                setattr(result, key, "INTERRUPTED")
                break
    except Exception:  # noqa: BLE001 - private errors become a failing safe result.
        code = 1 if started else 2
    finally:
        logging.disable(previous)
    for key, operation in OPERATIONS.items():
        outcome = getattr(result, key)
        print(
            f"lpar-lifecycle {operation} commit={commit} {outcome} cleanup={result.cleanup}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
