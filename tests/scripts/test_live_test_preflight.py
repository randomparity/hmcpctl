"""Contract tests for the live-run preflight.

Every case runs in `tmp_path` with `monkeypatch.chdir`, because both the
runner's `.env` reader and the credential bootstrap resolve relative to the
working directory.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

SCRIPTS_ROOT = Path(__file__).parents[2] / "scripts"
sys.path.insert(0, str(SCRIPTS_ROOT))
import live_test_preflight as preflight  # noqa: E402
from live_test import config as live_config  # noqa: E402
from live_test import runner  # noqa: E402
from live_test.arms import provision_boot  # noqa: E402

pytestmark = pytest.mark.usefixtures("isolated_live_profile_dir")


def _env_text(**overrides: str) -> str:
    """A complete, valid `.env`, derived from `LiveTestConfig`'s own defaults.

    `from_env_file` requires every mandatory key, so a hand-written fragment
    fails for the wrong reason. Building from `_CONFIG_FIELDS` also means a new
    setting cannot silently leave these tests testing a rejected file.
    """
    defaults = live_config.LiveTestConfig(
        system_name="sys-R1",
        lp3_name="guest-R1",
        scratch_name="scratch-R1",
        dry_run_lpar_name="dry-guest",
        dry_run_storage_name="dry-disk",
        vdisk_volume_group_name="labvg",
        protected_lpar_names=("keep-R1",),
        sriov_profile_name="labprofile",
        iso_path="/media/lab.iso",
        iso_media_name="lab.iso",
        iso_advertised_host="127.0.0.1",
    )
    values = {}
    for key, field in live_config.LiveTestConfig._CONFIG_FIELDS.items():
        value = getattr(defaults, field)
        values[key] = ",".join(value) if isinstance(value, tuple) else str(value)
    # Replacing, not appending: a second line for the same key is a duplicate,
    # which `from_env_file` rejects for a reason unrelated to the case at hand.
    values.update(overrides)
    return "".join(f"{key}={value}\n" for key, value in values.items())


_DEDICATED = {
    "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME": "sys-R1",
    "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX": "live-pcie-",
    "LIVE_TEST_DEDICATED_PCIE_DRC_INDEX": "21010020",
}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """An isolated working directory with no ambient HMC credentials.

    The environ is swapped for a copy rather than only cleared: the credential
    check reaches `runner._bootstrap_config`, which assigns into `os.environ`
    directly, and `monkeypatch` cannot take back a key it never recorded.
    """
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").touch(mode=0o600)
    for key in ("HMC_HOST", "HMC_USER", "HMC_PASSWORD", "HMC_SCHEMA_VERSION"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def test_the_generated_fixture_env_is_one_the_runner_accepts(workspace):
    """Guards every case below: a fixture the validator rejects proves nothing."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")

    config = live_config.LiveTestConfig.from_env_file()

    assert config.dedicated_pcie_system_name == "sys-R1"


def _credentials(monkeypatch, resolved: bool = True) -> None:
    """Stand in for the runner's bootstrap without reading a real profile."""

    def bootstrap(*, presence):
        presence.update(
            dict.fromkeys(("HMC_HOST", "HMC_USER", "HMC_PASSWORD"), resolved)
        )
        return resolved

    monkeypatch.setattr(runner, "_bootstrap_config", bootstrap)
    if resolved:
        for key in ("HMC_HOST", "HMC_USER", "HMC_PASSWORD"):
            monkeypatch.setenv(key, f"value-for-{key}")


# ---------------------------------------------------------------------------
# Preflight agrees with the runner's own verdict (Validation 3)
# ---------------------------------------------------------------------------


def test_a_valid_configuration_reports_the_runner_would_start(
    workspace, monkeypatch, capsys
):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--skip-hardware"]) == 0
    assert "the runner would start" in capsys.readouterr().out


@pytest.mark.parametrize(
    "env_text",
    [
        _env_text(LIVE_TEST_SYSTEM_NAME=""),
        _env_text(LIVE_TEST_NOT_A_REAL_KEY="x"),
        _env_text() + "LIVE_TEST_SYSTEM_NAME=second\n",
        _env_text(LIVE_TEST_ISO_HTTP_PORT="not-a-number"),
        _env_text(LIVE_TEST_PROVISION_DESIRED_VCPUS="0"),
        _env_text(LIVE_TEST_PROVISION_DESIRED_MEMORY_MIB="99999999"),
    ],
    ids=[
        "empty",
        "unknown-key",
        "duplicate",
        "not-an-int",
        "not-positive",
        "inconsistent",
    ],
)
def test_each_rejection_the_runner_makes_is_a_non_zero_exit(
    workspace, monkeypatch, capsys, env_text
):
    """Preflight's verdict is the delegated validator's, not a second opinion.

    The validator's own message is relayed verbatim rather than reworded, so
    the two cannot disagree about why a run will not start.
    """
    (workspace / ".env").write_text(env_text, encoding="utf-8")
    _credentials(monkeypatch)

    with pytest.raises(ValueError) as runner_error:
        live_config.LiveTestConfig.from_env_file()

    assert preflight.main(["--skip-hardware"]) == 1
    output = capsys.readouterr().out
    assert "configuration  FAIL" in output
    assert str(runner_error.value) in output


def test_a_configured_operator_fixture_passes_preflight(workspace, monkeypatch):
    """An operator fixture with real identifiers passes the additional preflight gate."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    live_config.LiveTestConfig.from_env_file()  # the runner accepts it

    assert preflight.main(["--skip-hardware"]) == 0


def test_an_absent_schema_version_is_reported_without_stopping_the_run(
    workspace, monkeypatch, capsys
):
    """#875. The variable is opt-in, so its absence is a report, not a FAIL row."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)
    for key in ("HMC_HOST", "HMC_USER", "HMC_PASSWORD"):
        monkeypatch.setenv(key, f"value-for-{key}")

    assert preflight.main(["--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "HMC_SCHEMA_VERSION=not set" in output
    assert "MISSING" not in output
    assert "the runner would start" in output


def test_a_dotenv_only_schema_version_is_reported_as_set(
    workspace, monkeypatch, capsys
):
    """#875: the shared credential loader also supplies an unexported schema version."""
    (workspace / ".env").write_text(
        _env_text(**_DEDICATED) + "HMC_SCHEMA_VERSION=V1_0\n", encoding="utf-8"
    )
    monkeypatch.setattr(live_config, "ENV_FILE", workspace / ".env")
    for key in ("HMC_HOST", "HMC_USER", "HMC_PASSWORD"):
        monkeypatch.setenv(key, f"value-for-{key}")

    assert preflight.main(["--skip-hardware"]) == 0

    assert "HMC_SCHEMA_VERSION=set" in capsys.readouterr().out


def test_unresolvable_credentials_are_a_non_zero_exit(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch, resolved=False)

    assert preflight.main(["--skip-hardware"]) == 1
    output = capsys.readouterr().out
    assert "credentials    FAIL" in output
    assert "HMC_PASSWORD=MISSING" in output


# ---------------------------------------------------------------------------
# No HMC_* value is printed (Validation 4)
# ---------------------------------------------------------------------------


def test_no_credential_value_reaches_either_output_stream(
    workspace, monkeypatch, capsys
):
    """The output is meant to be pasted into an issue when a run will not start."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_HOST", "SENTINEL-host-d4f2.internal")
    monkeypatch.setenv("HMC_USER", "SENTINEL-user-d4f2")
    monkeypatch.setenv("HMC_PASSWORD", "SENTINEL-pw-d4f2")
    # A sentinel here too, not `V1_0`: the schema-version row is the newest
    # thing on this output path (#875), and a plausible value gives the
    # assertion below nothing to catch it printing.
    monkeypatch.setenv("HMC_SCHEMA_VERSION", "SENTINEL-schema-d4f2")

    assert preflight.main(["--skip-hardware"]) == 0

    captured = capsys.readouterr()
    assert "SENTINEL" not in captured.out
    assert "SENTINEL" not in captured.err
    assert "HMC_PASSWORD=set" in captured.out


def test_the_bootstrap_s_own_chatter_is_not_relayed(workspace, monkeypatch, capsys):
    """`_bootstrap_config` announces the profile it loaded; that must not escape."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")

    def chatty_bootstrap(*, presence) -> bool:
        print("  Credentials loaded from profile SENTINEL-profile-d4f2")
        return True

    monkeypatch.setattr(runner, "_bootstrap_config", chatty_bootstrap)

    preflight.main(["--skip-hardware"])

    assert "SENTINEL" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The verdict names what a mutating arm will touch (Validation 5)
# ---------------------------------------------------------------------------


def test_the_dedicated_verdict_names_system_prefix_and_slot(
    workspace, monkeypatch, capsys
):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "sys-R1" in output
    assert "live-pcie-" in output
    assert "21010020" in output
    assert "RUNNABLE" in output


@pytest.mark.parametrize("system", ["sys-R1", "sys-example", ""])
def test_the_inventory_route_needs_only_its_system_and_changes_nothing(
    workspace, monkeypatch, capsys, system
):
    text = _env_text(LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME=system)
    (workspace / ".env").write_text(text, encoding="utf-8")
    _credentials(monkeypatch)
    # The common system name is still the template's; this route does not use it.
    fictional = {"system_name": "LIVE_TEST_SYSTEM_NAME"}
    if system == "sys-example":
        fictional["dedicated_pcie_system_name"] = "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME"
    monkeypatch.setattr(
        preflight.live_config.LiveTestConfig,
        "fictional_template_keys",
        lambda _self: fictional,
    )

    status = preflight.main(["--group", "dedicated-core", "--skip-hardware"])

    output = capsys.readouterr().out
    if not system:
        assert status == 0 and "SKIP" in output and "must be set" in output
        return
    if system == "sys-example":
        assert status == 1 and "replace fictional template values" in output
        assert "LIVE_TEST_SYSTEM_NAME" not in output
        return
    assert status == 0
    assert "nothing: read-only adapter inventory of managed system sys-R1" in output


def test_core_round2_verdict_names_only_release_changes(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)
    assert preflight.main(["--group", "round2-core", "--skip-hardware"]) == 0
    output = capsys.readouterr().out
    for target in (
        "sys-R1",
        "guest-R1",
        "scratch-R1",
        "VIOS",
        "power",
        "description",
        "restoration",
    ):
        assert target in output
    assert "hp14" not in output and "provision VLAN" not in output


def test_the_profiles_verdict_names_each_change_it_makes(
    workspace, monkeypatch, capsys
):
    """#627. The arm restores each change, but the operator approves the list first."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "profiles", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "msp (toggled, then restored)" in output
    assert "type-3 merge-restored" in output
    assert "profile re-applied" in output
    assert "skipped when ST0 reads sync_curr_profile as 1" in output


def test_the_profiles_verdict_states_when_sync_curr_profile_changes(
    workspace, monkeypatch, capsys
):
    """#1376. The sync round trip skips an activated partition or an invalid ST0 value."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "profiles", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "description (restored)" in output
    assert (
        "sync_curr_profile (restored; only when ST0 reads it as 0, 1 or 2 "
        "and the partition as Not Activated)" in output
    )
    assert "(each restored)" not in output


def test_the_users_verdict_discloses_the_scratch_user(workspace, monkeypatch, capsys):
    """#632. The arm creates an HMC-global user; the operator sees which first."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "users", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "one user hmcpctl-live-<8 hex> with the hmcviewer task role" in output
    assert "remote access disabled" in output
    assert "deleted by UUID" in output


def test_the_network_verdict_names_each_change_it_makes(workspace, monkeypatch, capsys):
    """#629. Every mutation the network arm makes, and that it touches no existing network."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "network", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "no existing network is changed" in output
    assert "only while Not Activated" in output
    assert "vSCSI and a vFC client adapter" in output
    assert "FC port's label (set," in output
    assert "a duplicate refused, renamed" in output
    assert "slot the partition's own vSCSI" in output
    assert "fcs9999" in output


_TARGET = {
    "LIVE_TEST_NETWORK_TARGET_JSON": "'"
    + json.dumps(
        {
            "hmc_uuid": "00000000-0000-4000-8000-000000000001",
            "system_name": "sys-R1",
            "system_uuid": "00000000-0000-4000-8000-000000000002",
            "partition_name": "guest-R1",
            "partition_uuid": "00000000-0000-4000-8000-000000000003",
            "switch_id": 7,
            "vlan_id": 3500,
        }
    )
    + "'"
}


def _count_target_reads(monkeypatch) -> list[None]:
    """Make every served client fail to connect, and count the attempts."""
    opened: list[None] = []

    def served_client():
        opened.append(None)
        raise OSError("no route to SENTINEL-host")

    monkeypatch.setattr(runner, "served_client", served_client)
    return opened


@pytest.mark.parametrize("approved", [True, False])
def test_the_network_verdict_names_the_approved_target(
    workspace, monkeypatch, capsys, approved
):
    """#2499. With a target, ST9 does not search the range the text names."""
    (workspace / ".env").write_text(_env_text(**(_TARGET if approved else {})))
    _credentials(monkeypatch)
    opened = _count_target_reads(monkeypatch)

    assert preflight.main(["--group", "network", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert ("approved VLAN 3500 of virtual switch 7" in output) is approved
    assert ("network target NOT checked" in output) is approved
    assert ("first unused VLAN" in output) is not approved
    assert "no existing network is changed" in output
    assert "the runner would start" in output and opened == []


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize(
    ("group", "runs_st2"),
    [("network", True), ("round2", True), ("all", True), (None, True), ("pcm", False)],
)
def test_a_set_target_is_checked_for_each_selection_that_runs_st2(
    workspace, monkeypatch, capsys, group, runs_st2, approved
):
    """#2499. An HMC that cannot be reached refuses the target, and only the target."""

    async def present(_system, _vlan):
        return "present"

    _stub_hardware(monkeypatch, present)
    (workspace / ".env").write_text(_env_text(**(_TARGET if approved else {})))
    _credentials(monkeypatch)
    opened = _count_target_reads(monkeypatch)
    checked = approved and runs_st2

    code = preflight.main(["--group", group] if group else [])

    assert (code, len(opened)) == ((2, 1) if checked else (0, 0))
    output = capsys.readouterr().out
    assert ("the HMC could not be read (OSError)" in output) is checked
    assert ("the runner would start" in output) is not checked
    assert ("network target" in output) is checked
    assert "SENTINEL" not in output


def test_the_network_core_verdict_names_only_the_ethernet_changes(
    workspace, monkeypatch, capsys
):
    """#2541. The approved network and one adapter, and nothing the full arm adds."""
    (workspace / ".env").write_text(_env_text(**_TARGET))
    _credentials(monkeypatch)
    opened = _count_target_reads(monkeypatch)

    assert preflight.main(["--group", "network-core", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "network-core RUNNABLE" in output
    changes = [line for line in output.splitlines() if "will mutate" in line]
    assert len(changes) == 4
    assert "sys-R1" in changes[0]
    assert "approved VLAN 3500 of virtual switch 7 (created, then deleted)" in output
    assert "no existing network is changed" in changes[1]
    assert "partition guest-R1, only while Not Activated: one client" in changes[2]
    assert changes[3].endswith(
        "no storage adapter, label, duplicate network or unknown adapter is tried"
    )
    assert "network target NOT checked" in output and opened == []


@pytest.mark.parametrize("skip", [True, False])
@pytest.mark.parametrize("name", [None, "LIVE_TEST_SYSTEM_NAME", "LIVE_TEST_LPAR_NAME"])
def test_network_core_needs_its_own_target(workspace, monkeypatch, capsys, name, skip):
    """#2541. Refused before the HMC is read, as the runner refuses it."""
    changed = {**_TARGET, name: "other-R2"} if name else {}
    (workspace / ".env").write_text(_env_text(**changed))
    _credentials(monkeypatch)
    opened = _count_target_reads(monkeypatch)

    async def forbidden(*_args):
        raise AssertionError("preflight read the HMC")

    monkeypatch.setattr(preflight, "_probe_environment", forbidden)
    arguments = ["--group", "network-core", *(["--skip-hardware"] if skip else [])]

    assert preflight.main(arguments) == 1

    output = capsys.readouterr().out
    assert "LIVE_TEST_NETWORK_TARGET_JSON" in output and opened == []
    assert "the runner would not start" in output


def test_preflight_of_every_arm_needs_no_network_target(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text())
    _credentials(monkeypatch)

    assert preflight.main(["--skip-hardware"]) == 0

    assert "  network-core SKIP     network-core needs the" in capsys.readouterr().out


def test_the_repository_verdict_names_each_change_it_makes(
    workspace, monkeypatch, capsys
):
    """#2527. It creates and deletes only its own repository."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "vmedia-repository", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "only when the VIOS has none" in " ".join(output.split())
    # #2560. Subtask 22 also acts on what a restored file names.
    assert "a medium of an earlier run, and its mapping" in " ".join(output.split())
    assert "a boot order only when" in " ".join(output.split())


def test_the_vmedia_media_change_verdict_names_each_change_it_makes(
    workspace, monkeypatch, capsys
):
    """#1284. The capture's raw writes, power cycle and possible manual residue."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "vmedia-media-change", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "two blank 1 GiB media hmcpctl_live_<8 hex>" in output
    assert "two raw ViosSCSIMapping POSTs" in output
    assert "chhwres -o r" in output
    assert "powered on and immediately off once" in output
    assert "a medium of an earlier run, and its mapping" in " ".join(output.split())


def test_the_storage_verdict_names_each_change_it_makes(workspace, monkeypatch, capsys):
    """#1348. One run-named volume at a time, mapped only while Not Activated."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "storage", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "one 1 GiB logical volume hpctl<8 hex> at a time" in output
    assert "only while Not Activated" in output
    assert "a delete while mapped expected refused" in output
    assert "attach-disk" in output
    assert "new virtual target device the HMC names (vtscsi<n>" in output
    assert "ST42 SKIPs" in output


def test_the_storage_routes_name_their_own_cycle(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    for group, attach in (("storage-core", False), ("storage-attach", True)):
        assert preflight.main(["--group", group, "--skip-hardware"]) == 0
        output = capsys.readouterr().out
        assert "created once" in output and "created twice" not in output
        assert ("attach-disk" in output) is attach
        assert ("a delete while mapped expected refused" in output) is not attach
        assert f"{group}: ST0, ST3 and ST40 only" in output
        assert "ST42" not in output


def test_the_pcm_verdict_discloses_the_system_wide_round_trip(
    workspace, monkeypatch, capsys
):
    """#634. PCM preferences are shared by every PCM consumer of the system."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "pcm", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "PCM collection preferences (system-wide)" in output
    assert "all five restored to the pre-run read" in output


def test_the_lpar_config_verdict_names_its_one_partition(
    workspace, monkeypatch, capsys
):
    """#1345. The arm's only mutation target is the partition it creates."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "lpar-config", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "one partition hmcpctl-live-lpar-<8 hex>" in output
    assert "activated to SMS" in output


def test_the_lpar_power_verdict_names_its_partition_and_volume(
    workspace, monkeypatch, capsys
):
    """#1346. Its targets are the run's own partition and one VIOS volume."""
    window = {"LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW": "true"}
    (workspace / ".env").write_text(_env_text(**_DEDICATED, **window))
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")

    assert preflight.main(["--group", "lpar-power", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "partition hmcpctl-live-pwr-<8 hex>-p" in output
    assert "volume lppwr<8 hex>" in output


def test_the_release_power_verdict_names_one_partition_and_no_vios_change(
    workspace, monkeypatch, capsys
):
    """#2484. Neither the volume group nor the dedicated settings gate it."""
    settings = _DEDICATED | {
        "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX": "example-lt-609-pcie",
        "LIVE_TEST_VDISK_VOLUME_GROUP_NAME": "example-lt-609-vg",
        "LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW": "false",
    }
    (workspace / ".env").write_text(_env_text(**settings), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")

    assert preflight.main(["--group", "lpar-power-core", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "one partition hmcpctl-live-pwr-<8 hex>" in output
    assert "no disk" in output and "lppwr" not in output


@pytest.mark.parametrize(
    ("iso", "protected", "expected"),
    [
        (True, "vios-A", r"RUNNABLE\b"),
        (False, "vios-A", r"SKIP\b.*LIVE_TEST_ISO_PATH"),
        (True, "lp-R3", r"SKIP\b.*LIVE_TEST_PROTECTED_LPAR_NAMES"),
    ],
)
@pytest.mark.parametrize("group", ["vmedia-core", "vmedia-boot"])
def test_the_iso_media_verdict_agrees_with_the_arm(
    workspace, monkeypatch, capsys, group, iso, protected, expected
):
    """#2526, #2527. The arm refuses the same settings before its first write."""
    settings = {
        "LIVE_TEST_ISO_PATH": "live.iso",
        "LIVE_TEST_LPAR_NAME": "lp-R3",
        "LIVE_TEST_PROTECTED_LPAR_NAMES": protected,
    }
    (workspace / ".env").write_text(_env_text(**settings), encoding="utf-8")
    if iso:
        (workspace / "live.iso").write_bytes(b"iso")
    _credentials(monkeypatch)

    assert preflight.main(["--group", group, "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert re.search(rf"^\s*{group}\s+{expected}", output, re.MULTILINE)
    if expected.startswith("RUNNABLE") and group == "vmedia-boot":
        assert "powered on and left powered off" in " ".join(output.split())
        assert "never created, resized or deleted" in output
    elif expected.startswith("RUNNABLE"):
        assert "one blank 1 GiB medium hmcpctl_live_<8 hex>" in output
        assert "never created, resized or deleted" in output
        assert "no power" in output and "boot test" not in output


@pytest.mark.parametrize(
    ("group", "window", "power", "reason"),
    [
        ("lpar-power-core", "true", "false", "HMC_AUTHORIZE_POWER_OPERATIONS"),
        ("lpar-power", "true", "false", "HMC_AUTHORIZE_POWER_OPERATIONS"),
        ("lpar-power", "false", "true", "LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW"),
    ],
)
def test_a_power_route_its_arm_would_skip_is_not_runnable(
    workspace, monkeypatch, capsys, group, window, power, reason
):
    settings = {"LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW": window}
    (workspace / ".env").write_text(_env_text(**settings), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", power)

    assert preflight.main(["--group", group, "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert re.search(rf"^\s*{group}\s+SKIP\b.*{reason}", output, re.MULTILINE)


def test_the_vios_backup_verdict_names_the_restore_and_its_cleanup(
    workspace, monkeypatch, capsys
):
    """#1349. The restart and the rmviosbk are what the operator approves."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_SSH_TIMEOUT", "2400")

    assert preflight.main(["--group", "vios-backup", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert "disk VTD removed" in output
    assert "restore with -r" in output
    assert "rmviosbk" in output


def test_the_vios_backup_verdict_refuses_the_default_ssh_timeout(
    workspace, monkeypatch, capsys
):
    """A 300 s timeout would cut the restore off while the VIOS restarts."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.delenv("HMC_SSH_TIMEOUT", raising=False)

    preflight.main(["--group", "vios-backup", "--skip-hardware"])

    output = capsys.readouterr().out
    assert "vios-backup SKIP     HMC_SSH_TIMEOUT must be at least 2400" in output


def test_a_pinned_slot_predicts_the_io_slots_scenario_will_skip(
    workspace, monkeypatch, capsys
):
    """#1000. `_DEDICATED` pins a DRC index, leaving no room for the scenario's
    two further slots — the same gate `pcie._io_slots_scenario` uses."""
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "io_slots scenario: SKIP" in output
    assert "LIVE_TEST_DEDICATED_PCIE_DRC_INDEX pins one slot" in output


def test_an_unpinned_slot_predicts_the_io_slots_scenario_will_mutate_two_spares(
    workspace, monkeypatch, capsys
):
    """#1000. With no DRC index pinned, the scenario takes two further spare
    slots (#985/PR #992), beyond the fixture's own auto-selected slot."""
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME="sys-R1",
            LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX="live-pcie-",
        ),
        encoding="utf-8",
    )
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "RUNNABLE" in output
    assert (
        f"io_slots scenario: two further spare slots {preflight.dedicated_pcie.AUTO_SELECTED_SLOT}"
        in (output)
    )


def test_an_unconfigured_dedicated_arm_is_predicted_skip_not_a_failure(
    workspace, monkeypatch, capsys
):
    """A missing arm setting stops that arm, not the run."""
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0
    assert "SKIP" in capsys.readouterr().out


def test_a_delimiter_in_an_arm_setting_is_predicted_skip(
    workspace, monkeypatch, capsys
):
    """The arm's own `_dedicated_config` rejects it, so the prediction must too."""
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME="sys-R1",
            LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX="live=bad",
        ),
        encoding="utf-8",
    )
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0
    assert "SKIP" in capsys.readouterr().out


def test_the_bare_cec_verdict_names_what_it_creates_and_powers(
    workspace, monkeypatch, capsys
):
    (workspace / ".env").write_text(
        _env_text(**_DEDICATED, LIVE_TEST_ACCEPT_PLATFORM_DUMP="true"), encoding="utf-8"
    )
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")

    assert preflight.main(["--group", "bare-cec", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "bare-cec   RUNNABLE" in output
    assert "live-pcie-* (created, activated to SMS" in output
    assert "21010020" in output
    assert "platform dump: taken" in output


@pytest.mark.parametrize(
    ("overrides", "authorized", "reason"),
    [
        ({}, "true", "_LPAR_PREFIX must both be set"),
        (_DEDICATED, "false", "HMC_AUTHORIZE_POWER_OPERATIONS must be true"),
        (
            {**_DEDICATED, "LIVE_TEST_ACCEPT_PLATFORM_DUMP": "maybe"},
            "true",
            "LIVE_TEST_ACCEPT_PLATFORM_DUMP must be true, false or unset",
        ),
    ],
)
def test_a_bare_cec_arm_the_arm_would_refuse_is_predicted_skip(
    workspace, monkeypatch, capsys, overrides, authorized, reason
):
    """Each refusal is the arm's own admission, so the prediction must match it."""
    (workspace / ".env").write_text(_env_text(**overrides), encoding="utf-8")
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", authorized)

    assert preflight.main(["--group", "bare-cec", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    assert "bare-cec   SKIP" in output
    assert reason in output


def test_every_arm_is_predicted_when_no_group_is_given(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--skip-hardware"]) == 0

    output = capsys.readouterr().out
    for group in runner.SUBTASK_GROUPS:
        if group != "all":
            assert group in output
    # "all" is every other group; predicting it too would double every row.
    assert "  all " not in output


def test_an_explicit_group_all_predicts_every_arm(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "all", "--skip-hardware"]) == 0

    output = capsys.readouterr().out
    for group in runner.SUBTASK_GROUPS:
        if group != "all":
            assert group in output
    assert "  all " not in output


# ---------------------------------------------------------------------------
# Hardware findings are advisory (failure model)
# ---------------------------------------------------------------------------


def test_an_unreachable_hmc_is_reported_without_changing_the_exit_status(
    workspace, monkeypatch, capsys
):
    async def unreachable(_config, _system):
        raise OSError("no route to host")

    monkeypatch.setattr(preflight, "require_admitted_environment", unreachable)
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated"]) == 0

    output = capsys.readouterr().out
    assert "not admitted or unreachable (OSError)" in output
    assert "the runner would start" in output


def test_an_admitted_system_is_reported_as_in_envelope(workspace, monkeypatch, capsys):
    async def admitted(_config, _system):
        return None

    monkeypatch.setattr(preflight, "require_admitted_environment", admitted)
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "dedicated"]) == 0
    assert "admitted (ADR 0053 envelope)" in capsys.readouterr().out


def test_skip_hardware_contacts_no_hmc(workspace, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("--skip-hardware must contact no HMC")

    monkeypatch.setattr(preflight, "require_admitted_environment", forbidden)
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--skip-hardware"]) == 0


def test_no_hmc_is_contacted_when_credentials_are_unresolved(workspace, monkeypatch):
    """There is nothing to connect with, so probing would only produce noise."""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("probed without credentials")

    monkeypatch.setattr(preflight, "require_admitted_environment", forbidden)
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch, resolved=False)

    assert preflight.main(["--group", "dedicated"]) == 1


# ---------------------------------------------------------------------------
# The provision VLAN is a hardware fact: reported, never gated (#970)
# ---------------------------------------------------------------------------


async def _none() -> None:
    return None


def _stub_hardware(monkeypatch, vlan_probe) -> list[tuple[str, int]]:
    """Admit every system and route the VLAN probe through `vlan_probe`."""
    probed: list[tuple[str, int]] = []

    async def admitted(_config, _system):
        return None

    async def probe(system_name, vlan_id):
        probed.append((system_name, vlan_id))
        return await vlan_probe(system_name, vlan_id)

    monkeypatch.setattr(preflight, "require_admitted_environment", admitted)
    monkeypatch.setattr(preflight, "_probe_provision_vlan", probe)
    return probed


@pytest.mark.parametrize(
    "group", [["--group", "round2"], []], ids=["round2", "every-arm"]
)
def test_the_provision_vlan_is_reported_under_round2(
    workspace, monkeypatch, capsys, group
):
    async def present(_system, vlan_id):
        return f"{vlan_id} has a virtual network"

    probed = _stub_hardware(monkeypatch, present)
    (workspace / ".env").write_text(
        _env_text(**_DEDICATED, LIVE_TEST_PROVISION_VLAN_ID="42"), encoding="utf-8"
    )
    _credentials(monkeypatch)

    assert preflight.main(group) == 0

    output = capsys.readouterr().out
    assert probed == [("sys-R1", 42)]
    round2 = output.index("  round2 ")
    assert output.index("    provision VLAN: 42 has a virtual network") > round2


def test_a_vlan_with_no_virtual_network_does_not_change_the_exit_status(
    workspace, monkeypatch, capsys
):
    """ST13/ST14 will fail, but preflight predicts; hardware findings stay advisory."""

    async def check(_hmc, _system_uuid, vlan_id):
        raise ValueError(f"No VirtualNetwork with VLAN ID {vlan_id} found")

    class FakeClient:
        def __init__(self, _config):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

    async def resolve(_hmc, _system):
        return "system-uuid"

    monkeypatch.setattr(preflight, "require_admitted_environment", lambda *_: _none())
    monkeypatch.setattr(preflight, "HMCClient", FakeClient)
    monkeypatch.setattr(preflight, "HMCConfig", lambda: object())
    monkeypatch.setattr(preflight, "resolve_system_uuid", resolve)
    monkeypatch.setattr(preflight, "check_vlan_exists", check)
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "round2"]) == 0

    output = capsys.readouterr().out
    assert "provision VLAN: no virtual network on VLAN 1" in output
    assert "LIVE_TEST_PROVISION_VLAN_ID" in output
    assert "the runner would start" in output


def test_an_unreachable_hmc_reports_the_provision_vlan_as_unknown(
    workspace, monkeypatch, capsys
):
    class Unreachable:
        def __init__(self, _config):
            pass

        async def __aenter__(self):
            raise OSError("no route to host")

        async def __aexit__(self, *_exc):
            return None

    monkeypatch.setattr(preflight, "require_admitted_environment", lambda *_: _none())
    monkeypatch.setattr(preflight, "HMCClient", Unreachable)
    monkeypatch.setattr(preflight, "HMCConfig", lambda: object())
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(["--group", "round2"]) == 0
    assert "provision VLAN: unknown (OSError)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [["--skip-hardware"], ["--group", "dedicated"], ["--group", "round2-core"]],
    ids=["skip-hardware", "other-arm", "round2-core"],
)
def test_the_provision_vlan_is_not_probed_without_round2_hardware(
    workspace, monkeypatch, argv
):
    async def forbidden(*_args):
        raise AssertionError("probed the provision VLAN")

    probed = _stub_hardware(monkeypatch, forbidden)
    (workspace / ".env").write_text(_env_text(**_DEDICATED), encoding="utf-8")
    _credentials(monkeypatch)

    assert preflight.main(argv) == 0
    assert probed == []


def test_detach_probe_preflight_discloses_only_bounded_scope(
    workspace, monkeypatch, capsys
):
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)
    assert (
        preflight.main(["--group", "lpar-power", "--detach-probe", "--skip-hardware"])
        == 0
    )
    output = capsys.readouterr().out
    assert "one ST41-prefix scratch partition" in output
    assert "one 1024 MiB" in output
    assert "one remaining fresh attach/detach cycle" in output
    assert "two previous attach attempts consumed, three total ceiling" in output
    assert "attach while Not Activated" in output and "then detach" in output
    assert "manual recovery" in output
    assert "provision" not in output and "PCIe" not in output


@pytest.mark.parametrize(
    "argv", [["--detach-probe"], ["--group", "storage", "--detach-probe"]]
)
def test_detach_probe_preflight_refuses_wrong_group_before_configuration(
    monkeypatch, argv
):
    def forbidden():
        raise AssertionError("configuration accessed for invalid selection")

    monkeypatch.setattr(preflight, "_check_configuration", forbidden)
    with pytest.raises(SystemExit):
        preflight.main(argv)


@pytest.mark.parametrize(
    "pv,group", [("hdisk9", "hpvg1234abcd"), ("", "hpvg1234abcd"), ("hdisk9", "rootvg")]
)
def test_st42_preflight_discloses_exact_optin_or_skip(pv, group):
    from dataclasses import replace

    config = replace(
        live_config.LiveTestConfig(), scratch_pv_name=pv, scratch_vg_name=group
    )
    verdict = preflight._storage_verdict("storage", config)
    text = str(verdict)
    if pv and group == "hpvg1234abcd":
        assert "ST42 creates scratch group hpvg1234abcd" in text
        assert "explicit physical volume hdisk9" in text
        assert "reducevg" in text
    else:
        assert "ST42 SKIPs" in text


def test_lpar_config_discloses_configured_dedicated_slot():
    config = live_config.LiveTestConfig(
        system_name="sys-A",
        dedicated_pcie_system_name="sys-A",
        dedicated_pcie_lpar_prefix="scratch-",
        dedicated_pcie_drc_index="21010020",
    )
    verdict = preflight._lpar_config_verdict(config)
    assert any("21010020" in target for target in verdict.mutates)


def test_system_profiles_preflight(monkeypatch, capsys):
    import json
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from live_test.arms import system_profiles

    config = live_config.LiveTestConfig(
        system_name="sys-R1",
        system_profile_members_json=json.dumps(
            [
                {"partition": "a", "profile": "base"},
                {"partition": "b", "profile": "base"},
            ]
        ),
        system_profile_writer_window=True,
    )
    monkeypatch.setattr(preflight, "_check_configuration", lambda _group: (config, ""))
    monkeypatch.setattr(preflight, "_check_credentials", lambda: (True, {}))
    probe = AsyncMock(return_value={})
    monkeypatch.setattr(system_profiles, "preflight", probe)
    assert preflight.main(["--group", "system-profiles"]) == 0
    probe.assert_awaited_once()
    probe.side_effect = ValueError("drift")
    assert preflight.main(["--group", "system-profiles"]) == 2

    capsys.readouterr()
    probe.reset_mock()
    config = replace(config, system_name=live_config.LiveTestConfig.system_name)
    assert preflight.main(["--group", "system-profiles"]) == 1
    assert "LIVE_TEST_SYSTEM_NAME" in capsys.readouterr().out
    probe.assert_not_awaited()


def test_settings_group_preflight_routes_only_registered_arm(workspace, monkeypatch):
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)
    assert preflight.main(["--group", "lpar-settings", "--skip-hardware"]) == 0
    assert runner.SUBTASK_GROUPS["lpar-settings"] == [47]
    assert 47 not in runner.SUBTASK_GROUPS["all"]


def test_memory_group_preflight_declares_bounded_owned_setup(workspace, monkeypatch):
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)
    assert preflight.main(["--group", "lpar-memory-quantities", "--skip-hardware"]) == 0


def test_linux_roles_preflight_discloses_both_finite_variants(
    workspace, monkeypatch, capsys
):
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)
    assert preflight.main(["--group", "lpar-linux-roles", "--skip-hardware"]) == 0
    output = " ".join(capsys.readouterr().out.split())
    for disclosure in (
        "native is_controller=1 required for management selection",
        "management-only creation omits KVM and POWER10",
        "two management updates",
        "three updates",
        "same-record POWER10",
        "no catalog promotion",
        "mandatory recovery",
    ):
        assert disclosure in output


def test_processor_quantities_preflight(workspace, monkeypatch, capsys):
    (workspace / ".env").write_text(_env_text(), encoding="utf-8")
    _credentials(monkeypatch)
    assert (
        preflight.main(["--group", "lpar-processor-quantities", "--skip-hardware"]) == 0
    )
    assert runner.SUBTASK_GROUPS["lpar-processor-quantities"] == [56]
    assert 56 not in runner.SUBTASK_GROUPS["all"]
    output = capsys.readouterr().out
    assert "remove0.10 entitlement, zero delta, over-maximum refusal" in output
    assert "positive add/set unrun" in output
    assert "explicit set0.50" not in output
    assert "matching-token deletion and recovery" in output


@pytest.mark.parametrize("fault", ["hpt", "ppt", "token", "grant"])
def test_creation_memory_layout_preflight_is_unarmed_by_default(fault):
    from dataclasses import replace

    config = live_config.LiveTestConfig(
        creation_memory_layout_hpt_ratio="1:128",
        creation_memory_layout_ppt_ratio="1:256",
        creation_memory_layout_fresh_vios_delete_authorized=True,
    )
    change = {
        "hpt": {"creation_memory_layout_hpt_ratio": ""},
        "ppt": {"creation_memory_layout_ppt_ratio": ""},
        "token": {"creation_memory_layout_hpt_ratio": "bad token"},
        "grant": {"creation_memory_layout_fresh_vios_delete_authorized": False},
    }[fault]
    verdict = preflight.arm_verdicts(
        replace(config, **change), "creation-memory-layout"
    )[0]
    assert not verdict.runnable and not verdict.mutates


def test_creation_memory_layout_exact_effects_without_hardware_role_prerequisite():
    config = live_config.LiveTestConfig(
        creation_memory_layout_hpt_ratio="1:128",
        creation_memory_layout_ppt_ratio="1:256",
        creation_memory_layout_fresh_vios_delete_authorized=True,
    )
    verdict = preflight.arm_verdicts(config, "creation-memory-layout")[0]
    assert verdict.runnable
    effects = " ".join(verdict.mutates)
    assert all(
        term in effects
        for term in (
            "two",
            "0/0/0",
            "Decimal 0",
            "1:128",
            "1:256",
            "UUID",
            "2 GiB",
            "read-only recovery",
        )
    )
    assert "KvmOnPowerVM=true" not in effects


def test_sharing_preflight_names_scope():
    verdicts = preflight.arm_verdicts(live_config.LiveTestConfig(), GROUP_SHARING)
    assert len(verdicts) == 1
    text = str(verdicts[0])
    for literal in (
        "two sequential",
        "hmcpctl-live-lpar-",
        "2048",
        "1024",
        "4096",
        "0.5",
        "1 CPU",
        "12",
        "8 positive",
        "4 refusal",
        "no profile apply",
        "no activation",
    ):
        assert literal in text
    assert "processor-sharing-weight" in text


GROUP_SHARING = "processor-sharing-weight"


def test_serial_procedure_exact_preflight_dispatch(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import lpar_serial_adapter

    dispatch = Mock(return_value=2)
    monkeypatch.setattr(lpar_serial_adapter, "main", dispatch)
    assert (
        preflight.main(
            [
                "--group",
                "lpar-serial-adapter",
                "--packet",
                "p",
                "--packet-sha256",
                "s",
                "--output",
                "f",
            ]
        )
        == 2
    )
    dispatch.assert_called_once_with(
        [
            "preflight",
            "--packet",
            "p",
            "--packet-sha256",
            "s",
            "--output",
            "f",
        ]
    )


@pytest.mark.parametrize("missing", ["--packet", "--packet-sha256", "--output"])
def test_serial_preflight_requires_complete_exact_inputs(monkeypatch, missing):
    from unittest.mock import Mock

    from live_test.arms import lpar_serial_adapter

    dispatch = Mock()
    monkeypatch.setattr(lpar_serial_adapter, "main", dispatch)
    args = [
        "--group",
        "lpar-serial-adapter",
        "--packet",
        "p",
        "--packet-sha256",
        "s",
        "--output",
        "f",
    ]
    position = args.index(missing)
    del args[position : position + 2]
    with pytest.raises(SystemExit) as result:
        preflight.main(args)
    assert result.value.code == 2
    dispatch.assert_not_called()


@pytest.mark.parametrize(
    "source,expected", [("source-R1", "RUNNABLE"), ("example-source", "SKIP")]
)
def test_processor_move_preflight_uses_named_fixture_admission(
    workspace, monkeypatch, capsys, source, expected
):
    (workspace / ".env").write_text(
        _env_text(LIVE_TEST_LPAR_NAME=source, LIVE_TEST_SCRATCH_LPAR_NAME="target-R2"),
        encoding="utf-8",
    )
    _credentials(monkeypatch)
    assert preflight.main(["--group", "lpar-processor-move", "--skip-hardware"]) == 0
    output = capsys.readouterr().out
    assert "lpar-processor-move" in output and expected in output
    assert runner.SUBTASK_GROUPS["lpar-processor-move"] == [61]
    assert 61 not in runner.SUBTASK_GROUPS["all"]


def test_vios_source_preflight_exact_route(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import vios_ame_source

    route = Mock(return_value=2)
    monkeypatch.setattr(vios_ame_source, "main", route)
    assert (
        preflight.main(
            [
                "--group",
                "vios-ame-source",
                "--packet",
                "p.json",
                "--packet-sha256",
                "a" * 64,
                "--output",
                "private",
            ]
        )
        == 2
    )
    route.assert_called_once_with(
        [
            "preflight",
            "--packet",
            "p.json",
            "--packet-sha256",
            "a" * 64,
            "--output",
            "private",
        ]
    )


@pytest.mark.parametrize("extra", [[], ["--skip-hardware"], ["--detach-probe"]])
def test_vios_source_preflight_refuses_incomplete_or_bypass(monkeypatch, extra):
    from unittest.mock import Mock

    from live_test.arms import vios_ame_source

    route = Mock()
    monkeypatch.setattr(vios_ame_source, "main", route)
    args = ["--group", "vios-ame-source"]
    if extra:
        args += ["--packet", "p", "--packet-sha256", "a" * 64, "--output", "o"]
    with pytest.raises(SystemExit) as caught:
        preflight.main(args + extra)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("missing", ["--packet", "--packet-sha256", "--output"])
def test_vios_source_preflight_requires_each_binding(monkeypatch, missing):
    from unittest.mock import Mock

    from live_test.arms import vios_ame_source

    route = Mock()
    monkeypatch.setattr(vios_ame_source, "main", route)
    bindings = {"--packet": "p", "--packet-sha256": "a" * 64, "--output": "o"}
    args = ["--group", "vios-ame-source"]
    for flag, value in bindings.items():
        if flag != missing:
            args.extend([flag, value])
    with pytest.raises(SystemExit) as caught:
        preflight.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize(
    "flag",
    [
        "--grant-packet-sha256",
        "--exclusive-writer-window",
        "--fresh-vios-delete-approved",
    ],
)
def test_vios_source_preflight_rejects_effect_assertions(monkeypatch, flag):
    from unittest.mock import Mock

    from live_test.arms import vios_ame_source

    route = Mock()
    monkeypatch.setattr(vios_ame_source, "main", route)
    args = [
        "--group",
        "vios-ame-source",
        "--packet",
        "p",
        "--packet-sha256",
        "a" * 64,
        "--output",
        "o",
        flag,
    ]
    if flag == "--grant-packet-sha256":
        args.append("a" * 64)
    with pytest.raises(SystemExit) as caught:
        preflight.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


def test_statistics_preflight_requires_existing_fixture(monkeypatch, capsys):
    config = live_config.LiveTestConfig(
        system_name="sys-R1", lp3_name="guest-R1", protected_lpar_names=("keep-R1",)
    )
    monkeypatch.setattr(preflight, "_check_configuration", lambda _group: (config, ""))
    monkeypatch.setattr(preflight, "_check_credentials", lambda: (True, {}))
    assert preflight.main(["--group", "lpar-memory-statistics", "--skip-hardware"]) == 0
    output = capsys.readouterr().out
    assert "no creation or activation" in output
    assert "reset verification unavailable" in output
    verdict = preflight._memory_statistics_verdict(
        live_config.LiveTestConfig(lp3_name="")
    )
    assert not verdict.runnable


def test_vios_boot_source_preflight_exact_route(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import vios_boot_source

    route = Mock(return_value=2)
    monkeypatch.setattr(vios_boot_source, "main", route)
    assert (
        preflight.main(
            [
                "--group",
                "vios-boot-source",
                "--packet",
                "p.json",
                "--packet-sha256",
                "a" * 64,
                "--output",
                "private",
            ]
        )
        == 2
    )
    route.assert_called_once_with(
        [
            "preflight",
            "--packet",
            "p.json",
            "--packet-sha256",
            "a" * 64,
            "--output",
            "private",
        ]
    )


@pytest.mark.parametrize("extra", [[], ["--skip-hardware"], ["--detach-probe"]])
def test_vios_boot_source_preflight_refuses_incomplete_or_bypass(monkeypatch, extra):
    from unittest.mock import Mock

    from live_test.arms import vios_boot_source

    route = Mock()
    monkeypatch.setattr(vios_boot_source, "main", route)
    args = ["--group", "vios-boot-source"]
    if extra:
        args += ["--packet", "p", "--packet-sha256", "a" * 64, "--output", "o"]
    with pytest.raises(SystemExit) as caught:
        preflight.main(args + extra)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("missing", ["--packet", "--packet-sha256", "--output"])
def test_vios_boot_source_preflight_requires_each_binding(monkeypatch, missing):
    from unittest.mock import Mock

    from live_test.arms import vios_boot_source

    route = Mock()
    monkeypatch.setattr(vios_boot_source, "main", route)
    bindings = {"--packet": "p", "--packet-sha256": "a" * 64, "--output": "o"}
    args = ["--group", "vios-boot-source"]
    for flag, value in bindings.items():
        if flag != missing:
            args.extend([flag, value])
    with pytest.raises(SystemExit) as caught:
        preflight.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize(
    "flag",
    [
        "--grant-packet-sha256",
        "--exclusive-writer-window",
        "--fresh-vios-delete-approved",
    ],
)
def test_vios_boot_source_preflight_rejects_effect_assertions(monkeypatch, flag):
    from unittest.mock import Mock

    from live_test.arms import vios_boot_source

    route = Mock()
    monkeypatch.setattr(vios_boot_source, "main", route)
    args = [
        "--group",
        "vios-boot-source",
        "--packet",
        "p",
        "--packet-sha256",
        "a" * 64,
        "--output",
        "o",
        flag,
    ]
    if flag == "--grant-packet-sha256":
        args.append("a" * 64)
    with pytest.raises(SystemExit) as caught:
        preflight.main(args)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "shared-lpar",
        "redundant-lpar",
        "ame-zero-vios",
        "ame-positive-vios",
        "controller-shared-lpar",
    ],
)
def test_c07_preflight_reports_one_case_current_grant_and_exact_cap(case):
    config = live_config.LiveTestConfig(
        creation_memory_case=case,
        creation_memory_primary_vios_name="paging-a" if "lpar" in case else "",
        creation_memory_secondary_vios_name="paging-b"
        if case == "redundant-lpar"
        else "",
        creation_memory_fresh_delete_authorized=True,
    )
    verdict = preflight.arm_verdicts(config, "creation-memory")[0]
    assert verdict.runnable
    effects = " ".join(verdict.mutates)
    for phrase in (
        case,
        "max1 create/1 LPAR stamp",
        "zero VIOS stamps",
        "1 exact fresh UUID delete",
        "current",
        "mandatory read-only recovery",
        "no runtime proof",
    ):
        assert phrase in effects


def test_c07_preflight_unarmed_without_current_permission():
    assert not preflight.arm_verdicts(live_config.LiveTestConfig(), "creation-memory")[
        0
    ].runnable


def test_boot_start_exact_named_preflight_route(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import lpar_boot_start

    route = Mock(return_value=2)
    monkeypatch.setattr(lpar_boot_start, "main", route)
    assert (
        preflight.main(
            [
                "--group",
                "lpar-boot-start",
                "--packet",
                "p",
                "--packet-sha256",
                "s",
                "--output",
                "f",
            ]
        )
        == 2
    )
    route.assert_called_once_with(
        ["preflight", "--packet", "p", "--packet-sha256", "s", "--output", "f"]
    )


@pytest.mark.parametrize("extra", [["--skip-hardware"], ["--detach-probe"]])
def test_boot_start_preflight_cannot_bypass_read_only_admission(monkeypatch, extra):
    from unittest.mock import Mock

    from live_test.arms import lpar_boot_start

    route = Mock()
    monkeypatch.setattr(lpar_boot_start, "main", route)
    with pytest.raises(SystemExit):
        preflight.main(
            [
                "--group",
                "lpar-boot-start",
                "--packet",
                "p",
                "--packet-sha256",
                "s",
                "--output",
                "f",
                *extra,
            ]
        )
    route.assert_not_called()


def test_paging_preflight_requires_expected_provider_and_window(monkeypatch, capsys):
    config = live_config.LiveTestConfig(
        system_name="sys-R1",
        lp3_name="guest-R1",
        protected_lpar_names=("keep-R1",),
        paging_expected_current_vios="paging-R1",
        paging_writer_window=True,
    )
    monkeypatch.setattr(preflight, "_check_configuration", lambda _group: (config, ""))
    monkeypatch.setattr(preflight, "_check_credentials", lambda: (True, {}))
    assert preflight.main(["--group", "lpar-paging-switchover", "--skip-hardware"]) == 0
    assert "separate restoration authorization" in capsys.readouterr().out
    assert not preflight._paging_switchover_verdict(
        live_config.LiveTestConfig(lp3_name="guest-R1")
    ).runnable


def test_paging_optional_settings_parse_strictly(workspace):
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_PAGING_EXPECTED_CURRENT_VIOS="paging-R1",
            LIVE_TEST_PAGING_WRITER_WINDOW="true",
        )
    )
    config = live_config.LiveTestConfig.from_env_file()
    assert (
        config.paging_writer_window is True
        and config.paging_expected_current_vios == "paging-R1"
    )
    (workspace / ".env").write_text(_env_text(LIVE_TEST_PAGING_WRITER_WINDOW="1"))
    with pytest.raises(ValueError):
        live_config.LiveTestConfig.from_env_file()


@pytest.mark.parametrize(
    "groups",
    [
        ["--group", "lpar-boot-start", "--group=lpar-paging-switchover"],
        ["--group=lpar-paging-switchover", "--group", "lpar-boot-start"],
    ],
)
def test_simultaneous_st66_st68_preflight_refuses_before_credentials(
    monkeypatch, groups
):
    def forbidden():
        pytest.fail("ambiguous phases reached configuration or credentials")

    monkeypatch.setattr(preflight, "_check_configuration", forbidden)
    monkeypatch.setattr(preflight, "_check_credentials", forbidden)
    with pytest.raises(SystemExit) as error:
        preflight.main(groups)
    assert error.value.code == 2


def test_vnic_creation_policy_preflight_route(monkeypatch):
    from unittest.mock import Mock

    from live_test.arms import vnic_creation_policy

    route = Mock(return_value=2)
    monkeypatch.setattr(vnic_creation_policy, "main", route)
    args = ["--packet", "p.json", "--packet-sha256", "a" * 64, "--output", "private"]
    assert preflight.main(["--group", "vnic-creation-policy", *args]) == 2
    route.assert_called_once_with(["preflight", *args])


@pytest.mark.parametrize("extra", [[], ["--skip-hardware"], ["--detach-probe"]])
def test_vnic_creation_preflight_refuses_bypass(monkeypatch, extra):
    from unittest.mock import Mock

    from live_test.arms import vnic_creation_policy

    route = Mock()
    monkeypatch.setattr(vnic_creation_policy, "main", route)
    args = ["--group", "vnic-creation-policy"]
    if extra:
        args += ["--packet", "p", "--packet-sha256", "a" * 64, "--output", "o"]
    with pytest.raises(SystemExit) as caught:
        preflight.main(args + extra)
    assert caught.value.code == 2
    route.assert_not_called()


@pytest.mark.parametrize("group", provision_boot.NATIVE_GROUPS)
def test_a_native_boot_arm_names_its_medium_window_and_partition(
    tmp_path, monkeypatch, capsys, group
):
    import json

    distro, release = provision_boot.NATIVE_GROUPS[group]
    iso = tmp_path / "launcher.iso"
    iso.write_bytes(b"launcher")
    result = tmp_path / "result.json"
    described = provision_boot._describe(iso)
    result.write_text(
        json.dumps(
            {
                "format": "iso-chain-media-v1",
                "distribution": distro,
                "release": release,
                "architecture": "ppc64le",
                "mac": "02:00:00:00:00:a1",
                "network": {"address": "192.0.2.20/24"},
                **described,
            }
        ),
        encoding="utf-8",
    )
    config = live_config.LiveTestConfig(
        system_name="sys-A",
        native_boot_mac="02:00:00:00:00:a1",
        **{
            f"native_{distro}_iso_path": str(iso),
            f"native_{distro}_media_result": str(result),
        },
    )

    verdict = preflight._ARM_VERDICTS[group](config)
    other = next(key for key in provision_boot.NATIVE_GROUPS if key != group)
    refused = preflight._ARM_VERDICTS[other](config)

    assert verdict.runnable
    text = " ".join(verdict.mutates)
    assert str(iso) in text and f"{distro} {release}" in text and "900 s" in text
    assert not refused.runnable
    assert (
        f"LIVE_TEST_NATIVE_{provision_boot.NATIVE_GROUPS[other][0].upper()}_ISO_PATH"
        in refused.reason
    )

    monkeypatch.setattr(preflight, "_check_configuration", lambda group: (config, ""))
    monkeypatch.setattr(preflight, "_check_credentials", lambda: (True, {}))
    assert preflight.main(["--group", verdict.group, "--skip-hardware"]) == 1
    keys = set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out))
    assert keys == {
        "LIVE_TEST_LPAR_NAME",
        "LIVE_TEST_VDISK_VOLUME_GROUP_NAME",
        "LIVE_TEST_ISO_ADVERTISED_HOST",
    }


def test_the_logical_workflow_verdict_names_what_it_creates_and_deletes(monkeypatch):
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")
    config = live_config.LiveTestConfig(
        system_name="sys-A",
        vdisk_volume_group_name="datavg",
        provision_vlan_id=7,
        partition_profile_writer_window=True,
    )

    verdict = preflight._ARM_VERDICTS["logical-workflow"](config)

    assert verdict.runnable
    text = " ".join(verdict.mutates)
    assert "hmcpctl-live-pwr-<8 hex>-p" in text and "VLAN 7" in text
    assert "3072 MiB" in text and "decommissioned" in text and "datavg" in text


@pytest.mark.parametrize(
    ("window", "power", "missing"),
    [
        (False, "true", "LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW"),
        (True, "false", "HMC_AUTHORIZE_POWER_OPERATIONS"),
    ],
)
def test_the_logical_workflow_verdict_refuses_without_its_settings(
    monkeypatch, window, power, missing
):
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", power)
    config = live_config.LiveTestConfig(
        system_name="sys-A", partition_profile_writer_window=window
    )

    verdict = preflight._ARM_VERDICTS["logical-workflow"](config)

    assert not verdict.runnable
    assert missing in verdict.reason


@pytest.mark.parametrize(
    ("pv", "group", "runnable"),
    [
        ("hdisk9", "hpvg1234abcd", True),
        ("", "hpvg1234abcd", False),
        ("hdisk9", "rootvg", False),
    ],
)
def test_vg_if_match_names_its_pv_and_group_or_refuses(pv, group, runnable):
    config = live_config.LiveTestConfig(
        system_name="sys-A", scratch_pv_name=pv, scratch_vg_name=group
    )

    verdict = preflight._ARM_VERDICTS["vg-if-match"](config)

    assert verdict.runnable is runnable
    if runnable:
        text = " ".join(verdict.mutates)
        assert "hdisk9" in text and "hpvg1234abcd" in text and "If-Match" in text


@pytest.mark.parametrize("target", [0, 11])
def test_vdisk_resize_names_the_disk_and_any_permanent_repository_growth(target):
    config = live_config.LiveTestConfig(
        system_name="sys-A", repository_resize_gib=target
    )

    verdict = preflight._ARM_VERDICTS["vdisk-resize"](config)

    text = " ".join(verdict.mutates)
    assert verdict.runnable and "hpctl<8 hex>" in text
    if target:
        assert "PERMANENTLY to 11 GiB" in text
    else:
        assert "repository is not touched" in text


def test_output_refusal_names_eligible_packet_routes(capsys):
    with pytest.raises(SystemExit) as exit_info:
        preflight.main(["--group", "lpar-settings", "--output", "report.json"])

    assert exit_info.value.code == 2
    diagnostic = capsys.readouterr().err.split("error: ")[-1]
    assert "system-profile-activation-source" in diagnostic
    assert "vios-ame-source" in diagnostic
    assert "system-profile-source" not in diagnostic


@pytest.mark.parametrize(
    "group",
    [
        None,
        "all",
        "vmedia-boot",
        "provision-boot",
        "native-ubuntu-boot-started",
        "native-rocky-boot-started",
    ],
)
def test_iso_bind_refusal_precedes_hardware(workspace, monkeypatch, capsys, group):
    (workspace / ".env").write_text(_env_text(LIVE_TEST_ISO_BIND_HOST="0.0.0.0"))
    _credentials(monkeypatch)
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_a: pytest.fail("probed hardware")
    )
    assert preflight.main(["--group", group] if group else []) == 1
    assert "LIVE_TEST_ISO_BIND_HOST" in capsys.readouterr().out


@pytest.mark.parametrize("bind_line", ["", "LIVE_TEST_ISO_BIND_HOST=\n"])
def test_iso_bind_operator_file_requires_a_value(
    workspace, monkeypatch, capsys, bind_line
):
    lines = _env_text().splitlines(keepends=True)
    (workspace / ".env").write_text(
        "".join(
            bind_line if line.startswith("LIVE_TEST_ISO_BIND_HOST=") else line
            for line in lines
        )
    )
    _credentials(monkeypatch)
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_a: pytest.fail("probed hardware")
    )
    assert preflight.main(["--group", "vmedia-boot"]) == 1
    assert "LIVE_TEST_ISO_BIND_HOST" in capsys.readouterr().out


def test_iso_bind_does_not_gate_a_nonserving_selection(workspace, monkeypatch):
    (workspace / ".env").write_text(_env_text(LIVE_TEST_ISO_BIND_HOST="0.0.0.0"))
    _credentials(monkeypatch)
    assert preflight.main(["--group", "vmedia-media-change", "--skip-hardware"]) == 0


@pytest.mark.parametrize(
    "selection,fields",
    [
        (
            ["--group", "round2"],
            "SYSTEM_NAME LPAR_NAME SCRATCH_LPAR_NAME DRY_RUN_LPAR_NAME DRY_RUN_STORAGE_NAME VDISK_VOLUME_GROUP_NAME",
        ),
        (
            ["--group", "lpar-power", "--detach-probe"],
            "SYSTEM_NAME VDISK_VOLUME_GROUP_NAME",
        ),
        (
            ["--group", "provision-boot"],
            "SYSTEM_NAME VDISK_VOLUME_GROUP_NAME ISO_PATH ISO_ADVERTISED_HOST",
        ),
        (["--group", "sriov"], "SYSTEM_NAME LPAR_NAME SRIOV_PROFILE_NAME"),
        (
            ["--group", "vmedia-repository"],
            "SYSTEM_NAME LPAR_NAME PROTECTED_LPAR_NAMES VDISK_VOLUME_GROUP_NAME ISO_MEDIA_NAME",
        ),
        (
            [],
            "SYSTEM_NAME LPAR_NAME SCRATCH_LPAR_NAME DRY_RUN_LPAR_NAME DRY_RUN_STORAGE_NAME VDISK_VOLUME_GROUP_NAME SRIOV_PROFILE_NAME PROTECTED_LPAR_NAMES ISO_PATH ISO_MEDIA_NAME ISO_ADVERTISED_HOST",
        ),
    ],
)
def test_sample_refusal_names_all_selected_keys_before_hardware(
    selection, fields, workspace, monkeypatch, capsys
):
    (workspace / ".env").write_bytes(
        (SCRIPTS_ROOT.parent / ".env.example").read_bytes()
    )
    _credentials(monkeypatch)
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_: pytest.fail("envelope probe")
    )
    monkeypatch.setattr(
        preflight, "_probe_provision_vlan", lambda *_: pytest.fail("VLAN probe")
    )

    assert preflight.main(selection) == 1
    output = capsys.readouterr().out
    assert "template" in output
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", output)) == {
        f"LIVE_TEST_{field}" for field in fields.split()
    }


def test_template_checks_are_field_exact_and_handle_mixed_protected_names(
    workspace, monkeypatch, capsys
):
    defaults = live_config.LiveTestConfig()
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_SYSTEM_NAME=defaults.system_name + "-east",
            LIVE_TEST_LPAR_NAME=defaults.scratch_name,
            LIVE_TEST_PROTECTED_LPAR_NAMES="real," + defaults.protected_lpar_names[1],
        )
    )
    _credentials(monkeypatch)
    assert preflight.main(["--group", "storage", "--skip-hardware"]) == 1
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out)) == {
        "LIVE_TEST_PROTECTED_LPAR_NAMES"
    }


def test_optional_dedicated_template_is_refused_only_when_admitted(
    workspace, monkeypatch, capsys
):
    _credentials(monkeypatch)
    path = workspace / ".env"
    settings = {"LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME": "example-lt-609-system"}
    path.write_text(_env_text(**settings))
    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 0
    assert "SKIP" in capsys.readouterr().out
    settings["LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX"] = "example-lt-609-pcie"
    path.write_text(_env_text(**settings))
    assert preflight.main(["--group", "dedicated", "--skip-hardware"]) == 1
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out)) == {
        "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME",
        "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX",
    }


@pytest.mark.parametrize("group", ["dedicated", "bare-cec"])
def test_dedicated_refusal_uses_effective_identifiers(
    workspace, monkeypatch, capsys, group
):
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME='" example-lt-609-system "',
            LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX='" example-lt-609-pcie "',
        )
    )
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_: pytest.fail("envelope probe")
    )
    assert preflight.main(["--group", group]) == 1
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out)) == {
        "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME",
        "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX",
    }


@pytest.mark.parametrize("group", ["lpar-config", "lpar-power"])
@pytest.mark.parametrize(
    "system,prefix,expected",
    [
        ("sys-R1", "example-lt-609-pcie", {"LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX"}),
        (
            "example-lt-609-system",
            "live-pcie-",
            {"LIVE_TEST_SYSTEM_NAME", "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME"},
        ),
    ],
)
def test_same_system_dedicated_leg_refuses_its_template_keys_before_hardware(
    workspace, monkeypatch, capsys, group, system, prefix, expected
):
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_SYSTEM_NAME=system,
            LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME=f'" {system} "',
            LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX=prefix,
            LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW="true"
            if group == "lpar-power"
            else "false",
        )
    )
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", "true")
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_: pytest.fail("envelope probe")
    )

    assert preflight.main(["--group", group]) == 1
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out)) == expected


@pytest.mark.parametrize(
    "selection,dedicated_system,window,power",
    [
        (["lpar-config"], "other-system", True, True),
        (["lpar-power"], "other-system", True, True),
        (["lpar-config"], "", True, True),
        (["lpar-power"], "", True, True),
        (["lpar-power"], "sys-R1", False, True),
        (["lpar-power"], "sys-R1", True, False),
        (["lpar-power", "--detach-probe"], "sys-R1", True, True),
    ],
)
def test_unused_dedicated_leg_allows_its_template_prefix(
    workspace, monkeypatch, selection, dedicated_system, window, power
):
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME=dedicated_system,
            LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX="example-lt-609-pcie",
            LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=str(window).lower(),
        )
    )
    _credentials(monkeypatch)
    monkeypatch.setenv("HMC_AUTHORIZE_POWER_OPERATIONS", str(power).lower())
    assert preflight.main(["--group", *selection, "--skip-hardware"]) == 0


def test_media_change_checks_teardown_media_name_before_hardware(
    workspace, monkeypatch, capsys
):
    template = live_config.LiveTestConfig()
    settings = {
        "LIVE_TEST_ISO_MEDIA_NAME": template.iso_media_name,
        "LIVE_TEST_ISO_PATH": template.iso_path,
        "LIVE_TEST_ISO_ADVERTISED_HOST": template.iso_advertised_host,
    }
    (workspace / ".env").write_text(_env_text(**settings))
    _credentials(monkeypatch)
    monkeypatch.setattr(
        preflight, "_probe_environment", lambda *_: pytest.fail("envelope probe")
    )
    assert preflight.main(["--group", "vmedia-media-change"]) == 1
    assert set(re.findall(r"LIVE_TEST_[A-Z_]+", capsys.readouterr().out)) == {
        "LIVE_TEST_ISO_MEDIA_NAME"
    }

    settings["LIVE_TEST_ISO_MEDIA_NAME"] = "lab.iso"
    (workspace / ".env").write_text(_env_text(**settings))
    assert preflight.main(["--group", "vmedia-media-change", "--skip-hardware"]) == 0


@pytest.mark.parametrize("group", provision_boot.NATIVE_GROUPS)
@pytest.mark.parametrize("operation", ["is_file", "open"])
def test_unreadable_native_iso_skips_arm_and_preserves_aggregate_template_keys(
    workspace, monkeypatch, capsys, group, operation
):
    distro, _ = provision_boot.NATIVE_GROUPS[group]
    iso = workspace / "launcher.iso"
    iso.write_bytes(b"launcher")
    result = workspace / "result.json"
    result.write_text("{}")
    iso_key = f"LIVE_TEST_NATIVE_{distro.upper()}_ISO_PATH"
    (workspace / ".env").write_text(
        _env_text(
            LIVE_TEST_NATIVE_BOOT_MAC="02:00:00:00:00:aa",
            LIVE_TEST_VDISK_VOLUME_GROUP_NAME=live_config.LiveTestConfig.vdisk_volume_group_name,
            **{
                iso_key: str(iso),
                f"LIVE_TEST_NATIVE_{distro.upper()}_MEDIA_RESULT": str(result),
            },
        )
    )
    _credentials(monkeypatch)
    original = getattr(Path, operation)

    def deny_iso(path, *args, **kwargs):
        if path == iso:
            raise PermissionError("unreadable test image")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, deny_iso)
    for probe in ("_probe_environment", "_probe_provision_vlan"):
        monkeypatch.setattr(preflight, probe, lambda *_: pytest.fail("hardware probe"))

    assert preflight.main(["--group", group]) == 0
    named = capsys.readouterr().out
    assert "SKIP" in named and iso_key in named and "PermissionError" in named
    for selection in ([], ["--group", "all"], ["--skip-hardware"]):
        assert preflight.main(selection) == 1
        output = capsys.readouterr().out
        assert "round2: LIVE_TEST_VDISK_VOLUME_GROUP_NAME" in output
        assert set(re.findall(r"LIVE_TEST_[A-Z_]+", output)) == {
            "LIVE_TEST_VDISK_VOLUME_GROUP_NAME"
        }


_ST42_PASSWORD = "pw-Sentinel-2094"  # pragma: allowlist secret
_ST42_PREFIX = "ST42 preflight could not establish the"


def _st42_refusal(monkeypatch, tmp_path, capsys, *, home=True, **settings) -> str:
    """Run the vg-lifecycle preflight up to its ST42 source check; return its output.

    The release is configured, so preflight checks both sources the run binds.
    `HOME` points at `tmp_path`, so the direct SSH selector reads only the
    `~/.ssh/config` a case writes there. With `home=False`, `HOME` is unset and
    the account has no passwd entry, so no home directory resolves.
    """
    from types import SimpleNamespace

    from hmcpctl.config import HMCConfig

    release = SimpleNamespace(
        scratch_vios_name="vios-R1",
        scratch_pv_name="hdisk-A",
        scratch_pvid="pvid-R1",
        scratch_vg_name="vg-R1",
        scratch_second_pv_name="",
        scratch_second_pvid="",
    )
    config = HMCConfig.from_mapping(
        {
            "host": "hmc-r1.example",
            "user": "operator-R1",
            "password": _ST42_PASSWORD,
            "verify_ssl": False,
        }
        | settings
    )
    if home:
        monkeypatch.setenv("HOME", str(tmp_path))
    else:
        import pwd

        def unknown_account(_uid):
            raise KeyError("no passwd entry")

        monkeypatch.delenv("HOME", raising=False)
        monkeypatch.setattr(pwd, "getpwuid", unknown_account)
    monkeypatch.setattr(preflight, "_check_configuration", lambda _: (release, None))
    monkeypatch.setattr(runner, "_bootstrap_config", lambda **_: config)

    assert preflight.main(["--group", "vg-lifecycle", "--skip-hardware"]) == 1
    captured = capsys.readouterr()
    assert _ST42_PASSWORD not in captured.out + captured.err
    return captured.out


def test_st42_preflight_names_the_ssh_selector_refusal(monkeypatch, tmp_path, capsys):
    ssh = tmp_path / ".ssh"
    ssh.mkdir(mode=0o700)
    (ssh / "config").write_text("Host *\n    User operator-R1\n")

    output = _st42_refusal(monkeypatch, tmp_path, capsys)

    assert output == (
        f"{_ST42_PREFIX} direct SSH source: Direct SSH config line 2: User applies "
        "to the configured host; direct SSH supports only HostName, Port, "
        "HostKeyAlias, ServerAliveInterval, ServerAliveCountMax, ConnectTimeout "
        "and TCPKeepAlive there\n"
    )


def test_st42_preflight_names_the_native_source_refusal(monkeypatch, tmp_path, capsys):
    absent = tmp_path / "absent-ca.pem"

    output = _st42_refusal(
        monkeypatch, tmp_path, capsys, verify_ssl=True, ca_bundle=str(absent)
    )

    assert output == (
        f"{_ST42_PREFIX} REST/native source: ST42 requires an accessible active "
        "trust source of the configured type\n"
    )


@pytest.mark.parametrize(
    ("error", "kind", "text"),
    [
        (
            PermissionError(13, "Permission denied", f"/keys/{_ST42_PASSWORD}"),
            "PermissionError",
            "Permission denied",
        ),
        (OSError(f"opened with {_ST42_PASSWORD}"), "OSError", "no system error text"),
    ],
)
def test_st42_preflight_relays_os_error_without_its_arguments(
    monkeypatch, tmp_path, capsys, error, kind, text
):
    from hmcpctl.ssh import _direct

    def unreadable(_config):
        raise error

    monkeypatch.setattr(_direct, "resolve", unreadable)

    output = _st42_refusal(monkeypatch, tmp_path, capsys)

    assert output == (
        f"{_ST42_PREFIX} direct SSH source: {kind} while reading its configured "
        f"files ({text}). Check that the configured key, trust and SSH "
        "configuration files exist and are readable.\n"
    )


def test_st42_preflight_names_an_unresolvable_home(monkeypatch, tmp_path, capsys):
    output = _st42_refusal(monkeypatch, tmp_path, capsys, home=False)

    assert output == (
        f"{_ST42_PREFIX} direct SSH source: Direct SSH cannot resolve the operator "
        "home directory; set HOME to the account's home directory\n"
    )


def test_st42_preflight_iterates_the_shared_sources(monkeypatch, tmp_path, capsys):
    from live_test import st42_connection

    def refuse(_config):
        raise ValueError("probe refusal")

    monkeypatch.setattr(st42_connection, "SOURCES", (("probe", refuse),))

    output = _st42_refusal(monkeypatch, tmp_path, capsys)

    assert output == f"{_ST42_PREFIX} probe source: probe refusal\n"
