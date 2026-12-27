"""ST78: grow a scratch virtual disk and, when authorized, the media repository (#1979).

`st78-disk-extend` creates one 1 GiB logical volume named like ST40's (`hpctl<8 hex>`,
stored in the run's artifacts before the create, so ST40's recovery witness covers
it), grows it to 2 GiB with `hmc_extend_virtual_disk`, confirms the size with the
VIOS's own `lslv`, deletes it, and compares the group's volumes with the baseline.
The disk is never mapped. It is extended and deleted only when this run is shown to
have created it (ADR 0552). After a create without that proof the arm reports it and stops.

`st78-repository-resize` runs only when `LIVE_TEST_REPOSITORY_RESIZE_GIB` names a
target exactly one GiB above the repository's observed size, so a rerun never grows
it again. The growth is permanent: there is no cleanup, and the row says so.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from fastmcp import Client

from hmcpctl._resource_uuid import is_uuid
from hmcpctl.errors import HMCError
from hmcpctl.operations.storage.resources import partition_size_mib

from ..observation import Assertion
from ..results import field, same_resource
from .storage import vios_command
from .storage_lifecycle import (
    LISTING_NAME,
    _Scenario,
    _selected_volumes,
    volume_listing,
)

if TYPE_CHECKING:
    from live_test.runner import RunState

SUBTASK = 78
GROUP = "vdisk-resize"
DISK_SCENARIO = "st78-disk-extend"
REPOSITORY_SCENARIO = "st78-repository-resize"
LABEL = "vdisk resize"
DISK_SIZE_MIB = 1024
DISK_TARGET_GIB = 2
#: How the operator leaves the kept state; docs/live-testing.md uses the same words.
RESTORED_NAME_EXIT = (
    "that listing and recovery read only the VIOS this run selected, so check the "
    "volume group on every VIOS of the system; after you resolve the volume, move aside "
    "every saved results file that holds the name before you rerun: "
    "test-results-vdisk-resize.json, "
    "and test-results-vmedia.json or test-results-round2.json, which the runner reads "
    "when the first is absent"
)
#: The ``LPs: <n>  PPs: <n>`` line; ``STALE PPs:`` sits on the next line. The size is
#: the LP count: a mirrored (``COPIES: 2``) volume holds two PPs per LP.
_PARTITIONS = re.compile(r"^LPs:\s+([0-9]{1,9})\s+PPs:\s+[0-9]{1,9}\b", re.MULTILINE)


def lslv_size_mib(listing: object) -> int | None:
    """A logical volume's size from ``lslv``: its logical partitions times the partition size."""
    if not isinstance(listing, str):
        return None
    counts = _PARTITIONS.findall(listing)
    try:
        partition = partition_size_mib(listing)
    except HMCError:
        return None
    return int(counts[0]) * partition if len(counts) == 1 else None


def repository_listing(listing: object) -> tuple[int, tuple[str, ...]] | None:
    """``lsrep`` as the repository size in MiB and its media rows; None otherwise.

    The listing is a ``Size(mb) Free(mb) ...`` header, one repository row, then the
    media table, whose rows a growth leaves unchanged.
    """
    if not isinstance(listing, str):
        return None
    lines = [" ".join(line.split()) for line in listing.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0].startswith("Size(mb)"):
        return None
    size = lines[1].split()[0]
    return (int(size), tuple(lines[2:])) if size.isdigit() else None


def repository_size_gib(data: object) -> Decimal | None:
    """``RepositorySize`` from an ``hmc_get_media_repository`` result."""
    resource = field(data, "Resource")
    repositories = field(resource, "MediaRepositories")
    size = field(field(repositories, "VirtualMediaRepository"), "RepositorySize")
    try:
        return Decimal(size) if isinstance(size, str) else None
    except InvalidOperation:
        return None


class _Resize(_Scenario):
    """ST40's scenario reads and cleanup, recorded under ST78."""

    subtask = SUBTASK
    label = LABEL

    async def vios_read(self, label: str, command: str) -> object:
        st, listing = self.note(
            "hmc_run_command",
            label,
            await self.state.call(
                self.client,
                "hmc_run_command",
                cmd=vios_command(self.config.system_name, self.vios_id, command),
            ),
        )
        return listing if st == "PASS" else None

    async def volumes(self, label: str) -> frozenset[str] | None:
        """The group's volumes, only from a complete listing of the configured group."""
        group = self.config.vdisk_volume_group_name
        listing = await self.vios_read(f"{label} volumes", f"lsvg -lv {group}")
        names, complete = _selected_volumes(listing, group)
        return frozenset(names) if complete else None

    def delete_command(self, name: str) -> str:
        """Inspection advice: ST78 never suggests removing a disk that may remain."""
        listing = volume_listing(
            self.config.system_name, self.vios_id, self.config.vdisk_volume_group_name
        )
        return (
            f"inspect only: look for {name!r} with {listing}, run "
            "scripts/live_test_recovery.py, and verify who created it before any change"
        )

    def restored_disk_pending(self) -> bool:
        """Whether an earlier run left a disk name; the name is kept and the arm stops.

        No listing clears it: this run may read another VIOS or volume group than the
        one that received the create.
        """
        name = self.artifacts.storage_disk_name
        if name is None:
            return False
        self.skip(
            f"an earlier run may have created the disk {name!r}, maybe on another VIOS "
            "or volume group, so no disk is created and the repository is not grown; "
            f"{self.delete_command(name)}; {RESTORED_NAME_EXIT}"
        )
        return True

    async def disk(self) -> None:
        free = await self.free_mib("baseline")
        volumes = await self.volumes("baseline")
        if free is None or volumes is None:
            self.skip("cannot read the configured volume group's free space or volumes")
            return
        if free < DISK_TARGET_GIB * 1024:
            self.skip(f"{free} MiB free < {DISK_TARGET_GIB * 1024} MiB (gap)")
            return
        self.name = self.new_name()
        if self.name in volumes:
            self.forget(self.name)
            self.skip(f"{self.name} is already in the volume group; no disk created")
            return
        vg = self.vg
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
        created = await self.volumes("post-create")
        if st != "PASS" or created is None or self.name not in created:
            self.manual(
                f"cannot confirm that this run created {self.name}; not extended or deleted",
                self.delete_command(self.name),
            )
            return
        extended = await self.extend(free)
        if not same_resource(self.vg, vg):
            self.record_extend(*extended, restored=False)
            self.manual(
                f"{self.name} was created in volume group {vg} on VIOS {self.vios}, but "
                f"the configured name now resolves to {self.vg}; not deleted",
                self.delete_command(self.name),
            )
            return
        _, _, after = await self.delete(self.name, "cleanup")
        self.record_extend(*extended, restored=after == volumes)
        if after is not None and self.name not in after and after != volumes:
            self.manual(
                "the volume group's volumes differ from the baseline after cleanup",
                f"compare lsvg -lv {self.config.vdisk_volume_group_name} on the VIOS "
                "with the run's baseline",
            )

    async def extend(self, baseline_free: int) -> tuple[list[Assertion], object]:
        """Grow the run disk; its assertions and result, recorded after cleanup."""
        st, data = self.note(
            "hmc_extend_virtual_disk",
            "run disk",
            await self.state.call(
                self.client,
                "hmc_extend_virtual_disk",
                vios_name_or_uuid=self.vios,
                vg=self.vg,
                disk_name=self.name,
                size_gib=DISK_TARGET_GIB,
            ),
        )
        accepted = (
            st == "PASS"
            and field(data, "size_gib") == DISK_TARGET_GIB
            and field(data, "previous_size_gib") == 1
            and field(data, "rescan_required") is False
        )
        listing = await self.vios_read("post-extend lslv", f"lslv {self.name}")
        free = await self.free_mib("post-extend")
        grown = DISK_TARGET_GIB * 1024
        return [
            Assertion("extend-accepted", accepted),
            Assertion("vios-size-confirmed", lslv_size_mib(listing) == grown),
            Assertion(
                "free-space-reduced",
                free is not None and baseline_free - free >= grown,
            ),
        ], data

    def record_extend(
        self, assertions: list[Assertion], data: object, *, restored: bool
    ) -> None:
        self.state.record_verified(
            SUBTASK,
            "hmc_extend_virtual_disk",
            operation="storage.extend_disk",
            scenario=DISK_SCENARIO,
            assertions=assertions,
            cleanup="passed" if restored else "failed",
            data={"disk_name": self.name, "result": data},
        )

    async def repository(self, target: int) -> None:
        st, data = self.note(
            "hmc_get_media_repository",
            "baseline",
            await self.state.call(
                self.client,
                "hmc_get_media_repository",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
            ),
        )
        size = repository_size_gib(data) if st == "PASS" else None
        if size is None:
            self.skip("no readable media repository in the configured volume group")
            return
        if target != size + 1:
            self.skip(
                f"LIVE_TEST_REPOSITORY_RESIZE_GIB {target} is not one GiB above the "
                f"observed {size} GiB; the repository is grown at most once"
            )
            return
        before = repository_listing(await self.vios_read("baseline lsrep", "lsrep"))
        if before is None:
            self.skip("cannot read the repository with lsrep")
            return
        await self.resize(target, before)

    async def resize(self, target: int, before: tuple[int, tuple[str, ...]]) -> None:
        """Grow the repository once; ``lsrep`` must show it grew, never past *target*.

        ``lsrep`` reports the repository's file system, which can read below the
        logical volume, so the exact size is ``RepositorySize`` from a fresh read.
        """
        st, data = self.note(
            "hmc_resize_media_repository",
            "repository",
            await self.state.call(
                self.client,
                "hmc_resize_media_repository",
                vios_name_or_uuid=self.vios,
                vg=self.vg,
                size_gib=target,
            ),
        )
        read_st, read = await self.state.call(
            self.client,
            "hmc_get_media_repository",
            vios_name_or_uuid=self.vios,
            vg_uuid=self.vg,
        )
        self.note("hmc_get_media_repository", "post-resize", (read_st, read))
        after = repository_listing(await self.vios_read("post-resize lsrep", "lsrep"))
        self.state.record_verified(
            SUBTASK,
            "hmc_resize_media_repository",
            operation="media.resize_repository",
            scenario=REPOSITORY_SCENARIO,
            assertions=[
                Assertion(
                    "resize-accepted",
                    st == "PASS" and field(data, "size_gib") == target,
                ),
                Assertion("size-read-back", repository_size_gib(read) == target),
                Assertion(
                    "vios-size-grew",
                    after is not None and before[0] < after[0] <= target * 1024,
                ),
                Assertion("media-kept", after is not None and after[1] == before[1]),
            ],
            cleanup="not-required",
            data={
                "growth": "permanent",
                "result": data,
                "lsrep_size_mib": [before[0], after[0] if after else None],
            },
        )


def _vios_id(state: RunState) -> int | None:
    """The VIOS partition id when ST78 may start; otherwise SKIP and None."""
    config = state.config
    artifacts = state.artifacts
    vios_id = artifacts.vios_partition_id
    reason = None
    if state.group != GROUP:
        reason = f"runs only in the {GROUP} arm"
    elif not artifacts.vios_uuid or type(vios_id) is not int:
        reason = "no VIOS UUID and partition id resolved in ST0"
    elif not all(
        LISTING_NAME.fullmatch(name)
        for name in (config.system_name, config.vdisk_volume_group_name)
    ):
        reason = (
            "the system or LIVE_TEST_VDISK_VOLUME_GROUP_NAME is not a plain name "
            "(letters, digits, '_', '.', '-')"
        )
    if reason is not None:
        state.skip(SUBTASK, LABEL, reason)
        return None
    return vios_id


async def exercise_vdisk_resize(client: Client, state: RunState) -> None:
    print("\n=== ST78: Virtual Disk and Media Repository Growth ===")
    vios_id = _vios_id(state)
    if vios_id is None:
        return
    resize = _Resize(client, state, vios_id)
    if resize.restored_disk_pending():
        return
    await resize.disk()
    target = state.config.repository_resize_gib
    if not target:
        resize.skip(
            "LIVE_TEST_REPOSITORY_RESIZE_GIB is not set; the repository is not grown"
        )
        return
    if state.artifacts.storage_disk_name is not None:
        resize.skip("the scratch disk is unresolved; the repository is not grown")
        return
    if not is_uuid(resize.vg):
        resize.skip(
            "the configured volume group was not resolved; repository not grown"
        )
        return
    await resize.repository(target)
