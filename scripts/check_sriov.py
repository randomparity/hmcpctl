"""Check an approved disposable guest. See docs/live-testing.md before use."""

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
from decimal import Decimal
from pathlib import Path
from typing import Never, TypeVar

from hmcpctl._dependency_warnings import silence_dependency_import_warnings

silence_dependency_import_warnings()
from hmcpctl import _api_inventory as inventory  # noqa: E402 - filter imports first
from hmcpctl import _api_sriov, api, config  # noqa: E402
from hmcpctl._api_xml import created_document, observed_feed, scalar  # noqa: E402
from hmcpctl._resource_uuid import is_uuid, resource_uuid_key  # noqa: E402
from hmcpctl.documents.common import UOM_NS  # noqa: E402
from hmcpctl.documents.lpar_io import decimal_id, drc, validate_capacity_percent  # noqa: E402
from hmcpctl.documents.partition_profile import profile_name  # noqa: E402
from hmcpctl.errors import HMCError  # noqa: E402
from hmcpctl.operations.lpar import ownership  # noqa: E402
from hmcpctl.operations.virtualization import pcie  # noqa: E402
from hmcpctl.ssh import sriov  # noqa: E402
from hmcpctl.ssh.commands import parse_hmc_result_rows  # noqa: E402
from hmcpctl.ssh.lpar import _compose_lpar_ownership_description  # noqa: E402
from hmcpctl.ssh.transport import run_hmc_command  # noqa: E402
from hmcpctl.xmlutil import leaf_text  # noqa: E402

LIMIT = 1 << 20
OPERATIONS = (
    "pcie.list_sriov_adapters",
    "pcie.list_sriov_logical_ports",
    "sriov.assign_logical_port",
    "sriov.unassign_logical_port",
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


T = TypeVar("T")


def present(value: T | None) -> T:
    if value is None:
        raise ValueError(
            "Missing evidence. Stop and reconcile the operation privately."
        )
    return value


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
        "caller",
        "cpus",
        "memory-mib",
        "default",
        "fresh",
        "adapter",
        "physical",
        "logical",
        "capacity",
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
    validate_targets(args)
    return args


def validate_targets(args):
    require(re.fullmatch("[A-Za-z0-9][A-Za-z0-9.-]*", args.hmc_host))
    for name in (args.system, args.lpar):
        require(
            re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_. -]*", name) and not is_uuid(name)
        )
    require(is_uuid(args.system_uuid))
    for name in (args.fresh, args.default):
        profile_name(name)
        require(len(name) <= 31 and re.fullmatch("[A-Za-z0-9_][A-Za-z0-9_.-]*", name))
    require(args.default != args.fresh)
    require(decimal_id(args.adapter) != "0")
    args.selector = api.InventorySelector(
        args.adapter, decimal_id(args.physical), drc(args.logical)
    )
    require(re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", args.capacity))
    args.capacity = validate_capacity_percent(Decimal(args.capacity))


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


class CheckedClient(api.HMCClient):
    """Bind the creation receipt and the identity later used by the facade."""

    def __init__(self, cfg, args):
        super().__init__(cfg)
        self.a = args
        self.collection = (
            f"/rest/api/uom/ManagedSystem/{args.system_uuid}/LogicalPartition"
        )
        self.baseline: tuple[dict, dict] | None = None
        self.uid: str | None = None
        self.number: str | None = None
        self.deleting = False
        self.default_key = None
        self.stamp = _compose_lpar_ownership_description(
            agent_id=cfg.agent_id, caller_token=args.caller
        )

    async def get_managed_system(self, uuid):
        entry = present(await super().get_managed_system(uuid))
        require(
            resource_uuid_key(entry["UUID"]) == resource_uuid_key(self.a.system_uuid)
        )
        fields = entry["Resource"]
        require(leaf_text(fields["SystemName"]) == self.a.system)
        require(leaf_text(fields["State"]) == "operating")
        return entry

    async def _system_summaries(self, **_options):
        try:
            summaries = await super()._system_summaries(require_complete=True)
        except HMCError as error:
            raise RuntimeError("Cannot resolve the approved system") from error
        key = resource_uuid_key(self.a.system_uuid)
        [frame] = [
            r
            for r in summaries
            if r["SystemName"] == self.a.system or resource_uuid_key(r["UUID"]) == key
        ]
        require(resource_uuid_key(frame["UUID"]) == key)
        require(frame["SystemName"] == self.a.system and frame["State"] == "operating")
        return summaries

    def identity(self, node, stamp):
        require(
            resource_uuid_key(scalar(node, "PartitionUUID"))
            == resource_uuid_key(self.uid)
        )
        require(scalar(node, "PartitionName") == self.a.lpar)
        require(scalar(node, "PartitionID") == self.number)
        require(scalar(node, "PartitionType") == "AIX/Linux")
        require(scalar(node, "PartitionState") == "not activated")
        require(scalar(node, "IsOperationInProgress") == "false")
        require(scalar(node, "DefaultProfileName") == self.a.default)
        require(scalar(node, "Description") == stamp)
        require(
            resource_uuid_key(scalar(node, "Metadata/Atom/AtomID"))
            == resource_uuid_key(self.uid)
        )

    async def receipt(self, response):
        require(response.status_code in {200, 201})
        entry, guest = present(
            created_document(response, f"{{{UOM_NS}}}LogicalPartition")
        )
        [(row, node)] = inventory._partition_rows(
            self,
            [(present(entry), guest)],
            self.a.system_uuid,
            self.a.lpar,
            "LogicalPartition",
        )
        self.uid = row.uuid
        guests, profiles = await inventories(self, self.a)
        key, self.number, role = guests.pop(self.a.lpar)
        require(resource_uuid_key(self.uid) == key and role == "aixlinux")
        require(decimal_id(self.number) != "0")
        require(profiles.pop((self.a.lpar, self.a.default)) == "none")
        require((guests, profiles) == self.baseline)
        self.identity(node, None)

    def guest_path(self, path):
        prefix = "/rest/api/uom/LogicalPartition/"
        if not path.startswith(prefix):
            return False
        uid = path.removeprefix(prefix)
        return is_uuid(uid) and resource_uuid_key(uid) == resource_uuid_key(self.uid)

    def check_default(self, path, response):
        entries = observed_feed(
            response, path, f"{{{UOM_NS}}}LogicalPartitionProfile", require_body=True
        )
        [uid] = [
            inventory._profile_identity(
                self,
                entry,
                node,
                present(self.uid),
                self.a.system_uuid,
                require_parent=False,
            )
            for entry, node in entries
            if scalar(node, "ProfileName") == self.a.default
        ]
        require(resource_uuid_key(uid) == self.default_key)

    def check_read(self, path, response):
        route = path.partition("?")[0]
        if path == self.collection:
            entries = observed_feed(
                response, path, f"{{{UOM_NS}}}LogicalPartition", require_body=True
            )
            rows = inventory._partition_rows(
                self, entries, self.a.system_uuid, None, "LogicalPartition"
            )
            [node] = [
                n
                for r, n in rows
                if r.name == self.a.lpar
                or resource_uuid_key(r.uuid) == resource_uuid_key(self.uid)
            ]
            self.identity(node, self.stamp)
        elif self.default_key and route.endswith("/LogicalPartitionProfile"):
            require(self.guest_path(route.removesuffix("/LogicalPartitionProfile")))
            self.check_default(path, response)
        elif self.guest_path(route):
            if self.deleting and response.status_code == 404:
                return
            detail = inventory._partition_detail(
                self,
                (present(self.uid), self.a.lpar),
                self.a.system_uuid,
                response,
                path,
            )
            if not detail:
                raise ValueError("Missing guest detail")
            self.identity(detail[1], self.stamp)

    async def _request(self, method, path, **kwargs):
        if method == "DELETE" and self.uid and self.guest_path(path.partition("?")[0]):
            self.deleting = True
        try:
            response = await super()._request(method, path, **kwargs)
            if method == "PUT" and path.endswith("/LogicalPartition"):
                require(path == self.collection and self.uid is None)
                await self.receipt(response)
            if method == "GET" and self.uid:
                self.check_read(path, response)
        except (HMCError, ValueError) as error:
            # Preserve a refusal across creation fallback and optional facade reads.
            raise RuntimeError(
                "Reconcile the original REST observation privately"
            ) from error
        return response


def creation(a):
    cpu, memory = int(decimal_id(a.cpus)), int(decimal_id(a.memory_mib))
    require(cpu > 0 and memory > 0)
    resources = api.LparResources(
        min_memory=memory,
        desired_memory=memory,
        max_memory=memory,
        dedicated=True,
        min_procs=cpu,
        desired_procs=cpu,
        max_procs=cpu,
    )
    return api.LparCreation(
        a.lpar, "AIX/Linux", resources, caller_token=a.caller, stamp_policy="required"
    )


async def rows(client, command, fields):
    output = await run_hmc_command(
        client.config,
        f"{command} -F {fields} --header",
        include_stderr=True,
        max_output_bytes=LIMIT,
    )
    return parse_hmc_result_rows(output, fields.split(","), "SR-IOV check")


async def system(client, a):
    observed = present(await api.get_system(client, a.system))
    key = resource_uuid_key(a.system_uuid)
    require(observed.name == a.system and observed.state == "operating")
    require(resource_uuid_key(observed.uuid) == key)
    systems = await rows(client, "lssyscfg -r sys", "uuid,name,state")
    [frame] = [
        s
        for s in systems
        if s["name"] == a.system or resource_uuid_key(s["uuid"]) == key
    ]
    require(resource_uuid_key(frame["uuid"]) == key)
    require(frame["name"] == a.system and frame["state"] == "Operating")


async def adapter(client, a):
    await system(client, a)
    cfg = client.config
    await pcie.require_admitted_environment(cfg, a.system)
    result = await api.list_sriov_adapters(client, a.system_uuid, a.adapter)
    require(result.capability == "available" and result.system == a.system)
    [found] = result.items
    data = await sriov.list_sriov_adapter_rows(cfg, a.system, max_output_bytes=LIMIT)
    [native] = [row for row in data if row["adapter_id"] == a.adapter]
    require(found.system == a.system and found.adapter_id == a.adapter)
    require(found.mode == native["config_state"] == "sriov")
    require(found.availability == native["functional_state"] == "1")
    require(found.location_code and found.location_code == native["phys_loc"])
    return found.location_code


async def native_ports(client, a):
    cfg = client.config
    effective = await sriov.list_sriov_configured_logical_port_rows(
        cfg, a.system, a.adapter, max_output_bytes=LIMIT
    )
    free = await sriov._default_logical_ports(cfg, a.system, LIMIT)
    physical = await sriov.list_sriov_physical_port_rows(
        cfg, a.system, a.adapter, max_output_bytes=LIMIT
    )
    # Apply the product's cross-row checks to this later sample before comparing raw values.
    _api_sriov._logical_ports(a.system, a.adapter, effective, free, physical)
    [parent] = [r for r in physical if r["phys_port_id"] == a.physical]
    require(parent["state"] == "1" and parent["phys_port_loc"] not in {"", "null"})
    return effective, free, parent


def controls(a, ports, effective):
    # Keep other configured ports as controls even though the request names only one.
    others = sorted(
        (
            port.logical_port_id,
            port.physical_port_id,
            port.owner_lpar,
            port.owner_lpar_id,
            port.capacity_percent,
        )
        for port in ports
        if port.availability != "unconfigured" and port.logical_port_id != a.logical
    )
    native = sorted(
        (
            row["logical_port_id"],
            row["phys_port_id"],
            row["lpar_name"],
            row["lpar_id"],
            validate_capacity_percent(Decimal(row["capacity"])),
        )
        for row in effective
        if row["logical_port_id"] != a.logical
    )
    require(others == native)
    require(all(owner != a.lpar for _, _, owner, _, _ in native))
    return native


def match_owner(port, a, number):
    require(port.adapter_id == a.adapter and port.physical_port_id == a.physical)
    require(port.logical_port_id == a.logical and port.capacity_percent == a.capacity)
    require(port.owner_lpar == a.lpar and port.owner_lpar_id == number)


def check_free(port, a, native, parent):
    require(port.availability == native["logical_port_type"] == "unconfigured")
    require(port.owner_lpar is None and port.owner_lpar_id is None)
    require(port.capacity_percent is None)
    require(native["location_code"].rpartition("-S")[0] == parent["phys_port_loc"])
    require(native.get("phys_port_id", a.physical) == a.physical)
    granularity = pcie.eth_capacity_granularity(parent)
    require(granularity is not None)
    pcie.require_capacity_granularity(a.capacity, granularity)


async def port_state(client, a, number=None):
    listing = await api.list_sriov_logical_ports(client, a.system_uuid, a.adapter)
    require(listing.system == a.system and listing.capability == "available")
    [port] = [item for item in listing.items if item.logical_port_id == a.logical]
    require(port.system == a.system and port.adapter_id == a.adapter)
    require(port.physical_port_id == a.physical and port.logical_port_id == a.logical)
    effective, free, parent = await native_ports(client, a)
    [row] = [
        r
        for r in effective + free
        if r["adapter_id"] == a.adapter and r["logical_port_id"].upper() == a.logical
    ]
    require(row["logical_port_id"] == a.logical)
    if number is None:
        require(row in free)
        check_free(port, a, row, parent)
        used = sum(
            validate_capacity_percent(Decimal(r["capacity"]))
            for r in effective
            if r["phys_port_id"] == a.physical
        )
        require(used + a.capacity <= 100)
    else:
        match_owner(port, a, number)
        require(row in effective and row["logical_port_type"] == "eth")
        require(row["lpar_state"] == "Not Activated")
        require(row["phys_port_id"] == a.physical and row["lpar_id"] == number)
        require(row["lpar_name"] == a.lpar and Decimal(row["capacity"]) == a.capacity)
        require(row["functional_state"] == port.availability == "1")
    return parent["phys_port_loc"], controls(a, listing.items, effective)


async def inventories(client, a):
    frame = shlex.quote(a.system)
    guests = await rows(
        client, f"lssyscfg -r lpar -m {frame}", "uuid,name,lpar_id,lpar_env"
    )
    identities = {
        r["name"]: (resource_uuid_key(r["uuid"]), r["lpar_id"], r["lpar_env"])
        for r in guests
    }
    require(len(guests) == len(identities) > 0)
    for index in (0, 1):
        require(len({r[index] for r in identities.values()}) == len(guests))
    fields = "lpar_name,lpar_id,name,sriov_eth_logical_ports"
    profiles = await rows(client, f"lssyscfg -r prof -m {frame}", fields)
    saved = {}
    for r in profiles:
        owner = r["lpar_name"]
        require(identities[owner][1] == r["lpar_id"])
        key = owner, r["name"]
        require(key not in saved and r["sriov_eth_logical_ports"])
        saved[key] = r["sriov_eth_logical_ports"]
    require(saved)
    return identities, saved


def saved_port(a, record):
    # The approved firmware reports one colon-delimited record (ADR 0056).
    fields = record.split(":")
    require("," not in record and len(fields) >= 14)
    require(fields[1:4] == [a.adapter, a.physical, a.logical])
    require(Decimal(fields[12]) == a.capacity)


@dataclass
class Result:
    index: int = 0
    cleanup: str = "not-needed"


class Check:
    def __init__(self, client, args, result):
        self.client, self.a, self.result = client, args, result
        self.stamp = client.stamp
        self.profiles = {}

    def authorize(self, raw):
        require(raw in {self.stamp, self.stamp + "\n", self.stamp + "\r\n"})

    async def bind(self):
        a = self.a
        guests, profiles = await inventories(self.client, a)
        key, number, role = guests.pop(a.lpar)
        require(key == resource_uuid_key(self.uuid) and role == "aixlinux")
        require(number == self.number)
        require(guests == self.baseline[0])
        saved = {
            name: value for (owner, name), value in profiles.items() if owner == a.lpar
        }
        require(set(saved) == set(self.profiles) and saved[a.default] == "none")
        for name in saved:
            del profiles[a.lpar, name]
        require(profiles == self.baseline[1])
        return saved

    async def guest(self):
        a = self.a
        saved = await self.bind()
        [detail] = await rows(
            self.client,
            f"lssyscfg -r lpar -m {shlex.quote(a.system)} --filter lpar_ids={self.number}",
            "uuid,name,lpar_id,lpar_env,state,default_profile,description",
        )
        require(resource_uuid_key(detail["uuid"]) == resource_uuid_key(self.uuid))
        require(detail["name"] == a.lpar and detail["lpar_id"] == self.number)
        require(detail["state"] == "Not Activated" and detail["lpar_env"] == "aixlinux")
        require(
            detail["description"] == self.stamp
            and detail["default_profile"] == a.default
        )
        row = await api.get_lpar(
            self.client, self.uuid, system_name_or_uuid=a.system_uuid
        )
        require(
            row
            and row.name == a.lpar
            and row.state == "not activated"
            and row.default_profile == self.default
        )
        names = await inventory._profile_names(self.client, self.uuid, a.system_uuid)
        require(
            {name: resource_uuid_key(uid) for name, uid in names.items()}
            == self.profiles
        )
        return saved

    async def sample(self, *, assigned):
        require(await adapter(self.client, self.a) == self.location)
        number = self.number if assigned else None
        require(await port_state(self.client, self.a, number) == self.port_baseline)
        return await self.guest()

    async def save(self):
        a, client = self.a, self.client
        submitted = await api.save_current_partition_profile(
            client,
            self.uuid,
            a.fresh,
            system_name_or_uuid=a.system_uuid,
            exclusive_writer_window=True,
        )
        job = present(submitted.job)
        require(submitted.execution == "submitted" and not submitted.diagnostics)
        outcome = await api.wait_for_job(client, job.job_id, job_href=job.job_href)
        require(outcome.found and not outcome.timed_out and not outcome.error)
        require(outcome.job_id == job.job_id and outcome.status == "COMPLETED_OK")
        proof = await api.save_current_partition_profile(
            client,
            self.uuid,
            a.fresh,
            system_name_or_uuid=a.system_uuid,
            phase="verify",
            job=job,
            exclusive_writer_window=True,
        )
        require(proof.job == job and proof.execution == "completed")
        require(proof.verification == "verified" and not proof.diagnostics)
        profile = present(proof.profile)
        require(profile.name == a.fresh)
        require(resource_uuid_key(profile.lpar_uuid) == resource_uuid_key(self.uuid))
        key = resource_uuid_key(profile.uuid)
        require(key not in self.profiles.values())
        self.profiles[a.fresh] = key

    async def exercise(self):
        a, client = self.a, self.client
        await self.sample(assigned=False)
        initial = pcie._SriovWrite(a.system, a.lpar, a.default, a.selector, "none")
        with pcie._require_sriov_write(initial):
            added = await api.assign_sriov_logical_port(
                client,
                self.uuid,
                a.selector,
                a.capacity,
                system_name_or_uuid=a.system_uuid,
                profile_name=a.default,
            )
        require(added.changed and added.selector == a.selector)
        require(added.profile_before == added.profile_after == "none")
        require(added.effective_before is None and added.effective_after)
        match_owner(added.effective_after, a, self.number)
        await self.sample(assigned=True)
        await self.save()
        fresh = (await self.sample(assigned=True))[a.fresh]
        saved_port(a, fresh)
        self.result.index = 3
        approved = pcie._SriovWrite(a.system, a.lpar, a.fresh, a.selector, fresh)
        with pcie._require_sriov_write(approved):
            removed = await api.unassign_sriov_logical_port(
                client,
                self.uuid,
                a.selector,
                system_name_or_uuid=a.system_uuid,
                profile_name=a.fresh,
            )
        require(removed.changed and removed.selector == a.selector)
        require(removed.profile_before == fresh and removed.profile_after == "none")
        require((await self.sample(assigned=True))[a.fresh] == "none")

    async def restore(self):
        client, a = self.client, self.a
        response = await client._request(
            "GET", f"/rest/api/uom/LogicalPartition/{self.uuid}"
        )
        require(response.status_code == 404)
        require(await inventories(client, a) == self.baseline)
        require(await adapter(client, a) == self.location)
        require(await port_state(client, a) == self.port_baseline)
        self.result.cleanup = "restored"

    async def run(self, request):
        client, a = self.client, self.a
        self.location = await adapter(client, a)
        self.result.index = 1
        self.port_baseline = await port_state(client, a)
        self.baseline = await inventories(client, a)
        require(a.lpar not in self.baseline[0])
        for value in self.baseline[1].values():
            if value != "none":
                for record in value.split(","):
                    fields = record.split(":")
                    require(len(fields) >= 14 and fields[3].upper() != a.logical)
        client.baseline = self.baseline
        self.result.index = 2
        self.result.cleanup = "unresolved"
        try:
            created = await api.create_lpar(
                client, a.system_uuid, request, api.LparPcieAssignments()
            )
            require(created.resource_created and created.workflow_completed)
            require(created.ownership_stamped and not created.warnings)
            self.uuid, self.number = client.uid, client.number
            require(
                resource_uuid_key(self.uuid) == resource_uuid_key(created.lpar_uuid)
            )
            self.default = present(created.default_profile)
            require(self.default.name == a.default)
            require(
                resource_uuid_key(self.default.lpar_uuid)
                == resource_uuid_key(self.uuid)
            )
            client.default_key = resource_uuid_key(self.default.uuid)
            self.profiles[a.default] = client.default_key
            witness = ownership._OwnerWitness(
                a.system_uuid, a.system, self.uuid, a.lpar, self.authorize
            )
            with ownership._observe_mutation_owner(witness):
                await self.exercise()
        except (Exception, *INTERRUPTS):
            await self.reconcile()
            raise
        with ownership._observe_mutation_owner(witness):
            try:
                deleted = await api.delete_lpar(
                    client, self.uuid, system_name_or_uuid=a.system_uuid
                )
                require(
                    resource_uuid_key(deleted.lpar_uuid) == resource_uuid_key(self.uuid)
                )
            except (Exception, *INTERRUPTS):
                await self.reconcile()
                raise
            await self.restore()

    async def reconcile(self):
        # Preserve the original failure (including cancellation) if a read also fails.
        if self.client.deleting:
            try:
                await self.restore()
                return
            except Exception:  # noqa: BLE001 - incomplete evidence leaves cleanup unresolved
                self.result.cleanup = "unresolved"
        for read in (inventories, native_ports):
            try:
                await read(self.client, self.a)
            except Exception:  # noqa: BLE001 - report unresolved, still try the other source
                self.result.cleanup = "unresolved"


async def execute(a, cfg, request, result):
    async with CheckedClient(cfg, a) as client:
        await Check(client, a, result).run(request)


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
            cfg, request = configuration(a), creation(a)
            started = True
            asyncio.run(execute(a, cfg, request, result))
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
        print(f"sriov {name} commit={commit} {outcome} cleanup={result.cleanup}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
