"""Native ST42 producer for an independently checkpointed release window.

One released disk proves guarded create, refusals and consented delete. A configured
second released disk adds a positive extend and reduce before the delete.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from inspect import iscoroutine
from typing import TYPE_CHECKING

from hmcpctl.operations.storage import resources, volume_groups

from .. import baseline as live_baseline
from .. import st42_connection
from ..st42_identity import Group, Release, Snapshot, cli_read, observe
from ..st42_native import ReleasedClient, pin_receipt
from .storage import vios_command

if TYPE_CHECKING:
    from ..runner import RunState

SUBTASK = 42
_INTENTS = {
    "create-intent": "PUT",
    "extend-intent": "POST",
    "reduce-intent": "POST",
    "delete-intent": "DELETE",
}


@dataclass(frozen=True)
class Checkpoint:
    event: str
    release: Release
    source: dict
    baseline: Snapshot
    group: Group | None
    dispatches: dict


@dataclass
class _Scenario:
    native: ReleasedClient
    state: RunState
    call: Callable
    checkpoint: Callable[[Checkpoint], object]
    baseline: Snapshot
    source: dict

    def save(self, event):
        event_row = Checkpoint(
            event,
            self.native.release,
            self.source,
            self.baseline,
            self.native.group,
            self.native.counts.copy(),
        )
        if event in _INTENTS:
            method = _INTENTS[event]
            self.native.pending = (method, self.native.counts[method])
        try:
            outcome = self.checkpoint(event_row)
        except Exception as exc:
            raise ValueError(f"ST42 {event} checkpoint failed: {exc}") from exc

        if outcome is not None:
            if iscoroutine(outcome):
                outcome.close()
            raise ValueError("ST42 checkpoint callback must synchronously return None")

    def observe(self, group=None):
        return observe(
            self.call,
            self.native.release,
            self.native,
            group=group,
            second=self.native.second,
        )

    async def create_intent(self):
        if await self.observe() != self.baseline:
            raise ValueError("ST42 release changed before native create")
        self.save("create-intent")

    async def owns(self, group):
        release = self.native.release
        current = await self.observe(group)
        second = self.native.second if group.second else None
        if current != self.baseline.with_group(release, group.uuid, second):
            raise ValueError(
                "ST42 group owner, immutable member or neighboring inventories changed"
            )

        def command(value):
            return vios_command(release.system, current.target.partition_id, value)

        members = await cli_read(
            self.call, command(f"lsvg -pv {group.name} -field pvname -fmt :")
        )
        lvs = await cli_read(self.call, command(f"lsvg -lv {group.name}"))
        if sorted(members.splitlines()) != sorted(
            group.members
        ) or live_baseline.volume_rows(lvs, group.name):
            raise ValueError(
                "ST42 CLI member or named empty logical-volume proof differs"
            )

    async def delete_intent(self, group):
        await self.owns(group)
        self.save("delete-intent")

    async def refusals(self, group):
        native, disk = self.native, group.disk
        scope = {"system_name_or_uuid": self.baseline.target.system_uuid}
        target = (native, self.baseline.target.vios_uuid, group.uuid)
        probes = (
            (
                "reduce",
                partial(volume_groups.reduce_volume_group, *target, disk, **scope),
                f"Refusing to reduce: {disk!r} is the last physical volume of the volume group.",
            ),
            (
                "extend",
                partial(volume_groups.extend_volume_group, *target, [disk], **scope),
                f"Refusing to extend: {disk!r} is already a member of {group.name!r}.",
            ),
            (
                "delete",
                partial(volume_groups.delete_volume_group, *target, **scope),
                f"Deleting volume group {group.name!r} destroys its volume-group metadata; set acknowledge_data_loss=True to confirm.",
            ),
        )
        for operation, invoke, expected in probes:
            refused = False
            try:
                await self.owns(group)
                await invoke()
            except ValueError as exc:
                refused = str(exc) == expected
            except Exception as exc:
                self.state.record(
                    SUBTASK, f"ST42 refusal {operation}", "FAIL", str(exc)
                )
                raise
            self.state.record(
                SUBTASK,
                f"ST42 refusal {operation}",
                "PASS" if refused else "FAIL",
                None,
            )
            if not refused:
                raise ValueError(
                    f"ST42 did not observe the required {operation} refusal"
                )

    async def change_membership(self, operation, before, after, invoke):
        """Prove *before*, submit one membership POST, then pin and prove *after*."""

        async def intent():
            await self.owns(before)
            self.save(f"{operation}-intent")

        native = self.native
        getattr(native, f"arm_{operation}")(intent)
        native.transition = after
        try:
            await invoke()
            native.group = after
            native.transition = None
            self.save({"extend": "extended", "reduce": "reduced"}[operation])
            await self.owns(after)
        except Exception as exc:
            self.state.record(SUBTASK, f"ST42 positive {operation}", "FAIL", str(exc))
            raise
        self.state.record(SUBTASK, f"ST42 positive {operation}", "PASS", None)

    async def membership(self, group, second):
        """Extend the one-disk group with B, then reduce B; return the reduced pin."""
        native, target = self.native, self.baseline.target
        scope = {"system_name_or_uuid": target.system_uuid}
        extended = group.extended(second, self.baseline.second_ids)
        await self.change_membership(
            "extend",
            group,
            extended,
            partial(
                volume_groups.extend_volume_group,
                native,
                target.vios_uuid,
                group.uuid,
                [second.disk],
                **scope,
            ),
        )
        reduced = extended.reduced()
        await self.change_membership(
            "reduce",
            extended,
            reduced,
            partial(
                volume_groups.reduce_volume_group,
                native,
                target.vios_uuid,
                group.uuid,
                second.disk,
                **scope,
            ),
        )
        return reduced

    async def run(self):
        native, target = self.native, self.baseline.target
        release = native.release
        native.arm_create(target, self.create_intent)
        result = await resources.create_volume_group(
            native,
            target.vios_uuid,
            release.group,
            [release.disk],
            system_name_or_uuid=target.system_uuid,
        )
        group = pin_receipt(native, self.baseline, result.raw)
        self.save("created")
        await self.refusals(group)
        second = native.second
        if second is None:
            for operation in ("extend", "reduce"):
                self.state.skip(
                    SUBTASK,
                    f"ST42 positive {operation}",
                    "one released physical volume",
                )
        else:
            group = await self.membership(group, second)
        await self.owns(group)
        native.arm_delete(partial(self.delete_intent, group))
        try:
            await volume_groups.delete_volume_group(
                native,
                target.vios_uuid,
                group.uuid,
                acknowledge_data_loss=True,
                system_name_or_uuid=target.system_uuid,
            )
        except Exception as exc:  # noqa: BLE001 - keep ordinary failures distinct from interruption
            self.state.record(SUBTASK, "ST42 consented deletion", "FAIL", str(exc))
            if not native.counts["DELETE"]:
                return False
            removed = False
        else:
            self.state.record(SUBTASK, "ST42 consented deletion", "PASS", None)
            removed = True

        try:
            restored = await self.observe() == self.baseline
        except Exception as exc:  # noqa: BLE001 - every failed observation gets its own result
            self.state.record(
                SUBTASK,
                "ST42 independent inventory observation",
                "FAIL",
                str(exc),
            )
            return False
        self.state.record(
            SUBTASK,
            "ST42 independent inventory observation",
            "PASS" if restored else "FAIL",
            None,
        )
        return removed and restored


async def run_released_volume_group(state, native: ReleasedClient, checkpoint):
    """Run with the supplied native client and a separately bound served inventory.

    A completed invocation returns observed transport submissions. An interruption
    propagates; the last delivered checkpoint remains available to the caller.
    """
    initial_counts = native.counts.copy()
    completed = passed = False
    try:
        try:
            if (
                not callable(checkpoint)
                or not native.is_logged_on
                or state.hmc_config is None
            ):
                raise ValueError(
                    "ST42 needs a logged-on native client, bound CLI source and checkpoint consumer"
                )
            source = st42_connection.negotiated_witness(native, state.hmc_config)
            if native.target is not None or any(native.counts.values()):
                raise ValueError(
                    "ST42 requires a fresh native client for each release attempt"
                )
            async with st42_connection.served_inventory(
                state.hmc_config, source
            ) as client:
                call = partial(state.call, client)
                before = await observe(
                    call, native.release, native, second=native.second
                )
                passed = await _Scenario(
                    native, state, call, checkpoint, before, source
                ).run()
        except Exception as exc:  # noqa: BLE001 - ordinary failures return measured dispatches
            state.record(SUBTASK, "ST42 native release unconfirmed", "FAIL", str(exc))
        completed = True
    finally:
        counts = {
            method: (value - initial_counts[method])
            if completed
            or native.pending is None
            or method != native.pending[0]
            or value != native.pending[1]
            else None
            for method, value in native.counts.items()
        }
        state.record(
            SUBTASK,
            "ST42 native storage dispatches",
            "PASS" if completed else "FAIL",
            None,
        )
        # These fixed numeric fields remain machine-readable even on a failed row.
        state.results[-1]["native_storage_dispatches"] = counts
        state.record(
            SUBTASK,
            "ST42 native lifecycle assertions",
            "PASS" if passed else "FAIL",
            None,
        )
    return counts
