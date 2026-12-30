"""Operator-approved scratch disk cycle. See docs/live-testing.md."""

from __future__ import annotations

import argparse
import asyncio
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

import httpx

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()

from hmcpctl import _api_inventory as partitions  # noqa: E402 - filter dependency warnings first
from hmcpctl import _api_storage_mutations as storage  # noqa: E402
from hmcpctl import api, config  # noqa: E402
from hmcpctl._api_lifecycle import mutation_target  # noqa: E402
from hmcpctl._api_profile_evidence import _scsi, _slot  # noqa: E402
from hmcpctl._api_storage import _mib  # noqa: E402
from hmcpctl._api_xml import observed_feed, scalar  # noqa: E402
from hmcpctl._resource_uuid import resource_link_key, resource_uuid_key  # noqa: E402
from hmcpctl.client import inventory, mapping_inventory  # noqa: E402
from hmcpctl.client._response_text import observed_payload  # noqa: E402
from hmcpctl.client.client_storage import mapping_lpar_uuid  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.documents.storage import storage_mapping_id, validate_virtual_disk  # noqa: E402
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.operations.storage.resources import disk_mappings  # noqa: E402
from hmcpctl.ssh.commands import parse_hmc_result_rows  # noqa: E402
from hmcpctl.ssh.io_inventory import _virtual_slots_consistent  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.xmlutil import element_to_dict, leaf_text  # noqa: E402

OPERATIONS = (
    "storage.create_disk",
    "storage.map",
    "storage.detach_mapping",
    "storage.delete_disk",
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
        "disk",
        "capacity-mib",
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
    require(re.fullmatch("[0-9]+", args.capacity_mib))
    args.capacity_mib = int(args.capacity_mib)
    validate_virtual_disk(args.disk, args.capacity_mib)
    for name in (args.disk, args.target):
        require(re.fullmatch("[a-zA-Z0-9_][a-zA-Z0-9_.-]*", name))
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
    for key in ("timeout", "ssh_timeout"):
        timeout = getattr(cfg, key)
        require(
            not isinstance(fields.get(key), bool)
            and math.isfinite(timeout)
            and timeout > 0
        )
    cfg.validate_credentials()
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


class CheckedClient(api.HMCClient):
    """Bind storage decisions to the same evidence the facade consumes."""

    original: tuple[dict, dict, dict]
    receipt: httpx.Response

    def __init__(self, cfg, a, result):
        super().__init__(cfg)
        self.a, self.result = a, result
        self.numbers = {}
        self.stamp = None
        self.groups = None
        self.disk = None
        self.mappings = {}
        self.expected = None
        self.removal_read = None
        self.reconciling = False
        self.groups_restored = True
        self.approved = {}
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
        if guest:
            require(scalar(node, "IsOperationInProgress") == "false")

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

    def check_groups(self, rows):
        a = self.a
        if self.reconciling:
            snapshot = storage._disk_snapshot(rows, a.group_uuid)
            self.groups_restored &= snapshot == self.groups
            return
        selected = storage._listed_group(rows, a.group_uuid)
        require(leaf_text(selected["Resource"]["GroupName"]) == a.group)
        disks = [d for d in storage._collection(selected) if d.name == a.disk]
        require(disks == ([] if self.disk is None else [self.disk]))
        if self.disk is None:
            require(
                all(
                    d.name != a.disk and d.capacity_mib is not None
                    for r in rows
                    for d in storage._collection(r)
                )
            )
        snapshot = storage._disk_snapshot(
            rows, a.group_uuid, created=a.disk if self.disk else None, proof=self.groups
        )
        if self.groups is None:
            self.groups = snapshot
        require(snapshot == self.groups)

    async def list_volume_groups(self, vios_uuid):
        require(same(vios_uuid, self.a.vios_uuid))
        rows = await super().list_volume_groups(vios_uuid)
        self.check_groups(rows)
        return rows

    def compare_group(self, row):
        require(same(row["UUID"], self.a.group_uuid))
        self.check_groups(
            [row if same(x["UUID"], self.a.group_uuid) else x for x in self.listed]
        )

    def compare_storage(self, path, response):
        if path == resource_link_key(self.map_path):
            kind = "VirtualIOServer"
        elif path == resource_link_key(self.group_path):
            kind = "VolumeGroup"
        else:
            return
        if self.expected:
            require(response.headers.get("ETag") == self.approved[path])
        require(
            "link" not in response.headers and "content-range" not in response.headers
        )
        payload = observed_payload(response, response.request.url.path)
        [(node, row)] = inventory._document_rows(
            response, kind, payload, collection=False
        )
        if kind == "VirtualIOServer":
            self.partition(node, kind)
            require(
                storage.parent_system(row["Resource"])
                == resource_uuid_key(self.a.system_uuid)
            )
            rows = [element_to_dict(m) for m in mapping_inventory._rows(node)]
            require(mapping_set(rows) == self.mappings)
        else:
            inventory.group_system([row], self.a.system_uuid)
            self.compare_group(row)

    def submitted(self, route, response):
        require(response.status_code in (200, 201))
        self.receipt = response
        if self.result.index >= 2:
            # The facade masks acknowledgement failures on removal.
            kind = "VirtualIOServer" if self.result.index == 2 else "VolumeGroup"
            receipt = storage.acknowledgement(self, response, kind)
            require(receipt.job is None)
            self.removal_read = route
            if self.result.index == 2:
                self.mappings = self.original[0]
            else:
                self.disk = None
            if response.content:
                self.compare_storage(route, response)

    async def _request(self, method, path, **kwargs):
        route = resource_link_key(path)
        if method == "POST":
            require(self.expected == route)
            tag = kwargs["headers"]["If-Match"]
            require(tag and tag != "*" and tag == self.approved[route])
            self.expected = None
            self.result.cleanup = "unresolved"
        response = await super()._request(method, path, **kwargs)
        if method == "GET":
            self.check_partition(path, response)
            if self.expected or self.removal_read == route:
                self.compare_storage(route, response)
        elif method == "POST":
            self.submitted(route, response)
        return response

    async def storage_state(self):
        a = self.a
        group = await storage._group(self, a.vios_uuid, a.group_uuid, a.system_uuid)
        self.listed = group.rows
        tag, node, _ = await storage._edit(self, group)
        self.compare_group({**group.listed, "Resource": element_to_dict(node)})
        server = storage._Server(
            a.vios_uuid, a.system_uuid, self.numbers[a.vios], a.vios
        )
        view = await storage._view(
            self, server, client=a.lpar_uuid, number=self.numbers[a.lpar]
        )
        self.partition(view.node, "VirtualIOServer")
        self.approved = {
            resource_link_key(self.group_path): tag,
            resource_link_key(self.map_path): view.etag,
        }
        require(view.etag)
        return mapping_set(view.rows)

    def created(self):
        a = self.a
        row, disk = storage._returned_disk(
            self.receipt, a.system_uuid, a.disk, a.capacity_mib
        )
        require(disk.unique_device_id)
        self.disk = disk
        self.compare_group(row)


async def native(client, command, fields):
    output = await run_hmc_command(
        client.config,
        f"{command} -F {fields} --header",
        include_stderr=True,
        max_output_bytes=1 << 20,
    )
    return parse_hmc_result_rows(output, fields.split(","), "scratch disk")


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
    require(disk_mappings([row], a.group_uuid, a.disk) == [row])
    backing = row["Storage"]["VirtualDisk"]
    require(leaf_text(backing["UniqueDeviceID"]) == client.disk.unique_device_id)
    require(_mib(backing, "DiskCapacity", "map") == a.capacity_mib)
    require(same(mapping_lpar_uuid(row), a.lpar_uuid))
    server = row["ServerAdapter"]
    require(leaf_text(server["BackingDeviceName"]) == a.disk)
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
    mappings = await client.storage_state()
    await identities(client)
    slots = await adapters(client)
    guests = await _scsi(client, target, corroborate=True)
    client.mappings = mappings
    return mappings.copy(), slots, guests


async def cycle(client):
    a, result = client.a, client.result
    scope = {"system_name_or_uuid": a.system_uuid}
    baseline, prior, guests = await inspect_state(client)
    client.original = baseline, prior, guests
    require(not guests)
    for (local, _, _), (_, remote, remote_id, _) in prior.items():
        require(a.lpar not in (local, remote))
        require(remote_id != str(client.numbers[a.lpar]))
    for identity, row in baseline.items():
        require(identity.split("/")[1] != a.target)
        require(not same(mapping_lpar_uuid(row), a.lpar_uuid))
    prior_mappings = tuple(baseline.values())
    planned = storage.VirtualDiskIdentity(a.disk, None, a.capacity_mib)
    storage._reject_references(prior_mappings, planned)
    prefix = (client, a.vios_uuid)
    client.expected = resource_link_key(client.group_path)
    created = await api.create_virtual_disk(
        *prefix, a.group_uuid, a.disk, a.capacity_mib, **scope
    )
    require(created.job is None)
    client.created()
    require(await inspect_state(client) == (baseline, prior, {}))
    storage._reject_references(prior_mappings, client.disk)

    result.index = 1
    client.expected = resource_link_key(client.map_path)
    linked = await api.map_storage(
        *prefix,
        a.lpar_uuid,
        kind="VirtualDisk",
        storage_name=a.disk,
        target=a.target,
        **scope,
    )
    require(linked.job is None and same(linked.lpar_uuid, a.lpar_uuid))
    rows, slots, guests = await inspect_state(client)
    if client.receipt.content:
        client.compare_storage(resource_link_key(client.map_path), client.receipt)
    [identity] = rows.keys() - baseline.keys()
    require(identity.split("/")[1] == a.target)
    mapped(client, rows.pop(identity), slots, guests)
    require((rows, slots) == (baseline, prior))

    result.index = 2
    client.expected = resource_link_key(client.map_path)
    removed = await api.detach_storage_mapping(*prefix, identity, **scope)
    require(removed.job is None and same(removed.lpar_uuid, a.lpar_uuid))
    require(await inspect_state(client) == (baseline, prior, {}))

    result.index = 3
    client.expected = resource_link_key(client.group_path)
    deleted = await api.delete_virtual_disk(*prefix, a.group_uuid, a.disk, **scope)
    require(deleted.job is None)
    require(await inspect_state(client) == (baseline, prior, {}))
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
                    client.expected = client.removal_read = None
                    client.reconciling = True
                    try:
                        observed = await inspect_state(client)
                        if observed == client.original and client.groups_restored:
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
        print(f"scratch-disk {name} commit={commit} {outcome} cleanup={result.cleanup}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
