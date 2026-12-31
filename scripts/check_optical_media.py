"""Operator-approved optical media cycle. See docs/live-testing.md."""

from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import re
import shlex
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Never

import httpx

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import _api_inventory as partitions  # noqa: E402 - filter dependency warnings first
from hmcpctl import _api_storage_mutations as storage  # noqa: E402
from hmcpctl import api, config  # noqa: E402
from hmcpctl._api_lifecycle import mutation_target  # noqa: E402
from hmcpctl._api_profile_evidence import _scsi, _slot  # noqa: E402
from hmcpctl._api_xml import created_document, observed_feed, scalar  # noqa: E402
from hmcpctl._resource_uuid import resource_link_key, resource_uuid_key  # noqa: E402
from hmcpctl.client import inventory, mapping_inventory  # noqa: E402
from hmcpctl.client._response_text import observed_payload  # noqa: E402
from hmcpctl.client.client_storage import mapping_lpar_uuid  # noqa: E402
from hmcpctl.client.volume_group_inventory import _check_links, _reference  # noqa: E402
from hmcpctl.client.volume_group_lifecycle import _owners  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.documents.storage import (  # noqa: E402
    device_identity,
    named_storage_children,
    storage_mapping_id,
    storage_quantity,
    volume_group_state,
)
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.operations.storage import iso_upload, optical  # noqa: E402
from hmcpctl.ssh.commands import parse_hmc_result_rows  # noqa: E402
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.ssh.vios_optical import require_device_name, require_media_name  # noqa: E402
from hmcpctl.xmlutil import WEB_NS, element_to_dict, leaf_text  # noqa: E402

FILE = "/rest/api/web/File"
OPERATIONS = (
    "media.list",
    "media.upload_iso",
    "media.mount",
    "media.list_mappings",
    "media.unmount",
    "media.delete",
)
ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "SSLKEYLOGFILE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
}
INTERRUPTS = (KeyboardInterrupt, asyncio.CancelledError)


def require(condition: object) -> None:
    if not condition:
        raise ValueError(
            "Stop and compare approved identities and resource evidence privately"
        )


class SafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise ValueError(message)


def arguments(argv):
    parser = SafeParser(add_help=False, allow_abbrev=False)
    flags = (
        "profile",
        "hmc-host",
        "system",
        "system-uuid",
        "lpar",
        "lpar-uuid",
        "vios",
        "vios-uuid",
        "group",
        "group-uuid",
        "repository",
        "media",
        "size",
        "sha256",
        "target",
    )
    for flag in flags:
        parser.add_argument("--" + flag, required=True, action="append")
    parser.add_argument("--approve-write", required=True, action="count")
    args = parser.parse_args(argv)
    require(args.approve_write == 1)
    for flag in flags:
        key = flag.replace("-", "_")
        [value] = getattr(args, key)
        require(value and value.isprintable() and value.strip() == value)
        setattr(args, key, value)
    ids = (args.system_uuid, args.lpar_uuid, args.vios_uuid, args.group_uuid)
    require(len({resource_uuid_key(uid) for uid in ids}) == len(ids))
    require_device_name(args.target)
    require_media_name(args.media)
    require(re.fullmatch("[0-9a-f]{64}", args.sha256))
    require(re.fullmatch("[0-9]+", args.size))
    args.size = int(args.size)
    require(0 < args.size <= iso_upload.MAX_DOWNLOAD_SIZE_BYTES)
    return args


def tested_commit():
    require(not any(k.upper().startswith("GIT_") for k in os.environ))
    require(Path(api.__file__).resolve() == ROOT / "src/hmcpctl/api.py")

    def git(*args):
        return subprocess.run(
            ["git", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout

    require(not git("status", "--porcelain", "--untracked-files=all"))
    sha = git("rev-parse", "--verify", "HEAD").strip()
    require(re.fullmatch("[0-9a-f]{40}", sha))
    return sha


def configuration(args):
    require(
        not any(
            k.upper().startswith("HMC_") or k.upper() in OVERRIDES for k in os.environ
        )
    )
    doc = config.load_config_document()
    fields = config._resolved_profile_fields(doc.data, doc.path, args.profile)
    require(type(fields.get("port")) is int)
    cfg = api.HMCConfig.from_mapping(fields)
    require(cfg.host == args.hmc_host and 1 <= cfg.port <= 65535)
    require(cfg.verify_ssl and cfg.ssh_verify_host_key)
    for key in ("timeout", "ssh_timeout", "upload_timeout"):
        timeout = getattr(cfg, key)
        require(
            not isinstance(fields.get(key), bool)
            and math.isfinite(timeout)
            and timeout > 0
        )
    cfg.validate_credentials()
    require(not sys.stdin.isatty())
    args.url = sys.stdin.readline().removesuffix("\n")
    url = httpx.URL(args.url)
    require(url.scheme == "https" and not url.userinfo and not url.fragment)
    require(str(url) == args.url)
    iso_upload.require_allowlisted_iso_url(args.url, cfg.iso_url_allowlist_entries)
    return cfg


def same(left, right):
    return resource_uuid_key(left) == resource_uuid_key(right)


@dataclass
class Result:
    index: int = 0
    cleanup: str = "not-needed"


def mapping_set(rows):
    indexed = {storage_mapping_id(row): row for row in rows}
    require(None not in indexed and len(indexed) == len(rows))
    return indexed


def document_mappings(node):
    return mapping_set([element_to_dict(m) for m in mapping_inventory._rows(node)])


def medium(row):
    item = optical._optical_media(row)
    device = leaf_text(row["MediaUDID"])
    require(isinstance(device, str) and device.strip() and item.size_mib)
    return item, device


def repositories(resource):
    return named_storage_children(
        resource.get("MediaRepositories", ""),
        "VirtualMediaRepository",
        "RepositoryName",
    )


class CheckedClient(api.HMCClient):
    """Bind storage decisions to the same evidence the facade consumes."""

    original: tuple[dict, dict, dict, dict]
    receipt: httpx.Response

    def __init__(self, cfg, a, result):
        super().__init__(cfg)
        self.a, self.result = a, result
        self.numbers = {}
        self.stamp = None
        self.baseline = None
        self.groups = None
        self.listed = []
        self.current_group = None
        self.vios_views = []
        self.image = None
        self.sent = False
        self.file = None
        self.edit = None
        self.approved = {}
        self.mappings = {}
        self.images = None
        self.pending_mappings: list[dict] | None = None
        self.reconciling = False
        server = f"/rest/api/uom/VirtualIOServer/{a.vios_uuid}"
        self.group_path = f"{server}/VolumeGroup/{a.group_uuid}"
        self.map_path = server + "?group=ViosSCSIMapping"

    def owner(self, text):
        require(
            ownership.parse_lpar_ownership_owner(text)
            == (self.config.agent_id or "hmcpctl")
        )
        require(ownership._STAMP_PREFIX.match(text) and text.count("[hmcpctl") == 1)
        if self.stamp is None:
            self.stamp = text
        require(text == self.stamp)

    async def _system_summaries(self, *, require_complete):
        require(require_complete)
        values = await super()._system_summaries(require_complete=True)
        [frame] = [
            v
            for v in values
            if v["SystemName"] == self.a.system or same(v["UUID"], self.a.system_uuid)
        ]
        require(same(frame["UUID"], self.a.system_uuid))
        require(frame["SystemName"] == self.a.system and frame["State"] == "operating")
        return values

    def partition(self, node, kind):
        guest = kind == "LogicalPartition"
        name = self.a.lpar if guest else self.a.vios
        require(scalar(node, "PartitionName") == name)
        require(
            scalar(node, "PartitionState") == ("not activated" if guest else "running")
        )
        number = inventory.number(node, "PartitionID")
        require(number > 0 and self.numbers.setdefault(name, number) == number)
        require(
            scalar(node, "PartitionType")
            == ("AIX/Linux" if guest else "Virtual IO Server")
        )
        if guest:
            self.owner(scalar(node, "Description"))
        if guest or node.find(f"{{{UOM_NS}}}IsOperationInProgress") is not None:
            require(scalar(node, "IsOperationInProgress") == "false")

        if not guest and node.find(f"{{{UOM_NS}}}MediaRepositories") is not None:
            self.vios_views.append(element_to_dict(node))
            self.compare_repositories()

    def compare_repositories(self):
        # VIOS observations can precede the first group read after a change.
        if self.vios_views and self.current_group is not None:
            _owners([self.current_group], self.vios_views)
            self.vios_views.clear()

    def check_partition(self, path, response):
        a = self.a
        if resource_link_key(path) == resource_link_key(
            f"/rest/api/uom/LogicalPartition/{a.lpar_uuid}"
        ):
            observed = partitions._partition_detail(
                self, (a.lpar_uuid, a.lpar), a.system_uuid, response, path
            )
            if observed is None:
                raise ValueError("Confirm the approved guest before continuing")
            self.partition(observed[1], "LogicalPartition")
        for kind, name, uid in (
            ("LogicalPartition", a.lpar, a.lpar_uuid),
            ("VirtualIOServer", a.vios, a.vios_uuid),
        ):
            route = f"/rest/api/uom/ManagedSystem/{a.system_uuid}/{kind}"
            if resource_link_key(path) == resource_link_key(route):
                entries = observed_feed(
                    response, path, f"{{{UOM_NS}}}{kind}", require_body=True
                )
                items = partitions._partition_rows(
                    self, entries, a.system_uuid, None, kind
                )
                [(row, node)] = [
                    (r, n) for r, n in items if r.name == name or same(r.uuid, uid)
                ]
                require(same(row.uuid, uid))
                self.partition(node, kind)
                if kind == "VirtualIOServer":
                    self.feed_mappings(node)

    def feed_mappings(self, node):
        if node.find(f"{{{UOM_NS}}}VirtualSCSIMappings") is None:
            return
        observed = document_mappings(node)
        if self.pending_mappings is None:
            require(observed == self.mappings)
        else:
            self.pending_mappings.append(observed)

    async def list_volume_groups(self, vios_uuid):
        a = self.a
        require(same(vios_uuid, a.vios_uuid))
        rows = await super().list_volume_groups(vios_uuid)
        inventory.group_system(rows, a.system_uuid)
        selected = storage._listed_group(rows, a.group_uuid)
        snapshot = {
            resource_uuid_key(r["UUID"]): leaf_text(r["Resource"]["GroupName"])
            for r in rows
        }
        if self.groups is None:
            self.groups = snapshot
        require(snapshot == self.groups)
        for row in rows:
            if not same(row["UUID"], a.group_uuid):
                require(not repositories(row["Resource"]))
        self.listed = rows
        self.advertised = self.repository(selected["Resource"])
        if self.images is not None and not self.reconciling:
            require(self.advertised == self.images)
        return rows

    def repository(self, resource):
        a = self.a
        inventory.group_system([{"Resource": resource}], a.system_uuid)
        group = volume_group_state(resource, a.group_uuid, "optical media")
        [(name, repo)] = group.repositories.items()
        require(group.name == a.group and name == a.repository)
        require("VirtualDisks" in group.child_collections)
        size = storage_quantity(repo, "RepositorySize", "optical media")
        require(size is not None and size > 0)
        for disk in group.disks.values():
            device_identity(disk)
        rows = named_storage_children(
            repo["OpticalMedia"], "VirtualOpticalMedia", "MediaName"
        )
        images = {
            k: (*medium(row), leaf_text(row.get("MountType")))
            for k, row in rows.items()
        }
        peers = {k: v for k, v in images.items() if k != a.media}
        require(all(mode for _, _, mode in peers.values()))
        # Free space and this one approved image may change during the cycle.
        stable = (
            group.group_identifiers,
            group.capacity,
            group.pv_identities,
            group.disks,
            size,
            peers,
        )
        if self.baseline is None:
            self.baseline = stable
        require(stable == self.baseline)
        self.current_group = {"Resource": resource}
        self.compare_repositories()
        return images

    async def _media_response(self, vios_uuid, vg_uuid):
        a = self.a
        require(same(vios_uuid, a.vios_uuid))
        response = await super()._media_response(vios_uuid, vg_uuid)
        if not same(vg_uuid, a.group_uuid):
            require(response.status_code == 200 and response.content)
            require(
                inventory.upload_identity(response, self.listed, a.system_uuid) is None
            )
            return response
        _, resource, _ = inventory.media_document(
            response, self.listed, a.system_uuid, None
        )
        images = self.repository(resource)
        if self.sent and self.image is None and not self.reconciling:
            self.visibility(images)
        else:
            require(images == self.advertised)
        self.detail = images
        self.group_tag = response.headers.get("ETag")
        return response

    def visibility(self, images):
        a = self.a
        if images == self.images:
            return
        others = images.copy()
        item, device, _ = others.pop(a.media)
        require(others == self.images and item.size_mib * 1048576 == a.size)
        require(device not in {d for _, d, _ in others.values()})
        require(device not in referenced_devices(self.mappings))
        self.image = item, device
        self.images = images

    @staticmethod
    def check_locations(response, expected):
        path, _, projection = expected.partition("?")
        for header in ("Location", "Content-Location"):
            locations = response.headers.get_list(header)
            if locations:
                [location] = locations
                require(
                    _reference(location, str(response.request.url), projection) == path
                )

    def file_receipt(self, response):
        a = self.a
        require(response.status_code in (200, 201))
        document = created_document(response, f"{{{WEB_NS}}}File")
        if document is None or document[0] is None:
            raise ValueError("Check the web File identity before uploading")
        entry, node = document[0], document[1]
        uid = scalar(node, "FileUUID", WEB_NS)
        require(same(inventory._entry_key(entry), uid))
        atom = scalar(node, "Metadata/Atom/AtomID", WEB_NS)
        require(atom is None or same(atom, uid))
        target = f"{FILE}/{resource_uuid_key(uid)}"
        self.check_locations(response, target)
        _check_links(entry, {target}, str(response.request.url), plain=True)
        require(same(scalar(node, "TargetVirtualIOServerUUID", WEB_NS), a.vios_uuid))
        require(scalar(node, "Filename", WEB_NS) == a.media)
        require(scalar(node, "ExpectedFileSizeInBytes", WEB_NS) == str(a.size))
        require(scalar(node, "FileEnumType", WEB_NS) == "BROKERED_MEDIA_ISO")
        self.file = resource_uuid_key(uid)

    async def _web_file_create(self, vios_uuid, filename, size_bytes):
        await self.read_repository()
        require(self.images == self.detail)
        require(same(vios_uuid, self.a.vios_uuid))
        require((filename, size_bytes) == (self.a.media, self.a.size))
        self.result.cleanup = "unresolved"
        handle = await super()._web_file_create(vios_uuid, filename, size_bytes)
        require(same(handle, self.file))
        return handle

    async def _web_file_delete(self, file_uuid):
        # ADR 0177 invokes release even after a lost reply. Leave that File for inspection.
        require(
            self.image is not None
            and sys.exception() is None
            and same(file_uuid, self.file)
        )
        await super()._web_file_delete(file_uuid)

    async def read_repository(self):
        a = self.a
        for row in await self.list_volume_groups(a.vios_uuid):
            await self._media_response(a.vios_uuid, row["UUID"])
        return self.detail

    def compare_mapping(self, response, expected):
        node, resource = self.document(response, "VirtualIOServer")
        self.partition(node, "VirtualIOServer")
        require(
            storage.parent_system(resource) == resource_uuid_key(self.a.system_uuid)
        )
        require(document_mappings(node) == expected)

    @staticmethod
    def document(response, kind):
        payload = observed_payload(response, response.request.url.path)
        [(node, row)] = inventory._document_rows(
            response, kind, payload, collection=False
        )
        return node, row["Resource"]

    def submitted(self, response):
        stage = self.result.index
        require(response.status_code in (200, 201))
        kind = "VolumeGroup" if stage == 5 else "VirtualIOServer"
        require(storage.installation_receipt(self, response, kind).job is None)
        self.check_locations(response, self.edit)
        self.receipt = response
        self.approved.clear()
        self.edit = None
        if stage == 4:
            self.mappings = self.original[1]
            if response.content:
                self.compare_mapping(response, self.mappings)
        if stage == 5:
            self.images = self.advertised = self.original[0]
            if response.content:
                _, resource = self.document(response, kind)
                require(self.repository(resource) == self.images)

    async def _request(self, method, path, **kwargs):
        route = resource_link_key(path)
        if method == "POST":
            require(self.edit == route)
            tag = kwargs["headers"]["If-Match"]
            require(tag == self.approved[route])
        if (method == "PUT" and path.startswith(FILE + "/")) or (
            method == "POST" and self.result.index == 5
        ):
            self.current_group = None
        response = await super()._request(method, path, **kwargs)
        if method == "GET":
            self.observation(path, response)
        elif method == "POST":
            self.submitted(response)
        elif path == FILE:
            self.file_receipt(response)
        elif path.startswith(FILE + "/"):
            require(response.status_code == 204 and not response.content)
            require(
                "link" not in response.headers
                and "content-range" not in response.headers
            )
            self.check_locations(response, f"{FILE}/{self.file}")
            if method == "PUT":
                self.approved.clear()
                self.sent = True
        return response

    def observation(self, path, response):
        self.check_partition(path, response)
        route = resource_link_key(path)
        if not self.reconciling and route in (
            resource_link_key(self.map_path),
            resource_link_key(self.group_path),
        ):
            [tag] = response.headers.get_list("ETag")
            require(
                tag
                and tag.strip() == tag
                and tag != "*"
                and "," not in tag
                and not tag.startswith("W/")
            )
            if route in self.approved:
                require(tag == self.approved[route])
        if self.pending_mappings is None and route == resource_link_key(self.map_path):
            self.compare_mapping(response, self.mappings)


def referenced_devices(rows):
    return {
        medium(row["Storage"]["VirtualOpticalMedia"])[1]
        for row in rows.values()
        if "VirtualOpticalMedia" in row.get("Storage", {})
    }


async def native(client, command, fields):
    output = await run_hmc_command(
        client.config,
        f"{command} -F {fields} --header",
        include_stderr=True,
        max_output_bytes=1 << 20,
    )
    return parse_hmc_result_rows(output, fields.split(","), "optical media")


async def identities(client):
    a = client.a
    frames = await native(client, "lssyscfg -r sys", "uuid,name,state")
    [frame] = [
        f for f in frames if f["name"] == a.system or same(f["uuid"], a.system_uuid)
    ]
    require(same(frame["uuid"], a.system_uuid))
    require(frame["name"] == a.system and frame["state"] == "Operating")
    rows = await native(
        client,
        f"lssyscfg -r lpar -m {shlex.quote(a.system)}",
        "uuid,name,lpar_id,lpar_env,state",
    )
    for name, uid, role, state in (
        (a.lpar, a.lpar_uuid, "aixlinux", "Not Activated"),
        (a.vios, a.vios_uuid, "vioserver", "Running"),
    ):
        number = str(client.numbers[name])
        [row] = [
            r
            for r in rows
            if r["name"] == name or r["lpar_id"] == number or same(r["uuid"], uid)
        ]
        require(
            same(row["uuid"], uid) and row["name"] == name and row["lpar_id"] == number
        )
        require(row["lpar_env"] == role and row["state"] == state)


async def adapters(client):
    a = client.a
    slots = await native(
        client,
        f"lshwres -r virtualio --rsubtype scsi -m {shlex.quote(a.system)}",
        "lpar_name,lpar_id,slot_num,adapter_type,remote_lpar_name,remote_lpar_id,remote_slot_num",
    )
    known = [(str(i), name) for name, i in client.numbers.items()]
    require(_virtual_slots_consistent(slots, known_partitions=known))
    return {
        (r["lpar_name"], r["lpar_id"], r["slot_num"]): (
            r["adapter_type"],
            r["remote_lpar_name"],
            r["remote_lpar_id"],
            r["remote_slot_num"],
        )
        for r in slots
    }


def mapped(client, row, slots, guests):
    a = client.a
    backing = row["Storage"]["VirtualOpticalMedia"]
    require(medium(backing) == client.image)
    if "VolumeGroup" in backing:
        href = backing["VolumeGroup"]["href"]
        require(
            _reference(href, client._rest_base_url, "")
            == resource_link_key(client.group_path)
        )
    require(same(mapping_lpar_uuid(row), a.lpar_uuid))
    server = row["ServerAdapter"]
    require(leaf_text(server["BackingDeviceName"]) == a.media)
    vios, guest = client.numbers[a.vios], client.numbers[a.lpar]
    require(_slot(server["RemoteLogicalPartitionID"]) == guest)
    local = _slot(server["VirtualSlotNumber"])
    remote = _slot(server["RemoteSlotNumber"])
    [(slot, (_, owner, peer))] = guests.items()
    require((slot, owner, peer) == (remote, vios, local))
    require(
        slots.pop((a.vios, str(vios), str(local)))
        == ("server", a.lpar, str(guest), str(remote))
    )
    require(
        slots.pop((a.lpar, str(guest), str(remote)))
        == ("client", a.vios, str(vios), str(local))
    )


async def inspect_state(client):
    a = client.a
    target = await mutation_target(client, a.lpar_uuid, a.system_uuid, False)
    require(target.system == a.system and target.name == a.lpar)
    await ownership.authorize_lpar_mutation(client, a.system, a.lpar)
    # Collect feed evidence until the grouped read establishes this inspection's state.
    client.pending_mappings = []
    await storage._server(client, a.vios_uuid, a.system_uuid)
    await identities(client)
    server = storage._Server(a.vios_uuid, a.system_uuid, client.numbers[a.vios], a.vios)
    view = await storage._view(
        client, server, client=a.lpar_uuid, number=client.numbers[a.lpar]
    )
    client.partition(view.node, "VirtualIOServer")
    client.mappings = mapping_set(view.rows)
    reports = client.pending_mappings
    client.pending_mappings = None
    slots = await adapters(client)
    guests = await _scsi(client, target, corroborate=True)
    images = await client.read_repository()
    require(all(report == client.mappings for report in reports))
    client.approved = {
        resource_link_key(client.map_path): view.etag,
        resource_link_key(client.group_path): client.group_tag,
    }
    return images, client.mappings.copy(), slots, guests


def fresh(client):
    a = client.a
    images, rows, prior, guests = client.original
    require(not guests and a.media not in images)
    for (local, _, _), (_, remote, remote_id, _) in prior.items():
        require(a.lpar not in (local, remote))
        require(remote_id != str(client.numbers[a.lpar]))
    for identity, row in rows.items():
        require(identity.split("/")[1] != a.target)
        require(not same(mapping_lpar_uuid(row), a.lpar_uuid))
        require(leaf_text(row["ServerAdapter"].get("BackingDeviceName")) != a.media)
        backing = row.get("Storage", {}).get("VirtualOpticalMedia", {})
        require(leaf_text(backing.get("MediaName")) != a.media)


async def listed(client):
    a = client.a
    rows = await api.list_optical_media(
        client, a.vios_uuid, a.group_uuid, system_name_or_uuid=a.system_uuid
    )
    require(client.detail == client.images)
    require(
        {item.name: item for item in rows}
        == {k: x for k, (x, _, _) in client.images.items()}
    )


async def mounted(client):
    a = client.a
    images, rows, slots, guests = await inspect_state(client)
    require(images == client.images)
    if client.receipt.content:
        client.compare_mapping(client.receipt, rows)
    baseline = client.original[1]
    [identity] = rows.keys() - baseline.keys()
    require(identity.split("/")[1] == a.target)
    row = rows.pop(identity)
    mapped(client, row, slots, guests)
    require((rows, slots) == (baseline, client.original[2]))
    client.result.index = 3
    [mapping] = await api.list_optical_mappings(
        client, a.vios_uuid, a.lpar_uuid, system_name_or_uuid=a.system_uuid
    )
    require(mapping.mapping_id == identity and mapping.target_device == a.target)
    require(mapping.media_name == a.media and same(mapping.lpar_uuid, a.lpar_uuid))
    require(mapping.raw == row)


async def cycle(client):
    a, result = client.a, client.result
    scope = {"system_name_or_uuid": a.system_uuid}
    prefix = client, a.vios_uuid
    client.original = await inspect_state(client)
    client.images = client.original[0]
    fresh(client)
    await listed(client)

    result.index = 1
    uploaded = await api.upload_iso(
        *prefix,
        a.group_uuid,
        a.media,
        a.url,
        expected_size=a.size,
        expected_sha256=a.sha256,
        **scope,
    )
    require(uploaded.status == "uploaded" and uploaded.media_size_bytes == a.size)
    require(
        uploaded.source_sha256 == a.sha256
        and medium(uploaded.raw["media"]) == client.image
    )
    approved = (client.images, *client.original[1:])
    require(await inspect_state(client) == approved)
    await listed(client)

    result.index = 2
    client.edit = resource_link_key(client.map_path)
    link = await api.mount_optical_media(
        *prefix, a.lpar_uuid, media_name=a.media, target_device=a.target, **scope
    )
    require(link.job is None and same(link.lpar_uuid, a.lpar_uuid))
    await mounted(client)

    result.index = 4
    client.edit = resource_link_key(client.map_path)
    gone = await api.unmount_optical_media(
        *prefix, a.lpar_uuid, media_name=a.media, **scope
    )
    require(gone.job is None and same(gone.lpar_uuid, a.lpar_uuid))
    require(await inspect_state(client) == approved)

    result.index = 5
    client.edit = resource_link_key(client.group_path)
    deleted = await api.delete_optical_media(*prefix, a.group_uuid, a.media, **scope)
    require(deleted.job is None)
    require(await inspect_state(client) == client.original)
    result.cleanup = "restored"


async def execute(a, cfg, result):
    async with CheckedClient(cfg, a, result) as client:
        witness = ownership._OwnerWitness(
            a.system_uuid, a.system, a.lpar_uuid, a.lpar, client.owner
        )
        with ownership._observe_mutation_owner(witness):
            try:
                await cycle(client)
            except (Exception, *INTERRUPTS) as failure:
                if result.cleanup == "unresolved":
                    client.edit = None
                    client.reconciling = True
                    try:
                        observed = await inspect_state(client)
                        if observed == client.original:
                            result.cleanup = "unresolved-baseline"
                    except Exception as error:
                        raise failure from error
                raise


def main(argv: list[str] | None = None) -> int:
    """Emit fixed operation outcomes and a common cleanup status."""
    result = Result()
    commit, started, code = "unavailable", False, 0
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with (
            open(os.devnull, "w") as sink,
            redirect_stdout(sink),
            redirect_stderr(sink),
        ):
            commit = tested_commit()
            a = arguments(argv)
            cfg = configuration(a)
            started = True
            asyncio.run(execute(a, cfg, result))
    except INTERRUPTS:
        code = 130
    except Exception:  # noqa: BLE001 - return failure without disclosing private console data
        code = 1 if started else 2
    finally:
        logging.disable(previous)
    for index, name in enumerate(OPERATIONS):
        outcome = "PASS" if index <= result.index else "SKIP"
        if code and index == result.index:
            outcome = "INTERRUPTED" if code == 130 else "FAIL"
        print(
            f"optical-media {name} commit={commit} {outcome} cleanup={result.cleanup}"
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
