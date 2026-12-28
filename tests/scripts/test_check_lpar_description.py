"""Offline owned-description round trips in two synthetic labs."""

import argparse
import asyncio
import csv
import io
import logging
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from resource_uuid_cases import INVALID_UUIDS

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))
import check_lpar_description as pilot

from hmcpctl import api

SHA = "0123456789abcdef0123456789abcdef01234567"  # pragma: allowlist secret - synthetic SHA
REAL_COMMIT = pilot.tested_commit
REAL_CLIENT = api.HMCClient


@pytest.fixture(
    params=[
        ("alpha", "frame-a", "scratch-a", "1"),
        ("bravo", "frame b", "scratch b", "5"),
    ]
)
def lab(request, monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith(("HMC_", "GIT_")) or name.upper() in pilot.OVERRIDES:
            monkeypatch.delenv(name)
    profile, system, lpar, digit = request.param
    system_uuid = digit + "111111a-1111-1111-1111-111111111111"
    lpar_uuid = digit + "222222a-2222-2222-2222-222222222222"
    config = api.HMCConfig.from_mapping(
        {
            "host": profile + ".example",
            "user": "tester",
            "password": "synthetic",  # pragma: allowlist secret - offline fixture only
            "agent_id": "pilot-owner",
            "verify_ssl": True,
            "port": 443,
        }
    )
    args = argparse.Namespace(
        profile=profile,
        system=system,
        system_uuid=system_uuid,
        lpar=lpar,
        lpar_uuid=lpar_uuid,
        hmc_host=config.host,
        approve_write=True,
    )
    prefix = "[hmcpctl owner:pilot-owner created:2026-12-28] [caller private-caller]"
    remote = SimpleNamespace(
        system_uuid=system_uuid,
        lpar_uuid=lpar_uuid,
        current=prefix + " original text  ",
        prefix=prefix,
        samples=0,
        hook=lambda _: None,
        role="aixlinux",
    )
    original = remote.current
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(api, "HMCClient", constructor)
    monkeypatch.setattr(pilot, "tested_commit", lambda: SHA)
    monkeypatch.setattr(pilot, "load_profile", MagicMock(return_value=config))

    async def system_read(*_args, **_kwargs):
        remote.samples += 1
        remote.hook(remote.samples)
        return api.ResourceSnapshot(remote.system_uuid, args.system, "operating", {})

    async def partition_read(*_args, **_kwargs):
        return api.ResourceSnapshot(
            remote.lpar_uuid, args.lpar, "running", {}, remote.system_uuid
        )

    async def description_read(*_args, **_kwargs):
        return api.LparDescription(remote.current + "\n")

    async def write(_hmc, _lpar, text, **_kwargs):
        remote.current = (
            text if text.startswith("[hmcpctl") else remote.prefix + " " + text
        )
        return api.LparDescription(remote.current)

    async def native(_config, command, **_kwargs):
        row = [remote.system_uuid, args.system]
        if "-r lpar" in command:
            row = [remote.lpar_uuid, args.lpar, remote.role, remote.current]
        buffer = io.StringIO()
        csv.writer(buffer, lineterminator="\n").writerow(row)
        return buffer.getvalue()

    monkeypatch.setattr(api, "get_system", AsyncMock(side_effect=system_read))
    monkeypatch.setattr(api, "get_lpar", AsyncMock(side_effect=partition_read))
    monkeypatch.setattr(
        api, "get_lpar_description", AsyncMock(side_effect=description_read)
    )
    monkeypatch.setattr(
        api, "set_lpar_ownership_description", AsyncMock(side_effect=write)
    )
    monkeypatch.setattr(pilot, "run_hmc_command", AsyncMock(side_effect=native))
    return SimpleNamespace(
        args=args,
        config=config,
        remote=remote,
        original=original,
        constructor=constructor,
        write=write,
        native=native,
        client=client,
    )


def invocation(args):
    result = []
    for name in ("profile", "system", "system_uuid", "lpar", "lpar_uuid", "hmc_host"):
        result.extend(["--" + name.replace("_", "-"), getattr(args, name)])
    return [*result, "--approve-write"]


def result(lab, capsys, code, outcome, cleanup):
    assert pilot.main(invocation(lab.args)) == code
    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [
        f"{operation} commit={SHA} {outcome} cleanup={cleanup}"
        for operation in ("lpar.get_description", "lpar.set_description")
    ]


@pytest.mark.parametrize("uppercase", [False, True])
def test_complete_round_trip_and_exact_selectors(lab, capsys, uppercase):
    if uppercase:
        lab.args.system_uuid = lab.args.system_uuid.upper()
        lab.args.lpar_uuid = lab.args.lpar_uuid.upper()
    previous = logging.root.manager.disable
    result(lab, capsys, 0, "PASS", "restored")
    assert logging.root.manager.disable == previous
    pilot.load_profile.assert_called_once_with(lab.args.profile)
    assert lab.remote.current == lab.original
    assert lab.remote.samples == 5
    assert api.set_lpar_ownership_description.await_args_list == [
        call(
            lab.client,
            lab.args.lpar_uuid,
            "hmcpctl description pilot " + SHA[:12],
            system_name_or_uuid=lab.args.system_uuid,
            ownership_override=False,
        ),
        call(
            lab.client,
            lab.args.lpar_uuid,
            lab.original,
            system_name_or_uuid=lab.args.system_uuid,
            ownership_override=False,
        ),
    ]
    assert api.get_system.await_args_list == [call(lab.client, lab.args.system)] * 5
    assert (
        api.get_lpar.await_args_list
        == [call(lab.client, lab.args.lpar, system_name_or_uuid=lab.args.system_uuid)]
        * 5
    )
    assert (
        api.get_lpar_description.await_args_list
        == [
            call(
                lab.client, lab.args.lpar_uuid, system_name_or_uuid=lab.args.system_uuid
            )
        ]
        * 5
    )
    assert pilot.run_hmc_command.await_args_list == [
        item
        for _ in range(5)
        for item in (
            call(
                lab.config,
                "lssyscfg -r sys -F uuid,name",
                include_stderr=True,
                max_output_bytes=1 << 20,
            ),
            call(
                lab.config,
                f"lssyscfg -r lpar -m {shlex.quote(lab.args.system)} "
                "-F uuid,name,lpar_env,description",
                include_stderr=True,
                max_output_bytes=1 << 20,
            ),
        )
    ]


@pytest.mark.parametrize(
    "option", ["profile", "system", "system_uuid", "lpar", "lpar_uuid", "hmc_host"]
)
def test_repeated_targets_refuse_before_connecting(lab, option):
    argv = [
        *invocation(lab.args),
        "--" + option.replace("_", "-"),
        getattr(lab.args, option),
    ]
    assert pilot.main(argv) == 2
    lab.constructor.assert_not_called()


@pytest.mark.parametrize(
    "name",
    [
        "HMC_PROFILE",
        "hmc_host",
        "HTTP_PROXY",
        "https_proxy",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "SSLKEYLOGFILE",
        "GIT_DIR",
    ],
)
def test_environment_override_refuses_before_connecting(lab, monkeypatch, name):
    monkeypatch.setenv(name, "private-override")
    if name == "GIT_DIR":
        monkeypatch.setattr(pilot, "tested_commit", REAL_COMMIT)
    assert pilot.main(invocation(lab.args)) == 2
    lab.constructor.assert_not_called()


@pytest.mark.parametrize("invalid", INVALID_UUIDS)
def test_invalid_approved_uuid_refuses(lab, invalid):
    lab.args.lpar_uuid = invalid
    assert pilot.main(invocation(lab.args)) == 2
    lab.constructor.assert_not_called()


@pytest.mark.parametrize("fault", ["approval", "host", "tls", "ssh", "profile"])
def test_local_preconditions(lab, fault):
    if fault == "approval":
        lab.args.approve_write = False
    elif fault == "host":
        lab.args.hmc_host = "other.example"
    elif fault == "profile":
        pilot.load_profile.side_effect = ValueError("private-profile")
    else:
        setattr(
            lab.config, "verify_ssl" if fault == "tls" else "ssh_verify_host_key", False
        )
    argv = invocation(lab.args)
    if not lab.args.approve_write:
        argv.remove("--approve-write")
    assert pilot.main(argv) == 2
    lab.constructor.assert_not_called()


@pytest.mark.parametrize("sample", [1, 2, 4])
@pytest.mark.parametrize("identity", ["system_uuid", "lpar_uuid"])
def test_agreed_identity_replacement_stops_writes(lab, capsys, sample, identity):
    def replace(number):
        if number == sample:
            setattr(lab.remote, identity, "99999999-9999-9999-9999-999999999999")

    lab.remote.hook = replace
    result(lab, capsys, 1, "FAIL", "unresolved" if sample == 4 else "not-needed")
    assert api.set_lpar_ownership_description.await_count == (1 if sample == 4 else 0)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no-owner",
        "[hmcpctl owner:foreign created:2026-12-28] x",
        "[hmcpctl owner:pilot-owner created:2026-12-28] [caller broken token] x",
        "[hmcpctl owner:pilot-owner created:2026-12-28] text [caller misplaced]",
        "[hmcpctl owner:pilot-owner created:2026-12-28] [hmcpctl owner:other created:2026-12-28]",
        "[hmcpctl owner:pilot-owner created:2026-12-28] hmcpctl description pilot old",
        "[hmcpctl owner:pilot-owner created:2026-12-28] x,y",
        "[hmcpctl owner:pilot-owner created:2026-12-28] x=y",
        '[hmcpctl owner:pilot-owner created:2026-12-28] "quoted"',
        "[hmcpctl owner:pilot-owner created:2026-12-28] nonascii-é",
        "[hmcpctl owner:pilot-owner created:2026-12-28] newline\n",
    ],
)
def test_unrestorable_or_unowned_original_refuses(lab, capsys, text):
    lab.remote.current = text
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


@pytest.mark.parametrize("fault", ["value", "caller", "unreadable", "disagreement"])
def test_postwrite_verification_failure_cannot_be_erased(lab, capsys, fault):
    def change(number):
        if number == 3:
            if fault == "unreadable":
                api.get_lpar_description.side_effect = ValueError("private-read")
            elif fault == "disagreement":
                api.get_lpar_description.side_effect = None
                api.get_lpar_description.return_value = api.LparDescription("different")
            else:
                lab.remote.current = lab.remote.current.replace(
                    "private-caller" if fault == "caller" else SHA[:12], "changed"
                )
        if number == 4:
            lab.remote.current = (
                lab.remote.prefix + " hmcpctl description pilot " + SHA[:12]
            )

    lab.remote.hook = change
    result(lab, capsys, 1, "FAIL", "unresolved")
    assert api.set_lpar_ownership_description.await_count == 1
    assert lab.remote.samples == 3


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("interrupt", [False, True])
def test_lost_temporary_reply(lab, capsys, committed, interrupt):
    async def lose(*args, **kwargs):
        if api.set_lpar_ownership_description.await_count == 1:
            if committed:
                await lab.write(*args, **kwargs)
            raise (
                asyncio.CancelledError() if interrupt else TimeoutError("private-write")
            )
        return await lab.write(*args, **kwargs)

    api.set_lpar_ownership_description.side_effect = lose
    result(
        lab,
        capsys,
        130 if interrupt else 1,
        "INTERRUPTED" if interrupt else "FAIL",
        "restored" if committed else "unresolved",
    )
    assert api.set_lpar_ownership_description.await_count == (2 if committed else 1)


def test_interruption_wins_over_failed_cleanup(lab, capsys):
    api.set_lpar_ownership_description.side_effect = asyncio.CancelledError()

    def fail(number):
        if number == 3:
            api.get_lpar_description.side_effect = ValueError("private-cleanup")

    lab.remote.hook = fail
    result(lab, capsys, 130, "INTERRUPTED", "unresolved")
    assert api.set_lpar_ownership_description.await_count == 1


@pytest.mark.parametrize("committed", [False, True])
def test_lost_restoration_reply(lab, capsys, committed):
    async def lose(*args, **kwargs):
        if api.set_lpar_ownership_description.await_count == 2:
            if committed:
                await lab.write(*args, **kwargs)
            raise TimeoutError("private-restore")
        return await lab.write(*args, **kwargs)

    api.set_lpar_ownership_description.side_effect = lose
    result(lab, capsys, 1, "FAIL", "restored" if committed else "unresolved")
    assert api.set_lpar_ownership_description.await_count == 2


def test_restore_interruption_wins_over_readback_failure(lab, capsys):
    async def interrupt(*args, **kwargs):
        if api.set_lpar_ownership_description.await_count == 2:
            api.get_lpar_description.side_effect = ValueError("private-restore-read")
            raise asyncio.CancelledError()
        return await lab.write(*args, **kwargs)

    api.set_lpar_ownership_description.side_effect = interrupt
    result(lab, capsys, 130, "INTERRUPTED", "unresolved")


@pytest.mark.parametrize("caller", [True, False])
def test_optional_caller_and_ibmi_guest(lab, capsys, caller):
    if not caller:
        lab.remote.prefix = lab.remote.prefix.split(" [caller ")[0]
        lab.remote.current = lab.remote.prefix + " original text  "
    lab.remote.role = "os400"
    original = lab.remote.current
    result(lab, capsys, 0, "PASS", "restored")
    assert lab.remote.current == original


@pytest.mark.parametrize("write", [1, 2])
def test_discrepant_acknowledgement_fails(lab, capsys, write):
    async def disagree(*args, **kwargs):
        value = await lab.write(*args, **kwargs)
        return (
            api.LparDescription("wrong")
            if api.set_lpar_ownership_description.await_count == write
            else value
        )

    api.set_lpar_ownership_description.side_effect = disagree
    result(lab, capsys, 1, "FAIL", "unresolved" if write == 1 else "restored")
    assert api.set_lpar_ownership_description.await_count == write


@pytest.mark.parametrize("sample", [2, 4, 5])
def test_drift_at_mutation_boundaries(lab, capsys, sample):
    def change(number):
        if number == sample:
            lab.remote.current = lab.remote.prefix + " external-change"

    lab.remote.hook = change
    result(lab, capsys, 1, "FAIL", "not-needed" if sample == 2 else "unresolved")
    assert api.set_lpar_ownership_description.await_count == {2: 0, 4: 1, 5: 2}[sample]


@pytest.mark.parametrize("raw", ["", "bad", "x,y,z", "[stderr]\nprivate-error"])
def test_unreadable_native_identity(lab, capsys, raw):
    pilot.run_hmc_command.side_effect = None
    pilot.run_hmc_command.return_value = raw
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


def test_duplicate_native_uuid_refuses(lab, capsys):
    text = f"{lab.args.system_uuid},{lab.args.system}\n{lab.args.system_uuid},other\n"
    pilot.run_hmc_command.side_effect = [text]
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


def test_wrong_parent(lab, capsys):
    api.get_lpar.side_effect = None
    api.get_lpar.return_value = api.ResourceSnapshot(
        lab.args.lpar_uuid,
        lab.args.lpar,
        "running",
        {},
        "99999999-9999-9999-9999-999999999999",
    )
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


def test_vios_is_not_scratch_guest(lab, capsys):
    lab.remote.role = "vioserver"
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


@pytest.mark.parametrize("token", ["x" * 65, r"caller\token"])
def test_invalid_existing_caller_stops_before_write(lab, capsys, token):
    lab.remote.prefix = lab.remote.prefix.replace("private-caller", token)
    lab.remote.current = lab.remote.prefix
    with pytest.raises(ValueError):
        pilot.prefix(lab.remote.current, lab.config.agent_id)
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


def test_valid_boundary_caller_still_refuses_oversized_field(lab, capsys):
    lab.remote.prefix = lab.remote.prefix.replace("private-caller", "x" * 64)
    lab.remote.current = lab.remote.prefix
    assert pilot.prefix(lab.remote.current, lab.config.agent_id) == lab.remote.prefix
    result(lab, capsys, 1, "FAIL", "not-needed")
    api.set_lpar_ownership_description.assert_not_called()


def test_oversized_original_refused_by_prefix_validation(lab):
    original = lab.remote.prefix.ljust(129)
    with pytest.raises(ValueError, match="129.*128"):
        pilot.prefix(original, lab.config.agent_id)


def test_literal_stderr_text_round_trip(lab, capsys):
    lab.remote.current = lab.remote.prefix + " literal [stderr] data"
    original = lab.remote.current
    result(lab, capsys, 0, "PASS", "restored")
    assert lab.remote.current == original


@pytest.mark.parametrize(
    ("prefix_length", "original_length", "temporary_length", "allowed"),
    [
        (88, 104, 127, True),
        (89, 128, 128, True),
        (65, 129, 104, False),
        (90, 128, 129, False),
    ],
)
def test_complete_field_limits(
    lab, capsys, *, prefix_length, original_length, temporary_length, allowed
):
    caller_length = len("private-caller") + prefix_length - len(lab.remote.prefix)
    lab.remote.prefix = lab.remote.prefix.replace("private-caller", "x" * caller_length)
    original = lab.remote.prefix + " " * (original_length - prefix_length)
    lab.remote.current = original
    temporary = lab.remote.prefix + " hmcpctl description pilot " + SHA[:12]
    assert len(lab.remote.prefix) == prefix_length
    assert len(original) == original_length
    assert len(temporary) == temporary_length
    result(
        lab,
        capsys,
        0 if allowed else 1,
        "PASS" if allowed else "FAIL",
        "restored" if allowed else "not-needed",
    )
    assert lab.remote.current == original
    if allowed:
        assert api.set_lpar_ownership_description.await_args_list == [
            call(
                lab.client,
                lab.args.lpar_uuid,
                "hmcpctl description pilot " + SHA[:12],
                system_name_or_uuid=lab.args.system_uuid,
                ownership_override=False,
            ),
            call(
                lab.client,
                lab.args.lpar_uuid,
                original,
                system_name_or_uuid=lab.args.system_uuid,
                ownership_override=False,
            ),
        ]
    else:
        api.set_lpar_ownership_description.assert_not_called()


@pytest.mark.parametrize("body_failure", [False, True])
def test_first_cancel_during_real_client_logoff(lab, capsys, monkeypatch, body_failure):
    client = REAL_CLIENT(lab.config)
    monkeypatch.setattr(client, "logon", AsyncMock())

    async def cancel_logoff():
        asyncio.current_task().cancel()
        await asyncio.sleep(0)

    monkeypatch.setattr(client, "logoff", cancel_logoff)
    lab.constructor.return_value = client

    def change(number):
        if body_failure and number == 5:
            lab.remote.current = lab.remote.prefix + " external-change"

    lab.remote.hook = change
    result(
        lab, capsys, 130, "INTERRUPTED", "unresolved" if body_failure else "restored"
    )
    assert client._http.is_closed


@pytest.mark.parametrize("sample", [2, 4])
@pytest.mark.parametrize("resource", ["sys", "lpar"])
def test_native_only_uuid_drift(lab, capsys, sample, resource):
    async def replace(config, command, **kwargs):
        text = await lab.native(config, command, **kwargs)
        if lab.remote.samples == sample and f"-r {resource} " in command:
            original = lab.args.system_uuid if resource == "sys" else lab.args.lpar_uuid
            return text.replace(original, "99999999-9999-9999-9999-999999999999", 1)
        return text

    pilot.run_hmc_command.side_effect = replace
    result(lab, capsys, 1, "FAIL", "not-needed" if sample == 2 else "unresolved")
    assert api.set_lpar_ownership_description.await_count == (0 if sample == 2 else 1)


@pytest.mark.parametrize(
    "stdout,commit", [("dirty\n", "b" * 40), ("", "b" * 40), ("", "x" * 40)]
)
def test_commit_attribution_checks(lab, monkeypatch, stdout, commit):
    run = MagicMock(
        side_effect=[SimpleNamespace(stdout=stdout), SimpleNamespace(stdout=commit)]
    )
    monkeypatch.setattr(pilot.subprocess, "run", run)
    if stdout or commit == "x" * 40:
        with pytest.raises(pilot.Precondition):
            REAL_COMMIT()
    else:
        assert REAL_COMMIT() == "b" * 40


def test_early_process_failure_has_only_safe_output():
    completed = subprocess.run(
        [
            sys.executable,
            "-W",
            "default",
            str(pilot.ROOT / "scripts/check_lpar_description.py"),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert completed.returncode == 2
    assert completed.stderr == ""
    assert completed.stdout.splitlines() == [
        f"{operation} commit=unavailable FAIL cleanup=not-needed"
        for operation in ("lpar.get_description", "lpar.set_description")
    ]
