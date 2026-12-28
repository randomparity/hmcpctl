"""Offline pilot proof; synthetic labs, native layout from test_storage_growth.LSVG."""

import argparse
import dataclasses
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, call

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
import check_volume_groups as pilot

from hmcpctl import api

SHA = "a" * 40
SYSTEM = "11111111-1111-1111-1111-111111111111"
VIOS = "2222222a-2222-2222-2222-222222222222"
GROUP = "33333333-3333-3333-3333-333333333333"


@pytest.fixture(
    params=[("lab-alpha", "frame-a", "io-a", 3), ("lab-bravo", "frame b", "io-b", 7)]
)
def lab(request, monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith("HMC_") or name.upper() in pilot.OVERRIDES:
            monkeypatch.delenv(name)
    profile, system, vios, number = request.param
    # The second lab has different resource UUIDs, not only different names.
    shift = 0 if number == 3 else 4
    identities = [str(int(n[0]) + shift) + n[1:] for n in (SYSTEM, VIOS, GROUP)]
    system_id, vios_id, group_id = identities
    cfg = api.HMCConfig.from_mapping(
        {
            "host": profile + ".example",
            "user": "tester",
            "password": "synthetic",  # pragma: allowlist secret - offline fixture only
            "verify_ssl": True,
            "port": 443,
        }
    )
    args = argparse.Namespace(
        profile=profile, system=system, vios=vios, hmc_host=cfg.host, approve_read=True
    )
    monkeypatch.setattr(pilot, "load_profile", MagicMock(return_value=cfg))
    monkeypatch.setattr(pilot, "tested_commit", lambda: SHA)
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(api, "HMCClient", constructor)
    snapshot = api.ResourceSnapshot(system_id, system, "operating", {})
    partition = api.ResourceSnapshot(
        vios_id,
        vios,
        "running",
        {
            "Resource": {
                "PartitionID": str(number)
                if number == 3
                else {"@attrs": {"kb": "ROR"}, "text": str(number)}
            }
        },
        system_id,
    )
    monkeypatch.setattr(api, "get_system", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        api, "list_vios", AsyncMock(return_value=api.ResourceListing((partition,), ()))
    )
    group = api.VolumeGroup(group_id, "rootvg", 558.5, 448.5, None)
    monkeypatch.setattr(api, "list_volume_groups", AsyncMock(return_value=(group,)))
    outputs = [
        f"{system_id},{system}\n",
        f"{vios_id},{vios},{number},vioserver\n",
        "rootvg\n",
        (
            "VOLUME GROUP: rootvg  VG IDENTIFIER: synthetic\n"
            "VG STATE: active  PP SIZE: 512 megabyte(s)\n"
            "VG PERMISSION: read/write  TOTAL PPs: 1117 (571904 megabytes)\n"
            "MAX LVs: 1024  FREE PPs: 897 (459264 megabytes)\n"
        ),
    ]
    native = AsyncMock(side_effect=outputs)
    monkeypatch.setattr(pilot, "run_hmc_command", native)
    return args, cfg, outputs, native, constructor


def invocation(args):
    return [
        "--profile",
        args.profile,
        "--system",
        args.system,
        "--vios",
        args.vios,
        "--hmc-host",
        args.hmc_host,
        "--approve-read",
    ]


def test_pass(lab, capsys):
    args, cfg, _, native, constructor = lab
    assert pilot.main(invocation(args)) == 0
    assert (
        capsys.readouterr().out
        == f"storage.list_volume_groups commit={SHA} PASS cleanup=not-needed\n"
    )
    constructor.assert_called_once_with(cfg)
    quoted = {"frame-a": "frame-a", "frame b": "'frame b'"}[args.system]
    number = {"io-a": 3, "io-b": 7}[args.vios]
    prefix = f"viosvrcmd -m {quoted} --id {number} -c "
    commands = [
        "lssyscfg -r sys -F uuid,name",
        f"lssyscfg -r lpar -m {quoted} -F uuid,name,lpar_id,lpar_env",
        prefix + "lsvg",
        prefix + "'lsvg rootvg'",
    ]
    assert native.await_args_list == [
        call(cfg, command, include_stderr=True, max_output_bytes=1048576)
        for command in commands
    ]
    api.list_volume_groups.assert_awaited_once_with(
        constructor.return_value,
        api.list_vios.return_value.entries[0].uuid,
        system_name_or_uuid=api.get_system.return_value.uuid,
    )


def test_uuid_shaped_vios_name_uses_verified_identity(lab):
    args, _, outputs, native, constructor = lab
    old = args.vios
    args.vios = SYSTEM
    listing = api.list_vios.return_value
    row = dataclasses.replace(listing.entries[0], name=args.vios)
    api.list_vios.return_value = dataclasses.replace(listing, entries=(row,))
    outputs[1] = outputs[1].replace(old, args.vios)
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 0
    api.list_volume_groups.assert_awaited_once_with(
        constructor.return_value, row.uuid, system_name_or_uuid=row.system_uuid
    )


@pytest.mark.parametrize(
    "name",
    [
        "HMC_HOST",
        "hMc_PrOfIlE",
        "HMC_PASSWORD",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SSLKEYLOGFILE",
        "https_proxy",
        "ALL_PROXY",
        "HTTP_PROXY",
    ],
)
def test_overrides_fail_before_profile_or_connection(lab, monkeypatch, name, capsys):
    args, _, _, native, constructor = lab
    monkeypatch.setenv(name, "private-override")
    assert pilot.main(invocation(args)) == 2
    pilot.load_profile.assert_not_called()
    constructor.assert_not_called()
    native.assert_not_awaited()
    assert "private-override" not in str(capsys.readouterr())


@pytest.mark.parametrize("problem", ["host", "tls", "ssh", "approval", "profile-error"])
def test_preconditions(lab, problem):
    args, cfg, _, _, constructor = lab
    if problem == "host":
        args.hmc_host = "other.example"
    elif problem in {"tls", "ssh"}:
        setattr(cfg, "verify_ssl" if problem == "tls" else "ssh_verify_host_key", False)
    elif problem == "approval":
        args.approve_read = False
    else:
        pilot.load_profile.side_effect = RuntimeError("private-profile")
    assert (
        pilot.main(invocation(args)[:-1] if not args.approve_read else invocation(args))
        == 2
    )
    constructor.assert_not_called()


@pytest.mark.parametrize(
    "shape", ["attribute-only", "nested", "attrs-type", "text-type", "empty-attrs"]
)
def test_rest_partition_id_requires_real_scalar(lab, shape):
    args, _, outputs, native, _ = lab
    text = outputs[1].split(",")[2]
    values = {
        "attribute-only": {"text": text},
        "nested": {"@attrs": {"kb": "ROR"}, "text": text, "Nested": text},
        "attrs-type": {"@attrs": {"kb": None}, "text": text},
        "text-type": {"@attrs": {"kb": "ROR"}, "text": {"Nested": text}},
        "empty-attrs": {"@attrs": {}, "text": text},
    }
    listing = api.list_vios.return_value
    row = dataclasses.replace(
        listing.entries[0], raw={"Resource": {"PartitionID": values[shape]}}
    )
    api.list_vios.return_value = dataclasses.replace(listing, entries=(row,))
    assert pilot.main(invocation(args)) == 1
    native.assert_not_awaited()


@pytest.mark.parametrize("column", [0, 1, 2, 3])
def test_quoted_native_line_breaks_cannot_join_identity(lab, column):
    args, _, outputs, native, _ = lab
    row = outputs[1].strip().split(",")
    value = row[column]
    row[column] = f'"{value[:1]}\n{value[1:]}"'
    outputs[1] = ",".join(row) + "\n"
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    assert all("viosvrcmd" not in item.args[1] for item in native.await_args_list)


@pytest.mark.parametrize(
    "problem",
    [
        "system",
        "parent",
        "vios",
        "vios-duplicate",
        "unreadable",
        "id-missing",
        "id-swapped",
        "id-duplicate",
        "role",
        "native-system",
    ],
)
def test_wrong_targets_never_issue_vios_command(lab, problem):
    args, _, outputs, native, _ = lab
    listing = api.list_vios.return_value
    row = listing.entries[0]
    if problem == "system":
        api.get_system.return_value = None
    elif problem in {"parent", "vios", "id-missing"}:
        changes = {
            "parent": {"system_uuid": GROUP},
            "vios": {"name": "other"},
            "id-missing": {"raw": {"Resource": {}}},
        }[problem]
        api.list_vios.return_value = dataclasses.replace(
            listing, entries=(dataclasses.replace(row, **changes),)
        )
    elif problem == "vios-duplicate":
        api.list_vios.return_value = dataclasses.replace(listing, entries=(row, row))
    elif problem == "unreadable":
        api.list_vios.return_value = dataclasses.replace(
            listing, unreadable_systems=("unreadable",)
        )
    elif problem == "id-swapped":
        outputs[1] = outputs[1].replace(",3,", ",4,").replace(",7,", ",8,")
    elif problem == "id-duplicate":
        outputs[1] += outputs[1].replace(args.vios, "other")
    elif problem == "role":
        outputs[1] = outputs[1].replace("vioserver", "aixlinux")
    else:
        outputs[0] = outputs[0].replace(api.get_system.return_value.uuid, GROUP)
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    assert all("viosvrcmd" not in call.args[1] for call in native.await_args_list)


def test_native_system_mismatch_stops_before_partition_read(lab):
    args, _, outputs, native, _ = lab
    outputs[0] = outputs[0].replace(api.get_system.return_value.uuid, GROUP)
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    assert native.await_count == 1


@pytest.mark.parametrize("collision", ["leading-zero-id", "uuid-alias"])
def test_native_identity_collisions_fail_before_vios(lab, collision):
    args, _, outputs, native, _ = lab
    row = outputs[1].strip().split(",")
    other = row.copy()
    other[1] = "other"
    if collision == "leading-zero-id":
        other[0], other[2] = GROUP, "0" + row[2]
    else:
        other[0], other[2] = row[0].upper(), str(int(row[2]) + 1)
    outputs[1] += ",".join(other) + "\n"
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    assert all("viosvrcmd" not in call.args[1] for call in native.await_args_list)


@pytest.mark.parametrize("problem", ["empty", "duplicate", "uuid-duplicate"])
def test_incomplete_or_duplicate_groups(lab, problem):
    args, _, outputs, native, _ = lab
    group = api.list_volume_groups.return_value[0]
    if problem == "empty":
        api.list_volume_groups.return_value = ()
    else:
        name = group.name if problem == "duplicate" else "datavg"
        api.list_volume_groups.return_value = (
            group,
            dataclasses.replace(group, name=name),
        )
        if problem == "uuid-duplicate":
            outputs[2] = "rootvg datavg\n"
            outputs.append(outputs[3].replace("rootvg", "datavg"))
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    if problem == "uuid-duplicate":
        assert native.await_count == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("capacity_gib", None),
        ("free_space_gib", None),
        ("free_space_gib", -1),
        ("capacity_gib", float("nan")),
        ("capacity_gib", float("inf")),
        ("capacity_gib", True),
        ("free_space_gib", 900),
        ("free_space_gib", 448),
        ("free_space_diagnostic", "unreadable"),
    ],
)
def test_bad_facade_capacity(lab, field, value):
    args, _, _, _, _ = lab
    group = api.list_volume_groups.return_value[0]
    api.list_volume_groups.return_value = (
        dataclasses.replace(group, **{field: value}),
    )
    assert pilot.main(invocation(args)) == 1


@pytest.mark.parametrize(
    "problem",
    ["duplicate", "empty", "units", "field-duplicate", "unreadable", "stderr"],
)
def test_bad_native_inventory(lab, problem, capsys):
    args, _, outputs, native, _ = lab
    if problem == "duplicate":
        outputs[2] += outputs[2]
    elif problem == "empty":
        outputs[2] = ""
    elif problem == "units":
        outputs[3] = outputs[3].replace("megabyte(s)", "gigabyte(s)")
    elif problem == "field-duplicate":
        outputs[3] += "FREE PPs: unreadable\n"
    elif problem == "unreadable":
        outputs[3] = "private-error"
    else:
        outputs[3] += "[stderr]\nprivate-error"
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1
    assert "private-error" not in str(capsys.readouterr())


@pytest.mark.parametrize(
    ("error", "exit_code"),
    [(TimeoutError("private-error"), 1), (KeyboardInterrupt(), 130)],
)
def test_external_failure_is_private(lab, capsys, error, exit_code):
    args, _, _, native, _ = lab
    native.side_effect = error
    assert pilot.main(invocation(args)) == exit_code
    assert "private-error" not in str(capsys.readouterr())


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("VOLUME GROUP: rootvg", "VOLUME GROUP: other"),
        ("512 megabyte(s)", "0 megabyte(s)"),
        ("571904 megabytes", "571905 megabytes"),
        ("897 (459264 megabytes)", "1118 (572416 megabytes)"),
        ("rootvg\n", "bad;name\n"),
    ],
)
def test_invalid_native_values(lab, before, after):
    args, _, outputs, native, _ = lab
    native.side_effect = [output.replace(before, after) for output in outputs]
    assert pilot.main(invocation(args)) == 1


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("FREE PPs:", "NOT FREE PPs:"),
        ("TOTAL PPs:", "NOT TOTAL PPs:"),
        ("VOLUME GROUP:", "NOT VOLUME GROUP:"),
        ("PP SIZE:", "NOT PP SIZE:"),
        ("megabytes)", "megabytes)x"),
        ("FREE PPs: 897", "FREE PPs:\n897"),
        ("PP SIZE: 512", "PP SIZE:\n512"),
    ],
)
def test_native_fields_need_complete_line_boundaries(lab, before, after):
    args, _, outputs, native, _ = lab
    outputs[3] = outputs[3].replace(before, after)
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1


@pytest.mark.parametrize(
    ("amount", "native_total"),
    [
        (558.5000001, None),
        (1048576.0009765625, "2097152 (1073741824 megabytes)"),
    ],
)
def test_representable_capacity_disagreements_fail(lab, amount, native_total):
    args, _, outputs, native, _ = lab
    group = api.list_volume_groups.return_value[0]
    api.list_volume_groups.return_value = (
        dataclasses.replace(group, capacity_gib=amount),
    )
    if native_total:
        outputs[3] = outputs[3].replace("1117 (571904 megabytes)", native_total)
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 1


def test_multiple_groups(lab):
    args, _, outputs, native, _ = lab
    first = api.list_volume_groups.return_value[0]
    second = dataclasses.replace(first, uuid=first.uuid[:-1] + "4", name="datavg")
    api.list_volume_groups.return_value = (first, second)
    outputs[2] = "datavg rootvg\n"
    outputs.append(outputs[3].replace("rootvg", "datavg"))
    native.side_effect = outputs
    assert pilot.main(invocation(args)) == 0

    quoted = {"frame-a": "frame-a", "frame b": "'frame b'"}[args.system]
    number = {"io-a": 3, "io-b": 7}[args.vios]
    assert [item.args[1] for item in native.await_args_list][-2:] == [
        f"viosvrcmd -m {quoted} --id {number} -c 'lsvg rootvg'",
        f"viosvrcmd -m {quoted} --id {number} -c 'lsvg datavg'",
    ]


@pytest.mark.parametrize(
    "name",
    [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_CONFIG_COUNT",
    ],
)
def test_git_selection_overrides_fail_before_git(monkeypatch, name):
    git = MagicMock(
        side_effect=[
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 0, SHA, ""),
        ]
    )
    monkeypatch.setattr(pilot.subprocess, "run", git)
    monkeypatch.setenv(name, "private-other-checkout")
    with pytest.raises(pilot.Precondition):
        pilot.tested_commit()
    git.assert_not_called()


def test_clean_commit_and_import_attribution(monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(
        pilot.subprocess,
        "run",
        MagicMock(
            side_effect=[
                subprocess.CompletedProcess([], 0, "", ""),
                subprocess.CompletedProcess([], 0, SHA, ""),
            ]
        ),
    )
    assert pilot.tested_commit() == SHA
    pilot.subprocess.run.side_effect = [
        subprocess.CompletedProcess([], 0, " M private", "")
    ]
    with pytest.raises(pilot.Precondition):
        pilot.tested_commit()
    monkeypatch.setattr(api, "__file__", "/different/api.py")
    with pytest.raises(pilot.Precondition):
        pilot.tested_commit()


def test_usage_never_echoes_arguments(capsys):
    assert pilot.main(["--unknown", "private-resource"]) == 2
    assert "private-resource" not in str(capsys.readouterr())
