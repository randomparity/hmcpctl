"""ST39 private single-use authority, ordered runtime proof and independent recovery."""

from __future__ import annotations

import csv
import io
import re
import shlex
import stat
import subprocess  # nosec B404 — candidate check failures only
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path

from hmcpctl import _api_inventory as inventory
from hmcpctl import _api_lifecycle, _api_xml
from hmcpctl._resource_uuid import resource_uuid_key
from hmcpctl.client import _tls
from hmcpctl.client.client_lpars import _observe_partition, _PartitionObservation
from hmcpctl.client.core import HMCClient
from hmcpctl.documents.common import UOM_NS
from hmcpctl.documents.lpar import LparResources, build_lpar_document
from hmcpctl.errors import HMCError
from hmcpctl.operations.lpar.observation import MEMORY_FIELDS, contained_partition
from hmcpctl.operations.lpar.ownership import (
    _observe_mutation_owner,
    _OwnerWitness,
    _require_observed_system,
    parse_lpar_ownership_owner,
)
from hmcpctl.operations.lpar.processors import current as processors
from hmcpctl.operations.lpar.profiles.sync import ChangeLocation
from hmcpctl.resource_identity import is_uuid, resolve_system_uuid
from hmcpctl.ssh import lpar
from hmcpctl.ssh import processors as native

from .. import capture, evidence, packets, private_files
from ..config import hmc_identity
from ..results import same_resource
from . import memory_move, processor_move
from .processor_move import strict_quantity

ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    RecursionError,
    ArithmeticError,
    HMCError,
    subprocess.SubprocessError,
)
INACTIVE = (
    "small-change-read-back",
    "large-change-read-back",
    "no-op-accepted-unchanged",
    "empty-request-refused",
)
RUNTIME = ("runtime-increase-read-back", "runtime-restoration-read-back")
RECOVERY = "independent-recovery-passed"
PROOFS = {
    "lpar.dlpar_mem": ("st39-hmc-dlpar-mem", (*INACTIVE, *RUNTIME)),
    "lpar.dlpar_proc": ("st39-hmc-dlpar-proc", (*INACTIVE, *RUNTIME)),
    "boot_order.set": (
        "st39-hmc-set-lpar-boot-order",
        ("pending-boot-string-read-back",),
    ),
}
_FIELDS = {
    "commit",
    "tree",
    "host",
    "system_name",
    "system_uuid",
    "name",
    "uuid",
    "partition_id",
    "exclusive",
    "disposable",
    "max_writes",
    "original_mib",
    "target_mib",
    "original_units",
    "target_units",
}


def _read(path, maximum=private_files.LIMIT):
    path = private_files.private_path(path, maximum=maximum)
    if path.stat().st_nlink != 1 or evidence._physical_destination(path) != path:
        raise ValueError("ST39 requires a private physical file without aliases")
    with path.open("rb") as stream:
        raw = stream.read(maximum + 1)
    if len(raw) > maximum:
        raise ValueError("ST39 private record exceeds byte bound")
    return packets._json(raw)


def _validate_fixture(f):
    packets._keys(f, _FIELDS)
    for key in ("host", "system_name", "name"):
        if packets._text(f[key]).strip() != f[key]:
            raise ValueError("ST39 requires exact unpadded names")
    for key in ("uuid", "system_uuid"):
        if packets._uuid(f[key]) != f[key]:
            raise ValueError("ST39 uses lowercase canonical UUIDs")
    for key in ("commit", "tree"):
        if not packets.HEX40.fullmatch(packets._text(f[key])):
            raise ValueError("ST39 requires candidate and tree hashes")
    for key in ("original_mib", "target_mib", "partition_id", "max_writes"):
        if processor_move._integer(f[key]) < 1:
            raise ValueError("ST39 requires positive integer quantities")
    for key in ("original_units", "target_units"):
        units = Decimal(processor_move._unit(f[key]))
        if units <= 0 or units != Decimal(str(float(units))):
            raise ValueError("ST39 requires exactly dispatchable positive units")
    if (
        f["exclusive"] is not True
        or f["disposable"] is not True
        or f["max_writes"] != 4
        or same_resource(f["uuid"], f["system_uuid"])
        or is_uuid(f["name"])
        or f["target_mib"] <= f["original_mib"]
        or Decimal(f["target_units"]) - Decimal(f["original_units"]) != Decimal("0.10")
    ):
        raise ValueError(
            "ST39 requires one exclusive disposable guest and four bounded writes"
        )


def _distinct(config, f):
    reserved = [
        *config.protected_lpar_names,
        config.scratch_name,
        config.lp3_name,
        config.partition_profile_target,
        config.dry_run_lpar_name,
        config.scratch_vios_name,
    ]
    if config.netboot_fixture:
        from . import product_netboot

        reserved.append(product_netboot.fixture(config.netboot_fixture).partition)
    prefix = config.dedicated_pcie_lpar_prefix.strip()
    aliases = {f["name"].casefold(), str(f["partition_id"])}
    if (
        any(
            value.casefold() in aliases or same_resource(value, f["uuid"])
            for value in reserved
        )
        or f["name"].casefold().startswith("hmcpctl-live-")
        or (prefix and f["name"].startswith(prefix))
    ):
        raise ValueError(
            "ST39 requires a guest distinct from protected and other selected fixtures"
        )


def bind(config, hmc_config):
    path = Path(config.dlpar_fixture)
    if (
        not path.is_absolute()
        or path.name != "fixture.json"
        or str(path) != config.dlpar_fixture
        or path.resolve() != path
        or stat.S_IMODE(path.parent.stat().st_mode) != 0o700
        or capture.inside_work_tree(path)
    ):
        raise ValueError(
            "Set LIVE_TEST_DLPAR_FIXTURE to an external private fixture.json"
        )
    f = _read(path)
    _validate_fixture(f)
    if (
        "port" not in hmc_config.model_fields_set
        or hmc_config.host != f["host"]
        or config.system_name != f["system_name"]
    ):
        raise ValueError("Check ST39 destination and set the explicit HMC port")
    _distinct(config, f)
    private_files.validate_deployed_candidate(
        {"commit": f["commit"], "tree": f["tree"]}
    )
    digest = packets.digest(
        {
            "fixture": f,
            "config": asdict(config),
            "hmc": private_files.connection(hmc_config),
            "tls": _tls.trust_source(hmc_config),
            "ssh_verify_host_key": hmc_config.ssh_verify_host_key,
            "ssh_key_file": hmc_config.ssh_key_file,
        }
    )
    return f, digest


def _authorized(config, hmc_config, digest):
    f, current = bind(config, hmc_config)
    if current != digest:
        raise ValueError("ST39 binding changed, obtain fresh authorization")
    return f


def fresh(config, *, preflight=False):
    folder = Path(config.dlpar_fixture).parent
    expected = {"fixture.json", "preflight.json"} if preflight else {"fixture.json"}
    if {p.name for p in folder.iterdir()} != expected:
        raise ValueError(
            "Use a fresh ST39 attempt directory and preserve previous evidence"
        )
    return folder / "results.json"


def _agreement(peer):
    pairs = [
        ("current_minimum_mib", "minimum_memory_mib"),
        ("current_memory_mib", "desired_memory_mib"),
        ("current_maximum_mib", "maximum_memory_mib"),
    ]
    for quantity in ("processors", "processing_units"):
        for bound in ("minimum_", "", "maximum_"):
            pairs.append((f"current_{bound}{quantity}", f"pending_{bound}{quantity}"))
    if peer["dynamic_memory"] not in (True, "true", "1") or any(
        peer[a] != peer[b] for a, b in pairs
    ):
        raise ValueError("ST39 requires dynamic memory and no pending quantity drift")


async def _guest_peer(hmc, f):
    system = f["system_name"]
    system_uuid = await resolve_system_uuid(hmc, f["system_uuid"])
    kind, uuid = await contained_partition(hmc, system_uuid, f["uuid"])
    if kind != "LogicalPartition" or not same_resource(uuid, f["uuid"]):
        raise ValueError("ST39 requires the contained guest")
    entry = await hmc.get_logical_partition(uuid)
    row = await native.read_lpar_processor_quantities(
        hmc.config, system, f["partition_id"]
    )
    processor_move.check_cpu_row(row)
    endpoint = kind, processors._snapshot(entry, uuid, row)
    return await processor_move.admit_peer(hmc, system, endpoint, [], strict_owner=True)


async def _snapshot(f, hmc_config):
    async with HMCClient(hmc_config) as hmc:
        system = f["system_name"]
        seen = {}
        with observe(f, hmc_config, seen):
            await _require_observed_system(hmc, f["system_uuid"], system)
            inventory, units, memory = await memory_move.system_oracle(
                hmc, system, bounded=True
            )
            peer = await _guest_peer(hmc, f)
        if list(seen) != ["membership", "detail"]:
            raise ValueError(
                "ST39 requires membership and one original detail observation"
            )
        _agreement(peer)
        observed = await processor_move.oracle(hmc, system, [peer], strict=True)
        if observed != processor_move.expected_oracle([peer]):
            raise ValueError("ST39 independent runtime observations disagree")
        await _corroborate(hmc, f, peer, seen["detail"])
    names = sorted(inventory.splitlines())
    if (
        not same_resource(peer["uuid"], f["uuid"])
        or peer["name"] != f["name"]
        or peer["partition_id"] != f["partition_id"]
        or f["name"] not in names
        or len(names) != len(set(names))
        or any(n.startswith("hmcpctl-live-lpar-") for n in names)
    ):
        raise ValueError("ST39 guest identity or scratch inventory differs")
    free, region = (strict_quantity(v, whole=True) for v in memory.split(","))
    available = strict_quantity(units)
    return {
        "peer": peer,
        "cpu_policy": seen["detail"],
        "names": names,
        "units": f"{available:.2f}",
        "free": free,
        "region": region,
    }


def _capacity(f, baseline):
    peer = baseline["peer"]
    region = baseline["region"]
    target = Decimal(f["target_units"])
    if (
        f["original_mib"] != peer["current_memory_mib"]
        or f["original_units"] != peer["current_processing_units"]
        or f["target_mib"] != f["original_mib"] + region
        or f["original_mib"] % region
        or f["target_mib"] > peer["current_maximum_mib"]
        or target
        > min(
            Decimal(peer["current_maximum_processing_units"]),
            peer["current_processors"],
        )
        or baseline["free"] < region
        or Decimal(baseline["units"]) < Decimal("0.10")
    ):
        raise ValueError(
            "Check ST39 originals, one-region target and CPU/memory capacity"
        )


async def preflight(config, hmc_config, digest):
    f = _authorized(config, hmc_config, digest)
    result = fresh(config)
    baseline = await _snapshot(f, hmc_config)
    _capacity(f, baseline)
    private_files.write(
        result.with_name("preflight.json"),
        {
            "digest": digest,
            "fixture": f,
            "baseline": baseline,
        },
        fresh=True,
    )


def _preflight(results, digest):
    attempt = packets._keys(
        _read(results.with_name("preflight.json")), {"digest", "fixture", "baseline"}
    )
    if not packets.HEX64.fullmatch(digest) or attempt["digest"] != digest:
        raise ValueError("ST39 preflight binding differs")
    return attempt


def _attempt(config, hmc_config, digest, results):
    f = _authorized(config, hmc_config, digest)
    if results != Path(config.dlpar_fixture).with_name("results.json"):
        raise ValueError("ST39 requires results.json beside fixture.json")
    attempt = _preflight(results, digest)
    if not processor_move._same(attempt["fixture"], f):
        raise ValueError("ST39 preflight fixture differs")
    _capacity(f, attempt["baseline"])
    return attempt


def begin(config, hmc_config, digest, results):
    attempt = _attempt(config, hmc_config, digest, results)
    fresh(config, preflight=True)
    private_files.write(results, {"dlpar_attempt": attempt}, fresh=True)
    return attempt


async def _compare(state, expected):
    attempt = state.dlpar_attempt
    f = _authorized(state.config, state.hmc_config, attempt["digest"])
    actual = await _snapshot(f, state.hmc_config)
    if not processor_move._same(actual, expected):
        raise ValueError("ST39 guest resources or system inventory drifted")
    return actual


async def before_scratch(state, pools, region):
    baseline = state.dlpar_attempt["baseline"]
    if (
        sorted(pools.names) != baseline["names"]
        or region != baseline["region"]
        or pools.memory != str(baseline["free"])
        or strict_quantity(pools.procs) != Decimal(baseline["units"])
    ):
        raise ValueError(
            "ST39 scratch reads disagree with the authorized guest baseline"
        )
    await _compare(state, baseline)
    state.checkpoint()


async def create_scratch(state, run, resources):
    """Verify the original REST identity before stamping the exact requested name."""
    f = state.dlpar_attempt["fixture"]
    system = f["system_uuid"]
    document = build_lpar_document(run.name, resources=LparResources(**resources))
    async with HMCClient(state.hmc_config) as hmc:
        if await _api_lifecycle._creation_lookup(hmc, system, run.name):
            raise ValueError("ST39 scratch already exists")
        result = await _api_lifecycle._submit(hmc, system, document, run.name)
        if not result or resource_uuid_key(result["UUID"]) == resource_uuid_key(
            f["uuid"]
        ):
            raise ValueError("ST39 scratch creation identity ambiguous")
        fresh = await _api_lifecycle._creation_lookup(hmc, system, run.name)
        if (
            not fresh
            or not same_resource(fresh["UUID"], result["UUID"])
            or fresh["Resource"]["PartitionState"].casefold() != "not activated"
            or run.system != f["system_name"]
        ):
            raise ValueError("ST39 scratch identity changed after creation")
        await _require_observed_system(hmc, system, run.system)
        await resolve_system_uuid(hmc, system)
        if not await lpar.stamp_lpar_ownership(
            hmc.config,
            run.system,
            run.name,
            agent_id=hmc.config.agent_id,
            caller_token=run.token,
        ):
            raise ValueError("ST39 scratch ownership stamp failed")
        return result["UUID"]


def _transitions(attempt):
    f, baseline = attempt["fixture"], attempt["baseline"]
    memory = deepcopy(baseline)
    memory["free"] -= memory["region"]
    for key in ("current_memory_mib", "desired_memory_mib", "runtime_memory_mib"):
        memory["peer"][key] = f["target_mib"]
    processor = deepcopy(baseline)
    processor["units"] = f"{Decimal(baseline['units']) - Decimal('0.10'):.2f}"
    for key in (
        "current_processing_units",
        "pending_processing_units",
        "runtime_processing_units",
    ):
        processor["peer"][key] = f["target_units"]
    processor["peer"]["processors"]["CurrentProcessingUnits"] = f["target_units"]
    before = baseline
    for resources, after in (
        ({"desired_memory": f["target_mib"]}, memory),
        ({"desired_memory": f["original_mib"]}, baseline),
        ({"desired_procs": float(f["target_units"])}, processor),
        ({"desired_procs": float(f["original_units"])}, baseline),
    ):
        yield {"resources": resources, "before": before}, after
        before = after


def _check_link(link, f, base_url):
    suffix = f"LogicalPartition/{f['uuid']}"
    paths = {
        f"/rest/api/uom/{suffix}",
        f"/rest/api/uom/ManagedSystem/{f['system_uuid']}/{suffix}",
    }
    if not isinstance(link, str):
        raise TypeError("ST39 guest partition link is malformed")
    query = "group=Advanced" if link.endswith("?group=Advanced") else ""
    if inventory._reference(link, base_url, query) not in paths:
        raise ValueError("ST39 guest response has an unrelated partition link")


def _check_reply(data, f, base_url, *, verified=()):
    resource = inventory._resource(data)
    inventory._check_identity(resource, f["uuid"], "PartitionUUID")
    inventory._parent(resource, f["system_uuid"], base_url)
    if (
        data.get("ResourceType") != "LogicalPartition"
        or inventory._text(resource.get("PartitionName")) != f["name"]
        or inventory._text(resource.get("PartitionID")) != str(f["partition_id"])
        or inventory._text(resource.get("PartitionType")) != "AIX/Linux"
    ):
        raise ValueError("ST39 guest write echoed a different or ambiguous partition")
    link = data.get("link")
    if verified:
        if link not in verified:
            raise ValueError("ST39 guest link differs from the verified response")
    elif link is not None:
        _check_link(link, f, base_url)


# Validate the XML paths that supply the snapshot before reduction can turn
# nested elements or attributes into apparently valid scalar values.
_SCALARS = {
    "": (
        "PartitionID",
        "PartitionType",
        "ResourceMonitoringControlState",
        "CurrentProfileSync",
        "LastActivatedProfile",
        "IsOperationInProgress",
    ),
    "PartitionCapabilities/": (
        "DynamicLogicalPartitionMemoryCapable",
        "DynamicLogicalPartitionProcessorCapable",
    ),
    "PartitionMemoryConfiguration/": (
        *MEMORY_FIELDS.values(),
        "SharedMemoryEnabled",
        "AutoEntitledMemoryEnabled",
        "CurrentEntitledMemory",
        "RuntimeEntitledMemory",
    ),
    "PartitionProcessorConfiguration/SharedProcessorConfiguration/": tuple(
        field
        for _, field, _ in processors._SHARED_PENDING_PROCESSORS
        + processors._SHARED_PENDING_UNITS
    ),
    "PartitionProcessorConfiguration/CurrentSharedProcessorConfiguration/": tuple(
        field
        for _, field, _ in processors._SHARED_CURRENT_PROCESSORS
        + processors._SHARED_CURRENT_UNITS
    ),
}


def _cpu_leaf(resource, field):
    path = "PartitionProcessorConfiguration/" + field
    if inventory.optional_element(resource, UOM_NS, path) is None:
        return None
    value = _api_xml.scalar(resource, path)
    if not value or value != value.strip():
        raise ValueError("ST39 requires a nonempty processor scalar")
    return value


def _policy_number(resource, field, *, weight=False):
    value = _cpu_leaf(resource, field)
    if value is None and weight:
        return None
    number = strict_quantity(value, whole=True)
    if weight and number > 255:
        raise ValueError("ST39 requires an uncapped weight between 0 and 255")
    return number


def _cpu_policy(resource):
    pending = "SharedProcessorConfiguration/"
    current = "CurrentSharedProcessorConfiguration/"
    modes, weights = [], set()
    for prefix in ("", "Current", "Runtime"):
        if _cpu_leaf(resource, prefix + "HasDedicatedProcessors") not in ("false", "0"):
            raise ValueError(
                "ST39 requires shared configured, current and runtime processors"
            )
        modes.append(_cpu_leaf(resource, prefix + "SharingMode"))
        branch = current if prefix else pending
        weights.add(
            _policy_number(resource, branch + prefix + "UncappedWeight", weight=True)
        )
    pool = _policy_number(resource, pending + "SharedProcessorPoolID")
    if pool != _policy_number(resource, current + "CurrentSharedProcessorPoolID"):
        raise ValueError("ST39 processor pool assignment is pending")
    if modes == ["capped", "capped", "Unknown"] and weights == {None}:
        return {
            "mode": "capped",
            "runtime_mode": modes[2],
            "pool": pool,
            "weight": None,
        }
    if len(set(modes)) != 1 or modes[0] not in ("capped", "uncapped"):
        raise ValueError("ST39 reported contradictory processor sharing modes")
    if len(weights) != 1 or ("uncapped" in modes and None in weights):
        raise ValueError("ST39 requires consistent uncapped processor weights")
    return {"mode": modes[0], "pool": pool, "weight": weights.pop()}


async def _corroborate(hmc, f, peer, policy):
    if policy.get("runtime_mode") != "Unknown":
        return
    number = f["partition_id"]
    expected = processor_move.expected_oracle([peer])[0]["processors"]
    expected.update(
        curr_sharing_mode="cap",
        pend_sharing_mode="cap",
        curr_shared_proc_pool_id=policy["pool"],
        pend_shared_proc_pool_id=policy["pool"],
        curr_uncap_weight=0,
        pend_uncap_weight=0,
        run_uncap_weight=0,
    )
    output = await native.run_hmc_command(
        hmc.config,
        f"lshwres -r proc -m {shlex.quote(f['system_name'])} --level lpar "
        f"--filter lpar_ids={number} -F {','.join(expected)}",
        max_output_bytes=65536,
        include_stderr=True,
    )
    try:
        rows = list(csv.reader(io.StringIO(output), strict=True))
    except csv.Error as error:
        raise ValueError("ST39 malformed capped processor evidence") from error
    if len(rows) != 1 or len(rows[0]) != len(expected):
        raise ValueError("ST39 requires one complete capped processor record")
    for (field, value), cell in zip(expected.items(), rows[0], strict=True):
        if field.endswith("proc_units"):
            cell = f"{strict_quantity(cell):.2f}"
        if str(value) != cell:
            raise ValueError(f"ST39 capped processor evidence differs for {field}")


def _check_runtime_cpu(resource):
    shared = "CurrentSharedProcessorConfiguration/"
    runtime = _cpu_leaf(resource, shared + "RuntimeProcessingUnits")
    current = _cpu_leaf(resource, shared + "CurrentProcessingUnits")
    if strict_quantity(runtime) != strict_quantity(current):
        raise ValueError(
            "ST39 REST runtime entitlement differs from current processing units"
        )


def _check_quantity_field(name, value):
    if name.endswith(("ProcessingUnits", "VirtualProcessors")):
        strict_quantity(value, whole=name.endswith("VirtualProcessors"))
    elif name in MEMORY_FIELDS.values() or (
        name.endswith("EntitledMemory") and value not in (None, "auto")
    ):
        strict_quantity(value, whole=True)


def _check_original_fields(resource):
    inventory._check_partition_resource(resource)
    for prefix, names in _SCALARS.items():
        for name in names:
            value = _api_xml.scalar(resource, prefix + name)
            _check_quantity_field(name, value)


def _verified_path(href, base_url, query):
    try:
        return inventory._reference(href, base_url, query)
    except ValueError:
        raise ValueError("ST39 invalid partition reference") from None


def _pair_path(link, base_url, query):
    href = link.get("href", "")
    match = re.fullmatch(r"(?:https://[^/?#\s]+)?(/[^?#\s]*)(\?group=Advanced)?", href)
    if link.get("rel", "").lower() != "self" or not match:
        raise ValueError("ST39 requires explicit partition links")
    path = _verified_path(href, base_url, query)
    if inventory._path(match[1]) != path:
        raise ValueError("ST39 guest link has unexpected path segments")
    return path


def _partition_links(entry, base_url):
    links = entry.findall("{http://www.w3.org/2005/Atom}link")
    consoles = [link for link in links if link.get("rel") == "MANAGEMENT_CONSOLE"]
    if not consoles:
        return links
    if len(consoles) != 1 or len(links) not in (2, 3):
        raise ValueError("ST39 unexpected management console companion")
    console = consoles[0]
    href = console.get("href", "")
    match = re.fullmatch(
        r"https://[^/?#\s]+/rest/api/uom/ManagementConsole/([^/?#\s]+)", href
    )
    if set(console.attrib) != {"rel", "href"} or not match or not is_uuid(match[1]):
        raise ValueError("ST39 malformed management console companion")
    _verified_path(href, base_url, "")
    links.remove(console)
    if any(link.get("rel", "SELF").lower() != "self" for link in links):
        raise ValueError("ST39 console requires a partition link")
    return links


def _check_single_link(link, f, base_url):
    if link.get("rel", "SELF").upper() == "SELF":
        _check_link(link.get("href"), f, base_url)
        return
    # Flattening drops other relations, which must not hide a repeated UUID.
    path = link.get("href", "").partition("?")[0].partition("#")[0]
    repeated = re.search(r"/LogicalPartition/([^/]+)/([^/]+)(?:/|$)", path)
    if repeated and is_uuid(repeated[1]) and is_uuid(repeated[2]):
        raise ValueError("ST39 unexpected standalone partition link")


def _checked_links(entry, path, f, base_url):
    links = _partition_links(entry, base_url)
    if len(links) < 2:
        for link in links:
            _check_single_link(link, f, base_url)
        return ()
    direct = f"/rest/api/uom/LogicalPartition/{f['uuid']}"
    route, sep, query = path.partition("?")
    if (
        inventory._path(route) != direct
        or sep + query not in ("", "?group=Advanced")
        or len(links) != 2
    ):
        raise ValueError("ST39 unexpected companion partition links")
    if {_pair_path(link, base_url, query) for link in links} != {
        direct,
        f"{direct}/{f['uuid']}",
    }:
        raise ValueError("ST39 conflicting partition links")
    return tuple(link.get("href") for link in links)


def _original(response, path, f, base_url):
    tag = f"{{{UOM_NS}}}LogicalPartition"
    if response.request.method == "POST":
        if response.status_code not in (200, 201):
            raise ValueError("ST39 requires a completed partition response")
        observed = _api_xml.created_document(response, tag)
    else:
        observed = _api_xml.observed_document(response, path, {tag})
    if not observed or observed[0] is None:
        raise ValueError("ST39 requires a single typed Atom partition")
    entry, resource = observed
    assert entry is not None
    _check_original_fields(resource)
    verified = _checked_links(entry, path, f, base_url)
    _check_runtime_cpu(resource)
    data = _api_xml.flatten(entry, resource)
    if not processor_move._same(data["UUID"], f["uuid"], "UUID"):
        raise ValueError("ST39 response has a different Atom UUID")
    _check_reply(data, f, base_url, verified=verified)
    return data, resource, verified


_OBSERVATIONS = ["membership", "detail", "owner", "GET", "POST"]


def _expected_state(state, stage):
    if not state.results or state.results[-1]["tool"] != "guest intent":
        raise ValueError("ST39 partition edit requires a current journaled intent")
    recorded = state.results[-1]["data"]
    for intent, after in _transitions(state.dlpar_attempt):
        if processor_move._same(recorded, intent):
            return after if stage == "POST" else intent["before"]
    raise ValueError("ST39 guest request differs from the authorized transitions")


def _check_configuration(entry, expected):
    # Compare the observed REST fields against the journaled transition.
    # The echo cannot replace the subsequent independent CLI and REST reads.
    cpu = processor_move.expected_oracle([expected])[0]["processors"]
    row = {key: str(value) for key, value in cpu.items()}
    actual = processors._snapshot(entry, expected["uuid"], row)
    if not processor_move._same(processor_move._encoded(actual), expected):
        raise ValueError(
            "ST39 guest configuration differs from the authorized transition"
        )


def _check_guest_member(row, resource, f, require_owner):
    if row.name != f["name"]:
        raise ValueError("ST39 guest name differs in the containment feed")
    if row.state is not None and row.state.casefold() != "running":
        raise ValueError("ST39 guest is not running in the containment feed")
    if _api_xml.scalar(resource, "PartitionType") not in (None, "AIX/Linux"):
        raise ValueError("ST39 guest type differs in the containment feed")
    require_owner(_api_xml.scalar(resource, "Description") or "", native=False)


async def _members(hmc, system, f, require_owner):
    kind = "LogicalPartition"
    entries = await inventory._partition_documents(hmc, system, kind, require_body=True)
    rows = inventory._partition_rows(hmc, entries, system, None, kind)
    names, numbers = set(), set()
    found = False
    for row, resource in rows:
        if not row.uuid or not row.name or row.name.casefold() in names:
            raise ValueError("ST39 requires unambiguous partition identities")
        names.add(row.name.casefold())
        guest = same_resource(row.uuid, f["uuid"])
        if inventory.optional_element(resource, UOM_NS, "PartitionID") is not None:
            number = strict_quantity(
                _api_xml.scalar(resource, "PartitionID"), whole=True
            )
            if number in numbers or (number == f["partition_id"]) != guest:
                raise ValueError("ST39 containment feed has conflicting partition IDs")
            numbers.add(number)
        if guest:
            _check_guest_member(row, resource, f, require_owner)
            found = True
    if not found:
        raise ValueError(
            "ST39 requires a contained guest before a native ownership read"
        )
    return [dict(row.raw) for row, _ in rows]


@contextmanager
def observe(f, hmc_config, seen, *, state=None):
    """Share one ordered response witness with the in-process MCP server."""

    def require_owner(description, *, native):
        processor_move.require_owner_row(description, native=native)
        if parse_lpar_ownership_owner(description) != (
            hmc_config.agent_id or "hmcpctl"
        ):
            raise ValueError("ST39 requires one matching guest ownership stamp")

    async def membership(hmc, system):
        if state is not None and (
            not state.results or state.results[-1]["tool"] != "guest intent"
        ):
            return None
        if seen:
            raise ValueError("ST39 guest membership was observed out of order")
        rows = await _members(hmc, system, f, require_owner)
        if state is not None:
            expected = _expected_state(state, "membership")
            await _corroborate(hmc, f, expected["peer"], expected["cpu_policy"])
        seen["membership"] = {}
        return rows

    def native_owner(description):
        if list(seen) != ["membership", "detail"]:
            raise ValueError("ST39 requires one native ownership read after detail")
        require_owner(description, native=True)
        seen["owner"] = {}

    def check(response, path):
        data, resource, verified = _original(response, path, f, hmc_config.base_url)
        require_owner(_api_xml.scalar(resource, "Description") or "", native=False)
        stage = response.request.method if "?" in path else "detail"
        if list(seen) + [stage] != _OBSERVATIONS[: len(seen) + 1]:
            raise ValueError("ST39 guest observations are duplicated or out of order")
        policy = _cpu_policy(resource)
        if state is not None:
            expected = _expected_state(state, stage)
            if policy != expected["cpu_policy"]:
                raise ValueError("ST39 guest CPU policy differs from the baseline")
            _check_configuration(data, expected["peer"])
        seen[stage] = {"link": data["link"]} if verified and stage == "POST" else policy
        return data, resource

    witness = _OwnerWitness(
        f["system_uuid"], f["system_name"], f["uuid"], f["name"], native_owner
    )
    observer = _PartitionObservation(f["uuid"], f["system_uuid"], check, membership)
    with _observe_partition(observer), _observe_mutation_owner(witness):
        yield


async def _write(client, state, resources):
    attempt = state.dlpar_attempt
    f = attempt["fixture"]
    state.dlpar_documents.clear()
    if "desired_memory" in resources:
        status, data = await state.call(
            client,
            "hmc_dlpar_mem",
            lpar_name_or_uuid=f["uuid"],
            system_name_or_uuid=f["system_uuid"],
            resources=resources,
        )
    else:
        status, data = await state.call(
            client,
            "hmc_dlpar_proc",
            lpar_name_or_uuid=f["uuid"],
            system_name_or_uuid=f["system_uuid"],
            resources=resources,
        )
    location = attempt["baseline"]["peer"]["change_location"]
    if (
        status != "PASS"
        or list(state.dlpar_documents) != _OBSERVATIONS
        or not isinstance(data, dict)
        or not processor_move._same(data.get("UUID"), f["uuid"], "UUID")
        or data.get("change_location") != location
        or data.get("warnings", []) not in ([], [ChangeLocation(**location).summary()])
    ):
        raise ValueError("ST39 guest write was refused or ambiguous")
    post = state.dlpar_documents["POST"]
    verified = (post["link"],) if "link" in post else ()
    _check_reply(data, f, state.hmc_config.base_url, verified=verified)


async def exercise(client, state):
    for intent, after in _transitions(state.dlpar_attempt):
        await _compare(state, intent["before"])
        state.record(39, "guest intent", "PASS", intent)
        state.checkpoint()
        await _write(client, state, intent["resources"])
        observed = await _compare(state, after)
        state.record(39, "guest readback", "PASS", observed)
        state.checkpoint()


def _proofs(observations, commit):
    for operation, (identifier, assertions) in PROOFS.items():
        rows = [
            item["observation"]
            for item in observations
            if item["operation"] == operation
        ]
        if len(rows) != 1:
            raise ValueError("ST39 requires one observation per operation")
        row = rows[0]
        if (
            row["id"] != identifier
            or row["scenario"] != "st39-lpar-config"
            or row["tested_commit"] != commit
            or row["result"] != "passed"
            or row["cleanup"] != "passed"
            or row["assertions"] != list(assertions)
        ):
            raise ValueError("ST39 scratch or runtime proof differs")


def _transcript(document, attempt):
    run = document["run"]
    if (
        run["group"] != "lpar-config"
        or run["subtasks"] != [39]
        or run["tested_commit"] != attempt["fixture"]["commit"]
        or run["tree_clean"] is not True
        or run["partial"] is not False
        or not processor_move._same(document["dlpar_attempt"], attempt)
    ):
        raise ValueError("ST39 requires a complete candidate-bound result")
    rows = document["results"]
    if any(
        row["subtask"] != 39
        or row["status"] != "PASS"
        or not isinstance(row["tool"], str)
        or row.get("result") not in ("observed", "passed")
        for row in rows
    ):
        raise ValueError("ST39 cannot recover a failed or skipped attempt as proof")
    expected = []
    for intent, after in _transitions(attempt):
        expected.extend([["guest intent", intent], ["guest readback", after]])
    positions = [i for i, row in enumerate(rows) if row["tool"].startswith("guest ")]
    recorded = [[rows[i]["tool"], rows[i]["data"]] for i in positions]
    if (
        not processor_move._same(recorded, expected)
        or any(rows[i]["result"] != "observed" for i in positions)
        or positions[-1] - positions[0] != 7
    ):
        raise ValueError("ST39 requires four exact intent/readback pairs in order")


def _receipt(results, attempt, document, observations):
    _transcript(document, attempt)
    _proofs(observations, attempt["fixture"]["commit"])
    return {
        "digest": attempt["digest"],
        "results": str(results),
        "preflight": packets.digest(attempt),
        "result": packets.digest(document),
        "sidecar": packets.digest(observations),
    }


def _reserve_recovery(digest, results, receipt):
    if (
        not packets.HEX64.fullmatch(digest)
        or results.name != "results.json"
        or results != evidence._physical_destination(results)
    ):
        raise ValueError("ST39 recovery requires the authorized private results path")
    # Either private record can identify a failed attempt. Only agreement of
    # both after reservation can earn a successful receipt.
    try:
        document = _read(results, 8 * private_files.LIMIT)
        identified = document["dlpar_attempt"]["digest"] == digest
    except ERRORS:
        identified = False
    if not identified:
        _preflight(results, digest)
    try:
        private_files.write(receipt, {"held": True}, fresh=True)
    except (ValueError, FileExistsError):
        if not receipt.exists():
            raise
        return False
    return identified


async def recover(digest, results, *, load_settings):
    receipt = results.with_name("recovery.json")
    first = _reserve_recovery(digest, results, receipt)
    config, hmc_config = load_settings()
    if hmc_config is None:
        raise ValueError("Missing ST39 recovery credentials")
    attempt = _attempt(config, hmc_config, digest, results)
    actual = await _snapshot(attempt["fixture"], hmc_config)
    if not processor_move._same(actual, attempt["baseline"]):
        raise ValueError("ST39 original baseline differs, reconcile manually")
    if not first:
        raise ValueError(
            "ST39 baseline agrees but this repeat recovery is diagnostic only"
        )
    document = _read(results, 8 * private_files.LIMIT)
    if packets.digest(document["config"]) != packets.digest(
        asdict(config)
    ) or not processor_move._same(document["hmc"], hmc_identity(hmc_config)):
        raise ValueError("ST39 saved settings differ")
    observations = _read(evidence.observations_path(str(results)))
    private_files.write(receipt, _receipt(results, attempt, document, observations))


def verify_receipt(results, document, observations):
    """Re-derive private proof using fixed siblings only, without contacting hardware."""
    if results.name != "results.json" or results != evidence._physical_destination(
        results
    ):
        raise ValueError("ST39 projection requires the original physical results path")
    receipt = _read(results.with_name("recovery.json"))
    attempt = _read(results.with_name("preflight.json"))
    if packets.digest(attempt["fixture"]) != packets.digest(
        _read(results.with_name("fixture.json"))
    ) or not processor_move._same(
        receipt, _receipt(results, attempt, document, observations)
    ):
        raise ValueError("ST39 recovery receipt does not match the evidence")
