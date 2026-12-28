"""ST40: a virtual disk's lifecycle on the test partition (#1348).

The scenario creates one 1 GiB logical volume in the configured volume group, maps
it to the test partition, checks that a delete is refused while it is mapped,
detaches it, and deletes it; then it does the same through `hmc_attach_disk_to_lpar`.
The `storage` arm runs both cycles. `storage-core` runs the first and then compares the
VIOS with the baseline once more; `storage-attach` runs only the second (#2603).
Every observation of a storage operation is recorded through `record_verified`.

Before each cycle writes, its reads must agree and the new name must be unused in the
volume group and in every mapping on the VIOS (#2470). A name left by an earlier run
stops the arm.

Each cycle sends its next write only while every result so far proves that the disk is
the one it created (#2492, #2493). Otherwise it keeps the saved name, says to inspect
only, and stops.

The disk's name carries a per-run tag and is stored in the run's artifacts before the
create. Whether the volume exists is always read back through the VIOS's own
`lsvg -lv`, never inferred from a call's status. The arm never removes an adapter, and
deletes the volume only after a listing shows no mapping backed by it, except for the
one guarded delete it expects to be refused.
"""

from __future__ import annotations

import re
import secrets
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastmcp import Client

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.documents.native_records import build_filter
from hmcpctl.errors import HMCError

from .. import network_mappings, network_rest, network_target
from ..observation import Assertion, CallFailure
from ..results import entries, field, same_resource
from .lpar import _discover_system_uuid
from .storage import (
    adapter_rows,
    configured_vg_uuid,
    resolve_configured_volume_group,
    scsi_adapter_listing,
    storage_rows,
    vios_command,
)

if TYPE_CHECKING:
    from live_test.config import LiveTestConfig
    from live_test.runner import RunState

SUBTASK = 40
GROUP = "storage"
CORE_GROUP = "storage-core"
CORE_TASKS = (0, 3, SUBTASK)
CORE_RESULT = f"test-results-{CORE_GROUP}.json"
ATTACH_GROUP = "storage-attach"
#: The groups that run one cycle, each with its own result file and exact rows.
ROUTES = (CORE_GROUP, ATTACH_GROUP)
ROUTE_RESULTS = {
    CORE_GROUP: CORE_RESULT,
    ATTACH_GROUP: f"test-results-{ATTACH_GROUP}.json",
}
DISK_INCOMPLETE = "ST40 completion and cleanup required"
VERIFIED_TOOLS = {
    "hmc_create_virtual_disk",
    "hmc_map_storage_to_lpar",
    "hmc_detach_storage_mapping",
    "hmc_delete_virtual_disk",
    "hmc_attach_disk_to_lpar",
}
# The filtered matrix loses labels. Check them before projection, and check
# the same successful sequence by operation when reading the matrix back.
CLIENT_ROW = "hmc_run_command (client)"
_BASELINE_AND_CLIENT = (
    "hmc_list_volume_groups (baseline)",
    "hmc_run_command (baseline volumes)",
    "hmc_list_storage_mappings (baseline)",
    "hmc_run_command (baseline adapters lpar_ids)",
    "hmc_run_command (baseline adapters lpar_names)",
    CLIENT_ROW,
)
_RESTORED_ROWS = (
    "hmc_run_command (post-cleanup volumes)",
    "hmc_list_storage_mappings (post-cleanup)",
    "hmc_run_command (post-cleanup adapters lpar_ids)",
    "hmc_run_command (post-cleanup adapters lpar_names)",
    "hmc_list_volume_groups (post-cleanup)",
)
_LIFECYCLE_ROWS = (
    *_BASELINE_AND_CLIENT,
    "hmc_create_virtual_disk (run disk)",
    "hmc_run_command (post-create volumes)",
    "hmc_list_volume_groups (post-create)",
    "hmc_map_storage_to_lpar (run disk)",
    "hmc_list_storage_mappings (post-map)",
    "hmc_run_command (after the guarded delete volumes)",
    "hmc_delete_virtual_disk (while mapped)",
    "hmc_detach_storage_mapping (run disk)",
    "hmc_list_storage_mappings (post-run disk)",
    "hmc_run_command (post-detach adapters lpar_ids)",
    "hmc_run_command (post-detach adapters lpar_names)",
    "hmc_run_command (post-detach volumes)",
    "hmc_detach_storage_mapping",
    "hmc_map_storage_to_lpar",
    "hmc_delete_virtual_disk (run disk)",
    "hmc_run_command (post-run disk volumes)",
    "hmc_list_volume_groups (post-delete)",
    "hmc_delete_virtual_disk",
    "hmc_create_virtual_disk",
)
_ATTACH_ROWS = (
    *_BASELINE_AND_CLIENT,
    "hmc_attach_disk_to_lpar (run disk)",
    "hmc_run_command (post-attach volumes)",
    "hmc_list_storage_mappings (post-attach)",
    "hmc_detach_storage_mapping (attach cleanup)",
    "hmc_list_storage_mappings (post-attach cleanup)",
    "hmc_delete_virtual_disk (attach cleanup)",
    "hmc_run_command (post-attach cleanup volumes)",
    *_RESTORED_ROWS,
    "hmc_attach_disk_to_lpar",
)
#: The ST40 rows of a complete run of each route, in order.
DISK_ROWS = {
    CORE_GROUP: (*_LIFECYCLE_ROWS, *_RESTORED_ROWS, CLIENT_ROW),
    ATTACH_GROUP: _ATTACH_ROWS,
}
#: What `storage-core` recorded before #2603, and what `storage` still records.
TWO_CYCLE_ROWS = (*_LIFECYCLE_ROWS, *_ATTACH_ROWS)
#: What the routes may call in the read-only subtasks before ST40.
READ_TOOLS = {
    0: {
        "hmc_get_lpar",
        "hmc_lpar_summary",
        "hmc_get_lpar_description",
        "hmc_get_lpar_msp",
        "hmc_get_lpar_proc_compat",
        "hmc_list_adapters",
        "hmc_list_vios",
        "hmc_run_command",
    },
    3: {
        "hmc_list_volume_groups",
        "hmc_run_command",
        "hmc_list_clusters",
        "hmc_list_shared_storage_pools",
        "hmc_get_shared_storage_pool",
        "hmc_list_io_slots",
        "hmc_list_memory_pools",
    },
}
LIFECYCLE_SCENARIO = "st40-disk-lifecycle"
ATTACH_SCENARIO = "st40-attach-disk"
#: 13 characters: the VIOS limits a logical-volume name to 15.
DISK_PREFIX = "hpctl"
DISK_SIZE_MIB = 1024
_RUN_DISK = re.compile(rf"{DISK_PREFIX}[0-9a-f]{{8}}")
#: The names a VIOS-side listing may carry: `viosvrcmd` hands its `-c` string to
#: the VIOS shell, so a name is admitted only from a closed character set.
LISTING_NAME = re.compile(r"[A-Za-z0-9_.-]+")
_MAX_CLIENT_ROW = 4096


def _mapped(rows: frozenset[tuple[object, ...]]) -> set[tuple[object, ...]]:
    """The rows of a public list without those of adapters that have no mapping.

    A row with a backing but no ID is a mapping the HMC describes only in part.
    """
    return {row for row in rows if (row[0], *row[2:]) != (None, None, None)}


def _adapters_kept(
    before: tuple[frozenset[str], frozenset[str]],
    after: tuple[frozenset[str], frozenset[str]] | None,
) -> bool:
    """Whether both listings were read and still have every earlier adapter."""
    return after is not None and before[0] <= after[0] and before[1] <= after[1]


class _Stop(Exception):
    """The scenario cannot continue without risking the operator's state."""


def is_run_disk_name(name: object) -> bool:
    """Whether *name* has the shape only this arm gives the volumes it creates."""
    return isinstance(name, str) and _RUN_DISK.fullmatch(name) is not None


def volume_listing(system_name: str, vios_id: int, group: str) -> str:
    """The ``lsvg -lv`` read of one volume group; recovery admits exactly this shape."""
    if not LISTING_NAME.fullmatch(group):
        raise ValueError(f"volume-group name {group!r} is not a plain VIOS name")
    return vios_command(system_name, vios_id, f"lsvg -lv {group}")


def volume_names(listing: object) -> frozenset[str] | None:
    """``lsvg -lv`` output as logical-volume names; None when it is not that listing.

    The listing is the group name, an ``LV NAME`` header, then one volume per line
    (captured live for #1030).
    """
    if not isinstance(listing, str):
        return None
    lines = [line for line in listing.splitlines() if line.strip()]
    header = next(
        (i for i, line in enumerate(lines) if line.split()[:2] == ["LV", "NAME"]),
        None,
    )
    if header is None:
        return None
    return frozenset(line.split()[0] for line in lines[header + 1 :])


_ADAPTER_ROW = re.compile(r"([0-9]+),(.*),([0-9]+|any)")


def _adapter_ends(rows: frozenset[str]) -> dict[tuple[str, str], str] | None:
    """Adapter rows as (own slot, remote slot) to remote partition name.

    None when a row is unreadable or two rows claim one slot.
    """
    found = [_ADAPTER_ROW.fullmatch(row) for row in rows]
    ends = {(row[1], row[3]): row[2] for row in found if row}
    return ends if len({slot for slot, _ in ends}) == len(rows) else None


@dataclass(frozen=True)
class _Baseline:
    vg: str
    free_mib: int
    volumes: frozenset[str]
    mappings: frozenset[tuple[object, ...]]
    adapters: tuple[frozenset[str], frozenset[str]]
    #: `network_mappings.read_all`'s mappings, which also name pool logical units.
    inventory: dict[str, dict[str, Any]]

    def names(self) -> set[object]:
        """Every volume and backing name the reads show, for any client."""
        return {
            *self.volumes,
            *(row[3] for row in self.mappings),
            *(mapping["name"] for mapping in self.inventory.values()),
        }

    def agrees(self, client_uuid: str, client_name: str) -> bool:
        """Whether both mapping reads and both adapter listings match each other."""
        vios, client = map(_adapter_ends, self.adapters)
        # The public list has a row with no ID for an adapter that has no mapping.
        listed = {row[0] for row in self.mappings} - {None}
        if vios is None or client is None or listed != self.inventory.keys():
            return False
        for mapping in self.inventory.values():
            ends = mapping["server_slot"], mapping["client_slot"]
            ours = mapping["client"] == resource_uuid_key(client_uuid)
            if ends not in vios or ours != (vios[ends] == client_name):
                return False
            if ours and ends[::-1] not in client:
                return False
        return True


def _protected_reason(config: LiveTestConfig) -> str:
    return (
        f"the test partition {config.lp3_name!r} is protected by operator config "
        "(LIVE_TEST_PROTECTED_LPAR_NAMES); the disk lifecycle needs an unprotected "
        "test partition (gap)"
    )


def _create_assertions(
    accepted: bool, listed: bool, reduced: bool, kept: bool
) -> list[Assertion]:
    return [
        Assertion("create-accepted", accepted),
        Assertion("volume-listed", listed),
        Assertion("free-space-reduced", reduced),
        Assertion("baseline-volumes-kept", kept),
    ]


def _map_assertions(accepted: bool, listed: bool, kept: bool) -> list[Assertion]:
    return [
        Assertion("map-accepted", accepted),
        Assertion("mapping-listed", listed),
        Assertion("baseline-mappings-kept", kept),
    ]


def applied_client(listing: object, name: str, uuid: str) -> bool:
    if not isinstance(listing, str) or len(listing) > _MAX_CLIENT_ROW:
        return False
    ending = "\r\n" if listing.endswith("\r\n") else "\n"
    fields = listing.removesuffix(ending).split(",")
    return (
        len(fields) == 4
        and fields[0] == name
        and same_resource(fields[1], uuid)
        and fields[2:] == ["Not Activated", "1"]
    )


class _Scenario:
    """Reads and recording shared by both ST40 scenarios and ST78."""

    subtask = SUBTASK
    label = "storage lifecycle"

    def __init__(self, client: Client, state: RunState, vios_id: int) -> None:
        self.client = client
        self.state = state
        self.config = state.config
        self.artifacts = state.artifacts
        self.vios = str(state.artifacts.vios_uuid)
        self.vios_id = vios_id
        self.vg = ""
        self.lpar_uuid = str(state.artifacts.lp3_uuid)
        self.name = ""

    def note(self, tool: str, label: str, result: tuple[str, Any]) -> tuple[str, Any]:
        """Record one call's plain row and hand its result back."""
        self.state.record(self.subtask, f"{tool} ({label})", *result)
        return result

    def skip(self, reason: str) -> None:
        self.state.skip(self.subtask, self.label, reason)

    def manual(self, what: str, command: str) -> None:
        self.state.record(
            self.subtask,
            self.label,
            "FAIL",
            None,
            f"MANUAL RECOVERY REQUIRED: {what} ({command})",
        )

    async def free_mib(self, label: str) -> int | None:
        st, data = self.note(
            "hmc_list_volume_groups",
            label,
            await self.state.call(
                self.client, "hmc_list_volume_groups", vios_name_or_uuid=self.vios
            ),
        )
        if st != "PASS":
            return None
        group = resolve_configured_volume_group(self.state, self.subtask, data, ())
        if group is None:
            return None
        self.vg = group.uuid
        # Without a UUID the group cannot be recognized again, so nothing may start.
        return group.free_space_mib if is_uuid(group.uuid) else None

    async def read_listing(self) -> tuple[str, Any]:
        return await self.state.call(
            self.client,
            "hmc_run_command",
            cmd=volume_listing(
                self.config.system_name,
                self.vios_id,
                self.config.vdisk_volume_group_name,
            ),
        )

    async def listing(self, label: str) -> object:
        st, listing = self.note(
            "hmc_run_command", f"{label} volumes", await self.read_listing()
        )
        return listing if st == "PASS" else None

    async def volumes(self, label: str) -> frozenset[str] | None:
        """The volumes, only from a complete listing of the configured group."""
        names, complete = _selected_volumes(
            await self.listing(label), self.config.vdisk_volume_group_name
        )
        return frozenset(names) if complete else None

    async def mappings(self, label: str) -> frozenset[tuple[object, ...]] | None:
        st, data = self.note(
            "hmc_list_storage_mappings",
            label,
            await self.state.call(
                self.client, "hmc_list_storage_mappings", vios_name_or_uuid=self.vios
            ),
        )
        return storage_rows(data) if st == "PASS" else None

    async def adapters(
        self, label: str
    ) -> tuple[frozenset[str], frozenset[str]] | None:
        rows = []
        for attribute, value in (
            ("lpar_ids", self.vios_id),
            ("lpar_names", self.config.lp3_name),
        ):
            st, listing = self.note(
                "hmc_run_command",
                f"{label} adapters {attribute}",
                await self.state.call(
                    self.client,
                    "hmc_run_command",
                    cmd=scsi_adapter_listing(self.config.system_name, attribute, value),
                ),
            )
            parsed = adapter_rows(listing) if st == "PASS" else None
            if parsed is None:
                return None
            rows.append(parsed)
        return rows[0], rows[1]

    async def inventory(self) -> dict[str, dict[str, Any]] | None:
        """Every mapping on the VIOS. No row: saved evidence pins a clean run's rows."""
        try:
            read = await network_mappings.read_all(
                str(self.artifacts.system_uuid), self.vios, self.vios_id
            )
        except (HMCError, OSError, ValueError):
            return None
        return read["mappings"]

    async def unchanged(self, baseline: _Baseline, *added: str) -> bool:
        """Whether fresh reads show the baseline's mappings, and its volumes plus *added*.

        No row, like `inventory`. False when a read fails or is incomplete.
        """
        if (
            not same_resource(self.vg, baseline.vg)
            or await self.inventory() != baseline.inventory
        ):
            return False
        _, listing = await self.read_listing()
        names, complete = _selected_volumes(
            listing, self.config.vdisk_volume_group_name
        )
        return complete and names == baseline.volumes | {*added}

    async def baseline(self) -> _Baseline | None:
        resolved = configured_vg_uuid(self.state)
        free = await self.free_mib("baseline")
        if free is None:
            self.skip(
                f"cannot read the free space of {self.config.vdisk_volume_group_name!r}"
            )
            return None
        if free < DISK_SIZE_MIB:
            self.skip(
                f"{free} MiB free in the volume group < {DISK_SIZE_MIB} MiB (gap)"
            )
            return None
        if resolved is not None and not same_resource(resolved, self.vg):
            self.skip("the configured volume group now has another UUID")
            return None
        volumes, complete = _selected_volumes(
            await self.listing("baseline"), self.config.vdisk_volume_group_name
        )
        mappings = await self.mappings("baseline")
        adapters = await self.adapters("baseline")
        if not complete or mappings is None or adapters is None:
            self.skip("cannot read the baseline volumes, mappings or adapters")
            return None
        inventory = await self.inventory()
        if inventory is None:
            self.skip(
                "the separate read of every VIOS mapping failed or refused what it "
                "found, for example a mapping open to any client"
            )
            return None
        # Cycles compare whole baselines, so the group is kept as a key.
        vg = resource_uuid_key(self.vg)
        baseline = _Baseline(
            vg, free, frozenset(volumes), mappings, adapters, inventory
        )
        if not baseline.agrees(self.lpar_uuid, self.config.lp3_name):
            self.skip("the baseline mappings and vSCSI adapters do not agree")
            return None
        return baseline

    def run_rows(
        self, mappings: frozenset[tuple[object, ...]], name: str
    ) -> list[tuple[object, ...]]:
        return [row for row in mappings if row[3] == name]

    def names_partition(self, row: tuple[object, ...]) -> bool:
        return same_resource(row[1], self.lpar_uuid)

    async def require_applied(self) -> None:
        """A rejected mapping can leave a VIOS adapter even when the disk is removed."""
        selection = build_filter([("lpar_names", self.config.lp3_name)])
        cmd = (
            f"lssyscfg -r lpar -m {shlex.quote(self.config.system_name)} "
            f"--filter {shlex.quote(selection)} -F name,uuid,state,resource_config"
        )
        status, listing = self.note(
            "hmc_run_command",
            "client",
            await self.state.call(self.client, "hmc_run_command", cmd=cmd),
        )
        if status != "PASS" or not applied_client(
            listing, self.config.lp3_name, self.lpar_uuid
        ):
            self.skip(
                "require one matching Not Activated client with resource_config=1"
            )
            raise _Stop("client eligibility unconfirmed")

    def reserve_name(self, baseline: _Baseline) -> str:
        """Save an unused name before ST40's create request, or stop."""
        name = f"{DISK_PREFIX}{secrets.token_hex(4)}"
        if name in baseline.names():
            self.skip(f"the new disk name {name} is already in use on the VIOS")
            raise _Stop("disk name in use")
        self.artifacts.storage_disk_name = name
        if self.state.checkpoint is not None:
            self.state.checkpoint()
        return name

    def new_name(self) -> str:
        name = f"{DISK_PREFIX}{secrets.token_hex(4)}"
        # Stored before the create, so a create whose response is lost is still
        # tracked; cleared only when a listing shows the volume absent.
        self.artifacts.storage_disk_name = name
        return name

    def forget(self, name: str) -> None:
        if self.artifacts.storage_disk_name == name:
            self.artifacts.storage_disk_name = None

    def delete_command(self, name: str) -> str:
        """What to do about a disk that may remain: inspect only."""
        listing = volume_listing(
            self.config.system_name, self.vios_id, self.config.vdisk_volume_group_name
        )
        return (
            f"inspect only: look for {name!r} with {listing}, run "
            "scripts/live_test_recovery.py, and verify who created it before any change"
        )

    def adapter_command(self) -> str:
        return (
            f"inspect only: lshwres -r virtualio --rsubtype scsi -m "
            f"{shlex.quote(self.config.system_name)} --level lpar; run "
            "scripts/live_test_recovery.py, and verify who added an adapter before "
            "any change"
        )

    def stop(self, what: str) -> _Stop:
        """Record why the cycle cannot go on; the saved name stays."""
        self.manual(what, self.delete_command(self.name))
        return _Stop(what)

    async def detach(
        self, name: str, mapping_id: object, label: str
    ) -> tuple[str, Any, frozenset[tuple[object, ...]] | None, bool]:
        """Detach the run's mapping and re-read; the last item says it is gone."""
        st, data = self.note(
            "hmc_detach_storage_mapping",
            label,
            await self.state.call(
                self.client,
                "hmc_detach_storage_mapping",
                vios_name_or_uuid=self.vios,
                mapping_id=str(mapping_id),
                system_name_or_uuid=self.config.system_name,
            ),
        )
        after = await self.mappings(f"post-{label}")
        gone = after is not None and not self.run_rows(after, name)
        if not gone:
            self.manual(f"{name} may still be mapped", self.delete_command(name))
        return st, data, after, gone

    def drift(
        self,
        baseline: _Baseline,
        mappings: frozenset[tuple[object, ...]] | None,
        adapters: tuple[frozenset[str], frozenset[str]] | None,
        when: str,
    ) -> bool:
        """Report mappings or adapters that differ from the baseline; True when equal."""
        equal = True
        if mappings != baseline.mappings:
            equal = False
            self.manual(
                f"VIOS storage mappings differ from the baseline {when}",
                self.delete_command(self.name),
            )
        if adapters != baseline.adapters:
            equal = False
            self.manual(
                f"vSCSI adapters differ from the baseline {when}",
                self.adapter_command(),
            )
        return equal

    async def restored(self, baseline: _Baseline, when: str) -> bool:
        """Read the VIOS again after the last delete; True when it equals the baseline."""
        volumes = await self.volumes("post-cleanup")
        mappings = await self.mappings("post-cleanup")
        adapters = await self.adapters("post-cleanup")
        free = await self.free_mib("post-cleanup")
        same = self.drift(baseline, mappings, adapters, when)
        return (
            same
            and volumes == baseline.volumes
            and free == baseline.free_mib
            # The second look catches a disk or mapping that comes back.
            and await self.unchanged(baseline)
        )

    async def send_delete(
        self, name: str, label: str
    ) -> tuple[str, Any, frozenset[str] | None]:
        """Delete the run's unmapped volume and read the volumes back."""
        st, data = self.note(
            "hmc_delete_virtual_disk",
            label,
            await self.state.call(
                self.client,
                "hmc_delete_virtual_disk",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
                disk_name=name,
            ),
        )
        return st, data, await self.volumes(f"post-{label}")

    async def delete(
        self, name: str, label: str
    ) -> tuple[str, Any, frozenset[str] | None]:
        """`send_delete`, then clear the saved name when the volume is not listed."""
        st, data, after = await self.send_delete(name, label)
        if after is not None and name not in after:
            self.forget(name)
        else:
            self.manual(
                f"{name} may still be in the volume group", self.delete_command(name)
            )
        return st, data, after


class _Lifecycle(_Scenario):
    """Create, map, guarded delete, detach, delete (scenario st40-disk-lifecycle)."""

    def record_create(self, created: tuple[bool, ...], *, restored: bool) -> None:
        self.state.record_verified(
            SUBTASK,
            "hmc_create_virtual_disk",
            operation="storage.create_disk",
            scenario=LIFECYCLE_SCENARIO,
            assertions=_create_assertions(*created),
            cleanup="passed" if restored else "failed",
            data={"disk_name": self.name},
        )

    def record_map(
        self, mapped: tuple[bool, ...], data: object, *, restored: bool
    ) -> None:
        self.state.record_verified(
            SUBTASK,
            "hmc_map_storage_to_lpar",
            operation="storage.map",
            scenario=LIFECYCLE_SCENARIO,
            assertions=_map_assertions(*mapped),
            cleanup="passed" if restored else "failed",
            data=data,
        )

    async def run(self, baseline: _Baseline) -> bool:
        """Run the lifecycle; True when every result held and the VIOS is restored."""
        await self.require_applied()
        self.name = self.reserve_name(baseline)
        created = await self.create(baseline)
        try:
            mapping, mapped, map_data, clean = await self.map(baseline)
        except _Stop:
            self.record_create(created, restored=False)
            raise
        try:
            if mapping is not None:
                await self.guarded_delete()
                clean = await self.detach_and_check(baseline, mapping)
            if not await self.unchanged(baseline, self.name):
                raise self.stop(
                    f"the volumes and mappings do not show that {self.name} is safe "
                    "to delete"
                )
        except _Stop:
            self.record_map(mapped, map_data, restored=False)
            self.record_create(created, restored=False)
            raise
        self.record_map(mapped, map_data, restored=clean)
        deleted = await self.final_delete(baseline, created, mapping is not None)
        return deleted and clean and all(mapped)

    async def create(self, baseline: _Baseline) -> tuple[bool, ...]:
        """Create the disk; returns only when every result shows this run made it."""
        st, _ = self.note(
            "hmc_create_virtual_disk",
            "run disk",
            await self.state.call(
                self.client,
                "hmc_create_virtual_disk",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
                disk_name=self.name,
                capacity_mib=DISK_SIZE_MIB,
            ),
        )
        after = await self.volumes("post-create")
        free = await self.free_mib("post-create")
        created = (
            st == "PASS",
            after is not None
            and self.name in after
            and same_resource(self.vg, baseline.vg),
            free is not None and baseline.free_mib - free == DISK_SIZE_MIB,
            after is not None and baseline.volumes <= after,
        )
        if all(created):
            return created
        restored = (
            st != "PASS"
            and after == baseline.volumes
            and free == baseline.free_mib
            and await self.unchanged(baseline)
        )
        self.record_create(created, restored=restored)
        if not restored:
            raise self.stop(f"cannot confirm that this run created {self.name}")
        self.forget(self.name)
        raise _Stop("the create was refused")

    async def map(
        self, baseline: _Baseline
    ) -> tuple[object | None, tuple[bool, ...], object, bool]:
        """Map the volume.

        Returns the listed mapping id (None when none is listed), the assertion
        values, the call's data, and, for an unlisted mapping, whether mappings and
        adapters still equal the baseline.
        """
        st, data = self.note(
            "hmc_map_storage_to_lpar",
            "run disk",
            await self.state.call(
                self.client,
                "hmc_map_storage_to_lpar",
                vios_name_or_uuid=self.vios,
                storage_name=self.name,
                lpar_name_or_uuid=self.config.lp3_name,
                storage_kind="VirtualDisk",
                system_name_or_uuid=self.config.system_name,
            ),
        )
        after = await self.mappings("post-map")
        if after is None:
            raise self.stop(f"cannot confirm whether {self.name} is mapped")
        rows = self.run_rows(after, self.name)
        listed = (
            len(rows) == 1 and rows[0][0] is not None and self.names_partition(rows[0])
        )
        mapped = (st == "PASS", listed, baseline.mappings <= after)
        if st != "PASS" and _mapped(after) == _mapped(baseline.mappings):
            # A failed map can leave an adapter with no mapping (#1237).
            adapters = await self.adapters("post-map")
            if _adapters_kept(baseline.adapters, adapters):
                clean = self.drift(baseline, after, adapters, "after a failed map")
                return None, mapped, data, clean
        if not all(mapped):
            self.record_map(mapped, data, restored=False)
            raise self.stop(
                f"the map of {self.name} is not confirmed; it is mapped {len(rows)} "
                "time(s)"
            )
        return rows[0][0], mapped, data, True

    def mapped_disk_refusal(self, data: object) -> bool:
        if (
            not isinstance(data, CallFailure)
            or data.exception_type != "ToolError"
            or data.denied
            or data.http_status is not None
        ):
            return False
        prefix = (
            "ToolError: Error calling tool 'hmc_delete_virtual_disk': "
            f"Cannot delete virtual disk {self.name!r}: it is mapped to LPAR "
        )
        suffix = ". Use detach_storage_mapping first to remove the mapping."
        if data.message == f"{prefix}{self.config.lp3_name!r}{suffix}":
            return True
        href = (
            r"'(?:https?://[^/'\s]+)?/rest/api/uom/(?:ManagedSystem/[\da-fA-F-]{36}/)?"
            rf"LogicalPartition/(?i:{re.escape(self.lpar_uuid)})'"
        )
        return (
            re.fullmatch(re.escape(prefix) + href + re.escape(suffix), data.message)
            is not None
        )

    async def guarded_delete(self) -> None:
        """The delete hmcpctl must refuse, naming this disk and the test partition."""
        st, data = await self.state.call(
            self.client,
            "hmc_delete_virtual_disk",
            vios_name_or_uuid=self.vios,
            vg_uuid=self.vg,
            disk_name=self.name,
        )
        still = await self.volumes("after the guarded delete")
        refused = (
            st == "FAIL"
            and self.mapped_disk_refusal(data)
            and still is not None
            and self.name in still
        )
        self.state.record(
            self.subtask,
            "hmc_delete_virtual_disk (while mapped)",
            "PASS" if refused else "FAIL",
            data,
        )
        if refused:
            return
        if still is None:
            raise self.stop(
                f"cannot confirm whether the guarded delete removed {self.name}"
            )
        # Only hmcpctl's own guard counts: any other failure (the HMC refusing the
        # VolumeGroup write, a failed mapping read) would hide a guard that missed.
        self.state.record_verified(
            SUBTASK,
            "hmc_delete_virtual_disk",
            operation="storage.delete_disk",
            scenario=LIFECYCLE_SCENARIO,
            assertions=[Assertion("refused-while-mapped", False)],
            cleanup="failed",
            data=data,
        )
        raise self.stop(
            f"the guarded delete of {self.name} was not refused for the test partition"
            if self.name in still
            else f"the guarded delete of {self.name} was not refused; its mapping may "
            "now name a missing volume"
        )

    async def detach_and_check(self, baseline: _Baseline, mapping_id: object) -> bool:
        """Detach and record it; True when mappings and adapters equal the baseline.

        Only a leftover adapter may differ: it does not stop the last delete.
        """
        st, data, after, gone = await self.detach(self.name, mapping_id, "run disk")
        adapters = await self.adapters("post-detach")
        volumes = await self.volumes("post-detach")
        mappings_equal = after == baseline.mappings
        adapters_equal = adapters == baseline.adapters
        survives = volumes is not None and self.name in volumes
        if gone:
            self.drift(baseline, after, adapters, "after the detach")
        self.state.record_verified(
            SUBTASK,
            "hmc_detach_storage_mapping",
            operation="storage.detach_mapping",
            scenario=LIFECYCLE_SCENARIO,
            assertions=[
                Assertion("detach-accepted", st == "PASS"),
                Assertion("mapping-absent", gone),
                Assertion("mappings-equal-baseline", mappings_equal),
                Assertion("adapters-equal-baseline", adapters_equal),
                Assertion("volume-survives", survives),
            ],
            cleanup="not-required",
            data=data,
        )
        if after is None or not (
            st == "PASS"
            and survives
            and _mapped(after) == _mapped(baseline.mappings)
            and _adapters_kept(baseline.adapters, adapters)
        ):
            raise self.stop(f"the detach of {self.name} is not confirmed")
        return mappings_equal and adapters_equal

    async def final_delete(
        self, baseline: _Baseline, created: tuple[bool, ...], refused: bool
    ) -> bool:
        """Delete the disk; True when that passed and the VIOS is restored."""
        st, data, after = await self.send_delete(self.name, "run disk")
        free = await self.free_mib("post-delete")
        absent = after is not None and self.name not in after
        # The second look catches a disk or mapping that comes back.
        volumes_equal = after == baseline.volumes and await self.unchanged(baseline)
        free_restored = free == baseline.free_mib
        self.state.record_verified(
            SUBTASK,
            "hmc_delete_virtual_disk",
            operation="storage.delete_disk",
            scenario=LIFECYCLE_SCENARIO,
            assertions=[
                # Only a listed mapping can show the guard refusing.
                *([Assertion("refused-while-mapped", True)] if refused else []),
                Assertion("delete-accepted", st == "PASS"),
                Assertion("volume-absent", absent),
                Assertion("volumes-equal-baseline", volumes_equal),
                Assertion("free-space-restored", free_restored),
            ],
            cleanup="not-required",
            data=data,
        )
        restored = volumes_equal and free_restored
        self.record_create(created, restored=restored)
        if not volumes_equal:
            raise self.stop(
                f"cannot confirm that {self.name} is gone and the rest is as before"
            )
        self.forget(self.name)
        return st == "PASS" and restored

    async def compare_again(self, baseline: _Baseline) -> None:
        """The release route's last look at the VIOS and the client, or stop."""
        if not await self.restored(baseline, "after the last delete"):
            self.artifacts.storage_disk_name = self.name
            raise self.stop(f"the VIOS is not as before after {self.name} was deleted")
        await self.require_applied()


class _Attach(_Scenario):
    """`hmc_attach_disk_to_lpar`, then detach and delete (st40-attach-disk)."""

    async def run(self, baseline: _Baseline) -> None:
        await self.require_applied()
        self.name = self.reserve_name(baseline)
        st, data = self.note(
            "hmc_attach_disk_to_lpar",
            "run disk",
            await self.state.call(
                self.client,
                "hmc_attach_disk_to_lpar",
                lpar_name_or_uuid=self.config.lp3_name,
                vios_uuid=self.vios,
                vg_uuid=self.vg,
                disk_name=self.name,
                capacity_mib=DISK_SIZE_MIB,
                system_name_or_uuid=self.config.system_name,
            ),
        )
        attached = self.attached(data) if st == "PASS" else None
        listed = mapped = restored = False
        try:
            volumes = await self.volumes("post-attach")
            mappings = await self.mappings("post-attach")
            rows = self.run_rows(mappings or frozenset(), self.name)
            listed = volumes is not None and self.name in volumes
            mapped = (
                len(rows) == 1
                and rows[0][0] is not None
                and self.names_partition(rows[0])
            )
            if (
                attached is None
                or mappings is None
                or volumes != baseline.volumes | {self.name}
                or (not mapped if attached else rows)
                or _mapped(mappings) - {*rows} != _mapped(baseline.mappings)
            ):
                raise self.stop(
                    f"the reply and listings do not show that this run created "
                    f"{self.name} and what it is mapped to"
                )
            await self.clean_up(baseline, rows[0][0] if attached else None)
            restored = True
        finally:
            self.state.record_verified(
                SUBTASK,
                "hmc_attach_disk_to_lpar",
                operation="storage.attach_disk",
                scenario=ATTACH_SCENARIO,
                assertions=[
                    Assertion("workflow-completed", attached is True),
                    Assertion("volume-listed", listed),
                    Assertion("mapping-listed", mapped),
                ],
                cleanup="passed" if restored else "failed",
                data=data,
            )

    def attached(self, data: object) -> bool | None:
        """Whether the reply says the new disk was mapped; None unless it was created.

        The tool reports a failed step as `error` inside a passing reply.
        """
        steps = field(data, "steps")
        if not isinstance(steps, list) or not self.names_partition(
            (None, field(data, "lpar_uuid"))
        ):
            return None
        outcome = [(field(step, "step"), field(step, "status")) for step in steps]
        completed = field(data, "workflow_completed")
        for mapped, status in ((True, "ok"), (False, "error")):
            if completed is mapped and outcome == [
                ("create_disk", "ok"),
                ("storage", status),
            ]:
                return mapped
        return None

    async def clean_up(self, baseline: _Baseline, mapping_id: object | None) -> None:
        """Remove the run's disk; returns only when the VIOS is verified as restored."""
        if mapping_id is not None:
            st, _, after, _ = await self.detach(self.name, mapping_id, "attach cleanup")
            if (
                st != "PASS"
                or after is None
                or _mapped(after) != _mapped(baseline.mappings)
            ):
                raise self.stop(f"the detach of {self.name} is not confirmed")
        if not await self.unchanged(baseline, self.name):
            raise self.stop(
                f"the volumes and mappings do not show that {self.name} is safe to delete"
            )
        _, _, left = await self.send_delete(self.name, "attach cleanup")
        restored = await self.restored(baseline, "after the attach cleanup")
        if left != baseline.volumes or not restored:
            raise self.stop(
                f"cannot confirm that {self.name} is gone and the rest is as before"
            )
        self.forget(self.name)


def _target_read(rows: list[dict], tool: str) -> object:
    (row,) = [
        item
        for item in rows
        if item["subtask"] == 0 and item["tool"].partition(" ")[0] == tool
    ]
    if (
        row["tool"] != f"{tool} (baseline)"
        or row["status"] != "PASS"
        or row["result"] != "observed"
    ):
        raise ValueError("Missing storage baseline read")
    return row["data"]


def _scoped(entry: object) -> bool:
    if not isinstance(entry, dict) or "ManagedSystem" in entry:
        return False
    resource = entry.get("Resource")
    return isinstance(resource, dict) and "ManagedSystem" not in resource


def _group_names(groups: object) -> set[str]:
    if not isinstance(groups, list):
        raise TypeError("Missing volume group listing")
    names = set()
    for group in groups:
        if not isinstance(group, dict) or group.keys() & {"Resource", "GroupName"}:
            raise ValueError("Expected a projected volume group")
        name = group.get("name")
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError("Missing or ambiguous volume group")
        names.add(name)
    return names


def _selected_server(servers: dict[int, str], group: str, readings: object) -> int:
    if len(servers) == 1 and readings == []:
        return next(iter(servers))
    if (
        not isinstance(readings, list)
        or len(readings) != len(servers)
        or len(servers) < 2
    ):
        raise ValueError("Incomplete storage group evidence")
    remaining = servers.copy()
    holders = []
    for read in readings:
        number = field(read, "number")
        if type(number) is not int or not same_resource(
            remaining.pop(number, None), field(read, "vios")
        ):
            raise ValueError("Inconsistent storage group owner")
        if group in _group_names(field(read, "groups")):
            holders.append(number)
    (selected,) = holders
    return selected


def storage_targets_match(config: dict, artifacts: dict, rows: list[dict]) -> bool:
    """Replay the private ST0 proof before ST40 and before matrix projection."""
    try:
        name, client = config["system_name"], config["lp3_name"]
        group = config["vdisk_volume_group_name"]
        if not all(
            isinstance(n, str) and LISTING_NAME.fullmatch(n)
            for n in (name, client, group)
        ):
            return False
        baseline = artifacts["lp3_baseline"]
        managed = baseline["storage_system"]
        if not _scoped(managed):
            return False
        system = artifacts["system_uuid"]
        network_target.check_system(name, system, managed)
        lpars = baseline["storage_lpars"]
        vioses = _target_read(rows, "hmc_list_vios")
        owners = network_rest.owners(name, system, client, lpars, vioses)
        if not all(_scoped(row) for feed in (lpars, vioses) for row in entries(feed)):
            return False
        selected = _selected_server(owners.servers, group, baseline["storage_groups"])
        return (
            all(
                _scoped(probe)
                and field(field(probe, "Resource"), "PartitionName") == client
                and same_resource(
                    network_rest.client_identity(
                        probe, name, system, client, str(owners.number)
                    ),
                    owners.client,
                )
                for probe in (_target_read(rows, "hmc_get_lpar"), baseline["lpars"])
            )
            and same_resource(owners.client, artifacts["lp3_uuid"])
            and type(artifacts["vios_partition_id"]) is int
            and artifacts["vios_partition_id"] == selected
            and same_resource(owners.servers[selected], artifacts["vios_uuid"])
        )
    except (KeyError, TypeError, ValueError):
        return False


async def _preconditions(client: Client, state: RunState) -> int | None:
    """The VIOS partition id when ST40 may start; otherwise SKIP and None."""
    config = state.config
    artifacts = state.artifacts

    def skip(reason: str) -> None:
        state.skip(SUBTASK, "storage lifecycle", reason)

    if artifacts.storage_disk_name is not None:
        skip(
            f"an earlier run may have created the disk {artifacts.storage_disk_name!r}, "
            "so no disk is created; inspect only: run scripts/live_test_recovery.py "
            "and verify who created the disk before any change"
        )
        return None
    vios_id = artifacts.vios_partition_id
    if not artifacts.vios_uuid or type(vios_id) is not int:
        skip("no VIOS UUID and partition id resolved in ST0")
        return None
    if not artifacts.lp3_uuid:
        skip("no test-partition UUID resolved in ST0")
        return None
    if config.lp3_name in config.protected_lpar_names:
        skip(_protected_reason(config))
        return None
    if not all(
        LISTING_NAME.fullmatch(name)
        for name in (
            config.system_name,
            config.lp3_name,
            config.vdisk_volume_group_name,
        )
    ):
        # The recovery check reads the volumes only for such names, so the arm
        # never mutates what it could not confirm clean.
        skip(
            "the system, test partition or volume group is not a plain name "
            "(letters, digits, '_', '.', '-')"
        )
        return None
    if state.group in ROUTES:
        if storage_targets_match(vars(config), vars(artifacts), state.results):
            return vios_id
        skip("ST0 target proof failed. Check the system, VIOS and partition inventory.")
        return None
    await _discover_system_uuid(client, state)
    if not artifacts.system_uuid:
        skip("hmc_get_system did not return the system UUID")
        return None
    identities = (artifacts.system_uuid, artifacts.vios_uuid, artifacts.lp3_uuid)
    if vios_id < 1 or not all(is_uuid(value or "") for value in identities):
        skip("the system, VIOS or test partition has no usable identity")
        return None
    return vios_id


async def exercise_disk_lifecycle(client: Client, state: RunState) -> None:
    print("\n=== ST40: Virtual Disk Lifecycle ===")
    if state.group not in (GROUP, *ROUTES):
        state.skip(SUBTASK, "storage lifecycle", "runs only in the storage arm")
        return
    vios_id = await _preconditions(client, state)
    if vios_id is None:
        return
    lifecycle = _Lifecycle(client, state, vios_id)
    attach = _Attach(client, state, vios_id)
    try:
        if state.group == ATTACH_GROUP:
            baseline = await attach.baseline()
            if baseline is not None:
                await attach.run(baseline)
            return
        baseline = await lifecycle.baseline()
        if baseline is None or not await lifecycle.run(baseline):
            return
        if state.group == CORE_GROUP:
            await lifecycle.compare_again(baseline)
            return
        fresh = await attach.baseline()
        if fresh is None:
            return
        if fresh != baseline:
            attach.skip("the VIOS or test partition changed since the first cycle")
            return
        await attach.run(fresh)
    except _Stop as stop:
        print(f"  ⚠  ST40 stopped: {stop}")


def row_tools(rows: tuple[str, ...]) -> set[str]:
    return {label.partition(" ")[0] for label in rows}


def route_complete(
    group: str, results: list[dict[str, Any]], pending: str | None
) -> bool:
    """Whether ST40 recorded exactly the rows of this route, each one passed."""
    rows = [row for row in results if row["subtask"] == SUBTASK]
    return (
        pending is None
        and tuple(row["tool"] for row in rows) == DISK_ROWS[group]
        and all(row["status"] == "PASS" for row in rows)
        and all(
            (row["result"] == "passed") == (row["tool"] in VERIFIED_TOOLS)
            for row in rows
        )
    )


def disk_lifecycle_complete(results: list[dict[str, Any]], pending: str | None) -> bool:
    """Whether both cycles of the `storage` arm passed, as ST42 requires.

    Require verified completion and no failed or skipped calls, including cleanup.
    """
    rows = [row for row in results if row["subtask"] == SUBTASK]
    verified = {row["tool"] for row in rows if row["result"] == "passed"}
    return (
        pending is None
        and all(row["status"] == "PASS" for row in rows)
        and verified == VERIFIED_TOOLS
    )


_LV_HEADER = "LV NAME TYPE LPs PPs PVs LV STATE MOUNT POINT"
_LV_ROW = re.compile(
    r"([A-Za-z0-9_.-]+)\s+[!-~]+\s+(?:[0-9]+\s+){3}"
    r"(?:open|closed)/(?:syncd|stale)\s+(?:N/A|/[!-~]*)"
)


def _selected_volumes(listing: object, group: str) -> tuple[set[str], bool]:
    """Return observed names and whether the entire selected group was readable."""
    if not isinstance(listing, str):
        return set(), False
    lines = [line.strip() for line in listing.splitlines() if line.strip()]
    if (
        len(lines) < 2
        or lines[0] != f"{group}:"
        or " ".join(lines[1].split()) != _LV_HEADER
    ):
        return set(), False
    names = set()
    for line in lines[2:]:
        if line.endswith(":") and LISTING_NAME.fullmatch(line[:-1]):
            break
        if match := _LV_ROW.fullmatch(line):
            names.add(match[1])
    return names, len(names) == len(lines) - 2


def _mapping_id(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value
    ):
        return value
    return None


def _readable_backing_name(name: object) -> bool:
    return (
        isinstance(name, str)
        and bool(name)
        and name.isprintable()
        and name == name.strip()
    )


def _mapping_complete(row: object) -> bool:
    """A projected mapping must name a device and explicitly report its backing."""
    if not isinstance(row, dict) or not {"backing_kind", "backing_name"} <= row.keys():
        return False
    if _mapping_id(row.get("id")) is None:
        return False
    kind, name = row["backing_kind"], row["backing_name"]
    if kind is None:
        return name is None
    return kind in (
        "VirtualDisk",
        "VirtualOpticalMedia",
        "PhysicalVolume",
    ) and _readable_backing_name(name)
