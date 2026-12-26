"""Independent storage, optical-media and boot-residue recovery witnesses."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any, cast

from hmcpctl._resource_uuid import is_uuid, resource_uuid_key
from hmcpctl.client.client_storage import mapping_lpar_uuid
from hmcpctl.ssh.commands import HMC_NO_RESULTS
from hmcpctl.xmlutil import leaf_text
from live_test.arms import (
    provision_boot,
    storage_lifecycle,
    storage_resize,
    storage_volume_group,
    vmedia_media_change,
)
from live_test.arms.storage import scsi_adapter_listing
from live_test.arms.vmedia import (
    _BOOT_BASELINE_STEP,
    _REPOSITORY_ALREADY_GONE,
    BLANK_PREFIX,
    BOOT_GROUP,
    BOOT_TASKS,
    CORE_GROUP,
    CORE_TASKS,
    REPOSITORY_GROUP,
    REPOSITORY_TASKS,
    _mapping_identity,
    is_run_media_name,
)
from live_test.recovery.common import Finding, StateUnreadable

from .common import NOT_ACTIVATED, damaged_rows, is_damaged, recorded_calls
from .pcie import without_damaged_rows

#: The vMedia arm's subtasks and its media-change capture (#1284),
#: whose residue is the same test-partition classes. Any other dispatched subtask is
#: reported as not witnessed.
MEDIA_SUBTASKS = frozenset(range(16, 23)) | {vmedia_media_change.SUBTASK}


#: The groups of that arm whose files must be whole, and what each runs (#2526, #2527).
_MEDIA_ROUTES = {
    CORE_GROUP: CORE_TASKS,
    REPOSITORY_GROUP: REPOSITORY_TASKS,
    BOOT_GROUP: BOOT_TASKS,
}


#: The vMedia calls that make the repository the run's own. Media calls are not
#: among them: the arm creates and removes its own media inside a repository it
#: did not create (#1347), and those are read by name instead.
_REPOSITORY_TOOLS = frozenset(
    {"hmc_create_media_repository", "hmc_delete_media_repository"}
)


#: Every mutating call the vMedia arm makes, each covered by a class below:
#: power-off is the arm's own end state, and mount/unmount residue is read
#: whenever the arm ran. A test pins this against the arm's source.
MEDIA_MUTATIONS = _REPOSITORY_TOOLS | {
    "hmc_upload_iso",
    "hmc_create_optical_media",
    "hmc_delete_optical_media",
    "hmc_power_on_lpar",
    "hmc_power_off_lpar",
    "hmc_set_lpar_boot_order",
    "hmc_mount_optical_media",
    "hmc_unmount_optical_media",
    "hmc_load_optical_media",
    "hmc_unload_optical_media",
}


@dataclass(frozen=True)
class ProvisionBootMediaInputs:
    """The installer medium the provision-boot arm (ST72) recorded."""

    system_name: str
    vios_uuid: str
    vg_uuid: str | None
    media_name: str | None


def provision_boot_media_inputs_from_document(
    document: dict[str, Any], subtasks: list[int]
) -> ProvisionBootMediaInputs | None:
    """ST72's medium, or `None` when the arm never reached its provision call."""
    config, artifacts = document.get("config"), document.get("artifacts")
    if provision_boot.SUBTASK not in subtasks or not isinstance(artifacts, dict):
        return None
    media = artifacts.get("provision_boot_media")
    system = config.get("system_name") if isinstance(config, dict) else None
    if not isinstance(media, dict) or not media or not system:
        return None
    return ProvisionBootMediaInputs(
        str(system),
        str(media.get("vios_uuid") or ""),
        media.get("vg_uuid"),
        media.get("media_name"),
    )


async def check_provision_boot_media(
    call, inputs: ProvisionBootMediaInputs
) -> list[Finding]:
    """The run's medium still in the repository; unreadable when it was unreported."""
    if not inputs.media_name or not inputs.vg_uuid:
        raise StateUnreadable(
            "the provision-boot medium's name or repository group (the provision call "
            f"reported none); list VIOS {inputs.vios_uuid}'s media repository for "
            "hmcpctl_<12 hex>.iso"
        )
    status, data = await call(
        "hmc_list_optical_media",
        vios_name_or_uuid=inputs.vios_uuid,
        vg_uuid=inputs.vg_uuid,
        system_name_or_uuid=inputs.system_name,
    )
    names = (
        {entry.get("name") for entry in data if isinstance(entry, dict)}
        if status == "PASS" and isinstance(data, list)
        else None
    )
    if names is None:
        raise StateUnreadable(f"the media in {inputs.vg_uuid} ({status})")
    if inputs.media_name not in names:
        return []
    where = f"{_q(inputs.vios_uuid)} --vg {_q(inputs.vg_uuid)}"
    return [
        Finding(
            f"medium {inputs.media_name}",
            f"the provision-boot medium is still in volume group {inputs.vg_uuid}",
            "if a partition still maps it, unmount it there first "
            "(hmc_unmount_optical_media); then "
            f"hmcpctl storage delete-media {where} --name {_q(inputs.media_name)} "
            f"--system {_q(inputs.system_name)}",
        )
    ]


@dataclass(frozen=True)
class LparResidueInputs:
    """What a run did to its configured test partition, as its document records.

    A subset run restores artifacts from an earlier document, so ST17-ST22 can
    act on ownership a previous invocation recorded. The flags therefore read the
    outstanding artifacts as well as this document's rows.
    """

    system_name: str
    lpar_name: str
    vios_uuid: str | None
    vios_partition_id: int | None
    vg_uuid: str | None
    iso_names: frozenset[str]
    vmedia_ran: bool
    provisioned: bool
    repository_owned: bool
    powered_on: bool
    boot_written: bool
    boot_baseline: str | None
    storage_ran: bool = False
    media_change_vtds: frozenset[str] = frozenset()
    scratch_vg_ran: bool = False
    scratch_vg_pending: str | None = None
    volume_group: str = ""
    #: The volume group whose repository may be the run's (#2527).
    repository_pending: str | None = None
    #: Why some saved rows cannot be read, reported beside the other checks.
    damage: str = ""

    @property
    def applies(self) -> bool:
        return (
            bool(self.damage)
            or self.vmedia_ran
            or self.storage_ran
            or self.scratch_vg_ran
            or self.provisioned
            or self.repository_owned
            or self.repository_pending is not None
            or self.powered_on
            or self.boot_written
        )


def _damage_only(damage: str) -> LparResidueInputs:
    return LparResidueInputs(
        system_name="",
        lpar_name="",
        vios_uuid=None,
        vios_partition_id=None,
        vg_uuid=None,
        iso_names=frozenset(),
        vmedia_ran=False,
        provisioned=False,
        repository_owned=False,
        powered_on=False,
        boot_written=False,
        boot_baseline=None,
        damage=damage,
    )


def _boot_baseline(document: dict[str, Any], saved: list[str]) -> str | None:
    """ST20's pending boot string before its write, else the saved boot order."""
    for row in recorded_calls(document, {20}, {"hmc_read_lpar_boot_order"}):
        data = row.get("data")
        if (
            row.get("tool") == _BOOT_BASELINE_STEP
            and row.get("status") == "PASS"
            and isinstance(data, dict)
            and isinstance(data.get("pending_boot_string"), str)
        ):
            return data["pending_boot_string"]
    return " ".join(saved) if saved else None


def _media_change_vtds(document: dict[str, Any]) -> frozenset[str]:
    """The VTD names ST71 recorded before it touched them (#1284)."""
    rows = document.get("results")
    return frozenset(
        row["data"]["vtd"]
        for row in (rows if isinstance(rows, list) else [])
        if isinstance(row, dict)
        and row.get("subtask") == vmedia_media_change.SUBTASK
        and row.get("tool") == vmedia_media_change.VTD_ROW
        and isinstance(row.get("data"), dict)
        and isinstance(row["data"].get("vtd"), str)
        and vmedia_media_change.VTD_NAME.fullmatch(row["data"]["vtd"])
    )


#: The two rows that name the medium a run uploaded or created, whatever became of it.
_MEDIA_PROOF_ROWS = frozenset(
    {(18, "hmc_upload_iso (round trip)"), (19, "hmc_create_optical_media")}
)


def _is_core_media(document: dict[str, Any], subtasks: list[int]) -> bool:
    run = document.get("run")
    group = run.get("group") if isinstance(run, dict) else None
    return group == CORE_GROUP or tuple(subtasks) == CORE_TASKS


def _media_rows(document: dict[str, Any]) -> list[dict[str, Any]]:
    rows = without_damaged_rows(document).get("results")
    return [
        row for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)
    ]


def _made_media(rows: list[dict[str, Any]]) -> list[tuple[int, Any, str]]:
    """The subtask, medium (None when unreadable) and note of each upload or create row."""
    return [
        (
            row["subtask"],
            data.get("media_name")
            if isinstance(data := row.get("data"), dict)
            else None,
            str(row.get("note")),
        )
        for row in rows
        if (row.get("subtask"), row.get("tool")) in _MEDIA_PROOF_ROWS
    ]


#: What only the other groups record, so a release file that holds one is damaged.
_NEVER_IN_CORE = (
    "vmedia_repo_created",
    "vmedia_repo_pending",
    "vmedia_orig_boot_order",
    "vmedia_powered_on",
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
        elif tool not in _REPOSITORY_TOOLS:
            continue
        elif note == _DROPPED_CLAIM_NOTE:
            state = "unclear"
        elif tool == "hmc_delete_media_repository" and gone:
            state = "gone"
        elif row.get("status") == "SKIP":
            continue
        elif tool == "hmc_create_media_repository" and passed:
            proven = state in ("made", "gone") or (state == "none" and read)
            state = "made" if proven else "unclear"
        else:
            state = "unclear"
    return state


def _repository_claim(
    artifacts: dict[str, Any], document: dict[str, Any], damaged: bool
) -> tuple[bool, str | None]:
    """Whether the repository is the run's, and the group where one may be.

    This alone decides ownership. A file from before #2527 has no pending record, so its
    rows must prove the claim. An empty group is one that the file does not name.
    """
    created = artifacts.get("vmedia_repo_created")
    if "vmedia_repo_pending" in artifacts:
        return created is True, artifacts["vmedia_repo_pending"]
    configured = artifacts.get("vg_uuid")
    claimed = artifacts.get("vmedia_vg_uuid") or configured
    rows = [
        (row.get("subtask"), str(row.get("tool", "")).split(" ", 1)[0], row)
        for row in _media_rows(document)
        if row.get("subtask") in MEDIA_SUBTASKS
    ]
    state = _older_repository_state(rows)
    # Those runs changed a repository only in the configured group.
    used = configured or claimed
    whole = not damaged and without_damaged_rows(document) == document
    if state == "made" and created and whole and used == claimed:
        return True, None
    if state != "none":
        return False, used or ""
    # ST16 always left a create row, and recorded the group before it sent the call.
    ran = [tool for subtask, tool, _ in rows if subtask == 16]
    interrupted = claimed and ran and "hmc_create_media_repository" not in ran
    return False, (claimed or "") if created or interrupted else None


def _unreadable_claims(record: dict[str, Any]) -> bool:
    """Whether a file of a #2527 group does not say what it claims or powered on."""
    created, group = (record.get(k) for k in ("vmedia_repo_created", "vmedia_vg_uuid"))
    pending = record.get("vmedia_repo_pending", 0)
    order = record.get("vmedia_orig_boot_order")
    return (
        type(created) is not bool
        or not (group is None or isinstance(group, str) and group.strip())
        or (created and group is None)
        or not (pending is None or isinstance(pending, str) and pending.strip())
        or type(record.get("vmedia_powered_on")) is not bool
        or not isinstance(order, list)
        or not all(isinstance(path, str) for path in order)
    )


def media_custody_problem(document: dict[str, Any], subtasks: list[int]) -> str | None:
    """Why this file cannot show what its media run left; None for other files."""
    run, artifacts = document.get("run"), document.get("artifacts")
    group = run.get("group") if isinstance(run, dict) else None
    unlabeled = isinstance(group, (list, dict))
    if _is_core_media(document, subtasks) or (
        unlabeled and MEDIA_SUBTASKS & set(subtasks)
    ):
        route = CORE_GROUP
    elif not unlabeled and group in _MEDIA_ROUTES:
        route = cast(str, group)
    else:
        return None
    tasks = _MEDIA_ROUTES[route]
    core = route == CORE_GROUP
    config = document.get("config")
    settings = config if isinstance(config, dict) else {}
    record = artifacts if isinstance(artifacts, dict) else {}
    iso = settings.get("iso_media_name")
    missing = [
        key
        for key in ("system_name", "lp3_name", "iso_media_name")
        if not isinstance(value := settings.get(key), str) or not value.strip()
    ]
    rows = _media_rows(document)
    ran = {row.get("subtask") for row in rows}
    names = record.get("vmedia_change_names")
    # 0 stands for an entry that is absent, which no run leaves; None is a cleared name.
    single = [record.get(key, 0) for key in ("vmedia_iso_name", "vmedia_blank_name")]
    recorded = [name for name in single if name is not None]
    recorded += names if isinstance(names, list) else [0]
    # The release route's subtask 22 has a row only when it had something to remove.
    needed = set(tasks) - ({22} if core else set())
    if (
        unlabeled
        or not isinstance(document.get("results"), list)
        or without_damaged_rows(document) != document
    ):
        problem = "its group or a row label is a list or an object, or it has no rows"
    elif group != route or tuple(subtasks) != tasks:
        problem = f"only group {route} runs subtasks {tasks}, and only those"
    elif type(cast(dict, run).get("partial")) is not bool:
        problem = "it does not say whether the run completed"
    elif missing:
        problem = f"it has no readable {' or '.join(missing)}"
    elif not all(is_run_media_name(name, cast(str, iso)) for name in recorded):
        problem = "its record of the run's media is missing or unreadable"
    elif not ran <= set(tasks) or (
        core
        and (
            any(record.get(key) for key in _NEVER_IN_CORE)
            or recorded_calls(document, set(tasks), _REPOSITORY_TOOLS)
        )
    ):
        problem = (
            "it holds a repository, a boot order or a step that is not this route's"
        )
    elif not core and _unreadable_claims(record):
        problem = (
            "its record of the repository, the boot order or the power is unreadable"
        )
    elif any(
        "cleanup failed" in note
        and not is_run_media_name(name, cast(str, iso))
        # Subtask 18 makes the ISO and 19 the blank medium; only its own kind stands in.
        and not any(n.startswith(BLANK_PREFIX) == (task == 19) for n in recorded)
        for task, name, note in _made_media(rows)
    ):
        problem = "a step that failed to clean up does not name its medium"
    elif cast(dict, run)["partial"] is False and not needed <= ran:
        problem = (
            f"a finished run has rows of subtasks {sorted(needed)}, and one is missing"
        )
    else:
        return None
    return (
        f"the media file is damaged: {problem}; look in the VIOS's media repository by "
        f"hand for {BLANK_PREFIX}<8 hex> and <ISO name>_<8 hex> media of this run"
        + ("" if core else ", and check the repository, boot order and power state")
    )


def lpar_inputs_from_document(
    document: Any, subtasks: list[int]
) -> LparResidueInputs | None:
    """Read the test-partition residue a run could have left, or `None` for none."""
    if not isinstance(document, dict):
        return None
    damage = damaged_rows(document)
    if damage:
        readable = [row for row in document["results"] if not is_damaged(row)]
        document = document | {"results": readable}
    config = document.get("config")
    artifacts = document.get("artifacts")
    if not isinstance(config, dict) or not isinstance(artifacts, dict):
        # Nothing names a partition to read, but the damage must still be reported.
        return _damage_only(damage) if damage else None
    changes = artifacts.get("vmedia_change_names")
    if changes is not None and not isinstance(changes, list):
        damage = f"{damage}; " if damage else ""
        damage += (
            "artifacts.vmedia_change_names is not a list; look for run media by hand"
        )
        changes = []
    made = []
    if _is_core_media(document, subtasks):
        made = _made_media(_media_rows(document))
        # A release run makes no repository or boot order and powers nothing, so no such
        # claim counts.
        unowned = dict.fromkeys(_NEVER_IN_CORE)
        artifacts, document = artifacts | unowned, document | {"results": []}
    owned, pending = _repository_claim(artifacts, document, bool(damage))
    saved_boot = artifacts.get("vmedia_orig_boot_order")
    if not (
        isinstance(saved_boot, list) and all(isinstance(p, str) for p in saved_boot)
    ):
        saved_boot = []
    inputs = LparResidueInputs(
        system_name=str(config.get("system_name") or ""),
        lpar_name=str(config.get("lp3_name") or ""),
        vios_uuid=artifacts.get("vios_uuid"),
        vios_partition_id=artifacts.get("vios_partition_id"),
        # A document written before #1347 names the repository's group `vg_uuid`.
        vg_uuid=artifacts.get("vmedia_vg_uuid") or artifacts.get("vg_uuid"),
        # Only names the run created: the configured ISO name may be an operator's,
        # and so may a name an older arm recorded.
        iso_names=frozenset(
            name
            for name in (
                artifacts.get("vmedia_iso_name"),
                artifacts.get("vmedia_blank_name"),
                *(changes or []),
                # A finished release run clears its record, and so does a damaged one.
                *(name for _, name, _ in made),
            )
            if is_run_media_name(name, str(config.get("iso_media_name") or ""))
        ),
        vmedia_ran=bool(MEDIA_SUBTASKS & set(subtasks)),
        provisioned=bool(
            recorded_calls(document, {14}, {"hmc_provision_lpar", "hmc_delete_lpar"})
        ),
        repository_owned=owned,
        repository_pending=pending,
        powered_on=artifacts.get("vmedia_powered_on") is True
        or bool(
            recorded_calls(
                document, {20, vmedia_media_change.SUBTASK}, {"hmc_power_on_lpar"}
            )
        ),
        boot_written=bool(saved_boot)
        or bool(recorded_calls(document, {20, 22}, {"hmc_set_lpar_boot_order"})),
        boot_baseline=_boot_baseline(document, saved_boot),
        storage_ran=bool(
            {storage_lifecycle.SUBTASK, storage_resize.SUBTASK} & set(subtasks)
        ),
        media_change_vtds=_media_change_vtds(document),
        scratch_vg_ran=storage_volume_group.SUBTASK in subtasks
        or artifacts.get("storage_volume_group_name") is not None,
        scratch_vg_pending=artifacts.get("storage_volume_group_name"),
        volume_group=str(config.get("vdisk_volume_group_name") or ""),
        damage=damage,
    )
    return inputs if inputs.applies else None


def _required(value: Any, field: str, purpose: str) -> Any:
    if not value:
        raise StateUnreadable(
            f"the document records no {field}, needed to read {purpose}"
        )
    return value


def _q(value: object) -> str:
    return shlex.quote(str(value))


def _optical_client(row) -> str | None:
    partition = row.get("AssociatedLogicalPartition") if isinstance(row, dict) else None
    href = partition.get("href") if isinstance(partition, dict) else None
    if not isinstance(href, str) or not href.isprintable() or " " in href:
        return None
    try:
        client = mapping_lpar_uuid(row)
    except ValueError:  # malformed URL
        return None
    return client if client is not None and is_uuid(client) else None


def _optical_selector(rows: list) -> str:
    """Bind later advice to the one original client even if its name is reused."""
    first = _optical_client(rows[0])
    if first is not None:
        for row in rows[1:]:
            client = _optical_client(row)
            if client is None or resource_uuid_key(client) != resource_uuid_key(first):
                break
        else:
            return first
    raise StateUnreadable(
        "cannot identify one optical client. Inspect the optical mappings before taking action."
    )


def _optical_target(entry) -> str | None:
    target = entry.get("TargetDevice")
    device = (
        target.get("VirtualOpticalTargetDevice") if isinstance(target, dict) else None
    )
    name = leaf_text(device.get("TargetName")) if isinstance(device, dict) else None
    return (
        name
        if isinstance(name, str) and storage_lifecycle.LISTING_NAME.fullmatch(name)
        else None
    )


async def _read_optical_mappings(call, inputs: LparResidueInputs, mounted) -> None:
    """Record mounted media for comparison with later disk observations."""
    if not inputs.vmedia_ran:
        return
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "optical mappings")
    status, data = await call(
        "hmc_list_optical_mappings",
        vios_name_or_uuid=vios,
        lpar_name_or_uuid=inputs.lpar_name,
        system_name_or_uuid=inputs.system_name,
    )
    if status != "PASS" or not isinstance(data, list):
        raise StateUnreadable(
            f"could not list optical mappings for {inputs.lpar_name} ({status})"
        )
    selector = (
        _optical_selector(data) if inputs.storage_ran and data else inputs.lpar_name
    )
    identities = [_mapping_identity(entry) for entry in data]
    if None in identities:
        raise StateUnreadable(
            f"an optical mapping for {inputs.lpar_name} names no partition or media"
        )
    for entry, (_, media) in zip(
        data, cast(list[tuple[str, str]], identities), strict=True
    ):
        if media in inputs.iso_names:
            _, targets = mounted.setdefault(media, (selector, set()))
            targets.add(_optical_target(entry))


def _mounted_finding(inputs, mounted, disputed) -> Finding:
    vios = inputs.vios_uuid
    return Finding(
        "optical mapping left",
        f"{', '.join(sorted(mounted))} is still mounted to {inputs.lpar_name} from VIOS {vios}",
        "; ".join(
            _INSPECT
            if inputs.storage_ran
            and (None in targets or disputed.intersection(targets))
            else f"hmcpctl storage unmount-optical-media {_q(vios)} --lpar {_q(selector)} "
            f"--name {_q(media)} --system {_q(inputs.system_name)}"
            for media, (selector, targets) in sorted(mounted.items())
        ),
    )


def _adapter_slots_toward(listing: str, lpar_name: str) -> list[str]:
    """Slots of the listed server adapters whose client is *lpar_name*."""
    text = listing.strip()
    if not text or text == HMC_NO_RESULTS:
        return []
    slots = []
    for line in text.splitlines():
        fields = line.strip().split(",")
        if len(fields) < 2 or not fields[0].isdigit():
            raise StateUnreadable(f"unexpected server adapter row {line!r}")
        if fields[1] == lpar_name:
            slots.append(fields[0])
    return slots


async def _unmapped_server_adapters(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether a VIOS server adapter toward the test partition has no mapping.

    A mapping names its adapter (`vhost0`), the listing its slot, so the two are
    compared by count. REST shows an unmapped adapter as a mapping holding only its
    `ServerAdapter`, with no partition link, so the partition's mappings never include
    it and a join would need the slot the projection does not carry (#1250).
    """
    if not (inputs.vmedia_ran or inputs.provisioned or inputs.storage_ran):
        return None
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "server adapters")
    vios_id = inputs.vios_partition_id
    if type(vios_id) is not int:
        raise StateUnreadable(
            "the document records no integer artifacts.vios_partition_id, "
            "needed to list server adapters"
        )
    status, listing = await call(
        "hmc_run_command",
        cmd=scsi_adapter_listing(inputs.system_name, "lpar_ids", vios_id),
    )
    if status != "PASS" or not isinstance(listing, str):
        raise StateUnreadable(
            f"could not list server adapters on VIOS {vios_id} ({status})"
        )
    slots = _adapter_slots_toward(listing, inputs.lpar_name)
    status, mappings = await call(
        "hmc_list_storage_mappings",
        vios_name_or_uuid=vios,
        lpar_name_or_uuid=inputs.lpar_name,
        system_name_or_uuid=inputs.system_name,
    )
    if status != "PASS" or not isinstance(mappings, list):
        raise StateUnreadable(
            f"could not list storage mappings for {inputs.lpar_name} ({status})"
        )
    ids = [entry.get("id") if isinstance(entry, dict) else None for entry in mappings]
    compare = (
        f"compare slots {', '.join(slots) or '(none)'} with `hmcpctl storage "
        f"list-mappings {_q(vios)} --lpar {_q(inputs.lpar_name)} "
        f"--system {_q(inputs.system_name)}`"
    )
    if any(not isinstance(id_, str) or "/" not in id_ for id_ in ids):
        raise StateUnreadable(
            f"a storage mapping for {inputs.lpar_name} names no server adapter; {compare}"
        )
    mapped = {id_.split("/", 1)[0] for id_ in cast(list[str], ids)}
    if len(slots) == len(mapped):
        return None
    if len(slots) < len(mapped):
        # A mapped adapter the listing does not name for this partition would
        # cancel out an unmapped one, so the count cannot say which is which.
        raise StateUnreadable(
            f"{len(mapped)} mapped server adapter(s) toward {inputs.lpar_name} but "
            f"{len(slots)} listed for it; {compare}"
        )
    return Finding(
        "unmapped server adapter",
        f"VIOS {vios_id} has {len(slots)} vSCSI server adapter(s) toward "
        f"{inputs.lpar_name} (slots {', '.join(slots)}) but {len(mapped)} mapped",
        f"{compare}; remove each unmapped one with `chhwres -r virtualio --rsubtype "
        f"scsi -m {_q(inputs.system_name)} -o r --id {vios_id} -s <slot>`",
    )


async def _empty_optical_target_left(
    call, inputs: LparResidueInputs, disputed
) -> Finding | None:
    """Whether ST71 left a virtual optical device with no medium loaded (#1284).

    The optical listing keeps only media-backed mappings and the adapter count treats
    the device as mapping its adapter, so neither class above sees an empty device.
    """
    if not inputs.media_change_vtds:
        return None
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "storage mappings")
    vios_id = inputs.vios_partition_id
    if type(vios_id) is not int:
        raise StateUnreadable(
            "the document records no integer artifacts.vios_partition_id, "
            "needed to name an empty optical device's removal"
        )
    status, mappings = await call(
        "hmc_list_storage_mappings",
        vios_name_or_uuid=vios,
        lpar_name_or_uuid=inputs.lpar_name,
        system_name_or_uuid=inputs.system_name,
    )
    if status != "PASS" or not isinstance(mappings, list):
        raise StateUnreadable(
            f"could not list storage mappings for {inputs.lpar_name} ({status})"
        )
    empty = sorted(
        entry["id"].split("/", 1)[1]
        for entry in mappings
        if isinstance(entry, dict)
        and isinstance(entry.get("id"), str)
        and "/" in entry["id"]
        and "backing_kind" in entry
        and entry["backing_kind"] is None
        and (not inputs.storage_ran or "backing_name" in entry)
        and entry.get("backing_name") is None
        and entry["id"].split("/", 1)[1] in inputs.media_change_vtds
    )
    if not empty:
        return None
    return Finding(
        "empty optical target left",
        f"{', '.join(empty)} on VIOS {vios} maps {inputs.lpar_name} with no medium",
        "; ".join(
            _INSPECT
            if target in disputed
            else f"viosvrcmd -m {_q(inputs.system_name)} --id {vios_id} "
            f"-c {_q(f'rmvdev -vtd {target}')}"
            for target in empty
        ),
    )


async def _repository_there(call, inputs: LparResidueInputs, vg: Any) -> bool:
    """Whether volume group *vg* of the run's VIOS holds a media repository."""
    purpose = "the media repository; look in every volume group of the VIOS by hand"
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", purpose)
    vg = _required(isinstance(vg, str) and vg, "artifacts.vmedia_vg_uuid", purpose)
    status, data = await call(
        "hmc_get_media_repository",
        vios_name_or_uuid=vios,
        vg_uuid=vg,
        system_name_or_uuid=inputs.system_name,
    )
    if status != "PASS":
        raise StateUnreadable(f"could not read the media repository in {vg} ({status})")
    return bool(data)


async def _repository_left(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether the media repository this run owned is still there."""
    vios, vg = inputs.vios_uuid, inputs.vg_uuid
    if not inputs.repository_owned or not await _repository_there(call, inputs, vg):
        return None
    where = f"{_q(vios)} --vg {_q(vg)}"
    system = f"--system {_q(inputs.system_name)}"
    return Finding(
        "media repository left",
        f"the repository the run created in volume group {vg} on VIOS {vios} "
        "still exists",
        f"hmcpctl storage list-optical-media {where} {system}; "
        f"hmcpctl storage delete-media {where} --name <each ISO> {system}; "
        f"hmcpctl storage delete-media-repo {where} {system}",
    )


async def _repository_unconfirmed(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether a repository exists where a create of the run gave no clear success."""
    vios, vg = inputs.vios_uuid, inputs.repository_pending
    if vg is None or not await _repository_there(call, inputs, vg):
        return None
    return Finding(
        "media repository unconfirmed",
        f"volume group {vg} on VIOS {vios} has a media repository, and the file does not "
        "show that it is the run's. A create that failed or was interrupted may have made "
        "it, or it was made after the run",
        f"hmcpctl storage list-optical-media {_q(vios)} --vg {_q(vg)} "
        f"--system {_q(inputs.system_name)}; find out who made it before you delete it",
    )


async def _run_media_left(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether a medium the run created is still in the repository."""
    if not (inputs.vmedia_ran and inputs.iso_names):
        return None
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "the run's media")
    vg = _required(inputs.vg_uuid, "artifacts.vmedia_vg_uuid", "the run's media")
    status, data = await call(
        "hmc_list_optical_media",
        vios_name_or_uuid=vios,
        vg_uuid=vg,
        system_name_or_uuid=inputs.system_name,
    )
    names = (
        [entry.get("name") for entry in data if isinstance(entry, dict)]
        if (status == "PASS" and isinstance(data, list))
        else None
    )
    if names is None:
        raise StateUnreadable(f"could not list the media in {vg} ({status})")
    left = sorted(inputs.iso_names & set(names))
    if not left:
        return None
    return Finding(
        "run media left",
        f"{', '.join(left)} created by the run is still in volume group {vg} on "
        f"VIOS {vios}",
        "; ".join(
            f"hmcpctl storage delete-media {_q(vios)} --vg {_q(vg)} --name {_q(name)} "
            f"--system {_q(inputs.system_name)}"
            for name in left
        ),
    )


_INSPECT = "Inspect the device and verify ownership independently before taking action."


def _observe_disk(row, complete, pairs, disputed):
    name, key = row.get("backing_name"), row.get("id")
    match = storage_lifecycle.is_run_disk_name(name)
    if match:
        identity = storage_lifecycle._mapping_id(key) or "unknown target"
        pairs.add((identity, name))
    if (match or not complete) and isinstance(key, str):
        disputed.add(key.rsplit("/", 1)[-1].strip())


def _observe_medium(row, complete, mounted, unaccounted, unidentified):
    """Unmount resolves the exact image again within the selected client."""
    value = row.get("lpar_uuid")
    client = (
        resource_uuid_key(value) if isinstance(value, str) and is_uuid(value) else None
    )
    name = row.get("backing_name")
    if not storage_lifecycle._readable_backing_name(name):
        if row.get("backing_kind") == "VirtualOpticalMedia":
            unidentified.add(client)
        return
    if name not in mounted:
        return
    selector, targets = mounted[name]
    if client is not None:
        if client != resource_uuid_key(selector):
            return
        unaccounted.discard(name)
    targets.add(row["id"].split("/", 1)[1] if complete else None)


def _observe_mappings(rows, pairs, disputed, mounted, unread):
    """A later read can add evidence but cannot invalidate an earlier sighting."""
    incomplete = False
    unidentified: set[str | None] = set()
    unaccounted = set(mounted)
    for row in rows:
        complete = storage_lifecycle._mapping_complete(row)
        incomplete |= not complete
        if not isinstance(row, dict):
            continue
        _observe_disk(row, complete, pairs, disputed)
        if not complete or row.get("backing_kind") == "VirtualOpticalMedia":
            _observe_medium(row, complete, mounted, unaccounted, unidentified)
    for name in unaccounted:
        selector, targets = mounted[name]
        if None in unidentified or resource_uuid_key(selector) in unidentified:
            targets.add(None)
    if incomplete:
        unread.append("incomplete storage mapping identity or backing")


async def _read_disk_mappings(call, inputs: LparResidueInputs) -> None:
    """Read VIOS-wide mappings even when the partition no longer lists the target."""
    if not inputs.storage_ran:
        return
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "storage mappings")
    status, data = await call(
        "hmc_list_storage_mappings",
        vios_name_or_uuid=vios,
        system_name_or_uuid=inputs.system_name,
    )
    if status != "PASS" or not isinstance(data, list):
        raise StateUnreadable(f"could not list storage mappings on {vios} ({status})")


async def _run_disk_left(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether a run-named volume is still in the configured volume group."""
    if not inputs.storage_ran:
        return None
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "logical volumes")
    vios_id = inputs.vios_partition_id
    group = inputs.volume_group
    if type(vios_id) is not int or not all(
        storage_lifecycle.LISTING_NAME.fullmatch(name)
        for name in (inputs.system_name, group)
    ):
        raise StateUnreadable(
            "the document records no integer artifacts.vios_partition_id, or a "
            "system or volume-group name the read-only listing cannot carry"
        )
    status, listing = await call(
        "hmc_run_command",
        cmd=storage_lifecycle.volume_listing(inputs.system_name, vios_id, group),
    )
    names, complete = storage_lifecycle._selected_volumes(
        listing if status == "PASS" else None, group
    )
    left = sorted(name for name in names if storage_lifecycle.is_run_disk_name(name))
    finding = (
        Finding(
            "run disk left",
            f"{', '.join(left)} in volume group {group} on VIOS {vios}",
            _INSPECT,
        )
        if left
        else None
    )
    if not complete:
        raise StateUnreadable(
            f"could not list the volumes in {group} ({status})",
            [finding] if finding else [],
        )
    return finding


async def _partition_running(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether ST20 left the test partition running after its boot probe."""
    if not inputs.powered_on:
        return None
    status, state = await call(
        "hmc_get_lpar_state",
        system_name_or_uuid=inputs.system_name,
        lpar_name_or_uuid=inputs.lpar_name,
    )
    if status != "PASS" or not isinstance(state, str):
        raise StateUnreadable(
            f"could not read the state of {inputs.lpar_name} ({status})"
        )
    # REST's PartitionState is lower case ("not activated"); only the CLI title-cases it.
    if state.strip().lower() == NOT_ACTIVATED.lower():
        return None
    return Finding(
        "test partition running",
        f"{inputs.lpar_name} on {inputs.system_name} is {state!r}; ST20 powered it "
        f"on and its cleanup leaves it {NOT_ACTIVATED}",
        f"hmcpctl lpars power-off {_q(inputs.lpar_name)} --system "
        f"{_q(inputs.system_name)} --immediate --yes",
    )


async def _boot_string_drift(call, inputs: LparResidueInputs) -> Finding | None:
    """Whether the pending boot string differs from the one the run captured."""
    if not inputs.boot_written:
        return None
    baseline = inputs.boot_baseline
    if not baseline:
        raise StateUnreadable(
            f"the run wrote the boot order of {inputs.lpar_name} but the document "
            "records no baseline to compare with"
        )
    status, data = await call(
        "hmc_read_lpar_boot_order",
        system_name_or_uuid=inputs.system_name,
        lpar_name_or_uuid=inputs.lpar_name,
    )
    observed = data.get("pending_boot_string") if isinstance(data, dict) else None
    if (
        status != "PASS"
        or not isinstance(data, dict)
        or not isinstance(observed or "", str)
    ):
        raise StateUnreadable(
            f"could not read the boot order of {inputs.lpar_name} ({status})"
        )
    if (observed or "").split() == baseline.split():
        return None
    return Finding(
        "boot string drift",
        f"pending boot string of {inputs.lpar_name} is {observed!r}, not the "
        f"captured baseline {baseline!r}",
        f"hmcpctl lpars set-boot-order {_q(inputs.system_name)} "
        f"{_q(inputs.lpar_name)} {' '.join(_q(path) for path in baseline.split())}",
    )


async def _run_volume_group_left(call, inputs: LparResidueInputs) -> Finding | None:
    if not inputs.scratch_vg_ran:
        return None
    pending = inputs.scratch_vg_pending
    if pending is not None and not storage_volume_group.is_run_group(pending):
        raise StateUnreadable("document records an invalid pending scratch group")
    vios = _required(inputs.vios_uuid, "artifacts.vios_uuid", "scratch volume groups")
    status, data = await call(
        "hmc_list_volume_groups",
        vios_name_or_uuid=vios,
        system_name_or_uuid=inputs.system_name,
    )
    names = storage_volume_group.rest_group_names(data) if status == "PASS" else None
    if names is None:
        raise StateUnreadable("could not list scratch volume groups")
    left = sorted(name for name in names if storage_volume_group.is_run_group(name))
    if not left and pending is None:
        return None
    return Finding(
        "run volume group left" if left else "scratch group restoration unconfirmed",
        f"{', '.join(left) or pending} on VIOS {vios}; "
        + (
            f"baseline restoration for pending {pending} remains unconfirmed"
            if pending
            else "group remains listed"
        ),
        "compare the durable run and private before/after snapshots with independent "
        "PV/group reads; follow ST42 cleanup guards before removal; do not retry create "
        "or repair physical-volume metadata automatically",
    )


async def check_test_partition(call, inputs: LparResidueInputs) -> list[Finding]:
    """Read independent classes in order and resolve advice after the final read."""
    findings: list[Finding] = []
    unread: list[str] = [inputs.damage] if inputs.damage else []
    pairs: set[tuple[str, str]] = set()
    disputed: set[str] = set()
    mounted: dict[str, tuple[str, set[str | None]]] = {}

    async def observed(tool, **args):
        status, data = await call(tool, **args)
        if (
            inputs.storage_ran
            and tool == "hmc_list_storage_mappings"
            and status == "PASS"
            and isinstance(data, list)
        ):
            _observe_mappings(data, pairs, disputed, mounted, unread)
        return status, data

    async def check(check_one, **args):
        try:
            finding = await check_one(observed, inputs, **args)
        except StateUnreadable as unreadable:
            unread.append(str(unreadable))
            findings.extend(unreadable.findings)
        else:
            if finding:
                findings.append(finding)

    await check(_partition_running)
    optical_index = len(findings)
    await check(_read_optical_mappings, mounted=mounted)
    await check(_run_media_left)
    disk_index = len(findings)
    await check(_read_disk_mappings)
    await check(_run_disk_left)
    await check(_run_volume_group_left)
    await check(_unmapped_server_adapters)
    await check(_repository_left)
    await check(_repository_unconfirmed)
    await check(_boot_string_drift)
    await check(_empty_optical_target_left, disputed=disputed)

    if pairs:
        detail = "; ".join(f"{name} observed as {key}" for key, name in sorted(pairs))
        findings.insert(
            disk_index,
            Finding(
                "run disk mapping left",
                f"{detail} on VIOS {inputs.vios_uuid}",
                _INSPECT,
            ),
        )
    if mounted:
        findings.insert(optical_index, _mounted_finding(inputs, mounted, disputed))
    if unread:
        raise StateUnreadable("; ".join(unread), findings)
    return findings
