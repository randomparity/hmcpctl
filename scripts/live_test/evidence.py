"""Admit and atomically publish live-run evidence."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess  # nosec B404 # Call sites document execution authority.
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from capability_evidence import closure as capability_closure
from capability_evidence import registry as capability_registry
from capability_evidence import schema as capability_schema
from capability_evidence import verification as capability_verification

from live_test import config as live_config
from live_test.capture import destination_is_ignored

if TYPE_CHECKING:
    from live_test.runner import RunState


#: The environment a live observation was made in. Both or neither: a lone key
#: is a configuration error, caught at startup rather than after a hardware run.
ENVIRONMENT_KEYS = live_config.ENVIRONMENT_KEYS

#: A run records its release with the maintenance level, so one HMC is never
#: catalogued under two tokens (#1335). Stricter than the catalog's own
#: `HMC_RELEASE`, which still admits the bare `V<n>R<n>` rows recorded earlier.
RUN_HMC_RELEASE = re.compile(r"V\d+R\d+M\d+")


def write_results(
    path: Path, document: str, *, durable: bool = False, st42_owner: str | None = None
) -> None:
    """Atomically replace the persisted live-test report."""
    from . import st42_output

    with st42_output.publish(path, st42_owner) as destination:
        descriptor, name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            text=True,
        )
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                file.write(document)
                if durable:
                    file.flush()
                    os.fsync(file.fileno())
            temporary.replace(destination)
            if durable:
                directory = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def read_environment(path: Path | None = None) -> tuple[str, str] | None:
    """Read the observation environment from `.env`: both keys, or neither."""
    path = path or live_config.ENV_FILE
    values: dict[str, str] = {}
    entries = live_config.inputs(path).entries
    if entries is None:
        return None
    for _, key, value in entries:
        if key in ENVIRONMENT_KEYS and value:
            values[key] = value
    if not values:
        return None
    if len(values) != len(ENVIRONMENT_KEYS):
        raise ValueError(
            "invalid live-test configuration: "
            + " and ".join(ENVIRONMENT_KEYS)
            + " must be set together"
        )
    # Grammars applied here rather than at copy-in: these two strings are the only
    # free text an observation carries, and a hostname or a serial typed into
    # either would otherwise be written to disk and discovered only when a human
    # pastes it into `maturity.json`. The message never echoes the value.
    release, family = values[ENVIRONMENT_KEYS[0]], values[ENVIRONMENT_KEYS[1]]
    invalid = [
        f"{key} does not match its grammar (expected {form})"
        for key, value, pattern, form in (
            (
                ENVIRONMENT_KEYS[0],
                release,
                RUN_HMC_RELEASE,
                "V<n>R<n>M<n>, e.g. V10R3M1060",
            ),
            (
                ENVIRONMENT_KEYS[1],
                family,
                capability_schema.HARDWARE_FAMILY,
                "POWER<n>, e.g. POWER10",
            ),
        )
        if not pattern.fullmatch(value)
    ]
    if invalid:
        raise ValueError("invalid live-test configuration: " + ", ".join(invalid))
    return release, family


def _git(repo_root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    # Callers pass fixed read-only Git queries; inherited routing is removed.
    return subprocess.run(  # nosec B603, B607
        ["git", "-C", str(repo_root), *arguments],
        capture_output=True,
        text=True,
        check=False,
        env={
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        },
    )


def repository_root() -> Path | None:
    """The repository the runner is checked out in, whatever directory it ran from.

    The caller's directory can be outside Git or inside another checkout. Only
    the canonical tracked source can identify HEAD, cleanliness and closures.
    """
    module = Path(__file__).resolve()
    result = _git(module.parent, "rev-parse", "--show-toplevel")
    if result.returncode != 0:
        return None
    root = Path(result.stdout.strip()).resolve()
    canonical = root / "scripts" / "live_test" / "evidence.py"
    if (
        module != canonical
        or canonical.is_symlink()
        or not canonical.is_file()
        or not (root / "src" / "hmcpctl").is_dir()
    ):
        return None
    tracked = _git(
        root, "ls-files", "--error-unmatch", "--", "scripts/live_test/evidence.py"
    )
    return root if tracked.returncode == 0 else None


def run_provenance(
    tasks: Sequence[int],
    group: str | None,
    repo_root: Path | None,
    schema_version: str,
    partial: bool,
    *,
    detach_probe: bool = False,
) -> dict[str, Any]:
    """What this run was, so a matrix taken from it can be dated.

    Written unconditionally, unlike the sibling observations document, which is
    skipped when nothing resolves or the source has no checkout — the run that
    fails early is the one whose provenance matters most. Without a source
    checkout the commit is `None`, which is a reportable state; a missing block
    is not.

    `tree_clean` qualifies `commit`: with `src` or `scripts` dirty the sha names
    a tree that was not the one exercised, so evidence cannot cite it.

    `schema_version` is the resolved `HMC_SCHEMA_VERSION` (`(not set)` when
    unset), the same string the run header prints, so a matrix can say which
    request environment produced it.

    `partial` is true when an exception or interrupt ended the subtask loop:
    `subtasks` then names what was selected, not what ran, and only the rows
    recorded before the stop are present.
    """
    commit: str | None = None
    tree_clean: bool | None = None
    if repo_root is not None:
        head = _git(repo_root, "rev-parse", "HEAD")
        if head.returncode == 0:
            commit = head.stdout.strip()
        tree_clean = _tree_is_clean(repo_root)
    provenance = {
        "tested_commit": commit,
        "tree_clean": tree_clean,
        "group": group,
        "subtasks": list(tasks),
        "schema_version": schema_version,
        "finished": datetime.now(UTC).isoformat(),
        "partial": partial,
    }

    if detach_probe:
        provenance["detach_probe"] = True
    return provenance


def observations_path(results_path: str) -> Path:
    """The observations file written beside a run's results document."""
    path = Path(results_path)
    return path.with_name(f"{path.stem}-observations.json")


_NETBOOT_DIRECTORY = ".hmcpctl-netboot-evidence"


def _physical_destination(path: Path) -> Path:
    """Include absent leaves while resolving Darwin volume file-ID aliases."""
    if sys.platform != "darwin":
        try:
            return path.resolve(strict=True)
        except FileNotFoundError:
            return path.resolve()
    import fcntl

    missing = []
    target = path.absolute()
    while True:
        try:
            descriptor = os.open(target, os.O_EVTONLY)
        except FileNotFoundError:
            if target.is_symlink():
                target = target.parent / target.readlink()
            else:
                missing.append(target.name)
                target = target.parent
            continue
        try:
            raw = fcntl.fcntl(descriptor, fcntl.F_GETPATH, bytes(1024))
        finally:
            os.close(descriptor)
        return Path(os.fsdecode(raw.partition(b"\x00")[0])).joinpath(*reversed(missing))


def _in_netboot_directory(path: Path) -> bool:
    if any(part.casefold() == _NETBOOT_DIRECTORY for part in path.parts):
        return True
    for directory in path.parents:
        # A filesystem can give the same directory a second spelling (e.g. VFAT).
        reserved = directory.parent / _NETBOOT_DIRECTORY
        try:
            if os.path.samestat(directory.stat(), reserved.lstat()):
                return True
        except FileNotFoundError:
            continue
    return False


def validate_netboot_destination(
    subtask: int | None, group: str | None, results: str
) -> None:
    """Reserve one pair of output names for each private netboot attempt."""
    path = Path(results)
    if group == "lpar-netboot":
        if (
            subtask is not None
            or path.parent.parent.name != _NETBOOT_DIRECTORY
            or path.name != "results.json"
            or _physical_destination(path.parent) != path.parent
        ):
            raise ValueError(
                "Use the named netboot evidence path: .hmcpctl-netboot-evidence/<attempt>/results.json"
            )
        return

    observations = observations_path(results)
    for location in (
        Path(os.path.abspath(path)),
        _physical_destination(path.parent),
        _physical_destination(path),
        _physical_destination(observations),
    ):
        if _in_netboot_directory(location):
            raise ValueError(
                "The netboot evidence directory is reserved; choose another results path"
            )
    if not stat.S_ISDIR(path.parent.stat().st_mode):
        raise ValueError("Choose an existing directory for the results file")


def _tree_is_clean(repo_root: Path) -> bool:
    """Report whether the implementation the observation names is what is committed."""
    result = _git(repo_root, "status", "--porcelain", "--", "src", "scripts")
    return result.returncode == 0 and not result.stdout.strip()


def emit_observations(
    state: RunState,
    path: Path,
    environment: tuple[str, str] | None,
    schema_version: str,
    repo_root: Path,
) -> bool:
    """Write the run's catalog-shaped observations, or say why it wrote none."""
    if environment is None:
        print("no LIVE_TEST_ENV_* settings — observations not written")
        return False
    if not capability_schema.SCHEMA_VERSION.fullmatch(schema_version):
        print(
            "HMC_SCHEMA_VERSION is not V<n>_<n>[_<n>...] or unset — observations not written"
        )
        return False
    if not state.observations and not state.gaps:
        print("no verified observations or confirmed gaps — nothing to write")
        return False
    if not _tree_is_clean(repo_root):
        print("src/ or scripts/ is modified — observations not written")
        return False
    # `--results-file` lets an operator name any stem, so no fixed `.gitignore`
    # pattern can establish that the destination is ignored; ask Git instead.
    # `_run_from_arguments` checks the same thing before the run; this covers a
    # direct call to `main`.
    if not destination_is_ignored(path):
        print(f"{path} is not ignored by git — observations not written")
        return False
    head = _git(repo_root, "rev-parse", "HEAD")
    if head.returncode != 0:
        print("cannot resolve HEAD — observations not written")
        return False
    handlers = {
        tool.operation: tool.handler for tool in capability_registry.discover_registry()
    }
    document: list[dict[str, Any]] = []
    seen: set[str] = set()
    for recorded in state.observations:
        handler = handlers.get(recorded["operation"])
        if handler is None:
            # Skip the one unresolvable row rather than discarding the document:
            # every other observation came from the same expensive hardware run,
            # and `test_verified_scenarios_name_registered_operations` is what
            # catches a mistyped operation before it ever reaches a live run.
            print(
                f"  ⚠️  unknown operation {recorded['operation']} — observation skipped"
            )
            continue
        observation = dict(recorded["observation"])
        if observation["id"] in seen:
            print(
                f"duplicate observation id {observation['id']} — observations not written"
            )
            return False
        seen.add(observation["id"])
        observation["tested_commit"] = head.stdout.strip()
        observation["hmc_release"], observation["hardware_family"] = environment
        observation["schema_version"] = schema_version
        observation["closure_fingerprint"] = capability_closure.closure_fingerprint(
            repo_root, handler.rsplit(".", 1)[0]
        )
        document.append(
            {"operation": recorded["operation"], "observation": observation}
        )
    for recorded in state.gaps:
        handler = handlers.get(recorded["operation"])
        if handler is None:
            print(f"unknown operation {recorded['operation']} — gap skipped")
            continue
        scope = dict(recorded["missing_scope"])
        scope["confirmation"] = {
            **scope["confirmation"],
            "tested_commit": head.stdout.strip(),
            "hmc_release": environment[0],
            "hardware_family": environment[1],
            "closure_fingerprint": capability_closure.closure_fingerprint(
                repo_root, handler.rsplit(".", 1)[0]
            ),
        }
        document.append({"operation": recorded["operation"], "missing_scope": scope})
    if not document:
        print("no resolvable observations — nothing written")
        return False
    owner = getattr(state, "st42_output_owner", None)
    write_results(
        path, json.dumps(document, indent=2), **({"st42_owner": owner} if owner else {})
    )
    print(f"Observations written to {path}")
    return True


def load_known_gaps(
    environment: tuple[str, str] | None,
    repo_root: Path,
    catalog_path: Path | None = None,
) -> set[tuple[str, str]]:
    document = capability_schema.load_json(
        catalog_path or repo_root / "docs/capabilities/maturity.json"
    )
    errors: list[str] = []
    capability_schema.exact_keys(
        document,
        {"format_version", "admission_policy", "operations"},
        "maturity.json",
        errors,
    )
    if (
        type(document.get("format_version")) is not int
        or document.get("format_version") != capability_schema.MATURITY_FORMAT_VERSION
        or document.get("admission_policy") != "existing-runtime-guards"
    ):
        errors.append("maturity.json: invalid format version or admission policy")
    records = capability_schema.objects(
        capability_schema.array(document, "operations", errors),
        "maturity operations",
        errors,
    )
    handlers = {
        tool.operation: tool.handler for tool in capability_registry.discover_registry()
    }
    capability_schema.validate_maturity(records, set(handlers), errors)
    if errors:
        raise ValueError("invalid gap catalog: " + "; ".join(errors))
    known: set[tuple[str, str]] = set()
    if environment is not None:
        for record in records:
            implementation = cast(dict[str, Any], record["implementation"])
            operation = cast(str, record["operation"])
            for scope in implementation["missing_scope"]:
                if "confirmation" not in scope:
                    continue
                fingerprint = capability_closure.closure_fingerprint(
                    repo_root, handlers[operation].rsplit(".", 1)[0]
                )
                if capability_verification.gap_is_current(
                    scope["confirmation"], environment, fingerprint
                ):
                    known.add((operation, scope["variant"]))
    return known
