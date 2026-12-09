"""Applicability of ~/.ssh/config blocks to the private ST42 direct SSH selector."""

from __future__ import annotations

import base64
import hashlib
import hmac
import shutil
import subprocess
import sys

import asyncssh
import pytest

from hmcpctl.config import HMCConfig
from hmcpctl.ssh import _direct

HOST = "hmc-R1.example"

ADMITTED = [
    ("", None),
    ("Host other-host\n IdentityFile ~/.ssh/other_key\n User someone\n", None),
    (
        (
            "Host other-host\n ProxyJump jump.example\n ProxyCommand nc %h %p\n"
            " ServerAliveInterval 30\n AddKeysToAgent yes\n IgnoreUnknown UseKeychain\n"
            ' UseKeychain yes\n IdentityFile "/path with space"\n Port 2222\n'
            " HostName elsewhere.example\nHost hmc-R1.example\n HostKeyAlias witness\n"
        ),
        "witness",
    ),
    ("Host *.other\n ProxyJump jump\nHost hmc-R1.*\n HostKeyAlias wild\n", "wild"),
    ("Host other-host *.example !hmc-R1.example\n ProxyJump jump\n", None),
    ("Host !other-host\n ProxyJump jump\n", None),
    ("Host !hmc-R1.example *\n ProxyJump jump\n", None),
    ("Host hmc-R?.example\n HostKeyAlias single\n", "single"),
    ("Host hmc-R??.example\n ProxyJump jump\n", None),
    ("Host other-host,another-host\n User x\n", None),
    ("Host=other-host\n User=x\nHost = hmc-R1.example\n HostKeyAlias=eq\n", "eq"),
    ("Host other-host\r\n User x\r\nHost *\r\n HostKeyAlias crlf\r\n", "crlf"),
    (
        (
            "Host hmc-R1.example\n HostKeyAlias first\n Port 22\n HostName hmc-R1.example\n"
            "Host *\n HostKeyAlias second\n Port 2222\n HostName other-host\n"
        ),
        "first",
    ),
    ("Host hmc-R1.example\n HostKeyAlias first\nHost *\n HostKeyAlias none\n", "first"),
    (
        "Host hmc-R1.example\n HostKeyAlias first.example\nHost *\n HostKeyAlias Later.example\n",
        "first.example",
    ),
    ("Port 022\nHost *\n Port 2222\n", None),
    ("# comment\n\n  \t\nHost other-host\n# Match exec x\n User x\n", None),
    ("ServerAliveInterval 30\nServerAliveCountMax 3\nHost other-host\n User x\n", None),
    (
        (
            "serveraliveinterval=015\nTCPKeepAlive TRUE\nHost *\n ConnectTimeout 0\n"
            " ServerAliveCountMax 999999999\nHost hmc-R1.example\n HostKeyAlias ka\n"
        ),
        "ka",
    ),
]

KEEPALIVE = [
    "ServerAliveInterval 30\nServerAliveCountMax 3\nConnectTimeout 10\nTCPKeepAlive no\n",
    "ServerAliveInterval 0\nServerAliveCountMax 1\nConnectTimeout 000000030\n",
    "ServerAliveInterval 999999999\nServerAliveCountMax 999999999\nTCPKeepAlive False\n",
]


@pytest.mark.parametrize("text,alias", ADMITTED)
def test_inapplicable_blocks_admit_and_match_asyncssh(tmp_path, text, alias):
    path = tmp_path / "config"
    path.write_text(text, newline="")
    assert _direct._settings(path, HOST) == alias
    options = asyncssh.SSHClientConnectionOptions(
        config=[path], host=HOST, username="tester", client_keys=None
    )
    assert (options.host, options.port, options.host_key_alias) == (HOST, 22, alias)
    assert options.tunnel is None and options.proxy_command is None
    assert options.username == "tester"


@pytest.mark.skipif(shutil.which("ssh") is None, reason="no OpenSSH client")
@pytest.mark.parametrize("text,alias", ADMITTED)
def test_admitted_settings_match_openssh(tmp_path, text, alias):
    path = tmp_path / "config"
    # ssh -G fails on unknown keywords in any block; keep the matching semantics only.
    text = text.replace("UseKeychain yes", "")
    path.write_text(text, newline="")
    result = subprocess.run(
        ["ssh", "-G", "-F", str(path), HOST],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    settings = dict(
        line.split(" ", 1) for line in result.stdout.splitlines() if " " in line
    )
    assert settings["port"] == "22"
    assert settings["hostname"] == HOST.lower()
    assert settings.get("hostkeyalias") == alias
    assert "proxyjump" not in settings and "proxycommand" not in settings
    assert settings["user"] not in ("someone", "x")


@pytest.mark.parametrize(
    "text,line,keyword",
    [
        ("Host *\n User x\n", 2, "User"),
        ("Host hmc-R1.example\n ProxyJump jump\n", 2, "ProxyJump"),
        ("Host other-host hmc-R1.example\n ProxyCommand nc\n", 2, "ProxyCommand"),
        ("Host *.example\n IdentityFile x\n", 2, "IdentityFile"),
        ("IdentityFile x\nHost other-host\n", 1, "IdentityFile"),
        ("Host other-host\n User x\nHost *\n ForwardAgent yes\n", 4, "ForwardAgent"),
        ("Host *\n StrictHostKeyChecking no\n", 2, "StrictHostKeyChecking"),
        ("UserKnownHostsFile /dev/null\n", 1, "UserKnownHostsFile"),
        ("Host *\n PreferredAuthentications password\n", 2, "PreferredAuthentications"),
        ("ServerAliveInterval 1m\n", 1, "ServerAliveInterval"),
        ("Host *\n ServerAliveCountMax 3_0\n", 2, "ServerAliveCountMax"),
        ("ServerAliveCountMax 0\n", 1, "ServerAliveCountMax"),
        ("ServerAliveCountMax 03\n", 1, "ServerAliveCountMax"),
        ("ConnectTimeout 1234567890\n", 1, "ConnectTimeout"),
        ("ConnectTimeout -1\n", 1, "ConnectTimeout"),
        ("TCPKeepAlive maybe\n", 1, "TCPKeepAlive"),
        ("TCPKeepAlive ye\u017f\n", 1, "TCPKeepAlive"),
        ("ServerAliveInterval 30 # every 30 seconds\n", 1, "ServerAliveInterval"),
        ("ServerAliveInterval\n", 1, "line"),
        ("Host hmc-R1.example\n HostName elsewhere.example\n", 2, "HostName"),
        ("Host *\n Port 2222\n", 2, "Port"),
        ("Host *\n Port 22\n Port invalid\n", 3, "Port"),
        ("Host *\n HostKeyAlias two words\n", 2, "HostKeyAlias"),
        ("Host *\n HostKeyAlias %h\n", 2, "HostKeyAlias"),
        ("Host *\n HostKeyAlias none\n", 2, "HostKeyAlias"),
        ("Host hmc-R1.example\n HostKeyAlias NONE\n", 2, "HostKeyAlias"),
        ("HostKeyAlias NoNe\nHost *\n HostKeyAlias second\n", 1, "HostKeyAlias"),
        ("Host *\n HostKeyAlias MiXeD-alias.example\n", 2, "HostKeyAlias"),
        ("HostKeyAlias Z\nHost *\n HostKeyAlias second\n", 1, "HostKeyAlias"),
        ("Host hmc-R1.example\n HostKeyAlias hmc-R1.example\n", 2, "HostKeyAlias"),
        ("Host other-host\n Match exec x\n", 2, "Match"),
        ("Host other-host\n Include other\n", 2, "Include"),
        ("match all\n", 1, "match"),
        ("Host other-host,hmc-R1.example\n", 1, "Host"),
        ("Host hmc-R1.example a,b\n User x\n", 2, "User"),
        ("Host *\n Hunter2SecretToken\n", 2, "line"),
        ("Host hmc-r1.example\n", 1, "Host"),
        ("Host HMC-R1.*\n", 1, "Host"),
        ("Host other-host # hmc-R1.example\n", 1, "Host"),
        ('Host "hmc-R1.example"\n', 1, "Host"),
        ("Host [h]mc-R1.example\n", 1, "Host"),
        ("Host\n", 1, "Host"),
        ("Host other-host\rUser x\n", 1, "line"),
        ('"Host" other-host\n', 1, "line"),
        ("Host other-host\n\tUser\x0cx\n", 2, "line"),
    ],
)
def test_applicable_or_undecidable_lines_refuse_by_line(tmp_path, text, line, keyword):
    path = tmp_path / "config"
    path.write_text(text, newline="")
    with pytest.raises(ValueError) as caught:
        _direct._settings(path, HOST)
    assert str(caught.value).startswith(f"Direct SSH config line {line}: {keyword}")
    for value in ("elsewhere", "jump", "Hunter2"):
        assert value not in str(caught.value)


@pytest.mark.skipif(shutil.which("ssh") is None, reason="no OpenSSH client")
@pytest.mark.parametrize("text", KEEPALIVE)
def test_admitted_keepalive_values_agree(tmp_path, text):
    path = tmp_path / "config"
    path.write_text(text)
    assert _direct._settings(path, HOST) is None
    options = asyncssh.SSHClientConnectionOptions(
        config=[path], host=HOST, username="tester", client_keys=None
    )
    result = subprocess.run(
        ["ssh", "-G", "-F", str(path), HOST],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    settings = dict(
        line.split(" ", 1) for line in result.stdout.splitlines() if " " in line
    )
    # AsyncSSH reports no connect timeout as None where OpenSSH prints none or 0.
    timeout = settings["connecttimeout"]
    assert options.connect_timeout == (
        None if timeout in ("none", "0") else int(timeout)
    )
    assert options.keepalive_interval == int(settings["serveraliveinterval"])
    assert options.keepalive_count_max == int(settings["serveralivecountmax"])
    assert options.tcp_keepalive == (settings["tcpkeepalive"] == "yes")


def test_missing_config_admits_without_alias(tmp_path):
    assert _direct._settings(tmp_path / "absent", HOST) is None


def test_many_wildcards_decide_quickly(tmp_path):
    path = tmp_path / "config"
    path.write_text("Host " + "*" * 4000 + ":\n User x\n")
    program = (
        "import sys; from pathlib import Path; from hmcpctl.ssh import _direct; "
        "assert _direct._settings(Path(sys.argv[1]), sys.argv[2]) is None"
    )
    # A backtracking matcher would hang; the child bounds it and names this test.
    subprocess.run(
        [sys.executable, "-c", program, str(path), HOST], check=True, timeout=10
    )


def test_none_alias_refusal_names_the_parser_split_without_the_value(tmp_path):
    path = tmp_path / "config"
    path.write_text("HostKeyAlias NoNe\n")
    with pytest.raises(ValueError) as caught:
        _direct._settings(path, HOST)
    assert str(caught.value) == (
        "Direct SSH config line 1: HostKeyAlias is none, which OpenSSH reads as an "
        "alias and AsyncSSH as no alias; remove it or name a real alias"
    )
    assert "NoNe" not in str(caught.value)


def test_mixed_case_alias_refusal_names_the_parser_split_without_the_value(tmp_path):
    path = tmp_path / "config"
    path.write_text(
        "Host other-host\n User x\nHost *\n HostKeyAlias MiXeD-alias.example\n"
    )
    with pytest.raises(ValueError) as caught:
        _direct._settings(path, HOST)
    assert str(caught.value) == (
        "Direct SSH config line 4: HostKeyAlias has uppercase letters, which OpenSSH "
        "lowercases and AsyncSSH matches as written; write the alias in lowercase"
    )
    assert "mixed-alias" not in str(caught.value).lower()


# A fixed public key keeps parametrized test ids identical across xdist workers.
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJyCXEeEGf6lYznW/CYkU4X/TCU+5s7M+XcJj57kLJpb"
LOOKUP = "hmc-r1.test"
PATTERN_REFUSAL = (
    "host pattern has uppercase letters, which OpenSSH lowercases and AsyncSSH "
    "matches as written; write the pattern in lowercase"
)
# One entry each; OpenSSH and AsyncSSH read every one differently for LOOKUP.
SPLIT_ENTRIES = [
    f"HmC-R1.test {KEY}\n",
    f"h?C-r1.test {KEY}\n",
    f"*,!HMC-R1.test {KEY}\n",
    f"@cert-authority HMC-R1.test {KEY}\n",
    f"@revoked x,HMC-R1.test {KEY}\n",
    f"@cert-authority #x,*,!HMC-R1.test {KEY}\n",
    f"@revoked #x,*,!HMC-R1.test {KEY}\n",
    f"@ cert-authority *,!HMC-R1.test {KEY}\n",
    f"@\trevoked *,!HMC-R1.test {KEY}\n",
]


def _hashed(name: str) -> str:
    salt = b"\xfa" * 20
    digest = hmac.new(salt, name.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"


@pytest.fixture
def account(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir(mode=0o700)
    known_hosts = tmp_path / ".ssh/known_hosts"
    known_hosts.touch(mode=0o600)
    return known_hosts


def _config(host: str = LOOKUP, **values) -> HMCConfig:
    return HMCConfig.from_mapping(
        {
            "host": host,
            "user": "tester",
            "password": "fixture",  # pragma: allowlist secret - inert test input
            **values,
        }
    )


def test_mixed_case_host_refuses_without_echoing_it(account):
    with pytest.raises(ValueError) as caught:
        _direct.resolve(_config("HmC-R1.test"))
    assert str(caught.value) == (
        "Direct SSH requires the configured HMC host in lowercase, which OpenSSH "
        "lowercases and AsyncSSH matches as written; configure the host in lowercase"
    )
    assert "r1" not in str(caught.value).lower()
    assert _direct.resolve(_config()).host == LOOKUP


@pytest.mark.parametrize(
    "text,line,alias",
    [
        *[(entry, 1, None) for entry in SPLIT_ENTRIES],
        (f"# Other,*\nother.test {KEY}\n\n{SPLIT_ENTRIES[2]}", 4, None),
        (f"x.test {KEY}\r*,!HMC-R1.test {KEY}\n", 1, None),
        (f"hmc-r1.test {KEY}\nWitness.test {KEY}\n", 2, "witness.test"),
        # OpenSSH splits fields on spaces and tabs only; AsyncSSH on any whitespace.
        (f"x\u00a0y,HMC-R1.test {KEY}\n", 1, None),
        (f"\u00a0*,!HMC-R1.test {KEY}\n", 1, None),
    ],
    ids=[
        *["exact", "wildcard", "negated", "ca", "revoked", "ca-pound", "revoked-pound"],
        *["ca-spaced", "revoked-spaced", "later", "cr", "alias"],
        *["openssh-field", "asyncssh-field"],
    ],
)
def test_applicable_uppercase_known_hosts_entry_refuses_by_line(
    account, text, line, alias
):
    account.write_text(text, newline="")
    if alias:
        (account.parent / "config").write_text(f"HostKeyAlias {alias}\n")
    with pytest.raises(ValueError) as caught:
        _direct.resolve(_config())
    assert str(caught.value) == f"Direct SSH known_hosts line {line}: {PATTERN_REFUSAL}"


@pytest.mark.parametrize(
    "text,alias,verify",
    [
        (f"Other.test {KEY}\nhmc-r1.test {KEY}\n", None, True),
        (f"{_hashed(LOOKUP)} {KEY}\n", None, True),
        (f"[HMC-R1.test]:22 {KEY}\n", None, True),
        (f"# HMC-R1.test,*\n  #Other,* {KEY}\n@revoked other.test {KEY}\n", None, True),
        (f"HMC-R1.test {KEY}\nwitness.test {KEY}\n", "witness.test", True),
        (f"HMC-R1.test {KEY}\n", None, False),
    ],
    ids=["other", "hashed", "bracketed", "comments", "unused-host", "unverified"],
)
def test_inapplicable_hashed_or_unverified_entries_admit(account, text, alias, verify):
    assert any(c.isupper() for c in _hashed(LOOKUP))
    account.write_text(text, newline="")
    if alias:
        (account.parent / "config").write_text(f"HostKeyAlias {alias}\n")
    selected = _direct.resolve(_config(ssh_verify_host_key=verify))
    assert selected.alias == alias
    assert selected.known_hosts == (str(account.resolve()) if verify else None)


def test_unreadable_known_hosts_refuses_without_the_path(account, monkeypatch):
    def unreadable(path):
        raise OSError(f"cannot read {path}")

    monkeypatch.setattr(_direct.Path, "read_bytes", unreadable)
    with pytest.raises(ValueError) as caught:
        _direct.resolve(_config())
    assert str(caught.value) == (
        "ST42 requires an accessible active trust source of the configured type"
    )


def test_bracketed_pattern_is_literal():
    assert not _direct._list_matches(["[hmc-r1.test]:22"], LOOKUP)
    assert _direct._list_matches(["[hmc-r1.test]:2?"], "[hmc-r1.test]:22")


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no OpenSSH client")
@pytest.mark.parametrize(
    "text",
    SPLIT_ENTRIES,
    ids=[
        *["exact", "wildcard", "negated", "ca", "revoked", "ca-pound", "revoked-pound"],
        *["ca-spaced", "revoked-spaced"],
    ],
)
def test_refused_entries_split_openssh_and_asyncssh(tmp_path, text):
    path = tmp_path / "known_hosts"
    path.write_text(text)
    found = subprocess.run(
        ["ssh-keygen", "-F", LOOKUP, "-f", str(path)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    keys = asyncssh.import_known_hosts(text).match(LOOKUP, "", None)
    assert (found.returncode == 0) != any(keys[:3])
