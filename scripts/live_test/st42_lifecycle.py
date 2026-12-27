"""Reserve, dispatch and independently verify the named ST42 arm on one or two disks."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from hmcpctl._resource_uuid import resource_uuid_key

from . import evidence, private_files, st42_connection, st42_history, st42_output
from . import st42_reservation as custody
from .arms.released_volume_group import run_released_volume_group
from .config import decode_saved_config
from .st42_identity import observe
from .st42_native import ReleasedClient


def validate_destination(path):
    for candidate in (Path(path), evidence.observations_path(path)):
        st42_output.outside_journal(candidate)


def claim_outputs(path, *, disabled=False):
    """Exclusively claim both; no losing caller reaches a result writer."""
    path = Path(path)
    validate_destination(str(path))
    return st42_output.claim(
        [(path, {}), (evidence.observations_path(str(path)), [])], disabled=disabled
    )


async def run(client, state):
    if custody.release_absent(state.config):
        state.skip(42, "ST42 release disabled", custody.NO_RELEASE)
        return
    try:
        await _run_reserved(client, state)
    except (KeyError, TypeError, ValueError, OSError) as error:
        state.record(42, "ST42 reservation or release refused", "FAIL", str(error))
        if state.artifacts.st42_attempt is not None:
            # A durable reservation exists: only a partial report and recovery
            # may describe it, never a final report with an ordinary failure row.
            raise


async def _run_reserved(client, state):
    release, second = custody.release_pair(state.config)
    if state.hmc_config is None or state.checkpoint is None or not state.st42_result:
        raise ValueError("ST42 requires authenticated sources and a private checkpoint")
    with custody.locked(*custody.pvids(release, second)) as journal:
        async with ReleasedClient(state.hmc_config, release, second) as native:
            binding = st42_connection.negotiated_witness(native, state.hmc_config)

            def started(reserved):
                # From here a journal row may exist, so the report must stay partial.
                state.artifacts.st42_attempt = reserved["attempt"]
                state.artifacts.st42_connection = binding

            row = custody.reserve(
                release,
                state.st42_result,
                binding,
                state.st42_output_owner,
                journal,
                second,
                started=started,
            )
            held = custody.slots(row, journal)

            def persist():
                state.artifacts.st42_checkpoint = {
                    key: row[key]
                    for key in (
                        "phase",
                        "target",
                        "native_ids",
                        "baseline",
                        "group",
                        "counts",
                        "completed",
                        "owner",
                    )
                }
                for slot in held:
                    private_files.write(journal.checked(slot), row)
                state.checkpoint()

            persist()

            def checkpoint(event):
                if event.source != binding or event.release != release:
                    raise ValueError("ST42 source or release changed")
                if event.event == "create-intent":
                    row.update(
                        baseline=custody.digest(asdict(event.baseline)),
                        target=asdict(event.baseline.target),
                        native_ids=list(event.baseline.native_ids),
                    )
                if event.group:
                    row["group"] = asdict(event.group)
                row["phase"] = event.event
                persist()

            def finish():
                row["counts"], row["completed"] = custody.terminal_dispatch(
                    state.results
                )
                persist()

            try:
                await run_released_volume_group(state, native, checkpoint)
            except BaseException as interrupted:
                try:
                    finish()
                except (KeyError, TypeError, ValueError, OSError) as bookkeeping:
                    interrupted.add_note(
                        f"ST42 terminal checkpoint was not recorded: {bookkeeping}"
                    )
                raise
            finish()


async def recover(path, document, config):
    from .runner import RunState

    saved_config = decode_saved_config(document["config"])
    release, second = custody.release_pair(saved_config)
    with custody.locked(*custody.pvids(release, second)) as journal:
        slot, row, _ = st42_history.matching(path, document, journal=journal)
        retained = row["connection"]
        pinned = st42_connection.pin_for_recovery(config, retained)
        if custody.storage_submitted(row):
            async with ReleasedClient(pinned, release, second) as native:
                st42_connection.negotiated_witness(native, config, retained=retained)
                async with st42_connection.served_inventory(config, retained) as client:
                    from functools import partial

                    call = partial(RunState(config=saved_config).call, client)
                    snapshot = await observe(call, release, native, second=second)
                st42_connection.negotiated_witness(native, config, retained=retained)
                if (
                    asdict(snapshot.target) != row["target"]
                    or custody.digest(asdict(snapshot)) != row["baseline"]
                    or list(snapshot.native_ids) != row["group"]["native_ids"]
                    or list(snapshot.native_ids) != row["native_ids"]
                    or resource_uuid_key(row["group"]["uuid"])
                    in snapshot.groups.values()
                ):
                    raise ValueError(
                        "ST42 independent disk and group inventories differ from the reserved baseline"
                    )
            disposition = "restored"
        else:
            disposition = "pre-write"
        st42_connection.pin_for_recovery(config, retained)
        outstanding = row["disposition"] == "outstanding"
        primary = slot == custody.current(release, journal)
        mirror = custody.lagging_mirror(row, outstanding, journal) if primary else None
        if row["disposition"] != disposition:
            if not outstanding or not primary:
                raise ValueError("ST42 completed receipt and recovery facts conflict")
            row = row | {"disposition": disposition}
            private_files.write(journal.checked(slot), row)
        if mirror is not None:
            private_files.write(journal.checked(mirror), row)
        return disposition
