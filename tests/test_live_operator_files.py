"""Effective file access for the live loaders on disposable local files."""

from __future__ import annotations

import io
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


MOUNTINFO_SAMPLES = Path(__file__).parent / "fixtures" / "mountinfo"


@pytest.fixture
def hostile_mountinfo(monkeypatch):
    """Serve this host's mount table with every filesystem turned into overlay."""
    real_open = Path.open
    with real_open(Path("/proc/self/mountinfo"), "rb") as stream:
        rows = stream.read().splitlines()
    table = b"\n".join(
        before + b" - overlay " + after.split(b" ", 1)[1]
        for before, _, after in (row.partition(b" - ") for row in rows)
    )

    def serve(self, *args, **kwargs):
        if str(self) == "/proc/self/mountinfo":
            return io.BytesIO(table)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", serve)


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


def test_privacy_uses_the_opened_file_across_private_directories_and_links(public_dir):
    private = public_dir / "private"
    private.mkdir(mode=0o700)
    leaf = private / "input"
    leaf.write_bytes(b"fixture")
    leaf.chmod(0o644)
    assert read(leaf) == (b"fixture", False)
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
    with pytest.raises(config.LiveFileError):
        config.inputs(moved)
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


@pytest.mark.parametrize(
    "options,allowed",
    [(b"rw,relatime", True), (b"rw,idmapped", False), (b"garbled", False)],
)
def test_linux_ownership_uses_the_held_descriptors_mount(
    public_dir, monkeypatch, options, allowed
):
    from hmcpctl import _operator_acl as acl

    source = public_dir / "input"
    source.touch(mode=0o600)
    device = source.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode()
    data = b"7 1 " + number + b" / / " + options + b" - ext4 device rw"
    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_identity_namespace", lambda: True)
    monkeypatch.setattr(acl, "_linux_mounts", lambda: acl._parse_mounts(data))
    monkeypatch.setattr(acl, "_linux_mount", lambda fd: b"7")
    with source.open("rb") as stream:
        if allowed:
            assert not acl.access_checks()(stream.fileno(), False)
        else:
            with pytest.raises(ValueError):
                acl.access_checks()(stream.fileno(), False)


def test_sticky_shared_directory_can_only_be_an_ancestor(public_dir):
    shared = public_dir / "shared"
    shared.mkdir()
    shared.chmod(0o1777)
    leaf = shared / "settings"
    leaf.touch(mode=0o600)
    with pytest.raises(ValueError, match="immediate directory"):
        read(leaf)
    controlled = shared / "controlled"
    controlled.mkdir(mode=0o700)
    target = controlled / "settings"
    leaf.rename(target)
    assert read(target) == (b"", True)


def test_password_profile_and_nickname_identifiers_can_be_public(public_dir):
    profile = public_dir / "config.toml"
    for data in (
        '[profiles.password]\nuser="test"\n',
        '[profiles.lab]\nuser="test"\n[nicknames]\npassword="lab"\n',  # pragma: allowlist secret - nickname fixture
    ):
        profile.write_text(data)
        profile.chmod(0o644)
        assert config.inputs(public_dir / ".env").document.data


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


@pytest.mark.skipif(
    sys.platform != "darwin", reason="requires the native Darwin ACL facility"
)
def test_owner_only_darwin_acl_has_an_applicable_remedy(public_dir):
    import pwd

    profile = public_dir / "config.toml"
    profile.touch(mode=0o600)
    owner = pwd.getpwuid(os.getuid()).pw_name
    subprocess.run(["chmod", "+a", f"user:{owner} allow write", profile], check=True)
    with pytest.raises(config.LiveFileError, match="redundant owner allow entries"):
        config.inputs(public_dir / ".env")


@pytest.mark.parametrize(
    "case", ["missing-record", "duplicate", "device-mismatch", "user-map"]
)
def test_unestablished_mount_ownership_refuses(public_dir, monkeypatch, case):
    from hmcpctl import _operator_acl as acl

    source = public_dir / "input"
    source.touch(mode=0o600)
    device = source.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode()
    if case == "device-mismatch":
        number += b"1"
    row = b"7 1 " + number + b" / / rw - ext4 device rw"
    records = row + b"\n" + row if case == "duplicate" else row
    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_identity_namespace", lambda: case != "user-map")
    monkeypatch.setattr(acl, "_linux_mounts", lambda: acl._parse_mounts(records))
    monkeypatch.setattr(
        acl, "_linux_mount", lambda _fd: b"8" if case == "missing-record" else b"7"
    )
    with source.open("rb") as stream, pytest.raises(ValueError):
        acl.access_checks()(stream.fileno(), False)


def _check_against_table(public_dir, monkeypatch, rows, mount_id=b"7"):
    """Run the Linux checker for a local file whose descriptor is on mount_id."""
    from hmcpctl import _operator_acl as acl

    source = public_dir / "input"
    source.touch(mode=0o600)
    device = source.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode()
    data = b"\n".join(row.replace(b"<dev>", number) for row in rows)
    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_identity_namespace", lambda: True)
    monkeypatch.setattr(acl, "_linux_mounts", lambda: acl._parse_mounts(data))
    monkeypatch.setattr(acl, "_linux_mount", lambda _fd: mount_id)
    with source.open("rb") as stream:
        return acl.access_checks()(stream.fileno(), False)


GOOD_ROW = b"7 1 <dev> / / rw - ext4 disk rw"


@pytest.mark.parametrize(
    "unrelated",
    [
        b"9 7 0:5 / /x rw - nsfs nsfs",
        b"9 7 0:5 / /x garbled - nsfs nsfs rw",
        b"9 7 0:5 / x rw - nsfs nsfs rw",
        b"9 7 0:5 / /x rw shared:1",
        b"9 7 0:5 / /x rw - nsfs nsfs rw\n9 7 0:5 / /y rw - nsfs nsfs rw",
    ],
)
def test_unrelated_malformed_mount_line_does_not_block_a_good_mount(
    public_dir, monkeypatch, unrelated
):
    rows = [GOOD_ROW, *unrelated.split(b"\n")]
    assert _check_against_table(public_dir, monkeypatch, rows) is False


@pytest.mark.parametrize(
    "rows",
    [
        [b"7 1 <dev> / / rw - ext4 disk"],
        [b"7 1 <dev> / / garbled - ext4 disk rw"],
        [b"7 1 <dev> / / rw, - ext4 disk rw"],
        [b"7 1 <dev> / / ro,rw - ext4 disk rw"],
        [GOOD_ROW, GOOD_ROW],
        [GOOD_ROW, b"7 1 <dev> / / rw - ext4 disk rw extra"],
    ],
    ids=[
        "malformed-line",
        "bad-options",
        "empty-option",
        "ro-and-rw",
        "duplicate-id",
        "later-malformed-duplicate",
    ],
)
def test_checked_mount_with_a_malformed_or_duplicated_record_refuses(
    public_dir, monkeypatch, rows
):
    with pytest.raises(ValueError, match="cannot interpret Linux mount metadata"):
        _check_against_table(public_dir, monkeypatch, rows)


def test_blank_line_is_an_unreadable_id_and_rejects_the_table(public_dir, monkeypatch):
    with pytest.raises(ValueError, match="cannot interpret Linux mount metadata"):
        _check_against_table(
            public_dir, monkeypatch, [GOOD_ROW, b"", GOOD_ROW.replace(b"7 ", b"8 ", 1)]
        )


@pytest.mark.parametrize("bad_id", [b"x7 1 <dev> / / rw - ext4 disk rw", b"-1 1 2"])
def test_unreadable_mount_id_field_rejects_the_whole_table(
    public_dir, monkeypatch, bad_id
):
    with pytest.raises(ValueError, match="cannot interpret Linux mount metadata"):
        _check_against_table(public_dir, monkeypatch, [GOOD_ROW, bad_id])


@pytest.mark.parametrize(
    ("kind", "options", "accepted"),
    [
        (b"btrfs", b"rw", True),
        (b"btrfs", b"rw,idmapped", False),
        (b"xfs", b"rw", False),
    ],
)
def test_only_btrfs_may_differ_in_device_from_mountinfo(
    public_dir, monkeypatch, kind, options, accepted
):
    from hmcpctl import _operator_acl as acl

    source = public_dir / "input"
    source.touch(mode=0o600)
    device = source.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode() + b"1"
    row = b"7 1 " + number + b" /root / " + options + b" - " + kind + b" disk rw"
    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_identity_namespace", lambda: True)
    monkeypatch.setattr(acl, "_linux_mounts", lambda: acl._parse_mounts(row))
    monkeypatch.setattr(acl, "_linux_mount", lambda _fd: b"7")
    with source.open("rb") as stream:
        check = acl.access_checks()
        if accepted:
            assert check(stream.fileno(), False) is False
        else:
            with pytest.raises(ValueError, match="local POSIX access controls"):
                check(stream.fileno(), False)


@pytest.mark.parametrize("separator", [b"\r", b"\v", b"\f"])
def test_linux_mount_path_preserves_bytes_other_than_ascii_space(separator):
    from hmcpctl import _operator_acl as acl

    row = b"7 1 1:2 / /operator" + separator + b"work rw - xfs disk rw\n"
    assert acl._parse_mounts(row)[b"7"] == (b"xfs", b"1:2", frozenset({b"rw"}))


def test_linux_mount_table_accepts_nsfs_namespace_root_beside_a_normal_row():
    from hmcpctl import _operator_acl as acl

    table = (
        b"7 1 1:2 / / rw - xfs disk rw\n"
        b"9 7 0:5 net:[<ns-id>] /run/docker/netns/x rw shared:1 - nsfs nsfs rw\n"
    )
    mounts = acl._parse_mounts(table)
    assert mounts[b"7"] == (b"xfs", b"1:2", frozenset({b"rw"}))
    assert mounts[b"9"] == (b"nsfs", b"0:5", frozenset({b"rw"}))


def test_operator_file_on_an_nsfs_mount_record_refuses(public_dir, monkeypatch):
    from hmcpctl import _operator_acl as acl

    source = public_dir / "input"
    source.touch(mode=0o600)
    device = source.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}".encode()
    row = b"7 1 " + number + b" net:[<ns-id>] /run/x rw - nsfs nsfs rw"
    monkeypatch.setattr(acl.sys, "platform", "linux")
    monkeypatch.setattr(acl, "_identity_namespace", lambda: True)
    monkeypatch.setattr(acl, "_linux_mounts", lambda: acl._parse_mounts(row))
    monkeypatch.setattr(acl, "_linux_mount", lambda _fd: b"7")
    with (
        source.open("rb") as stream,
        pytest.raises(ValueError, match="local POSIX access controls"),
    ):
        acl.access_checks()(stream.fileno(), False)


@pytest.mark.real_mounts
@pytest.mark.skipif(sys.platform != "linux", reason="reads the live Linux fdinfo")
def test_real_descriptor_reports_a_numeric_mount_id(tmp_path):
    from hmcpctl import _operator_acl as acl

    with (tmp_path / "input").open("wb") as stream:
        assert acl._linux_mount(stream.fileno()).isdigit()


@pytest.mark.real_mounts
@pytest.mark.skipif(
    sys.platform != "linux", reason="inspects the actual Linux root mount"
)
def test_actual_overlay_root_refuses_even_a_private_input_on_another_mount(tmp_path):
    from hmcpctl import _operator_acl as acl

    root = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        kind = acl._linux_mounts()[acl._linux_mount(root)][0]
    finally:
        os.close(root)
    if kind != b"overlay":
        pytest.skip("requires an overlay root")
    for parent in (tmp_path, Path("/dev/shm")):
        with tempfile.TemporaryDirectory(dir=parent) as directory:
            leaf = Path(directory) / "input"
            leaf.touch(mode=0o600)
            with pytest.raises(ValueError, match="local POSIX access controls"):
                read(leaf)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount table")
@pytest.mark.parametrize(
    "fixture_active",
    [
        pytest.param(True, id="with-fixture"),
        pytest.param(False, marks=pytest.mark.real_mounts, id="without-fixture"),
    ],
)
def test_hostile_mount_table_reaches_only_tests_that_opt_out(
    public_dir, hostile_mountinfo, fixture_active
):
    leaf = public_dir / "input"
    leaf.touch(mode=0o600)
    if fixture_active:
        assert read(leaf) == (b"", True)
    else:
        with pytest.raises(ValueError, match="local POSIX access controls"):
            read(leaf)


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        (
            "docker-host-nsfs.txt",
            {
                b"36": (b"btrfs", b"0:30", {b"rw", b"relatime"}),
                b"40": (b"nsfs", b"0:5", {b"rw"}),
                b"42": (b"nsfs", b"0:5", {b"rw"}),
            },
        ),
        (
            "btrfs-subvolumes.txt",
            {
                b"36": (b"btrfs", b"0:30", {b"rw", b"relatime"}),
                b"38": (b"btrfs", b"0:30", {b"rw", b"relatime"}),
                b"39": (b"ext4", b"0:31", {b"rw", b"relatime"}),
            },
        ),
        (
            "overlay-root.txt",
            {
                b"600": (b"overlay", b"0:90", {b"rw", b"relatime"}),
                b"603": (
                    b"sysfs",
                    b"0:93",
                    {b"ro", b"nosuid", b"nodev", b"noexec", b"relatime"},
                ),
                b"604": (b"btrfs", b"0:30", {b"rw", b"relatime"}),
            },
        ),
    ],
)
def test_real_host_shaped_mount_samples_parse(sample, expected):
    from hmcpctl import _operator_acl as acl

    data = (MOUNTINFO_SAMPLES / sample).read_bytes()
    mounts = acl._parse_mounts(data)
    assert len(mounts) == len(data.splitlines())
    for mount_id, (kind, device, options) in expected.items():
        assert mounts[mount_id] == (kind, device, frozenset(options))
