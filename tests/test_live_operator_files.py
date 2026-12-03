"""Effective file access for the live loaders on disposable local files."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hmcpctl import _operator_file as files

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from live_test import config


@pytest.fixture
def public_dir(monkeypatch):
    from hmcpctl import config as policy

    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        root.chmod(0o755)
        monkeypatch.setattr(policy, "config_dir", lambda: root)
        monkeypatch.delenv("HMC_PROFILE", raising=False)
        yield root


def read(path):
    return files.read_operator_bytes(path, limit=128)


@pytest.mark.parametrize("name", ["HMC_PASSWORD", "HmC_PasSwOrD", "INACTIVE"])
def test_canonical_and_inactive_named_passwords_require_privacy(public_dir, name):
    profile = public_dir / "config.toml"
    profile.write_text(
        'default_profile="active"\n[profiles.active]\nuser="test"\n'
        '[profiles.inactive]\npassword_env="INACTIVE"\n'  # pragma: allowlist secret - synthetic TOML fixture
    )
    path = public_dir / ".env"
    path.write_text(f"{name}=fixture\n")
    path.chmod(0o644)
    with pytest.raises(config.LiveFileError, match="supplementary"):
        config.inputs(path)
    path.chmod(0o600)
    assert config.inputs(path).entries == ((1, name, "fixture"),)


def test_literal_in_another_profile_and_nonsecret_profile(public_dir):
    profile = public_dir / "config.toml"
    source = 'default_profile="active"\n[profiles.active]\nuser="operator"\n'
    profile.write_text(source)
    profile.chmod(0o644)
    assert (
        config.inputs(public_dir / ".env").document.data["default_profile"] == "active"
    )
    literal = '[profiles.other]\npassword="fixture"\n'  # pragma: allowlist secret
    profile.write_text(source + literal)
    with pytest.raises(config.LiveFileError, match="TOML profile"):
        config.inputs(public_dir / ".env")
    profile.chmod(0o600)
    assert config.inputs(public_dir / ".env").named_password is None


def test_only_the_physical_parent_and_single_link_can_establish_privacy(public_dir):
    private = public_dir / "private"
    private.mkdir(mode=0o700)
    leaf = private / "input"
    leaf.write_bytes(b"fixture")
    leaf.chmod(0o644)
    assert read(leaf) == (b"fixture", True)
    alias = public_dir / "alias"
    os.link(leaf, alias)
    assert read(leaf) == (b"fixture", False)
    leaf.chmod(0o600)
    assert read(alias) == (b"fixture", True)
    public = public_dir / "public"
    public.write_bytes(b"public")
    public.chmod(0o644)
    (private / "outside").symlink_to(public_dir)
    assert read(private / "outside/public") == (b"public", False)


def test_directory_alias_and_parent_components_follow_kernel_order(public_dir):
    nested = public_dir / "one/two"
    nested.mkdir(parents=True)
    (public_dir / "link").symlink_to("one/two")
    chosen = public_dir / "one/input"
    chosen.write_bytes(b"correct")
    chosen.chmod(0o600)
    assert read(public_dir / "link/../input") == (b"correct", True)


@pytest.mark.parametrize(
    "kind", ["final-link", "broken-directory", "fifo", "size", "writable-dir"]
)
def test_uncertain_sources_refuse_instead_of_falling_back(public_dir, kind):
    data = public_dir / "input"
    if kind == "final-link":
        data.symlink_to("absent")
    elif kind == "broken-directory":
        (public_dir / "directory").symlink_to("missing")
        data = public_dir / "directory/input"
    elif kind == "fifo":
        os.mkfifo(data)
    elif kind == "size":
        data.write_bytes(b"x" * 129)
    else:
        public_dir.chmod(0o777)
        data.touch()
    with pytest.raises(ValueError):
        read(data)


def _grant(path, permission):
    if sys.platform == "darwin":
        subprocess.run(
            ["chmod", "+a", f"everyone allow {permission}", path], check=True
        )
    else:
        # Linux uapi/linux/posix_acl_xattr.h: version 2, named user and effective mask.
        owner = 7 if path.is_dir() else 6
        permitted = {"read": 4, "search": 1, "write": 2}[permission]
        undefined = 0xFFFFFFFF
        entries = [
            (1, owner, undefined),
            (2, permitted, 65534),
            (4, 0, undefined),
            (16, permitted, undefined),
            (32, 0, undefined),
        ]
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", *item) for item in entries
        )
        os.setxattr(path, "system.posix_acl_access", acl)


def test_actual_file_acl_and_directory_search_acl(public_dir):
    source = public_dir / ".env"
    source.write_text("HMC_PASSWORD=fixture\n")
    source.chmod(0o600)
    assert config.inputs(source).entries
    _grant(source, "read")
    with pytest.raises(config.LiveFileError):
        config.inputs(source)
    private = public_dir / "private"
    private.mkdir(mode=0o700)
    moved = private / ".env"
    source.rename(moved)
    assert config.inputs(moved).entries
    _grant(private, "search")
    with pytest.raises(config.LiveFileError):
        config.inputs(moved)


def test_readable_nonsecret_acl_allowed_and_writable_acl_refused(public_dir):
    profile = public_dir / "config.toml"
    profile.write_text('[profiles.lab]\nuser="operator"\n')
    profile.chmod(0o600)
    _grant(profile, "read")
    assert config.inputs(public_dir / ".env").document.data
    _grant(profile, "write")
    with pytest.raises(config.LiveFileError, match="TOML profile"):
        config.inputs(public_dir / ".env")


def test_opened_regular_file_must_match_the_checked_identity(public_dir, monkeypatch):
    source = public_dir / "settings"
    source.write_bytes(b"generation one")
    replacement = public_dir / "replacement"
    replacement.write_bytes(b"generation two")
    open_file = os.open

    def replace_before_open(name, flags, **kwargs):
        if name == source.name:
            replacement.replace(source)
        return open_file(name, flags, **kwargs)

    monkeypatch.setattr(os, "open", replace_before_open)
    with pytest.raises(ValueError, match="changed during lookup"):
        read(source)


def test_unknown_access_metadata_produces_an_actionable_refusal(
    public_dir, monkeypatch
):
    def unknown():
        raise OSError("private provider diagnostic")

    monkeypatch.setattr(files, "access_checks", unknown)
    source = public_dir / ".env"
    source.touch()
    with pytest.raises(config.LiveFileError) as error:
        config.inputs(source)
    assert "ACL grants" in str(error.value)
    assert "private provider" not in str(error.value)


@pytest.mark.parametrize(
    "field", ["LIVE_TEST_SYSTEM_NAME", "LIVE_TEST_ENV_HMC_RELEASE", "HMC_HOST"]
)
def test_an_inactive_password_declaration_cannot_publish_a_populated_field(
    public_dir, field
):
    profile = public_dir / "config.toml"
    profile.write_text(
        f'default_profile="a"\n[profiles.a]\nuser="test"\n[profiles.b]\npassword_env="{field}"\n'
    )
    source = public_dir / ".env"
    source.write_text(f"{field}=private-fixture\n")
    source.chmod(0o600)
    with pytest.raises(config.LiveInputError, match="dedicated") as caught:
        config.inputs(source)
    assert "private-fixture" not in str(caught.value)


@pytest.mark.parametrize(
    "table",
    [
        'password="fixture"',  # pragma: allowlist secret
        '[other]\npassword="fixture"',  # pragma: allowlist secret
        'values=[{password="fixture"}]',  # pragma: allowlist secret
    ],
)
def test_misplaced_literal_passwords_also_require_toml_privacy(public_dir, table):
    profile = public_dir / "config.toml"
    profile.write_text(table)
    profile.chmod(0o644)
    with pytest.raises(config.LiveFileError, match="credential-bearing live TOML"):
        config.inputs(public_dir / ".env")
    profile.chmod(0o600)
    assert config.inputs(public_dir / ".env").document.data


@pytest.mark.parametrize("alias", ["none", "subtree", "whole-volume"])
def test_directory_privacy_requires_an_unaliased_linux_volume(
    public_dir, monkeypatch, alias
):
    from hmcpctl import _operator_acl as acl

    def topology():
        root = b"/" if alias != "subtree" else b"/restricted"
        mounts = {b"7": (b"ext4", b"8:1", root)}
        if alias == "whole-volume":
            mounts[b"8"] = (b"ext4", b"8:1", b"/")
        return mounts

    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_linux_mounts", topology)
    monkeypatch.setattr(acl, "_linux_mount", lambda fd: b"7")
    private = public_dir / "private"
    private.mkdir(mode=0o700)
    source = private / "input"
    source.write_bytes(b"fixture")
    source.chmod(0o644)
    assert read(source) == (b"fixture", alias == "none")
    source.chmod(0o600)
    assert read(source) == (b"fixture", True)


def test_missing_home_has_a_value_free_remedy(monkeypatch, capsys):
    from live_test import runner

    from hmcpctl import config as policy

    def missing():
        raise RuntimeError("private fixture location")

    monkeypatch.setattr(policy, "config_dir", missing)
    assert not runner._bootstrap_config()
    message = capsys.readouterr().out
    assert "Set HOME" in message and "live TOML profile" in message
    assert "private fixture" not in message
