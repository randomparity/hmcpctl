"""Offline shared credential settings through actual live startup paths."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from live_connection import offline_hmc_config

from hmcpctl.config import HMCConfig

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from live_test import runner  # noqa: E402 — runner scripts live outside the package

FIXTURE_VALUE = "fixture\u2028secret'"


def _run_entry(entry, home):
    from hmcpctl.config import config_dir

    profile = config_dir() / "config.toml"
    for parent in reversed(profile.parents):
        if parent.is_relative_to(home) and parent != home:
            parent.mkdir(mode=0o700, exist_ok=True)
    profile.write_text((home / "profile").read_text())
    profile.chmod(0o600)
    if (home / "writable-profile").exists():
        profile.chmod(0o666)
    if (home / "acl-profile").exists():
        from test_live_operator_files import _grant

        _grant(profile, "write")
    offline = AssertionError("connection-only validation must stay offline")
    with (
        patch.object(socket, "getaddrinfo", side_effect=offline),
        patch.object(socket.socket, "connect", side_effect=offline),
        patch.object(subprocess, "Popen", side_effect=offline),
        patch("asyncssh.connect", side_effect=offline),
    ):
        return _check_entry(entry, home)


def _check_entry(entry, home):
    import live_test_preflight as preflight
    import live_test_recovery as recovery
    from live_test import config

    from hmcpctl.config import config_dir

    config.ENV_FILE = home / ".env"
    profile = config_dir() / "config.toml"
    opened = []
    checked_read = config.read_operator_bytes

    def read_once(path, **kwargs):
        opened.append(path)
        result = checked_read(path, **kwargs)
        if (home / "snapshot").exists():
            path.write_text("replaced after checked read")
        return result

    config.read_operator_bytes = read_once
    dispatched = []

    def capture_connection(connection):
        assert config._current_inputs.get() is None
        dispatched.append(connection)

    if entry == "preflight":
        ok = preflight.main(["--group", "vios-backup", "--skip-hardware"]) == 0
    elif entry == "invalid-preflight":
        return [preflight.main(["--group", "vios-backup", "--skip-hardware"])]
    elif entry == "execute":
        runner.evidence.destination_is_ignored = lambda _p: True

        async def record(**kwargs):
            capture_connection(kwargs["hmc_config"])
            return 0

        runner._execute_run = AsyncMock(side_effect=record)
        ok = runner._run_from_arguments(["1"]) == 0
        assert bool(runner._execute_run.await_count) is ok
    elif entry == "direct":

        class DispatchReached(Exception):
            pass

        def captured(*_args, state):
            capture_connection(state.hmc_config)
            raise DispatchReached

        runner.evidence.repository_root = lambda: None
        runner._prepare_selection = captured
        try:
            ok = asyncio.run(runner.main(subtask_filter=1)) == 0
        except DispatchReached:
            ok = True
        assert bool(dispatched) is ok
    else:
        path = home / "results.json"
        path.write_text(
            json.dumps(
                {
                    "run": {"subtasks": [43], "partial": False},
                    "config": {"system_name": "test-system"},
                    "results": [],
                    "artifacts": {},
                }
            )
        )
        recovery._run_checks = AsyncMock(return_value=[])
        ok = recovery.main(["--results", str(path)]) == 0
        assert bool(recovery._run_checks.await_count) is ok
    if not ok:
        assert len(opened) == len(set(opened))
        return [False]
    assert opened == [profile, config.ENV_FILE]
    effective = dispatched[0] if dispatched else HMCConfig()
    return [
        True,
        effective.host,
        effective.verify_ssl,
        "port" in effective.model_fields_set,
        effective.cert_fingerprint,
        effective.password == FIXTURE_VALUE,
        os.environ.get("OTHER_LIVE_SETTING"),
        "exported" if os.environ.get("NAMED_PASSWORD") else None,
    ]


@pytest.mark.parametrize("entry", ["preflight", "execute", "direct", "recover"])
@pytest.mark.parametrize(
    "mode",
    [
        "profile",
        "omitted",
        "export",
        "missing",
        "empty-host",
        "partial-account",
        "empty-password",
        "named-secret",
        "exported-secret",
        "scenario-secret",
        "known-scenario-secret",
        "observation-secret",
        "inactive-observation",
        "split-pair",
        "exported-scenario-secret",
        "unrecognized-scenario",
        "unsafe-file",
        "unknown",
        "clear-pin",
        "snapshot",
        "partial-observations",
        "writable-profile",
        "acl-profile",
        "invalid-name",
        "invalid-value",
    ],
)
def test_fresh_entry_uses_one_profile_and_private_supplement(tmp_path, entry, mode):
    pin = ":".join(["ab"] * 32)
    named = (
        "NAMED_PASSWORD"
        if mode in ("named-secret", "exported-secret")
        else "HMC_PASSWORD"
    )
    if mode in ("scenario-secret", "exported-scenario-secret"):
        named = "LIVE_TEST_FIXTURE_PASSWORD"
    if mode == "known-scenario-secret":
        named = "LIVE_TEST_ISO_HTTP_PORT"
    if mode == "observation-secret":
        named = "LIVE_TEST_ENV_HMC_RELEASE"
    profile = f'default_profile="selected"\n[profiles.selected]\nhost="profile.test"\nuser="operator"\npassword_env="{named}"\n'
    if mode == "partial-account":
        profile = profile.replace('user="operator"\n', "")
    if mode != "omitted":
        profile += "verify_ssl=true\nport=443\n"
    if mode == "inactive-observation":
        profile += (
            "[profiles.inactive]\n"
            'password_env="LIVE_TEST_ENV_HMC_RELEASE"\n'  # pragma: allowlist secret
        )
    if mode == "clear-pin":
        profile += 'cert_fingerprint=""\n'
    if mode == "snapshot":
        (tmp_path / "snapshot").touch()
    if mode == "invalid-name":
        profile = profile.replace(named, FIXTURE_VALUE)
    if mode in ("writable-profile", "acl-profile"):
        (tmp_path / mode).touch()
    (tmp_path / "profile").write_text(profile)
    verify = "true" if mode == "omitted" else "false"
    private_pin = FIXTURE_VALUE if mode == "invalid-value" else pin
    content = (ROOT / ".env.example").read_text().replace(
        "example-lt-609", "offline-case"
    ) + (
        f"\nHMC_HOST=supplement.test\nHMC_VERIFY_SSL={verify}\nHMC_CERT_FINGERPRINT={private_pin}\nOTHER_LIVE_SETTING=untouched\n"
    )
    if mode not in ("missing", "exported-secret", "exported-scenario-secret"):
        content += f'{named}="{FIXTURE_VALUE}"\n'
    if mode == "partial-account":
        content = "\n".join(
            line for line in content.split("\n") if not line.startswith("HMC_USER=")
        )
    if mode == "partial-observations":
        content = "\n".join(
            line
            for line in content.split("\n")
            if not line.startswith("LIVE_TEST_ENV_HARDWARE_FAMILY=")
        )
    if mode == "split-pair":
        content += 'HMC_ISO_BUILD_ARGUMENTS=["--target", "{target}"]\n'
    if mode == "unrecognized-scenario":
        content += "LIVE_TEST_MISSPELLED=fixture\n"
    if mode == "unsafe-file":
        (tmp_path / "original").write_text(content)
        (tmp_path / ".env").symlink_to(tmp_path / "original")
    else:
        (tmp_path / ".env").write_text(content)
        (tmp_path / ".env").chmod(0o600)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.lower().startswith(("hmc_", "live_test_"))
        and k not in {"OTHER_LIVE_SETTING", "NAMED_PASSWORD"}
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        PYTHONPATH=os.pathsep.join([str(ROOT / "scripts"), str(ROOT / "tests")]),
    )
    if mode in ("empty-host", "empty-password"):
        field = mode.removeprefix("empty-").upper()
        env[f"HMC_{field}"] = ""
    if mode == "split-pair":
        env["HMC_ISO_BUILD_ENTRY"] = "/opt/build/iso-chain"
    if mode == "export":
        env.update(hmc_host="export.test", hmc_verify_ssl="false")
    if mode in ("exported-secret", "exported-scenario-secret"):
        env[named] = FIXTURE_VALUE
    if mode == "unknown":
        env["HMC_PROFILE"] = "absent"
    program = "import json,sys; from pathlib import Path; from test_live_credential_files import _run_entry; print(json.dumps(_run_entry(sys.argv[1],Path(sys.argv[2]))))"
    result = subprocess.run(
        [sys.executable, "-c", program, entry, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    if mode == "invalid-value" and entry == "preflight":
        env["HMC_ISO_URL_ALLOWLIST"] = f"user:{FIXTURE_VALUE}@invalid.test"
        refusal = subprocess.run(
            [sys.executable, "-c", program, "invalid-preflight", str(tmp_path)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(refusal.stdout.splitlines()[-1]) == [1]
        assert FIXTURE_VALUE not in refusal.stdout + refusal.stderr
    assert FIXTURE_VALUE not in result.stdout + result.stderr
    actual = json.loads(result.stdout.splitlines()[-1])
    if mode in ("empty-host", "partial-account", "empty-password", "missing"):
        assert actual == [False]
        if entry == "preflight":
            field = "user" if mode == "partial-account" else mode.removeprefix("empty-")
            missing = "HMC_PASSWORD" if mode == "missing" else f"HMC_{field.upper()}"
            for name in ("HMC_HOST", "HMC_USER", "HMC_PASSWORD"):
                expected = "MISSING" if name == missing else "set"
                assert f"{name}={expected}" in result.stdout
        return
    if mode in (
        "writable-profile",
        "acl-profile",
        "unknown",
        "missing",
        "invalid-name",
        "invalid-value",
        "unsafe-file",
        "known-scenario-secret",
        "observation-secret",
        "inactive-observation",
    ) or (
        mode in ("unrecognized-scenario", "partial-observations") and entry != "recover"
    ):
        assert actual == [False]
        if mode in ("writable-profile", "unsafe-file", "acl-profile"):
            assert "regular UTF-8" in result.stdout and "ACL grants" in result.stdout
    else:
        assert actual == [
            True,
            "export.test" if mode == "export" else "profile.test",
            mode != "export",
            mode != "omitted",
            None if mode == "clear-pin" else pin.upper(),
            True,
            None,
            "exported" if mode == "exported-secret" else None,
        ]


@pytest.fixture
def private_connection(tmp_path, monkeypatch):
    from live_test import config

    from hmcpctl import config as policy

    for name in list(os.environ):
        if name.lower().startswith(("hmc_", "live_test_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(policy, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
    profile = tmp_path / "config.toml"
    profile.touch(mode=0o600)
    config.ENV_FILE.touch(mode=0o600)
    config.ENV_FILE.write_text(
        (ROOT / ".env.example").read_text().replace("example-lt-609-", "offline-")
        + "\nHMC_SSH_TIMEOUT=3600\n"
    )

    def select(host):
        profile.write_text(
            f'default_profile="selected"\n[profiles.selected]\nhost="{host}"\n'
            'user="operator"\n'
            f'password="fixture-{host}"\n'  # pragma: allowlist secret - disposable test value
        )

    select("first.test")
    return select


@pytest.mark.asyncio
async def test_direct_calls_release_file_settings_on_return_error_and_cancellation(
    private_connection,
    monkeypatch,
):
    from live_test import config

    monkeypatch.setenv("hmc_user", "caller")
    waiting = asyncio.Event()
    seen = []

    async def dispatch(*, hmc_config, **kwargs):
        assert config._current_inputs.get() is None
        ambient = HMCConfig()
        assert hmc_config.host == ambient.host
        assert hmc_config.user == ambient.user == "caller"
        assert hmc_config.password == ambient.password == f"fixture-{ambient.host}"
        seen.append(ambient.host)
        if ambient.host == "second.test":
            raise RuntimeError("offline dispatch error")
        if ambient.host == "third.test":
            waiting.set()
            await asyncio.Future()
        return 0

    monkeypatch.setattr(runner, "_execute_run", dispatch)
    assert await runner.main() == 0
    private_connection("second.test")
    with pytest.raises(RuntimeError, match="offline dispatch error"):
        await runner.main()
    private_connection("third.test")
    task = asyncio.create_task(runner.main())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert await runner.main() == 1
        assert await runner.main(hmc_config=HMCConfig.from_mapping({})) == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    private_connection("fourth.test")
    assert await runner.main() == 0
    assert seen == ["first.test", "second.test", "third.test", "fourth.test"]
    assert "HMC_HOST" not in os.environ and "HMC_PASSWORD" not in os.environ
    assert os.environ["hmc_user"] == "caller"


def test_preflight_releases_parsed_inputs_before_the_first_probe(
    private_connection, monkeypatch
):
    import live_test_preflight as preflight
    from live_test import config

    reached = []

    async def probe(system):
        assert config._current_inputs.get() is None
        reached.append(system)
        return "offline fixture"

    monkeypatch.setattr(preflight, "_probe_environment", probe)
    monkeypatch.setattr(os, "environ", os.environ.copy())
    assert preflight.main(["--group", "vios-backup"]) == 0
    assert len(reached) == 1


@pytest.mark.asyncio
async def test_explicit_connection_blocks_a_derived_run_but_allows_other_explicit_runs(
    private_connection,
    monkeypatch,
):
    entered = asyncio.Event()
    release = asyncio.Event()
    explicit = offline_hmc_config(host="explicit.test")
    observed = []

    async def dispatch(*, hmc_config, **kwargs):
        assert hmc_config is explicit
        observed.append(HMCConfig().host)
        if len(observed) == 1:
            entered.set()
            await release.wait()
        return 0

    monkeypatch.setattr(runner, "_execute_run", dispatch)
    first = asyncio.create_task(runner.main(subtask_filter=1, hmc_config=explicit))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert await runner.main() == 1
        for iso_task in (18, 20, 72):
            assert await runner.main(subtask_filter=iso_task, hmc_config=explicit) == 1
        assert await runner.main(subtask_filter=1, hmc_config=explicit) == 0
    finally:
        release.set()
        assert await first == 0
    assert observed == ["", ""]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_supplementary_records_preserve_quoted_unicode(newline):
    from live_test import config

    value = " start\u2028inside\u2029end "
    assert config._parse_lines(f'FIRST="{value}"{newline}NEXT=done{newline}') == (
        (1, "FIRST", value),
        (2, "NEXT", "done"),
    )
