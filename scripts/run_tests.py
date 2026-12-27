"""Run pytest with compact success output and complete failure diagnostics."""

import argparse
import contextlib
import ctypes
import json
import os
import shutil
import signal
import subprocess  # nosec B404 # Call sites document execution authority.
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Generator
from pathlib import Path
from typing import BinaryIO

SERIAL = False
GROUP: str | None = None
COMBINE: tuple[str, str] | None = None
TEST_GROUPS = (
    "domain-and-unit",
    "application",
    "procedure-arms-pairing",
    "procedure-arms-rest",
    "tooling",
)
SUPPORTED_PYTHONS = ("3.11", "3.12", "3.13", "3.14", "3.15")
APPLICATION_UNITS = (
    "tests/unit/test_tool_registry.py",
    "tests/unit/test_tool_schema_templates.py",
)
CLI_INTEGRATION_TESTS = (
    "tests/app/test_cli_commands.py",
    "tests/app/test_cli_e2e.py",
)
# Holds about half of the tests/test_live*.py run time. The network pairing file takes as
# long as the other three together, so it fills one of the two workers (ADR 0558).
PAIRING_ARMS = (
    "tests/test_live_credential_files.py",
    "tests/test_live_network_arm.py",
    "tests/test_live_network_pairing.py",
    "tests/test_live_network_state.py",
)
CHUNK_SIZE = 64 * 1024
INTERRUPT_GRACE_SECONDS = 300
TERMINATE_GRACE_SECONDS = 3
TEST_TIMEOUT_SECONDS = 25 * 60
LINUX_WORKERS = 2
DARWIN_WORKERS = 4
PROC_PGRP_ONLY = 2
GROUP_INVENTORY_CAPACITY = 4096
_PYTEST_ENVIRONMENT_OVERRIDES = {
    "PYTEST_ADDOPTS",
    "COVERAGE_RCFILE",
    "COVERAGE_FILE",
    "HMCPCTL_TEST_TIMINGS",
}


def _resources_allow_parallel(
    proc: Path = Path("/proc"), root: Path = Path("/sys/fs/cgroup")
) -> bool:
    """Require two effective CPUs and 3 GiB available under every visible limit."""
    if sys.platform != "linux":
        return False
    try:
        cpus = len(os.sched_getaffinity(0))
        available = [
            line.split()
            for line in (proc / "meminfo").read_text().splitlines()
            if line.startswith("MemAvailable:")
        ]
        if len(available) != 1 or len(available[0]) != 3 or available[0][2] != "kB":
            return False
        memory = int(available[0][1]) * 1024
        memberships = []
        for line in (proc / "self/cgroup").read_text().splitlines():
            hierarchy, controllers, membership = line.split(":", 2)
            if {"cpu", "memory"}.intersection(controllers.split(",")):
                return False  # A hybrid hierarchy may hide tighter v1 resource limits.
            if hierarchy == "0" and not controllers:
                memberships.append(membership)
        if len(memberships) != 1 or not memberships[0].startswith("/"):
            return False
        root = root.resolve()
        (root / "cgroup.controllers").read_text()  # Require a mounted v2 hierarchy.
        group = (root / memberships[0].lstrip("/")).resolve()
        if not group.is_relative_to(root):
            return False
        while True:
            cpu = group / "cpu.max"
            if group != root or cpu.exists():
                quota, period_text = cpu.read_text().split()
                period = int(period_text)
                if period <= 0 or (quota != "max" and int(quota) <= 0):
                    return False
                if quota != "max":
                    cpus = min(cpus, int(quota) // period)
            limit_path = group / "memory.max"
            if group != root or limit_path.exists():
                limit = limit_path.read_text().strip()
                current = int((group / "memory.current").read_text())
                if current < 0 or (limit != "max" and int(limit) < 0):
                    return False
                if limit != "max":
                    memory = min(memory, max(0, int(limit) - current))
            if group == root:
                return cpus >= 2 and memory >= 3 * 1024**3
            group = group.parent
    except (OSError, ValueError):
        return False


def _darwin_resources_allow_parallel() -> bool:
    """Require four logical CPUs and 16 GiB of physical memory (ADR 0396)."""
    if sys.platform != "darwin":
        return False
    try:
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        return False
    return (os.cpu_count() or 0) >= 4 and memory >= 16 * 1024**3


def _admitted_workers() -> int:
    """Return the worker count this host admits, or zero for a serial run."""
    if SERIAL:
        return 0
    if sys.platform == "linux":
        return LINUX_WORKERS if _resources_allow_parallel() else 0
    return DARWIN_WORKERS if _darwin_resources_allow_parallel() else 0


def _group_members(group: int) -> list[int]:
    """List every process in a macOS process group, unreaped zombies included."""
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    inventory = (ctypes.c_int * GROUP_INVENTORY_CAPACITY)()
    size = libproc.proc_listpids(
        PROC_PGRP_ONLY, group, inventory, ctypes.sizeof(inventory)
    )
    if size < 0:
        raise OSError(ctypes.get_errno(), "cannot list the pytest process group")
    if size >= ctypes.sizeof(inventory):
        raise OSError("pytest process group exceeds the inventory capacity")
    return [pid for pid in inventory[: size // ctypes.sizeof(ctypes.c_int)] if pid]


def _direct_children() -> list[int]:
    return [
        int(pid)
        for pid in Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
    ]


def _subreaper(value: int | None = None) -> int:
    libc = ctypes.CDLL(None, use_errno=True)
    state = ctypes.c_int()
    result = (
        libc.prctl(37, ctypes.byref(state), 0, 0, 0)
        if value is None
        else libc.prctl(36, value, 0, 0, 0)
    )
    if result != 0:
        raise OSError(ctypes.get_errno(), "cannot access child-subreaper state")
    return state.value


@contextlib.contextmanager
def _parallel_mode() -> Generator[int]:
    """Yield the admitted worker count, zero for serial, while owning descendants.

    Linux adopts orphans as a child subreaper; macOS owns the pytest process group.
    """
    previous = None
    workers = 0
    try:
        try:
            if (
                threading.current_thread() is threading.main_thread()
                and threading.active_count() == 1
                and signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL
            ):
                workers = _admitted_workers()
            if workers and sys.platform == "linux":
                if _direct_children():
                    workers = 0
                else:
                    previous = _subreaper()
                    _subreaper(1)
        except (OSError, AttributeError, ValueError):
            previous = None
            workers = 0
        yield workers
    finally:
        if previous is not None:
            handler = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                _subreaper(previous)
            finally:
                signal.signal(signal.SIGINT, handler)


def _adopted_children(
    process: subprocess.Popen[bytes] | None, sig: int | None = None
) -> None:
    for pid in _direct_children():
        if process is not None and process.returncode is None and pid == process.pid:
            continue  # Popen alone owns its unreaped child's status.
        try:
            waited, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            continue
        if waited == 0 and sig is not None:
            # An owned, unreaped PID cannot recycle: no other thread/reaper is admitted.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)


def _signal_group(process: subprocess.Popen[bytes] | None, sig: int) -> None:
    if process is not None and process.returncode is None:
        # The unreaped session leader pins this group ID even after its exit.
        # macOS refuses (EPERM) a group whose only member is that zombie leader.
        refusals = (
            (ProcessLookupError, PermissionError)
            if sys.platform == "darwin"
            else (ProcessLookupError,)
        )
        with contextlib.suppress(*refusals):
            os.killpg(process.pid, sig)


def _sweep_linux(process: subprocess.Popen[bytes] | None, sig: int) -> bool:
    _signal_group(process, sig)
    if process is not None:
        process.poll()
    _adopted_children(process, sig)
    return not _direct_children()


def _sweep_darwin(process: subprocess.Popen[bytes] | None, sig: int) -> bool:
    """Signal the pytest process group; report whether it had no members left.

    Members, or else the unreaped leader, keep the group ID from being reused.
    macOS refuses (EPERM) to signal a group whose only member is a zombie.
    """
    if process is None:
        return True
    members = _group_members(process.pid)
    if members:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, sig)
    process.poll()
    return not members


def _wait_parallel(
    process: subprocess.Popen[bytes], timeout: float, interrupted: Callable[[], bool]
) -> None:
    deadline = time.monotonic() + timeout
    while not interrupted() and process.poll() is None:
        if sys.platform == "linux":
            _adopted_children(process)
        remaining = deadline - time.monotonic()
        if interrupted() or remaining <= 0:
            break
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=min(0.1, remaining))
    if interrupted():
        raise KeyboardInterrupt
    if process.returncode is None:
        raise subprocess.TimeoutExpired(process.args, timeout)


def _settle_parallel_interrupt(
    process: subprocess.Popen[bytes], interrupted: Callable[[], bool]
) -> None:
    _signal_group(process, signal.SIGINT)
    with contextlib.suppress(subprocess.TimeoutExpired, KeyboardInterrupt):
        _wait_parallel(process, INTERRUPT_GRACE_SECONDS, interrupted)


def _stop_parallel(
    process: subprocess.Popen[bytes] | None, kill_now: Callable[[], bool]
) -> None:
    """Bound cleanup of owned children; Linux also owns nested-session descendants."""
    sweep = _sweep_linux if sys.platform == "linux" else _sweep_darwin
    failure = None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + TERMINATE_GRACE_SECONDS
        while True:
            if sig == signal.SIGTERM and kill_now():
                break
            try:
                empty = sweep(process, sig)
            except (OSError, ValueError) as error:
                failure = OSError(
                    f"cannot inspect or signal owned pytest children: {error}"
                )
            else:
                if (process is None or process.returncode is not None) and empty:
                    if failure is not None:
                        raise failure
                    return
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
    raise failure or OSError("owned pytest descendants survived bounded cleanup")


def _replay(output: BinaryIO) -> None:
    output.seek(0)
    shutil.copyfileobj(output, sys.stderr.buffer, length=CHUNK_SIZE)


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Stop a child that will not exit on its own, escalating to SIGKILL.

    A `KeyboardInterrupt` here is a further Ctrl-C asking to stop now, so it
    escalates exactly as an expired wait does.
    """
    process.terminate()
    try:
        process.wait(timeout=TERMINATE_GRACE_SECONDS)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        process.kill()
        try:
            process.wait()
        except KeyboardInterrupt:
            pass


def _settle_interrupted(process: subprocess.Popen[bytes]) -> None:
    """Give an interrupted pytest time to emit diagnostics, then stop it.

    The window is a ceiling, not a latency budget: the wait returns the moment
    the child exits, so only a child that has not exited pays it. ADR 0130
    sizes it against the suite this script wraps, and records why a second
    Ctrl-C, not the number, is what bounds an interactive run.
    """
    try:
        process.wait(timeout=INTERRUPT_GRACE_SECONDS)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        _stop(process)


def _exit_status(returncode: int) -> int:
    return 128 + abs(returncode) if returncode < 0 else returncode


def _domain_group_arguments(root: Path, arms: list[str]) -> list[str]:
    application = {
        path.relative_to(root).as_posix() for path in root.glob("tests/app/*")
    }
    excluded = [
        *sorted(application.difference(CLI_INTEGRATION_TESTS)),
        "tests/scripts",
        *APPLICATION_UNITS,
        *arms,
    ]
    return ["tests", *(f"--ignore={path}" for path in excluded)]


def _arm_group_arguments(group: str, arms: list[str]) -> list[str]:
    if group == "procedure-arms-pairing":
        # Pytest under xdist fails on a missing path without naming it.
        missing = [path for path in PAIRING_ARMS if path not in arms]
        if missing:
            raise ValueError(
                f"{group} lists missing files: {', '.join(missing)}; "
                "check the working directory or correct PAIRING_ARMS"
            )
        return list(PAIRING_ARMS)
    rest = [path for path in arms if path not in PAIRING_ARMS]
    if not rest:
        raise ValueError(f"{group} has no test files; check the working directory")
    return rest


def _group_arguments(group: str, root: Path = Path(".")) -> list[str]:
    if group not in TEST_GROUPS:
        raise ValueError(f"unknown test group: {group}")
    fixed_groups = {
        "application": [
            "tests/app",
            *APPLICATION_UNITS,
            *(f"--ignore={path}" for path in CLI_INTEGRATION_TESTS),
        ],
        "tooling": ["tests/scripts"],
    }
    if group in fixed_groups:
        return fixed_groups[group]
    arms = sorted(
        path.relative_to(root).as_posix()
        for path in root.glob("tests/test_live*.py")
        if path.is_file()
    )
    if group.startswith("procedure-arms-"):
        return _arm_group_arguments(group, arms)
    return _domain_group_arguments(root, arms)


def _coverage_command(arguments: list[str], environment: dict[str, str]) -> None:
    # Only coverage json/combine/report verbs and private data paths reach here.
    subprocess.run(  # nosec B603
        [
            sys.executable,
            "-m",
            "coverage",
            arguments[0],
            "--rcfile=pyproject.toml",
            *arguments[1:],
        ],
        env=environment,
        check=True,
        timeout=120,
    )


def _combine_coverage(version: str, directory: Path) -> int:
    current = f"{sys.version_info.major}.{sys.version_info.minor}"
    if version not in SUPPORTED_PYTHONS or version != current:
        raise ValueError(
            f"coverage version {version} requires its matching Python interpreter"
        )
    expected = {f"test-coverage-amd64-py{version}-{group}" for group in TEST_GROUPS}
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("coverage artifact directory must be a real directory")
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError(
            "coverage requires exactly one selected-version artifact for each test group"
        )
    inputs = []
    for name in sorted(expected):
        parent = directory / name
        source = parent / ".coverage"
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError("coverage group artifacts must be real directories")
        if source.is_symlink() or not source.is_file() or source.stat().st_size == 0:
            raise ValueError(
                "coverage inputs must be nonempty regular files, not symlinks"
            )
        inputs.append(source)
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _PYTEST_ENVIRONMENT_OVERRIDES
    }
    with tempfile.TemporaryDirectory() as temporary:
        copies = []
        for number, source in enumerate(inputs):
            print(f"test: validating coverage for {source.parent.name}", flush=True)
            member = Path(temporary) / str(number)
            member.mkdir()
            data = member / ".coverage"
            shutil.copyfile(source, data)
            report = member / "report.json"
            _coverage_command(
                ["json", "--data-file", str(data), "--fail-under=0", "-o", str(report)],
                environment,
            )
            payload = json.loads(report.read_text())
            metadata = payload.get("meta") if isinstance(payload, dict) else None
            if (
                not isinstance(metadata, dict)
                or metadata.get("branch_coverage") is not True
            ):
                raise ValueError("coverage requires branch data from every group")
            copies.append(str(data))
        aggregate = Path(temporary) / "aggregate"
        aggregate.mkdir()
        destination = str(aggregate / ".coverage")
        # Reports auto-discover suffixed siblings: use only fresh private directories.
        _coverage_command(
            ["combine", "--keep", "--data-file", destination, *copies], environment
        )
        _coverage_command(["report", "--data-file", destination], environment)
    print("test: combined coverage gate passed")
    return 0


def _run_suite(workers: int) -> int:
    """Run the configured pytest suite and report its result compactly."""
    timings = os.environ.get("HMCPCTL_TEST_TIMINGS") == "1"
    command = [sys.executable, "-m", "pytest"]
    if GROUP is not None:
        command.extend(_group_arguments(GROUP))
        command.extend(["--cov-fail-under=0", "--junitxml=dist/test-results.xml"])
    parallel = workers > 0
    if parallel:
        command.extend(
            ["-n", str(workers), "--dist=loadfile", "--max-worker-restart=0"]
        )
    if timings:
        command.extend(["--durations=30", "--durations-min=0"])
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _PYTEST_ENVIRONMENT_OVERRIDES
    }
    with tempfile.TemporaryFile() as output:
        process = None
        interrupted = False
        timed_out = False
        interrupts = 0

        def interrupt(_signum: int, _frame: object) -> None:
            # Unwinding Popen here can leave the controller's status unreapable.
            nonlocal interrupts
            interrupts += 1

        handler = signal.getsignal(signal.SIGINT) if parallel else None
        if handler is not None and handler != signal.SIG_IGN:
            signal.signal(signal.SIGINT, interrupt)
        try:
            try:
                # The pytest module and options come from validated groups and resource limits.
                process = subprocess.Popen(  # nosec B603
                    command,
                    env=environment,
                    stdout=output,
                    stderr=subprocess.STDOUT,
                    start_new_session=parallel,
                )
                if parallel:
                    _wait_parallel(
                        process, TEST_TIMEOUT_SECONDS, lambda: interrupts >= 1
                    )
                else:
                    process.wait(timeout=TEST_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
                if not parallel and process is not None:
                    _stop(process)
            except KeyboardInterrupt:
                interrupted = True
                if parallel and process is not None:
                    _settle_parallel_interrupt(process, lambda: interrupts >= 2)
                elif process is not None:
                    _settle_interrupted(process)
            finally:
                if parallel:
                    # A third interrupt, or a new one during TERM, requests KILL.
                    before_cleanup = min(interrupts, 2)
                    try:
                        _stop_parallel(process, lambda: interrupts > before_cleanup)
                    finally:
                        if handler is not None:
                            signal.signal(signal.SIGINT, handler)
                    interrupted = interrupted or bool(interrupts)
        except OSError:
            _replay(output)
            raise

        if (
            process is not None
            and process.returncode == 0
            and not interrupted
            and not timed_out
        ):
            if timings:
                try:
                    _replay(output)
                except KeyboardInterrupt:
                    return 130
            return 0
        try:
            _replay(output)
        except KeyboardInterrupt:
            return 130
        if interrupted:
            return 130
        if timed_out:
            print(f"test: timed out after {TEST_TIMEOUT_SECONDS}s", file=sys.stderr)
            return 124
        assert process is not None and process.returncode is not None
        return _exit_status(process.returncode)


def main() -> int:
    """Select a bounded execution mode and restore its process-level ownership."""
    try:
        child_exit_signal = getattr(signal, "SIGCHLD", None)
        if (
            child_exit_signal is not None
            and signal.getsignal(child_exit_signal) == signal.SIG_IGN
        ):
            raise OSError(
                "SIGCHLD is ignored, so child exit statuses are unavailable; "
                "restore default SIGCHLD handling in the launcher before verification"
            )
        if COMBINE is not None:
            if GROUP is not None:
                raise ValueError(
                    "coverage combination and test-group execution are separate modes"
                )
            return _combine_coverage(COMBINE[0], Path(COMBINE[1]))
        with _parallel_mode() as workers:
            status = _run_suite(workers)
        if status == 0:
            print(
                (
                    f"test: {GROUP} passed; combined coverage pending"
                    if GROUP is not None
                    else "test: passed; configured coverage gate passed"
                )
                + (f"; workers={workers}" if workers else "")
            )
        return status
    except KeyboardInterrupt:
        return 130
    except subprocess.CalledProcessError as error:
        print(
            f"test: coverage command failed with exit {error.returncode}",
            file=sys.stderr,
        )
        return _exit_status(error.returncode)
    except subprocess.TimeoutExpired:
        print("test: coverage command timed out after 120s", file=sys.stderr)
        return 124
    except (OSError, ValueError) as error:
        operation = "coverage" if COMBINE is not None else "pytest"
        print(f"test: cannot run or clean up {operation}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--group", choices=TEST_GROUPS, help="run one coverage-producing group"
    )
    mode.add_argument(
        "--combine-coverage",
        nargs=2,
        metavar=("PYTHON", "DIRECTORY"),
        help="validate and combine the coverage artifacts of every group",
    )
    parser.add_argument(
        "--timings", action="store_true", help="retain pytest phase durations"
    )
    parser.add_argument(
        "--serial", action="store_true", help="disable parallel execution"
    )
    arguments = parser.parse_args()
    SERIAL = arguments.serial
    GROUP = arguments.group
    COMBINE = tuple(arguments.combine_coverage) if arguments.combine_coverage else None
    if arguments.timings:
        os.environ["HMCPCTL_TEST_TIMINGS"] = "1"
    raise SystemExit(main())
