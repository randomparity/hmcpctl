"""Offline release-window CLI composition; hardware entry points are replaced."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "scripts"))

from live_test import config as live_config
from live_test import runner

ROOT = Path(__file__).parents[2]

# The window exercises real offline CLI composition across several subprocesses.
# A predecessor run took about 63 s under heavy host load. This bound retains
# room for that load and distinguishes a hang; it is not a performance assertion.
WINDOW_TIMEOUT_SECONDS = 180

pytestmark = pytest.mark.usefixtures("isolated_git")


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


@pytest.fixture
def window(tmp_path):
    root = tmp_path / "candidate"
    subprocess.run(
        ["git", "clone", "--quiet", "--shared", str(ROOT), str(root)], check=True
    )
    (root / ".venv").symlink_to(ROOT / ".venv", target_is_directory=True)
    git(root, "config", "user.name", "Fixture")
    git(root, "config", "user.email", "fixture@example.test")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(root, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git(root, "switch", "-c", "fixture-window")
    shutil.copytree(
        ROOT / "scripts/capability_evidence",
        root / "scripts/capability_evidence",
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.rmtree(root / "scripts/live_test")
    shutil.copytree(
        ROOT / "scripts/live_test",
        root / "scripts/live_test",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    for name in (
        "run_release_window.py",
        "live_test_evidence.py",
        "live_test_baseline.py",
        "check_capability_inventory.py",
        "hardware_matrix.py",
        "hardware_history.py",
        "live_test_runner.py",
        "live_test_preflight.py",
        "live_test_recovery.py",
        "live_round2.py",
    ):
        shutil.copyfile(ROOT / "scripts" / name, root / "scripts" / name)
    for name in (
        "live_test_baseline.py",
        "live_test_preflight.py",
        "live_round2.py",
        "live_test_recovery.py",
    ):
        target = root / "scripts" / name
        source = target.read_text()
        target.write_text(
            source.split('if __name__ == "__main__":')[0]
            + 'if __name__ == "__main__":\n    raise SystemExit("offline hardware boundary")\n'
        )
    for name in ("config.py", "_operator_file.py", "_operator_acl.py"):
        relative = Path("src/hmcpctl") / name
        shutil.copyfile(ROOT / relative, root / relative)
    core = root / "docs/adr/0454-consumer-driven-release-verification.md"
    core.write_text(
        "# ADR 0454\n\n## Status\n\nAccepted\n\n## Decision\n\n| Need | Core operations |\n|---|---|\n| Inventory | `system.get` |\n\nEnd.\n"
    )
    claims = tmp_path / "verification-plan.json"
    claims.write_text(
        json.dumps(
            {
                "format_version": 1,
                "candidate": "pending",
                "arms": ["round2"],
                "requirements": [
                    {
                        "operation": "system.get",
                        "scenario": "st1-system-inventory",
                        "assertions": ["system-uuid-present"],
                    }
                ],
            }
        )
    )
    git(root, "add", "scripts", "src/hmcpctl", str(core))
    git(root, "commit", "-qm", "Prepare offline window fixture")
    value = json.loads(claims.read_text())
    value["candidate"] = git(root, "rev-parse", "HEAD")
    claims.write_text(json.dumps(value))
    defaults = live_config.LiveTestConfig()
    values = {
        key: ",".join(value)
        if isinstance(value := getattr(defaults, field), tuple)
        else str(value)
        for key, field in live_config.LiveTestConfig._CONFIG_FIELDS.items()
    }
    values.update(
        LIVE_TEST_ENV_HMC_RELEASE="V10R3M1060",
        LIVE_TEST_ENV_HARDWARE_FAMILY="POWER10",
    )
    (root / ".env").write_text(
        "".join(f"{key}={value}\n" for key, value in values.items())
    )
    output = tmp_path / "private"
    output.mkdir(mode=0o700)
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "LANG",
            "LC_ALL",
            "TMPDIR",
            "GIT_CONFIG_GLOBAL",
            "GIT_CONFIG_NOSYSTEM",
            "GIT_CONFIG_SYSTEM",
        )
        if key in os.environ
    }
    env.update(
        HOME=str(tmp_path / "home"),
        XDG_CONFIG_HOME=str(tmp_path / "xdg"),
        HMC_HOST="hmc.example.test",
        HMC_USER="fixture",
        HMC_PASSWORD="fixture",  # pragma: allowlist secret — offline boundary fixture
        HMC_SCHEMA_VERSION="V1_0",
        PYTHONPATH=str(root / "src"),
        UV_NO_SYNC="1",
    )
    return root, claims, output, env


def invoke(window, *extra):
    root, claims, output, env = window
    try:
        return subprocess.run(
            [
                sys.executable,
                str(root / "scripts/run_release_window.py"),
                "--plan",
                str(claims),
                "--output-dir",
                str(output),
                *extra,
            ],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            timeout=WINDOW_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"release window exceeded {WINDOW_TIMEOUT_SECONDS} s (about 17 s measured "
            "on an idle host): most likely host load, since a gate failure exits rather "
            "than hangs; a hung phase also lands here. Child output is "
            "withheld because it carries private markers"
        )


def test_timeout_is_reported_apart_from_a_gate_failure(window, monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)

    with pytest.raises(pytest.fail.Exception, match="most likely host load"):
        invoke(window, "--dry-run")


def _approve_network(settings, **changes) -> str:
    """Set a target for the configured system and partition; return its whole text."""
    lines = settings.read_text().splitlines()
    values = dict(line.split("=", 1) for line in lines if line[:1].isalpha())
    target = {
        "hmc_uuid": "00000000-0000-4000-8000-000000000001",
        "system_name": values["LIVE_TEST_SYSTEM_NAME"],
        "system_uuid": "00000000-0000-4000-8000-000000000002",
        "partition_name": values["LIVE_TEST_LPAR_NAME"],
        "partition_uuid": "00000000-0000-4000-8000-000000000003",
        "switch_id": 0,
        "vlan_id": 3150,
    } | changes
    text = json.dumps(target, separators=(",", ":"))
    setting = "LIVE_TEST_NETWORK_TARGET_JSON="
    kept = [line for line in lines if not line.startswith(setting)]
    settings.write_text("\n".join([*kept, f"{setting}'{text}'"]) + "\n")
    return text


@pytest.fixture
def network_window(window, monkeypatch):
    """A window that selects only the network arm, without a target yet."""
    root, claims, _, env = window
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(root)
    claims.write_text(
        json.dumps(json.loads(claims.read_text()) | {"arms": ["network"]})
    )
    return window


def test_a_network_window_needs_the_approved_target(network_window):
    root, *_ = network_window

    system = "unapproved-system-7f31"
    partition = "unapproved-partition-6b92"
    for changes in (None, {"system_name": system}, {"partition_name": partition}):
        if changes:
            _approve_network(root / ".env", **changes)
        refused = invoke(network_window, "--dry-run")

        assert (refused.returncode, refused.stdout) == (2, "")
        assert "LIVE_TEST_NETWORK_TARGET_JSON" in refused.stderr
        assert system not in refused.stderr
        assert partition not in refused.stderr


def test_the_network_window_runs_the_core_route_on_the_authorized_target(
    network_window, monkeypatch, capsys
):
    from argparse import Namespace

    import run_release_window as command

    root, claims, output, _ = network_window
    text = _approve_network(root / ".env")
    prepared = command.prepare(Namespace(plan=claims))
    boundary = prepared["authorization"]["mutation_boundary"]["network"]
    assert f"approved network target {text}" in boundary
    assert "approved VLAN 3150 of virtual switch 0" in str(boundary)
    assert "no storage adapter, label" in str(boundary)

    execution = command.Execution(root, output)
    calls = []

    def run(label, arguments, *, recovery=False):
        calls.append((arguments, recovery))
        return label != "network-arm"

    monkeypatch.setattr(execution, "run", run)
    assert command._attempt("network", prepared, execution) is None
    result = root / "test-results-network-core.json"
    core = [
        (["scripts/live_test_preflight.py", "--group", "network-core"], False),
        (["scripts/live_network.py", "--core"], False),
        (["scripts/live_test_recovery.py", "--results", result], True),
    ]
    assert calls == core

    # Another target after the approval; the first is a part of the approved text.
    for changes in ({"vlan_id": 315}, {"switch_id": 1}):
        calls.clear()
        _approve_network(root / ".env", **changes)
        with pytest.raises(command.WindowError, match="fresh authorization"):
            command._attempt("network", prepared, execution)
        assert calls == core[:1]

    # The arm read another target than the window, and its recovery fails.
    ran = json.loads(text) | {"vlan_id": 315}
    config = {
        "network_target_json": json.dumps(ran),
        "system_name": ran["system_name"],
        "lp3_name": ran["partition_name"],
    }
    _approve_network(root / ".env")
    (output / "second").mkdir()
    execution = command.Execution(root, output / "second")

    def arm_only(label, _arguments, **_options):
        if label == "network-arm":
            result.write_text(json.dumps({"config": config}))
        return label != "network-recovery"

    monkeypatch.setattr(execution, "run", arm_only)
    capsys.readouterr()
    assert command._attempt("network", prepared, execution) is None
    printed = capsys.readouterr().err
    assert "LIVE_TEST_NETWORK_TARGET_JSON" in printed
    assert ran["system_name"] not in printed

    with pytest.raises(command.WindowError, match="prior"):
        command.prepare(Namespace(plan=claims))


def _iso(settings, path) -> None:
    """Point the media arm at *path* in place of the shipped example."""
    lines = settings.read_text().splitlines(keepends=True)
    kept = [line for line in lines if not line.startswith("LIVE_TEST_ISO_PATH=")]
    settings.write_text("".join(kept) + f"LIVE_TEST_ISO_PATH={path}\n")


def test_st9_release_order(window):
    root, claims, _, _ = window
    plan = json.loads(claims.read_text())
    plan["arms"] = ["dedicated", "sriov", "network", "vmedia", "round2"]
    claims.write_text(json.dumps(plan))
    settings = root / ".env"
    settings.write_text(
        settings.read_text() + "LIVE_TEST_DEDICATED_PCIE_SYSTEM_NAME=system1\n"
        "LIVE_TEST_DEDICATED_PCIE_LPAR_PREFIX=fixture\n"
    )
    _approve_network(settings)
    _iso(settings, claims.with_name("live.iso"))
    assert invoke(window, "--dry-run").returncode == 2  # The media arm needs its ISO.
    claims.with_name("live.iso").write_bytes(b"iso")
    result = invoke(window, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["authorization"]["arms"] == [
        "round2",
        "network",
        "vmedia",
        "sriov",
        "dedicated",
    ]


def test_dry_run_derives_arms_without_hardware_or_writes(window):
    root, _, output, _ = window
    before = git(root, "rev-parse", "HEAD")
    result = invoke(window, "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    plan = json.loads(result.stdout)
    assert plan["cli_coverage"]["system.get"].startswith("gap:")
    assert plan["authorization"]["arms"] == ["round2"]
    assert plan["authorization"]["verification_plan"] == json.loads(
        window[1].read_text()
    )
    assert plan["authorization"]["authorized"] is False
    assert plan["authorization"]["vios_access"] is False
    effects = str(plan["authorization"]["mutation_boundary"])
    assert "hp14" not in effects and "provision" not in effects
    assert "description" in effects and "scratch" in effects
    assert not list(output.iterdir())
    assert git(root, "rev-parse", "HEAD") == before
    assert not list(root.glob("test-results-*.json"))


@pytest.mark.parametrize(
    "fault", ["environment", "incomplete-environment", "schema", "schema-malformed"]
)
def test_window_requires_observation_prerequisites_before_any_phase(window, fault):
    root, _, output, env = window
    if "environment" in fault:
        path = root / ".env"
        removed = {"LIVE_TEST_ENV_HARDWARE_FAMILY"}
        if fault == "environment":
            removed.add("LIVE_TEST_ENV_HMC_RELEASE")
        path.write_text(
            "\n".join(
                line
                for line in path.read_text().splitlines()
                if line.split("=", 1)[0] not in removed
            )
            + "\n"
        )
        remedy = "LIVE_TEST_ENV_"
    else:
        env.pop("HMC_SCHEMA_VERSION", None)
        if fault == "schema-malformed":
            env["HMC_SCHEMA_VERSION"] = "private.invalid-value"
        remedy = "HMC_SCHEMA_VERSION"
    result = invoke(window, "--dry-run")
    assert result.returncode == 2
    assert remedy in result.stderr
    assert "private.invalid-value" not in result.stderr
    assert not list(output.iterdir())
    assert not list(root.glob("test-results-*.json"))


def test_missing_authorization_refuses_before_hardware(window):
    result = invoke(window)
    assert result.returncode == 2
    assert "authorization" in result.stderr.lower()
    assert "offline hardware boundary" not in result.stderr
    assert not list(window[2].iterdir())


BOUNDARY = r"""
import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from live_test import baseline
from live_test import runner

def run(phase):
    root = Path.cwd()
    args = sys.argv[1:]
    if phase == "baseline":
        phase = "baseline-compare" if args[0] == "compare" else "baseline-" + Path(args[args.index("--output") + 1]).stem.rsplit("-", 1)[1]
    with Path(os.environ["STUB_EVENTS"]).open("a") as stream:
        stream.write(phase + "\n")
    print("PRIVATE-CHILD-MARKER")
    if os.environ.get("STUB_FAIL") == phase:
        return 1
    if phase == "arm" and os.environ.get("STUB_INTERRUPT"):
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(60)
    if phase == "recovery" and os.environ.get("STUB_CANCEL_RECOVERED"):
        os.kill(os.getppid(), signal.SIGTERM)
    if phase == "recovery" and os.environ.get("STUB_INTERRUPT"):
        os.kill(os.getppid(), signal.SIGTERM)
        time.sleep(0.01)
        os.kill(os.getppid(), signal.SIGINT)
    if phase.startswith("baseline-"):
        if phase == "baseline-compare":
            return baseline.main(args)
        system = args[args.index("--system") + 1]
        ids = [int(args[i+1]) for i, arg in enumerate(args) if arg == "--vios-id"]
        tables = {name: [] for name in baseline.TABLES}
        tables["system"] = [{"name": system, "type_model": "9009-42A", "serial_num": "anonymous"}]
        tables["partitions"] = [{"lpar_id": "7", "name": "vios-R1", "lpar_env": "vioserver", "state": "Running"}]
        if ids:
            tables["vios"] = [{"id": "7", "name": "vios-R1", "uuid": "00000000-0000-4000-8000-000000000007"}]
        baseline.write_snapshot(Path(args[args.index("--output") + 1]), {"version": 1, "scope": {"host": "hmc.example.test", "system": system, "vios_ids": ids}, "tables": tables})
    if phase == "arm":
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        now = datetime.now(UTC)
        assert args == ["--core"]
        source = Path(os.environ["STUB_EVENTS"]).with_name("offline-core.json")
        fixture = json.loads(source.read_text())
        for item in fixture["observations"]:
            item["observation"].update(
                tested_commit=head,
                hmc_release="V10R3",
                hardware_family="POWER10",
                schema_version="V1_0",
            )
        group = "round2-core"
        result = {
            "run": {
                "tested_commit": head,
                "tree_clean": True,
                "group": group,
                "subtasks": runner.SUBTASK_GROUPS[group],
                "schema_version": "V1_0",
                "finished": now.isoformat(),
                "partial": False,
            },
            "config": {"private": "PRIVATE-CHILD-MARKER"},
            "results": fixture["results"],
        }
        if os.environ.get("STUB_CANCEL_RECOVERED"):
            result["results"][0]["note"] = "diagnostic PRIVATE-CHILD-MARKER"
        Path("test-results-round2-core.json").write_text(json.dumps(result))
        Path("test-results-round2-core-observations.json").write_text(
            json.dumps(fixture["observations"])
        )
    if phase == "preflight":
        assert args == ["--group", "round2-core"]
    if phase == "recovery":
        assert Path(args[args.index("--results")+1]).name == "test-results-round2-core.json"
    return 0
"""


def enable_boundaries(window, tmp_path):
    import asyncio

    from test_live_round2_recovery import Round2Core, core_run

    with pytest.MonkeyPatch.context() as patch:
        state = asyncio.run(core_run(patch, Round2Core()))
    (tmp_path / "offline-core.json").write_text(
        json.dumps({"results": state.results, "observations": state.observations})
    )
    root, _, _, env = window
    helper = root / "tests/window_boundary.py"
    helper.write_text(BOUNDARY)
    for name, phase in {
        "live_test_baseline.py": "baseline",
        "live_test_preflight.py": "preflight",
        "live_round2.py": "arm",
        "live_test_recovery.py": "recovery",
    }.items():
        target = root / "scripts" / name
        source = target.read_text().split('if __name__ == "__main__":')[0]
        target.write_text(
            source
            + '\nif __name__ == "__main__":\n    from pathlib import Path\n    import sys\n    sys.path.insert(0, str(Path(__file__).parents[1] / "tests"))\n    from window_boundary import run\n    raise SystemExit(run('
            + repr(phase)
            + "))\n"
        )
    git(root, "add", "scripts", str(helper))
    git(root, "commit", "-qm", "Install offline transport boundaries")
    plan_file = window[1]
    value = json.loads(plan_file.read_text())
    value["candidate"] = git(root, "rev-parse", "HEAD")
    plan_file.write_text(json.dumps(value))
    events = tmp_path / "events"
    env["STUB_EVENTS"] = str(events)
    return events


def approval(window, tmp_path):
    result = invoke(window, "--dry-run")
    assert result.returncode == 0, result.stderr
    auth = json.loads(result.stdout)["authorization"]
    auth.update(authorized=True, vios_access=True)
    path = tmp_path / "authorization.json"
    path.write_text(json.dumps(auth))
    return path


def summary(window):
    paths = list(window[2].glob("window-*/summary.json"))
    assert len(paths) == 1
    return json.loads(paths[0].read_text()), paths[0].parent


def test_real_cli_qualifies_only_after_complete_window(
    hostile_git_config, window, tmp_path
):
    root, _, _, _ = window
    events = enable_boundaries(window, tmp_path)
    candidate = git(root, "rev-parse", "HEAD")
    auth = approval(window, tmp_path)
    result = invoke(window, "--authorization", str(auth))
    report, output = summary(window)
    assert result.returncode == 0, (
        result.stderr,
        report,
        [(p.name, p.read_text()[-2000:]) for p in output.glob("*.log")],
    )
    assert report["cli_coverage"]["system.get"].startswith("gap:")
    assert report["passed"] is True
    assert events.read_text().splitlines() == [
        "baseline-discovery",
        "baseline-before",
        "preflight",
        "arm",
        "recovery",
        "baseline-after",
        "baseline-compare",
    ]
    assert [phase["phase"] for phase in report["phases"]][-3:] == [
        "round2-evidence",
        "round2-matrix",
        "candidate-coverage",
    ]
    assert git(root, "branch", "--show-current") == "fixture-window"
    assert git(root, "rev-parse", "fixture-window") == candidate
    assert git(root, "status", "--porcelain") == ""
    assert (
        "PRIVATE-CHILD-MARKER"
        not in result.stdout + result.stderr + (output / "summary.json").read_text()
    )
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in output.iterdir())
    assert (output.stat().st_mode & 0o777) == 0o700


@pytest.mark.parametrize(
    "phase",
    [
        "baseline-discovery",
        "preflight",
        "arm",
        "recovery",
        "baseline-after",
        "baseline-compare",
    ],
)
def test_phase_failure_stops_and_arm_failure_still_recovers(window, tmp_path, phase):
    events = enable_boundaries(window, tmp_path)
    auth = approval(window, tmp_path)
    window[3]["STUB_FAIL"] = phase
    result = invoke(window, "--authorization", str(auth))
    assert result.returncode != 0
    report, _ = summary(window)
    assert report["passed"] is False
    actual = events.read_text().splitlines()
    assert actual[-1] == ("recovery" if phase == "arm" else phase)
    assert not any(item["phase"] == "promotion" for item in report["phases"])
    assert git(window[0], "branch", "--show-current") == "fixture-window"


def test_parent_interrupt_reaps_arm_then_runs_recovery(window, tmp_path):
    events = enable_boundaries(window, tmp_path)
    auth = approval(window, tmp_path)
    window[3]["STUB_INTERRUPT"] = "1"
    result = invoke(window, "--authorization", str(auth))
    assert result.returncode != 0
    report, _ = summary(window)
    assert report["interrupted"] is True
    assert events.read_text().splitlines()[-2:] == ["arm", "recovery"]
    assert not any(item["phase"] == "promotion" for item in report["phases"])


@pytest.mark.parametrize(
    "field",
    ["candidate", "arms", "mutation_boundary", "authorized", "vios_access", "extra"],
)
def test_authorization_mismatch_refuses_before_any_hardware(window, tmp_path, field):
    events = enable_boundaries(window, tmp_path)
    auth = approval(window, tmp_path)
    data = json.loads(auth.read_text())
    data[field] = False if field in {"authorized", "vios_access"} else "different"
    auth.write_text(json.dumps(data))
    result = invoke(window, "--authorization", str(auth))
    assert result.returncode == 2
    assert not events.exists()
    assert not list(window[2].iterdir())


def test_cancellation_before_dispatch_never_starts_another_child(tmp_path, monkeypatch):
    import run_release_window as window_command

    execution = window_command.Execution(tmp_path, tmp_path)
    execution.cancelled = True
    monkeypatch.setattr(
        window_command.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("cancelled window started a child"),
    )
    assert execution.run("not-started", ["no-such-script"]) is False


def test_summary_write_failure_cannot_return_success(tmp_path, monkeypatch):
    import run_release_window as window_command

    root, output = tmp_path / "root", tmp_path / "private"
    root.mkdir()
    output.mkdir(mode=0o700)
    plan = {
        "root": root,
        "systems": [],
        "authorization": {
            "candidate": "candidate",
            "arms": ["round2"],
            "verification_plan": {},
        },
    }
    monkeypatch.setattr(window_command, "prepare", lambda args: plan)
    monkeypatch.setattr(window_command, "authorize", lambda *args: None)
    monkeypatch.setattr(window_command, "run_window", lambda *args: True)
    original = Path.open

    def open_path(self, *args, **kwargs):
        if self.name == "summary.json":
            raise OSError("disk failure")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_path)
    assert (
        window_command.main(
            [
                "--plan",
                "unused",
                "--output-dir",
                str(output),
            ]
        )
        == 2
    )


@pytest.mark.parametrize(
    "content", ['{"authorized":true,"authorized":false}', "x" * 65537]
)
def test_authorization_json_rejects_duplicate_or_oversized_input(tmp_path, content):
    import run_release_window as command

    path = tmp_path / "authorization.json"
    path.write_text(content)
    with pytest.raises(command.WindowError):
        command.read_json(path, 65536)


@pytest.mark.parametrize("kind", ["public", "inside", "symlink"])
def test_output_directory_requires_physical_private_external_path(tmp_path, kind):
    import run_release_window as command

    root = tmp_path / "checkout"
    root.mkdir()
    output = tmp_path / "private"
    output.mkdir(mode=0o700)
    if kind == "public":
        output.chmod(0o755)
    elif kind == "inside":
        output = root / "inside"
        output.mkdir(mode=0o700)
    else:
        link = tmp_path / "link"
        link.symlink_to(output, target_is_directory=True)
        output = link
    with pytest.raises(command.WindowError):
        command.private_directory(output, root)


def test_child_output_is_bounded_and_truncation_fails(tmp_path, monkeypatch):
    import run_release_window as command

    monkeypatch.setattr(command, "MAX_LOG", 128)
    execution = command.Execution(tmp_path, tmp_path)
    assert not execution.run("noisy", ["-c", 'print("x" * 4096)'])
    assert (tmp_path / "noisy.log").stat().st_size == 128
    assert execution.phases[-1]["output_truncated"] is True
    assert execution.safe


def test_arm_spawn_failure_still_attempts_recovery(tmp_path, monkeypatch):
    import run_release_window as command

    calls = []
    execution = command.Execution(tmp_path, tmp_path)
    actual = command.subprocess.Popen

    def spawn(arguments, **kwargs):
        calls.append(arguments)
        if "scripts/live_round2.py" in arguments:
            raise OSError("spawn refused")
        return actual([sys.executable, "-c", "pass"], **kwargs)

    monkeypatch.setattr(command.subprocess, "Popen", spawn)
    plan = {"root": tmp_path, "systems": [], "authorization": {"arms": ["round2"]}}
    assert command.run_window(plan, execution) is False
    assert [item["phase"] for item in execution.phases] == [
        "round2-preflight",
        "round2-arm",
        "round2-recovery",
    ]
    assert calls[-1][1] == "scripts/live_test_recovery.py"


def test_vios_arm_refuses_missing_independent_vios_inventory(tmp_path, monkeypatch):
    import run_release_window as command

    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(
        json.dumps(
            {
                "version": 1,
                "scope": {"host": "h", "system": "system-R1", "vios_ids": []},
                "tables": {
                    name: (
                        [
                            {
                                "name": "system-R1",
                                "type_model": "9009-42A",
                                "serial_num": "anonymous",
                            }
                        ]
                        if name == "system"
                        else []
                    )
                    for name in command.baseline.TABLES
                },
            }
        )
    )
    monkeypatch.setattr(command, "capture", lambda *args: snapshot)
    execution = command.Execution(tmp_path, tmp_path)
    monkeypatch.setattr(
        execution,
        "run",
        lambda *args, **kwargs: pytest.fail("missing VIOS permitted arm"),
    )
    plan = {
        "root": tmp_path,
        "systems": ["system-R1"],
        "authorization": {"arms": ["round2"]},
    }
    with pytest.raises(command.WindowError, match="VIOS"):
        command.run_window(plan, execution)


def test_descendant_holding_output_open_cannot_report_clean(tmp_path, monkeypatch):
    import run_release_window as command

    monkeypatch.setattr(command, "GRACE", 0.1)
    execution = command.Execution(tmp_path, tmp_path)
    script = 'import subprocess, sys; subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])'
    assert not execution.run("orphan", ["-c", script])
    assert execution.safe


@pytest.mark.parametrize(
    "condition",
    [
        "main",
        "detached",
        "dirty",
        "stale",
        "claims-symlink",
        "default-unknown",
    ],
)
def test_candidate_refusals_never_start_hardware(window, condition):
    root, claims, output, _ = window
    if condition == "main":
        git(root, "switch", "-C", "main")
    elif condition == "detached":
        git(root, "checkout", "--detach")
    elif condition == "dirty":
        (root / "unexpected").write_text("dirty")
    elif condition == "stale":
        (root / "test-results-vmedia.json").write_text("{}")
    elif condition == "default-unknown":
        git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    else:
        original = claims.with_name("original-plan.json")
        claims.rename(original)
        claims.symlink_to(original.name)
    result = invoke(window, "--dry-run")
    assert result.returncode == 2
    assert "offline hardware boundary" not in result.stderr
    assert not list(output.iterdir())


def _write_system_snapshot(path):
    from live_test import baseline

    tables = {name: [] for name in baseline.TABLES}
    tables["system"] = [
        {
            "name": "test",
            "type_model": "9009-42A",
            "serial_num": "anonymous",
        }
    ]
    tables["partitions"] = [
        {
            "lpar_id": "3",
            "lpar_env": "vioserver",
            "name": "vios",
            "state": "Running",
        }
    ]
    snapshot = {
        "version": 1,
        "scope": {
            "host": "hmc.example.test",
            "system": "test",
            "vios_ids": [],
        },
        "tables": tables,
    }
    path.write_text(json.dumps(snapshot))


def _write_group_report(path, group, candidate, fault=None):
    run = {
        "group": group,
        "tree_clean": True,
        "partial": fault == "partial",
        "tested_commit": "b" * 40 if fault == "wrong-commit" else candidate,
    }
    rows = [{"subtask": 1, "tool": "hmc_get_system", "result": "passed"}]
    if fault == "incomplete":
        rows.append({"subtask": 1, "tool": "hmc_list_systems", "result": "passed"})
    path.write_text(json.dumps({"run": run, "results": rows}))
    if fault != "missing":
        path.with_name(path.stem + "-observations.json").write_text(
            json.dumps(
                [] if fault == "empty" else [{"observation": {"result": "passed"}}]
            )
        )


@pytest.mark.parametrize(
    "failed", ["round2-evidence", "round2-matrix", "candidate-coverage"]
)
def test_post_recovery_phase_failure_stops_exactly_at_failed_phase(
    tmp_path, monkeypatch, failed
):
    import run_release_window as command

    execution = command.Execution(tmp_path, tmp_path)
    phases = []

    def run(label, args, **kwargs):
        if label.endswith("-recovery"):
            result = Path(args[args.index("--results") + 1])
            _write_group_report(
                result,
                command._release_group(label.removesuffix("-recovery")),
                plan["authorization"]["candidate"],
            )
        phases.append(label)
        return label != failed

    monkeypatch.setattr(execution, "run", run)
    monkeypatch.setattr(
        command,
        "git",
        lambda _root, *args: "candidate" if args[0] == "rev-parse" else "",
    )
    plan = {
        "root": tmp_path,
        "systems": [],
        "plan_path": tmp_path / "verification-plan.json",
        "authorization": {"arms": ["round2"], "candidate": "candidate"},
    }
    assert not command.run_window(plan, execution)
    expected = [
        "round2-preflight",
        "round2-arm",
        "round2-recovery",
        "round2-evidence",
        "round2-matrix",
        "candidate-coverage",
    ]
    assert phases == expected[: expected.index(failed) + 1]


def test_unclean_first_recovery_never_dispatches_second_arm(tmp_path, monkeypatch):
    import run_release_window as command

    execution = command.Execution(tmp_path, tmp_path)
    phases = []

    def run(label, *args, **kwargs):
        phases.append(label)
        return label != "round2-recovery"

    monkeypatch.setattr(execution, "run", run)
    plan = {
        "root": tmp_path,
        "systems": [],
        "authorization": {"arms": ["round2", "profiles"]},
    }
    assert not command.run_window(plan, execution)
    assert phases == ["round2-preflight", "round2-arm", "round2-recovery"]


def test_profiles_requires_explicit_vios_authorization(tmp_path):
    import run_release_window as command

    plan = {
        "authorization": {
            "candidate": "candidate",
            "arms": ["profiles"],
            "mutation_boundary": {"profiles": ["VIOS MSP"]},
            "authorized": False,
            "vios_access": False,
        }
    }
    path = tmp_path / "approval.json"
    data = dict(plan["authorization"], authorized=True)
    path.write_text(json.dumps(data))
    with pytest.raises(command.WindowError):
        command.authorize(plan, path)
    data["vios_access"] = True
    path.write_text(json.dumps(data))
    command.authorize(plan, path)


def test_cli_coverage_requires_exact_complete_candidate():
    import run_release_window as window_module
    from live_test import cli
    from live_test.observation import Assertion

    run = runner.RunState()
    run.record_verified(
        35,
        cli.LABELS["job.get"],
        operation="job.get",
        scenario=cli.SCENARIO,
        assertions=[Assertion("cli-job-matches-completed-activation", True)],
        cleanup="not-required",
        data={},
        surface="cli",
    )
    document = {
        "run": {
            "tested_commit": "a" * 40,
            "tree_clean": True,
            "partial": False,
            "group": "bare-cec",
            "subtasks": runner.SUBTASK_GROUPS["bare-cec"],
        },
        "results": run.results,
    }
    assert window_module.cli_coverage(["job.get", "system.get"], [], "a" * 40) == {
        "job.get": "gap: CLI not verified in this window",
        "system.get": "gap: CLI not verified in this window",
    }
    assert (
        window_module.cli_coverage(["job.get"], [document], "a" * 40)["job.get"]
        == "exercised: bare-cec CLI at candidate"
    )
    for key, value in [
        ("tested_commit", "b" * 40),
        ("tree_clean", False),
        ("partial", True),
        ("group", "round2"),
    ]:
        changed = {**document, "run": {**document["run"], key: value}}
        assert window_module.cli_coverage(["job.get"], [changed], "a" * 40)[
            "job.get"
        ].startswith("gap:")
    run.results[0]["result"] = "failed"
    assert window_module.cli_coverage(["job.get"], [document], "a" * 40)[
        "job.get"
    ].startswith("gap:")


@pytest.mark.parametrize("missing", [False, True])
def test_window_collects_bare_cec_cli_coverage_after_recovery(
    tmp_path, monkeypatch, missing
):
    import run_release_window as window_module
    from live_test import cli
    from live_test.observation import Assertion

    candidate = "a" * 40
    run = runner.RunState()
    run.record_verified(
        35,
        cli.LABELS["job.get"],
        operation="job.get",
        scenario=cli.SCENARIO,
        assertions=[Assertion("cli-job-matches-completed-activation", True)],
        cleanup="not-required",
        data={},
        surface="cli",
    )
    if missing:
        run.results.append({"subtask": 1, "tool": "hmc_get_system", "result": "passed"})
    (tmp_path / "test-results-bare-cec.json").write_text(
        json.dumps(
            {
                "run": {
                    "tested_commit": candidate,
                    "tree_clean": True,
                    "partial": False,
                    "group": "bare-cec",
                    "subtasks": runner.SUBTASK_GROUPS["bare-cec"],
                },
                "results": run.results,
            }
        )
    )
    tables = {name: [] for name in window_module.baseline.TABLES}
    tables["system"] = [
        {"name": "system", "type_model": "8375-42A", "serial_num": "anonymous"}
    ]
    snapshot = tmp_path / "snapshot.json"
    window_module.baseline.write_snapshot(
        snapshot,
        {
            "version": 1,
            "scope": {"host": "hmc.example.test", "system": "system", "vios_ids": []},
            "tables": tables,
        },
    )
    monkeypatch.setattr(window_module, "capture", lambda *args: snapshot)
    monkeypatch.setattr(
        window_module,
        "git",
        lambda _root, *args: candidate if args[0] == "rev-parse" else "",
    )
    phases = []

    def child(label, *args, **kwargs):
        phases.append(label)
        return True

    execution = window_module.Execution(tmp_path, tmp_path)
    monkeypatch.setattr(execution, "run", child)
    plan = {
        "root": tmp_path,
        "plan_path": tmp_path / "verification-plan.json",
        "systems": ["system"],
        "authorization": {"arms": ["bare-cec"], "candidate": candidate},
        "cli_coverage": window_module.cli_coverage(
            ["job.get", "system.get"], [], candidate
        ),
    }
    assert window_module.run_window(plan, execution) is not missing
    if missing:
        assert "candidate-coverage" not in phases
        return
    assert plan["cli_coverage"] == {
        "job.get": "exercised: bare-cec CLI at candidate",
        "system.get": "gap: CLI not verified in this window",
    }
    assert phases.index("bare-cec-recovery") < phases.index("candidate-coverage")


@pytest.mark.parametrize(
    ("platform", "returncode", "wait_result", "group"),
    [
        ("linux", 0, None, "gone"),
        ("linux", None, None, "live"),
        ("darwin", 0, None, "live"),
        ("darwin", None, 0, "gone"),
        ("darwin", None, 0, "live"),
        ("darwin", None, 0, "denied"),
        ("darwin", None, None, "live"),
    ],
)
def test_stop_distinguishes_exited_leader_from_live_group(
    monkeypatch, platform, returncode, wait_result, group
):
    from unittest.mock import Mock

    import run_release_window as command

    process = Mock(pid=1234)
    process.poll.return_value = returncode
    if wait_result is None:
        process.wait.side_effect = subprocess.TimeoutExpired("child", 0.1)
    else:
        process.wait.return_value = wait_result
    signals = []
    denied = PermissionError("group signal denied")
    monkeypatch.setattr(command.sys, "platform", platform)

    def kill_group(pid, sig):
        assert pid == process.pid
        signals.append(sig)
        if sig:
            raise denied
        if group == "denied":
            raise PermissionError("cannot verify group")
        if group == "gone":
            raise ProcessLookupError

    monkeypatch.setattr(command.os, "killpg", kill_group)
    if group != "gone":
        with pytest.raises(PermissionError) as error:
            command.Execution.stop(process, command.signal.SIGKILL)
        if group == "live":
            assert error.value is denied
        else:
            assert str(error.value) == "cannot verify group"
    else:
        command.Execution.stop(process, command.signal.SIGKILL)
    process.poll.assert_called_once_with()
    if platform == "darwin" and returncode is None:
        process.wait.assert_called_once_with(timeout=0.1)
    else:
        process.wait.assert_not_called()
    assert signals == (
        [command.signal.SIGKILL, 0]
        if returncode is not None or wait_result is not None
        else [command.signal.SIGKILL]
    )


@pytest.mark.parametrize(
    "boundary", ["open", "spawn", "read", "write", "wait", "close"]
)
def test_orchestration_failure_retains_bounded_private_context(
    tmp_path, monkeypatch, capsys, boundary
):
    import run_release_window as command

    actual_open = Path.open
    actual_spawn = command.subprocess.Popen
    actual_read = command.os.read
    process = None
    detail = "private failure " + "x" * 2000

    def refuse(*_args, **_kwargs):
        raise OSError(detail)

    def open_log(path, *args, **kwargs):
        if path != tmp_path / "fault.log":
            return actual_open(path, *args, **kwargs)
        if boundary == "open":
            return refuse()
        log = actual_open(path, *args, **kwargs)
        if boundary == "write":
            monkeypatch.setattr(log, "write", refuse)
        elif boundary == "close":
            actual_close = log.close

            def close():
                actual_close()
                refuse()

            monkeypatch.setattr(log, "close", close)
        return log

    def spawn(*args, **kwargs):
        nonlocal process
        if boundary == "spawn":
            return refuse()
        process = actual_spawn(*args, **kwargs)
        if boundary == "wait":
            actual_wait = process.wait
            attempts = []

            def wait(*args, **kwargs):
                if not attempts:
                    attempts.append(1)
                    raise command.subprocess.TimeoutExpired("private child", 0)
                return actual_wait(*args, **kwargs)

            monkeypatch.setattr(process, "wait", wait)
        return process

    def read(fd, size):
        if boundary == "read" and process is not None and fd == process.stdout.fileno():
            return refuse()
        return actual_read(fd, size)

    monkeypatch.setattr(Path, "open", open_log)
    monkeypatch.setattr(command.subprocess, "Popen", spawn)
    monkeypatch.setattr(command.os, "read", read)
    execution = command.Execution(tmp_path, tmp_path)
    assert not execution.run("fault", ["-c", 'print("child output")'])
    phase = execution.phases[-1]
    operation = {
        "open": "open phase log",
        "spawn": "spawn child",
        "read": "read child output",
        "write": "write phase log",
        "wait": "wait for child",
        "close": "close phase log",
    }[boundary]
    exception = "TimeoutExpired" if boundary == "wait" else "OSError"
    assert phase["orchestration_error"].startswith(f"{operation}: {exception}:")
    assert len(phase["orchestration_error"]) <= 1024
    assert phase["exit_code"] == 125
    assert phase["passed"] is False
    assert execution.safe
    if process is not None:
        assert process.poll() is not None
        assert process.stdout.closed
    elif boundary == "spawn":
        assert (tmp_path / "fault.log").read_bytes() == b""
    else:
        assert not (tmp_path / "fault.log").exists()
    captured = capsys.readouterr()
    assert "private failure" not in captured.out + captured.err


@pytest.mark.parametrize("redirected_git_checkout", [False, True], indirect=True)
def test_repository_query_uses_physical_checkout(redirected_git_checkout):
    root = redirected_git_checkout
    import run_release_window as command

    assert command.git(root, "rev-parse", "--absolute-git-dir") == str(root / ".git")


@pytest.mark.parametrize("physical_default", [False, True])
def test_dry_run_checks_the_physical_default_branch(window, tmp_path, physical_default):
    root, _, output, environment = window
    expected = git(root, "rev-parse", "HEAD")
    if not physical_default:
        git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    foreign = tmp_path / "foreign checkout"
    subprocess.run(["git", "init", "--quiet", str(foreign)], check=True)
    environment.update(GIT_DIR=str(foreign / ".git"), GIT_WORK_TREE=str(root))

    result = invoke(window, "--dry-run")

    if physical_default:
        assert result.returncode == 0, result.stdout + result.stderr
        plan = json.loads(result.stdout)
        assert plan["authorization"]["candidate"] == expected
        assert plan["authorization"]["verification_plan"] == json.loads(
            window[1].read_text()
        )
        assert plan["authorization"]["authorized"] is False
    else:
        assert result.returncode == 2
        assert (
            "release-window authorization, configuration or phase check failed"
            in result.stderr
        )
    assert not list(output.iterdir())
    assert not list(root.glob("test-results-*.json"))


def test_dry_run_reports_a_value_free_file_remedy(window):
    root, _, output, _ = window
    source = root / ".env"
    source.chmod(0o666)
    result = invoke(window, "--dry-run")
    assert result.returncode == 2
    assert "supplementary live settings file" in result.stderr
    assert "ACL grants" in result.stderr
    assert str(root) not in result.stderr
    assert "HMC_PASSWORD" not in result.stderr
    assert not list(output.iterdir())


def test_private_output_refuses_a_case_alias_inside_candidate(tmp_path):
    import run_release_window as command

    root = tmp_path / "candidate"
    root.mkdir(mode=0o700)
    alias = tmp_path / "CANDIDATE"
    if not alias.exists() or not alias.samefile(root):
        pytest.skip("filesystem has no case alias for the candidate")
    with pytest.raises(command.WindowError):
        command.private_directory(alias, root)


def test_deep_plan_json_refuses_without_traceback_or_phase_output(window):
    root, plan, output, _ = window
    plan.write_text("[" * 3000 + "0" + "]" * 3000)
    result = invoke(window, "--dry-run")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Traceback" not in result.stderr
    assert str(root) not in result.stderr
    assert not list(output.iterdir())
    assert not list(root.glob("test-results-*.json"))


@pytest.fixture
def directed(window, tmp_path, monkeypatch):
    from argparse import Namespace

    import run_release_window as command
    from live_test import private_files

    root, claims, output, env = window
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HMC_NETBOOT_SERVER_ALLOWLIST", "192.0.2.10")
    monkeypatch.chdir(root)
    monkeypatch.setattr(private_files, "validate_deployed_candidate", lambda _: None)
    directory = tmp_path.resolve() / ".hmcpctl-netboot-evidence" / "single-use"
    directory.mkdir(mode=0o700, parents=True)
    path = directory / "fixture.json"
    fixture = {
        "commit": git(root, "rev-parse", "HEAD"),
        "tree": git(root, "rev-parse", "HEAD^{tree}"),
        "host": env["HMC_HOST"],
        "system": "11111111-1111-4111-8111-111111111111",
        "partition": "22222222-2222-4222-8222-222222222222",
        "vios": "33333333-3333-4333-8333-333333333333",
        "vios_name": "vios",
        "profile_uuid": "44444444-4444-4444-8444-444444444444",
        "profile_name": "boot",
        "disk": "disk",
        "mapping_id": "vhost0/vtscsi0",
        "nic_slot": 2,
        "scsi_slot": 3,
        "vlan": 1,
        "netboot": {
            "adapter_mac": "02:00:00:00:00:01",
            "ip_address": "192.0.2.4",
            "server_ip_address": "192.0.2.10",
            "gateway": "192.0.2.1",
            "subnet_mask": "255.255.255.0",
        },
        "initial_assignment": "fedora",
        "release_selection": "centos_9le_stream",
        "first_use_attested": True,
        "exclusive_custody_attested": True,
        "interface": "net0",
        "interactive_install": True,
    }
    private_files.write(path, fixture, fresh=True)
    with (root / ".env").open("a") as stream:
        stream.write(
            f"LIVE_TEST_NETBOOT_FIXTURE={path}\n"
            "LIVE_TEST_PARTITION_PROFILE_TARGET=disposable\n"
            "LIVE_TEST_PARTITION_PROFILE_WRITER_WINDOW=true\n"
            "LIVE_TEST_PARTITION_PROFILE_MEMORY_MIB=512\n"
        )
    selected = json.loads(claims.read_text())
    selected["arms"] = ["lpar-netboot", "partition-profiles"]
    claims.write_text(json.dumps(selected))

    def prepare():
        return (
            command.prepare(Namespace(plan=claims)),
            path,
            command.Execution(root, output),
        )

    return prepare


@pytest.mark.parametrize(
    ("setting", "before", "after"),
    [
        ("HMC_VERIFY_SSL", "true", "false"),
        ("HMC_SSH_VERIFY_HOST_KEY", "true", "false"),
        ("HMC_PORT", "443", None),
        ("HMC_CERT_FINGERPRINT", ":".join(["ba"] * 32), None),
        ("HMC_CA_BUNDLE", "approved.pem", "changed.pem"),
        ("HMC_TRUST_SYSTEM_STORE", "true", "false"),
        ("SSL_CERT_FILE", "approved.pem", "changed.pem"),
        ("SSL_CERT_DIR", "approved-certs", "changed-certs"),
    ],
)
def test_named_release_arms_bind_effective_connection(
    directed, monkeypatch, tmp_path, window, setting, before, after
):
    import run_release_window as command

    for key in (
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HMC_CA_BUNDLE",
        "HMC_CERT_FINGERPRINT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HMC_VERIFY_SSL", "true")
    monkeypatch.setenv("HMC_PASSWORD", "offline-private-value")
    monkeypatch.setenv(setting, before)
    reviewed, _, _ = directed()
    assert "offline-private-value" not in json.dumps(reviewed["authorization"])
    approval = tmp_path / "authorization.json"
    approval.write_text(
        json.dumps(dict(reviewed["authorization"], authorized=True, vios_access=True))
    )
    command.authorize(reviewed, approval)
    if after is None:
        monkeypatch.delenv(setting)
    else:
        monkeypatch.setenv(setting, after)
    changed, _, _ = directed()
    with pytest.raises(
        command.WindowError, match="authorization does not exactly match"
    ):
        command.authorize(changed, approval)
    for arm in reviewed["authorization"]["arms"]:
        with pytest.raises(command.WindowError, match="configuration changed"):
            command._command(arm, reviewed)
    _, claims, output, _ = window
    monkeypatch.setattr(
        command.Execution, "run", lambda *a, **kw: pytest.fail("unexpected phase")
    )
    assert (
        command.main(
            [
                "--plan",
                str(claims),
                "--output-dir",
                str(output),
                "--authorization",
                str(approval),
            ]
        )
        == 2
    )
    assert not list(output.iterdir())


def test_profile_window_requires_real_schema_version(directed, monkeypatch):
    monkeypatch.setenv("HMC_SCHEMA_VERSION", "(not set)")
    with pytest.raises(ValueError, match="HMC_SCHEMA_VERSION"):
        directed()


def test_named_release_arms_prepare_without_hardware_and_bind_both_targets(
    directed, monkeypatch
):
    import run_release_window as command

    plan, path, execution = directed()
    authorization = plan["authorization"]
    assert authorization["arms"] == ["partition-profiles", "lpar-netboot"]
    assert not authorization["vios_access"] and not authorization["authorized"]
    assert not execution.phases
    assert sorted(path.parent.iterdir()) == [path]
    boundary = authorization["mutation_boundary"]
    assert "disposable" in str(boundary["partition-profiles"])
    assert "partition-profiles-core" in str(boundary["partition-profiles"])
    assert "memory" not in str(boundary["partition-profiles"])
    assert "192.0.2.10" in str(boundary["lpar-netboot"])
    settings = Path(".env")
    settings.write_text(settings.read_text().replace("disposable", "different"))
    with pytest.raises(command.WindowError):
        command._command("partition-profiles", plan)
    settings.write_text(settings.read_text().replace("WINDOW=true", "WINDOW=false"))
    with pytest.raises(ValueError):
        command._command("partition-profiles", plan)
    original = json.loads(path.read_text())
    for key, value in (("commit", "f" * 40), ("vlan", 2), ("host", "foreign.test")):
        path.write_text(json.dumps({**original, key: value}))
        with pytest.raises(ValueError):
            command._command("lpar-netboot", plan)
    path.write_text(json.dumps(original))
    path.with_name("results-observations.json").touch()
    with pytest.raises(ValueError):
        command._command("lpar-netboot", plan)


@pytest.mark.parametrize(
    "fault",
    [
        "",
        "preflight",
        "arm",
        "restoration",
        "cancel",
        "recovery",
        "inactive",
        "inactive-error",
        "restored-error",
        "noninteractive",
    ],
)
def test_named_window_keeps_private_results_and_recovers_before_operator_power_change(
    directed, monkeypatch, fault
):
    import pty

    import run_release_window as command

    plan, path, execution = directed()
    plan["systems"] = []
    calls = {}
    master, slave = pty.openpty()

    def confirm(execution, prompt, token):
        if fault == token.lower() + "-error":
            raise OSError("terminal closed")
        return True

    if fault.endswith("-error"):
        monkeypatch.setattr(command, "_confirm", confirm)

    def run(label, args, **options):
        if label.endswith("-recovery"):
            result = Path(args[args.index("--results") + 1])
            _write_group_report(
                result,
                command._release_group(label.removesuffix("-recovery")),
                plan["authorization"]["candidate"],
            )
            if label == "partition-profiles-recovery":
                result.with_name(
                    "test-results-partition-profiles-core-recovery.json"
                ).write_text("profile receipt")
        calls[label] = args
        if label == "lpar-netboot-arm":
            if fault == "cancel":
                execution.interrupt()
            os.write(master, b"NO\n" if fault == "restoration" else b"RESTORED\n")
        if label == "lpar-netboot-recovery":
            assert options["recovery"]
            os.write(master, b"NO\n" if fault == "inactive" else b"INACTIVE\n")
        return label != f"lpar-netboot-{fault}"

    monkeypatch.setattr(execution, "run", run)
    with os.fdopen(master, "wb"), os.fdopen(slave, "r") as terminal:
        if fault == "noninteractive":
            with pytest.raises(command.WindowError):
                command.run_window(plan, execution)
            assert not calls
            return
        monkeypatch.setattr(sys, "stdin", terminal)
        if fault.endswith("-error"):
            with pytest.raises(OSError, match="terminal closed"):
                command.run_window(plan, execution)
        else:
            assert command.run_window(plan, execution) is (not fault)
    assert calls["partition-profiles-arm"] == [
        "scripts/live_profiles.py",
        "--core",
    ]
    assert calls["partition-profiles-preflight"][-1] == "partition-profiles-core"
    assert (
        Path(calls["partition-profiles-recovery"][-1]).name
        == "test-results-partition-profiles-core.json"
    )
    assert (
        execution.output / "partition-profiles-receipt.json"
    ).read_text() == "profile receipt"
    assert list(calls)[:6] == [
        "partition-profiles-preflight",
        "partition-profiles-arm",
        "partition-profiles-recovery",
        "partition-profiles-evidence",
        "partition-profiles-matrix",
        "lpar-netboot-preflight",
    ]
    if fault == "preflight":
        assert len(calls) == 6
        return
    _check_netboot_handoff(execution, fault, calls)
    result = path.with_name("results.json")
    assert calls["lpar-netboot-arm"] == [
        "scripts/live_lpar_netboot.py",
        "--results-file",
        result,
    ]
    assert calls["lpar-netboot-recovery"] == [
        "scripts/live_test_recovery.py",
        "--results",
        result,
    ]
    if fault:
        assert len(calls) == 8
    else:
        assert (
            calls["lpar-netboot-evidence"][1]
            == calls["lpar-netboot-matrix"][2]
            == result
        )
        assert list(calls)[-1] == "candidate-coverage"


def _check_netboot_handoff(execution, fault, calls):
    outcome = json.loads((execution.output / "lpar-netboot-attempt.json").read_text())
    assert (execution.output / "lpar-netboot-results.json").exists()
    if fault in ("restored-error", "inactive-error", "inactive"):
        assert outcome["recovered"] and not outcome["inactive"]
        assert outcome["restored"] is (None if fault == "restored-error" else True)
        assert "lpar-netboot-evidence" not in calls


def test_dlpar_attempt_passes_same_binding_to_finally_recovery(tmp_path, monkeypatch):
    import run_release_window as command

    result = tmp_path / "results.json"
    digest = ["--dlpar-sha256", "c" * 64]
    calls = []

    def child(label, arguments, **kwargs):
        calls.append((label, arguments))
        return not label.endswith("-arm")

    execution = command.Execution(tmp_path, tmp_path)
    monkeypatch.setattr(execution, "run", child)
    monkeypatch.setattr(
        command,
        "_command",
        lambda *_: (
            result,
            ["scripts/live_lpar_config.py", "--results-file", result],
            digest[1],
        ),
    )
    result.with_name("recovery.json").write_text("held")
    assert command._attempt("lpar-config", {}, execution) is None
    assert (tmp_path / "lpar-config-receipt.json").read_text() == "held"
    assert [label for label, _ in calls] == [
        "lpar-config-preflight",
        "lpar-config-arm",
        "lpar-config-recovery",
    ]
    assert [args[-2:] for _, args in calls] == [digest] * 3


def test_dlpar_release_authorization_and_drift(window, tmp_path, monkeypatch):
    from argparse import Namespace

    import run_release_window as command
    from live_test import private_files
    from test_live_running_guest import fixture_data, guest_file

    root, claims, output, env = window
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HMC_PORT", "443")
    monkeypatch.chdir(root)
    monkeypatch.setattr(private_files, "validate_deployed_candidate", lambda _: None)
    selected = json.loads(claims.read_text())
    selected["arms"] = ["storage", "vmedia", "network", "round2", "lpar-config"]
    claims.write_text(json.dumps(selected))
    with pytest.raises(ValueError):
        command.prepare(Namespace(plan=claims))
    path = guest_file(tmp_path)
    f = fixture_data(selected["candidate"]) | {
        "host": env["HMC_HOST"],
        "tree": git(root, "rev-parse", "HEAD^{tree}"),
    }
    private_files.write(path, f)
    settings = root / ".env"
    settings.write_text(
        settings.read_text().replace("example-lt-609-system", "sys-R1")
        + f"LIVE_TEST_DLPAR_FIXTURE={path}\n"
    )
    _approve_network(settings)
    _iso(settings, claims.with_name("live.iso"))
    claims.with_name("live.iso").write_bytes(b"iso")
    reviewed = command.prepare(Namespace(plan=claims))
    assert reviewed["authorization"]["arms"] == [
        "round2",
        "network",
        "lpar-config",
        "storage",
        "vmedia",
    ]
    boundary = str(reviewed["authorization"]["mutation_boundary"]["lpar-config"])
    assert all(
        token in boundary
        for token in (
            "source-R1",
            f["uuid"],
            f["system_uuid"],
            "2048",
            "2304",
            "2.00",
            "2.10",
            "four writes",
        )
    )
    assert "SMS" not in boundary and "no other partition" not in boundary
    assert "dedicated" not in boundary and "rename" not in boundary
    assert "pending boot order" in boundary
    assert sorted(path.parent.iterdir()) == [path]
    result, arguments, digest = command._command("lpar-config", reviewed)
    assert result == path.with_name("results.json")
    assert arguments == ["scripts/live_lpar_config.py", "--results-file", result]
    assert digest in boundary
    private_files.write(path, f | {"target_mib": 2560})
    execution = command.Execution(root, output)
    with pytest.raises(command.WindowError):
        command._attempt("lpar-config", reviewed, execution)
    assert not execution.phases


def test_core_storage_release_boundary(window, monkeypatch):
    from argparse import Namespace
    from dataclasses import replace

    import live_test_preflight as preflight
    import run_release_window as command

    root, claims, output, env = window
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(root)
    selected = json.loads(claims.read_text())
    selected["arms"] = ["storage"]
    claims.write_text(json.dumps(selected))
    config = replace(
        live_config.LiveTestConfig.from_env_file(),
        scratch_pv_name="hdisk9",
        scratch_vg_name="hpvg12345678",
        lp3_name="client",
        system_name="sys-A",
        protected_lpar_names=("vios",),
        vdisk_volume_group_name="data",
    )
    monkeypatch.setattr(live_config.LiveTestConfig, "from_env_file", lambda: config)
    prepared = command.prepare(Namespace(plan=claims))
    boundary = prepared["authorization"]["mutation_boundary"]["storage"]
    assert "storage-core" in str(boundary)
    assert "ST42" not in str(boundary) and "hdisk9" not in str(boundary)
    assert config.lp3_name in str(boundary) and config.vdisk_volume_group_name in str(
        boundary
    )
    assert all(
        item in str(boundary)
        for item in preflight.arm_verdicts(config, "storage-core")[0].mutates
    )
    assert preflight.main(["--group", "storage-core", "--skip-hardware"]) == 0

    execution = command.Execution(root, output)
    calls = []

    def run(label, arguments, *, recovery=False):
        calls.append((arguments, recovery))
        return label != "storage-arm"

    monkeypatch.setattr(execution, "run", run)
    assert command._attempt("storage", prepared, execution) is None
    result = root / "test-results-storage-core.json"
    assert calls == [
        (["scripts/live_test_preflight.py", "--group", "storage-core"], False),
        (["scripts/live_storage.py", "--core"], False),
        (["scripts/live_test_recovery.py", "--results", result], True),
    ]
    monkeypatch.setattr(
        live_config.LiveTestConfig,
        "from_env_file",
        lambda: replace(config, lp3_name="other"),
    )
    with pytest.raises(command.WindowError, match="authorization"):
        command._command("storage", prepared)
    result.with_name("test-results-storage-core-observations.json").symlink_to(result)
    with pytest.raises(command.WindowError, match="prior"):
        command.prepare(Namespace(plan=claims))


@pytest.mark.parametrize(
    ("arm", "script"),
    [
        ("dedicated", "live_dedicated.py"),
        ("lpar-power", "live_lpar_power.py"),
        ("vmedia", "live_vmedia.py"),
    ],
)
def test_the_window_runs_only_the_core_route(tmp_path, monkeypatch, arm, script):
    import run_release_window as command

    execution = command.Execution(tmp_path, tmp_path)
    calls = []

    def run(label, arguments, *, recovery=False):
        calls.append((arguments, recovery))
        return label != f"{arm}-arm"

    monkeypatch.setattr(execution, "run", run)
    assert command._attempt(arm, {"root": tmp_path}, execution) is None
    result = tmp_path / f"test-results-{arm}-core.json"
    assert calls == [
        (["scripts/live_test_preflight.py", "--group", f"{arm}-core"], False),
        ([f"scripts/{script}", "--core"], False),
        (["scripts/live_test_recovery.py", "--results", result], True),
    ]


@pytest.mark.parametrize(
    "fault",
    [
        "later",
        "cancel",
        "unsafe",
        "compare",
        "evidence",
        "matrix",
        "partial",
        "changed",
        "wrong-commit",
        "capture",
        "empty",
        "incomplete",
        "missing",
        "ok",
    ],
)
def test_group_proof(tmp_path, monkeypatch, fault):
    import run_release_window as command

    output = tmp_path / "private"
    output.mkdir()
    execution = command.Execution(tmp_path, output)
    events = []
    candidate = "a" * 40
    plan = {
        "root": tmp_path,
        "systems": [],
        "plan_path": tmp_path / "plan",
        "authorization": {"arms": ["round2", "sriov"], "candidate": candidate},
    }
    monkeypatch.setattr(
        command, "git", lambda _, *args: candidate if args[0] == "rev-parse" else ""
    )
    comparisons = []
    result = tmp_path / "test-results-round2-core.json"

    def run(label, args, **options):
        events.append(label)
        if label.startswith("baseline-"):
            if args[1] == "compare":
                comparisons.append(tuple(args[2:]))
            else:
                _write_system_snapshot(Path(args[args.index("--output") + 1]))
        if label.endswith("-arm"):
            arm = command._release_group(label.removesuffix("-arm"))
            path = tmp_path / f"test-results-{arm}.json"
            if fault == "later" and arm == "sriov":
                path.write_text("failed partial")
                return False
            _write_group_report(path, arm, candidate, fault)
        if options.get("recovery") is not True and execution.cancelled:
            pytest.fail("started new work after cancellation")
        if label == "round2-recovery" and fault == "cancel":
            execution.interrupt()
        if label == "round2-matrix" and fault == "changed":
            result.write_text("{}")
        if label == "round2-recovery" and fault == "unsafe":
            return False
        if label == "sriov-recovery" and fault == "later":
            return False
        return label not in {f"round2-{fault}", f"baseline-0-round2-{fault}"}

    monkeypatch.setattr(execution, "run", run)
    if fault == "capture":
        (output / "round2-results.json").touch()
    if fault in ("compare", "ok", "later"):
        plan["systems"] = ["test"]
    if fault in ("capture", "changed"):
        with pytest.raises((FileExistsError, command.WindowError)):
            command.run_window(plan, execution)
    else:
        assert command.run_window(plan, execution) is (fault == "ok")
        assert (output / "round2-results.json").read_bytes() == result.read_bytes()
        if fault != "missing":
            assert (output / "round2-observations.json").read_bytes() == (
                tmp_path / "test-results-round2-core-observations.json"
            ).read_bytes()
    if fault in ("ok", "later"):
        arms = ["round2"] if fault == "later" else ["round2", "sriov"]
        assert comparisons == [
            (output / "baseline-0-before.json", output / f"baseline-0-{arm}-after.json")
            for arm in arms
        ]
        assert all(p.exists() for pair in comparisons for p in pair)
        assert (
            events.index("baseline-0-round2-compare")
            < events.index("round2-matrix")
            < events.index("sriov-preflight")
        )
    else:
        assert "sriov-preflight" not in events
    if fault == "later":
        assert (output / "sriov-results.json").read_text() == "failed partial"
    if fault == "cancel":
        assert events[-1] == "round2-matrix"
    if fault == "unsafe":
        assert events[-1] == "round2-recovery"
    assert ("candidate-coverage" in events) == (fault == "ok")


def test_group_proof_cli(window, tmp_path):
    import hardware_matrix

    enable_boundaries(window, tmp_path)
    auth = approval(window, tmp_path)
    window[3]["STUB_CANCEL_RECOVERED"] = "yes"
    result = invoke(window, "--authorization", str(auth))
    report, output = summary(window)
    assert result.returncode != 0 and report["interrupted"]
    assert json.loads((output / "inputs.json").read_text())[
        "grant_sha256"
    ] == hardware_matrix.digest(json.loads(auth.read_text()))
    assert (
        "diagnostic PRIVATE-CHILD-MARKER"
        in (output / "round2-results.json").read_text()
    )
    assert (output / "round2-results.json").read_bytes() == (
        window[0] / "test-results-round2-core.json"
    ).read_bytes()
    record = json.loads((output / "round2-attempt.json").read_text())
    assert record["recovered"]
    assert record.get("window") == str(output)
    assert (
        record["recovery_inputs"]["results"] == record["files"]["round2-results.json"]
    )
    assert record["files"]["round2-recovery.log"]
    for name in ("round2-matrix.json", "round2-evidence.md"):
        assert "PRIVATE-CHILD-MARKER" not in (output / name).read_text()
    assert not (output / "candidate-coverage.json").exists()


def test_markdown_separates_diagnostics(tmp_path):
    import run_release_window as command

    execution = command.Execution(tmp_path, tmp_path)
    assert execution.run(
        "proof",
        ["-c", "import sys;print('good');print('secret',file=sys.stderr)"],
        markdown=True,
    )
    assert (tmp_path / "proof.md").read_text().strip() == "good"
    assert (tmp_path / "proof.log").read_text().strip() == "secret"


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "oversize"])
def test_refuse_unsafe_raw_copy(tmp_path, kind):
    import run_release_window as command

    original = tmp_path / "source"
    output = tmp_path / "private"
    output.mkdir()
    result = tmp_path / "test-results-round2-core.json"
    original.write_text("private")
    if kind == "symlink":
        result.symlink_to(original)
    elif kind == "hardlink":
        result.hardlink_to(original)
    else:
        with result.open("xb") as stream:
            stream.truncate(16 * 1024 * 1024 + 1)
    execution = command.Execution(tmp_path, output)
    execution.run = lambda *args, **kwargs: True
    with pytest.raises(command.WindowError):
        command._attempt("round2", {"root": tmp_path}, execution)
    assert not (output / "round2-results.json").exists()
    assert not json.loads((output / "round2-attempt.json").read_text())[
        "proof_complete"
    ]


@pytest.mark.asyncio
async def test_group_handoff(tmp_path, monkeypatch, mock_hmc):
    import run_release_window as window
    from conftest import make_config
    from live_test.arms import product_netboot as arm
    from lpar import test_netboot as boot

    assert hasattr(window, "_verify_handoff")
    directory = tmp_path.resolve()
    path = directory / "fixture.json"
    events = []
    cfg = make_config(netboot_server_allowlist=boot.SERVER)
    fixture = boot._st77_fixture(arm, cfg, path)
    routes = boot._st77_http(arm, mock_hmc, directory, events, "")
    boot._st77_inventory_and_operator(
        arm, monkeypatch, fixture, directory, events, routes, ""
    )
    boot._st77_passive_console(monkeypatch, events, routes, "")
    state = boot._st77_state(arm, cfg, path, events, "")
    await arm.exercise_product_netboot(None, state)
    boot._assert_st77_recovery(
        arm, cfg, fixture, directory, state.results, routes[-1], ""
    )
    doc = {
        "results": state.results,
        "hmc": arm.hmc_identity(cfg),
        "run": {"tested_commit": fixture.commit},
        "config": {"netboot_fixture": str(path)},
    }
    record = {"restored": True, "inactive": True, "recovered": True}
    window._verify_handoff(directory, doc, record)
    for original in list(directory.iterdir()):
        alias = directory / "alias"
        alias.hardlink_to(original)
        try:
            with pytest.raises(ValueError):
                window._verify_handoff(directory, doc, record)
            if original.name.startswith("switch-"):
                renamed = original.rename(directory / original.name.upper())
                try:
                    with pytest.raises((OSError, ValueError)):
                        window._verify_handoff(directory, doc, record)
                finally:
                    renamed.rename(original)
        finally:
            alias.unlink()
    for field in record:
        with pytest.raises(ValueError):
            window._verify_handoff(directory, doc, record | {field: False})
    for name in (
        "fixture.json",
        "fixture.json.attempt",
        "passive-console.json",
        "switch-restoration.json",
        "switch-accepted.json",
    ):
        file = directory / name
        saved = file.read_bytes()
        file.unlink()
        with pytest.raises((OSError, ValueError)):
            window._verify_handoff(directory, doc, record)
        arm.private_files.write(str(file), {"attempt": "other"}, fresh=True)
        with pytest.raises((OSError, ValueError)):
            window._verify_handoff(directory, doc, record)
        file.write_bytes(saved)
    with pytest.raises(ValueError):
        window._verify_handoff(directory, doc | {"results": state.results[:-1]}, record)
