"""Applicability of ~/.ssh/config blocks to the private ST42 direct SSH selector."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import shutil
import socket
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
    # OpenSSH 10.6 prints true or false where older releases print yes or no.
    spellings = {"yes": True, "true": True, "no": False, "false": False}
    assert options.tcp_keepalive is spellings[settings["tcpkeepalive"]]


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


def _blob(*parts: bytes) -> str:
    return base64.b64encode(
        b"".join(len(p).to_bytes(4, "big") + p for p in parts)
    ).decode()


def _mpint(value: int) -> bytes:
    return value.to_bytes((value.bit_length() + 8) // 8, "big")


def _rsa(bits: int, exponent: int = 65537, pad: int = 0) -> str:
    """Return an ssh-rsa key line body with a modulus of exactly ``bits`` bits."""
    padded = bytes(pad) + _mpint(exponent)
    return "ssh-rsa " + _blob(b"ssh-rsa", padded, _mpint(2 ** (bits - 1) + 1))


# The P-256 base point: a valid public point, so both clients load the key.
P256 = bytes.fromhex(
    "046b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"  # pragma: allowlist secret -- public P-256 base point
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"  # pragma: allowlist secret -- public P-256 base point
)
ECDSA_KEY = "ecdsa-sha2-nistp256 " + _blob(b"ecdsa-sha2-nistp256", b"nistp256", P256)
# The same point compressed (its y is odd), which only AsyncSSH decodes.
COMPRESSED_KEY = "ecdsa-sha2-nistp256 " + _blob(
    b"ecdsa-sha2-nistp256", b"nistp256", b"\x03" + P256[1:33]
)
_P384 = asyncssh.generate_private_key("ecdsa-sha2-nistp384").public_data[-97:]
CURVE_MISMATCH_KEY = "ecdsa-sha2-nistp256 " + _blob(
    b"ecdsa-sha2-nistp256", b"nistp384", _P384
)
DSS_KEY = "ssh-dss " + _blob(b"ssh-dss", *map(_mpint, (2**1023 + 1, 2**159 + 1, 2, 2)))
ED448_KEY = "ssh-ed448 " + _blob(b"ssh-ed448", bytes(57))
# AsyncSSH raises OverflowError, not ValueError, importing this negative exponent.
NEGATIVE_EXPONENT_RSA = _blob(b"ssh-rsa", b"\x80\x01", b"\x00" + b"\xc5" * 128)
GRAMMAR_REFUSAL = (
    "is not in the form ssh-keygen writes, which OpenSSH and AsyncSSH read alike; "
    "rewrite or remove the line"
)
ADDRESS_REFUSAL = (
    "has an address pattern AsyncSSH matches as a network and OpenSSH as text for "
    "the lookup name; remove the pattern"
)
EMPTY_NAME_REFUSAL = (
    "has an empty or empty-hashed host pattern, which AsyncSSH can match once it "
    "ignores the peer address; remove the pattern"
)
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
]


SPACING_REFUSAL = (
    "has a line break, NUL or space other than space and tab, which OpenSSH and "
    "AsyncSSH read differently; remove it"
)
# One entry each; OpenSSH and AsyncSSH read every one differently for LOOKUP.
SPACING_ENTRIES = [
    f"# c\r{LOOKUP} {KEY}\n",
    f"# c\v{LOOKUP} {KEY}\n",
    f"# c\f{LOOKUP} {KEY}\n",
    f"# c\u0085{LOOKUP} {KEY}\n",
    f"# c\u2028{LOOKUP} {KEY}\n",
    f"{LOOKUP}\u00a0{KEY}\n",
    f"x\u00a0y,{LOOKUP} {KEY}\n",
    f"\0,{LOOKUP} {KEY}\n",
    f"x.test {KEY}\r*,!HMC-R1.test {KEY}\n",
]
SPACING_IDS = [
    "cr",
    "vt",
    "ff",
    "nel",
    "ls",
    "nbsp-key",
    "nbsp-field",
    "nul",
    "cr-case",
]
# OpenSSH and AsyncSSH read each of these alike for LOOKUP; each one applies.

# 511 two-byte characters: OpenSSH bounds a subpattern in bytes, not characters.
WIDE_1022 = "\u00fc" * 511


def _hashed(name: str, salt: bytes = b"\xfa" * 20) -> str:
    digest = hmac.new(salt, name.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"


AGREED_ENTRIES = [
    f"{LOOKUP} {KEY}\r\n",
    f"hmc-r?.test,\u00fc?x {KEY}\n",
    f"{_hashed(LOOKUP)} {KEY}\n",
    f"@cert-authority {LOOKUP} {KEY}\n",
    f"@revoked  {LOOKUP}\t{KEY} comment\n",
    f"\n \t\n\t{LOOKUP} {ECDSA_KEY}  \n",
    f"{LOOKUP} {_rsa(1024)}\n",
    f"{LOOKUP} {_rsa(16384)}\n",
    f"{LOOKUP},{'a' * 1022} {KEY}\n",
    f"!{'a' * 1022},{LOOKUP} {KEY}\n",
    f"{LOOKUP},{WIDE_1022} {KEY}\n",
]
AGREED_IDS = ["crlf", "non-ascii-wildcard", "hash-agreed", "ca", "revoked", "ecdsa"]
AGREED_IDS += ["rsa-1024", "rsa-16384", "subpattern-1022", "negated-1022"]
AGREED_IDS += ["subpattern-1022-bytes"]
# Newer CPython patch releases stop ignoring base64 data after padding; AsyncSSH then
# reads a hashed field with a comma list as OpenSSH does, and the grammar refuses it anyway.
_DIGEST = _hashed(LOOKUP).rpartition("|")[2]
LENIENT_TAIL = binascii.a2b_base64(f"{_DIGEST},other.test") == binascii.a2b_base64(
    _DIGEST
)
# Canonical "...vo=" salt; "vp=" sets the two unused bits, which only AsyncSSH ignores.
_SALT = base64.b64encode(b"\xfa" * 20).decode()
# One entry each, outside the admitted grammar; the clients read each differently for LOOKUP.
GRAMMAR_ENTRIES = [
    f"{_hashed(LOOKUP)},other.test {KEY}\n",
    _hashed(LOOKUP).replace(_SALT, _SALT[:26] + "p=") + f" {KEY}\n",
    _hashed(LOOKUP).replace(_SALT, _SALT[:5] + "*" + _SALT[5:]) + f" {KEY}\n",
    f"{_hashed(LOOKUP, b'salt' * 3)} {KEY}\n",
    f"{LOOKUP} {KEY[:22]}*{KEY[22:]}\n",
    f"@ cert-authority {LOOKUP} {KEY}\n",
    f"@\trevoked {LOOKUP} {KEY}\n",
    f"@cert-authority\t{LOOKUP} {KEY}\n",
    f"{LOOKUP} {DSS_KEY}\n",
    f"{LOOKUP} {ED448_KEY}\n",
    f"{LOOKUP} {_rsa(1023)}\n",
    f"{LOOKUP} {_rsa(16385)}\n",
    f"@revoked {LOOKUP} {KEY} \u00e9\n",
    f"{LOOKUP} {COMPRESSED_KEY}\n",
    f"@cert-authority {LOOKUP} {COMPRESSED_KEY}\n",
    f"{LOOKUP} {CURVE_MISMATCH_KEY}\n",
    f"{LOOKUP} {_rsa(2048, pad=2100)}\n",
    f"{LOOKUP},{'a' * 1023} {KEY}\n",
    f"!{'a' * 1023},{LOOKUP} {KEY}\n",
    f"@cert-authority {LOOKUP},{WIDE_1022}a {KEY}\n",
]
GRAMMAR_IDS = ["hash-list", "salt-bits", "salt-junk", "salt-short", "key-junk"]
GRAMMAR_IDS += ["ca-spaced", "revoked-spaced", "ca-tab", "dss", "ed448"]
GRAMMAR_IDS += ["rsa-1023", "rsa-16385", "comment-non-ascii", "ecdsa-compressed"]
GRAMMAR_IDS += ["ca-compressed", "curve-mismatch", "rsa-padded"]
GRAMMAR_IDS += ["subpattern-1023", "negated-subpattern-1023", "subpattern-1023-bytes"]
# (HostName or HostKeyAlias, entry): AsyncSSH reads an address pattern as a network.
ADDRESS_ENTRIES = [
    ("192.0.2.10", f"192.0.2.0/24,x.* {KEY}\n"),
    ("192.0.2.10", f"*,!192.0.2.0/24 {KEY}\n"),
    ("192.0.2.10", f"@revoked *,!192.0.2.0/24 {KEY}\n"),
    ("192.0.2.10", f"192.0.2.10/32 {KEY}\n"),
    ("2001:db8:0::1", f"2001:db8::1,x.* {KEY}\n"),
]
ADDRESS_IDS = ["cidr", "negated", "revoked-negated", "host-prefix", "ipv6"]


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
        (f"hmc-r1.test {KEY}\nWitness.test {KEY}\n", 2, "witness.test"),
    ],
    ids=[
        *["exact", "wildcard", "negated", "ca", "revoked", "ca-pound", "revoked-pound"],
        *["later", "alias"],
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
        *[(text, None, True) for text in AGREED_ENTRIES],
    ],
    ids=["other", "hashed", "bracketed", "comments", "unused-host", "unverified"]
    + AGREED_IDS,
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
    ids=["exact", "wildcard", "negated", "ca", "revoked", "ca-pound", "revoked-pound"],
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


@pytest.mark.parametrize(
    "data,line,reason",
    [
        *[(text.encode(), 1, SPACING_REFUSAL) for text in SPACING_ENTRIES],
        (f"other.test {KEY}\n# a\u00a0b\n".encode(), 2, SPACING_REFUSAL),
        (
            f"other.test {KEY}\n# \xff\n".encode("latin-1"),
            2,
            "is not UTF-8 text; write the file in UTF-8",
        ),
        (f"@bogus {LOOKUP} {KEY}\n".encode(), 1, GRAMMAR_REFUSAL),
        (f"{LOOKUP}\n".encode(), 1, GRAMMAR_REFUSAL),
        *[
            (f"{field} ssh-ed25519 junk\n".encode(), 1, GRAMMAR_REFUSAL)
            for field in ("|1|abc|def", "|1|AAAA|BBBB|CC", "|x")
        ],
        (f"{LOOKUP} ssh-rsa {NEGATIVE_EXPONENT_RSA}\n".encode(), 1, GRAMMAR_REFUSAL),
        *[
            (f"{LOOKUP} {_rsa(2048, e)}\n".encode(), 1, GRAMMAR_REFUSAL)
            for e in (1, 65536)
        ],
        (f"{LOOKUP} ssh-rsa {KEY.split()[1]}\n".encode(), 1, GRAMMAR_REFUSAL),
        (f"@revoked\t{KEY}\n".encode(), 1, GRAMMAR_REFUSAL),
        (f"{LOOKUP} {_rsa(2048, pad=1)}\n".encode(), 1, GRAMMAR_REFUSAL),
        *[(text.encode(), 1, GRAMMAR_REFUSAL) for text in GRAMMAR_ENTRIES],
        (f"other.test {KEY}\n\n{GRAMMAR_ENTRIES[0]}".encode(), 3, GRAMMAR_REFUSAL),
        (f",other.test {KEY}\n".encode(), 1, EMPTY_NAME_REFUSAL),
        (f"{_hashed('')} {KEY}\n".encode(), 1, EMPTY_NAME_REFUSAL),
    ],
    ids=[*SPACING_IDS, "comment-nbsp", "not-utf8", "marker", "no-key"]
    + ["hash-padding", "hash-fields", "hash-short", "rsa-exponent"]
    + ["rsa-exponent-1", "rsa-exponent-even", "type-mismatch", "marker-tab"]
    + ["rsa-zero-byte"]
    + GRAMMAR_IDS
    + ["later", "empty", "hash"],
)
def test_split_known_hosts_line_refuses_by_line_without_its_value(
    account, data, line, reason
):
    account.write_bytes(data)
    with pytest.raises(ValueError) as caught:
        _direct.resolve(_config())
    assert str(caught.value) == f"Direct SSH known_hosts line {line}: {reason}"
    # AsyncSSH and codec errors quote the line; the refusal must not carry them.
    assert caught.value.__context__ is None


def _bound_known_hosts(account, text: str):
    account.write_text(text, newline="")
    config = _config()
    with _direct.bound(config):
        return _direct.connection_overrides(config)["known_hosts"]


def test_bound_known_hosts_match_the_name_and_ignore_the_peer_address(account):
    peer = "192.0.2.10"
    by_address = _bound_known_hosts(account, f"{peer} {KEY}\n@revoked {peer} {KEY}\n")
    assert not any(asyncssh.match_known_hosts(by_address, LOOKUP, peer, None))
    by_name = _bound_known_hosts(account, f"{LOOKUP} {KEY}\n")
    assert len(asyncssh.match_known_hosts(by_name, LOOKUP, peer, None)[0]) == 1


def test_bound_known_hosts_are_the_checked_text(account):
    trusted = _bound_known_hosts(account, f"{LOOKUP} {KEY}\n")
    account.write_text("")
    assert len(asyncssh.match_known_hosts(trusted, LOOKUP, "", None)[0]) == 1


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no OpenSSH client")
@pytest.mark.parametrize(
    "text,split",
    [
        *[(text, True) for text in SPACING_ENTRIES[:-1]],
        *[(text, False) for text in AGREED_ENTRIES],
    ],
    ids=SPACING_IDS[:-1] + AGREED_IDS,
)
def test_spacing_entries_split_and_admitted_entries_agree(tmp_path, text, split):
    path = tmp_path / "known_hosts"
    path.write_text(text, newline="")
    found = subprocess.run(
        ["ssh-keygen", "-F", LOOKUP, "-f", str(path)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    keys = asyncssh.import_known_hosts(text).match(LOOKUP, "", None)
    assert ((found.returncode == 0) != any(keys[:3])) is split


@pytest.mark.parametrize("name,text", ADDRESS_ENTRIES, ids=ADDRESS_IDS)
def test_address_pattern_split_refuses_by_line(account, name, text):
    account.write_text(f"{name},x.test {KEY}\n{text}")
    if ":" in name:
        (account.parent / "config").write_text(f"HostKeyAlias {name}\n")
    with pytest.raises(ValueError) as caught:
        _direct.resolve(_config(name if ":" not in name else LOOKUP))
    assert str(caught.value) == f"Direct SSH known_hosts line 2: {ADDRESS_REFUSAL}"


@pytest.mark.parametrize(
    "name,text",
    [("192.0.2.10", f"192.0.2.10,x.* {KEY}\n"), (LOOKUP, f"192.0.2.0/24,!x {KEY}\n")],
    ids=["address-literal", "hostname-lookup"],
)
def test_address_patterns_both_clients_read_alike_admit(account, name, text):
    account.write_text(text)
    assert _direct.resolve(_config(name)).known_hosts == str(account.resolve())


def _openssh_major() -> int:
    version = subprocess.run(["ssh", "-V"], capture_output=True, text=True, check=False)
    return int(version.stderr.split("_", 1)[1].split(".", 1)[0])


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="no OpenSSH client")
@pytest.mark.parametrize(
    "name,text,split",
    [
        *[(LOOKUP, text, True) for text in GRAMMAR_ENTRIES],
        *[(name, text, True) for name, text in ADDRESS_ENTRIES],
        *[(LOOKUP, text, False) for text in AGREED_ENTRIES],
    ],
    ids=GRAMMAR_IDS + ADDRESS_IDS + AGREED_IDS,
)
def test_grammar_refusals_split_and_admitted_forms_agree(tmp_path, name, text, split):
    if "ssh-dss" in text and _openssh_major() < 10:
        pytest.skip("OpenSSH before 10 may still read DSA keys")
    if text == GRAMMAR_ENTRIES[0] and not LENIENT_TAIL:
        pytest.skip("this Python decodes base64 strictly after padding")
    path = tmp_path / "known_hosts"
    path.write_text(text, newline="")
    found = subprocess.run(
        ["ssh-keygen", "-l", "-F", name, "-f", str(path)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    keys = asyncssh.import_known_hosts(text).match(name, "", None)
    assert ((found.returncode == 0) != any(keys[:3])) is split


def test_selection_parses_known_hosts_without_resolving_names(account, monkeypatch):
    resolve = socket.getaddrinfo
    flags = []

    def numeric_only(host, port, *args, **kwargs):
        flags.append(kwargs.get("flags", 0))
        return resolve(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", numeric_only)
    account.write_text(f"*.other.test,192.0.2.0/24 {KEY}\n")
    _direct.resolve(_config())
    # AsyncSSH parses address patterns with numeric-only getaddrinfo, never DNS.
    assert flags and all(flag & socket.AI_NUMERICHOST for flag in flags)
