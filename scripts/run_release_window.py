"""Run one explicitly authorized release window and retain private phase evidence."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import selectors
import signal
import stat
import subprocess  # nosec B404 # Call sites document execution authority.
import sys
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hardware_matrix
import live_test_preflight as preflight
from capability_evidence import schema as capability_schema
from live_test import (
    baseline,
    cli,
    evidence,
    network_target,
    private_files,
    profile_evidence,
    runner,
)
from live_test import config as live_config
from live_test.arms import (
    dedicated_pcie,
    lpar_power,
    network,
    partition_profiles,
    product_netboot,
    running_guest,
    vmedia,
)
from live_test.arms.storage_lifecycle import CORE_GROUP, CORE_RESULT
from live_test.capture import inside_work_tree

from hmcpctl.client import _tls
from hmcpctl.config import HMCConfig
from hmcpctl.errors import HMCCLIError

ARMS = {
    name: f"live_{name.replace('-', '_')}.py"
    for name in (
        "round2",
        "network",
        "lpar-config",
        "storage",
        "vmedia",
        "sriov",
        "dedicated",
        "bare-cec",
        "profiles",
        "users",
        "vios-backup",
        "pcm",
        "lpar-power",
        "logical-workflow",
    )
}
ARMS["partition-profiles"] = "live_profiles.py"
ARMS["lpar-netboot"] = "live_lpar_netboot.py"
VIOS_ARMS = {
    "lpar-netboot",
    "round2",
    "vmedia",
    "sriov",
    "profiles",
    "vios-backup",
    "network",
    "storage",
    "lpar-power",
    "logical-workflow",
}
MAX_LOG = 8 * 1024 * 1024
GRACE = 5.0


class WindowError(ValueError):
    """A safe operator-facing refusal, with no raw child or configuration output."""


def git(root: Path, *arguments: str) -> str:
    # Fixed repository queries inspect the physical candidate, not inherited routing.
    result = subprocess.run(  # nosec B603, B607
        ["git", "-C", str(root), *arguments],
        env={
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        },
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise WindowError("repository check failed; inspect the candidate checkout")
    return result.stdout.strip()


def read_json(path: Path, limit: int) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise WindowError("duplicate JSON keys are not allowed")
        return result

    with path.open("rb") as stream:
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise WindowError("input exceeds the supported size")
    try:
        return json.loads(content, object_pairs_hook=unique)
    except RecursionError as error:
        raise WindowError(
            "JSON nesting exceeds the supported depth; select a bounded input"
        ) from error


def require_observation_configuration() -> None:
    remedy = (
        "Set both LIVE_TEST_ENV_HMC_RELEASE and LIVE_TEST_ENV_HARDWARE_FAMILY "
        "to valid observation tokens in the supplementary live settings file"
    )
    try:
        environment = evidence.read_environment()
    except ValueError as error:
        raise live_config.LiveInputError(remedy) from error
    if environment is None:
        raise live_config.LiveInputError(remedy)
    if not capability_schema.matches(
        capability_schema.SCHEMA_VERSION, runner.env_var_value("HMC_SCHEMA_VERSION")
    ):
        raise live_config.LiveInputError(
            "Set HMC_SCHEMA_VERSION to V<n>_<n>[_<n>...] before a release window"
        )


def _network_approval(settings: Mapping[str, Any]) -> str:
    """The authorization entry for the approved target in these live settings."""
    target = network.core_target(
        settings["network_target_json"], settings["system_name"], settings["lp3_name"]
    )
    return f"approved network target {target.model_dump_json()}"


def _release_binding(
    arm: str, config: live_config.LiveTestConfig, hmc: HMCConfig, candidate: str
) -> tuple[Path, str, str | None]:
    if arm == network.GROUP:
        return Path(network.CORE_RESULT), _network_approval(vars(config)), None
    trust, source = _tls.trust_source(hmc)
    fallback = hmc.port == 443 and "port" not in hmc.model_fields_set
    connection = (
        f"{hmc.host}:{hmc.port} account {hmc.user}, fallback_12443={fallback}, "
        f"verify_ssl={hmc.verify_ssl}, ssh_verify_host_key={hmc.ssh_verify_host_key}, "
        f"TLS trust={trust} sha256={hashlib.sha256(source.encode()).hexdigest()}"
    )
    if arm == "storage":
        runner._prepare_selection(None, CORE_GROUP, CORE_RESULT)
        targets = preflight.arm_verdicts(config, CORE_GROUP)[0].mutates
        return Path(CORE_RESULT), f"{connection}, {', '.join(targets)}", None
    if arm == "lpar-config":
        fixture, digest = running_guest.bind(config, hmc)
        if fixture["commit"] != candidate:
            raise WindowError("ST39 fixture must match the release candidate")
        return (
            running_guest.fresh(config),
            (
                f"{connection}, agent {hmc.agent_id or 'hmcpctl'}, system {fixture['system_name']} {fixture['system_uuid']}, "
                f"exclusive disposable running AIX/Linux guest {fixture['name']} {fixture['uuid']} ID {fixture['partition_id']}, "
                f"memory {fixture['original_mib']} to {fixture['target_mib']} MiB and restore, then "
                f"shared units {fixture['original_units']} to {fixture['target_units']} and restore, "
                f"four writes maximum, no force or power, manual recovery on uncertainty. SHA256 {digest}"
            ),
            digest,
        )
    if arm == "partition-profiles":
        partition_profiles.configured(config, core=True)
        runner.validate_profile_settings(
            partition_profiles.CORE_GROUP, evidence.read_environment()
        )
        runner._prepare_selection(
            None, partition_profiles.CORE_GROUP, partition_profiles.CORE_RESULT
        )
        return (
            Path(partition_profiles.CORE_RESULT),
            f"{connection}, agent {hmc.agent_id or 'hmcpctl'}, {partition_profiles.boundary(config)}",
            None,
        )
    path = Path(config.netboot_fixture)
    fixture = product_netboot.fixture(config.netboot_fixture)
    if (
        inside_work_tree(path)
        or fixture.commit != candidate
        or fixture.host != hmc.host
        or str(fixture.netboot.server_ip_address)
        not in hmc.netboot_server_allowlist.split(",")
    ):
        raise WindowError("verify the candidate, HMC and permitted netboot server")
    result = path.parent / "results.json"
    evidence.validate_netboot_destination(None, arm, str(result))
    for dest in (
        result,
        Path(evidence.observations_path(str(result))),
        Path(str(path) + ".attempt"),
        path.parent / "passive-console.json",
    ):
        private_files.private_path(dest, fresh=True)
    return (
        result,
        (
            f"{connection}, system {config.system_name} {fixture.system}, "
            f"LPAR {config.lp3_name} {fixture.partition}, VIOS {fixture.vios}, "
            f"one directed boot from {fixture.netboot.server_ip_address} with exclusive custody, "
            f"fixture {path} SHA256 {hardware_matrix.digest(fixture.model_dump(mode='json'))}. "
            "Operator restores the boot assignment and separately restores inactive state after recovery."
        ),
        None,
    )


def _release_group(arm: str) -> str:
    return {
        "round2": runner.ROUND2_CORE,
        "storage": CORE_GROUP,
        "dedicated": dedicated_pcie.CORE_GROUP,
        lpar_power.GROUP: lpar_power.CORE_GROUP,
        vmedia.GROUP: vmedia.CORE_GROUP,
        network.GROUP: network.CORE_GROUP,
        partition_profiles.GROUP: partition_profiles.CORE_GROUP,
    }.get(arm, arm)


@live_config.startup_inputs()
def prepare(args: argparse.Namespace) -> dict[str, Any]:
    root = Path.cwd().resolve()
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise WindowError("run from the candidate checkout root")
    branch = git(root, "symbolic-ref", "--short", "HEAD")
    try:
        default = git(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    except WindowError as error:
        raise WindowError(
            "origin default branch is unknown; configure origin/HEAD first"
        ) from error
    protected = {"main", "master", default.removeprefix("origin/")}
    if branch in protected or git(
        root, "status", "--porcelain", "--untracked-files=all"
    ):
        raise WindowError("use a clean non-default candidate branch")
    candidate = git(root, "rev-parse", "HEAD")
    if args.plan.is_symlink() or not args.plan.is_file():
        raise WindowError("verification plan must be a regular external file")
    plan_path = evidence._physical_destination(args.plan)
    physical_root = evidence._physical_destination(root)
    if physical_root == plan_path or physical_root in plan_path.parents:
        raise WindowError(
            "verification plan must remain outside the candidate checkout"
        )
    verification_plan = hardware_matrix.validate_plan(
        read_json(plan_path, 1024 * 1024), root, candidate
    )
    selected = set(verification_plan["arms"])
    arms = [arm for arm in ARMS if arm in selected]
    stale = {"round2", "vmedia", *arms, *map(_release_group, arms)}
    if any(
        (root / f"test-results-{arm}{suffix}.json").exists()
        or (root / f"test-results-{arm}{suffix}.json").is_symlink()
        for arm in stale
        for suffix in ("", "-observations")
    ):
        raise WindowError(
            "prior runner outputs exist; preserve them outside this attempt"
        )
    live_config.inputs(live_config.ENV_FILE)
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        if not runner._bootstrap_config():
            raise WindowError("configure the normal runner HMC environment first")
        require_observation_configuration()
        config = live_config.LiveTestConfig.from_env_file()
        if network.GROUP in selected:
            try:
                _network_approval(vars(config))
            except ValueError as error:
                # `main` prints only this type's text, which names the setting.
                raise live_config.LiveInputError(str(error)) from error
        hmc = HMCConfig()
        verdicts = [
            preflight._lpar_config_verdict(config, guest=True)
            if arm == "lpar-config"
            else preflight.arm_verdicts(config, _release_group(arm))[0]
            for arm in arms
        ]
    if any(not item.runnable for item in verdicts):
        raise WindowError("a claimed arm is not configured; run its normal preflight")
    systems = list(
        dict.fromkeys(
            [
                config.system_name,
                *(item.system_name for item in verdicts if item.system_name),
            ]
        )
    )
    boundary = {
        arm: [f"HMC {hmc.host}:{hmc.port}, account {hmc.user}", *item.mutates]
        for arm, item in zip(arms, verdicts, strict=True)
    }
    for arm in {
        "partition-profiles",
        "lpar-netboot",
        "lpar-config",
        "storage",
        network.GROUP,
    } & selected:
        _, binding, _ = _release_binding(arm, config, hmc, candidate)
        if arm in {"storage", partition_profiles.GROUP}:
            boundary[arm] = [binding]
        else:
            boundary[arm].append(binding)
    if VIOS_ARMS & selected:
        for arm in arms:
            boundary[arm].append(
                "read-only baseline of VIOS partitions on the selected systems, including mappings and volumes"
            )
    authorization = {
        "candidate": candidate,
        "verification_plan": verification_plan,
        "arms": arms,
        "mutation_boundary": boundary,
        "authorized": False,
        "vios_access": False,
    }
    return {
        "root": root,
        "plan_path": plan_path,
        "cli_coverage": cli_coverage(
            [row["operation"] for row in verification_plan["requirements"]], [], ""
        ),
        "systems": systems,
        "authorization": authorization,
    }


def cli_coverage(
    operations: Iterable[str], documents: Iterable[Mapping[str, Any]], candidate: str
) -> dict[str, str]:
    coverage = dict.fromkeys(operations, "gap: CLI not verified in this window")
    for document in documents:
        run = document.get("run", {})
        if (
            run.get("tested_commit") != candidate
            or run.get("tree_clean") is not True
            or run.get("partial") is not False
            or run.get("group") != "bare-cec"
            or run.get("subtasks") != runner.SUBTASK_GROUPS["bare-cec"]
        ):
            continue
        for row in document.get("results", []):
            recorded = row.get("cli_observation", {})
            operation = recorded.get("operation")
            observation = recorded.get("observation", {})
            if (
                operation in coverage
                and operation in cli.LABELS
                and row.get("tool") == cli.LABELS[operation]
                and row.get("subtask") == 35
                and row.get("status") == "PASS"
                and row.get("result") == "passed"
                and observation.get("result") == "passed"
                and observation.get("scenario") == cli.SCENARIO
                and observation.get("cleanup") == "not-required"
                and observation.get("assertions")
            ):
                coverage[operation] = "exercised: bare-cec CLI at candidate"
    return coverage


def authorize(plan: Mapping[str, Any], path: Path | None) -> str:
    if path is None:
        raise WindowError(
            "explicit authorization file required; inspect --dry-run first"
        )
    expected = dict(
        plan["authorization"],
        authorized=True,
        vios_access=bool(VIOS_ARMS & set(plan["authorization"]["arms"])),
    )
    supplied = read_json(path, 64 * 1024)
    if (
        supplied != expected
        or supplied.get("authorized") is not True
        or type(supplied.get("vios_access")) is not bool
    ):
        raise WindowError(
            "authorization does not exactly match this candidate and mutation boundary"
        )
    return hardware_matrix.digest(supplied)


def private_directory(path: Path, root: Path) -> Path:
    message = (
        "output must be an existing physical mode-0700 directory outside the checkout"
    )
    if (
        path.is_symlink()
        or not path.is_dir()
        or stat.S_IMODE(path.stat().st_mode) != 0o700
    ):
        raise WindowError(message)
    destination = evidence._physical_destination(path)
    candidate = evidence._physical_destination(root)
    if destination == candidate or candidate in destination.parents:
        raise WindowError(message)
    return Path(tempfile.mkdtemp(prefix="window-", dir=destination))


class Execution:
    """Sequential subprocess ownership, bounded private output, and signal handling."""

    def __init__(self, root: Path, output: Path) -> None:
        self.root, self.output = root, output
        self.cancelled = False
        self.safe = True
        self.phases: list[dict[str, Any]] = []

    def interrupt(self, *_: object) -> None:
        self.cancelled = True

    @staticmethod
    def stop(process: subprocess.Popen[bytes], sig: signal.Signals) -> None:
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError as denied:
            # Darwin can report EPERM just before the exiting leader is
            # reapable. Its exit alone does not prove the group is empty.
            if process.poll() is None:
                if sys.platform != "darwin":
                    raise
                try:
                    process.wait(timeout=0.1)
                except subprocess.TimeoutExpired:
                    raise denied from None
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                return
            raise

    def _close_child(self, process: subprocess.Popen[bytes]) -> None:
        if not self.safe:
            self.stop(process, signal.SIGKILL)
            try:
                process.wait(timeout=GRACE)
                self.safe = True
            except subprocess.TimeoutExpired:
                self.safe = False
        if process.stdout is not None:
            process.stdout.close()
        if process.stderr is not None:
            process.stderr.close()

    def run(
        self,
        label: str,
        arguments: Sequence[str | Path],
        *,
        recovery: bool = False,
        markdown: bool = False,
    ) -> bool:
        if self.cancelled and not recovery:
            return False
        path = self.output / (label + (".md" if markdown else ".log"))
        process = None
        code = 125
        truncated = False
        orphaned = False
        orchestration_error = None
        operation = "open phase log"
        try:
            with contextlib.ExitStack() as stack:
                log = stack.enter_context(path.open("xb"))
                operation = "spawn child"
                # Fixed phase scripts and ARMS entries run under the current interpreter.
                process = subprocess.Popen(  # nosec B603
                    [sys.executable, *map(str, arguments)],
                    cwd=self.root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE if markdown else subprocess.STDOUT,
                    start_new_session=True,
                )
                self.safe = False
                operation = "set up child output selector"
                with selectors.DefaultSelector() as selector:
                    assert process.stdout is not None
                    selector.register(process.stdout, selectors.EVENT_READ, log)
                    if process.stderr is not None:
                        diagnostic = stack.enter_context(
                            path.with_suffix(".log").open("xb")
                        )
                        selector.register(
                            process.stderr, selectors.EVENT_READ, diagnostic
                        )
                    written, stage, deadline = 0, 0, 0.0
                    exited = None
                    while selector.get_map() or process.poll() is None:
                        now = time.monotonic()
                        if self.cancelled and not recovery and stage == 0:
                            self.stop(process, signal.SIGINT)
                            stage, deadline = 1, now + GRACE
                        if stage and now >= deadline and process.poll() is None:
                            if stage == 3:
                                raise WindowError(
                                    "child could not be reaped; manual inspection required"
                                )
                            self.stop(
                                process,
                                signal.SIGTERM if stage == 1 else signal.SIGKILL,
                            )
                            stage, deadline = stage + 1, now + GRACE
                        if process.poll() is not None:
                            exited = exited or now
                            if now - exited > GRACE:
                                self.stop(process, signal.SIGKILL)
                                orphaned = True
                                break
                        operation = "wait for child output"
                        for key, _ in selector.select(0.1):
                            operation = "read child output"
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                continue
                            room = MAX_LOG - written
                            operation = "write phase log"
                            key.data.write(chunk[:room])
                            written += min(room, len(chunk))
                            truncated |= len(chunk) > room
                    operation = "close child output selector"
                operation = "wait for child"
                code = process.wait(timeout=GRACE)
                self.safe = True
                operation = "close phase log"
        except (OSError, subprocess.TimeoutExpired) as exc:
            code = 125
            orchestration_error = f"{operation}: {type(exc).__name__}: {exc}"[:1024]
        finally:
            if process is not None:
                self._close_child(process)
            passed = (
                code == 0
                and not truncated
                and not orphaned
                and (recovery or not self.cancelled)
            )
            self.phases.append(
                {
                    "phase": label,
                    "exit_code": code,
                    "passed": passed,
                    "output_truncated": truncated,
                    "orphaned_output": orphaned,
                    "orchestration_error": orchestration_error,
                }
            )
        return passed


def capture(
    execution: Execution, index: int, system: str, when: str, ids: Iterable[int] = ()
) -> Path:
    path = execution.output / f"baseline-{index}-{when}.json"
    argv = [
        "scripts/live_test_baseline.py",
        "capture",
        "--system",
        system,
        "--output",
        path,
    ]
    for vios in ids:
        argv.extend(["--vios-id", str(vios)])
    # Once recovery clears, finish read-only proof even if cancellation arrives.
    if not execution.run(
        f"baseline-{index}-{when}", argv, recovery=when.endswith("-after")
    ):
        raise WindowError(
            "baseline capture failed; inspect the private phase record and output"
        )
    return path


def _command(
    arm: str, plan: dict[str, Any]
) -> tuple[Path, list[str | Path], str | None]:
    arguments: list[str | Path] = ["scripts/" + ARMS[arm]]
    if arm in {"round2", "dedicated", lpar_power.GROUP, vmedia.GROUP}:
        result = f"test-results-{_release_group(arm)}.json"
        return plan["root"] / result, [*arguments, "--core"], None
    if arm not in {
        "partition-profiles",
        "lpar-netboot",
        "lpar-config",
        "storage",
        network.GROUP,
    }:
        return plan["root"] / f"test-results-{arm}.json", arguments, None
    authorization = plan["authorization"]
    if git(plan["root"], "rev-parse", "HEAD") != authorization["candidate"] or git(
        plan["root"], "status", "--porcelain", "--untracked-files=all"
    ):
        raise WindowError("check out the authorized clean candidate")
    result, binding, digest = _release_binding(
        arm,
        live_config.LiveTestConfig.from_env_file(),
        HMCConfig(),
        authorization["candidate"],
    )
    if binding not in authorization["mutation_boundary"][arm]:
        raise WindowError("arm configuration changed, obtain fresh authorization")
    if arm in {"storage", partition_profiles.GROUP, network.GROUP}:
        arguments.append("--core")
    else:
        arguments.extend(["--results-file", result])
    return plan["root"] / result, arguments, digest


def _confirm(execution: Execution, prompt: str, token: str) -> bool:
    print(f"{prompt} Type {token} to continue.", file=sys.stderr, flush=True)
    with selectors.DefaultSelector() as selector:
        selector.register(sys.stdin, selectors.EVENT_READ)
        while not execution.cancelled:
            if selector.select(0.2):
                return sys.stdin.readline().strip() == token and not execution.cancelled
    return False


def _original(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise WindowError("inspect non-regular or linked evidence")
    limit = 16 * 1024 * 1024
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise WindowError("inspect oversized evidence")
    return data


def _sources(arm: str, result: Path) -> dict[str, Path]:
    sources = {
        "results": result,
        "observations": evidence.observations_path(str(result)),
    }
    if arm == "lpar-config":
        sources["receipt"] = result.with_name("recovery.json")
    if arm == "partition-profiles":
        sources["receipt"] = result.with_name(profile_evidence.RECEIPT)
    return sources


def _retain(arm: str, result: Path, output: Path) -> dict[Path, str]:
    saved = {}
    for kind, source in _sources(arm, result).items():
        data = _original(source)
        if data is not None:
            with (output / f"{arm}-{kind}.json").open("xb") as stream:
                stream.write(data)
            saved[source] = hashlib.sha256(data).hexdigest()
    return saved


_Baselines = Sequence[tuple[int, str, Path, list[int]]]


def _compare_and_export(
    arm: str, result: Path, execution: Execution, captures: _Baselines
) -> bool:
    for index, system, before, ids in captures:
        after = capture(execution, index, system, f"{arm}-after", ids)
        if not execution.run(
            f"baseline-{index}-{arm}-compare",
            ["scripts/live_test_baseline.py", "compare", before, after],
            recovery=True,
        ):
            return False
    if not execution.run(
        f"{arm}-evidence",
        ["scripts/live_test_evidence.py", result],
        markdown=True,
        recovery=True,
    ):
        return False
    matrix = execution.output / f"{arm}-matrix.json"
    return execution.run(
        f"{arm}-matrix",
        ["scripts/hardware_matrix.py", "matrix", result, "--output", matrix],
        recovery=True,
    )


def _on_approved_target(document: Any, authorization: dict[str, Any]) -> bool:
    """Whether a network run used the target that the operator authorized."""
    try:
        approval = _network_approval(document["config"])
    except (KeyError, TypeError, ValueError):
        return False
    return approval in authorization["mutation_boundary"][network.GROUP]


def _confirm_target(result: Path, authorization: dict[str, Any]) -> bool:
    """Tell the operator when a network run's file does not show the authorized target."""
    try:
        document = read_json(result, 16 * 1024 * 1024)
    except (OSError, ValueError):
        document = None
    if _on_approved_target(document, authorization):
        return True
    print(
        f"The network results do not show the authorized {network_target.SETTING}. Do "
        "not use this attempt's evidence; find out which target the arm changed",
        file=sys.stderr,
    )
    return False


def _finish(
    arm: str,
    result: Path,
    execution: Execution,
    captures: _Baselines,
    saved: dict[Path, str],
    *,
    candidate: str,
) -> bool:
    if not _compare_and_export(arm, result, execution, captures):
        return False
    for path, digest in saved.items():
        data = _original(path)
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            raise WindowError("original evidence changed during export")
    document = read_json(result, 16 * 1024 * 1024)
    sidecar = evidence.observations_path(str(result))
    observations = read_json(sidecar, 16 * 1024 * 1024) if sidecar in saved else []
    # The matrix already checks that each observation matches a distinct row.
    passed = [row for row in document["results"] if row.get("result") == "passed"]
    expected = sum("cli_observation" not in row for row in passed)
    witnessed = sum(item["observation"]["result"] == "passed" for item in observations)
    run = document["run"]
    return (
        run["group"] == _release_group(arm)
        and run.get("tested_commit") == candidate
        and run.get("tree_clean") is True
        and run.get("partial") is False
        and bool(passed)
        and witnessed == expected
    )


def _fingerprint(path: Path) -> str | None:
    # Loss of custody must never prevent the recovery child from running.
    try:
        data = _original(path)
    except (WindowError, OSError):
        return None
    return None if data is None else hashlib.sha256(data).hexdigest()


def _input_files(systems):
    names = ["inputs.json", "verification-plan.json"]
    for index in range(len(systems)):
        names.extend(
            [f"baseline-{index}-discovery.json", f"baseline-{index}-before.json"]
        )
    return names


def _group_files(arm, result, systems):
    return [
        *(f"{arm}-{key}.json" for key in _sources(arm, result)),
        f"{arm}-recovery.log",
        f"{arm}-matrix.json",
        f"{arm}-evidence.md",
        *(f"baseline-{i}-{arm}-after.json" for i in range(len(systems))),
    ]


def _dispatch(
    arm: str,
    execution: Execution,
    arguments: list[str | Path],
    recovery: list[str | Path],
    record: dict[str, Any],
) -> None:
    try:
        record["arm_passed"] = execution.run(f"{arm}-arm", arguments)
        if arm == "lpar-netboot" and record["arm_passed"]:
            record["restored"] = _confirm(
                execution,
                "Leave the partition Running. Record switch restoration privately.",
                "RESTORED",
            )
    finally:
        if execution.safe:
            original = Path(record["original"])
            record["recovery_inputs"] = {
                name: _fingerprint(path)
                for name, path in _sources(arm, original).items()
                if name != "receipt"
            }
            record["recovered"] = execution.run(
                f"{arm}-recovery", recovery, recovery=True
            )
    if record["restored"] and record["recovered"] and not execution.cancelled:
        record["inactive"] = _confirm(
            execution,
            "Capture console events. Obtain separate authority and restore inactive state.",
            "INACTIVE",
        )


def _attempt(
    arm: str, plan: dict[str, Any], execution: Execution, captures: _Baselines = ()
) -> Path | None:
    start = len(execution.phases)
    bound = _command(arm, plan) if arm == "lpar-config" else None
    digest = []
    if bound:
        if not bound[2]:
            raise WindowError("ST39 requires explicit guest authorization")
        digest = ["--dlpar-sha256", bound[2]]
    if not execution.run(
        f"{arm}-preflight",
        ["scripts/live_test_preflight.py", "--group", _release_group(arm), *digest],
    ):
        return None
    result, arguments, _ = bound or _command(arm, plan)
    record: dict[str, Any] = {
        "original": str(result),
        "arm": arm,
        "window": str(execution.output),
        "files": {
            name: _fingerprint(execution.output / name)
            for name in _input_files(captures)
        },
        "arm_passed": False,
        "recovered": False,
        "restored": None,
        "inactive": None,
        "proof_complete": False,
    }
    try:
        try:
            _dispatch(
                arm,
                execution,
                [*arguments, *digest],
                ["scripts/live_test_recovery.py", "--results", result, *digest],
                record,
            )
        finally:
            saved = _retain(arm, result, execution.output) if execution.safe else {}
        # Also after a failed recovery, when that target may still hold the run's objects.
        approved = (
            arm != network.GROUP
            or result not in saved
            or _confirm_target(result, plan["authorization"])
        )
        if (
            record["recovered"]
            and result in saved
            and (arm != "lpar-netboot" or record["inactive"])
        ):
            record["proof_complete"] = (
                _finish(
                    arm,
                    result,
                    execution,
                    captures,
                    saved,
                    candidate=plan["authorization"]["candidate"],
                )
                and approved
            )
        if (
            record["arm_passed"]
            and record["proof_complete"]
            and not execution.cancelled
        ):
            return result
        return None
    finally:
        if execution.safe:
            record["files"].update(
                {
                    name: _fingerprint(execution.output / name)
                    for name in _group_files(arm, result, captures)
                }
            )
        with (execution.output / f"{arm}-attempt.json").open("x") as stream:
            json.dump(
                {
                    **record,
                    "interrupted": execution.cancelled,
                    "phases": execution.phases[start:],
                },
                stream,
            )


@dataclass(frozen=True)
class Attempt:
    """Original pins and independent readings supplied under operator custody."""

    arm: str
    window: Path
    original: Path
    grant_sha256: str
    attempt_sha256: str
    before: dict
    after: dict
    effects_clear: bool
    unavailable_rows: frozenset[int] = frozenset()


@dataclass(frozen=True)
class GroupAssessment:
    """Ordered attempt reasons survive later passes and aggregate holds."""

    eligible: bool
    reasons: frozenset[str]
    attempts: tuple[frozenset[str], ...]


def _require_proof(condition: object) -> None:
    if not condition:
        raise WindowError(
            "reconcile the original private attempt and independent readings"
        )


def _verify_handoff(directory: Path, document: dict, record: dict) -> None:
    from live_test import netboot_handoff
    from live_test.arms import netboot_jobs

    _require_proof(
        all(record[key] is True for key in ("restored", "recovered", "inactive"))
    )
    with contextlib.redirect_stdout(io.StringIO()):
        facts = product_netboot.recovery_input(document, directory)
    _require_proof(
        facts.witnessed
        and not facts.error
        and facts.restoration == "restored"
        and facts.console_release == "verified"
        and facts.guest_result in product_netboot.WITNESSED
        and facts.directed_intent
        and "directed" in facts.receipts
    )
    source = next(
        row["data"]
        for row in document["results"]
        if row["tool"] == product_netboot.BASELINE and row["subtask"] == 77
    )
    fixture = Path(document["config"]["netboot_fixture"])
    _require_proof(fixture.parent == directory and fixture == fixture.resolve())
    receipt = private_files.private_path(Path(str(fixture) + ".attempt"))
    with netboot_handoff._private_directory(directory) as fd:
        request = netboot_handoff._read(fd, netboot_handoff.REQUEST)
    for path in (
        fixture,
        receipt,
        directory / "passive-console.json",
        directory / netboot_handoff.REQUEST,
        directory / netboot_handoff.ACCEPTED,
        directory / netboot_handoff._response_name(request["challenge"]),
        directory / "switch-restoration.json",
    ):
        _require_proof(path.lstat().st_nlink == 1)
    _require_proof(
        hardware_matrix.load(receipt)
        == {"attempt": source["attempt"], "binding": netboot_jobs.binding(source)}
    )
    _require_proof(
        product_netboot.Fixture.model_validate(
            hardware_matrix.load(private_files.private_path(fixture))
        )
        == facts.fixture
    )


def _verify_files(
    root: Path, attempt: Attempt, systems: list, reasons: set
) -> tuple[dict, dict]:
    arm, result, directory = attempt.arm, attempt.original, attempt.window
    _require_proof(
        arm in ARMS
        and directory == evidence._physical_destination(directory)
        and directory.is_dir()
        and directory.stat().st_uid == os.getuid()
        and stat.S_IMODE(directory.stat().st_mode) == 0o700
        and root != directory
        and root not in directory.parents
    )
    if arm in {"lpar-config", "lpar-netboot"}:
        _require_proof(result.name == "results.json" and root not in result.parents)
    else:
        _require_proof(result == root / f"test-results-{_release_group(arm)}.json")
    path = directory / f"{arm}-attempt.json"
    _require_proof(
        attempt.attempt_sha256 and _fingerprint(path) == attempt.attempt_sha256
    )
    record = hardware_matrix.load(path)
    _require_proof(
        record["arm"] == arm
        and record["window"] == str(directory)
        and record["original"] == str(result)
    )
    # Read failures from the pinned copy even if a later phase or the original is lost.
    copy = directory / f"{arm}-results.json"
    expected = record["files"][copy.name]
    _require_proof(expected and _fingerprint(copy) == expected)
    document = hardware_matrix.load(copy)
    _failures(attempt, document, reasons)
    _require_proof(result == evidence._physical_destination(result))
    names = _input_files(systems) + _group_files(arm, result, systems)
    for name in names:
        digest = record["files"][name]
        _require_proof(digest and _fingerprint(directory / name) == digest)
    for key, source in _sources(arm, result).items():
        expected = record["files"][f"{arm}-{key}.json"]
        _require_proof(_fingerprint(source) == expected)
        if key != "receipt":
            _require_proof(record["recovery_inputs"][key] == expected)
    return record, document


def _verify_phases(arm: str, record: dict, systems: list) -> None:
    labels = [f"{arm}-preflight", f"{arm}-arm", f"{arm}-recovery"]
    for i in range(len(systems)):
        labels.extend([f"baseline-{i}-{arm}-after", f"baseline-{i}-{arm}-compare"])
    labels.extend([f"{arm}-evidence", f"{arm}-matrix"])
    phases = record["phases"]
    _require_proof(
        [row["phase"] for row in phases] == labels and record["recovered"] is True
    )
    for i, phase in enumerate(phases):
        _require_proof(
            phase["output_truncated"] is False
            and phase["orphaned_output"] is False
            and phase["orchestration_error"] is None
            and type(phase["exit_code"]) is int
        )
        expected = phase["exit_code"] == 0
        _require_proof(phase["passed"] is expected and (expected or i == 1))
    _require_proof(record["arm_passed"] is phases[1]["passed"])


def _verify_authorization(attempt, plan, document):
    inputs = hardware_matrix.load(attempt.window / "inputs.json")
    frozen = hardware_matrix.load(attempt.window / "verification-plan.json")
    auth = inputs["requested"]
    _require_proof(
        auth["candidate"] == frozen["candidate"] == document["run"]["tested_commit"]
        and auth["authorized"] is False
        and auth["vios_access"] is False
        and auth["arms"] == [arm for arm in ARMS if arm in frozen["arms"]]
        and attempt.arm in auth["arms"]
        and set(auth["mutation_boundary"]) == set(auth["arms"])
    )
    for boundary in auth["mutation_boundary"].values():
        _require_proof(
            isinstance(boundary, list)
            and boundary
            and all(isinstance(text, str) and text.strip() for text in boundary)
        )
    granted = dict(
        auth, authorized=True, vios_access=bool(VIOS_ARMS.intersection(auth["arms"]))
    )
    _require_proof(
        hardware_matrix.digest(granted)
        == inputs["grant_sha256"]
        == attempt.grant_sha256
        and hardware_matrix.digest(frozen)
        == hardware_matrix.digest(auth["verification_plan"])
        and hardware_matrix.digest(auth)
        == hardware_matrix.digest(plan["authorization"])
        and inputs["systems"] == plan["systems"]
        and (attempt.arm != network.GROUP or _on_approved_target(document, auth))
    )
    return frozen


_READING_KEYS = {
    "connection",
    "configuration",
    "target",
    "ownership",
    "fixtures",
    "capabilities",
    "shared",
    "resources",
    "applied",
}


def _reading(attempt: Attempt, stage: str, reading: dict):
    _require_proof(
        reading["stage"] == stage
        and reading["arm"] == attempt.arm
        and reading["window"] == str(attempt.window)
    )
    values = reading["values"]
    _require_proof(set(values) == _READING_KEYS | {"host"})
    for key in _READING_KEYS:
        value = values[key]
        _require_proof(
            isinstance(value, str)
            and len(value) == 64
            and all(c in "0123456789abcdef" for c in value)
        )
    return values


def _verify_readings(attempt, plan, document):
    original = _reading(attempt, "before", attempt.before)
    _require_proof(original == _reading(attempt, "after", attempt.after))
    _require_proof(
        original["host"] == document["hmc"]["host"]
        and original["connection"] == hardware_matrix.digest(document["hmc"])
        and original["configuration"] == hardware_matrix.digest(document["config"])
    )
    _require_proof(isinstance(document["config"], dict) and document["config"])
    systems = plan["systems"]
    _require_proof(
        systems
        and len(systems) == len(set(systems))
        and len(plan["snapshots"]) == len(systems)
    )
    for index, system in enumerate(systems):

        def snapshot(name, index=index):
            return baseline.validate(
                hardware_matrix.load(attempt.window / f"baseline-{index}-{name}.json")
            )

        discovery = snapshot("discovery")
        before = snapshot("before")
        after = snapshot(f"{attempt.arm}-after")
        ids = sorted(
            int(row["lpar_id"])
            for row in discovery["tables"]["partitions"]
            if row["lpar_env"] == "vioserver"
        )
        _require_proof(
            ids
            and discovery["scope"]
            == {"system": system, "host": original["host"], "vios_ids": []}
            and before["scope"] == dict(discovery["scope"], vios_ids=ids)
        )
        for table, rows in discovery["tables"].items():
            if not table.startswith("vios"):
                _require_proof(before["tables"][table] == rows)
        _require_proof(before == after == baseline.validate(plan["snapshots"][index]))


def _failures(attempt, document, reasons):
    failures = {
        i for i, row in enumerate(document["results"]) if row["status"] == "FAIL"
    }
    unavailable = attempt.unavailable_rows
    _require_proof(all(type(i) is int and i in failures for i in unavailable))
    if unavailable:
        reasons.add("unavailable")
    if failures - unavailable or any(
        str(row.get("note", "")).startswith("unmet:") for row in document["results"]
    ):
        reasons.add("product")
    if any(row["status"] == "SKIP" for row in document["results"]):
        reasons.add("incomplete")


def _assess_attempt(root, plan, attempt, reasons):
    record, document = _verify_files(root, attempt, plan["systems"], reasons)
    _verify_phases(attempt.arm, record, plan["systems"])
    _require_proof(attempt.effects_clear is True)
    frozen = _verify_authorization(attempt, plan, document)
    _verify_readings(attempt, plan, document)
    if attempt.arm == "lpar-netboot":
        _verify_handoff(attempt.original.parent, document, record)
    values = _reading(attempt, "current", plan["readings"][attempt.arm])
    original = attempt.before["values"]
    if values != original:
        reasons.add("changed")
        if any(
            values[key] != original[key]
            for key in ("applied", "resources", "ownership")
        ):
            reasons.add("reconcile")
    if record["arm_passed"] is not True or record["proof_complete"] is not True:
        reasons.add("incomplete")
    # Projection checks original recovery dependencies even for sibling arms.
    matrix = hardware_matrix.generate_matrix(attempt.original, root)
    saved = hardware_matrix.load(attempt.window / f"{attempt.arm}-matrix.json")
    _require_proof(hardware_matrix.digest(saved) == hardware_matrix.digest(matrix))
    if any(row["result"] == "failed" for row in matrix["observations"]):
        reasons.add("product")
    if not reasons:
        hardware_matrix.check_group(frozen, attempt.arm, matrix, root)


def assess_group(
    root: Path, arm: str, plan: dict, attempts: Sequence[Attempt]
) -> GroupAssessment:
    """Check supplied history and independent readings offline, without selecting work."""
    reports = []
    holds = set()
    matching = 0
    for attempt in attempts:
        reasons = set()
        try:
            _assess_attempt(root, plan, attempt, reasons)
        except (
            HMCCLIError,
            ValueError,
            OSError,
            TypeError,
            KeyError,
            AttributeError,
            ArithmeticError,
            IndexError,
            RuntimeError,  # Includes pathlib symlink loops on Python 3.11/3.12.
            StopIteration,
        ):
            reasons.add("reconcile")
        reports.append(frozenset(reasons))
        # No isolation proof here permits ignoring a sibling's deployment drift.
        holds.update(reasons.intersection({"changed", "reconcile"}))
        if attempt.arm == arm:
            matching += 1
            holds.update(reasons)
    if not matching:
        holds.add("incomplete")
    elif matching > 1:
        holds.add("reconcile")
    return GroupAssessment(not holds, frozenset(holds), tuple(reports))


def run_window(plan: dict[str, Any], execution: Execution) -> bool:
    arms = plan["authorization"]["arms"]
    if "lpar-netboot" in arms and not sys.stdin.isatty():
        raise WindowError(
            "use an interactive terminal to coordinate netboot restoration"
        )
    captures = []
    for index, system in enumerate(plan["systems"]):
        before = capture(execution, index, system, "discovery")
        document = baseline.validate(read_json(before, 16 * 1024 * 1024))
        ids = (
            [
                int(row["lpar_id"])
                for row in document["tables"]["partitions"]
                if row["lpar_env"] == "vioserver"
            ]
            if VIOS_ARMS & set(arms)
            else []
        )
        if index == 0 and VIOS_ARMS & set(arms) and not ids:
            raise WindowError(
                "VIOS inventory is absent; baseline coverage cannot be established"
            )
        if ids:
            before = capture(execution, index, system, "before", ids)
        captures.append((index, system, before, ids))
    for arm in arms:
        if execution.cancelled:
            return False
        result = _attempt(arm, plan, execution, captures)
        if result is None:
            return False
        if arm == "bare-cec":
            plan["cli_coverage"] = cli_coverage(
                plan["cli_coverage"],
                [read_json(result, 16 * 1024 * 1024)],
                plan["authorization"]["candidate"],
            )
    if git(plan["root"], "rev-parse", "HEAD") != plan["authorization"][
        "candidate"
    ] or git(plan["root"], "status", "--porcelain", "--untracked-files=all"):
        raise WindowError("candidate changed during the window; qualification refused")
    arguments = [
        "scripts/hardware_matrix.py",
        "qualify",
        "--plan",
        plan["plan_path"],
        "--output",
        execution.output / "candidate-coverage.json",
    ]
    for arm in arms:
        arguments.extend(["--matrix", execution.output / f"{arm}-matrix.json"])
    return execution.run("candidate-coverage", arguments) and not execution.cancelled


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--authorization", type=Path)
    choice.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    execution = None
    passed = False
    previous = {}
    exit_code = 2
    old_umask = os.umask(0o077)
    try:
        plan = prepare(args)
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "authorization": plan["authorization"],
                        "systems": plan["systems"],
                        "cli_coverage": plan["cli_coverage"],
                        "phases": [
                            "baseline",
                            "preflight/arm/recovery",
                            "compare",
                            "evidence",
                            "filtered-matrices",
                            "candidate-coverage",
                        ],
                    },
                    indent=2,
                )
            )
            return 0
        grant = authorize(plan, args.authorization)
        execution = Execution(
            plan["root"], private_directory(args.output_dir, plan["root"])
        )
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, execution.interrupt)
        snapshot = execution.output / "verification-plan.json"
        with snapshot.open("x") as stream:
            json.dump(plan["authorization"]["verification_plan"], stream)
        with (execution.output / "inputs.json").open("x") as stream:
            json.dump(
                {
                    "grant_sha256": grant,
                    "requested": plan["authorization"],
                    "systems": plan["systems"],
                },
                stream,
            )
        plan["plan_path"] = snapshot
        passed = run_window(plan, execution)
        exit_code = 0 if passed else 1
    except live_config.LiveInputError as error:
        print(error, file=sys.stderr)
        exit_code = 2
    except (WindowError, OSError, ValueError, capability_schema.InventoryError):
        print(
            "FAIL: release-window authorization, configuration or phase check failed; inspect --dry-run and private phase output",
            file=sys.stderr,
        )
        exit_code = 2
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if execution is not None:
            try:
                with (execution.output / "summary.json").open("x") as stream:
                    json.dump(
                        {
                            "passed": passed,
                            "interrupted": execution.cancelled,
                            "candidate": plan["authorization"]["candidate"],
                            "arms": plan["authorization"]["arms"],
                            "phases": execution.phases,
                            "cli_coverage": plan["cli_coverage"],
                        },
                        stream,
                        indent=2,
                    )
            except OSError:
                exit_code = 2
                print("FAIL: private summary could not be written", file=sys.stderr)
        os.umask(old_umask)
    if execution is not None and exit_code != 2:
        print(
            f"{'PASS' if passed else 'FAIL'}: release window; private summary: {execution.output / 'summary.json'}"
        )
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
