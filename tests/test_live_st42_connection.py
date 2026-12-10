"""Offline ST42 connection settings across the runner and its network boundaries."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import asyncssh
import pytest
from ssh_streams import bounded_connection
from test_live_st42_storage import GROUP, PV, PVID, setup_case

from hmcpctl.config import HMCConfig
from hmcpctl.ssh import _direct, transport

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from live_test import runner, st42_connection  # noqa: E402 — runner scripts live outside the package


@pytest.fixture
def operator(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    for key in list(os.environ):
        if key.lower().startswith("hmc_") or key in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HMC_VERIFY_SSL", "true")
    monkeypatch.setenv("HMC_HOST", "hmc.test")
    monkeypatch.setenv("HMC_USER", "tester")
    monkeypatch.setenv("HMC_PASSWORD", "fixture")
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh/known_hosts").touch(mode=0o600)
    previous = os.umask(0o077)
    try:
        yield HMCConfig()
    finally:
        os.umask(previous)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "# an inert comment\n\n",
        "Port 022",
        "Host *\n Port 22\nHost hmc.test\n HostName hmc.test\n HostKeyAlias witness.test\n",
        "Host *\n HostKeyAlias first.test\nHost hmc.test\n HostKeyAlias second.test",
        (
            "Host other.test\n ProxyJump jump.test\n IdentityFile ~/.ssh/other\n"
            "Host hmc.test\n HostKeyAlias witness.test\n"
        ),
    ],
)
def test_supported_literals_match_installed_ssh_policy(operator, tmp_path, text):
    path = tmp_path / ".ssh/config"
    path.write_text(text)
    expected = asyncssh.SSHClientConnectionOptions(
        config=[path], host=operator.host, username=operator.user, client_keys=None
    )
    actual = _direct.resolve(operator)
    assert (actual.host, actual.port, actual.alias) == (
        expected.host,
        expected.port,
        expected.host_key_alias,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["normal", "alias", "redirect", "port", "verification", "account"]
)
async def test_authorized_command_binds_actual_ssh_kwargs(
    operator, tmp_path, monkeypatch, case
):
    path = tmp_path / ".ssh/config"
    if case == "alias":
        path.write_text("Host hmc.test\n HostKeyAlias accepted.test\n")
    bounded_connection(monkeypatch, b"observed")
    connect = transport.asyncssh.connect
    with _direct.bound(operator):
        async with runner.served_client() as client:
            if case == "redirect":
                path.write_text("Host hmc.test\n HostName changed.test\n")
            if case == "port":
                path.write_text("Port 2222\n")
            if case == "verification":
                monkeypatch.setenv("HMC_SSH_VERIFY_HOST_KEY", "false")
            if case == "account":
                monkeypatch.setenv("HMC_USER", "different")
            status, _ = await runner.RunState().call(
                client, "hmc_run_command", cmd="lshmc -V"
            )
    if case in ("normal", "alias", "verification", "account"):
        assert status == "PASS"
        kwargs = connect.call_args.kwargs
        assert (
            kwargs["host"],
            kwargs["port"],
            kwargs["username"],
            kwargs["host_key_alias"],
        ) == ("hmc.test", 22, "tester", "accepted.test" if case == "alias" else None)
        opts = asyncssh.SSHClientConnectionOptions(**kwargs)
        assert opts.disable_trivial_auth and opts.username == operator.user
        assert opts.gss_host is None
        assert not opts.x509_trusted_certs and not opts.x509_trusted_cert_paths
        assert kwargs["password"] == operator.password
        # ADR 0412: the checked file's entries, matched on the lookup name only.
        assert kwargs["config"] is None
        assert isinstance(kwargs["known_hosts"], asyncssh.SSHKnownHosts)
    else:
        assert status == "FAIL"
        connect.assert_not_called()
    assert "config" not in transport._connect_kwargs(operator)


@pytest.mark.parametrize(
    "declaration",
    [
        "Match exec fixture-predicate",
        "Include other",
        "Host *.test\n User other",
        "Host other.test\n IdentityFile x\nInclude other",
        "ProxyJump other.test",
        "HostName changed.test",
        "Port 2222",
        "Port 22\nPort invalid",
        "Host other.test\n HostKeyAlias ignored.test\nHost hmc.test\n HostKeyAlias NoNe",
    ],
)
def test_offline_admission_refuses_unsupported_policy_without_effects(
    operator, tmp_path, monkeypatch, declaration
):
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    (tmp_path / ".ssh/config").write_text(declaration + "\n")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("executed a predicate")
    )
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: pytest.fail("resolved a host")
    )
    monkeypatch.setattr(
        socket.socket, "connect", lambda *a, **kw: pytest.fail("opened a connection")
    )
    with pytest.raises(ValueError):
        st42_connection.source(operator)
    with pytest.raises(ValueError):
        st42_connection.pin_for_recovery(operator, witness)


def test_global_keepalive_settings_admit_preflight_and_recovery(
    operator, tmp_path, monkeypatch
):
    path = tmp_path / ".ssh/config"
    unconfigured = st42_connection.source(operator)
    path.write_text(
        "ServerAliveInterval 30\nServerAliveCountMax 3\n"
        "Host *\n TCPKeepAlive yes\n ConnectTimeout 10\n"
    )
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("executed a predicate")
    )
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: pytest.fail("resolved a host")
    )
    monkeypatch.setattr(
        socket.socket, "connect", lambda *a, **kw: pytest.fail("opened a connection")
    )
    witness = st42_connection.source(operator)
    assert witness == unconfigured
    pinned = st42_connection.pin_for_recovery(
        operator, witness | {"negotiated_port": 443}
    )
    assert pinned.config.port == 443


@pytest.mark.parametrize(
    "port,explicit,allowed",
    [
        (443, False, True),
        (12443, False, True),
        (443, True, True),
        (12443, True, False),
        (22, False, False),
        (True, False, False),
    ],
)
def test_offline_port_pin_checks_original_contract(
    operator, monkeypatch, port, explicit, allowed
):
    if explicit:
        monkeypatch.setenv("HMC_PORT", "443")
    config = HMCConfig()
    witness = st42_connection.source(config) | {"negotiated_port": port}
    if allowed:
        assert st42_connection.pin_for_recovery(config, witness).config.port == port
    else:
        with pytest.raises(ValueError, match="before authentication"):
            st42_connection.pin_for_recovery(config, witness)


@pytest.mark.asyncio
async def test_same_origin_native_session_must_use_approved_tls(operator, monkeypatch):
    from live_test.arms.released_volume_group import run_released_volume_group

    pin = ":".join(["ab"] * 32)
    monkeypatch.setenv("HMC_CERT_FINGERPRINT", pin)
    state, model, native = setup_case(monkeypatch)
    monkeypatch.setenv("HMC_CERT_FINGERPRINT", ":".join(["bc"] * 32))
    state.hmc_config = HMCConfig()
    async with native:
        facts = await run_released_volume_group(
            state, native, lambda _event: pytest.fail("checkpoint")
        )
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0} and model.requests == []


def test_offline_witness_uses_active_tls_source(operator, monkeypatch):
    monkeypatch.setenv("HMC_CERT_FINGERPRINT", ":".join(["ab"] * 32))
    config = HMCConfig()
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    monkeypatch.setenv("SSL_CERT_FILE", "ignored-by-pin")
    assert st42_connection.pin_for_recovery(config, witness).config.port == 443
    monkeypatch.setenv("HMC_CERT_FINGERPRINT", ":".join(["bc"] * 32))
    with pytest.raises(ValueError, match="before authentication"):
        st42_connection.pin_for_recovery(HMCConfig(), witness)
    assert ":".join(["ab"] * 32) not in json.dumps(witness).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_record_then_pin_actual_native_http_endpoint(
    operator, monkeypatch, fallback
):
    import httpx
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient
    from test_live_st42_storage import GROUP, PV, PVID, Inventory

    from hmcpctl.client.core import HMCClient

    model = Inventory(None)
    logons = []

    def route(request):
        port = request.url.port or 443
        if request.method == "PUT" and request.url.path == "/rest/api/web/Logon":
            from defusedxml import ElementTree as safe_xml

            logons.append(
                (port, safe_xml.fromstring(request.content).findtext("{*}UserID"))
            )
        if port == 443 and fallback:
            raise httpx.ConnectError("fixture primary unavailable", request=request)
        return model.transport(request)

    def client(owner, port):
        return httpx.AsyncClient(
            base_url=httpx.URL(owner.config.base_url).copy_with(port=port),
            transport=httpx.MockTransport(route),
        )

    monkeypatch.setattr(HMCClient, "_new_http_client", client)
    release = Release("sys-A", model.name, PV, PVID, GROUP)
    async with ReleasedClient(operator, release) as native:
        witness = st42_connection.negotiated_witness(native, operator)
    assert witness["negotiated_port"] == (12443 if fallback else 443)
    pinned = st42_connection.pin_for_recovery(operator, witness)
    async with ReleasedClient(pinned, release) as recovery_client:
        assert (
            st42_connection.negotiated_witness(
                recovery_client, operator, retained=witness
            )
            == witness
        )
    ports = [443, 12443, 12443] if fallback else [443, 443]
    assert logons == [(port, operator.user) for port in ports]


def test_changed_account_or_trust_refuses_before_authentication(operator, monkeypatch):
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    monkeypatch.setenv("HMC_USER", "another")
    assert (
        st42_connection.pin_for_recovery(operator, witness).config.user == operator.user
    )
    with pytest.raises(ValueError, match="before authentication"):
        st42_connection.pin_for_recovery(HMCConfig(), witness)


@pytest.mark.parametrize(
    "host", ["https://hmc.test", "account@hmc.test", "hmc.test:443"]
)
def test_offline_connection_requires_a_direct_host(operator, monkeypatch, host):
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    monkeypatch.setenv("HMC_HOST", host)
    with pytest.raises(ValueError, match="literal hostname"):
        st42_connection.pin_for_recovery(HMCConfig(), witness)


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", [False, True])
async def test_producer_owns_bound_served_read(
    operator, monkeypatch, tmp_path, redirect
):
    from live_test.arms.released_volume_group import run_released_volume_group

    served_client = runner.served_client
    state, _, native = setup_case(monkeypatch)
    monkeypatch.setattr(runner, "served_client", served_client)
    declaration = "HostName other.test" if redirect else "HostKeyAlias approved.test"
    (tmp_path / ".ssh/config").write_text(declaration)
    bounded_connection(monkeypatch, b"incomplete inventory")
    connect = transport.asyncssh.connect
    async with native:
        facts = await run_released_volume_group(
            state, native, lambda _: pytest.fail("checkpoint")
        )
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    if redirect:
        connect.assert_not_called()
    else:
        assert connect.call_args.kwargs["config"] is None
        assert connect.call_args.kwargs["host_key_alias"] == "approved.test"
        assert connect.call_args.kwargs["host"] == state.hmc_config.host


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["http", "rest"])
async def test_negotiated_origin_disagreement_refuses_before_inventory(
    operator, monkeypatch, which
):
    import httpx
    from live_test.arms.released_volume_group import run_released_volume_group

    state, model, native = setup_case(monkeypatch)
    observed = []
    route = model.transport

    def deliver(request):
        observed.append(
            (request.method, request.url.host, "X-API-Session" in request.headers)
        )
        return route(request)

    native._http._transport = httpx.MockTransport(deliver)
    async with native:
        if which == "http":
            native._http.base_url = httpx.URL("https://other.test")
        else:
            native._rest_base_url = "https://other.test"
        facts = await run_released_volume_group(
            state, native, lambda _: pytest.fail("checkpoint")
        )
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert model.requests == [] and model.calls == []
    assert observed == [("PUT", "hmc.test", False), ("DELETE", "hmc.test", True)]
    assert not native.is_logged_on


def test_bound_key_keeps_companion_name_and_refuses_target_change(
    operator, monkeypatch, tmp_path
):
    key = tmp_path / "configured-key"
    original = asyncssh.generate_private_key("ssh-ed25519")
    other = asyncssh.generate_private_key("ssh-ed25519")
    first = tmp_path / "first-key"
    first.write_bytes(original.export_private_key())
    first.chmod(0o600)
    key.symlink_to(first)
    certificate = other.generate_user_certificate(original, "fixture")
    key.with_name("configured-key-cert.pub").write_bytes(
        certificate.export_certificate()
    )
    monkeypatch.setenv("HMC_SSH_KEY_FILE", str(key))
    config = HMCConfig()
    with _direct.bound(config):
        kwargs = transport._connect_kwargs(config)
        second = tmp_path / "second-key"
        second.write_bytes(other.export_private_key())
        second.chmod(0o600)
        key.unlink()
        key.symlink_to(second)
        options = asyncssh.SSHClientConnectionOptions(**kwargs)
        assert options.client_keys[0].public_data == certificate.public_data
        assert len(options.client_keys) == 1
        assert not options.agent_path
        with pytest.raises(ValueError, match="matching valid companion"):
            transport._connect_kwargs(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("change_after_construction", [False, True])
async def test_changed_recovery_ca_source_refuses_before_logon(
    operator, monkeypatch, tmp_path, change_after_construction
):
    import httpx
    from live_test.st42_native import ReleasedClient

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    _, _, original = setup_case(monkeypatch)
    await original._http.aclose()
    bundle = tmp_path / "bundle"
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.touch()
    second.touch()
    bundle.symlink_to(first)
    monkeypatch.setenv("HMC_CA_BUNDLE", str(bundle))
    config = HMCConfig()
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    pinned = st42_connection.pin_for_recovery(config, witness)
    sent = MagicMock(side_effect=AssertionError("sent an authentication request"))
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url=self.config.base_url, transport=httpx.MockTransport(sent)
        ),
    )
    if change_after_construction:
        native = ReleasedClient(pinned, original.release)
    bundle.unlink()
    bundle.symlink_to(second)
    if not change_after_construction:
        native = ReleasedClient(pinned, original.release)
    with pytest.raises(HMCError, match="before authentication"):
        async with native:
            pytest.fail("admitted a changed CA source")
    sent.assert_not_called()


@pytest.mark.asyncio
async def test_recovery_rechecks_ssh_alias_before_logon(
    operator, monkeypatch, tmp_path
):
    import httpx
    from live_test.st42_native import ReleasedClient

    from hmcpctl.client.core import HMCClient
    from hmcpctl.errors import HMCError

    _, _, original = setup_case(monkeypatch)
    await original._http.aclose()
    config = HMCConfig()
    witness = st42_connection.source(config) | {"negotiated_port": config.port}
    pinned = st42_connection.pin_for_recovery(config, witness)
    send = MagicMock(side_effect=AssertionError("unapproved recovery logon"))
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url=self.config.base_url, transport=httpx.MockTransport(send)
        ),
    )
    native = ReleasedClient(pinned, original.release)
    (tmp_path / ".ssh/config").write_text("HostKeyAlias other.test\n")
    with pytest.raises(HMCError, match="before authentication"):
        async with native:
            pytest.fail("authenticated with changed SSH source")
    send.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "setting,argument",
    [
        ("HMC_CA_BUNDLE", "cafile"),
        ("SSL_CERT_FILE", "cafile"),
        ("SSL_CERT_DIR", "capath"),
    ],
)
async def test_native_tls_uses_the_measured_ca_path(
    operator, monkeypatch, tmp_path, setting, argument
):
    import os
    import ssl

    import certifi
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    selected = tmp_path / "selected"
    if argument == "cafile":
        selected.symlink_to(certifi.where())
    else:
        selected.mkdir()
    approved = str(selected.resolve())
    if argument == "capath":
        second = tmp_path / "second"
        second.mkdir()
        approved += os.pathsep + str(second.resolve())
    alias = tmp_path / "operator-choice"
    alias.symlink_to(selected)
    configured = (
        str(alias)
        if argument == "cafile"
        else os.pathsep.join([str(alias), str(second)])
    )
    if setting == "SSL_CERT_FILE":
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    monkeypatch.setenv(setting, configured)
    config = HMCConfig()
    witness = st42_connection.source(config) | {"negotiated_port": config.port}
    pinned = st42_connection.pin_for_recovery(config, witness)
    factory = ssl.create_default_context
    with patch.object(ssl, "create_default_context", wraps=factory) as observed:
        native = ReleasedClient(pinned, Release("sys", "vios", PV, PVID, GROUP))
    try:
        observed.assert_any_call(**{argument: approved})
    finally:
        await native._http.aclose()


@pytest.mark.asyncio
async def test_native_tls_keeps_default_roots_after_tls_environment_changes(
    operator, monkeypatch, tmp_path
):
    import ssl

    import certifi
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    monkeypatch.setenv("HMC_TRUST_SYSTEM_STORE", "false")
    resolve = st42_connection.resolved_tls

    def capture_then_change_environment(config):
        source = resolve(config)
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "absent.pem"))
        return source

    monkeypatch.setattr(
        st42_connection, "resolved_tls", capture_then_change_environment
    )
    native = ReleasedClient(HMCConfig(), Release("sys", "vios", PV, PVID, GROUP))
    try:
        assert native.tls == ("default", "")
        context = native._http._transport._pool._ssl_context
        expected = ssl.create_default_context(cafile=certifi.where())
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname
        assert context.get_ca_certs(binary_form=True) == expected.get_ca_certs(
            binary_form=True
        )
    finally:
        await native._http.aclose()


def test_resolved_ca_directory_must_remain_one_lookup(operator, monkeypatch, tmp_path):
    directory = tmp_path / f"first{os.pathsep}second"
    directory.mkdir()
    alias = tmp_path / "operator-directory"
    alias.symlink_to(directory)
    monkeypatch.setenv("SSL_CERT_DIR", str(alias))
    with pytest.raises(ValueError, match="resolved CA directory list"):
        st42_connection.source(operator)


def test_equivalent_effective_host_key_names_share_one_witness(operator, tmp_path):
    path = tmp_path / ".ssh/config"
    witness = st42_connection.source(operator) | {"negotiated_port": operator.port}
    path.write_text(f"HostKeyAlias {operator.host}\n")
    assert (
        st42_connection.pin_for_recovery(operator, witness).config.host == operator.host
    )
    path.write_text("HostKeyAlias distinct.test\n")
    with pytest.raises(ValueError, match="before authentication"):
        st42_connection.pin_for_recovery(operator, witness)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["host", "user", "password"])
async def test_explicit_runner_requires_complete_credentials(
    operator, monkeypatch, missing
):
    from unittest.mock import AsyncMock

    from live_test.config import LiveTestConfig

    dispatch = AsyncMock(side_effect=AssertionError("unexpected dispatch"))
    monkeypatch.setattr(runner, "_execute_run", dispatch)
    supplied = operator.model_copy(update={missing: ""})
    assert (
        await runner.main(
            subtask_filter=1, config=LiveTestConfig(), hmc_config=supplied
        )
        == 1
    )
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_authenticated_request_user_is_required_before_inventory(
    operator, monkeypatch
):
    from defusedxml import ElementTree as safe_xml
    from live_test.arms.released_volume_group import run_released_volume_group

    from hmcpctl.client import core

    state, model, native = setup_case(monkeypatch)
    original = core.build_logon_request_document
    monkeypatch.setattr(
        core,
        "build_logon_request_document",
        lambda user, password: original("fixture-other", password),
    )
    seen = []
    deliver = model.transport

    def record(request):
        if request.method == "PUT" and request.url.path == "/rest/api/web/Logon":
            seen.append(safe_xml.fromstring(request.content).findtext("{*}UserID"))
        return deliver(request)

    import httpx

    native._http._transport = httpx.MockTransport(record)
    async with native:
        facts = await run_released_volume_group(
            state, native, lambda _: pytest.fail("checkpoint")
        )
        assert native.authenticated_user == "fixture-other"
    assert native.authenticated_user is None
    assert seen == ["fixture-other"]
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert model.requests == [] and model.calls == []


async def _record_processed_witness(home, monkeypatch, config):
    from live_test.arms.released_volume_group import run_released_volume_group
    from ssh_streams import Reader

    from hmcpctl.config import config_dir

    actual_served = runner.served_client
    state, model, native = setup_case(monkeypatch)
    monkeypatch.delenv("HMC_HOST")
    profile = config_dir() / "config.toml"
    profile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile.write_text('default_profile="other"\n[profiles.other]\nhost="other.test"\n')
    monkeypatch.setattr(runner, "served_client", actual_served)
    conn, process = bounded_connection(monkeypatch)
    connect = transport.asyncssh.connect

    def cli(command, **kwargs):
        process.stdout = Reader(model.command(command).encode())
        process.stderr = Reader(b"")
        return process

    conn.create_process.side_effect = cli
    events = []

    def checkpoint(event):
        events.append(event)
        raise ValueError("fixture stops at verified zero writes")

    async with native:
        facts = await run_released_volume_group(state, native, checkpoint)
    assert facts == {"PUT": 0, "POST": 0, "DELETE": 0}
    assert len(events) == 1 and events[0].dispatches == facts
    for call in connect.call_args_list:
        opts = asyncssh.SSHClientConnectionOptions(**call.kwargs)
        expected = (home / "approved.pub").read_bytes()
        key = asyncssh.import_public_key(expected)
        assert call.kwargs["host"] == config.host and opts.username == config.user
        assert opts.client_keys and [
            pair.key_public_data for pair in opts.client_keys
        ] == [key.public_data]
        assert not opts.client_keys[0].has_cert and not opts.agent_path
        assert opts.preferred_auth == ["publickey"]
    assert connect.called
    assert _direct.admitted_config(None) is None
    return events[0].source


async def _offline_process(home, action):
    from unittest.mock import patch

    import httpx
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    from hmcpctl.client.core import HMCClient

    config = HMCConfig.from_mapping(
        {
            "host": "hmc.test",
            "user": "tester",
            "port": 443,
            "password": "p",
            "verify_ssl": True,
            "ssh_key_file": str(home / "approved"),
        }
    )
    path = home / "witness.json"
    refusal = AssertionError("offline admission crossed an external boundary")
    with (
        pytest.MonkeyPatch.context() as monkeypatch,
        patch.object(socket.socket, "connect", side_effect=refusal),
        patch.object(socket, "getaddrinfo", side_effect=refusal),
        patch.object(subprocess, "Popen", side_effect=refusal),
        patch.object(asyncssh, "connect", side_effect=refusal),
    ):
        if action == "record":
            witness = await _record_processed_witness(home, monkeypatch, config)
            path.write_text(json.dumps(witness))
            return
        witness = json.loads(path.read_text())
        if action == "allow":
            assert st42_connection.pin_for_recovery(config, witness).config.port == 443
        elif action == "recheck":
            pinned = st42_connection.pin_for_recovery(config, witness)
            (home / "approved.pub").write_bytes(b"")
            delivered = MagicMock(side_effect=refusal)
            monkeypatch.setattr(
                HMCClient,
                "_new_http_client",
                lambda self, port: httpx.AsyncClient(
                    base_url=config.base_url, transport=httpx.MockTransport(delivered)
                ),
            )
            client = ReleasedClient(pinned, Release("test", "vios", PV, PVID, GROUP))
            try:
                with pytest.raises((ValueError, RuntimeError), match="valid companion"):
                    await client.logon()
            finally:
                await client._http.aclose()
            delivered.assert_not_called()
        else:
            with pytest.raises(ValueError):
                st42_connection.pin_for_recovery(config, witness)


def test_offline_zero_dispatch_consumes_prior_producer_witness(monkeypatch, tmp_path):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.setenv(name, str(tmp_path / "unused-host-default"))
    key = asyncssh.generate_private_key("ssh-ed25519")
    path = tmp_path / "approved"
    path.touch(mode=0o600)
    path.write_bytes(key.export_private_key())
    pub = tmp_path / "approved.pub"
    pub.touch(mode=0o600)
    pub.write_bytes(key.export_public_key())
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh/known_hosts").touch(mode=0o600)
    (tmp_path / ".ssh/config").touch(mode=0o600)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.lower().startswith(("hmc_", "live_test_"))
        and k not in ("SSL_CERT_FILE", "SSL_CERT_DIR")
    }
    env.update(
        HOME=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HMC_SSH_KEY_FILE=str(path),
        SSH_AUTH_SOCK="inert-fixture",
        PYTHONPATH=os.pathsep.join([str(ROOT / "tests"), str(ROOT / "scripts")]),
    )
    program = "import asyncio,sys; from pathlib import Path; from test_live_st42_connection import _offline_process; asyncio.run(_offline_process(Path(sys.argv[1]),sys.argv[2]))"

    def phase(action):
        subprocess.run(
            [sys.executable, "-c", program, str(tmp_path), action],
            env=env,
            check=True,
            timeout=45,
        )

    phase("record")
    phase("allow")
    phase("recheck")
    phase("refuse")
    for data in (
        b"invalid",
        asyncssh.generate_private_key("ssh-ed25519").export_public_key(),
    ):
        pub.write_bytes(data)
        phase("refuse")
    pub.write_bytes(key.export_public_key())
    (tmp_path / ".ssh/config").write_text("Match exec fixture-unused\n")
    phase("refuse")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["certificate", "public"])
async def test_served_command_uses_only_approved_identity(
    operator, monkeypatch, tmp_path, kind
):
    key = asyncssh.generate_private_key("ssh-ed25519")
    name = tmp_path / "approved"
    name.write_bytes(key.export_private_key())
    name.chmod(0o600)
    config = operator.model_copy(update={"ssh_key_file": str(name)})
    if kind == "certificate":
        cert = asyncssh.generate_private_key("ssh-ed25519").generate_user_certificate(
            key, "fixture"
        )
        (tmp_path / "approved-cert.pub").write_bytes(cert.export_certificate())
        expected = cert.public_data
    else:
        (tmp_path / "approved.pub").write_bytes(key.export_public_key())
        expected = key.public_data
    monkeypatch.setenv("SSH_AUTH_SOCK", "inert-fixture")
    bounded_connection(monkeypatch, b"observed")
    connect = transport.asyncssh.connect
    with _direct.bound(config):
        async with runner.served_client() as client:
            status, _ = await runner.RunState().call(
                client, "hmc_run_command", cmd="lshmc -V"
            )
    assert status == "PASS"
    opts = asyncssh.SSHClientConnectionOptions(**connect.call_args.kwargs)
    assert [pair.public_data for pair in opts.client_keys] == [expected]
    assert opts.preferred_auth == ["publickey"] and not opts.agent_path
    assert not opts.pkcs11_provider and not opts.gss_auth and opts.gss_host is None
    assert opts.disable_trivial_auth


@pytest.mark.parametrize(
    ("setting", "remedy"),
    [
        (
            None,
            (
                "Direct SSH cannot resolve the operator home directory; "
                "set HOME to the account's home directory"
            ),
        ),
        (
            "~nosuchuser-R1/key",
            (
                "Direct SSH cannot expand the configured SSH key path; "
                "configure an absolute SSH key path"
            ),
        ),
    ],
)
def test_unresolvable_home_refuses_by_name(operator, monkeypatch, setting, remedy):
    import pwd

    def unknown_account(_uid):
        raise KeyError("no passwd entry")

    config = operator
    if setting is None:
        monkeypatch.delenv("HOME")
        monkeypatch.setattr(pwd, "getpwuid", unknown_account)
    else:
        config = operator.model_copy(update={"ssh_key_file": setting})
    with pytest.raises(ValueError) as caught:
        _direct.resolve(config)
    assert str(caught.value) == remedy


@pytest.mark.parametrize("user", ["cafe\u0301", "test\x07"])
def test_ssh_user_must_match_the_native_account_without_preparation(operator, user):
    config = operator.model_copy(update={"user": user})
    with pytest.raises(ValueError, match="same prepared SSH and native account"):
        _direct.resolve(config)


@pytest.mark.parametrize("kind", ["known-hosts", "ca-file", "ca-dir"])
def test_removed_active_trust_source_refuses_offline_recovery(
    operator, tmp_path, monkeypatch, kind
):
    if kind == "known-hosts":
        target = tmp_path / ".ssh/known_hosts"
    else:
        target = tmp_path / "selected-trust"
        if kind == "ca-file":
            target.touch()
            monkeypatch.setenv("SSL_CERT_FILE", str(target))
        else:
            target.mkdir()
            monkeypatch.setenv("SSL_CERT_DIR", str(target))
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    assert st42_connection.pin_for_recovery(operator, witness).original_source
    if target.is_dir():
        target.rmdir()
    else:
        target.unlink()
    with pytest.raises(ValueError, match="active trust source"):
        st42_connection.pin_for_recovery(operator, witness)


def test_active_ssh_supplemental_trust_is_bound_to_its_source(operator, tmp_path):
    certs = tmp_path / ".ssh/crt"
    certs.mkdir()
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    with _direct.bound(operator):
        kwargs = transport._connect_kwargs(operator)
        options = asyncssh.SSHClientConnectionOptions(**kwargs)
        assert options.x509_trusted_cert_paths == [str(certs.resolve())]
        assert not options.x509_trusted_certs
        certs.rmdir()
        with pytest.raises(ValueError, match="trust source changed"):
            transport._connect_kwargs(operator)
    with pytest.raises(ValueError, match="before authentication"):
        st42_connection.pin_for_recovery(operator, witness)


@pytest.mark.asyncio
async def test_certified_witness_expires_before_recovery_logon(
    operator, monkeypatch, tmp_path
):
    import time

    import httpx
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    from hmcpctl.client.core import HMCClient

    key = asyncssh.generate_private_key("ssh-ed25519")
    key_path = tmp_path / "selected"
    key_path.touch(mode=0o600)
    key_path.write_bytes(key.export_private_key())
    config = operator.model_copy(update={"ssh_key_file": str(key_path)})
    now = int(time.time())
    cert = key.generate_user_certificate(
        key, "fixture", valid_after=now - 30, valid_before=now + 30
    )
    (tmp_path / "selected-cert.pub").write_bytes(cert.export_certificate())
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    pinned = st42_connection.pin_for_recovery(config, witness)
    delivered = MagicMock()
    monkeypatch.setattr(
        HMCClient,
        "_new_http_client",
        lambda self, port: httpx.AsyncClient(
            base_url=self.config.base_url, transport=httpx.MockTransport(delivered)
        ),
    )
    native = ReleasedClient(pinned, Release("test", "vios", PV, PVID, GROUP))
    try:
        with patch("time.time", return_value=now + 31):
            with pytest.raises(ValueError, match="valid companion"):
                st42_connection.pin_for_recovery(config, witness)
            with pytest.raises(ValueError, match="valid companion"):
                await native.logon()
    finally:
        await native._http.aclose()
    delivered.assert_not_called()


@pytest.mark.parametrize("encoding", ["openssh", "rfc4716", "pkcs8-pem", "pkcs8-der"])
def test_only_public_companion_material_is_admitted(operator, tmp_path, encoding):
    key = asyncssh.generate_private_key("ssh-ed25519")
    selected = tmp_path / "selected"
    selected.touch(mode=0o600)
    selected.write_bytes(key.export_private_key())
    public = tmp_path / "selected.pub"
    data = key.export_public_key(encoding)
    if encoding != "pkcs8-der":
        data = b"# fixture owner\n\n" + data + b"\n# fixture end\n"
    public.write_bytes(data)
    config = operator.model_copy(update={"ssh_key_file": str(selected)})
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    public.write_bytes(key.export_private_key())
    with pytest.raises(ValueError, match="valid companion"):
        st42_connection.pin_for_recovery(config, witness)


@pytest.mark.asyncio
async def test_failed_repeat_logon_clears_local_session_before_body_construction(
    operator, monkeypatch
):
    import httpx

    from hmcpctl.client import core

    state, model, native = setup_case(monkeypatch)
    delivered = []

    def route(request):
        delivered.append(
            (
                request.method,
                request.url.host,
                "X-API-Session" in request.headers,
                "Cookie" in request.headers,
            )
        )
        response = model.transport(request)
        response.headers["Set-Cookie"] = "session=fixture; Path=/; Secure"
        return response

    native._http._transport = httpx.MockTransport(route)
    async with native:
        assert st42_connection.negotiated_witness(native, state.hmc_config)
        with (
            patch.object(
                core, "build_logon_request_document", side_effect=ValueError("fixture")
            ),
            pytest.raises(ValueError, match="fixture"),
        ):
            await native.logon()
        assert not native.is_logged_on and native.authenticated_user is None
        assert (
            native.authenticated_origin is None
            and "X-API-Session" not in native._http.headers
        )
        with pytest.raises(ValueError, match="negotiated endpoint"):
            st42_connection.negotiated_witness(native, state.hmc_config)
        assert not native._http.cookies
    assert delivered == [
        ("PUT", "hmc.test", False, False),
        ("DELETE", "hmc.test", True, True),
    ]


@pytest.mark.asyncio
async def test_producer_requires_the_same_captured_and_validated_tls_source(
    operator, monkeypatch
):
    state, _, native = setup_case(monkeypatch)
    source = st42_connection.source
    async with native:
        captured = source(state.hmc_config)
        monkeypatch.setattr(
            st42_connection,
            "source",
            lambda cfg: captured | {"tls_source": "different-fixture-source"},
        )
        with pytest.raises(ValueError, match="negotiated endpoint"):
            st42_connection.negotiated_witness(native, state.hmc_config)


@pytest.mark.asyncio
async def test_recovery_returns_the_ssh_source_it_checked(operator, monkeypatch):
    state, _, native = setup_case(monkeypatch)
    async with native:
        witness = st42_connection.negotiated_witness(native, state.hmc_config)
    pinned = st42_connection.pin_for_recovery(state.hmc_config, witness)
    from live_test.st42_native import ReleasedClient

    async with ReleasedClient(pinned, native.release) as recovery:
        original = st42_connection.source
        samples = []

        def measured(config):
            sample = original(config)
            samples.append(sample)
            return sample

        monkeypatch.setattr(st42_connection, "source", measured)
        recovered = st42_connection.negotiated_witness(
            recovery, state.hmc_config, retained=witness
        )
        assert samples == [
            {k: v for k, v in recovered.items() if k != "negotiated_port"}
        ]
        assert recovered == witness


def test_observed_companion_link_is_required_through_the_checked_read(
    operator, monkeypatch, tmp_path
):
    key = asyncssh.generate_private_key("ssh-ed25519")
    selected = tmp_path / "selected"
    selected.touch(mode=0o600)
    selected.write_bytes(key.export_private_key())
    config = operator.model_copy(update={"ssh_key_file": str(selected)})
    bare = st42_connection.source(config) | {"negotiated_port": 443}
    actual = tmp_path / "operator-public"
    actual.write_bytes(key.export_public_key())
    (tmp_path / "selected.pub").symlink_to(actual)
    read = _direct.read_operator_bytes

    def unavailable(path, **kw):
        if path == actual:
            raise _direct.MissingOperatorFile
        return read(path, **kw)

    with _direct.bound(config):
        assert len(transport._connect_kwargs(config)["client_keys"]) == 1
        monkeypatch.setattr(_direct, "read_operator_bytes", unavailable)
        with pytest.raises(ValueError, match="valid companion"):
            transport._connect_kwargs(config)
        with pytest.raises(ValueError, match="valid companion"):
            st42_connection.pin_for_recovery(config, bare)


def test_ssh_certificate_agrees_with_the_textual_algorithm(operator, tmp_path):
    key = asyncssh.generate_private_key("ssh-ed25519")
    selected = tmp_path / "selected"
    selected.touch(mode=0o600)
    selected.write_bytes(key.export_private_key())
    config = operator.model_copy(update={"ssh_key_file": str(selected)})
    cert = key.generate_user_certificate(key, "fixture")
    public = tmp_path / "selected-cert.pub"
    public.write_bytes(
        b"# fixture owner\n" + cert.export_certificate() + b"# fixture end\n"
    )
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    assert st42_connection.pin_for_recovery(config, witness)
    _, blob = cert.export_certificate().split(b" ", 1)
    public.write_bytes(b"ssh-rsa-cert-v01@openssh.com " + blob)
    with pytest.raises(ValueError, match="valid companion"):
        st42_connection.pin_for_recovery(config, witness)


@pytest.mark.asyncio
async def test_native_acceptance_without_provenance_discards_every_session_credential(
    operator, monkeypatch
):
    import httpx

    from hmcpctl.errors import HMCError

    _, model, native = setup_case(monkeypatch)
    deliveries = []

    def route(request):
        deliveries.append(request.method)
        response = model.transport(request)
        response.headers["Set-Cookie"] = "session=fixture; Path=/; Secure"
        return response

    synthetic_response = httpx.MockTransport(route)
    monkeypatch.setattr(
        native._http, "_transport_for_url", lambda url: synthetic_response
    )
    try:
        with pytest.raises(HMCError, match="lacks evidence"):
            await native.logon()
        assert not native.is_logged_on and "X-API-Session" not in native._http.headers
        assert native.authenticated_user is None and native.authenticated_origin is None
        assert not native._http.cookies
        await native.logoff()
        assert deliveries == ["PUT"]
    finally:
        await native._http.aclose()


@pytest.mark.asyncio
async def test_private_linux_system_tls_keeps_approved_roots_at_wrap_bio(
    operator, tmp_path, monkeypatch
):
    import re
    import ssl
    from types import SimpleNamespace

    import certifi
    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    roots = re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
        Path(certifi.where()).read_text(),
        re.DOTALL,
    )
    first, other = (tmp_path / name for name in ("selected.pem", "other.pem"))
    first.write_text(roots[0])
    other.write_text(roots[1])
    directory = tmp_path / "roots.d"
    directory.mkdir()
    defaults = ssl.get_default_verify_paths()._replace(
        cafile=str(
            other
        ),  # an earlier environment-derived lookup is not a system input
        capath=str(directory),
        openssl_cafile=str(first),
        openssl_capath=str(directory),
    )
    monkeypatch.setattr(st42_connection, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: defaults)
    witness = st42_connection.source(operator) | {"negotiated_port": 443}
    pinned = st42_connection.pin_for_recovery(operator, witness)
    native = ReleasedClient(pinned, Release("fixture", "vios", PV, PVID, GROUP))
    try:
        assert native.tls == st42_connection.LinuxSystemTrust(
            str(first.resolve()), str(directory.resolve())
        )
        context = native._http._transport._pool._ssl_context
        monkeypatch.setenv("SSL_CERT_FILE", str(other))
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
        with patch.object(
            ssl,
            "get_default_verify_paths",
            side_effect=AssertionError("late trust selection"),
        ):
            tls = context.wrap_bio(
                ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="hmc.test"
            )
        assert (
            tls.context.verify_mode == ssl.CERT_REQUIRED and tls.context.check_hostname
        )
        assert tls.context.get_ca_certs(binary_form=True) == [
            ssl.PEM_cert_to_DER_cert(roots[0])
        ]
    finally:
        await native._http.aclose()


def test_unprovable_linux_system_tls_requires_the_existing_explicit_bundle(
    operator, monkeypatch, tmp_path
):
    import ssl
    from types import SimpleNamespace

    import certifi

    empty = tmp_path / "roots.d"
    empty.mkdir()
    defaults = ssl.get_default_verify_paths()._replace(
        cafile=None,
        capath=str(empty),
        openssl_cafile=str(tmp_path / "absent"),
        openssl_capath=str(empty),
    )
    monkeypatch.setattr(st42_connection, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: defaults)
    with pytest.raises(ValueError, match="HMC_CA_BUNDLE"):
        st42_connection.native_source(operator)
    bundle = operator.model_copy(update={"ca_bundle": certifi.where()})
    assert st42_connection.resolved_tls(bundle) == (
        "bundle",
        str(Path(certifi.where()).resolve()),
    )


def test_private_linux_system_tls_admits_a_hashed_directory_without_default_file(
    operator, monkeypatch, tmp_path
):
    import ssl
    from types import SimpleNamespace

    import certifi

    directory = tmp_path / "ca-directory"
    directory.mkdir()
    (directory / "1234abcd.0").symlink_to(certifi.where())
    alias = tmp_path / "compiled-directory"
    alias.symlink_to(directory)
    defaults = ssl.get_default_verify_paths()._replace(
        cafile=None,
        capath=str(alias),
        openssl_cafile=str(tmp_path / "absent"),
        openssl_capath=str(alias),
    )
    monkeypatch.setattr(st42_connection, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: defaults)
    assert st42_connection.resolved_tls(operator) == st42_connection.LinuxSystemTrust(
        None, str(directory.resolve())
    )
    (directory / "1234abcd.0").unlink()
    (directory / "1234abcd.0").mkdir()
    with pytest.raises(ValueError, match="HMC_CA_BUNDLE"):
        st42_connection.resolved_tls(operator)


@pytest.mark.asyncio
@pytest.mark.parametrize("retirement_status", [200, 202, 204, 409])
async def test_replacement_logon_retires_at_recorded_origin_after_port_drift(
    operator, monkeypatch, retirement_status
):
    import httpx

    from hmcpctl.errors import HMCError

    _, model, native = setup_case(monkeypatch)
    deliveries = []

    def route(request):
        deliveries.append(
            (
                request.method,
                request.url.port or 443,
                "Cookie" in request.headers,
                "X-API-Session" in request.headers,
            )
        )
        if request.method == "DELETE":
            return httpx.Response(retirement_status)
        response = model.transport(request)
        response.headers["Set-Cookie"] = "session=fixture; Path=/; Secure"
        return response

    native._http._transport = httpx.MockTransport(route)
    async with native:
        native._http.base_url = native._http.base_url.copy_with(port=12443)
        failure = (
            "logoff failed" if retirement_status == 409 else "Logon origin changed"
        )
        with pytest.raises(HMCError, match=failure):
            await native.logon()
        assert not native.is_logged_on and not native._http.cookies
        assert "X-API-Session" not in native._http.headers
        assert native.authenticated_origin is None and native.authenticated_user is None
    assert deliveries == [("PUT", 443, False, False), ("DELETE", 443, True, True)]


@pytest.mark.asyncio
async def test_cookie_only_request_must_stay_at_the_authenticated_origin(
    operator, monkeypatch
):
    import httpx

    from hmcpctl.errors import HMCError

    _, model, native = setup_case(monkeypatch)
    deliveries = []

    def route(request):
        if request.url.path == "/rest/api/web/Logon":
            return model.transport(request)
        deliveries.append(
            (
                request.url.port or 443,
                "Cookie" in request.headers,
                "X-API-Session" in request.headers,
            )
        )
        return httpx.Response(204)

    native._http._transport = httpx.MockTransport(route)
    async with native:
        for port in (443, 12443):
            request = httpx.Request(
                "GET",
                native.authenticated_origin.copy_with(port=port, path="/synthetic"),
                headers={"Cookie": "fixture=sample"},
            )
            if port == 443:
                assert (await native._http.send(request)).status_code == 204
            else:
                with pytest.raises(HMCError, match="authenticated origin"):
                    await native._http.send(request)
    assert deliveries == [(443, True, False)]


def test_unloadable_compiled_linux_ca_reports_the_explicit_bundle_remedy(
    operator, monkeypatch, tmp_path
):
    import ssl
    from types import SimpleNamespace

    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient

    cafile = tmp_path / "compiled-system-ca"
    cafile.write_text("fixture without a CA certificate")
    defaults = ssl.get_default_verify_paths()._replace(
        cafile=str(cafile),
        openssl_cafile=str(cafile),
        capath=None,
        openssl_capath=str(tmp_path / "absent"),
    )
    monkeypatch.setattr(st42_connection, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: defaults)
    with pytest.raises(ValueError, match="Configure HMC_CA_BUNDLE") as failure:
        ReleasedClient(operator, Release("test", "vios", PV, PVID, GROUP))
    assert str(cafile) not in str(failure.value)


def _complete_memory_tls(client, server, hostname):
    import ssl

    client_in, client_out, server_in, server_out = (ssl.MemoryBIO() for _ in range(4))
    request = client.wrap_bio(client_in, client_out, server_hostname=hostname)
    response = server.wrap_bio(server_in, server_out, server_side=True)
    for _ in range(20):
        complete = 0
        for endpoint, outgoing, incoming in (
            (request, client_out, server_in),
            (response, server_out, client_in),
        ):
            try:
                endpoint.do_handshake()
                complete += 1
            except ssl.SSLWantReadError:
                pass
            if outgoing.pending:
                incoming.write(outgoing.read())
        if complete == 2:
            return request.getpeercert()
    pytest.fail("offline TLS handshake did not finish")


@pytest.mark.asyncio
async def test_pinned_native_capath_only_context_verifies_through_lazy_lookup(
    operator, monkeypatch, tmp_path
):
    import ssl
    from contextlib import AsyncExitStack
    from types import SimpleNamespace

    from live_test.st42_identity import Release
    from live_test.st42_native import ReleasedClient
    from tls_fixture import self_signed_cert, ssl_cert_dir_hash

    cert, key = self_signed_cert(tmp_path)
    directory = tmp_path / "roots.d"
    directory.mkdir()
    hashed = directory / f"{ssl_cert_dir_hash(cert)}.0"
    hashed.symlink_to(cert)
    defaults = ssl.get_default_verify_paths()._replace(
        cafile=None,
        openssl_cafile=str(tmp_path / "absent"),
        capath=str(directory),
        openssl_capath=str(directory),
    )
    monkeypatch.setattr(st42_connection, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: defaults)
    config = operator.model_copy(update={"host": "127.0.0.1"})
    witness = st42_connection.source(config) | {"negotiated_port": 443}
    pinned = st42_connection.pin_for_recovery(config, witness)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key)
    async with AsyncExitStack() as cleanup:
        contexts = []
        for _ in range(2):
            native = ReleasedClient(pinned, Release("test", "vios", PV, PVID, GROUP))
            cleanup.push_async_callback(native._http.aclose)
            contexts.append(native._http._transport._pool._ssl_context)
        admitted, without_entry = contexts
        assert _complete_memory_tls(admitted, server, config.host)
        hashed.unlink()
        with pytest.raises(ssl.SSLCertVerificationError):
            _complete_memory_tls(without_entry, server, config.host)
