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
from pathlib import Path
from typing import Any

import hardware_matrix
import live_test_preflight as preflight
from capability_evidence import schema as capability_schema
from live_test import baseline, cli, evidence, private_files, runner
from live_test import config as live_config
from live_test.arms import partition_profiles, product_netboot, running_guest
from live_test.arms.storage_lifecycle import CORE_GROUP, CORE_RESULT
from live_test.capture import inside_work_tree

from hmcpctl.client import _tls
from hmcpctl.config import HMCConfig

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


def _release_binding(
    arm: str, config: live_config.LiveTestConfig, hmc: HMCConfig, candidate: str
) -> tuple[Path, str, str | None]:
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
        partition_profiles.configured(config)
        if config.partition_profile_kind != "LogicalPartition":
            raise WindowError("select an inactive disposable LogicalPartition")
        results = Path("test-results-partition-profiles.json")
        for out in (results, Path(evidence.observations_path(str(results)))):
            if out.exists() or out.is_symlink():
                raise WindowError(
                    "preserve old partition profile results before dispatch"
                )
        return (
            results,
            (
                f"{connection}, system {config.system_name}, "
                f"exclusive writer for LPAR {config.partition_profile_target}, "
                f"scratch memory {config.partition_profile_memory_mib} MiB"
            ),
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
    return CORE_GROUP if arm == "storage" else arm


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
    } & selected:
        _, binding, _ = _release_binding(arm, config, hmc, candidate)
        if arm == "storage":
            boundary[arm] = [binding]
        else:
            boundary[arm].append(binding)
    if "round2" in arms:
        boundary["round2"].extend(
            [
                f"scratch partition {config.scratch_name}: create, modify, power and delete",
                f"partition {config.lp3_name}: description/profile property round trips",
                f"temporary hmcpctl-live-round2-<8 hex> partition and hp14<8 hex> disk ({config.provision_disk_mib} MiB) in {config.vdisk_volume_group_name}: provision with VLAN {config.provision_vlan_id}, power on, decommission and delete; configured originals retained",
            ]
        )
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


def authorize(plan: Mapping[str, Any], path: Path | None) -> None:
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
            with path.open("xb") as log:
                operation = "spawn child"
                # Fixed phase scripts and ARMS entries run under the current interpreter.
                process = subprocess.Popen(  # nosec B603
                    [sys.executable, *map(str, arguments)],
                    cwd=self.root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                self.safe = False
                operation = "set up child output selector"
                with selectors.DefaultSelector() as selector:
                    assert process.stdout is not None
                    selector.register(process.stdout, selectors.EVENT_READ)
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
                            log.write(chunk[:room])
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
                if not self.safe:
                    self.stop(process, signal.SIGKILL)
                    try:
                        process.wait(timeout=GRACE)
                        self.safe = True
                    except subprocess.TimeoutExpired:
                        pass
                if process.stdout is not None:
                    process.stdout.close()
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
    if not execution.run(f"baseline-{index}-{when}", argv):
        raise WindowError(
            "baseline capture failed; inspect the private phase record and output"
        )
    return path


def _command(
    arm: str, plan: dict[str, Any]
) -> tuple[Path, list[str | Path], str | None]:
    arguments: list[str | Path] = ["scripts/" + ARMS[arm]]
    if arm not in {"partition-profiles", "lpar-netboot", "lpar-config", "storage"}:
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
    if arm == "storage":
        arguments.append("--core")
    elif arm == "partition-profiles":
        arguments.append("--partition-lifecycle")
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


def _attempt(arm: str, plan: dict[str, Any], execution: Execution) -> Path | None:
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
    netboot = arm == "lpar-netboot"
    recovery_ok = False
    try:
        arm_ok = execution.run(f"{arm}-arm", [*arguments, *digest])
        if netboot and arm_ok:
            arm_ok = _confirm(
                execution,
                "Leave the partition Running. Record switch restoration privately.",
                "RESTORED",
            )
    finally:
        if execution.safe:
            recovery_ok = execution.run(
                f"{arm}-recovery",
                ["scripts/live_test_recovery.py", "--results", result, *digest],
                recovery=True,
            )
    if not arm_ok or not recovery_ok or execution.cancelled:
        return None
    if netboot and not _confirm(
        execution,
        "Capture console events. Obtain separate authority and restore inactive state.",
        "INACTIVE",
    ):
        return None
    return result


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
    results = []
    for arm in arms:
        result = _attempt(arm, plan, execution)
        if result is None:
            return False
        results.append(result)
        if arm == "bare-cec":
            plan["cli_coverage"] = cli_coverage(
                plan["cli_coverage"],
                [read_json(result, 16 * 1024 * 1024)],
                plan["authorization"]["candidate"],
            )
    for index, system, before, ids in captures:
        after = capture(execution, index, system, "after", ids)
        if not execution.run(
            f"baseline-{index}-compare",
            ["scripts/live_test_baseline.py", "compare", before, after],
        ):
            return False
    for arm, result in zip(arms, results, strict=True):
        if not execution.run(
            f"{arm}-evidence", ["scripts/live_test_evidence.py", result], markdown=True
        ):
            return False
        matrix = execution.output / f"{arm}-matrix.json"
        if not execution.run(
            f"{arm}-matrix",
            ["scripts/hardware_matrix.py", "matrix", result, "--output", matrix],
        ):
            return False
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
    return execution.run("candidate-coverage", arguments)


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
        authorize(plan, args.authorization)
        execution = Execution(
            plan["root"], private_directory(args.output_dir, plan["root"])
        )
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, execution.interrupt)
        snapshot = execution.output / "verification-plan.json"
        with snapshot.open("x") as stream:
            json.dump(plan["authorization"]["verification_plan"], stream)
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
