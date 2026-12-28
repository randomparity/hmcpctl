"""Virtual-media scenarios (ST16-22, #1347).

ST16 finds the VIOS's one media repository, whoever created it, and creates one
only when the VIOS has none. ST18 uploads the configured ISO when it exists, and
ST19 round-trips a blank medium through create, mount, unmount and delete. Every
observation of a media or mapping operation is recorded through `record_verified`.

ST16 confirms the one intended VIOS and the test partition on the configured system
before anything is written (#2525).

The arm removes only media this run created: each name carries a per-run tag and
is stored in the run's artifacts before the call that creates it. It never
removes an adapter: any adapter or mapping a round trip leaves different from its
baseline is a manual-recovery row.

The release route, group `vmedia-core` (#2526), uses a repository that already exists and
never writes one, a boot order or a power state. Two integration groups run the rest (#2527):
`vmedia-repository` the lifecycle of a repository that the run creates, and `vmedia-boot` the
boot from the uploaded ISO. A repository is the run's only when its own create returned PASS.
"""

from __future__ import annotations

import re
import secrets
import shlex
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlparse

from fastmcp import Client

from hmcpctl._resource_uuid import is_uuid
from hmcpctl.client.client_storage import storage_mapping_id
from hmcpctl.documents.boot import join_boot_device_paths
from hmcpctl.xmlutil import leaf_text

from ..inventory import core_partition_uuid
from ..observation import Assertion, CallFailure, ExpectedOutcome
from ..results import entries, field, same_resource
from ..results import resource as get_resource
from . import storage
from .storage import configured_vg_uuid, resolve_configured_volume_group

_ALREADY_POWERED_OFF = ExpectedOutcome(
    operation="lpar.power_off",
    variant="pre-boot-power-off",
    reason="lp3 already powered off (expected)",
    error_codes=frozenset({"already", "not activated", "powered off", "not running"}),
)
_REPOSITORY_ALREADY_GONE = ExpectedOutcome(
    operation="media.delete_repository",
    variant="repository-removal",
    reason="repository already gone (expected on re-run)",
    error_codes=frozenset({"not found", "does not exist", "no repository", "no media"}),
)

if TYPE_CHECKING:
    from live_test.artifacts import LiveTestArtifacts
    from live_test.config import LiveTestConfig
    from live_test.runner import RunState


#: The arm's name in a release plan. No runner group has it (#2527).
GROUP = "vmedia"
#: The release route: ST16's discovery, the upload, the blank medium and their cleanup.
CORE_GROUP = "vmedia-core"
CORE_RESULT = "test-results-vmedia-core.json"
CORE_TASKS = (16, 18, 19, 22)
#: The repository lifecycle, on a VIOS that has no media repository.
REPOSITORY_GROUP = "vmedia-repository"
REPOSITORY_TASKS = (16, 17, 22)
#: The boot test and the mapping listings, on a VIOS that has one media repository.
BOOT_GROUP = "vmedia-boot"
BOOT_TASKS = (16, 20, 21, 22)

REPOSITORY_SCENARIO = "st16-repository-read"
UPLOAD_SCENARIO = "st18-iso-upload"
ROUND_TRIP_SCENARIO = "st19-optical-round-trip"
MAPPINGS_SCENARIO = "st21-mapping-inventory"
#: The HMC media-name pattern is ``[A-Za-z0-9_.]``, so the prefix has no hyphen.
BLANK_PREFIX = "hmcpctl_live_"
BLANK_SIZE_MIB = 1024
_READ_FAILED = Assertion("read-failed", False)
_NOT_ACTIVATED = "not activated"

_NOT_OWNED = (
    "the run did not create the repository; the repository lifecycle needs a VIOS "
    "with no media repository (gap)"
)
_REPOSITORY_EXISTS = (
    "a media repository already exists and a VIOS holds one; create and delete "
    "need a VIOS with no media repository (gap)"
)
_NO_REPOSITORY = "no media repository resolved in ST16"
_EARLIER_MEDIUM = (
    "a medium or boot order of an earlier invocation is still recorded; run the recovery "
    "check on that run's results file, keep a copy as the run's record, then run subtask 22 on "
    "the file (live_test_runner.py 22 --results-file <file>) and the recovery check again"
)
_UNCONFIRMED = "ST16 did not confirm the VIOS, the test partition and the repository"
_CLAIM_KEPT = (
    "the recorded claim on the repository could not be confirmed, so the repository is "
    "kept; run the recovery check on this results file"
)
#: A run without a file of its own restores one of the two named files.
_MOVE_ASIDE = (
    "move aside this run's results file, test-results-vmedia.json and "
    "test-results-round2.json"
)
_TARGET_ROW = "vmedia targets"
_PARTITION = "test partition"


class _Refused(Exception):
    """A target could not be confirmed, so nothing may be written to it."""


class RecordedTargetConflict(Exception):
    """A restored record names something left on a target other than the one found.

    Raised before anything is changed. The runner then writes no results file, so the
    earlier file stays the record of what is left.
    """


def _owns_repository(state: RunState) -> bool:
    """Whether this run created the media repository in the configured volume group."""
    vg = configured_vg_uuid(state)
    return (
        state.artifacts.vmedia_repo_created
        and state.artifacts.vmedia_repo_pending is None
        and vg is not None
        and same_resource(state.artifacts.vmedia_vg_uuid, vg)
    )


def _pending_note(state: RunState, why: str) -> str:
    """What to do about a repository that may be the run's; never how to delete it."""
    artifacts = state.artifacts
    group = artifacts.vmedia_repo_pending or "<each volume group of the VIOS>"
    return (
        f"MANUAL RECOVERY REQUIRED: {why}. A repository in volume group "
        f"{group} may be the run's, and subtask 22 does not delete "
        "it. Find out who made it. If a run of this arm did, delete its media and then the "
        "repository by hand (storage delete-media, storage delete-media-repo). After subtask "
        f"22 and the last recovery check, {_MOVE_ASIDE}. List its media first "
        f"(hmcpctl storage list-optical-media {shlex.quote(str(artifacts.vios_uuid))} --vg "
        f"{shlex.quote(group)} --system "
        f"{shlex.quote(state.config.system_name)})"
    )


#: What an ST16 from before #2527 wrote when it dropped the claim of an earlier file: a row
#: of its own, or in some versions only this note on the create that it skipped.
_DROPPED_CLAIM_ROW = "hmc_get_media_repository (restored ownership)"
_DROPPED_CLAIM_NOTE = "a repository read failed"


def _older_repository_state(rows: list[tuple[Any, str, dict[str, Any]]]) -> str:
    """What the rows of an older file show: none, made, gone or unclear.

    A create also passes when the repository was already there, so it proves nothing after
    an unclear step, or in the first arm, which read nothing before it (#967).
    """
    state, read = "none", False
    for subtask, tool, row in rows:
        passed, note = row.get("status") == "PASS", row.get("note")
        gone = passed or note == _REPOSITORY_ALREADY_GONE.reason
        if tool == "hmc_get_media_repository":
            read = read or (passed and subtask == 16)
            if row["tool"] == _DROPPED_CLAIM_ROW:
                state = "unclear"
        elif note == _DROPPED_CLAIM_NOTE:
            state = "unclear"
        elif tool == "hmc_delete_media_repository" and gone:
            state = "gone"
        elif row.get("status") == "SKIP":
            continue
        elif tool == "hmc_create_media_repository" and passed:
            proven = state in ("made", "gone") or (state == "none" and read)
            state = "made" if proven else "unclear"
        elif tool in ("hmc_create_media_repository", "hmc_delete_media_repository"):
            state = "unclear"
    return state


def older_repository(artifacts: dict[str, Any], results: Any) -> tuple[str, str | None]:
    """What a file from before #2527 shows of its repository, and the group to read.

    Such a file has no pending record, so its rows must prove its claim: only `made` does.
    An empty group is one that the file does not name; None is a file with nothing to read.
    """
    created = artifacts.get("vmedia_repo_created")
    configured = artifacts.get("vg_uuid")
    claimed = artifacts.get("vmedia_vg_uuid") or configured
    rows = [
        (row.get("subtask"), str(row.get("tool", "")).split(" ", 1)[0], row)
        for row in (results if isinstance(results, list) else [])
        if isinstance(row, dict) and row.get("subtask") in REPOSITORY_TASKS
    ]
    state = _older_repository_state(rows)
    # Those runs changed a repository only in the configured group.
    used = configured or claimed
    if state == "made" and not (created and used == claimed):
        state = "unclear"
    if state != "none":
        return state, used or ""
    # ST16 always left a create row, and recorded the group before it sent the call.
    ran = [tool for subtask, tool, _ in rows if subtask == 16]
    interrupted = claimed and ran and "hmc_create_media_repository" not in ran
    return ("unclear", claimed or "") if created or interrupted else ("none", None)


def restored_claim(artifacts: dict[str, Any], results: Any) -> dict[str, Any]:
    """The claim that a run takes from an older file: never its own, at most pending."""
    state, group = older_repository(artifacts, results)
    if state == "gone" and not artifacts.get("vmedia_repo_created"):
        # That run removed what it made, so a repository there now is not its concern.
        group = None
    return {"vmedia_repo_created": False, "vmedia_repo_pending": group}


def incomplete(group: str | None, rows: list[dict[str, Any]]) -> bool:
    """Whether a run of one of this arm's groups left out a step the group is for."""
    if group in (CORE_GROUP, REPOSITORY_GROUP):
        return any(row["status"] == "SKIP" for row in rows)
    return group == BOOT_GROUP and not any(
        row["tool"] == "hmc_power_on_lpar" and row["status"] == "PASS" for row in rows
    )


def _run_tag() -> str:
    return secrets.token_hex(4)


def iso_media_name(config: LiveTestConfig) -> str:
    """The configured ISO name with a per-run tag before its suffix."""
    name = PurePosixPath(config.iso_media_name)
    return f"{name.stem}_{_run_tag()}{name.suffix}"


def _protected_reason(config: LiveTestConfig) -> str:
    return (
        f"the test partition {config.lp3_name!r} is protected by operator config "
        "(LIVE_TEST_PROTECTED_LPAR_NAMES); the blank-medium round trip and the boot "
        "need an unprotected test partition (gap)"
    )


def _no_iso_reason(config: LiveTestConfig) -> str:
    return (
        f"no ISO at LIVE_TEST_ISO_PATH ({config.iso_path}); the arm never fetches "
        "media (gap)"
    )


def core_refusal(config: LiveTestConfig) -> str | None:
    """Why the configuration cannot run the release route, or None."""
    if not Path(config.iso_path).is_file():
        return _no_iso_reason(config)
    if config.lp3_name in config.protected_lpar_names:
        return _protected_reason(config)
    return None


def is_run_media_name(name: object, iso_media_name: str) -> bool:
    """Whether *name* has the shape only this arm gives the media it creates.

    A restored document can name a medium the arm did not create: the arm before
    #1347 recorded the first listed medium as its ISO. Only a tagged name is
    ever unmounted or deleted.
    """
    if not isinstance(name, str):
        return False
    iso = PurePosixPath(iso_media_name)
    return bool(
        re.fullmatch(rf"{re.escape(BLANK_PREFIX)}[0-9a-f]{{8}}", name)
        or (
            iso.stem
            and re.fullmatch(
                rf"{re.escape(iso.stem)}_[0-9a-f]{{8}}{re.escape(iso.suffix)}", name
            )
        )
    )


def run_media_names(state: RunState) -> set[str]:
    """The media this run created and may remove."""
    artifacts = state.artifacts
    return {
        name
        for name in (
            artifacts.vmedia_blank_name,
            artifacts.vmedia_iso_name,
            *artifacts.vmedia_change_names,
        )
        if name is not None and is_run_media_name(name, state.config.iso_media_name)
    }


def repository_fields(data: object) -> tuple[str | None, Decimal | None]:
    """The repository's name and size in GiB from a ``hmc_get_media_repository`` entry."""
    group = get_resource(data) if isinstance(data, Mapping) else {}
    repositories = group.get("MediaRepositories")
    repository = (
        repositories.get("VirtualMediaRepository")
        if isinstance(repositories, Mapping)
        else None
    )
    if not isinstance(repository, Mapping):
        return None, None
    name = repository.get("RepositoryName")
    try:
        size = Decimal(str(repository.get("RepositorySize")))
    except InvalidOperation:
        size = None
    return (name if isinstance(name, str) and name else None), (
        size if size is not None and size.is_finite() else None
    )


def media_sizes(data: object) -> dict[str, Any] | None:
    """``hmc_list_optical_media`` as name to size in MiB; None when an entry has no name."""
    if not isinstance(data, list):
        return None
    sizes: dict[str, Any] = {}
    for entry in data:
        name = entry.get("name") if isinstance(entry, Mapping) else None
        if not isinstance(name, str) or not name:
            return None
        sizes[name] = entry.get("size_mib")
    return sizes


def _mapping_identity(mapping: object) -> tuple[str, str] | None:
    """Read the LPAR and media name that address one optical mapping.

    ``hmc_unmount_optical_media`` resolves a mapping from the pair, so an entry
    missing either half cannot be unmounted and is skipped rather than guessed at.
    """
    if not isinstance(mapping, dict):
        return None
    storage = mapping.get("Storage")
    optical = storage.get("VirtualOpticalMedia") if isinstance(storage, dict) else None
    media_name = (
        leaf_text(optical.get("MediaName")) if isinstance(optical, dict) else None
    )
    partition = mapping.get("AssociatedLogicalPartition")
    href = partition.get("href") if isinstance(partition, dict) else None
    lpar = urlparse(href).path.rsplit("/", 1)[-1] if isinstance(href, str) else None
    if not isinstance(media_name, str) or not media_name or not lpar:
        return None
    return lpar, media_name


async def _vios_listing(
    client: Client, state: RunState, subtask: int
) -> tuple[str, object]:
    st, data = await state.call(
        client, "hmc_list_vios", system_name_or_uuid=state.config.system_name
    )
    state.record(subtask, "hmc_list_vios", st, data)
    return st, data


def _vios_entries(st: str, data: object) -> list[Mapping[str, object]]:
    """The entries of a VIOS listing; raises when the listing is not whole."""
    raw = field(data, "entries") if isinstance(data, Mapping) else data
    listed = entries(data)
    if (
        st != "PASS"
        or not isinstance(raw, list)
        or len(listed) != len(raw)
        or field(data, "unreadable_systems")
    ):
        raise _Refused("the system's VIOS listing could not be read")
    return listed


def _entry_uuid(entry: Mapping[str, object]) -> str | None:
    uuid = entry.get("UUID") or entry.get("uuid")
    return uuid if isinstance(uuid, str) and is_uuid(uuid) else None


async def _intended_vios(
    client: Client, state: RunState, listing: tuple[str, object], subtask: int | None
) -> tuple[str, int]:
    """The one VIOS to use: the only one listed, or the only one with the group.

    ST0 retains the storage routes' selection reads in the private baseline.
    """
    from live_test.arms.storage_lifecycle import ROUTES

    system, group = state.config.system_name, state.config.vdisk_volume_group_name
    listed: list[tuple[str, int]] = []
    for entry in _vios_entries(*listing):
        uuid = _entry_uuid(entry)
        number = str(get_resource(entry).get("PartitionID"))
        if uuid is None or not re.fullmatch("[1-9][0-9]*", number):
            raise _Refused("a listed VIOS has no usable UUID or partition ID")
        listed.append((uuid, int(number)))
    if not listed:
        raise _Refused("the system lists no VIOS")
    if len(listed) == 1:
        return listed[0]
    holders = []
    for uuid, number in listed:
        st, data = await state.call(
            client,
            "hmc_list_volume_groups",
            vios_name_or_uuid=uuid,
            system_name_or_uuid=system,
        )
        if subtask is not None:
            state.record(subtask, f"hmc_list_volume_groups (VIOS {number})", st, data)
        names = [
            entry.get("name") or get_resource(entry).get("GroupName")
            for entry in entries(data)
        ]
        if (
            st != "PASS"
            or not isinstance(data, list)
            or len(names) != len(data)
            or not all(isinstance(name, str) for name in names)
        ):
            raise _Refused(f"the volume groups of VIOS {number} could not be read")
        if subtask is None and state.group in ROUTES:
            state.artifacts.lp3_baseline["storage_groups"].append(
                {"vios": uuid, "number": number, "groups": data}
            )
        if group in names:
            holders.append((uuid, number))
    if len(holders) != 1:
        raise _Refused(
            f"{len(holders)} of the system's {len(listed)} VIOSs list volume group "
            f"{group!r}, and exactly one must. Set LIVE_TEST_VDISK_VOLUME_GROUP_NAME to "
            "a group that only the intended VIOS has"
        )
    return holders[0]


def _by_hand(what: str, recorded: str | None) -> str:
    """The check that recovery cannot do: it looks the test partition up by its name."""
    if what != _PARTITION or not recorded:
        return ""
    return (
        " Recovery looks the partition up by its name. When that name now belongs to "
        f"another one, check the {what} with UUID {recorded} by hand, whatever recovery "
        "reports: its state, its pending boot order and its media."
    )


def _require_recorded(
    state: RunState, recorded: str | None, found: str, what: str
) -> None:
    """Refuse a *what* other than the one an earlier step or a saved file recorded.

    A record that names media or a boot order but not where they are is refused too.
    """
    media = sorted(run_media_names(state))
    left = media or state.artifacts.vmedia_orig_boot_order
    if not (recorded or left) or same_resource(recorded, found):
        return
    advice = "When it is clean,"
    if not state.artifacts.vios_uuid:
        advice = (
            f"Without a recorded VIOS it always exits 2, so look for {', '.join(media) or 'media of the run'} on "
            "every VIOS by hand. When nothing is left,"
        )
    raise _Refused(
        f"this run or the saved results it restored recorded {what} "
        f"{recorded or '(missing)'}, but the configured one is {found}. Run "
        "scripts/live_test_recovery.py on the earlier run's file or its copy."
        f"{_by_hand(what, recorded)} {advice} {_MOVE_ASIDE}, then rerun"
    )


def _keep_what_is_left(
    left: list[str], recorded: str | None, found: str | None, what: str, why: str
) -> None:
    """Stop when a restored record names something left on another target than *found*."""
    if left and not same_resource(recorded, found):
        raise RecordedTargetConflict(
            f"the restored results name something left on {what} {recorded or '(missing)'}: "
            f"{', '.join(left)}. This run found {found or 'none'}{why}. Nothing was changed "
            "and no results were written. If a read failed, rerun. Otherwise run "
            "scripts/live_test_recovery.py on the file of the run that made it. A file that "
            "only copied the record proves nothing when it is CLEAN: recovery looks only for "
            "what the subtasks of that file make. Check by hand when the first file is gone, "
            f"or for a missing VIOS or a scratch volume group.{_by_hand(what, recorded)} "
            "When nothing is left, move aside each file that names it, also "
            "test-results-vmedia.json and test-results-round2.json, then rerun"
        )


async def record_vios(
    client: Client, state: RunState, status: str, data: object
) -> str | None:
    """Record the VIOS that the listing in *data* selects, or none; return why none."""
    artifacts = state.artifacts
    uuid = number = why = None
    try:
        uuid, number = await _intended_vios(client, state, (status, data), None)
    except _Refused as refusal:
        why = f"no VIOS is recorded: {refusal}"
    left = [f"medium {name}" for name in sorted(run_media_names(state))]
    if artifacts.vmedia_repo_created or artifacts.vmedia_repo_pending is not None:
        left.append("a media repository")
    if artifacts.storage_disk_name:
        left.append(f"disk {artifacts.storage_disk_name}")
    if artifacts.storage_volume_group_name:
        left.append(f"scratch volume group {artifacts.storage_volume_group_name}")
    _keep_what_is_left(
        left, artifacts.vios_uuid, uuid, "VIOS", f" ({why})" if why else ""
    )
    if not same_resource(artifacts.vios_uuid, uuid):
        # A volume group's UUID belongs to the VIOS that it was read on.
        artifacts.vg_uuid = artifacts.vdisk_vg_name = artifacts.vmedia_vg_uuid = None
    artifacts.vios_uuid, artifacts.vios_partition_id = uuid, number
    return why


def record_partition(state: RunState, found: str | None) -> None:
    """Record the test partition read on the configured system, or none."""
    artifacts = state.artifacts
    left = ["a saved boot order"] if artifacts.vmedia_orig_boot_order else []
    if artifacts.vmedia_powered_on:
        left.append("a power-on that was not undone")
    _keep_what_is_left(left, artifacts.lp3_uuid, found, _PARTITION, "")
    artifacts.lp3_uuid = found


async def _confirm_partition(client: Client, state: RunState, subtask: int) -> None:
    """Read the test partition on the configured system and record its UUID."""
    config = state.config
    st, data = await state.call(
        client,
        "hmc_get_lpar",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
    )
    state.record(subtask, "hmc_get_lpar (lp3 uuid)", st, data)
    found = core_partition_uuid(data, config.lp3_name) if st == "PASS" else None
    if found is None:
        raise _Refused(
            f"the test partition {config.lp3_name!r} could not be read on the system"
        )
    _require_recorded(state, state.artifacts.lp3_uuid, found, _PARTITION)
    state.artifacts.lp3_uuid = found


async def _confirm_targets(client: Client, state: RunState, subtask: int) -> None:
    """Confirm the VIOS and the test partition, whatever a saved file recorded."""
    listing = await _vios_listing(client, state, subtask)
    vios, number = await _intended_vios(client, state, listing, subtask)
    _require_recorded(state, state.artifacts.vios_uuid, vios, "VIOS")
    await _confirm_partition(client, state, subtask)
    state.artifacts.vios_uuid, state.artifacts.vios_partition_id = vios, number


async def _not_ready(client: Client, state: RunState, subtask: int) -> str | None:
    """Why *subtask* may not write, or None once its targets are confirmed."""
    artifacts = state.artifacts
    if state.vmedia_targets_confirmed is False:
        return _UNCONFIRMED
    if not artifacts.vios_uuid or not artifacts.vmedia_vg_uuid:
        return _NO_REPOSITORY
    if state.vmedia_targets_confirmed:
        return None
    # ST16 did not run in this process, so these came from a saved file.
    try:
        await _confirm_targets(client, state, subtask)
    except _Refused as refusal:
        return str(refusal)
    st, data = await state.call(
        client,
        "hmc_get_media_repository",
        vios_name_or_uuid=artifacts.vios_uuid,
        vg_uuid=artifacts.vmedia_vg_uuid,
        system_name_or_uuid=state.config.system_name,
    )
    if st != "PASS" or not data:
        return "the recorded media repository could not be read"
    state.vmedia_targets_confirmed = True
    return None


async def _repository_holders(
    client: Client, state: RunState, groups: list[Mapping[str, object]]
) -> list[tuple[str, object]] | None:
    """Every listed volume group holding a repository; None when a read failed."""
    holders: list[tuple[str, object]] = []
    for group in groups:
        uuid, name = group.get("uuid"), group.get("name")
        if not isinstance(uuid, str) or not uuid:
            continue
        st, data = await state.call(
            client,
            "hmc_get_media_repository",
            vios_name_or_uuid=state.artifacts.vios_uuid,
            vg_uuid=uuid,
        )
        if st != "PASS":
            state.record_verified(
                16,
                f"hmc_get_media_repository ({name})",
                operation="media.get_repository",
                scenario=REPOSITORY_SCENARIO,
                assertions=[_READ_FAILED],
                cleanup="not-required",
                data=data,
            )
            return None
        if data:
            holders.append((uuid, data))
        else:
            state.record(16, f"hmc_get_media_repository ({name}, none)", st, data)
    return holders


def doubtful_group(artifacts: LiveTestArtifacts) -> str | None:
    """The group whose repository a restored record leaves in doubt; "" when unnamed.

    A claim beside a pending mark is contradictory, so neither group is trusted.
    """
    if not artifacts.vmedia_repo_created:
        return artifacts.vmedia_repo_pending
    if artifacts.vmedia_repo_pending is not None:
        return ""
    return (artifacts.vmedia_vg_uuid or "").strip()


def _settle_restored_claim(state: RunState, holders: list[tuple[str, object]]) -> None:
    """Turn what a restored file claims into a pending mark, or drop it.

    A repository found before this run's own create is never the run's. The mark stays on
    the group that the file named, and only while that group holds a repository.
    """
    artifacts = state.artifacts
    recorded = doubtful_group(artifacts)
    if recorded == "":
        # An older file could name no group, and a contradictory one names two.
        recorded = holders[0][0] if holders else None
    held = any(same_resource(recorded, uuid) for uuid, _ in holders)
    artifacts.vmedia_repo_created = False
    artifacts.vmedia_repo_pending = recorded if held else None
    if held:
        state.record(
            16,
            "hmc_get_media_repository (restored ownership)",
            "FAIL",
            None,
            _pending_note(
                state,
                "a restored document recorded the repository as an earlier run's; it is "
                "no longer treated as owned",
            ),
        )


def _record_repository_read(state: RunState, data: object) -> None:
    name, size = repository_fields(data)
    state.record_verified(
        16,
        "hmc_get_media_repository",
        operation="media.get_repository",
        scenario=REPOSITORY_SCENARIO,
        assertions=[
            Assertion("repository-named", name is not None),
            Assertion("repository-size-positive", size is not None and size > 0),
        ],
        cleanup="not-required",
        data=data,
    )


async def _create_repository(
    client: Client, state: RunState, subtask: int, row: str, vg: str, size_mib: int
) -> bool:
    """Create the repository. Only a PASS claims it; any other end leaves it pending."""
    artifacts = state.artifacts
    artifacts.vmedia_repo_created, artifacts.vmedia_repo_pending = False, vg
    st, data = await state.call(
        client,
        "hmc_create_media_repository",
        vios_name_or_uuid=artifacts.vios_uuid,
        vg_uuid=vg,
        size_mib=size_mib,
    )
    if st != "PASS":
        note = _pending_note(state, "the create did not return success")
        state.record(subtask, row, st, data, note)
        return False
    artifacts.vmedia_repo_created, artifacts.vmedia_repo_pending = True, None
    artifacts.vmedia_vg_uuid = vg
    state.vmedia_created_here = True
    state.record(subtask, row, st, data)
    return True


async def _repository_reads(
    client: Client, state: RunState, subtask: int, row: str, vg: str, *, present: bool
) -> bool | None:
    """Whether a read of *vg* shows the repository *present*, or gone; None if it failed."""
    st, data = await state.call(
        client,
        "hmc_get_media_repository",
        vios_name_or_uuid=state.artifacts.vios_uuid,
        vg_uuid=vg,
    )
    if st != "PASS":
        # Only a delete leaves the mark set before a read that expects no repository.
        after_delete = not present and state.artifacts.vmedia_repo_pending is not None
        why = "the read after the delete failed"
        state.record(
            subtask, row, st, data, _pending_note(state, why) if after_delete else ""
        )
        return None
    if bool(data) is present:
        state.record(subtask, row, st, data)
        return True
    found = "still has a" if data else "has no"
    state.record(subtask, row, "FAIL", data, f"the volume group {found} repository")
    return False


async def _create_vmedia_repository(
    client: Client, state: RunState, data: object, repo_size_mib: int
) -> str | None:
    """Create the repository in the configured group, which must have the space.

    Returns the group once the repository was created and reads back. The create passes
    without a write when a repository of this size exists, so one wrong discovery read
    could claim another's. A read of its own right before the create must show none too.
    """
    dependents = ("hmc_create_media_repository", "hmc_get_media_repository")
    group = resolve_configured_volume_group(state, 16, data, dependents)
    if group is None:
        return None
    free_mib = group.free_space_mib
    print(f"  VG UUID: {group.uuid}  free space: {free_mib} MiB")
    if free_mib is not None and free_mib < repo_size_mib:
        for name in dependents:
            state.skip(
                16,
                name,
                f"insufficient free space: {free_mib} MiB < {repo_size_mib} MiB",
            )
        return None
    create, before = dependents[0], "hmc_get_media_repository (before create)"
    if not await _repository_reads(
        client, state, 16, before, group.uuid, present=False
    ):
        state.skip(
            16, create, "the read before the create did not show the group empty"
        )
        return None
    created = await _create_repository(
        client, state, 16, create, group.uuid, repo_size_mib
    )
    row = "hmc_get_media_repository (post-create)"
    reads = await _repository_reads(client, state, 16, row, group.uuid, present=True)
    return group.uuid if created and reads else None


async def _find_repository(client: Client, state: RunState) -> None:
    """ST16 of the release route and the boot group: confirm one repository by reading."""
    print("\n=== ST16: Media Repository Discovery (read only) ===")
    artifacts = state.artifacts
    state.vmedia_targets_confirmed = False
    try:
        if reason := core_refusal(state.config):
            raise _Refused(reason)
        await _confirm_targets(client, state, 16)
        groups, _ = await _volume_groups(client, state)
        if groups is None:
            raise _Refused("the VIOS's volume groups could not be read")
        holders = await _repository_holders(client, state, groups)
        if holders is None:
            raise _Refused("a volume group's media repository could not be read")
        _settle_restored_claim(state, holders)
        if len(holders) != 1:
            raise _Refused(
                f"{len(holders)} volume groups of the VIOS hold a media repository, and "
                "exactly one must. This route never creates one"
            )
        uuid, repository = holders[0]
        _record_repository_read(state, repository)
        name, size = repository_fields(repository)
        if name is None or size is None or size <= 0:
            raise _Refused("the media repository has no usable name and size")
    except _Refused as refusal:
        state.record(16, _TARGET_ROW, "FAIL", None, f"{refusal}. ST16 wrote nothing")
        return
    artifacts.vmedia_vg_uuid = uuid
    state.vmedia_targets_confirmed = True


async def vmedia_bootstrap_and_create_repo(client: Client, state: RunState) -> None:
    if state.group in (CORE_GROUP, BOOT_GROUP):
        return await _find_repository(client, state)
    print("\n=== ST16: Media Repository Discovery (create only when absent) ===")
    artifacts = state.artifacts
    state.vmedia_targets_confirmed = False
    try:
        await _confirm_targets(client, state, 16)
    except _Refused as refusal:
        state.record(16, _TARGET_ROW, "FAIL", None, f"{refusal}. ST16 wrote nothing")
        for name in (
            "hmc_list_volume_groups",
            "hmc_create_media_repository",
            "hmc_get_media_repository",
        ):
            state.skip(16, name, "the media targets are not confirmed")
        return
    # Re-derived every run, because a restored document's group may no longer hold it. The
    # recorded one stays until then: ST22 and recovery need it for what is still on record.
    found = await _find_or_create_repository(client, state)
    state.vmedia_targets_confirmed = found is not None
    if found or not (artifacts.vmedia_repo_created or run_media_names(state)):
        artifacts.vmedia_vg_uuid = found


async def _volume_groups(
    client: Client, state: RunState
) -> tuple[list[Mapping[str, object]] | None, object]:
    """The VIOS's volume groups, None when the listing is incomplete, and the raw reply."""
    st, data = await state.call(
        client, "hmc_list_volume_groups", vios_name_or_uuid=state.artifacts.vios_uuid
    )
    state.record(16, "hmc_list_volume_groups", st, data)
    groups = entries(data)
    if (
        st != "PASS"
        or not isinstance(data, list)
        or len(groups) != len(data)
        or not all(group.get("uuid") for group in groups)
    ):
        return None, data
    return groups, data


async def _find_or_create_repository(client: Client, state: RunState) -> str | None:
    """The one volume group whose repository this step read, or None."""
    groups, data = await _volume_groups(client, state)
    if groups is None:
        for name in ("hmc_create_media_repository", "hmc_get_media_repository"):
            state.skip(16, name, "volume group listing failed or is incomplete")
        return None
    holders = await _repository_holders(client, state, groups)
    if holders is None:
        state.skip(16, "hmc_create_media_repository", "a repository read failed")
        return None
    _settle_restored_claim(state, holders)
    if len(holders) > 1:
        for name in ("hmc_create_media_repository", "hmc_get_media_repository"):
            state.skip(16, name, f"{len(holders)} groups report a repository")
        return None
    if holders:
        uuid, repository = holders[0]
        _record_repository_read(state, repository)
        state.skip(16, "hmc_create_media_repository", _REPOSITORY_EXISTS)
        return uuid
    return await _create_vmedia_repository(
        client, state, data, state.config.vmedia_repository_size_mib
    )


# ---------------------------------------------------------------------------
# ST17 — Short Repository Lifecycle (no ISO)
# ---------------------------------------------------------------------------


_ST17_ROWS = (
    "hmc_delete_media_repository (main)",
    "hmc_create_media_repository (small)",
    "hmc_get_media_repository (small)",
    "hmc_list_optical_media (empty)",
    "hmc_delete_media_repository (small)",
    "hmc_get_media_repository (confirm gone)",
    "hmc_create_media_repository (restore main)",
)
(
    _DELETE_MAIN,
    _CREATE_SMALL,
    _READ_SMALL,
    _LIST_SMALL,
    _DELETE_SMALL,
    _READ_GONE,
    _RESTORE,
) = _ST17_ROWS
#: Only after a first delete that did not pass, so a run without one has no such row.
_READ_MAIN = "hmc_get_media_repository (main)"


def _before_delete(state: RunState, vg: str) -> None:
    """Leave the repository pending, also on disk, until the end of its delete is known.

    A run that stops before that cannot tell whether a repository found later is its own.
    """
    state.artifacts.vmedia_repo_created = False
    state.artifacts.vmedia_repo_pending = vg
    if state.checkpoint is not None:
        state.checkpoint()


def _after_delete(state: RunState, *, gone: bool | None) -> None:
    """Settle the claim when the end of the delete is known; None leaves the mark."""
    if gone is not None:
        state.artifacts.vmedia_repo_created = not gone
        state.artifacts.vmedia_repo_pending = None


async def _cycle_repository(client: Client, state: RunState, vg: str) -> str | None:
    """Replace the run's repository with a small one and back; why it stopped, or None."""
    config, artifacts = state.config, state.artifacts
    vios = artifacts.vios_uuid
    _before_delete(state, vg)
    st, data = await state.call(
        client, "hmc_delete_media_repository", vios_name_or_uuid=vios, vg_uuid=vg
    )
    state.record(17, _DELETE_MAIN, st, data)
    if st != "PASS":
        gone = await _repository_reads(client, state, 17, _READ_MAIN, vg, present=False)
        _after_delete(state, gone=gone)
        return "the main repository was not deleted"
    _after_delete(state, gone=True)
    size = config.vmedia_short_repository_size_mib
    if not await _create_repository(client, state, 17, _CREATE_SMALL, vg, size):
        return "the small repository was not created"
    await _repository_reads(client, state, 17, _READ_SMALL, vg, present=True)
    st, data = await state.call(
        client, "hmc_list_optical_media", vios_name_or_uuid=vios, vg_uuid=vg
    )
    state.record(17, _LIST_SMALL, st, data)
    _before_delete(state, vg)
    st, data = await state.call(
        client, "hmc_delete_media_repository", vios_name_or_uuid=vios, vg_uuid=vg
    )
    state.record(17, _DELETE_SMALL, st, data)
    gone = await _repository_reads(client, state, 17, _READ_GONE, vg, present=False)
    _after_delete(state, gone=gone)
    if st != "PASS":
        return "the small repository was not deleted"
    if not gone:
        return "the small repository may still be there"
    size = config.vmedia_repository_size_mib
    if not await _create_repository(client, state, 17, _RESTORE, vg, size):
        return "the main repository was not restored"
    return None


async def vmedia_short_repo_lifecycle(client: Client, state: RunState) -> None:
    print("\n=== ST17: Short Repository Lifecycle (no ISO) ===")
    first = len(state.results)
    stopped = (
        await _not_ready(client, state, 17) if _owns_repository(state) else _NOT_OWNED
    )
    if stopped is None:
        vg = cast(str, configured_vg_uuid(state))
        stopped = await _cycle_repository(client, state, vg)
        if not state.artifacts.vmedia_repo_created:
            state.artifacts.vmedia_vg_uuid = None  # ST18 to ST20 have no repository.
    reached = {row["tool"] for row in state.results[first:]}
    for name in _ST17_ROWS:
        if stopped and name not in reached:
            state.skip(17, name, stopped)


# ---------------------------------------------------------------------------
# ST18 — ISO Upload via HTTP
# ---------------------------------------------------------------------------


async def _list_media(
    client: Client, state: RunState, subtask: int, label: str
) -> dict[str, Any] | None:
    """List the repository's media, recording the row; None when unreadable."""
    st, data = await state.call(
        client,
        "hmc_list_optical_media",
        vios_name_or_uuid=state.artifacts.vios_uuid,
        vg_uuid=state.artifacts.vmedia_vg_uuid,
    )
    state.record(subtask, f"hmc_list_optical_media ({label})", st, data)
    return media_sizes(data) if st == "PASS" else None


def _start_iso_server(state: RunState, subtask: int) -> str | None:
    """Serve the ISO for this invocation; the failure text when it cannot bind."""
    config = state.config
    try:
        state.iso_http_server.start(config)
    except (OSError, ValueError) as exc:
        state.record(
            subtask,
            "iso_http_server",
            "FAIL",
            str(exc),
            f"HTTP server could not bind to port {config.iso_http_port}",
        )
        return f"no HTTP server on port {config.iso_http_port}"
    return None


async def _upload_iso(
    client: Client, state: RunState, subtask: int, label: str, name: str
) -> tuple[str, Any]:
    """Upload the configured ISO as *name*, tracked as run-owned before the call."""
    state.artifacts.vmedia_iso_name = name
    print(f"  ⏳ Uploading ISO via HTTP ({state.config.iso_url}) — may take minutes…")
    st, data = await state.call(
        client,
        "hmc_upload_iso",
        vios_name_or_uuid=state.artifacts.vios_uuid,
        vg_uuid=state.artifacts.vmedia_vg_uuid,
        media_name=name,
        iso_source=state.config.iso_url,
    )
    state.record(subtask, f"hmc_upload_iso ({label})", st, data)
    if _name_taken(st, data, name):
        # Another writer made this medium after the listing; it is not the run's.
        _forget_run_media(state, name)
    return st, data


async def _delete_run_media(
    client: Client, state: RunState, subtask: int, name: str
) -> bool:
    """Delete one run-owned medium; True when a listing then shows it absent."""
    st, data = await state.call(
        client,
        "hmc_delete_optical_media",
        vios_name_or_uuid=state.artifacts.vios_uuid,
        vg_uuid=state.artifacts.vmedia_vg_uuid,
        media_name=name,
        system_name_or_uuid=state.config.system_name,
    )
    state.record(subtask, f"hmc_delete_optical_media ({name})", st, data)
    listed = await _list_media(client, state, subtask, f"after deleting {name}")
    absent = listed is not None and name not in listed
    if absent:
        _forget_run_media(state, name)
    return absent


async def _check_iso_collision(client: Client, state: RunState, name: str) -> bool:
    tool = "hmc_upload_iso (same-name reupload)"
    status, data = await state.call(
        client,
        "hmc_upload_iso",
        vios_name_or_uuid=state.artifacts.vios_uuid,
        vg_uuid=state.artifacts.vmedia_vg_uuid,
        media_name=name,
        iso_source=state.config.iso_url,
    )
    if status == "PASS":
        state.record(
            18, tool, "FAIL", data, "Upload accepted a name already in the repository"
        )
        return False
    refused = _name_taken(status, data, name)
    after = await _list_media(client, state, 18, "after the collision")
    held = refused and after is not None and name in after
    state.record(18, tool, "PASS" if held else "FAIL", data)
    return held


def _name_taken(status: str, data: object, name: str) -> bool:
    """Whether the product itself refused an upload because *name* exists."""
    return (
        status == "FAIL"
        and isinstance(data, CallFailure)
        and data.exception_type == "ToolError"
        and not data.denied
        and data.http_status is None
        and data.message
        == (
            "ToolError: Error calling tool 'hmc_upload_iso': "
            f"Media name '{name}' already exists in repository. "
            "Use a different name or delete the existing media first."
        )
    )


async def vmedia_upload_iso(client: Client, state: RunState) -> None:
    print("\n=== ST18: ISO Upload via HTTP ===")
    config = state.config
    label = "hmc_upload_iso (round trip)"
    if not Path(config.iso_path).is_file():
        state.skip(18, label, _no_iso_reason(config))
        return
    if state.artifacts.vmedia_iso_name in run_media_names(state):
        state.skip(18, label, _EARLIER_MEDIUM)
        return
    reason = await _not_ready(client, state, 18)
    if reason:
        state.skip(18, label, reason)
        return
    before = await _list_media(client, state, 18, "pre-upload")
    if before is None:
        state.record_verified(
            18,
            "hmc_list_optical_media",
            operation="media.list",
            scenario=UPLOAD_SCENARIO,
            assertions=[_READ_FAILED],
            cleanup="not-required",
            data=None,
        )
        return
    name = iso_media_name(config)
    if name in before:
        state.skip(18, label, f"{name} is already in the repository; never touched")
        return
    problem = _start_iso_server(state, 18)
    if problem:
        state.skip(18, label, problem)
        return

    uploaded, _ = await _upload_iso(client, state, 18, "http", name)
    if state.artifacts.vmedia_iso_name != name:
        state.skip(18, label, f"{name} appeared during the upload; never touched")
        return
    after = await _list_media(client, state, 18, "post-upload")
    listed = after is not None and name in after
    state.record_verified(
        18,
        "hmc_list_optical_media",
        operation="media.list",
        scenario=UPLOAD_SCENARIO,
        assertions=[Assertion("uploaded-media-listed", listed)],
        cleanup="not-required",
        data=after,
    )
    refused = await _check_iso_collision(client, state, name) if listed else False
    # Whatever the upload returned, a listed run-owned ISO is removed here.
    removed = await _delete_run_media(client, state, 18, name) if listed else True
    if not listed and after is not None:
        _forget_run_media(state, name)
        if uploaded != "PASS":
            # It may still appear. ST22 and recovery read this list, and unlike
            # `vmedia_iso_name` it leaves ST20 free to upload its own medium.
            state.artifacts.vmedia_change_names.append(name)
            removed = False
    if after is None or not removed:
        removed = False
        state.record(
            18,
            "hmc_upload_iso (round trip)",
            "FAIL",
            None,
            f"MANUAL RECOVERY REQUIRED: {name} may be in the repository "
            f"(hmcpctl storage delete-media {shlex.quote(str(state.artifacts.vios_uuid))} "
            f"--vg {shlex.quote(str(state.artifacts.vmedia_vg_uuid))} --name {shlex.quote(name)} "
            f"--system {shlex.quote(config.system_name)})",
        )
    state.record_verified(
        18,
        label,
        operation="media.upload_iso",
        scenario=UPLOAD_SCENARIO,
        assertions=[
            Assertion("upload-accepted", uploaded == "PASS"),
            Assertion("media-listed", listed),
            Assertion("reupload-refused", refused),
        ],
        cleanup="passed" if removed else "failed",
        data={"media_name": name},
    )


# ---------------------------------------------------------------------------
# ST19 — Blank Medium: Create, Mount, Unmount, Delete
# ---------------------------------------------------------------------------


class _Stop(Exception):
    """A round-trip step left state the scenario must not build on."""


@dataclass(frozen=True)
class _Baseline:
    media: dict[str, Any]
    repository_size: Decimal | None
    mappings: frozenset[tuple[object, ...]]
    adapters: tuple[frozenset[str], frozenset[str]]


def _create_assertions(
    accepted: bool, listed: bool, size_ok: bool, kept: bool
) -> list[Assertion]:
    return [
        Assertion("create-accepted", accepted),
        Assertion("media-listed", listed),
        Assertion("size-matches", size_ok),
        Assertion("baseline-media-kept", kept),
    ]


def _mount_assertions(accepted: bool, listed: bool, kept: bool) -> list[Assertion]:
    return [
        Assertion("mount-accepted", accepted),
        Assertion("mapping-listed", listed),
        Assertion("baseline-mappings-kept", kept),
    ]


def _inspect_command(state: RunState, vios: str) -> str:
    return (
        f"hmcpctl storage list-mappings {shlex.quote(vios)} --system "
        f"{shlex.quote(state.config.system_name)}"
    )


class _RoundTrip:
    """ST19's blank-medium round trip against the VIOS's one repository."""

    def __init__(self, client: Client, state: RunState) -> None:
        self.client = client
        self.state = state
        self.config = state.config
        self.artifacts = state.artifacts
        self.vios = str(state.artifacts.vios_uuid)
        self.vg = str(state.artifacts.vmedia_vg_uuid)
        self.name = f"{BLANK_PREFIX}{_run_tag()}"
        self.mounted_href: str | None = None

    def note(self, tool: str, label: str, result: tuple[str, Any]) -> tuple[str, Any]:
        """Record one call's row and hand its result back."""
        self.state.record(19, f"{tool} ({label})", *result)
        return result

    def skip(self, reason: str) -> None:
        self.state.skip(19, "vmedia round trip", reason)

    def manual(self, what: str, command: str, data: object = None) -> None:
        self.state.record(
            19,
            "vmedia round trip",
            "FAIL",
            data,
            f"MANUAL RECOVERY REQUIRED: {what} ({command})",
        )

    async def preconditions(self) -> bool:
        config = self.config
        if config.lp3_name in config.protected_lpar_names:
            # A SKIP, not a raise: the reads and teardown after ST19 still run.
            self.skip(_protected_reason(config))
            return False
        reason = await _not_ready(self.client, self.state, 19)
        if reason:
            self.skip(reason)
            return False
        if type(self.artifacts.vios_partition_id) is not int:
            self.skip("no VIOS partition id resolved in ST16")
            return False
        st, lpar_state = self.note(
            "hmc_get_lpar_state",
            "precondition",
            await self.state.call(
                self.client,
                "hmc_get_lpar_state",
                system_name_or_uuid=config.system_name,
                lpar_name_or_uuid=self.artifacts.lp3_uuid,
            ),
        )
        if st != "PASS" or not isinstance(lpar_state, str):
            self.skip("cannot read the test partition's state")
            return False
        if lpar_state.strip().lower() != _NOT_ACTIVATED:
            self.skip(
                f"the test partition is {lpar_state!r}; a mount on a running "
                "partition is a dynamic reconfiguration this arm does not exercise"
            )
            return False
        return True

    async def adapters(
        self, label: str
    ) -> tuple[frozenset[str], frozenset[str]] | None:
        system = self.config.system_name
        rows = []
        for attribute, value in (
            ("lpar_ids", self.artifacts.vios_partition_id),
            ("lpar_names", self.config.lp3_name),
        ):
            st, listing = self.note(
                "hmc_run_command",
                f"{label} adapters {attribute}",
                await self.state.call(
                    self.client,
                    "hmc_run_command",
                    cmd=storage.scsi_adapter_listing(system, attribute, value),
                ),
            )
            parsed = storage.adapter_rows(listing) if st == "PASS" else None
            if parsed is None:
                return None
            rows.append(parsed)
        return rows[0], rows[1]

    async def mappings(self, label: str) -> frozenset[tuple[object, ...]] | None:
        st, data = self.note(
            "hmc_list_storage_mappings",
            label,
            await self.state.call(
                self.client, "hmc_list_storage_mappings", vios_name_or_uuid=self.vios
            ),
        )
        return storage.storage_rows(data) if st == "PASS" else None

    async def repository_size(self, label: str) -> tuple[str, Any, Decimal | None]:
        st, data = self.note(
            "hmc_get_media_repository",
            label,
            await self.state.call(
                self.client,
                "hmc_get_media_repository",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
            ),
        )
        return st, data, repository_fields(data)[1] if st == "PASS" else None

    async def media(self, label: str) -> tuple[str, Any, dict[str, Any] | None]:
        st, data = self.note(
            "hmc_list_optical_media",
            label,
            await self.state.call(
                self.client,
                "hmc_list_optical_media",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
            ),
        )
        return st, data, media_sizes(data) if st == "PASS" else None

    async def baseline(self) -> _Baseline | None:
        st, data, size = await self.repository_size("baseline")
        if st != "PASS" or size is None:
            self.state.record_verified(
                19,
                "hmc_get_media_repository",
                operation="media.get_repository",
                scenario=ROUND_TRIP_SCENARIO,
                assertions=[_READ_FAILED],
                cleanup="not-required",
                data=data,
            )
            return None
        st, data, media = await self.media("baseline")
        if st != "PASS" or not isinstance(data, list):
            self.state.record_verified(
                19,
                "hmc_list_optical_media",
                operation="media.list",
                scenario=ROUND_TRIP_SCENARIO,
                assertions=[_READ_FAILED],
                cleanup="not-required",
                data=data,
            )
            return None
        if not data:
            # An empty listing proves no entry shape.
            self.state.record(19, "hmc_list_optical_media (empty)", st, data)
        else:
            self.state.record_verified(
                19,
                "hmc_list_optical_media",
                operation="media.list",
                scenario=ROUND_TRIP_SCENARIO,
                assertions=[Assertion("media-entries-named", media is not None)],
                cleanup="not-required",
                data=data,
            )
        if media is None:
            self.skip("a listed medium has no name, so no baseline can be compared")
            return None
        mappings = await self.mappings("baseline")
        if mappings is None:
            self.state.record_verified(
                19,
                "hmc_list_storage_mappings",
                operation="storage.list_mappings",
                scenario=ROUND_TRIP_SCENARIO,
                assertions=[_READ_FAILED],
                cleanup="not-required",
                data=None,
            )
            return None
        adapters = await self.adapters("baseline")
        if adapters is None:
            self.skip("cannot read the vSCSI adapter listings")
            return None
        return _Baseline(media, size, mappings, adapters)

    def has_room(self, baseline: _Baseline) -> bool:
        sizes = list(baseline.media.values())
        if baseline.repository_size is None or any(
            not isinstance(size, int | float) for size in sizes
        ):
            self.skip(
                "a media size is unknown, so the repository's free space is (gap)"
            )
            return False
        free = baseline.repository_size * 1024 - sum(Decimal(str(s)) for s in sizes)
        if free < BLANK_SIZE_MIB:
            self.skip(f"{free} MiB free in the repository < {BLANK_SIZE_MIB} MiB (gap)")
            return False
        return True

    def adapter_drift(
        self,
        baseline: _Baseline,
        now: tuple[frozenset[str], frozenset[str]] | None,
        when: str,
    ) -> bool:
        """Report adapters that differ from the baseline; True when they match."""
        if now == baseline.adapters:
            return True
        system = shlex.quote(self.config.system_name)
        added = (
            sorted(now[0] - baseline.adapters[0])
            + sorted(now[1] - baseline.adapters[1])
            if now is not None
            else ["(adapter listing unreadable)"]
        )
        self.manual(
            f"vSCSI adapters differ from the baseline {when}: {', '.join(added)}",
            f"lshwres -r virtualio --rsubtype scsi -m {system} --level lpar; remove "
            f"each adapter the run added with chhwres -r virtualio --rsubtype scsi -m "
            f"{system} -o r --id <partition id> -s <slot>",
        )
        return False

    def _check_mapping(self, rows: object) -> bool | None:
        """Retain the exact client reference used by the mounted-media guard."""
        if not isinstance(rows, list):
            return None
        href = None
        for row in rows:
            pair = _mapping_identity(row)
            if not pair or not _same_lpar(pair[0], self.artifacts.lp3_uuid):
                return None
            if pair[1] == self.name:
                if href is not None:
                    return None
                href = row["AssociatedLogicalPartition"]["href"]
        self.mounted_href = href
        return href is not None

    async def mapped(self, *, after_mount: bool = False) -> bool | None:
        st, data = self.note(
            "hmc_list_optical_mappings",
            "test partition",
            await self.state.call(
                self.client,
                "hmc_list_optical_mappings",
                vios_name_or_uuid=self.vios,
                lpar_name_or_uuid=self.artifacts.lp3_uuid,
            ),
        )
        mapped = self._check_mapping(data) if st == "PASS" else None
        if after_mount:
            self.state.record_verified(
                19,
                "hmc_list_optical_mappings",
                operation="media.list_mappings",
                scenario=ROUND_TRIP_SCENARIO,
                assertions=[Assertion("mounted-media-listed", mapped is True)],
                cleanup="not-required",
                data=data,
            )
        return mapped

    async def run(self) -> None:
        if not await self.preconditions():
            return
        baseline = await self.baseline()
        if baseline is None or not self.has_room(baseline):
            return
        if self.name in baseline.media:
            self.skip(f"{self.name} is already in the repository; never touched")
            return
        created = await self.create(baseline)
        if created is None:
            return
        try:
            mounted, refused = await self.mount_and_unmount(baseline)
            await self.require_unmapped()
        except _Stop:
            self.record_create(created, restored=False)
            raise
        await self.delete(baseline, created, mounted, refused)

    async def require_unmapped(self) -> None:
        """Stop before the delete unless no partition maps the medium."""
        rows = await self.mappings("before the delete")
        if rows is not None and all(
            name and name != self.name
            for _, _, kind, name in rows
            if kind == "VirtualOpticalMedia"
        ):
            return
        self.manual(
            f"{self.name} was not deleted: a mapping may still name it",
            _inspect_command(self.state, self.vios),
        )
        raise _Stop("the medium may be mapped")

    def record_create(self, created: tuple[bool, ...], *, restored: bool) -> None:
        self.state.record_verified(
            19,
            "hmc_create_optical_media",
            operation="media.create",
            scenario=ROUND_TRIP_SCENARIO,
            assertions=_create_assertions(*created),
            cleanup="passed" if restored else "failed",
            data={"media_name": self.name},
        )

    async def create(self, baseline: _Baseline) -> tuple[bool, ...] | None:
        self.artifacts.vmedia_blank_name = self.name
        st_c, _ = self.note(
            "hmc_create_optical_media",
            "blank",
            await self.state.call(
                self.client,
                "hmc_create_optical_media",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
                media_name=self.name,
                size_mib=BLANK_SIZE_MIB,
                system_name_or_uuid=self.config.system_name,
            ),
        )
        _, _, after = await self.media("post-create")
        listed = after is not None and self.name in after
        created = (
            st_c == "PASS",
            listed,
            after is not None and after.get(self.name) == BLANK_SIZE_MIB,
            after is not None
            and all(after.get(n) == s for n, s in baseline.media.items()),
        )
        if not listed:
            # Nothing to remove, unless a failed create may still make it appear.
            absent = st_c == "PASS" and after is not None
            self.record_create(created, restored=absent)
            if not absent:
                self.manual(
                    f"cannot confirm whether {self.name} was created",
                    f"hmcpctl storage list-optical-media {shlex.quote(self.vios)} "
                    f"--vg {shlex.quote(self.vg)}",
                )
            else:
                self.artifacts.vmedia_blank_name = None
            return None
        return created

    async def mount_and_unmount(self, baseline: _Baseline) -> tuple[bool, bool | None]:
        """Mount, try the guarded delete, unmount; returns (mounted, delete refused).

        The refusal is None when the guard refused but the listing after it
        could not be read: unverified, not a guard that let the delete through.
        """
        config = self.config
        st_m, data_m = self.note(
            "hmc_mount_optical_media",
            "blank",
            await self.state.call(
                self.client,
                "hmc_mount_optical_media",
                vios_name_or_uuid=self.vios,
                media_name=self.name,
                lpar_name_or_uuid=self.artifacts.lp3_uuid,
                system_name_or_uuid=config.system_name,
            ),
        )
        mapped = await self.mapped(after_mount=True)
        after_mount = await self.mappings("post-mount")
        mounted = (
            st_m == "PASS",
            mapped is True,
            after_mount is not None and baseline.mappings <= after_mount,
        )
        if mapped is not True:
            restored = self.adapter_drift(
                baseline, await self.adapters("post-mount"), "after a failed mount"
            )
            self.record_mount(mounted, restored, data_m)
            if mapped is None:
                self.manual(
                    f"cannot confirm whether {self.name} is mounted",
                    self.unmount_command(),
                )
                raise _Stop("mount state unknown")
            return False, False

        st_d, data_d = await self.state.call(
            self.client,
            "hmc_delete_optical_media",
            vios_name_or_uuid=self.vios,
            vg_uuid=self.vg,
            media_name=self.name,
            system_name_or_uuid=self.config.system_name,
        )
        _, _, still = await self.media("after the guarded delete")
        refused: bool | None = False
        if (
            st_d == "FAIL"
            and isinstance(data_d, CallFailure)
            and data_d.exception_type == "ToolError"
            and not data_d.denied
            and data_d.http_status is None
            and self.mounted_href is not None
            and data_d.message
            == (
                "ToolError: Error calling tool 'hmc_delete_optical_media': "
                f"Cannot delete optical media {self.name!r}: it is mounted on "
                f"1 LPAR(s): {self.mounted_href!r}. Unmount the media first."
            )
        ):
            refused = None if still is None else self.name in still
        self.state.record(
            19,
            "hmc_delete_optical_media (while mounted)",
            "PASS" if refused else "FAIL",
            data_d,
        )
        if refused is None:
            self.state.skip(
                19,
                "hmc_delete_optical_media (refusal unverified)",
                f"the media listing after the guarded delete could not be read, so "
                f"{self.name} staying in the repository is unconfirmed",
            )

        st_u, data_u = self.note(
            "hmc_unmount_optical_media",
            "blank",
            await self.state.call(
                self.client,
                "hmc_unmount_optical_media",
                vios_name_or_uuid=self.vios,
                lpar_name_or_uuid=self.artifacts.lp3_uuid,
                media_name=self.name,
                system_name_or_uuid=config.system_name,
            ),
        )
        still_mapped = await self.mapped()
        after_unmount = await self.mappings("post-unmount")
        adapters_ok = self.adapter_drift(
            baseline, await self.adapters("post-unmount"), "after the unmount"
        )
        mappings_ok = after_unmount == baseline.mappings
        if not mappings_ok:
            changed = (
                sorted(map(str, after_unmount ^ baseline.mappings))
                if after_unmount is not None
                else ["(mapping listing unreadable)"]
            )
            self.manual(
                f"VIOS storage mappings differ from the baseline after the unmount: "
                f"{', '.join(changed)}",
                f"hmcpctl storage list-mappings {shlex.quote(self.vios)} --system "
                f"{shlex.quote(self.config.system_name)}",
            )
        self.state.record_verified(
            19,
            "hmc_unmount_optical_media",
            operation="media.unmount",
            scenario=ROUND_TRIP_SCENARIO,
            assertions=[
                Assertion("unmount-accepted", st_u == "PASS"),
                Assertion("mapping-absent", still_mapped is False),
                Assertion("mappings-equal-baseline", mappings_ok),
                Assertion("adapters-equal-baseline", adapters_ok),
            ],
            cleanup="not-required",
            data=data_u,
        )
        self.record_mount(
            mounted,
            still_mapped is False and mappings_ok and adapters_ok,
            data_m,
        )
        if still_mapped is not False:
            self.manual(f"{self.name} may still be mounted", self.unmount_command())
            raise _Stop("unmount not confirmed")
        return True, refused

    def unmount_command(self) -> str:
        return (
            f"hmcpctl storage unmount-optical-media {shlex.quote(self.vios)} "
            f"--lpar {shlex.quote(self.config.lp3_name)} --name {shlex.quote(self.name)} --system "
            f"{shlex.quote(self.config.system_name)}"
        )

    def record_mount(
        self, mounted: tuple[bool, bool, bool], restored: bool, data: object
    ) -> None:
        self.state.record_verified(
            19,
            "hmc_mount_optical_media",
            operation="media.mount",
            scenario=ROUND_TRIP_SCENARIO,
            assertions=_mount_assertions(*mounted),
            cleanup="passed" if restored else "failed",
            data=data,
        )

    async def delete(
        self,
        baseline: _Baseline,
        created: tuple[bool, ...],
        mounted: bool,
        refused: bool | None,
    ) -> None:
        st_d, data_d = self.note(
            "hmc_delete_optical_media",
            "blank",
            await self.state.call(
                self.client,
                "hmc_delete_optical_media",
                vios_name_or_uuid=self.vios,
                vg_uuid=self.vg,
                media_name=self.name,
                system_name_or_uuid=self.config.system_name,
            ),
        )
        _, _, after = await self.media("post-delete")
        _, _, size = await self.repository_size("post-delete")
        absent = after is not None and self.name not in after
        equal = after == baseline.media and size == baseline.repository_size
        if absent:
            self.artifacts.vmedia_blank_name = None
        self.state.record_verified(
            19,
            "hmc_delete_optical_media",
            operation="media.delete",
            scenario=ROUND_TRIP_SCENARIO,
            assertions=[
                # Only a mounted medium can show the guard refusing, and only a
                # readable listing can confirm the refusal kept it.
                *(
                    [Assertion("refused-while-mounted", refused)]
                    if mounted and refused is not None
                    else []
                ),
                Assertion("delete-accepted", st_d == "PASS"),
                Assertion("media-absent", absent),
                Assertion("media-equal-baseline", equal),
            ],
            cleanup="not-required",
            data=data_d,
        )
        self.record_create(created, restored=equal)
        if not absent:
            self.manual(
                f"{self.name} is still in the repository",
                f"hmcpctl storage delete-media {shlex.quote(self.vios)} "
                f"--vg {shlex.quote(self.vg)} --name {shlex.quote(self.name)}",
            )


async def vmedia_mount_unmount(client: Client, state: RunState) -> None:
    print("\n=== ST19: Blank Medium — Create, Mount, Unmount, Delete ===")
    if state.artifacts.vmedia_blank_name in run_media_names(state):
        state.skip(19, "vmedia round trip", _EARLIER_MEDIUM)
        return
    try:
        await _RoundTrip(client, state).run()
    except _Stop as stop:
        print(f"  ⚠  ST19 stopped: {stop}")


# ---------------------------------------------------------------------------
# ST20 — Boot Verification: Power Off → CD Boot → Power On → Verify → Restore
# ---------------------------------------------------------------------------


async def _prepare_boot_media(
    client: Client,
    state: RunState,
    vios_uuid: str,
    remaining_steps: list[str],
) -> bool:
    """Upload and mount the boot ISO after placing the test LPAR offline."""
    config = state.config
    artifacts = state.artifacts
    problem = _start_iso_server(state, 20)
    if problem:
        for name in remaining_steps:
            state.skip(20, name, problem)
        return False
    before = await _list_media(client, state, 20, "pre-upload")
    name = iso_media_name(config)
    if before is None or name in before:
        for step in remaining_steps:
            state.skip(20, step, "cannot confirm the ISO name is free")
        return False

    status, _ = await _upload_iso(client, state, 20, "re-upload for boot test", name)
    if status != "PASS":
        if artifacts.vmedia_iso_name == name:
            state.record(
                20,
                "hmc_upload_iso (boot test)",
                "FAIL",
                None,
                f"MANUAL RECOVERY REQUIRED: {name} may still appear in the repository of "
                f"VIOS {vios_uuid}; delete it there if ST22 did not",
            )
        for step in remaining_steps[1:]:
            state.skip(20, step, "ISO re-upload failed")
        return False

    status, power = await state.call(
        client,
        "hmc_get_lpar_state",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
    )
    observed = power.strip().lower() if isinstance(power, str) else None
    verified = status == "PASS" and observed in {_NOT_ACTIVATED, "running"}
    state.record(
        20, "hmc_get_lpar_state (pre-boot)", "PASS" if verified else "FAIL", power
    )
    if not verified:
        return False
    if observed == "running":
        status, data = await state.call(
            client,
            "hmc_power_off_lpar",
            lpar_name_or_uuid=config.lp3_name,
            system_name_or_uuid=config.system_name,
            immediate=True,
            wait=True,
            expected=[_ALREADY_POWERED_OFF],
        )
        state.record_with_expected(
            20, "hmc_power_off_lpar (pre-boot)", status, data, [_ALREADY_POWERED_OFF]
        )
        if status != "PASS":
            return False

    status, data = await state.call(
        client,
        "hmc_mount_optical_media",
        vios_name_or_uuid=vios_uuid,
        media_name=name,
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
    )
    state.record(20, "hmc_mount_optical_media (boot test)", status, data)
    if status != "PASS":
        for step in remaining_steps[3:]:
            state.skip(20, step, "mount failed")
        return False
    if isinstance(data, dict):
        resource = data.get("Resource") or {}
        artifacts.vmedia_mapping_uuid = (
            data.get("ElementID")
            or data.get("UUID")
            or data.get("uuid")
            or data.get("mapping_uuid")
            or resource.get("ElementID")
            or resource.get("UUID")
        )
    return True


_SET_BOOT_ORDER_STEP = "hmc_set_lpar_boot_order (boot device list)"
#: The row whose `pending_boot_string` `live_test_recovery.py` compares against.
_BOOT_BASELINE_STEP = "hmc_read_lpar_boot_order (baseline)"


async def _configure_boot_order(
    client: Client, state: RunState, lpar_uuid: str
) -> None:
    """Capture the current boot order and set the firmware's own boot device list.

    The boot order takes Open Firmware device paths (#980). No path is reported for
    the virtual CD, so the step no longer forces a CD-first boot: it writes back the
    paths the HMC reports, which exercises the write. It writes only when the baseline
    pending boot order is non-empty, because only a set can restore it: no V10R3 value
    clears a pending boot string (#1048), so a write over an empty baseline would
    leave the write behind.
    """
    config = state.config
    artifacts = state.artifacts
    status, data = await state.call(
        client,
        "hmc_read_lpar_boot_order",
        system_name_or_uuid=config.system_name,
        lpar_name_or_uuid=lpar_uuid,
    )
    state.record(20, _BOOT_BASELINE_STEP, status, data)
    pending: list[str] = []
    boot_devices: list[str] = []
    if status == "PASS" and isinstance(data, dict):
        pending = cast(str, data.get("pending_boot_string") or "").split()
        boot_devices = cast(str, data.get("boot_device_list") or "").split()

    if not pending:
        state.skip(
            20,
            _SET_BOOT_ORDER_STEP,
            "baseline pending boot order is empty; no V10R3 value clears a pending boot "
            "string (#1048; the empty value is rejected with HTTP 500 REST0126)",
        )
        return
    if not boot_devices:
        state.skip(
            20,
            _SET_BOOT_ORDER_STEP,
            "no boot device list reported (a never-booted partition has none)",
        )
        return
    try:
        join_boot_device_paths(pending)
    except ValueError as exc:
        state.skip(
            20,
            _SET_BOOT_ORDER_STEP,
            f"baseline pending boot order cannot be restored: {exc}",
        )
        return
    artifacts.vmedia_orig_boot_order = pending
    status, data = await state.call(
        client,
        "hmc_set_lpar_boot_order",
        system_name_or_uuid=config.system_name,
        lpar_name_or_uuid=lpar_uuid,
        devices=boot_devices,
    )
    state.record(20, _SET_BOOT_ORDER_STEP, status, data)


async def _run_boot_probe(client: Client, state: RunState) -> None:
    """Boot the test partition, report its state, and power it off again."""
    config = state.config
    state.artifacts.vmedia_powered_on = True  # Recovery needs it if the reply is lost.
    status, data = await state.call(
        client,
        "hmc_power_on_lpar",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
        wait=True,
        timeout_seconds=120,
    )
    state.record(20, "hmc_power_on_lpar", status, data)

    status, data = await state.call(
        client,
        "hmc_lpar_summary",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
    )
    state.record(20, "hmc_lpar_summary (verify running)", status, data)
    if status == "PASS" and isinstance(data, dict):
        lpar_state = data.get("state") or ""
        icon = "✅" if lpar_state.lower() == "running" else "⚠️"
        print(f"  {icon} lp3 state: {lpar_state}")

    status, data = await state.call(
        client,
        "hmc_power_off_lpar",
        lpar_name_or_uuid=config.lp3_name,
        system_name_or_uuid=config.system_name,
        immediate=True,
        wait=True,
    )
    state.record(20, "hmc_power_off_lpar (post-boot)", status, data)
    if status == "PASS":
        state.artifacts.vmedia_powered_on = False


async def _restore_boot_configuration(
    client: Client, state: RunState, vios_uuid: str, lpar_uuid: str
) -> None:
    """Unmount the test ISO, restore boot order, and verify the restored state."""
    config = state.config
    artifacts = state.artifacts
    # The mount returned success. Its VIOS resource can omit a UUID, and
    # unmount resolves the exact partition and medium independently.
    if artifacts.vmedia_iso_name in run_media_names(state):
        status, data = await state.call(
            client,
            "hmc_unmount_optical_media",
            vios_name_or_uuid=vios_uuid,
            lpar_name_or_uuid=config.lp3_name,
            media_name=artifacts.vmedia_iso_name,
            system_name_or_uuid=config.system_name,
        )
        state.record(20, "hmc_unmount_optical_media (boot test cleanup)", status, data)
        if status == "PASS":
            artifacts.vmedia_mapping_uuid = None
    else:
        state.skip(
            20,
            "hmc_unmount_optical_media (boot test cleanup)",
            "no run-owned boot medium to unmount",
        )

    if artifacts.vmedia_orig_boot_order:
        status, data = await state.call(
            client,
            "hmc_set_lpar_boot_order",
            system_name_or_uuid=config.system_name,
            lpar_name_or_uuid=lpar_uuid,
            devices=artifacts.vmedia_orig_boot_order,
        )
        state.record(20, "hmc_set_lpar_boot_order (restore)", status, data)
        if status == "PASS":
            artifacts.vmedia_orig_boot_order = []
    else:
        state.skip(20, "hmc_set_lpar_boot_order (restore)", "no boot order was set")

    status, data = await state.call(
        client,
        "hmc_read_lpar_boot_order",
        system_name_or_uuid=config.system_name,
        lpar_name_or_uuid=lpar_uuid,
    )
    state.record(20, "hmc_read_lpar_boot_order (verify restore)", status, data)


async def vmedia_boot_verification(client: Client, state: RunState) -> None:
    config = state.config
    artifacts = state.artifacts
    print(
        "\n=== ST20: Boot Verification: Power Off → CD Boot → Power On → Verify → Restore ==="
    )

    _skip_names = [
        "hmc_upload_iso (re-upload for boot test)",
        "hmc_power_off_lpar (pre-boot)",
        "hmc_mount_optical_media (boot test)",
        _BOOT_BASELINE_STEP,
        _SET_BOOT_ORDER_STEP,
        "hmc_power_on_lpar",
        "hmc_lpar_summary (verify running)",
        "hmc_power_off_lpar (post-boot)",
        "hmc_unmount_optical_media (boot test cleanup)",
        "hmc_set_lpar_boot_order (restore)",
        "hmc_read_lpar_boot_order (verify restore)",
    ]

    reason = None
    if not artifacts.vios_uuid or not artifacts.vmedia_vg_uuid:
        reason = _NO_REPOSITORY
    elif not Path(config.iso_path).is_file():
        reason = _no_iso_reason(config)
    elif not artifacts.lp3_uuid:
        reason = "lp3_uuid not set (ST16 failed to capture it)"
    elif artifacts.vmedia_iso_name in run_media_names(state):
        reason = _EARLIER_MEDIUM
    elif config.lp3_name in config.protected_lpar_names:
        reason = _protected_reason(config)
    else:
        reason = await _not_ready(client, state, 20)
        if not reason and artifacts.vmedia_orig_boot_order:
            # A new baseline would replace the one that ST22 still has to restore.
            reason = _EARLIER_MEDIUM
    if reason:
        for name in _skip_names:
            state.skip(20, name, reason)
        return

    vios = str(artifacts.vios_uuid)
    lp3_uuid = str(artifacts.lp3_uuid)
    if not await _prepare_boot_media(client, state, vios, _skip_names):
        return
    await _configure_boot_order(client, state, lp3_uuid)
    await _run_boot_probe(client, state)
    await _restore_boot_configuration(client, state, vios, lp3_uuid)


# ---------------------------------------------------------------------------
# ST21 — List Storage Mappings Cross-Validation
# ---------------------------------------------------------------------------


def _optical_ids(data: list[Any]) -> list[str | None]:
    return [
        storage_mapping_id(entry) if isinstance(entry, Mapping) else None
        for entry in data
    ]


def _same_lpar(left: object, right: object) -> bool:
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.casefold() == right.casefold()
    )


async def vmedia_mapping_crossvalidation(client: Client, state: RunState) -> None:
    config = state.config
    artifacts = state.artifacts
    print("\n=== ST21: List Storage Mappings Cross-Validation ===")

    if not artifacts.vios_uuid:
        for name in ["hmc_list_storage_mappings", "hmc_list_optical_mappings"]:
            state.skip(21, name, "no VIOS UUID in context")
        return

    vios, lp3 = artifacts.vios_uuid, config.lp3_name
    reads = {
        ("hmc_list_storage_mappings", "all"): await state.call(
            client, "hmc_list_storage_mappings", vios_name_or_uuid=vios
        ),
        ("hmc_list_storage_mappings", "lp3"): await state.call(
            client,
            "hmc_list_storage_mappings",
            vios_name_or_uuid=vios,
            lpar_name_or_uuid=lp3,
        ),
        ("hmc_list_optical_mappings", "all"): await state.call(
            client, "hmc_list_optical_mappings", vios_name_or_uuid=vios
        ),
        ("hmc_list_optical_mappings", "lp3"): await state.call(
            client,
            "hmc_list_optical_mappings",
            vios_name_or_uuid=vios,
            lpar_name_or_uuid=lp3,
        ),
    }
    for (tool, scope), (st, data) in reads.items():
        state.record(21, f"{tool} ({scope})", st, data)

    _verify_storage_mappings(state, reads)
    _verify_optical_mappings(state, reads)


def _scope_rows(
    state: RunState, tool: str, reads: dict[tuple[str, str], tuple[str, Any]]
) -> tuple[list[Any], list[Any]] | None:
    """Both scopes of *tool*; None after recording an empty listing.

    A failed read returns two empty lists, which the caller records as not
    holding: an empty listing proves no row shape and makes the subset check
    vacuous, so only a successful read can be empty.
    """
    (st_all, every), (st_lp3, scoped) = reads[tool, "all"], reads[tool, "lp3"]
    if st_all != "PASS" or st_lp3 != "PASS":
        return [], []
    if not isinstance(every, list) or not isinstance(scoped, list):
        return [], []
    if not every or not scoped:
        state.record(21, f"{tool} (empty)", "PASS", {"all": every, "lp3": scoped})
        return None
    return every, scoped


def _verify_storage_mappings(
    state: RunState, reads: dict[tuple[str, str], tuple[str, Any]]
) -> None:
    rows = _scope_rows(state, "hmc_list_storage_mappings", reads)
    if rows is None:
        return
    every, scoped = rows
    ids = [e.get("id") if isinstance(e, Mapping) else None for e in every]
    lp3 = state.artifacts.lp3_uuid
    _, optical = reads["hmc_list_optical_mappings", "all"]
    optical_ids = _optical_ids(optical) if isinstance(optical, list) else [None]
    backed = sorted(
        str(e.get("id"))
        for e in every
        if isinstance(e, Mapping) and e.get("backing_kind") == "VirtualOpticalMedia"
    )
    state.record_verified(
        21,
        "hmc_list_storage_mappings",
        operation="storage.list_mappings",
        scenario=MAPPINGS_SCENARIO,
        assertions=[
            Assertion(
                "mapping-ids-identified",
                all(isinstance(i, str) and i.count("/") == 1 for i in ids),
            ),
            Assertion(
                "lpar-scope-subset",
                all(
                    isinstance(e, Mapping)
                    and e.get("id") in ids
                    and _same_lpar(e.get("lpar_uuid"), lp3)
                    for e in scoped
                ),
            ),
            Assertion(
                "optical-backing-agrees",
                None not in optical_ids and sorted(map(str, optical_ids)) == backed,
            ),
        ]
        if every
        else [_READ_FAILED],
        cleanup="not-required",
        data=every,
    )


def _verify_optical_mappings(
    state: RunState, reads: dict[tuple[str, str], tuple[str, Any]]
) -> None:
    rows = _scope_rows(state, "hmc_list_optical_mappings", reads)
    if rows is None:
        return
    every, scoped = rows
    ids = _optical_ids(every)
    lp3 = state.artifacts.lp3_uuid
    state.record_verified(
        21,
        "hmc_list_optical_mappings",
        operation="media.list_mappings",
        scenario=MAPPINGS_SCENARIO,
        assertions=[
            Assertion(
                "optical-entries-named",
                None not in ids
                and all(_mapping_identity(entry) is not None for entry in every),
            ),
            Assertion(
                "lpar-scope-subset",
                all(
                    (identity := _mapping_identity(entry)) is not None
                    and _same_lpar(identity[0], lp3)
                    and (mapping_id := storage_mapping_id(entry)) is not None
                    and mapping_id in ids
                    for entry in scoped
                ),
            ),
        ]
        if every
        else [_READ_FAILED],
        cleanup="not-required",
        data=every,
    )


# ---------------------------------------------------------------------------
# ST22 — Teardown: Unmount Run Media → Delete Run Media → Delete Own Repository
# ---------------------------------------------------------------------------


async def _restore_teardown_boot_order(
    client: Client, state: RunState, partition_confirmed: bool
) -> None:
    """Restore a saved boot order when ST20 did not finish its own cleanup."""
    config = state.config
    artifacts = state.artifacts
    if artifacts.vmedia_orig_boot_order and partition_confirmed:
        st, data = await state.call(
            client,
            "hmc_set_lpar_boot_order",
            system_name_or_uuid=config.system_name,
            lpar_name_or_uuid=artifacts.lp3_uuid,
            devices=artifacts.vmedia_orig_boot_order,
        )
        state.record(22, "hmc_set_lpar_boot_order (boot order restore guard)", st, data)
        if st == "PASS":
            artifacts.vmedia_orig_boot_order = []
    elif not artifacts.vmedia_orig_boot_order:
        print("ST22 no saved boot order to restore")
    else:
        state.skip(
            22,
            "hmc_set_lpar_boot_order (boot order restore guard)",
            "the test partition is not confirmed; the saved boot order is kept",
        )


def _medium_name(mapping: object) -> str | None:
    """The medium one optical mapping names, whether or not it names a partition."""
    storage_link = field(mapping, "Storage")
    optical = field(storage_link, "VirtualOpticalMedia")
    name = leaf_text(field(optical, "MediaName"))
    return name if isinstance(name, str) and name else None


async def _optical_mappings(
    client: Client, state: RunState, vios: str, label: str
) -> list[Any] | None:
    """Every optical mapping on the VIOS; None when unreadable or one names no medium."""
    st, data = await state.call(
        client,
        "hmc_list_optical_mappings",
        vios_name_or_uuid=vios,
        system_name_or_uuid=state.config.system_name,
    )
    state.record(22, f"hmc_list_optical_mappings ({label})", st, data)
    if st == "PASS" and isinstance(data, list) and all(map(_medium_name, data)):
        return data
    _refuse_cleanup(
        state, vios, "the optical mappings could not be read, or one names no medium"
    )
    return None


def _refuse_cleanup(state: RunState, vios: str, reason: str) -> None:
    state.record(
        22,
        _TARGET_ROW,
        "FAIL",
        None,
        f"MANUAL RECOVERY REQUIRED on VIOS {vios}: {reason}. Nothing it concerns was "
        "deleted. Find out who made the mapping before you use storage "
        "unmount-optical-media and storage delete-media "
        f"({_inspect_command(state, vios)})",
    )


async def _remove_run_mappings(
    client: Client, state: RunState, vios: str, owned: set[str], lpar_uuid: str | None
) -> set[str]:
    """Unmount the run's media from the test partition alone.

    Returns the media that no mapping names afterwards: only those may be deleted.
    """
    rows = await _optical_mappings(client, state, vios, "run media cleanup")
    if rows is None:
        return set()
    targets = [row for row in rows if _medium_name(row) in owned]
    if not targets:
        print("ST22 no run media mounted")
        return set(owned)
    for row in targets:
        identity, media_name = _mapping_identity(row), str(_medium_name(row))
        holder = identity[0] if identity else None
        if not same_resource(holder, lpar_uuid):
            _refuse_cleanup(
                state,
                vios,
                f"{media_name} is mapped to partition {holder or '(not named)'}, not to "
                "the confirmed test partition",
            )
            continue
        st_u, data_u = await state.call(
            client,
            "hmc_unmount_optical_media",
            vios_name_or_uuid=vios,
            lpar_name_or_uuid=holder,
            media_name=media_name,
            system_name_or_uuid=state.config.system_name,
        )
        state.record(
            22, f"hmc_unmount_optical_media (run media {media_name})", st_u, data_u
        )
        if st_u == "PASS" and media_name == state.artifacts.vmedia_iso_name:
            state.artifacts.vmedia_mapping_uuid = None
    left = await _optical_mappings(client, state, vios, "after the unmounts")
    return owned - set(map(_medium_name, left)) if left is not None else set()


async def _remove_run_media(client: Client, state: RunState, free: set[str]) -> None:
    """Delete every unmapped medium of this run that the repository still lists."""
    listed = await _list_media(client, state, 22, "run media cleanup")
    if listed is None:
        return
    for name in sorted(free):
        if name in listed:
            await _delete_run_media(client, state, 22, name)
        else:
            _forget_run_media(state, name)


async def _recorded_vios_listed(client: Client, state: RunState) -> None:
    """Raise unless the recorded VIOS is on the system now.

    The rules that choose a VIOS, and the rows of other VIOSs, must not keep the run
    from removing what it left.
    """
    recorded = state.artifacts.vios_uuid
    rows = _vios_entries(*await _vios_listing(client, state, 22))
    if not any(same_resource(_entry_uuid(row), recorded) for row in rows):
        raise _Refused(f"the recorded VIOS {recorded} is not on the system")


async def _confirmed(state: RunState, check: Awaitable[None]) -> bool:
    """Whether *check* passed, after a FAIL row when it did not."""
    try:
        await check
    except _Refused as refusal:
        state.record(22, _TARGET_ROW, "FAIL", None, str(refusal))
        return False
    return True


def _forget_run_media(state: RunState, name: str) -> None:
    artifacts = state.artifacts
    if artifacts.vmedia_blank_name == name:
        artifacts.vmedia_blank_name = None
    if artifacts.vmedia_iso_name == name:
        artifacts.vmedia_iso_name = None
    if name in artifacts.vmedia_change_names:
        artifacts.vmedia_change_names.remove(name)


async def _remove_repository(
    client: Client, state: RunState, vios: str, vg: str
) -> None:
    """Remove the repository this run created and confirm its absence."""
    _before_delete(state, vg)
    st, data = await state.call(
        client,
        "hmc_delete_media_repository",
        vios_name_or_uuid=vios,
        vg_uuid=vg,
        expected=[_REPOSITORY_ALREADY_GONE],
    )
    state.record_with_expected(
        22,
        "hmc_delete_media_repository",
        st,
        data,
        [_REPOSITORY_ALREADY_GONE],
    )
    gone = await _repository_reads(client, state, 22, _READ_GONE, vg, present=False)
    _after_delete(state, gone=gone)


def _kept_reason(state: RunState) -> str:
    """Why ST22 deletes no repository."""
    if state.artifacts.vmedia_repo_pending is not None:
        return _pending_note(state, "the run cannot show that it made the repository")
    return _CLAIM_KEPT if state.artifacts.vmedia_repo_created else _NOT_OWNED


async def _remove_leftovers(client: Client, state: RunState) -> None:
    """The release route's ST22: remove a medium that a failed step left, nothing else."""
    print("\n=== ST22: Teardown: Unmount Run Media → Delete Run Media ===")
    owned = run_media_names(state)
    if not owned:
        print("ST22 no run media to remove")
        return
    artifacts = state.artifacts
    partition = await _confirmed(state, _confirm_partition(client, state, 22))
    if not await _confirmed(state, _recorded_vios_listed(client, state)):
        return
    free = await _remove_run_mappings(
        client,
        state,
        cast(str, artifacts.vios_uuid),
        owned,
        artifacts.lp3_uuid if partition else None,
    )
    await _remove_run_media(client, state, free)


async def vmedia_teardown(client: Client, state: RunState) -> None:
    """Restore boot state and remove what this run created, in phase order."""
    if state.group == CORE_GROUP:
        return await _remove_leftovers(client, state)
    artifacts = state.artifacts
    print("\n=== ST22: Teardown: Unmount Run Media → Delete Run Media → Repository ===")

    owned = run_media_names(state)
    partition = bool(owned or artifacts.vmedia_orig_boot_order) and await _confirmed(
        state, _confirm_partition(client, state, 22)
    )
    await _restore_teardown_boot_order(client, state, partition)
    if not artifacts.vios_uuid:
        pending = artifacts.vmedia_repo_pending is not None
        if owned or artifacts.vmedia_repo_created or pending:
            state.record(
                22,
                _TARGET_ROW,
                "FAIL",
                None,
                "MANUAL RECOVERY REQUIRED: the record names no VIOS, so nothing was removed. "
                f"Look on every VIOS for {', '.join(sorted(owned)) or 'its repository'}",
            )
        for name in [
            "hmc_list_optical_mappings (run media cleanup)",
            "hmc_list_optical_media (run media cleanup)",
            "hmc_delete_media_repository",
            "hmc_list_volume_groups (final audit)",
        ]:
            state.skip(22, name, "no VIOS UUID in context")
        return

    for name in (
        artifacts.vmedia_blank_name,
        artifacts.vmedia_iso_name,
        *artifacts.vmedia_change_names,
    ):
        if name and name not in owned:
            # Not a name this arm generates (an older arm recorded it): never removed.
            _forget_run_media(state, name)
    # A restored repository claim that ST16 could not check again is left for recovery.
    vg = configured_vg_uuid(state)
    claimed = _owns_repository(state) and (
        state.vmedia_created_here or state.vmedia_targets_confirmed is not False
    )
    vios = bool(owned or claimed) and await _confirmed(
        state, _recorded_vios_listed(client, state)
    )
    if not owned:
        print("ST22 no run media to remove")
    elif vios:
        # An unmount needs no volume group, so it runs even when ST16 found none.
        free = await _remove_run_mappings(
            client,
            state,
            artifacts.vios_uuid,
            owned,
            artifacts.lp3_uuid if partition else None,
        )
        if artifacts.vmedia_vg_uuid:
            await _remove_run_media(client, state, free)
        else:
            state.skip(22, "hmc_list_optical_media (run media cleanup)", _NO_REPOSITORY)
    if claimed and vios and vg is not None:
        await _remove_repository(client, state, artifacts.vios_uuid, vg)
    else:
        state.skip(22, "hmc_delete_media_repository", _kept_reason(state))

    st, data = await state.call(
        client, "hmc_list_volume_groups", vios_name_or_uuid=artifacts.vios_uuid
    )
    state.record(22, "hmc_list_volume_groups (final audit)", st, data)
